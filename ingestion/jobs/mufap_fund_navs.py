"""mufap_fund_navs — daily NAVs for every mutual fund in Pakistan (MUFAP).

Source: https://www.mufap.com.pk/Industry/IndustryStatDaily?tab=3 ("NAVs and Sale
Loads"). Server-rendered — a single HTML table of ~538 funds, each row carrying a
stable MUFAP FundID (via its FundDetail link) plus AMC, category, sector,
inception date, and the day's Offer / Repurchase / NAV and front/back-end loads.
The NAV date is the row's "Validity Date".

Modelled with dedicated `funds` + `fund_navs` tables (not ~1,600 generic series).
Each daily run upserts the fund metadata and appends that day's NAV row.

`--backfill` pulls full history: one POST per fund to
`/AMC/GetFundDetailbyAMCByDate` ({FundID, Date}) returns that fund's entire NAV
series (nested Table1: entryDate, netval — often 7,000+ points back to inception).
Resumable (skips funds already backfilled); historical points carry NAV only and
never overwrite offer/repurchase captured by the daily snapshot.

The daily table shows only each fund's latest NAV, so a day on which MUFAP let no
runner through is gone from it the next day. `fill_missing` puts those days back from
the fund's history; `mufap_fund_portfolio` calls it every week with the response it
has already downloaded for the fund (no extra request).
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from bs4 import BeautifulSoup

from app import db
from ingestion import alerting, storage
from ingestion.framework import IngestionJob

NAV_URL = "https://www.mufap.com.pk/Industry/IndustryStatDaily?tab=3"
HISTORY_URL = "https://www.mufap.com.pk/AMC/GetFundDetailbyAMCByDate"
# A fund is considered already-backfilled if it has at least this many NAV rows
# (so a resumed --backfill skips funds it already pulled full history for).
_BACKFILLED_MIN_ROWS = 30
# How far back `fill_missing` compares a fund's history with ours and fills it.
FILL_DAYS = 400
_FUNDID_RE = re.compile(r"FundID=(\d+)")
_HEADERS = ["sector", "amc", "fund", "category", "inception date", "offer",
            "repurchase", "nav", "validity date"]


@dataclass
class FundRow:
    fund_id: int
    sector: str
    amc: str
    name: str
    category: str
    inception_date: date | None
    offer: float | None
    repurchase: float | None
    nav: float | None
    obs_date: date | None
    front_end: float | None
    back_end: float | None
    trustee: str | None


def _num(text: str) -> float | None:
    t = (text or "").strip().replace(",", "")
    if not t or t in {"-", "--", "N/A"}:
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _date(text: str) -> date | None:
    t = (text or "").strip()
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d-%b-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            continue
    return None


# A fund's first days can carry a date just before its inception; two months before it is a typing error.
_PREDATES_DAYS = 60


def predates_fund(obs_date: date, inception_date: date | None) -> bool:
    """Whether MUFAP dates a daily figure before the fund existed. In December 2026 three Alfalah
    pension funds that began on 14 Dec 2026 were printed with "Dec 21, 2025": the figure stood a year
    early on the site and the data-quality check emailed twice a day. Nobody prints the right day (the
    manager's own price list doesn't have these funds), so such a row is left out until MUFAP corrects it. Pure."""
    return inception_date is not None and obs_date < inception_date - timedelta(days=_PREDATES_DAYS)


def log_predating(job: str, rows: list[tuple[int, date]]) -> None:
    if rows:
        logging.getLogger("pakdata.ingest").warning(
            "%s: left out %d row(s) MUFAP dates before the fund existed: %s", job, len(rows),
            ", ".join(f"fund {fid} {d}" for fid, d in rows[:10]))


def parse_nav_html(html: str) -> list[FundRow]:
    """Parse the NAV table into FundRow records. Pure — no DB/network."""
    soup = BeautifulSoup(html, "lxml")
    target = None
    for t in soup.find_all("table"):
        heads = [c.get_text(strip=True).lower() for c in t.find_all("th")]
        if "nav" in heads and "fund" in heads:
            target = t
            break
    if target is None:
        raise ValueError("NAV table not found on MUFAP page")

    out: list[FundRow] = []
    for tr in target.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 9:
            continue
        link = tr.find("a", href=_FUNDID_RE)
        if not link:
            continue
        fund_id = int(_FUNDID_RE.search(link["href"]).group(1))
        c = [td.get_text(" ", strip=True) for td in tds]
        out.append(FundRow(
            fund_id=fund_id, sector=c[0], amc=c[1], name=c[2], category=c[3],
            inception_date=_date(c[4]), offer=_num(c[5]), repurchase=_num(c[6]),
            nav=_num(c[7]), obs_date=_date(c[8]),
            front_end=_num(c[9]) if len(c) > 9 else None,
            back_end=_num(c[10]) if len(c) > 10 else None,
            trustee=c[13] if len(c) > 13 else None,
        ))
    if not out:
        raise ValueError("no fund rows parsed from NAV table")
    return out


def parse_nav_history(json_text: str) -> list[tuple[date, float]]:
    """Parse a GetFundDetailbyAMCByDate response into [(date, nav)]. The NAV series
    is the nested Table1 (entryDate, netval). Pure — no DB/network."""
    outer = json.loads(json_text)
    inner = json.loads(outer["data"]) if isinstance(outer.get("data"), str) else outer.get("data") or {}
    out: list[tuple[date, float]] = []
    for x in inner.get("Table1", []):
        raw_d = str(x.get("entryDate") or "")[:10]
        try:
            d = datetime.strptime(raw_d, "%Y-%m-%d").date()
        except ValueError:
            continue
        v = x.get("netval")
        if v is None:
            continue
        try:
            out.append((d, float(v)))
        except (TypeError, ValueError):
            continue
    return clean_nav_series(out)


def clean_nav_series(pts: list[tuple[date, float]]) -> list[tuple[date, float]]:
    """Drop NAV points that can't be real: non-positive NAVs, and isolated spikes — a
    point >40% away from BOTH neighbours while the neighbours agree within 10%
    (MUFAP history has e.g. 1173.29 -> 1.00 -> 1187.88). Pure."""
    pts = sorted((d, v) for d, v in pts if v is not None and v > 0)
    keep: list[tuple[date, float]] = []
    for i, (d, v) in enumerate(pts):
        if 0 < i < len(pts) - 1:
            pv, nv = pts[i - 1][1], pts[i + 1][1]
            if abs(pv / nv - 1) < 0.10 and (v / pv > 1.4 or v / pv < 0.6):
                continue
        keep.append((d, v))
    return keep


def _same(a: float, b: float) -> bool:
    return abs(a - b) <= max(abs(a), abs(b)) * 1e-6 + 1e-12


def missing_navs(stored: dict[date, float], history: list[tuple[date, float]],
                 quarantined: set[date] = frozenset(), today: date | None = None) -> list[tuple[date, float]]:
    """The NAVs of the last FILL_DAYS that MUFAP's history of a fund has and we don't. Pure.

    MUFAP's history serves another fund's series for a few ids, so it is used only when it is
    this fund's: the latest shared day equals what the daily table gave us, and so do 99 % of
    the shared days (the rule of `scripts/dq_audit.history_trusted`). Points the nightly check
    quarantined stay out."""
    today = today or date.today()
    since = today - timedelta(days=FILL_DAYS)
    src = {d: v for d, v in history if since <= d <= today}
    shared = [d for d in src if stored.get(d) is not None]
    if len(shared) < 5 or not _same(stored[max(shared)], src[max(shared)]):
        return []
    if sum(_same(stored[d], src[d]) for d in shared) < 0.99 * len(shared):
        return []
    return sorted((d, v) for d, v in src.items() if d not in stored and d not in quarantined)


def fill_missing(fund_id: int, json_text: str) -> int:
    """Store the days `missing_navs` finds in a GetFundDetailbyAMCByDate response. Inserts only:
    a stored NAV is never touched. Returns the number of days added."""
    history = parse_nav_history(json_text)
    if not history:
        return 0
    since = date.today() - timedelta(days=FILL_DAYS)
    stored = {r["obs_date"]: float(r["nav"]) if r["nav"] is not None else None for r in db.query(
        "SELECT obs_date, nav FROM fund_navs WHERE fund_id = %(f)s AND obs_date >= %(s)s", {"f": fund_id, "s": since})}
    held_back: set[date] = set()
    if db.query_one("SELECT to_regclass('fund_navs_quarantine') AS t")["t"]:
        held_back = {r["obs_date"] for r in db.query(
            "SELECT obs_date FROM fund_navs_quarantine WHERE fund_id = %(f)s", {"f": fund_id})}
    new = missing_navs(stored, history, held_back)
    if new:
        with db.connection() as conn, conn.cursor() as cur:
            cur.executemany("INSERT INTO fund_navs (fund_id, obs_date, nav, revised_at) VALUES (%s, %s, %s, now()) "
                            "ON CONFLICT (fund_id, obs_date) DO NOTHING", [(fund_id, d, v) for d, v in new])
    return len(new)


class MufapFundNavsJob(IngestionJob):
    name = "mufap_fund_navs"
    source = "MUFAP"

    def run(self, backfill: bool = False) -> dict:
        run_id = self._start_run()
        try:
            content = self.http_get(NAV_URL)
            raw = storage.archive(self.source, self.name, date.today(), "navs.html", content)
            rows = parse_nav_html(content.decode("utf-8", errors="replace"))
            n = self._upsert_funds(rows)
            extra = {}
            if backfill:
                extra = self._backfill_history(rows)
            self._finish(run_id, "success", n + extra.get("hist_rows", 0), None, raw)
            return {"status": "success", "rows": n, "funds": len(rows), **extra}
        except Exception as exc:
            self._finish(run_id, "failed", 0, str(exc), None)
            alerting.alert_unless_403(f"{self.name}: job failed", str(exc))
            raise

    # ---- historical backfill ------------------------------------------------

    def _funds_needing_history(self, fund_ids: list[int]) -> list[int]:
        rows = db.query(
            "SELECT fund_id, count(*) AS n FROM fund_navs "
            "WHERE fund_id = ANY(%(ids)s) GROUP BY fund_id",
            {"ids": fund_ids},
        )
        have = {r["fund_id"] for r in rows if r["n"] >= _BACKFILLED_MIN_ROWS}
        return [fid for fid in fund_ids if fid not in have]

    def _fetch_history(self, fund_id: int) -> list[tuple[date, float]]:
        from ingestion import http_client

        resp = http_client.post(
            HISTORY_URL,
            json={"FundID": fund_id, "Date": date.today().strftime("%m/%d/%Y")},
            timeout=60,
        )
        return parse_nav_history(resp.text)

    def _backfill_history(self, rows: list[FundRow]) -> dict:
        """One call per fund returns its full NAV history (thousands of points).
        Resumable: funds that already have history are skipped. Historical points
        carry NAV only; existing offer/repurchase from the daily snapshot are
        preserved (not overwritten with NULL)."""
        todo = self._funds_needing_history([r.fund_id for r in rows])
        hist_rows = 0
        done = 0
        for fund_id in todo:
            try:
                series = self._fetch_history(fund_id)
            except Exception as exc:  # skip a bad fund, keep going
                alerting.alert_unless_403(f"{self.name}: history fetch failed", f"fund {fund_id}: {exc}")
                continue
            hist_rows += self._upsert_history(fund_id, series)
            done += 1
            time.sleep(0.3)  # be a good citizen
        return {"hist_rows": hist_rows, "funds_backfilled": done}

    def _upsert_history(self, fund_id: int, series: list[tuple[date, float]]) -> int:
        if not series:
            return 0
        with db.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO fund_navs (fund_id, obs_date, nav, revised_at)
                    VALUES (%s, %s, %s, now())
                    ON CONFLICT (fund_id, obs_date) DO UPDATE SET
                        nav = EXCLUDED.nav, revised_at = now()
                    WHERE fund_navs.nav IS DISTINCT FROM EXCLUDED.nav
                    """,
                    [(fund_id, d, v) for d, v in series],
                )
        return len(series)

    def _upsert_funds(self, rows: list[FundRow]) -> int:
        # Batched (executemany = one pipelined round trip per statement, not per
        # row): this job writes to the VPS DB over an SSH tunnel from GitHub
        # Actions, where per-row latency pushed runs toward the 300s job timeout.
        fund_params = [(r.fund_id, r.name, r.amc, r.sector, r.category,
                        r.inception_date, r.trustee) for r in rows]
        priced = [r for r in rows if r.obs_date is not None and r.nav is not None and r.nav > 0]
        early = [r for r in priced if predates_fund(r.obs_date, r.inception_date)]
        log_predating(self.name, [(r.fund_id, r.obs_date) for r in early])
        nav_params = [(r.fund_id, r.obs_date, r.nav, r.offer, r.repurchase,
                       r.front_end, r.back_end) for r in priced if r not in early]
        with db.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO funds (fund_id, name, amc, sector, category,
                                       inception_date, trustee, updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s, now())
                    ON CONFLICT (fund_id) DO UPDATE SET
                        name=EXCLUDED.name, amc=EXCLUDED.amc, sector=EXCLUDED.sector,
                        category=EXCLUDED.category, inception_date=EXCLUDED.inception_date,
                        trustee=EXCLUDED.trustee, is_active=true, updated_at=now()
                    WHERE (funds.name, funds.amc, funds.sector, funds.category, funds.inception_date, funds.trustee,
                           funds.is_active)
                          IS DISTINCT FROM (EXCLUDED.name, EXCLUDED.amc, EXCLUDED.sector, EXCLUDED.category,
                                            EXCLUDED.inception_date, EXCLUDED.trustee, true)
                    """,
                    fund_params,
                )
                cur.executemany(
                    """
                    INSERT INTO fund_navs (fund_id, obs_date, nav, offer, repurchase,
                                           front_end, back_end, revised_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s, now())
                    ON CONFLICT (fund_id, obs_date) DO UPDATE SET
                        nav=EXCLUDED.nav, offer=EXCLUDED.offer,
                        repurchase=EXCLUDED.repurchase, front_end=EXCLUDED.front_end,
                        back_end=EXCLUDED.back_end, revised_at=now()
                    WHERE (fund_navs.nav, fund_navs.offer, fund_navs.repurchase, fund_navs.front_end, fund_navs.back_end)
                          IS DISTINCT FROM (EXCLUDED.nav, EXCLUDED.offer, EXCLUDED.repurchase, EXCLUDED.front_end,
                                            EXCLUDED.back_end)
                    """,
                    nav_params,
                )
        return len(nav_params)
