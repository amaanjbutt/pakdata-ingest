"""API-key auth, rate limiting, and tier gating (PRD §7).

- Keys are presented in `X-API-Key` (or `?api_key=` for quick testing) and stored
  only as sha256 hashes (PRD §10).
- Rate limiting is a Redis sliding window keyed by user id, per-minute and per-day.
- Plans: every limit (calls per day and minute, history depth per data family, points and rows per
  call, site downloads, full-history charts, whole-dataset files, vintages) is a row in Postgres,
  asked by feature key through app/entitlements.py. No tier is named here.
"""
from __future__ import annotations

import hashlib
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Iterator

import redis
from fastapi import Header, HTTPException, Query, Request

from app import brand, db
from app.config import settings

_redis: redis.Redis | None = None


def get_redis() -> redis.Redis:
    global _redis
    if _redis is None:
        _redis = redis.from_url(settings.redis_url, decode_responses=True)
    return _redis


@contextmanager
def one_at_a_time(what: str, user_id: str, wait: float = 0) -> Iterator[None]:
    """An account does `what` one request at a time: for whatever looks first and acts after (a limit, a charge),
    where a second request at the same moment would see the same thing. The second waits up to `wait` seconds,
    then is refused."""
    lock = get_redis().lock(f"busy:{what}:{user_id}", timeout=120, blocking_timeout=wait)
    if not lock.acquire():
        raise HTTPException(status_code=409, detail="we're still working on your last request; try again in a moment")
    try:
        yield
    finally:
        try:
            lock.release()
        except redis.exceptions.LockError:  # it ran out meanwhile
            pass


# ---- key handling -----------------------------------------------------------

KEY_PREFIX = "pk_live_"


def generate_key() -> tuple[str, str]:
    """Return (plaintext, sha256_hash). Plaintext is shown to the user once."""
    plaintext = KEY_PREFIX + secrets.token_urlsafe(32)
    return plaintext, hash_key(plaintext)


def hash_key(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode()).hexdigest()


# ---- password hashing (pbkdf2, stdlib — no external dep) --------------------

import base64  # noqa: E402

_PBKDF2_ITER = 600_000  # OWASP's figure for PBKDF2-SHA256; older hashes are redone at the next sign-in
_NOBODY = f"pbkdf2_sha256${_PBKDF2_ITER}$" + "A" * 22 + "==$" + "A" * 43 + "="


def _pbkdf2(password: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = _pbkdf2(password, salt, _PBKDF2_ITER)
    return (
        f"pbkdf2_sha256${_PBKDF2_ITER}$"
        f"{base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"
    )


def verify_password(password: str, stored: str | None) -> bool:
    """Takes the same time whether the password is wrong, the account signs in with Google only
    (`stored` empty), or there is no such account: how long a refusal takes must not say which."""
    known = bool(stored)
    try:
        _algo, iters, salt_b64, dk_b64 = (stored or _NOBODY).split("$")
        salt, n = base64.b64decode(salt_b64), int(iters)
        same = secrets.compare_digest(_pbkdf2(password, salt, n), base64.b64decode(dk_b64))
        if n < _PBKDF2_ITER:
            _pbkdf2(password, salt, _PBKDF2_ITER - n)
        return known and same
    except Exception:
        return False


def outdated_hash(stored: str | None) -> bool:
    return bool(stored) and int(stored.split("$")[1]) < _PBKDF2_ITER


# ---- sessions (dashboard login) --------------------------------------------

SESSION_TTL_DAYS = 30


def create_session(user_id: str) -> str:
    """Create a session, return the plaintext token (stored only as a hash)."""
    token = secrets.token_urlsafe(32)
    expires = datetime.now(tz=timezone.utc) + timedelta(days=SESSION_TTL_DAYS)
    db.execute(
        "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
        (hash_key(token), user_id, expires),
    )
    return token


def resolve_session(token: str | None) -> str | None:
    """Return the user_id for a live session token, or None."""
    if not token:
        return None
    row = db.query_one(
        "SELECT user_id FROM sessions WHERE token_hash = %s AND expires_at > now()",
        (hash_key(token),),
    )
    return str(row["user_id"]) if row else None


def delete_session(token: str | None) -> None:
    if token:
        db.execute("DELETE FROM sessions WHERE token_hash = %s", (hash_key(token),))


def delete_sessions(user_id: str, keep: str | None = None) -> int:
    """Sign the account out everywhere, except on the device whose session token is `keep`."""
    return db.execute("DELETE FROM sessions WHERE user_id = %s AND token_hash <> %s",
                      (user_id, hash_key(keep) if keep else ""))




# ---- plan limits ------------------------------------------------------------

# Every number lives in Postgres (app/entitlements.py; the table: docs/decisions.md 2026-12-06), asked
# by feature key. PlanLimits is the per-caller view the endpoints read; it is built from the table, so
# nothing here names a tier. Unlimited is None.


@dataclass(frozen=True)
class PlanLimits:
    per_min: int | None                # API calls a minute
    per_day: int | None                # API calls a day
    history_years: int | None          # series through the API (each family has its own: history_floor)
    max_page: int                      # most points one call returns (more = more pages = more calls)
    downloads_per_day: int | None = None   # site downloads; None = unlimited
    charts_per_day: int | None = 500       # full-history charts on the website, series per day
    bulk: bool = False                 # whole-dataset files (GET /v1/bulk)
    vintages: bool = False             # ?vintage=, /revisions, downloads as of a past date
    vintage_downloads: bool = False    # the same switch (kept for older readers)
    credits: int | None = None         # a monthly allowance (the grandfathered free allowance only)
    table_rows: int | None = 24        # rows of a series table on the website
    web_years: int | None = None       # years on website charts and in downloads; None = every year
    web_min_points: int | None = None  # a sparse series shows at least its newest this many dates
    allow_pro: bool = True             # every tier reaches every dataset (kept for compatibility)


def limits_for(tier: str, user_id: str | None = None) -> PlanLimits:
    """The PlanLimits view of one tier (and one person's grants)."""
    from app import entitlements as ent

    def n(key: str) -> int | None:
        return ent.limit_or_none(tier, key, user_id)

    points = n("api_points_per_call")
    return PlanLimits(
        per_min=n("api_calls_per_minute"),
        per_day=n("api_calls_daily"),
        history_years=n("series_years"),
        max_page=points if points is not None else 100_000,
        downloads_per_day=n("downloads_daily"),
        charts_per_day=n("web_full_charts_daily"),
        bulk=ent.on(tier, "bulk_files", user_id),
        vintages=ent.on(tier, "vintages", user_id),
        vintage_downloads=ent.on(tier, "vintages", user_id),
        credits=n("api_calls_monthly"),
        table_rows=n("web_table_rows"),
        web_years=n("web_history_years"),
        web_min_points=n("web_min_points"),
    )


def resolve_plan(plan: str | None) -> str | None:
    """A stored users.plan that is a live tier, or None."""
    from app import entitlements as ent

    t = ent.tier(plan) if plan else None
    return plan if t is not None and not t.is_archived else None


def effective_limits(plan: str, row: dict, user_id: str | None = None) -> tuple[str, PlanLimits]:
    """The tier a stored user row acts as, and its limits. A grandfathered row (limits_version 1, or
    legacy_free_until in the future) acts as the tier whose legacy_of names its plan."""
    from app import entitlements as ent

    tier = ent.tier_for(plan, row) or plan
    return tier, limits_for(tier, user_id)


@dataclass
class Caller:
    user_id: str
    plan: str          # users.plan: the plan sold
    limits: PlanLimits
    auth: str = "key"
    tier: str = ""     # the tier whose values apply (the plan, or its grandfathered copy)
    shared: tuple[str, ...] = ()   # today's counters this call shares with other accounts (app/linked.py)
    confirmed: bool = True         # they showed that the email address is theirs

    def __post_init__(self) -> None:
        if not self.tier:
            self.tier = self.plan


# A failed renewal shouldn't cut a paying customer off instantly. Kelviq retries the card for up to
# 14 days; the plan stays this long after the missed payment was due (app/billing/service.py), and a
# retry that works later gives it back at once.
PAST_DUE_GRACE_DAYS = 3


def _subscription_ok(status: str | None, period_end: datetime | date | None) -> bool:
    """True if this subscription may access data: active, or past_due but still
    within the grace window past its paid-through date."""
    if status == "active":
        return True
    if status == "past_due" and period_end is not None:
        end = period_end.date() if isinstance(period_end, datetime) else period_end
        return date.today() <= end + timedelta(days=PAST_DUE_GRACE_DAYS)
    return False


_USER_COLS = ("u.plan, u.subscription_status, u.period_end, u.limits_version, u.legacy_free_until, "
              "u.legacy_tier, u.email_verified_at")


# ---- auth dependency --------------------------------------------------------

def _resolve_key(x_api_key: str | None, api_key: str | None) -> str:
    key = x_api_key or api_key
    if not key:
        raise HTTPException(status_code=401, detail="missing API key")
    return key


def _route(request: Request) -> str:
    scope = getattr(request, "scope", None) or {}
    r = scope.get("route")
    url = getattr(request, "url", None)
    return getattr(r, "path", None) or (url.path if url is not None else "")


def authenticate(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    api_key: str | None = Query(default=None),
) -> Caller:
    from app import entitlements as ent

    key = _resolve_key(x_api_key, api_key)
    row = db.query_one(
        f"""
        SELECT u.id AS user_id, k.id AS key_id, {_USER_COLS}
        FROM api_keys k JOIN users u ON u.id = k.user_id
        WHERE k.key_hash = %(h)s AND k.revoked_at IS NULL
        """,
        {"h": hash_key(key)},
    )
    if not row:
        raise HTTPException(status_code=401, detail="invalid API key")
    # who is calling, for the request log (app/services/reqlog) — set before any 402/429
    request.state.user_id = str(row["user_id"])
    request.state.key_id = str(row["key_id"]) if row.get("key_id") else ""
    request.state.auth = "key"
    plan = resolve_plan(row["plan"])
    if plan is None:
        raise HTTPException(status_code=402, detail="no active subscription")
    # Only 'active' — or 'past_due' still inside the grace window — passes. A
    # NULL/missing status must NOT grant access: a signup flow that inserts a user
    # before payment could otherwise land with a real plan but NULL status and
    # read for free.
    if not _subscription_ok(row["subscription_status"], row.get("period_end")):
        if row["subscription_status"] == "past_due":
            raise HTTPException(status_code=402, detail="subscription past due")
        raise HTTPException(status_code=402, detail="subscription inactive")

    uid = str(row["user_id"])
    tier, limits = effective_limits(plan, row, uid)
    caller = Caller(user_id=uid, plan=plan, limits=limits, tier=tier, confirmed=bool(row.get("email_verified_at")))
    request.state.caller = caller
    ent.require(tier, "api_access", user_id=uid, route=_route(request))
    require_confirmed(caller, _route(request))
    _enforce_rate_limit(request, caller)
    # A monthly allowance (grandfathered free keys): a rate-limit rejection (429) above never
    # reaches here, so a throttled request costs no credit.
    _consume_credit(caller)
    _touch_key_last_used(key)
    return caller


def require_confirmed(caller: Caller, route: str | None = None) -> None:
    """A new account's keys and downloads wait until its email address is confirmed (the `unconfirmed_use`
    switch: on for paid plans and for the accounts that were there before). Google confirms it by itself."""
    from app import entitlements as ent

    if caller.confirmed:
        return
    d = ent.check(caller.tier, "unconfirmed_use", user_id=caller.user_id, route=route)
    if not d.allowed:
        d.code = "email_unconfirmed"
        d.message = (f"Confirm your email address first: open the link we sent you, or ask for a new one at "
                     f"{brand.SITE_HOST}/dashboard.")
        d.raise_if_refused()


def _consume_credit(caller: Caller) -> None:
    """Consume one request credit for callers with a monthly allowance (api_calls_monthly). Atomic —
    the UPDATE only succeeds while a credit remains, so concurrent requests can't drive the balance
    negative. The first request in a new calendar month refills the allowance in the same statement.
    Raises 402 `credits_exhausted` (the feature's own code) when this month's allowance is spent."""
    from app import entitlements as ent

    if caller.limits.credits is None:
        return
    row = db.query_one(
        """
        UPDATE users SET
            credits_remaining = CASE WHEN credits_period < date_trunc('month', now())::date
                                     THEN %(allot)s - 1 ELSE credits_remaining - 1 END,
            credits_period = date_trunc('month', now())::date
        WHERE id = %(id)s
          AND (credits_period < date_trunc('month', now())::date OR credits_remaining > 0)
        RETURNING credits_remaining
        """,
        {"id": caller.user_id, "allot": caller.limits.credits},
    )
    if row is None:
        ent.require(caller.tier, "api_calls_monthly", used=caller.limits.credits, user_id=caller.user_id)


def _touch_key_last_used(key: str) -> None:
    """Record when a key was last used, throttled to ~1 write/min/key so the hot
    auth path isn't a write per request. Best-effort — never breaks auth."""
    try:
        db.execute(
            "UPDATE api_keys SET last_used_at = now() "
            "WHERE key_hash = %(h)s "
            "AND (last_used_at IS NULL OR last_used_at < now() - interval '60 seconds')",
            {"h": hash_key(key)},
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail a request
        pass


def session_caller(request: Request, token: str | None) -> Caller:
    """The signed-in user behind a dashboard/site session token (401 if none)."""
    from app import entitlements as ent

    user_id = resolve_session(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="invalid or expired session")
    row = db.query_one(f"SELECT {_USER_COLS} FROM users u WHERE u.id = %(id)s", {"id": user_id})
    if not row:
        raise HTTPException(status_code=401, detail="invalid session")
    plan = resolve_plan(row["plan"])
    if plan is None or not _subscription_ok(row["subscription_status"], row.get("period_end")):
        # a lapsed or unknown plan is treated as a new account
        plan, row = ent.default_tier(), {}
    tier, limits = effective_limits(plan, row, str(user_id))
    request.state.user_id = str(user_id)
    request.state.auth = "session"
    caller = Caller(user_id=str(user_id), plan=plan, limits=limits, auth="session", tier=tier,
                    confirmed=bool(row.get("email_verified_at")))
    request.state.caller = caller
    return caller


def authenticate_session_or_key(
    request: Request,
    x_session_token: str | None = Header(default=None, alias="X-Session-Token"),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    api_key: str | None = Query(default=None),
) -> Caller:
    """Auth for dashboard/account endpoints: accept a session token (from login)
    OR an API key. Sessions aren't rate-limited (interactive dashboard use)."""
    if x_session_token:
        return session_caller(request, x_session_token)
    # Fall back to API-key auth (rate-limited).
    return authenticate(request, x_api_key, api_key)


def authenticate_session(
    request: Request,
    x_session_token: str | None = Header(default=None, alias="X-Session-Token"),
) -> Caller:
    """Session-only auth: website features for a signed-in person (full-history charts,
    downloads). An API key is not accepted, so a script holding a key can't use them."""
    if not x_session_token:
        raise HTTPException(status_code=401, detail="sign in to use this")
    return session_caller(request, x_session_token)


# ---- the website's own key + the visitor's IP ---------------------------------

_SITE_KEY_CACHE: dict[str, tuple[bool, float]] = {}


def is_site_key(key: str | None) -> bool:
    """True when `key` belongs to the website's own account (a tier whose audience is the site).
    Cached 10 min."""
    if not key:
        return False
    h = hash_key(key)
    hit = _SITE_KEY_CACHE.get(h)
    if hit and hit[1] > time.time():
        return hit[0]
    try:
        from app import entitlements as ent

        row = db.query_one(
            "SELECT 1 AS ok FROM api_keys k JOIN users u ON u.id = k.user_id "
            "WHERE k.key_hash = %s AND k.revoked_at IS NULL AND u.plan = ANY(%s)", (h, ent.site_tiers()))
        ok = bool(row)
    except Exception:  # noqa: BLE001
        ok = False
    _SITE_KEY_CACHE[h] = (ok, time.time() + 600)
    return ok


def visitor_ip(request: Request) -> str:
    """The visitor's IP. The website forwards it (X-PakData-Client-IP) on calls it makes for a
    signed-in person; it is believed only when the site's own key comes with it. Otherwise the
    first X-Forwarded-For hop (Caddy), else the socket peer."""
    fwd = request.headers.get("x-pakdata-client-ip")
    if fwd and is_site_key(request.headers.get("x-pakdata-site-key")):
        return fwd.strip()[:64]
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


# ---- rate limiting ----------------------------------------------------------

def _enforce_rate_limit(request: Request, caller: Caller) -> None:
    """API calls a minute (a sliding 60-second window) and a day (00:00 UTC), from the table; then the day
    of every account on the same address or browser (app/linked.py)."""
    from app import entitlements as ent
    from app import linked

    r = get_redis()
    now = time.time()
    # True sliding 60s window: a sorted set of request timestamps, trimmed to the
    # last 60s, so a caller can't burst ~2x by straddling a fixed minute boundary.
    minute_key = f"rl:min:{caller.user_id}"
    member = f"{now}-{secrets.token_hex(6)}"
    # Daily budget stays a cheap fixed-window counter (a sliding day is costly).
    day_key = f"rl:day:{caller.user_id}:{_utc_day()}"

    pipe = r.pipeline()
    pipe.zremrangebyscore(minute_key, 0, now - 60)
    pipe.zadd(minute_key, {member: now})
    pipe.zcard(minute_key)
    pipe.expire(minute_key, 120)
    pipe.incr(day_key)
    pipe.expire(day_key, 172800)
    pipe.zrange(minute_key, 0, 0, withscores=True)
    _, _, minute_count, _, day_count, _, oldest = pipe.execute()
    minute_count, day_count = int(minute_count), int(day_count)

    per_min, per_day = caller.limits.per_min, caller.limits.per_day
    remaining_min = None if per_min is None else max(per_min - minute_count, 0)
    remaining_day = None if per_day is None else max(per_day - day_count, 0)
    oldest_ts = float(oldest[0][1]) if oldest else now
    # Surface limits to the client (headers attached by middleware via request.state).
    left = [x for x in (remaining_min, remaining_day) if x is not None]
    request.state.ratelimit_limit = "unlimited" if per_min is None else per_min
    request.state.ratelimit_remaining = min(left) if left else "unlimited"
    request.state.ratelimit_reset = int(oldest_ts + 60)
    request.state.ratelimit_day_limit = "unlimited" if per_day is None else per_day
    request.state.ratelimit_day_remaining = "unlimited" if remaining_day is None else remaining_day
    request.state.ratelimit_day_reset = int(now + _seconds_to_utc_midnight())
    ent.note_usage(caller.user_id, "api_calls_daily", day_count)

    route = _route(request)
    retry = max(int(oldest_ts + 60 - now) + 1, 1)
    ent.require(caller.tier, "api_calls_per_minute", used=minute_count - 1, user_id=caller.user_id,
                route=route, retry_after=retry)
    ent.require(caller.tier, "api_calls_daily", used=day_count - 1, user_id=caller.user_id, route=route)
    caller.shared, left_together = linked.take(caller, "api_calls_shared_daily", visitor_ip(request), route)
    if left_together is not None and remaining_day is not None:
        request.state.ratelimit_day_remaining = min(remaining_day, left_together)


def add_request_weight(caller: Caller, extra: int) -> None:
    """A large answer counts as several calls: add the extra calls to the day and the minute."""
    if extra <= 0:
        return
    try:
        r = get_redis()
        now = time.time()
        day = int(r.incrby(f"rl:day:{caller.user_id}:{_utc_day()}", extra))
        pipe = r.pipeline()
        # The accounts it shares a day with lose at most what was left of its own day.
        cap = caller.limits.per_day
        own = extra if cap is None else min(cap, day) - min(cap, day - extra)
        for k in caller.shared:
            pipe.incrby(k, own)
        pipe.zadd(f"rl:min:{caller.user_id}",
                  {f"{now}-{secrets.token_hex(6)}-w{i}": now for i in range(min(extra, 5000))})
        pipe.execute()
    except Exception:  # noqa: BLE001 — never fail an answer that was already served
        pass


@contextmanager
def _count_new_account(address: str) -> Iterator[int]:
    """Today's new accounts from this address, this one included; taken back when it is refused."""
    r = get_redis()
    key = f"signup:new:{address}:{_utc_day()}"
    n = int(r.incr(key))
    r.expire(key, 172800)
    try:
        yield n
    except HTTPException:
        r.decr(key)
        raise


def _utc_day() -> str:
    return datetime.now(tz=timezone.utc).date().isoformat()


def _seconds_to_utc_midnight() -> int:
    now = datetime.now(tz=timezone.utc)
    nxt = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    return max(int((nxt - now).total_seconds()), 1)


def calls_used_today(user_id: str) -> int:
    return int(get_redis().get(f"rl:day:{user_id}:{_utc_day()}") or 0)


# ---- site downloads + full-history charts (per-day meters) ---------------------

def downloads_used_today(user_id: str) -> int:
    return int(get_redis().get(f"dl:day:{user_id}:{_utc_day()}") or 0)


def take_download(caller: Caller, ip: str, rows: int | None = None) -> dict:
    """Count one site download against the caller's day (downloads_daily) and the day they share with other
    accounts (downloads_shared_daily), and check its size (download_rows). Returns {used, limit, remaining}
    (limit/remaining None = unlimited)."""
    from app import entitlements as ent
    from app import linked

    if rows is not None:
        ent.require(caller.tier, "download_rows", requested=rows, user_id=caller.user_id)
    r = get_redis()
    key = f"dl:day:{caller.user_id}:{_utc_day()}"
    used = int(r.incr(key))
    r.expire(key, 172800)
    d = ent.check(caller.tier, "downloads_daily", used=used - 1, user_id=caller.user_id)
    if not d.allowed:
        r.decr(key)
        d.raise_if_refused()
    try:
        linked.take(caller, "downloads_shared_daily", ip)
    except HTTPException:
        r.decr(key)
        raise
    ent.note_usage(caller.user_id, "downloads_daily", used)
    cap = caller.limits.downloads_per_day
    return {"used": used, "limit": cap, "remaining": None if cap is None else max(cap - used, 0)}


def download_quota(caller: Caller) -> dict:
    used = downloads_used_today(caller.user_id)
    cap = caller.limits.downloads_per_day
    return {"used": used, "limit": cap, "remaining": None if cap is None else max(cap - used, 0)}


def take_chart(caller: Caller, subject: str, ip: str) -> bool:
    """Meter one full-history chart (a distinct series per account per day, web_full_charts_daily;
    every account behind one address together, web_full_charts_ip_daily). Re-opening the same series
    is free. False when the day is spent — the page then keeps the chart everyone sees."""
    from app import entitlements as ent
    from app.services.reqlog import ip_hash

    r = get_redis()
    day = _utc_day()
    ukey = f"ch:day:{caller.user_id}:{day}"
    h = ip_hash(ip)
    ikey = f"ch:ip:{h}:{day}"
    if r.sismember(ukey, subject):
        return True
    if not ent.check(caller.tier, "web_full_charts_daily", used=int(r.scard(ukey)),
                     user_id=caller.user_id).allowed:
        return False
    if not r.sismember(ikey, subject) and not ent.check(
            caller.tier, "web_full_charts_ip_daily", used=int(r.scard(ikey)), user_id=caller.user_id,
            ip_hash=h).allowed:
        return False
    pipe = r.pipeline()
    pipe.sadd(ukey, subject)
    pipe.expire(ukey, 172800)
    pipe.sadd(ikey, subject)
    pipe.expire(ikey, 172800)
    pipe.scard(ukey)
    *_, used = pipe.execute()
    ent.note_usage(caller.user_id, "web_full_charts_daily", int(used))
    return True


def chart_refusal(caller: Caller) -> HTTPException:
    """The 429 `chart_limit` a full-history chart answers past the day's meter."""
    from app import entitlements as ent

    up = ent.upgrade_text(caller.tier, "web_full_charts_daily")
    n = ent.fmt(ent.value(caller.tier, "web_full_charts_daily", caller.user_id))
    seen = ent.value(ent.visitor_tier(), "web_history_years")
    shows = "" if seen < 0 else f"Until 00:00 UTC the chart shows the last {ent.fmt(seen, 'years')}. "
    exc = HTTPException(
        status_code=429,
        detail=(f"Charts: today's {n} series on the {ent.display_name(caller.tier)} plan are used. "
                f"{shows}{up}").strip(),
        headers={"Retry-After": str(_seconds_to_utc_midnight())},
    )
    exc.error_code = "chart_limit"  # type: ignore[attr-defined]
    return exc


def charts_used_today(user_id: str) -> int:
    return int(get_redis().scard(f"ch:day:{user_id}:{_utc_day()}") or 0)


# ---- per-dataset gating -----------------------------------------------------

def _module_feature(module: str | None) -> str | None:
    return f"module_{module.replace('-', '_')}" if module else None


def series_family(series_row: dict) -> str:
    """The data family of a series row: derived (computed by us, with a formula) or series."""
    return "derived" if series_row.get("derivation") else "series"


def enforce_tier(caller: Caller, series_row: dict) -> None:
    """A series' own gates: its family (series or derived) and its catalogue module must be on."""
    from app import entitlements as ent

    family = series_family(series_row)
    ent.require(caller.tier, f"{family}_access", user_id=caller.user_id)
    mod = _module_feature(series_row.get("module"))
    if mod and ent.has_feature(mod):
        ent.require(caller.tier, mod, user_id=caller.user_id)


def require_vintages(caller: Caller, what: str = "revision vintages") -> None:
    """?vintage=, /revisions and downloads as of a past date (the `vintages` switch)."""
    require_feature(caller, "vintages")


def require_feature(caller: Caller, key: str) -> None:
    from app import entitlements as ent

    ent.require(caller.tier, key, user_id=caller.user_id)


def page_limit(caller: Caller, limit: int) -> int:
    """Clamp a requested page size to the plan's points per call. Longer histories take more pages,
    and each page is one call."""
    # The cap is also sent as the X-Page-Max response header (main.py middleware).
    from app import entitlements as ent

    if not ent.enforced("api_points_per_call"):
        return limit
    return min(limit, caller.limits.max_page)


def history_floor(caller: Caller, family: str = "series") -> date | None:
    """Earliest date a caller may read in one data family (`{family}_years`), or None for full
    history. Also the family's on/off switch (`{family}_access`): a family that is off answers 403.

    Subtracts exact calendar years (no 365-day drift); Feb 29 is clamped to Feb 28 in non-leap
    target years. On watch only (or off) the history isn't cut."""
    from app import entitlements as ent

    if ent.has_feature(f"{family}_access"):
        ent.require(caller.tier, f"{family}_access", user_id=caller.user_id)
    key = f"{family}_years"
    if not ent.has_feature(key) or not ent.enforced(key):
        return None
    yrs = ent.limit_or_none(caller.tier, key, caller.user_id)
    if yrs is None:
        return None
    today = date.today()
    try:
        return today.replace(year=today.year - yrs)
    except ValueError:  # Feb 29 -> Feb 28
        return today.replace(year=today.year - yrs, day=28)
