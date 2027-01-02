"""easydata_sync — pull configured series from the SBP EasyData API.

EasyData is the free public backbone for Pakistan economic/banking/payments data
(easydata.sbp.org.pk). The series to sync are declared in
ingestion/easydata_series.json (expand with ingestion/discover_easydata.py) and
mapped to PakData catalog ids.

Design (fixes #5, #6):
  - Per-series pipeline: fetch one series -> archive -> parse -> validate ->
    upsert, committing after each. A crash mid-run loses only the in-flight
    series, and a restart skips series already up to date.
  - Quota gate: a persisted QuotaCounter enforces the 2000/day, 250/hour key
    limits across restarts; when the daily budget is exhausted the run stops
    cleanly and is marked 'partial' (not failed).
  - Cheap incremental: instead of re-pulling every series, group by parent
    dataset and call dataset/{code}/meta ONCE per dataset to read each series'
    Last Refresh Date; only series that advanced get a data call. SBP moves that date
    before it serves the rows behind it, so an advanced dataset is probed first and a
    series is only marked done once its new rows are in (see `SETTLE_DAYS`).
  - --limit N caps series per run for controlled backfills.

The API key is read from EASYDATA_API_KEY (never stored in the repo); it is
redacted from any error text before it is persisted or alerted.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Callable
from urllib.parse import quote

from app import db
from ingestion import alerting, storage
from ingestion.discover_easydata import parse_dataset_meta
from ingestion.easydata_config import EasyDataSeries, by_easydata_key, load_series
from ingestion.easydata_dates import one_per_period
from ingestion.framework import IngestionJob, Record
from ingestion.quota import QuotaCounter, QuotaPool

API_BASE = "https://easydata.sbp.org.pk/api/v1/series"

# SBP's data API cannot serve a series whose code holds '&' (TS_GP_BS_SNWALFR_Q.S&NWALR0010 …, 54
# series): '%26' answers 404, a raw '&' is refused by SBP's firewall ("Access Denied"), and
# '%2526' / dropping the '&' answer 404 too (checked 2026-11-28; the dataset's meta lists them
# fine). Pulling them only spent 54 calls a run on 404s, so they are left out until SBP fixes it.
_UNROUTABLE = re.compile(r"&")


def unroutable(s: EasyDataSeries) -> bool:
    return bool(_UNROUTABLE.search(s.easydata_key))


def spacer(s: EasyDataSeries) -> bool:
    """A blank row of SBP's table, published as a series named '.'. `db.init` gives it no catalog
    row, so every run asked for five of them and threw the answers away as "not in catalog"."""
    return not (s.name or "").strip(" .")


DATASET_META_URL = "https://easydata.sbp.org.pk/api/v1/dataset/{code}/meta"
INCREMENTAL_OVERLAP_DAYS = 40
CALL_SPACING_SECONDS = 0.4
DEFAULT_QUOTA_PATH = os.getenv("EASYDATA_QUOTA_PATH", "./data/easydata_quota.json")

# Each EasyData call is ~3s (slow upstream), and a run is hour-capped at ~675 calls,
# so a SERIAL run takes ~35 min — the binding constraint is wall-clock/CI-minutes, not
# the daily quota (we use ~22% of it). Fetching a few series in parallel cuts a run to
# minutes, so we can run more often and actually spend the quota. Default 1 = the proven
# serial path; the workflow opts into >1. The per-key rate cap is still enforced (the
# quota gate is serialized under a lock), so concurrency never exceeds the rate limit —
# it just stops idling between calls.
EASYDATA_CONCURRENCY = max(1, int(os.getenv("EASYDATA_CONCURRENCY", "1")))

# Wall-clock budget for one run. If EasyData's server is slow/erroring (503s + 30s
# timeouts, which it periodically is), the ~226-dataset meta sweep can grind for hours
# and blow past the GHA job timeout — the run then gets KILLED mid-sweep, never writes a
# terminal status, and leaves a zombie 'running' row that stuck_run_check reaps 12h later
# (with an alert). This deadline makes the run stop CLEANLY as 'partial' well before the
# runner timeout, so it always finishes with a terminal status. Default 20 min (GHA job
# timeout is 30/60 min → comfortable headroom).
RUN_BUDGET_SECONDS = int(os.getenv("EASYDATA_RUN_BUDGET_SECONDS", "1200"))

# Flagship-first: a run is quota-/time-capped and usually stops 'partial' long
# before the ~22.6k-series backlog is drained. Pull the economically-visible
# modules FIRST so forex/monetary/CPI (the series users and the landing tape see)
# refresh every run, even while the long tail drains behind them over days. Lower
# number = higher priority; everything unlisted sorts last (9).
_MODULE_PRIORITY = {
    # The visible flagships first, then the modules that are currently stale AND still
    # have a source backlog to pull (debt/social/public-finance) — ahead of external's
    # huge long-tail, whose module is already fresh (its newest series are current; the
    # ~10k behind ones are low-value deep history). This drains the stale-module
    # backlogs (small: ~1.4k series) within a run or two instead of weeks behind external.
    "forex": 0, "monetary": 1, "prices": 2,
    "debt": 3, "social": 4, "public-finance": 5,
    "external": 6, "real": 7,
}


def _module_priority(s: EasyDataSeries) -> int:
    return _MODULE_PRIORITY.get(s.module, 9)


_FLAGSHIP_PRIORITY = 2  # forex, monetary, prices: meta-checked first on every run


# SBP moves a dataset's Last Refresh Date hours before its API serves the rows behind it. The sync
# used to pull in between, get back only the months it already had (2026-12-02: 216 series, 432
# rows, none new), store the new date as "done", and never ask again until SBP's next refresh a
# month later. 8% of the new points of Oct-Dec 2026 came in through the nightly dq-verify instead,
# up to 27 days late; the November average USD rate was missing for three weeks. So for this many
# days after the date moved, a live series counts as done only when the pull brought a newer point.
SETTLE_DAYS = 3
# Live members pulled first in a dataset whose date moved within SETTLE_DAYS: if none of them got a
# newer point the rows aren't served yet, and the rest wait for the next run (3 calls, not 2,000).
PROBES = 3
# A member this many days behind its dataset's newest point no longer gets new rows.
_LIVE_DAYS = {"annual": 800}
_LIVE_DAYS_DEFAULT = 130
_PKT = timezone(timedelta(hours=5))


def settled(refresh: str | date | None, today: date) -> bool:
    """Whether a Last Refresh Date is old enough that the rows behind it are served. Pure."""
    return refresh is None or (today - _parse_date(str(refresh))).days >= SETTLE_DAYS


def live_members(members: list[EasyDataSeries], last_dates: dict[str, date | None]) -> list[EasyDataSeries]:
    """The members of one dataset that still get new points, those at its newest date first. Pure."""
    dated = [(last_dates[m.id], m) for m in members if last_dates.get(m.id)]
    if not dated:
        return []
    newest = max(d for d, _ in dated)
    live = [(d, m) for d, m in dated
            if (newest - d).days <= _LIVE_DAYS.get(m.frequency, _LIVE_DAYS_DEFAULT)]
    return [m for _, m in sorted(live, key=lambda x: x[0], reverse=True)]


def split_probes(members: list[EasyDataSeries], last_dates: dict[str, date | None]
                 ) -> tuple[list[EasyDataSeries], list[EasyDataSeries]]:
    """(probes, held) for a dataset whose refresh date moved within SETTLE_DAYS. The probes are
    spread over the members at the dataset's newest date, in case one of them alone is unusual.
    With no stored points to compare against, nothing can be probed: everything is pulled. Pure."""
    live = live_members(members, last_dates)
    if not live:
        return members, []
    top = [m for m in live if last_dates[m.id] == last_dates[live[0].id]]
    step = max(1, (len(top) - 1) // (PROBES - 1))
    probes = {m.id for m in (top[::step][:PROBES - 1] + top[-1:])}
    return [m for m in members if m.id in probes], [m for m in members if m.id not in probes]


def _sweep_order(priority: int, last_checked: datetime | None) -> tuple:
    """Meta-sweep order of a dataset: flagship modules first (by priority), then every
    other dataset least-recently checked first (never-checked first). Pure."""
    if priority <= _FLAGSHIP_PRIORITY:
        return (0, priority, 0.0)
    return (1, 0, last_checked.timestamp() if last_checked else 0.0)


def _today() -> date:
    """Today in Pakistan: SBP's refresh dates are PKT, the runner's clock is UTC."""
    return datetime.now(_PKT).date()


def _load_api_keys() -> list[str]:
    """EasyData API keys in rotation order: EASYDATA_API_KEYS (comma- or
    whitespace-separated) plus EASYDATA_API_KEY. Both are merged, so a new key can be
    added as the single-key secret without rewriting the list secret (GitHub secrets
    are write-only). Blanks and duplicates removed, order preserved."""
    raw = f"{os.getenv('EASYDATA_API_KEYS') or ''},{os.getenv('EASYDATA_API_KEY') or ''}"
    seen: set[str] = set()
    keys: list[str] = []
    for k in re.split(r"[,\s]+", raw.strip()):
        k = k.strip()
        if k and k not in seen:
            seen.add(k)
            keys.append(k)
    return keys


class QuotaExhausted(Exception):
    """Every EasyData key is rate-limited (429) or out of budget. Raised so the
    run stops cleanly and is marked 'partial' — never crashing the whole job (which
    used to happen when a 429 during the dataset meta-check sweep went uncaught)."""


def _is_rate_limited(exc: Exception) -> bool:
    """True for an EasyData HTTP 429 (curl_cffi raises 'HTTP Error 429: ')."""
    return "429" in str(exc)


def _is_unauthorized(exc: Exception) -> bool:
    """True for an EasyData HTTP 401 — an expired or invalid API key. When this
    happens ingestion silently degrades to 0 rows, so we surface it as an alert."""
    return "401" in str(exc)


# A key is retired for the rest of the run after this many 401s in a row (no success with it
# in between). Two, not one, so a single series EasyData refuses for its own reasons can't
# retire a good key; a dead key still costs only two calls instead of its whole hourly budget.
_RETIRE_AFTER_401S = 2
_RETIRE_SECONDS = 30 * 86400.0


def unauthorized_note(dead_positions: list[int], n_keys: int) -> str | None:
    """The run's error text when keys answered 401: which ones (1-based position in
    EASYDATA_API_KEYS + EASYDATA_API_KEY, never the key) and what to do. Pure."""
    if not dead_positions:
        return None
    which = ", ".join(f"#{p}" for p in sorted(dead_positions))
    return (f"EasyData key {which} of {n_keys} rejected (401) and skipped for this run — "
            "mint a replacement on the EasyData portal and update EASYDATA_API_KEYS in "
            "amaanjbutt/pakdata-ingest (+ EASYDATA_KEY_EXPIRIES in the VPS .env)")


def outage_note(asked: int, errors: list[str]) -> str | None:
    """The run's error text when the source refused every dataset check, or None. On 2026-12-24
    SBP answered 404 to all 219 checks: the one series pulled without a check decides the run's
    status, so it would have read `success` had that one been served. Pure."""
    if not asked or len(errors) < asked:
        return None
    return f"EasyData refused all {asked} dataset checks, nothing was updated: {errors[-1]}"


# ---- pure parsing (unchanged) -----------------------------------------------

def _col_index(columns: list[str], name: str) -> int:
    for i, c in enumerate(columns):
        if c.strip().lower() == name.strip().lower():
            return i
    raise ValueError(f"EasyData response missing column {name!r}; got {columns}")


def _parse_value(raw: str | float | None) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "")
    if s == "" or s.upper() in {"NA", "N/A", "-"}:
        return None
    return float(s)


def _parse_date(raw: str) -> date:
    return datetime.strptime(str(raw).strip()[:10], "%Y-%m-%d").date()


# Fallback for payloads that aren't valid JSON: SBP writes free-text status comments with
# unescaped quotes ('... missing "MIS" due to trimmed inflation ...', the CPI 12-month
# moving-average series), which broke every pull of those series. The first five fields
# of a row (dataset name, series key, series name, date, value) never carry quotes.
_ROW_FALLBACK = re.compile(
    r'\[\s*"[^"]*"\s*,\s*"(?P<key>[^"]*)"\s*,\s*"[^"]*"\s*,\s*"(?P<date>\d{4}-\d{2}-\d{2})[^"]*"'
    r'\s*,\s*(?:"(?P<sval>[^"]*)"|(?P<nval>-?[\d.eE+-]+|null))')
_STANDARD_COLUMNS = ["Dataset Name", "Series Key", "Series Name", "Observation Date", "Observation Value"]


def easydata_rows(text: str) -> list[tuple[str, str, str | None]]:
    """[(series_key, date, raw value)] from an EasyData series-data payload. Empty rows
    (a discontinued key returns `"rows": [[]]`) are skipped; a payload that isn't valid
    JSON is read row by row with `_ROW_FALLBACK`. Pure."""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        head = text[:400]
        if not all(f'"{c}"' in head for c in _STANDARD_COLUMNS):
            raise
        out = []
        for m in _ROW_FALLBACK.finditer(text):
            v = m.group("sval") if m.group("sval") is not None else m.group("nval")
            out.append((m.group("key").strip(), m.group("date"), None if v == "null" else v))
        if not out:
            raise
        return out
    columns = payload["columns"]
    key_idx = _col_index(columns, "Series Key")
    date_idx = _col_index(columns, "Observation Date")
    val_idx = _col_index(columns, "Observation Value")
    need = max(key_idx, date_idx, val_idx)
    return [(str(r[key_idx]).strip(), r[date_idx], r[val_idx])
            for r in payload.get("rows", []) if len(r) > need]


def parse_easydata_json(text: str) -> list[Record]:
    """Parse an EasyData series-data JSON payload into catalog-mapped records.
    Rows are mapped to catalog ids via the 'Series Key' column; unknown keys are
    skipped; a month SBP lists under two days is one record (`easydata_dates`).
    Pure — no DB/network."""
    mapping = by_easydata_key()
    points: dict[str, list[tuple[date, float | None]]] = {}
    for key, d, v in easydata_rows(text):
        if key in mapping:
            points.setdefault(key, []).append((_parse_date(d), _parse_value(v)))
    return [Record(mapping[key].id, d, v, {})
            for key, pts in points.items()
            for d, v in one_per_period(key, mapping[key].frequency, pts)[0].items()]


class EasyDataSyncJob(IngestionJob):
    name = "easydata_sync"
    source = "SBP"

    def __init__(self, quota_path: str | None = DEFAULT_QUOTA_PATH) -> None:
        self.api_keys = _load_api_keys()
        # First key is the default/fallback for single-counter paths and redaction.
        self.api_key = self.api_keys[0] if self.api_keys else None
        self.quota_path = quota_path
        # Dedup the "API key rejected (401)" alert to once per run (a fresh
        # process/run resets it) so an expired key can't email per series.
        self._alerted_401 = False
        # Keys retired this run for answering 401 (1-based positions), for the run's error.
        self._dead_keys: set[int] = set()
        # Set per run by `_select_incremental`: see SETTLE_DAYS.
        self._last_dates: dict[str, date | None] = {}
        self._live: set[str] = set()
        self._held: dict[str, tuple[list[EasyDataSeries], list[EasyDataSeries]]] = {}
        self._extended: set[str] = set()
        # Dataset checks asked and refused this run, and the last series that failed: see outage_note.
        self._sweep_asked = 0
        self._sweep_errors: list[str] = []
        self._last_failure: str | None = None

    # ---- helpers ------------------------------------------------------------

    def _start_date(self, s: EasyDataSeries, backfill: bool) -> str:
        if backfill:
            return s.backfill_start
        row = db.query_one(
            "SELECT max(obs_date) AS d FROM observations WHERE series_id = %s", (s.id,)
        )
        last = row["d"] if row else None
        return s.backfill_start if last is None else (last - timedelta(days=INCREMENTAL_OVERLAP_DAYS)).isoformat()

    # Per-frequency freshness grace: a series with observations reaching within
    # this many days of today is treated as already fully backfilled (one backfill
    # call pulls the whole history, so "recent data present" == "complete").
    _BACKFILL_GRACE_DAYS = {
        "daily": 7, "weekly": 16, "monthly": 45, "quarterly": 130,
        "annual": 400, "irregular": 60,
    }

    @staticmethod
    def _with_db_state(series: list[EasyDataSeries]) -> list[EasyDataSeries]:
        """Overlay what the database knows onto the static config.

        `easydata_series.json` is a snapshot: its `easydata_last_refresh` never moves and
        almost every entry says module "economic". Comparing EasyData's refresh date with
        the snapshot re-selected every series of an advanced dataset on every run (the DB
        value written by `_update_refresh` was never read back), and with one shared
        priority the file order decided who got the 450-series budget — the confidence
        surveys (module social in the DB) went unpulled from Aug-2026. Take the DB's
        refresh date (the later of the two) and the DB's module.

        A catalog row with no refresh date has never been pulled into this database, so the
        snapshot's date says nothing about it: it is cleared, and the series is pulled as soon
        as its dataset is meta-checked. (The 368 rows `seed_missing_easydata_catalog` added on
        2026-11-13 carry no date; their snapshot dates — 2022-12-28 for the fiscal tables, say —
        equal SBP's, so they read as up to date and were never pulled.)"""
        rows = db.query(
            "SELECT id, module, easydata_last_refresh FROM series WHERE id = ANY(%(ids)s)",
            {"ids": [s.id for s in series]},
        )
        known = {r["id"]: r for r in rows}
        out: list[EasyDataSeries] = []
        for s in series:
            r = known.get(s.id)
            if r is None:
                out.append(s)
                continue
            db_ref = r.get("easydata_last_refresh")
            ref = s.easydata_last_refresh
            if db_ref is None:
                ref = None  # never pulled here
            elif ref is None or str(db_ref) > str(ref):
                ref = str(db_ref)
            out.append(replace(s, module=r.get("module") or s.module, easydata_last_refresh=ref))
        return out

    def _select_backfill(self, series: list[EasyDataSeries]) -> list[EasyDataSeries]:
        """Pick series a backfill still needs, skipping ones already fresh. One bulk
        query, not N. **Never-fetched series are returned first**, so a rate-limited
        or restarted backfill spends its scarce quota acquiring data we don't have
        yet rather than re-pulling stale-but-present series."""
        rows = db.query(
            "SELECT series_id, max(obs_date) AS d FROM observations "
            "WHERE series_id = ANY(%(ids)s) GROUP BY series_id",
            {"ids": [s.id for s in series]},
        )
        latest = {r["series_id"]: r["d"] for r in rows}
        today = date.today()
        no_data: list[EasyDataSeries] = []
        stale_present: list[EasyDataSeries] = []
        for s in series:
            d = latest.get(s.id)
            if d is None:
                no_data.append(s)  # highest priority: we have nothing for this series
                continue
            grace = self._BACKFILL_GRACE_DAYS.get(s.frequency, 60)
            if (today - d).days <= grace:
                continue  # already up to date; nothing a backfill would add
            stale_present.append(s)
        return no_data + stale_present

    def _data_url(self, s: EasyDataSeries, backfill: bool, api_key: str | None = None) -> str:
        start = self._start_date(s, backfill)
        # The key is one path segment, percent-encoded. (Codes with '&' — the 54
        # 'S&NWALR…' lending-rate series — can't be fetched at all: see `unroutable`.)
        key = quote(s.easydata_key, safe="")
        return (
            f"{API_BASE}/{key}/data?api_key={api_key or self.api_key}"
            f"&start_date={start}&end_date={date.today().isoformat()}&format=json"
        )

    def _http_get_rotating(self, quota, build_url: Callable[[str], str]) -> bytes:
        """GET build_url(active_key), rotating keys on a 429. On a rate-limit the
        active key is penalized (skipped until its cooldown) and the call retried on
        the next key that still has budget. Raises QuotaExhausted when no key can
        serve it, so the caller stops cleanly (partial) instead of crashing.

        Non-429 errors propagate unchanged (the per-series/per-dataset handlers skip
        them). Each attempt is one recorded quota call."""
        last_exc: Exception | None = None
        for _ in range(max(1, len(self.api_keys))):
            key = getattr(quota, "api_key", None) or self.api_key
            quota.record()
            try:
                return self.http_get(build_url(key))
            except Exception as exc:  # noqa: BLE001
                unauthorized = _is_unauthorized(exc)
                if unauthorized:
                    self._note_dead_key(key, exc)
                if not (_is_rate_limited(exc) or unauthorized):
                    raise
                last_exc = exc
                penalize = getattr(quota, "penalize", None)
                if penalize:
                    # 429: retire the key for the hour. 401: the key is expired/invalid —
                    # retire it for the rest of the run (30 days) and keep going on the others.
                    penalize(_RETIRE_SECONDS if unauthorized else 3600.0)
                if not quota.allow():  # no other key has budget -> stop cleanly
                    raise QuotaExhausted(self.redact(str(exc))) from exc
        raise QuotaExhausted(self.redact(str(last_exc)) if last_exc else "quota exhausted")

    def _key_position(self, key: str | None) -> int | None:
        try:
            return self.api_keys.index(key) + 1
        except (ValueError, AttributeError):
            return None

    def _note_dead_key(self, key: str | None, exc: Exception) -> None:
        """Record a key that answered 401 (for the run's error) and alert once per run."""
        pos = self._key_position(key)
        if pos is not None:
            if getattr(self, "_dead_keys", None) is None:
                self._dead_keys = set()
            self._dead_keys.add(pos)
        if not self._alerted_401:
            self._alerted_401 = True
            alerting.alert(
                f"{self.name}: EasyData API key rejected (401)",
                (unauthorized_note([pos] if pos else [], len(self.api_keys)) or
                 "An EasyData API key returned 401.") + " " + self.redact(str(exc)),
            )

    def _fetch_dataset_meta(self, code: str, quota) -> dict[str, str | None]:
        """dataset/{code}/meta -> {series_key: last_refresh_date}. One call covers
        every series in the dataset. Rotates keys on a 429."""
        content = self._http_get_rotating(
            quota, lambda key: DATASET_META_URL.format(code=code) + f"?api_key={key}&format=json"
        )
        entries = parse_dataset_meta(content.decode("utf-8", errors="replace"), code)
        # Pace the meta scan too (not just data pulls) — 200+ back-to-back meta
        # calls otherwise burst past EasyData's rate limit and get 429'd.
        time.sleep(CALL_SPACING_SECONDS)
        return {e["easydata_key"]: e["easydata_last_refresh"] for e in entries}

    def _update_refresh(self, series_id: str, refresh: str | None) -> None:
        if refresh:
            db.execute("UPDATE series SET easydata_last_refresh=%s WHERE id=%s", (refresh, series_id))

    def _mark_done(self, s: EasyDataSeries, records: list[Record], refresh: str | None) -> None:
        """Store `refresh` as done for `s`, unless the pull came back without the new rows while
        the date is still younger than SETTLE_DAYS: then the series stays selected and the next
        run asks again."""
        newest = max((r.obs_date for r in records), default=None)
        before = self._last_dates.get(s.id)
        if newest is not None and (before is None or newest > before):
            self._extended.add(s.id)
        elif s.id in self._live and not settled(refresh, _today()):
            return
        self._update_refresh(s.id, refresh)

    def _released(self) -> list[EasyDataSeries]:
        """The held members of every dataset whose probes brought a newer point."""
        out = [s for probes, held in self._held.values()
               if any(p.id in self._extended for p in probes) for s in held]
        waiting = [code for code, (probes, _) in self._held.items()
                   if not any(p.id in self._extended for p in probes)]
        if waiting:
            logging.getLogger("pakdata.ingest").info(
                "%s: refresh date moved but no new rows yet, asking again next run: %s",
                self.name, ", ".join(sorted(waiting)))
        out.sort(key=_module_priority)
        return out

    def _select_incremental(
        self, series: list[EasyDataSeries], quota: QuotaCounter,
        deadline: float | None = None,
    ) -> tuple[list[EasyDataSeries], dict[str, str | None]]:
        """Pick only series whose source Last Refresh Date advanced. Series without
        a known dataset code can't be cheap-checked and are always included.

        Stops the meta sweep at `deadline` (wall-clock) so a slow/erroring EasyData
        server can't hang the whole run — we pull whatever advanced datasets we found."""
        to_pull: list[EasyDataSeries] = []
        refresh_map: dict[str, str | None] = {}
        self._last_dates = self._stored_last_dates()
        self._live, self._held, self._extended = set(), {}, set()
        by_code: dict[str, list[EasyDataSeries]] = defaultdict(list)
        for s in series:
            (by_code[s.easydata_dataset_code].append(s)
             if s.easydata_dataset_code else to_pull.append(s))
        # Meta-check flagship datasets first, so their series enter `to_pull` even if
        # the sweep is cut short by the quota gate; then everything else least-recently
        # checked first. (A strict module order let every run's sweep stop before the
        # same tail datasets — the SCRA daily flows and BOP-by-country went unchecked,
        # and so unpulled, from mid-July to October 2026.)
        last_checked = self._dataset_checks()
        ordered = sorted(by_code.items(), key=lambda kv: _sweep_order(
            min(_module_priority(s) for s in kv[1]), last_checked.get(kv[0])))
        checked: list[str] = []
        self._sweep_errors = []
        try:
            self._sweep(ordered, quota, deadline, to_pull, refresh_map, checked)
        finally:
            self._record_dataset_checks(checked)
            self._sweep_asked = len(checked) + len(self._sweep_errors)
        # Flagship modules (forex/monetary/CPI) pulled before the quota cap is hit.
        to_pull.sort(key=_module_priority)  # stable: preserves order within a priority
        return to_pull, refresh_map

    @staticmethod
    def _stored_last_dates() -> dict[str, date | None]:
        return {r["id"]: r["last_date"] for r in db.query(
            "SELECT id, last_date FROM series WHERE easydata_dataset_code IS NOT NULL")}

    @staticmethod
    def _dataset_checks() -> dict[str, datetime]:
        db.execute("CREATE TABLE IF NOT EXISTS easydata_dataset_checks "
                   "(code TEXT PRIMARY KEY, checked_at TIMESTAMPTZ NOT NULL)")
        return {r["code"]: r["checked_at"] for r in db.query("SELECT code, checked_at FROM easydata_dataset_checks")}

    @staticmethod
    def _record_dataset_checks(codes: list[str]) -> None:
        if not codes:
            return
        with db.connection() as conn, conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO easydata_dataset_checks (code, checked_at) VALUES (%s, now()) "
                "ON CONFLICT (code) DO UPDATE SET checked_at = now()", [(c,) for c in codes])

    def _sweep(self, ordered, quota, deadline, to_pull, refresh_map, checked) -> None:
        for code, members in ordered:
            if deadline is not None and time.time() > deadline:
                logging.getLogger("pakdata.ingest").warning(
                    "%s: meta sweep hit time budget — pulling what advanced so far", self.name)
                break  # slow/erroring source; don't hang past the runner timeout
            if not quota.allow():
                break  # out of budget for meta checks; pull what we already have
            try:
                meta = self._fetch_dataset_meta(code, quota)
            except QuotaExhausted:
                break  # every key is 429'd — stop the sweep, pull what we found
            except Exception as exc:  # one dataset's meta failing must not abort the sweep
                logging.getLogger("pakdata.ingest").warning(
                    "%s: meta check failed for dataset %s (%s)",
                    self.name, code, self.redact(str(exc)),
                )
                self._sweep_errors.append(self.redact(str(exc)))
                continue
            advanced: list[EasyDataSeries] = []
            for s in members:
                latest = meta.get(s.easydata_key)
                refresh_map[s.easydata_key] = latest
                stored = s.easydata_last_refresh
                if latest is None or stored is None:
                    to_pull.append(s)
                elif str(latest) > str(stored):
                    (to_pull if settled(latest, _today()) else advanced).append(s)
            if advanced:
                self._live.update(m.id for m in live_members(members, self._last_dates))
                probes, held = split_probes(advanced, self._last_dates)
                to_pull.extend(probes)
                if held:
                    self._held[code] = (probes, held)
            checked.append(code)

    def _pull_one(
        self, s: EasyDataSeries, quota: QuotaCounter, backfill: bool, latest_refresh: str | None
    ) -> int:
        """Fetch + archive + parse + validate + upsert a single series. Rotates keys on a 429."""
        content = self._http_get_rotating(quota, lambda key: self._data_url(s, backfill, key))
        storage.archive(self.source, self.name, date.today(), f"{s.id}.json", content)
        records = parse_easydata_json(content.decode("utf-8", errors="replace"))
        n = self.upsert(self.validate(records))
        self._mark_done(s, records, latest_refresh)
        time.sleep(CALL_SPACING_SECONDS)
        return n

    def _process_series(
        self,
        series_list: list[EasyDataSeries],
        quota: QuotaCounter,
        process_one: Callable[[EasyDataSeries], int],
        deadline: float | None = None,
    ) -> tuple[str, int, int]:
        """Loop series honoring the quota gate. Returns (status, rows, processed).
        Pure control flow — process_one does the IO — so it is unit-testable.

        One series failing (a source 500, a bad code, a transient DNS flap) must
        never abort a multi-thousand-series backfill: it is logged and skipped, so
        the run keeps going and the failed series is simply retried next run."""
        total = processed = failed = 0
        partial = False
        for s in series_list:
            if deadline is not None and time.time() > deadline:
                partial = True
                break  # stop cleanly at the time budget (don't hang past runner timeout)
            if not quota.allow():
                partial = True
                break
            try:
                total += process_one(s)
                processed += 1
            except QuotaExhausted:
                partial = True
                break  # every key is 429'd — stop cleanly and resume next run
            except Exception as exc:  # noqa: BLE001
                failed += 1
                self._last_failure = self.redact(str(exc))
                logging.getLogger("pakdata.ingest").warning(
                    "%s: skipping series %s (%s)", self.name, getattr(s, "id", s),
                    self.redact(str(exc)),
                )
        if failed and not processed:
            status = "failed" if not partial else "partial"
        elif partial:
            status = "partial"
        elif processed:
            status = "success"
        else:
            status = "no_new_data"
        return status, total, processed

    def _process_series_concurrent(
        self,
        series_list: list[EasyDataSeries],
        quota,
        backfill: bool,
        refresh_map: dict[str, str | None],
        workers: int,
        deadline: float | None = None,
    ) -> tuple[str, int, int]:
        """Same contract as _process_series, but fetches up to `workers` series in
        parallel. The slow part is the ~3s HTTP round-trip; parse/upsert are fast and
        the psycopg pool (max_size=10) is thread-safe, so only the quota bookkeeping
        needs a lock. The per-key rate cap is therefore still honoured — concurrency
        just removes the idle time between sequential calls.

        Relies on EASYDATA_QUOTA_NOSLEEP (set on the runner) so a capped quota returns
        False instead of sleeping while holding the lock."""
        qlock = threading.Lock()
        stop = threading.Event()
        agg = {"rows": 0, "processed": 0, "failed": 0, "stopped": False}
        alock = threading.Lock()
        log = logging.getLogger("pakdata.ingest")
        # Consecutive 401s per key (guarded by qlock). Before 2026-11-12 a 401 here was an
        # ordinary per-series failure, so a dead key kept being handed out until its whole
        # hourly budget was spent: every run since early November skipped 225 series on
        # one rejected key, and still finished `success`.
        strikes: dict[str, int] = {}

        def count_401(key: str, exc: Exception) -> None:
            """Count a 401 against `key`; retire it for the run at _RETIRE_AFTER_401S."""
            with qlock:
                strikes[key] = strikes.get(key, 0) + 1
                dead = strikes[key] == _RETIRE_AFTER_401S
                if dead:
                    retire = getattr(quota, "penalize_key", None)
                    if retire:
                        retire(key, _RETIRE_SECONDS)
            if dead:
                log.warning("%s: key #%s answered %d 401s in a row — retired for this run",
                            self.name, self._key_position(key), _RETIRE_AFTER_401S)
                self._note_dead_key(key, exc)

        def worked(key: str) -> None:
            if strikes.get(key):
                with qlock:
                    strikes[key] = 0

        def claim_key(rotate: bool = False) -> str | None:
            """Atomically take one quota slot and return the key to use (None = no
            budget). `rotate` first penalizes the current key after a 429."""
            with qlock:
                if rotate:
                    penalize = getattr(quota, "penalize", None)
                    if penalize:
                        penalize()
                if not quota.allow():
                    return None
                key = getattr(quota, "api_key", None) or self.api_key
                quota.record()
                return key

        def work(s: EasyDataSeries) -> None:
            if stop.is_set():
                return
            key = claim_key()
            if key is None:
                stop.set(); agg["stopped"] = True
                return
            content = None
            for _ in range(max(1, len(self.api_keys))):
                try:
                    content = self.http_get(self._data_url(s, backfill, key))
                    worked(key)
                    break
                except Exception as exc:  # noqa: BLE001
                    if _is_unauthorized(exc):
                        # Skip the series this run (retried next run, its refresh date is
                        # untouched) and count the strike; a retired key is never claimed again.
                        count_401(key, exc)
                    if not _is_rate_limited(exc):
                        with alock:
                            agg["failed"] += 1
                            self._last_failure = self.redact(str(exc))
                        log.warning("%s: skipping series %s (%s)", self.name, s.id, self.redact(str(exc)))
                        return
                    key = claim_key(rotate=True)  # 429 → penalize + rotate to another key
                    if key is None:
                        stop.set(); agg["stopped"] = True
                        return
            if content is None:
                return
            try:
                storage.archive(self.source, self.name, date.today(), f"{s.id}.json", content)
                records = parse_easydata_json(content.decode("utf-8", errors="replace"))
                n = self.upsert(self.validate(records))
                self._mark_done(s, records, refresh_map.get(s.easydata_key))
            except Exception as exc:  # noqa: BLE001 — one bad series must not abort the run
                with alock:
                    agg["failed"] += 1
                    self._last_failure = self.redact(str(exc))
                log.warning("%s: skipping series %s (%s)", self.name, s.id, self.redact(str(exc)))
                return
            with alock:
                agg["rows"] += n
                agg["processed"] += 1

        with ThreadPoolExecutor(max_workers=workers) as ex:
            inflight: set = set()
            for s in series_list:
                if stop.is_set():
                    break
                if deadline is not None and time.time() > deadline:
                    agg["stopped"] = True  # time budget hit → stop cleanly as partial
                    break
                inflight.add(ex.submit(work, s))
                if len(inflight) >= workers * 2:  # bounded queue: don't submit all 22k at once
                    _, inflight = wait(inflight, return_when=FIRST_COMPLETED)
            wait(inflight)

        if agg["failed"] and not agg["processed"]:
            status = "partial" if agg["stopped"] else "failed"
        elif agg["stopped"]:
            status = "partial"
        elif agg["processed"]:
            status = "success"
        else:
            status = "no_new_data"
        return status, agg["rows"], agg["processed"]

    # ---- orchestration ------------------------------------------------------

    def run(self, backfill: bool = False, limit: int | None = None) -> dict:
        run_id = self._start_run()
        try:
            if not self.api_keys:
                raise RuntimeError("EASYDATA_API_KEY(S) is not set")
            quota = (
                QuotaPool(self.api_keys, base_path=self.quota_path)
                if len(self.api_keys) > 1
                else QuotaCounter(self.quota_path)
            )
            series = self._with_db_state([s for s in load_series() if not unroutable(s) and not spacer(s)])
            # Wall-clock deadline so the run always finishes with a terminal status
            # (partial) even if EasyData is slow/erroring — never hangs to the runner
            # timeout and leaves a zombie 'running' row.
            deadline = time.time() + RUN_BUDGET_SECONDS

            if backfill:
                selected, refresh_map = self._select_backfill(series), {}
            else:
                selected, refresh_map = self._select_incremental(series, quota, deadline)
            if limit is not None:
                selected = selected[:limit]

            def pull(batch: list[EasyDataSeries]) -> tuple[str, int, int]:
                if EASYDATA_CONCURRENCY > 1:
                    return self._process_series_concurrent(
                        batch, quota, backfill, refresh_map, EASYDATA_CONCURRENCY, deadline)
                return self._process_series(
                    batch, quota,
                    lambda s: self._pull_one(s, quota, backfill, refresh_map.get(s.easydata_key)), deadline)

            status, total, processed = pull(selected)
            # datasets whose probes brought new rows: now the rest of them
            released = self._released() if not backfill and limit is None and status != "partial" else []
            if released:
                status2, total2, processed2 = pull(released)
                total, processed = total + total2, processed + processed2
                if "partial" in (status, status2):
                    status = "partial"
                elif processed:
                    status = "success"
            # A rejected key doesn't stop the run (the others carry it), but the run must not
            # read as clean: the note lands in ingestion_runs.error, which the VPS health check
            # turns into an email (alerts raised here on a runner are only logged).
            note = unauthorized_note(sorted(getattr(self, "_dead_keys", set())), len(self.api_keys))
            outage = outage_note(self._sweep_asked, self._sweep_errors)
            if outage:
                status = "failed"
            if status == "failed":
                note = " ".join(n for n in (note, outage or self._last_failure) if n) or None
            self._finish(run_id, status, total, note, None)
            if status == "partial":
                alerting.alert(
                    f"{self.name}: stopped at quota",
                    f"processed {processed} series, upserted {total} rows before hitting the daily cap",
                )
            return {"status": status, "rows": total, "processed": processed}
        except Exception as exc:
            msg = self.redact(str(exc))
            self._finish(run_id, "failed", 0, msg, None)
            alerting.alert(f"{self.name}: job failed", msg)
            raise

    def redact(self, text: str) -> str:
        for k in self.api_keys:
            text = text.replace(k, "***REDACTED***")
        return text
