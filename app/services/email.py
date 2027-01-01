"""Transactional email via Resend.

Best-effort: if RESEND_API_KEY is unset or the send fails, we log and move on. Email must never break a
sign-up or a checkout, and never hold one up either: the emails those send go out on a background thread.

Every message has a plain-text part made from the HTML, so the two can't say different things. The layout
is tables with the styles on each cell: Outlook on Windows ignores widths and padding on anything else.
"""
from __future__ import annotations

import html as _html
import logging
import re
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from html.parser import HTMLParser

import httpx

from app import brand
from app.config import settings

log = logging.getLogger("pakdata.email")

_API = "https://api.resend.com/emails"
_PAUSES = (1, 5)  # seconds before the second and the third try
_background = ThreadPoolExecutor(max_workers=2, thread_name_prefix="email")

_FONT = "font-family:'Segoe UI',system-ui,-apple-system,Arial,sans-serif"
_MONO = "font-family:Consolas,Menlo,'Courier New',monospace"
_INK, _SOFT, _PAPER, _RULE, _SEAL = "#101418", "#5a625e", "#fbfbf9", "#dedfd8", "#14503c"
_P = f"margin:0 0 16px;{_FONT};font-size:16px;line-height:1.55;color:{_INK}"
_SMALL = f"margin:0 0 12px;{_FONT};font-size:14px;line-height:1.55;color:{_SOFT}"


def send_email(to: str, subject: str, html: str) -> bool:
    """Send one email, with a plain-text part. Returns True on a 2xx from Resend, False otherwise
    (including when no API key is configured). Never raises."""
    if not settings.resend_api_key:
        return False
    # One key for every try: if the answer to the first one was lost, the second doesn't send it twice.
    headers = {"Authorization": f"Bearer {settings.resend_api_key}", "Idempotency-Key": uuid.uuid4().hex}
    why = ""
    for pause in (*_PAUSES, None):
        try:
            r = httpx.post(
                _API,
                headers=headers,
                json={"from": settings.email_from, "to": [to], "reply_to": brand.EMAIL_REPLY_TO,
                      "subject": subject, "html": html, "text": to_text(html)},
                timeout=15,
            )
            if r.status_code // 100 == 2:
                return True
            why = f"({r.status_code}): {r.text[:200]}"
            if r.status_code != 429 and r.status_code < 500:
                break  # refused: asking again changes nothing
        except httpx.TransportError as exc:
            why = f"error: {exc}"
        except Exception as exc:  # noqa: BLE001 — email is best-effort
            why = f"error: {exc}"
            break
        if pause is not None:
            time.sleep(pause)
    log.warning("email send failed %s", why)
    return False


class _Text(HTMLParser):
    """HTML -> the words a person reads, with each link's address after its text."""

    _BREAK = {"p": 2, "h1": 2, "h2": 2, "h3": 2, "pre": 2, "table": 2, "ul": 2, "ol": 2, "hr": 2, "div": 1}
    _LINE = {"tr", "li", "br"}  # start on a new line
    _VOID = {"br", "hr", "img", "meta", "link", "input"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.hidden = 0  # depth inside something the reader doesn't see
        self.pre = 0
        self.links: list[tuple[str, int]] = []

    def _nl(self, n: int) -> None:
        self.out.append("\n" * n)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if self.hidden or tag in ("head", "style") or "display:none" in (a.get("style") or ""):
            self.hidden += tag not in self._VOID
            return
        if tag in self._BREAK:
            self._nl(self._BREAK[tag])
        elif tag in self._LINE:
            self._nl(1)
        if tag == "li":
            self.out.append("- ")
        elif tag == "pre":
            self.pre += 1
        elif tag in ("td", "th"):
            self.out.append(" ")
        elif tag == "a":
            self.links.append((a.get("href") or "", len(self.out)))

    def handle_endtag(self, tag):
        if self.hidden:
            self.hidden -= tag not in self._VOID
            return
        if tag == "a" and self.links:
            href, start = self.links.pop()
            words = " ".join("".join(self.out[start:]).split())
            if href.startswith("http") and words and words not in href:
                self.out.append(f" ({href})")
        elif tag == "pre":
            self.pre -= 1
        if tag in self._BREAK:
            self._nl(self._BREAK[tag])

    def handle_data(self, data):
        if not self.hidden:
            self.out.append(data if self.pre else re.sub(r"\s+", " ", data))


def to_text(html: str) -> str:
    p = _Text()
    p.feed(html)
    p.close()
    lines = [re.sub(r"[ \t]+", " ", ln).strip() if not ln.startswith("  ") else ln.rstrip()
             for ln in "".join(p.out).split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip() + "\n"


def _button(label: str, href: str) -> str:
    return (f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:8px 0 24px"><tr>'
            f'<td bgcolor="{_SEAL}" style="background:{_SEAL};padding:12px 22px"><a href="{href}" '
            f'style="{_FONT};font-size:16px;color:#ffffff;text-decoration:none">{label}</a></td></tr></table>')


def _code(text: str) -> str:
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 20px">'
            f'<tr><td bgcolor="#f1f1ec" style="background:#f1f1ec;border:1px solid {_RULE};padding:14px 16px;{_MONO};'
            f'font-size:14px;line-height:1.5;color:{_INK};word-break:break-all">{_html.escape(text, quote=False)}</td></tr></table>')


def _link(label: str, href: str) -> str:
    return f'<a href="{href}" style="color:{_SEAL}">{label}</a>'


def _shell(title: str, body_html: str, preview: str = "") -> str:
    """The frame of every message. `preview` is the line an inbox shows after the subject."""
    site = settings.public_base_url
    hidden = (f'<div style="display:none;max-height:0;overflow:hidden;mso-hide:all">{preview}</div>' if preview else "")
    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<meta name="color-scheme" content="light"><title>{title}</title></head>'
        f'<body style="margin:0;padding:0;background:{_PAPER}">{hidden}'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{_PAPER}"><tr>'
        f'<td align="center" style="padding:32px 20px">'
        # Outlook on Windows ignores max-width, so it gets a table of a fixed width.
        f'<!--[if mso]><table role="presentation" width="560" cellpadding="0" cellspacing="0" border="0"><tr><td><![endif]-->'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:560px">'
        # The logo mark and the name head every message (a PNG: mail apps drop SVG).
        f'<tr><td align="left" style="padding:0 0 28px"><a href="{site}" style="{_FONT};font-size:16px;font-weight:600;'
        f'color:{_INK};text-decoration:none"><img src="{site}/apple-touch-icon.png" width="28" height="28" alt="" '
        f'style="vertical-align:middle;border:0;margin-right:10px">{brand.NAME}</a></td></tr>'
        f'<tr><td align="left" style="{_FONT};font-size:16px;line-height:1.55;color:{_INK}">'
        f'<h1 style="margin:0 0 18px;{_FONT};font-size:24px;line-height:1.25;font-weight:600;color:{_INK}">{title}</h1>'
        f'{body_html}</td></tr>'
        f'<tr><td align="left" style="padding:20px 0 0;border-top:1px solid {_RULE}">'
        f'<p style="{_SMALL}">{brand.NAME} · {_link(brand.SITE_HOST, site)}</p></td></tr>'
        f'</table><!--[if mso]></td></tr></table><![endif]--></td></tr></table></body></html>'
    )


def in_background(work, *args) -> Future:
    """Run it after the answer has gone out; what goes wrong is logged, never raised."""
    def run():
        try:
            return work(*args)
        except Exception:  # noqa: BLE001
            log.exception("background %s failed", getattr(work, "__name__", work))
            return None
    return _background.submit(run)


def _later(to: str, subject: str, html: str) -> Future:
    """Send it without making the visitor wait: Resend can take seconds, and up to 15 when it is down."""
    return in_background(send_email, to, subject, html)


def _help() -> str:
    site = settings.public_base_url
    return (f'<p style="{_SMALL}">Working with ChatGPT, Claude or Gemini? Give it {_link(f"{brand.SITE_HOST}/llms.txt", f"{site}/llms.txt")} '
            f'and it can read the docs for you.</p>'
            f'<p style="{_SMALL}">Stuck, or missing a dataset? Reply to this email. A person reads it.</p>')


def send_api_key_email(to: str, api_key: str, *, plan: str = "Free", confirm_url: str = "") -> Future:
    """Deliver a newly issued API key with one call to try. A new account's key waits for `confirm_url`."""
    site = settings.public_base_url
    confirm = (f'<p style="{_P}">First confirm that this is your email address. Your key and downloads start working '
               f'then.</p>{_button("Confirm my email", confirm_url)}' if confirm_url else "")
    body = (
        f'{confirm}'
        f'<p style="{_P}">Your {_html.escape(plan)} account is ready. This is your API key:</p>{_code(api_key)}'
        f'<p style="{_P}">Keep it secret, like a password. To check that it works, ask for the latest dollar rate:</p>'
        f'{_code(f"""curl "{brand.API}/v1/series/fx.rate.avg.usd/latest" -H "X-API-Key: {api_key}" """.strip())}'
        f'{_button("Read the quick start", f"{site}/docs/getting-started")}'
        f'<p style="{_SMALL}">You can make more keys, replace this one and see your usage in {_link("your dashboard", f"{site}/dashboard")}.</p>'
        f'{_help()}'
    )
    return _later(to, f"Your {brand.NAME} API key",
                  _shell("Your API key", body, "Confirm your email and your key starts working." if confirm_url else
                         "Your account is ready. One line to try the key is inside."))


def admin_recipients() -> list[str]:
    return [e.strip().lower() for e in (settings.admin_emails or "").split(",") if e.strip()]


def send_admin_notification(subject: str, body_html: str) -> None:
    """Notify the site admin(s) of a noteworthy event (new signup, subscription)."""
    for to in admin_recipients():
        _later(to, f"[{brand.NAME}] {subject}", _shell(subject, body_html))


def send_welcome_email(to: str) -> Future:
    """Welcome a new Google sign-up (no key issued: they create one in the dashboard)."""
    site = settings.public_base_url
    body = (
        f'<p style="{_P}">Your free account is ready.</p>'
        f'<p style="{_P}">To use the API, Google Sheets or Excel, create a key in your dashboard. It takes one click. '
        f'Charts and downloads on the website work without one.</p>'
        f'{_button("Create an API key", f"{site}/dashboard")}'
        f'{_help()}'
    )
    return _later(to, f"Welcome to {brand.NAME}",
                  _shell(f"Welcome to {brand.NAME}", body, "Your free account is ready. Create a key to use the API."))


def send_reset_email(to: str, link: str) -> bool:
    body = (
        f'<p style="{_P}">Someone, hopefully you, asked for a new password for this account.</p>'
        f'{_button("Choose a new password", link)}'
        f'<p style="{_P}">The link works once, for one hour. Your API keys stay as they are.</p>'
        f'<p style="{_SMALL}">Didn\'t ask for this? Then nothing has changed, and you can delete this email.</p>'
    )
    return send_email(to, f"Choose a new {brand.NAME} password",
                      _shell("Choose a new password", body, "The link works once, for one hour."))


def send_confirm_email(to: str, link: str) -> Future:
    body = (
        f'<p style="{_P}">One click tells us this address is yours, so we can help you back in if you ever lose your '
        f'password.</p>'
        f'{_button("Confirm my email", link)}'
        f'<p style="{_SMALL}">The link works for seven days. Didn\'t make an account with us? Then you can delete this '
        f'email.</p>'
    )
    return _later(to, f"Confirm your email for {brand.NAME}",
                  _shell("Confirm your email", body, "One click, and you're done."))


def send_password_changed_email(to: str) -> Future:
    site = settings.public_base_url
    body = (
        f'<p style="{_P}">The password of your account was changed just now, and every other device was signed out. '
        f'Your API keys still work.</p>'
        f'<p style="{_P}">If this wasn\'t you, {_link("choose a new password", f"{site}/forgot-password")} right away, '
        f'replace your API keys in {_link("your dashboard", f"{site}/dashboard?tab=keys")}, and reply to this email.</p>'
    )
    return _later(to, f"Your {brand.NAME} password was changed",
                  _shell("Your password was changed", body, "If this was you, there is nothing to do."))


def send_password_removed_email(to: str) -> Future:
    site = settings.public_base_url
    body = (
        f'<p style="{_P}">You signed in with Google just now. This account also had a password, set before anyone '
        f'confirmed the email address, so we removed it to be safe.</p>'
        f'<p style="{_P}">Keep using the Google button, or {_link("choose a new password", f"{site}/forgot-password")}. '
        f'If you see an API key in {_link("your dashboard", f"{site}/dashboard?tab=keys")} that isn\'t yours, revoke it.</p>'
    )
    return _later(to, f"We removed the old password of your {brand.NAME} account",
                  _shell("You sign in with Google now", body, "The old password no longer works."))


def send_two_step_email(to: str, on: bool) -> Future:
    site = settings.public_base_url
    now = ("Signing in now takes a code from your authenticator app too, and every other device was signed out." if on
           else "Signing in no longer takes a code from your authenticator app.")
    body = (
        f'<p style="{_P}">{now} Your API keys work as before.</p>'
        f'<p style="{_P}">If this wasn\'t you, {_link("choose a new password", f"{site}/forgot-password")} right away and '
        f'reply to this email.</p>'
    )
    title = f"The second step at sign-in is {'on' if on else 'off'}"
    return _later(to, f"{title} for your {brand.NAME} account", _shell(title, body, "If this was you, there is nothing to do."))


def send_wrong_codes_email(to: str) -> Future:
    site = settings.public_base_url
    body = (
        f'<p style="{_P}">Someone signed in with your password, or your Google account, and then typed ten wrong codes. They '
        f'didn\'t get in, and we\'ve stopped them for now.</p>'
        f'<p style="{_P}">If it wasn\'t you, they know your password: {_link("choose a new one", f"{site}/forgot-password")}. '
        f'If you lost your phone, use one of your recovery codes, or reply to this email.</p>'
    )
    return _later(to, f"Ten wrong codes for your {brand.NAME} account",
                  _shell("Someone knows your password", body, "They didn't get in."))
