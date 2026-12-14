"""Shared ingestion HTTP client with browser-TLS impersonation.

Several official sources (SBP, SBP EasyData, MUFAP) sit behind Cloudflare, which
fingerprints and 403s plain Python TLS clients. `curl_cffi` impersonates a real
browser's TLS/HTTP2 fingerprint, which restores access for a client that holds a
legitimate API key / consumes public official data. Requests stay paced by the
existing quota/scheduler logic — impersonation is only about not being
mis-classified, not about hammering the source.

Egress: some hosts additionally block by IP reputation (datacenter ranges). For
those, set `INGEST_PROXY` (e.g. a WARP/residential SOCKS proxy) and list the hosts
that should use it in `INGEST_PROXY_HOSTS` (comma-separated substrings). Hosts not
listed go direct. Falls back to httpx if curl_cffi is unavailable.
"""
from __future__ import annotations

import os
import re
import time
import urllib.error
from urllib.parse import quote, urlsplit

from app.config import settings

try:  # curl_cffi is optional; degrade to httpx if missing
    from curl_cffi import requests as _cr

    _HAVE_CFFI = True
except Exception:  # pragma: no cover
    _HAVE_CFFI = False

import httpx

_IMPERSONATE = os.getenv("INGEST_IMPERSONATE", "chrome")

# Single-proxy form (legacy): INGEST_PROXY + INGEST_PROXY_HOSTS (comma list).
_PROXY = os.getenv("INGEST_PROXY") or None
_PROXY_HOSTS = [h.strip() for h in os.getenv("INGEST_PROXY_HOSTS", "").split(",") if h.strip()]

# Per-host map form: INGEST_PROXY_MAP = "host_substr=proxy_url,host_substr=proxy_url".
# First matching host wins. Lets different blocked sources egress differently —
# e.g. MUFAP via WARP (always-on), EasyData/SBP via the residential reverse tunnel.
def _parse_map(raw: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for pair in raw.split(","):
        pair = pair.strip()
        if "=" in pair:
            host, proxy = pair.split("=", 1)
            if host.strip() and proxy.strip():
                out.append((host.strip(), proxy.strip()))
    return out


_PROXY_MAP = _parse_map(os.getenv("INGEST_PROXY_MAP", ""))

# Relay (ops/relay/, a Cloudflare Worker): hosts that drop connections from every datacenter we have
# but answer Cloudflare's network — pta.gov.pk since Aug-2026 — are fetched through it when
# FETCH_RELAY_URL + FETCH_RELAY_KEY are set (VPS .env). FETCH_RELAY_HOSTS: comma-separated host
# substrings (default pta.gov.pk). Elsewhere (PC, tests) the variables are unset and hosts go direct.
_RELAY = (os.getenv("FETCH_RELAY_URL") or "").rstrip("/") or None
_RELAY_KEY = os.getenv("FETCH_RELAY_KEY") or ""
_RELAY_HOSTS = [h.strip() for h in os.getenv("FETCH_RELAY_HOSTS", "pta.gov.pk").split(",") if h.strip()]


def relayed(url: str, headers: dict | None = None) -> tuple[str, dict | None]:
    """(url, headers) to actually request: the relay's URL + key for relayed hosts, else unchanged."""
    host = urlsplit(url).hostname or ""
    if not (_RELAY and _RELAY_KEY and any(h in host for h in _RELAY_HOSTS)):
        return url, headers
    return f"{_RELAY}/?url={quote(url, safe='')}", {**(headers or {}), "X-Relay-Key": _RELAY_KEY}


# A persistent curl_cffi Session so the Cloudflare `cf_clearance` cookie (and the
# connection) survive across the many requests a single job makes. The first
# request that clears Cloudflare unblocks the rest of the run — far fewer 403s
# than one-off requests, which each re-run the challenge from scratch. Jobs run
# single-flight (scheduler lock), so one shared session is safe.
_session = None


def _sess():
    global _session
    if _session is None and _HAVE_CFFI:
        _session = _cr.Session(impersonate=_IMPERSONATE)
    return _session


def reset_session() -> None:
    """Drop the cached session (fresh cookies/handshake) — e.g. after egress IP
    rotation or a run of 403s."""
    global _session
    try:
        if _session is not None:
            _session.close()
    except Exception:  # noqa: BLE001
        pass
    _session = None


def _proxies_for(url: str):
    host = urlsplit(url).hostname or ""
    for host_substr, proxy in _PROXY_MAP:
        if host_substr in host:
            return {"http": proxy, "https": proxy}
    if _PROXY and any(h in host for h in _PROXY_HOSTS):
        return {"http": _PROXY, "https": _PROXY}
    return None


def _retry_after(resp, default: int) -> int:
    try:
        return min(int(resp.headers.get("retry-after", default)), 60)
    except (TypeError, ValueError):
        return default


# Server errors that heal on their own. sbp.org.pk answers GitHub's runners with a 503 now and then
# (2026-12-07/08: one SBP job got a 503 while the next, a minute later on the same runner, got its
# page), and the relay passes on Cloudflare's 52x. Wait and ask again before failing the run.
_TRANSIENT = {500, 502, 503, 504, 520, 521, 522, 523, 524}
_TRANSIENT_WAITS = (15, 45)  # seconds before the 2nd and 3rd attempt
# A host that is still failing after those waits is down, not flaky: later requests to it in the same
# process fail at once (a 10-page job would otherwise spend 10 x 2 min on a dead site).
_HOST_DOWN_FOR = 600
_host_down: dict[str, float] = {}

# Network failures get the same waits as a 5xx: a connection that times out or drops mid-page. On
# 2026-12-10 the VPS's route to Cloudflare's Paris edge (where its traffic to Cloudflare-fronted sites
# such as psopk.com lands) slowed to ~20 KB/s with dropped connections; pso_fuel_prices failed its
# evening run on one connect timeout. A certificate error is not transient and fails at once.
_NETWORK_ERRORS: tuple[type[BaseException], ...] = (httpx.TransportError,)
_NOT_TRANSIENT: tuple[type[BaseException], ...] = ()
if _HAVE_CFFI:
    from curl_cffi.requests import exceptions as _cx

    _NETWORK_ERRORS += (_cx.Timeout, _cx.ConnectionError, _cx.IncompleteRead, _cx.ChunkedEncodingError)
    _NOT_TRANSIENT += (_cx.CertificateVerifyError,)


_TRANSIENT_TEXT = re.compile(r"HTTP Error 5(?:0[0-4]|2[0-4])\b|timed out", re.I)


def is_transient(exc: BaseException) -> bool:
    """True when a failure is a publisher's server error (one of `_TRANSIENT`) or a network failure (a
    timeout, a dropped or refused connection), here or in what raised it: what get() asks again for,
    still failing after its waits. The next run almost always gets through. A 4xx, a certificate error
    or a page that doesn't parse is not transient. Pure."""
    seen: set[int] = set()
    e: BaseException | None = exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if _NOT_TRANSIENT and isinstance(e, _NOT_TRANSIENT):
            return False
        status = getattr(getattr(e, "response", None), "status_code", None)
        if isinstance(e, urllib.error.HTTPError):
            status = e.code
        if isinstance(status, int):
            return status in _TRANSIENT
        if isinstance(e, (*_NETWORK_ERRORS, TimeoutError, ConnectionError, urllib.error.URLError)):
            return True
        e = e.__cause__ or e.__context__
    return bool(_TRANSIENT_TEXT.search(str(exc)))


def _ask_again(host: str, transient: int, attempt: int) -> bool:
    """After a 5xx or a network failure: wait and return True to ask again, or False to give up (at
    once when the host already failed like this within `_HOST_DOWN_FOR`)."""
    down_since = _host_down.get(host)
    if down_since is not None and time.monotonic() - down_since < _HOST_DOWN_FOR:
        return False
    if transient < len(_TRANSIENT_WAITS) and attempt < 3:
        time.sleep(_TRANSIENT_WAITS[transient])
        return True
    _host_down[host] = time.monotonic()
    return False


def get(url: str, timeout: int = 30, headers: dict | None = None):
    """GET returning a response with `.content` / `.text` / `.status_code`.

    Backs off on 429 (source rate-limit) rather than failing the run — official
    sources throttle bursty callers, so we honour Retry-After and retry twice.
    A 5xx or a network failure (timeout, dropped connection) is asked again after 15 s and 45 s
    (see `_TRANSIENT`, `_NETWORK_ERRORS`)."""
    host = urlsplit(url).hostname or ""
    url, headers = relayed(url, headers)
    transient = 0
    for attempt in range(4):
        try:
            if _HAVE_CFFI:
                resp = _sess().get(url, proxies=_proxies_for(url), timeout=timeout, headers=headers)
            else:
                resp = httpx.get(
                    url, headers={"User-Agent": settings.user_agent, **(headers or {})}, timeout=timeout,
                    follow_redirects=True,
                )
        except _NETWORK_ERRORS as exc:
            if isinstance(exc, _NOT_TRANSIENT) or not _ask_again(host, transient, attempt):
                raise
            transient += 1
            continue
        if resp.status_code in _TRANSIENT:
            if _ask_again(host, transient, attempt):
                transient += 1
                continue
            break
        _host_down.pop(host, None)
        if resp.status_code == 429 and attempt < 3:
            time.sleep(_retry_after(resp, 10))
            continue
        # Cloudflare 403: drop the session (fresh handshake/cookies) and retry a
        # couple of times — often clears once a challenge cookie is issued.
        if resp.status_code == 403 and attempt < 3 and _HAVE_CFFI:
            reset_session()
            time.sleep(2 + attempt * 3)
            continue
        resp.raise_for_status()
        return resp
    resp.raise_for_status()
    return resp


def post(url: str, json=None, timeout: int = 60, data: dict | None = None, headers: dict | None = None):
    """POST JSON (or a form, `data=`) returning a response with `.text` / `.json()` / `.status_code`."""
    for attempt in range(4):
        if _HAVE_CFFI:
            resp = _sess().post(url, json=json, data=data, headers=headers, proxies=_proxies_for(url), timeout=timeout)
        else:
            resp = httpx.post(
                url, json=json, data=data, headers={"User-Agent": settings.user_agent, **(headers or {})},
                timeout=timeout
            )
            resp.raise_for_status()
            return resp
        if resp.status_code == 429 and attempt < 3:
            time.sleep(_retry_after(resp, 10))
            continue
        if resp.status_code == 403 and attempt < 3:
            reset_session()
            time.sleep(2 + attempt * 3)
            continue
        resp.raise_for_status()
        return resp
    resp.raise_for_status()
    return resp
