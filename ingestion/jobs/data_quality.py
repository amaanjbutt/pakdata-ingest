"""data_quality — nightly sweep that keeps published data plausible.

Ingestion jobs validate what they parse, but some glitches only become visible once a
point has neighbours (an isolated spike needs the next day's value), and some arrive
through paths a parser guard can't see (history backfills, other GHA repos). This job
runs on the VPS after the day's ingestion and applies idempotent, audited rules:

1. **Fund NAVs** — non-positive NAVs and isolated spikes (a point >40% away from both
   neighbours while the neighbours agree within 10%) move to `fund_navs_quarantine`.
2. **Debt-security prices** — floating PIB / GoP Ijara Sukuk prices outside 50-150
   (per 100 face value) move to `security_prices_quarantine`.
3. **Auction cut-offs** — T-Bill/PIB yields outside 0.5-40% are removed from the
   `auctions` table and the `rates.auction.*` series (logged in `auctions_quarantine`).
4. **Unit-scale slips in SBP level series** — a single point 1000x or 1/1000x (or 10^6)
   away from two neighbours that agree. The pattern alone is only a LEAD (`dq_findings`, detector
   `unit_slip`, and one alert): the values of `CONFIRMED_SLIPS`, each settled against SBP's
   own totals, are the only ones changed. Until 2026-12 every match was rescaled; 58 of the 70
   points were genuine small or large months, which we had made wrong by exactly 1000x.

5. **Consistency checks** (alert only): CPI YoY vs its index, reserves identity, offer >= bid,
   SPI national vs cities, newly written NAVs dated before their fund existed.

Nothing is deleted outright: every removed/changed row is kept in an audit table.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta

from app import brand, db
from ingestion import alerting
from ingestion.framework import IngestionJob

log = logging.getLogger("pakdata.data_quality")

_DDL = [
    """CREATE TABLE IF NOT EXISTS fund_navs_quarantine (LIKE fund_navs INCLUDING DEFAULTS,
         reason TEXT, quarantined_at TIMESTAMPTZ DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS security_prices_quarantine (LIKE security_prices INCLUDING DEFAULTS,
         reason TEXT, quarantined_at TIMESTAMPTZ DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS auctions_quarantine (LIKE auctions INCLUDING DEFAULTS,
         reason TEXT, quarantined_at TIMESTAMPTZ DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS obs_scale_corrections (series_id TEXT, obs_date DATE, dims JSONB,
         old_value NUMERIC, new_value NUMERIC, factor NUMERIC, corrected_at TIMESTAMPTZ DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS agri_prices_quarantine (LIKE agri_prices INCLUDING DEFAULTS,
         reason TEXT, quarantined_at TIMESTAMPTZ DEFAULT now())""",
]

_NAV_SPIKES = """
WITH n AS (
  SELECT fund_id, obs_date, nav, lag(nav) OVER w pv, lead(nav) OVER w nv
  FROM fund_navs WINDOW w AS (PARTITION BY fund_id ORDER BY obs_date))
SELECT fund_id, obs_date FROM n
WHERE nav <= 0
   OR (pv > 0 AND nv > 0 AND nav > 0 AND abs(pv/nv - 1) < 0.10 AND (nav/pv > 1.4 OR nav/pv < 0.6))
"""

# AMIS fair-quality price that jumps >4x (or drops below a quarter) for one day while the
# days either side agree within 30% — a typo in the market report (Mint 2,500 -> 27,002
# -> 2,500; Ginger 34,500 -> 343 -> 34,500), not a market move. ~0.1% of rows.
_AGRI_SPIKES = """
WITH a AS (
  SELECT commodity_id, market_id, obs_date, fqp, lag(fqp) OVER w pv, lead(fqp) OVER w nv
  FROM agri_prices WHERE obs_date > %(since)s
  WINDOW w AS (PARTITION BY commodity_id, market_id ORDER BY obs_date))
SELECT commodity_id, market_id, obs_date FROM a
WHERE fqp > 0 AND pv > 0 AND nv > 0 AND abs(pv / nv - 1) < 0.3
  AND (fqp / pv > 4 OR fqp / pv < 0.25)
"""

# Rows dated more than a few days ahead. Money-market funds legitimately publish weekend
# NAVs a day or two early; anything further out is a parse/date bug. Alert only.
_FUTURE_ROWS = """
SELECT 'observations' AS t, count(*) AS n FROM observations WHERE obs_date > current_date + 3
UNION ALL SELECT 'fund_navs', count(*) FROM fund_navs WHERE obs_date > current_date + 3
UNION ALL SELECT 'security_prices', count(*) FROM security_prices WHERE obs_date > current_date + 3
UNION ALL SELECT 'agri_prices', count(*) FROM agri_prices WHERE obs_date > current_date + 3
"""

_SCALE_SLIPS = """
WITH o AS (
  SELECT o.series_id, o.dims, o.obs_date, o.value,
         lag(o.value) OVER w pv, lead(o.value) OVER w nv
  FROM observations o
  JOIN series s ON s.id = o.series_id
  WHERE s.is_active AND s.easydata_dataset_code IS NOT NULL
    AND coalesce(s.unit, '') NOT IN ('percent', 'share_of_1', 'index', 'ratio')
    AND s.id NOT LIKE '%%app_dep%%' AND s.name NOT ILIKE '%%percent%%' AND s.name NOT ILIKE '%%growth%%'
  WINDOW w AS (PARTITION BY o.series_id, o.dims ORDER BY o.obs_date)),
c AS (
  SELECT *, power(1000, round(log(abs(value) / sqrt(abs(pv * nv))) / 3)) AS f
  FROM o
  WHERE pv IS NOT NULL AND nv IS NOT NULL AND value <> 0 AND pv <> 0 AND nv <> 0
    AND sign(pv) = sign(nv) AND sign(value) = sign(pv)
    AND least(abs(pv), abs(nv)) >= 1   -- tiny lumpy flows (<1 unit) swing 1000x for real
    AND abs(pv / NULLIF(nv, 0)) BETWEEN 0.67 AND 1.5)
SELECT series_id, dims, obs_date, value, f, pv, nv FROM c
WHERE f <> 1
  AND abs(value / f) BETWEEN least(abs(pv), abs(nv)) * 0.8 AND greatest(abs(pv), abs(nv)) * 1.25
"""

# Points SBP itself published at the wrong scale: (series, date, SBP's figure, divide by).
# A point goes in here only when SBP's own figures prove it: these provincial figures for Jan-Mar 2022 are
# in single transactions / rupees while the series is in thousands / millions, and rescaled
# they add up to SBP's national totals of the same quarter (713,246 thousand; Rs 2,817,329 mn).
_BB = "money.number_transactions_carried_out_during_quart"
_BV = "money.value_transactions_carried_out_during_quarte"
CONFIRMED_SLIPS = [
    (_BB, date(2022, 3, 31), 15_654_044, 1_000),
    (f"{_BB}_3", date(2022, 3, 31), 17_231_349, 1_000),
    (f"{_BB}_4", date(2022, 3, 31), 3_436_944, 1_000),
    (f"{_BB}_5", date(2022, 3, 31), 116_033_740, 1_000),
    (f"{_BB}_6", date(2022, 3, 31), 430_067_732, 1_000),
    (f"{_BB}_7", date(2022, 3, 31), 130_822_252, 1_000),
    (f"{_BV}_2", date(2022, 3, 31), 52_993_660_333, 1_000_000),
    (f"{_BV}_3", date(2022, 3, 31), 76_935_101_318, 1_000_000),
    (f"{_BV}_4", date(2022, 3, 31), 20_693_180_158, 1_000_000),
    (f"{_BV}_5", date(2022, 3, 31), 439_485_460_149, 1_000_000),
    (f"{_BV}_6", date(2022, 3, 31), 1_711_648_547_275, 1_000_000),
    (f"{_BV}_7", date(2022, 3, 31), 515_572_771_479, 1_000_000),
]


class DataQualityJob(IngestionJob):
    name = "data_quality"
    source = brand.NAME

    def run(self, backfill: bool = False) -> dict:
        run_id = self._start_run()
        try:
            for ddl in _DDL:
                db.execute(ddl)
            res = {
                "nav": self._quarantine_navs(),
                "securities": self._quarantine_security_prices(),
                "auctions": self._quarantine_auctions(),
                "scale": self._fix_scale_slips(),
                # nightly: the last 60 days; `--backfill`: the whole AMIS history once
                "agri": self._quarantine_agri(full=backfill),
            }
            leads = self._flag_unit_slips()
            future = {r["t"]: int(r["n"]) for r in db.query(_FUTURE_ROWS) if int(r["n"])}
            if future:
                alerting.alert(f"{self.name}: rows dated more than 3 days ahead", str(future))
            broken = self._identity_checks()
            if broken:
                alerting.alert(f"{self.name}: consistency checks failed", str(broken))
            total = sum(res.values())
            self._finish(run_id, "success", total, None, None)
            if total >= 50:  # a normal night is ~0; a burst means a feed changed format
                alerting.alert(f"{self.name}: {total} anomalies handled", str(res))
            log.info("data_quality: %s, new unit-slip leads: %d", res, leads)
            return {"status": "success", "rows": total, **res}
        except Exception as exc:
            self._finish(run_id, "failed", 0, str(exc), None)
            self.alert_failure(run_id, exc, str(exc))
            raise

    def _identity_checks(self) -> dict[str, list]:
        """Alert-only checks that should always hold (2026-10-14 audit): headline CPI YoY vs
        the YoY of its own index, liquid reserves = SBP + banks, offer >= bid, the SPI national
        price = the mean of the cities, and no NAV written in the last two days dated before
        its fund existed. Nothing is changed — a hit means a parser or a mapping broke."""
        from scripts.dq_audit import DETECTORS  # lazy: the GHA repos import every job

        out: dict[str, list] = {}
        for name in ("cpi_yoy_vs_index", "reserves_identity", "bid_above_offer", "spi_national_vs_cities"):
            rows = db.query(DETECTORS[name])
            if rows:
                out[name] = [f"{r['series_id']} {r['obs_date']}" for r in rows[:5]] + [f"({len(rows)} total)"]
        pre = db.query(
            """SELECT n.fund_id, min(n.obs_date) d, count(*) n FROM fund_navs n JOIN funds f USING (fund_id)
               WHERE n.obs_date < f.inception_date - 60 AND n.revised_at > now() - interval '2 days' GROUP BY 1""")
        if pre:
            out["navs_before_inception"] = [f"fund {r['fund_id']} from {r['d']} ({r['n']})" for r in pre[:5]]
        return out

    def _quarantine_navs(self) -> int:
        rows = db.query(_NAV_SPIKES)
        if not rows:
            return 0
        with db.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """WITH d AS (DELETE FROM fund_navs WHERE fund_id=%s AND obs_date=%s RETURNING *)
                       INSERT INTO fund_navs_quarantine SELECT d.*, 'nonpositive_or_isolated_spike' FROM d""",
                    [(r["fund_id"], r["obs_date"]) for r in rows],
                )
        return len(rows)

    def _quarantine_agri(self, full: bool = False) -> int:
        since = date(2007, 1, 1) if full else date.today() - timedelta(days=60)
        rows = db.query(_AGRI_SPIKES, {"since": since})
        if not rows:
            return 0
        with db.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """WITH d AS (DELETE FROM agri_prices
                                  WHERE commodity_id=%s AND market_id=%s AND obs_date=%s RETURNING *)
                       INSERT INTO agri_prices_quarantine SELECT d.*, 'isolated_fqp_spike' FROM d""",
                    [(r["commodity_id"], r["market_id"], r["obs_date"]) for r in rows],
                )
        return len(rows)

    def _quarantine_security_prices(self) -> int:
        with db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """WITH d AS (
                         DELETE FROM security_prices sp USING securities s
                         WHERE s.code = sp.code AND s.security_type IN ('pib_floating', 'gis_sukuk')
                           AND (sp.price < 50 OR sp.price > 150)
                         RETURNING sp.*)
                       INSERT INTO security_prices_quarantine SELECT d.*, 'price_out_of_range' FROM d"""
                )
                return cur.rowcount or 0

    def _quarantine_auctions(self) -> int:
        with db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """WITH d AS (
                         DELETE FROM auctions WHERE auction_type IN ('tbill', 'pib')
                           AND (cutoff_yield < 0.5 OR cutoff_yield > 40) RETURNING *)
                       INSERT INTO auctions_quarantine SELECT d.*, 'yield_out_of_range' FROM d"""
                )
                n = cur.rowcount or 0
                cur.execute(
                    """DELETE FROM observations WHERE series_id ~ '^rates\\.auction\\.(tbill|pib)\\.'
                         AND (value < 0.5 OR value > 40)"""
                )
        return n

    def _fix_scale_slips(self) -> int:
        """Rescale the `CONFIRMED_SLIPS` still stored as SBP printed them (a re-pull can bring
        the printed figure back). Anything else is left as published."""
        n = 0
        with db.connection() as conn, conn.cursor() as cur:
            for series_id, day, printed, factor in CONFIRMED_SLIPS:
                cur.execute(
                    """UPDATE observations SET value = value / %s, revised_at = now()
                       WHERE series_id = %s AND obs_date = %s AND dims = '{}'::jsonb AND value = %s""",
                    (factor, series_id, day, printed))
                if not cur.rowcount:
                    continue
                n += 1
                # printed <-> rescaled is our correction, not a revision by SBP
                cur.execute(
                    """DELETE FROM observation_revisions WHERE series_id = %s AND obs_date = %s AND source IS NULL
                         AND value IN (%s, %s::numeric / %s)""", (series_id, day, printed, printed, factor))
                cur.execute(
                    """INSERT INTO obs_scale_corrections (series_id, obs_date, dims, old_value, new_value, factor)
                       SELECT %(s)s, %(d)s, '{}'::jsonb, %(p)s, %(p)s::numeric / %(f)s, %(f)s
                       WHERE NOT EXISTS (SELECT 1 FROM obs_scale_corrections WHERE series_id = %(s)s AND obs_date = %(d)s)""",
                    {"s": series_id, "d": day, "p": printed, "f": factor})
        return n

    def _flag_unit_slips(self) -> int:
        """Record points that look like a unit slip as leads and alert on the new ones. Never
        changes a value: a flow of 0.3 between two of 300 is usually just a small month."""
        new = []
        with db.connection() as conn, conn.cursor() as cur:
            for r in db.query(_SCALE_SLIPS):
                cur.execute(
                    """INSERT INTO dq_findings (series_id, obs_date, dims, detector, tier, our_value, context)
                       VALUES (%s, %s, %s, 'unit_slip', 3, %s, %s)
                       ON CONFLICT (series_id, obs_date, dims, detector) DO NOTHING""",
                    (r["series_id"], r["obs_date"], _json(r["dims"]), r["value"],
                     _json({"prev": float(r["pv"]), "next": float(r["nv"]), "factor": float(r["f"])})))
                if cur.rowcount:
                    new.append(f"{r['series_id']} {r['obs_date']}: {float(r['value']):g} "
                               f"between {float(r['pv']):g} and {float(r['nv']):g}")
        if new:
            more = f"; …+{len(new) - 10} more" if len(new) > 10 else ""
            alerting.alert(
                f"{self.name}: {len(new)} possible unit slip(s), nothing changed",
                "Check each against the publisher's own totals; add it to CONFIRMED_SLIPS only if they "
                "prove it. " + "; ".join(new[:10]) + more)
        return len(new)


def _json(v) -> str:
    import json

    return json.dumps(v or {})
