"""Plans and limits, read from Postgres (docs/decisions.md 2026-12-06).

Every plan rule lives in the database (plan_tiers, plan_features, plan_entitlements, plan_grants). The
code asks one question, by feature key and never by tier name: "may this caller do this, and how
much?" (`value`, `check`). An admin edits the table on /admin → Plans & limits; every API process
picks the change up within about 2 seconds (plan_settings.version, mirrored in Redis `plan:version`;
without Redis the table is re-read every 10 seconds). A test fails if a tier name appears in a
comparison in app code (tests/test_entitlements_guard.py).

Values: -1 = unlimited, 0 = not included; switches are 1 / 0. Each feature has an enforcement mode:
`enforce` (over the limit is refused), `observe` (watch only: nobody is refused, every would-be
refusal is recorded in plan_events) or `off` (not checked). The environment switch
PAKDATA_PLANS_MODE=observe|off can only weaken every feature, never strengthen one.
"""
from __future__ import annotations

import logging
import math
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException

from app import brand, db

log = logging.getLogger(__name__)

UNLIMITED = -1
KINDS = ("switch", "daily", "monthly", "per_minute", "ceiling")
MODES = ("off", "observe", "enforce")
VERSION_KEY = "plan:version"
_CHECK_EVERY = 2.0      # seconds between version checks in one process
_FALLBACK_TTL = 10.0    # without Redis: re-read the table this often


@dataclass(frozen=True)
class Feature:
    key: str
    name: str
    description: str
    kind: str
    unit: str | None
    section: str
    sort_order: int
    enforcement: str
    config: dict = field(default_factory=dict)

    def cfg(self, name: str, default: Any = None) -> Any:
        return (self.config or {}).get(name, default)


@dataclass(frozen=True)
class Tier:
    slug: str
    name: str
    tagline: str | None
    audience: str
    price_usd_month: float | None
    price_usd_year: float | None
    checkout: dict
    is_public: bool
    is_default: bool
    legacy_of: str | None
    sort_order: int
    is_archived: bool


@dataclass
class Table:
    version: int
    tiers: dict[str, Tier]
    features: dict[str, Feature]
    values: dict[tuple[str, str], int]
    grants: dict[str, dict[str, tuple[int, datetime | None]]]
    loaded_at: float

    def ordered_tiers(self) -> list[Tier]:
        return sorted(self.tiers.values(), key=lambda t: (t.sort_order, t.slug))

    def ordered_features(self) -> list[Feature]:
        return sorted(self.features.values(), key=lambda f: (f.sort_order, f.key))


_lock = threading.Lock()
_table: Table | None = None
_last_check = 0.0


def _redis():
    from app.security import get_redis

    return get_redis()


def _redis_version() -> int | None:
    try:
        v = _redis().get(VERSION_KEY)
        return int(v) if v is not None else None
    except Exception:  # noqa: BLE001 — Redis down: fall back to the time-based reload
        return None


def _load() -> Table:
    version = int((db.query_one("SELECT version FROM plan_settings WHERE id = 1") or {}).get("version") or 0)
    tiers = {
        r["slug"]: Tier(
            slug=r["slug"], name=r["name"], tagline=r.get("tagline"), audience=r["audience"],
            price_usd_month=float(r["price_usd_month"]) if r.get("price_usd_month") is not None else None,
            price_usd_year=float(r["price_usd_year"]) if r.get("price_usd_year") is not None else None,
            checkout=r.get("checkout") or {}, is_public=bool(r["is_public"]), is_default=bool(r["is_default"]),
            legacy_of=r.get("legacy_of"), sort_order=int(r["sort_order"]), is_archived=bool(r["is_archived"]))
        for r in db.query("SELECT * FROM plan_tiers")
    }
    features = {
        r["key"]: Feature(
            key=r["key"], name=r["name"], description=r.get("description") or "", kind=r["kind"],
            unit=r.get("unit"), section=r["section"], sort_order=int(r["sort_order"]),
            enforcement=r["enforcement"], config=r.get("config") or {})
        for r in db.query("SELECT * FROM plan_features WHERE NOT is_archived")
    }
    values = {(r["tier"], r["feature"]): int(r["value"])
              for r in db.query("SELECT tier, feature, value FROM plan_entitlements")}
    grants: dict[str, dict[str, tuple[int, datetime | None]]] = {}
    for r in db.query("SELECT user_id, feature, value, expires_at FROM plan_grants "
                      "WHERE expires_at IS NULL OR expires_at > now()"):
        grants.setdefault(str(r["user_id"]), {})[r["feature"]] = (int(r["value"]), r.get("expires_at"))
    try:
        _redis().set(VERSION_KEY, version, nx=True)
    except Exception:  # noqa: BLE001
        pass
    return Table(version=version, tiers=tiers, features=features, values=values, grants=grants,
                 loaded_at=time.monotonic())


def table() -> Table:
    """The plans table, cached in this process and reloaded when an admin saves."""
    global _table, _last_check
    now = time.monotonic()
    t = _table
    if t is not None and now - _last_check < _CHECK_EVERY:
        return t
    with _lock:
        t = _table
        if t is not None and now - _last_check < _CHECK_EVERY:
            return t
        _last_check = now
        v = _redis_version()
        stale = t is None or (v is not None and v != t.version) or (v is None and now - t.loaded_at > _FALLBACK_TTL)
        if stale:
            try:
                _table = _load()
            except Exception:  # noqa: BLE001 — keep the last good table; with none, the caller fails
                if t is None:
                    raise
                log.exception("entitlements: reload failed; keeping version %s", t.version)
        return _table  # type: ignore[return-value]


def invalidate() -> None:
    """Forget the cached table in this process (tests, and right after an admin save)."""
    global _table, _last_check
    with _lock:
        _table = None
        _last_check = 0.0


def bump_version(cur=None, by: str | None = None) -> int:
    """Increase the table's version (inside the admin save's transaction when `cur` is given) and tell
    every process. Returns the new version."""
    sql = ("UPDATE plan_settings SET version = version + 1, updated_at = now(), updated_by = %s "
           "WHERE id = 1 RETURNING version")
    if cur is not None:
        cur.execute(sql, (by,))
        new = int(cur.fetchone()["version"])
    else:
        new = int(db.query_one(sql, (by,))["version"])
    return new


def publish_version(new: int) -> None:
    try:
        _redis().set(VERSION_KEY, new)
    except Exception:  # noqa: BLE001 — processes fall back to the 10-second reload
        pass
    invalidate()


# ---- tiers -------------------------------------------------------------------------------------

def tier(slug: str) -> Tier | None:
    return table().tiers.get(slug)


def _audience(kind: str) -> list[Tier]:
    return [t for t in table().ordered_tiers() if t.audience == kind and not t.is_archived]


def visitor_tier() -> str:
    """The tier of someone with no account (the website's own pages)."""
    tiers = _audience("visitor")
    if not tiers:
        raise RuntimeError("plans table has no visitor tier")
    return tiers[0].slug


def default_tier() -> str:
    """Where a new sign-up lands."""
    for t in table().ordered_tiers():
        if t.is_default and not t.is_archived:
            return t.slug
    raise RuntimeError("plans table has no default tier")


def site_tiers() -> list[str]:
    """Tiers of the website's own key(s)."""
    return [t.slug for t in _audience("site")]


def public_tiers() -> list[Tier]:
    return [t for t in table().ordered_tiers() if t.is_public and not t.is_archived]


def sold_tiers() -> list[Tier]:
    """Public tiers with a price above zero (the ones checkout sells)."""
    return [t for t in public_tiers() if (t.price_usd_month or 0) > 0]


def tier_for(plan: str | None, row: dict | None = None) -> str | None:
    """The tier a stored user row acts as: users.plan, or its grandfathered copy (a tier whose
    legacy_of names it) while users.limits_version = 1 or users.legacy_free_until is in the future.
    users.legacy_tier says which copy; without it the first one applies. None when the plan isn't a live tier (no access)."""
    if not plan:
        return None
    t = table()
    base = t.tiers.get(plan)
    if base is None or base.is_archived:
        return None
    row = row or {}
    until = row.get("legacy_free_until")
    # legacy_free_until is the old free allowance: it only ever applies to the sign-up tier
    legacy = row.get("limits_version") == 1 or (base.is_default and until is not None and until >= date.today())
    if legacy:
        own = t.tiers.get(row.get("legacy_tier") or "")
        if own is not None and own.legacy_of == plan and not own.is_archived:
            return own.slug
        for cand in t.ordered_tiers():
            if cand.legacy_of == plan and not cand.is_archived:
                return cand.slug
    return plan


def display_name(slug: str) -> str:
    t = tier(slug)
    return t.name if t else slug


# ---- values ------------------------------------------------------------------------------------

def feature(key: str) -> Feature:
    f = table().features.get(key)
    if f is None:
        raise KeyError(f"unknown plan feature {key!r}")
    return f


def has_feature(key: str) -> bool:
    return key in table().features


def value(tier_slug: str, key: str, user_id: str | None = None) -> int:
    """The caller's value for one feature: their own grant if one is active, else the tier's cell
    (a missing cell = not included)."""
    t = table()
    if key not in t.features:
        raise KeyError(f"unknown plan feature {key!r}")
    if user_id:
        g = t.grants.get(str(user_id), {}).get(key)
        if g is not None and (g[1] is None or g[1] > datetime.now(tz=timezone.utc)):
            return g[0]
    return t.values.get((tier_slug, key), 0)


def limit_or_none(tier_slug: str, key: str, user_id: str | None = None) -> int | None:
    """A numeric value with unlimited as None."""
    v = value(tier_slug, key, user_id)
    return None if v < 0 else v


def on(tier_slug: str, key: str, user_id: str | None = None) -> bool:
    return value(tier_slug, key, user_id) != 0


_STRENGTH = {"off": 0, "observe": 1, "enforce": 2}


def mode(key: str) -> str:
    """The feature's enforcement mode, weakened (never strengthened) by PAKDATA_PLANS_MODE."""
    f = table().features.get(key)
    m = f.enforcement if f else "enforce"
    env = (os.getenv("PAKDATA_PLANS_MODE") or "").strip().lower()
    if env in _STRENGTH and _STRENGTH[env] < _STRENGTH[m]:
        return env
    return m


def enforced(key: str) -> bool:
    return mode(key) == "enforce"


def fmt(v: int | None, unit: str | None = None) -> str:
    if v is None or v < 0:
        return "unlimited"
    if unit == "years":
        return f"{v} year" if v == 1 else f"{v} years"
    return f"{v:,}"


def _better(a: int, b: int, kind: str) -> bool:
    """True when value a gives more than value b."""
    if kind == "switch":
        return a != 0 and b == 0
    if b < 0:
        return False
    return a < 0 or a > b


def next_tier_with(tier_slug: str, key: str) -> Tier | None:
    """The first public tier above this one that gives more of `key` (the upgrade message)."""
    t = table()
    cur = t.tiers.get(tier_slug)
    f = t.features.get(key)
    if f is None:
        return None
    base = t.values.get((tier_slug, key), 0)
    order = cur.sort_order if cur else -1
    # a grandfathered tier sits beside the tier it copies
    if cur and cur.legacy_of and cur.legacy_of in t.tiers:
        order = t.tiers[cur.legacy_of].sort_order
    for cand in public_tiers():
        if cand.sort_order <= order or cand.audience != "account":
            continue
        if _better(t.values.get((cand.slug, key), 0), base, f.kind):
            return cand
    return None


def upgrade_text(tier_slug: str, key: str) -> str:
    """'Upgrade at <site>/pricing: Developer gives 2,000 calls a day.' (or '' at the top)."""
    f = feature(key)
    nxt = next_tier_with(tier_slug, key)
    if nxt is None:
        return ""
    nv = table().values.get((nxt.slug, key), 0)
    cur = table().tiers.get(tier_slug)
    if cur is not None and cur.audience == "visitor" and (nxt.price_usd_month or 0) == 0:
        lead = f"Sign in free at {brand.SITE_HOST}/signup"
    else:
        lead = f"Upgrade at {brand.SITE_HOST}/pricing"
    if f.kind == "switch":
        return f"{lead}: {nxt.name} includes it."
    per = {"daily": " a day", "monthly": " a month", "per_minute": " a minute"}.get(f.kind, "")
    unit = f" {f.unit}" if f.unit and f.unit not in ("years",) else ""
    amount = "no limit" if nv < 0 else f"{fmt(nv, f.unit)}{unit}{per}"
    return f"{lead}: {nxt.name} gives {amount}."


# ---- checks ------------------------------------------------------------------------------------

# kind -> (HTTP status, error code). The codes are the ones the API has always documented
# (frontend/content/docs/errors-rate-limits.md); a feature's config can name its own (`error_code`,
# `status`), and every refusal also says which feature it was in the X-Plan-Feature header.
_DEFAULTS = {
    "switch": (403, "tier_forbidden"),
    "ceiling": (403, "tier_forbidden"),
    "daily": (429, "daily_limit"),
    "monthly": (402, "credits_exhausted"),
    "per_minute": (429, "rate_limited"),
}


@dataclass
class Decision:
    feature: str
    tier: str
    allowed: bool
    over: bool
    limit: int
    used: int | None = None
    requested: int | None = None
    status: int = 200
    code: str = ""
    message: str = ""
    retry_after: int | None = None

    @property
    def remaining(self) -> int | None:
        if self.limit < 0 or self.used is None:
            return None
        return max(self.limit - self.used, 0)

    def raise_if_refused(self, headers: dict[str, str] | None = None) -> None:
        if self.allowed:
            return
        h = {"X-Plan-Feature": self.feature, "X-Plan-Limit": fmt(self.limit).replace(",", "")}
        if self.retry_after is not None:
            h["Retry-After"] = str(self.retry_after)
        h.update(headers or {})
        exc = HTTPException(status_code=self.status, detail=self.message, headers=h)
        exc.error_code = self.code  # type: ignore[attr-defined]  # surfaced by the envelope handler
        raise exc


def seconds_to_utc_midnight() -> int:
    now = datetime.now(tz=timezone.utc)
    nxt = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    return max(int((nxt - now).total_seconds()), 1)


def _message(f: Feature, tier_slug: str, v: int, used: int | None, requested: int | None,
             retry_after: int | None) -> str:
    plan = display_name(tier_slug)
    up = upgrade_text(tier_slug, f.key)
    cur = tier(tier_slug)
    if cur is not None and cur.audience == "visitor":
        where = "without an account"
    else:
        where = f"on the {plan} plan"
    unit = f" {f.unit}" if f.unit and f.unit != "years" else ""
    if f.kind == "switch":
        text = f"{f.name} isn't included {where}."
    elif f.kind == "ceiling":
        need = f"; this needs {fmt(requested, f.unit)}" if requested is not None else ""
        text = f"{f.name}: {fmt(v, f.unit)}{unit} {where}{need}."
    elif f.kind == "per_minute":
        text = (f"Too many calls: {fmt(v)} a minute {where}. Wait {retry_after or 60} seconds.")
    elif f.kind == "monthly":
        text = f"{f.name}: all {fmt(v)}{unit} this month are used {where}; they reset on the 1st."
    else:
        text = f"{f.name}: all {fmt(v)}{unit} today are used {where}; they reset at 00:00 UTC."
    return f"{text} {up}".strip()


def check(tier_slug: str, key: str, *, used: int | None = None, amount: int = 1, requested: int | None = None,
          user_id: str | None = None, ip_hash: str | None = None, route: str | None = None,
          retry_after: int | None = None) -> Decision:
    """Decide one request against one feature.

    - switch: allowed when the value isn't 0;
    - ceiling: `requested` must be within the value;
    - daily / monthly / per_minute: `used` (before this request) + `amount` must be within the value.
    On watch only the request goes through and the would-be refusal is recorded; with the feature
    off nothing is checked."""
    f = feature(key)
    v = value(tier_slug, key, user_id)
    if f.kind == "switch":
        over = v == 0
    elif f.kind == "ceiling":
        over = requested is not None and v >= 0 and requested > v
    else:
        over = v >= 0 and (used or 0) + amount > v
    m = mode(key)
    d = Decision(feature=key, tier=tier_slug, allowed=True, over=over and m != "off", limit=v, used=used,
                 requested=requested)
    if not over or m == "off":
        return d
    record_event(tier_slug, key, m, v, (used or 0) + amount if f.kind in ("daily", "monthly", "per_minute")
                 else requested, user_id=user_id, ip_hash=ip_hash, route=route)
    if m == "observe":
        return d
    status, code = _DEFAULTS[f.kind]
    status = int(f.cfg("status", status))
    code = f.cfg("error_code", code)
    if retry_after is None and f.kind == "daily":
        retry_after = seconds_to_utc_midnight()
    d.allowed = False
    d.status = status
    d.code = code
    d.retry_after = retry_after
    d.message = _message(f, tier_slug, v, used, requested, retry_after)
    return d


def require(tier_slug: str, key: str, **kw) -> Decision:
    """check(), raising the refusal (403/429 with the next plan named) when it isn't allowed."""
    d = check(tier_slug, key, **kw)
    d.raise_if_refused()
    return d


# ---- events and usage --------------------------------------------------------------------------

def record_event(tier_slug: str, key: str, mode_: str, limit: int, used: int | None, *,
                 user_id: str | None = None, ip_hash: str | None = None, route: str | None = None) -> None:
    """One row per caller, feature and minute (best-effort; never fails a request)."""
    who = user_id or ip_hash or "anon"
    try:
        if not _redis().set(f"plan:ev:{who}:{key}", "1", nx=True, ex=60):
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        db.execute("INSERT INTO plan_events (user_id, ip_hash, tier, feature, mode, limit_value, used, route) "
                   "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                   (user_id or None, ip_hash or None, tier_slug, key, mode_, limit, used, (route or "")[:200]))
    except Exception:  # noqa: BLE001
        log.debug("entitlements: event not recorded", exc_info=True)


def note_usage(user_id: str | None, key: str, used: int, day: date | None = None) -> None:
    """Copy a live counter (Redis) into plan_usage, at most once a minute per person and feature."""
    if not user_id:
        return
    try:
        if not _redis().set(f"plan:use:{user_id}:{key}", "1", nx=True, ex=60):
            return
        db.execute("INSERT INTO plan_usage (day, user_id, feature, used) VALUES (%s, %s, %s, %s) "
                   "ON CONFLICT (day, user_id, feature) DO UPDATE SET used = GREATEST(plan_usage.used, EXCLUDED.used)",
                   (day or datetime.now(tz=timezone.utc).date(), user_id, key, int(used)))
    except Exception:  # noqa: BLE001
        log.debug("entitlements: usage not copied", exc_info=True)


# ---- large answers -----------------------------------------------------------------------------

def count_rows(payload: Any, depth: int = 0) -> int:
    """Rows in an answer: the records (objects) inside its lists, at any depth up to 4, or the length
    of a list of plain values. `data: [...]` of 600 funds is 600 rows; a page-shaped answer counts
    every record in every list it carries."""
    if depth > 4:
        return 0
    if isinstance(payload, list):
        if not payload:
            return 0
        if all(not isinstance(x, (dict, list)) for x in payload):
            return len(payload) if depth > 0 else len(payload)
        n = 0
        for x in payload:
            if isinstance(x, dict):
                n += 1 + sum(count_rows(v, depth + 1) for v in x.values() if isinstance(v, (list, dict)))
            elif isinstance(x, list):
                n += count_rows(x, depth + 1)
        return n
    if isinstance(payload, dict):
        return sum(count_rows(v, depth + 1) for v in payload.values() if isinstance(v, (list, dict)))
    return 0


def request_weight(tier_slug: str, rows: int, user_id: str | None = None) -> int:
    """How many calls an answer of `rows` rows counts as (at least 1)."""
    if not has_feature("api_rows_per_call") or mode("api_rows_per_call") == "off":
        return 1
    per = value(tier_slug, "api_rows_per_call", user_id)
    if per <= 0 or rows <= per:
        return 1
    w = math.ceil(rows / per)
    if mode("api_rows_per_call") == "observe":
        record_event(tier_slug, "api_rows_per_call", "observe", per, rows, user_id=user_id)
        return 1
    return w


# ---- what customers and the website read ---------------------------------------------------------

def matrix(public_only: bool = True) -> dict:
    """The table as data: tiers, features and every value (the pricing page, /v1/plans, the site)."""
    t = table()
    tiers = [x for x in t.ordered_tiers() if not x.is_archived]
    feats = [f for f in t.ordered_features() if not (public_only and f.cfg("admin_only"))]
    return {
        "version": t.version,
        "tiers": [{"slug": x.slug, "name": x.name, "tagline": x.tagline, "audience": x.audience,
                   "price_usd_month": x.price_usd_month, "price_usd_year": x.price_usd_year,
                   "is_public": x.is_public, "is_default": x.is_default, "legacy_of": x.legacy_of,
                   "sort_order": x.sort_order} for x in tiers],
        "features": [{"key": f.key, "name": f.name, "description": f.description, "kind": f.kind,
                      "unit": f.unit, "section": f.section, "sort_order": f.sort_order,
                      "enforcement": f.enforcement, "public": bool(f.cfg("public")),
                      "public_name": f.cfg("public_name"), "display_only": bool(f.cfg("display_only"))}
                     for f in feats],
        "values": {x.slug: {f.key: t.values.get((x.slug, f.key), 0) for f in feats} for x in tiers},
    }
