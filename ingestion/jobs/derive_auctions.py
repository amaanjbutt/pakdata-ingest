"""derive_auctions — auction cut-off yields from EasyData (reliable + deep history).

`kibor.asp`, which `sbp_auctions` reads, shows only the latest auctions. EasyData carries
the same primary-market cut-off yields with YEARS of history — datasets
`TS_GP_BAM_SIRTBIL_AH` (T-Bills 3/6/12m) and `TS_GP_BAM_SIRPIBS_AH` (PIBs 2y–30y), ingested as `banking.cut_off_yield_*` via the
reliable EasyData pipeline. This job derives the flagship `rates.auction.{tbill,pib}.*`
series and the dedicated `auctions` table from those observations — a pure DB derivation
(no external fetch), so it refreshes automatically as EasyData ingests new auctions and
backfills the deep history the scrape never had.

GIS / Ijara Sukuk cut-offs are NOT in EasyData, so `sbp_auctions` still covers those.
`sbp_auctions` also writes T-Bill/PIB cut-offs (again since 2026-11-12), from kibor.asp's
dated tables, weeks before EasyData has them and to four decimals (EasyData rounds to
two: 11.9999 vs 12.00). One writer per point: this job inserts with ON CONFLICT DO NOTHING
(like `derive_kibor`), so a cut-off already stored — by the scrape or an earlier run — is
never rewritten; the scrape's dates come only from the page's printed "as on" date.
"""
from __future__ import annotations

import re

from app import brand, db
from ingestion.framework import IngestionJob

# EasyData dataset code -> auction type. (Ijara Sukuk / GIS is not in EasyData.)
_DATASET_TYPE = {"TS_GP_BAM_SIRTBIL_AH": "tbill", "TS_GP_BAM_SIRPIBS_AH": "pib"}
_MIN_YIELD, _MAX_YIELD = 0.5, 40.0
_TENOR_RE = re.compile(r"(\d+)\s*-?\s*(month|year)", re.I)
# Both datasets carry a "Cut-off Yield" AND a "Weighted Average Yield" series per tenor;
# only the cut-off feeds rates.auction.*.cutoff_yield (mapping both made each run write
# the two values over each other — wrong data plus two fake revisions per point per day).
_CUTOFF_RE = re.compile(r"cut\s*-?\s*off", re.I)


def tenor_from_name(name: str) -> str | None:
    """'...Cut-off Yield 3-Months' -> '3m'; '...10-Years' -> '10y'. Pure."""
    m = _TENOR_RE.search(name or "")
    if not m:
        return None
    return f"{m.group(1)}{'m' if m.group(2).lower().startswith('month') else 'y'}"


def map_sources(series_rows: list[dict]) -> dict[str, tuple[str, str]]:
    """{easydata_cutoff_series_id: (auction_type, tenor)} from the catalog rows. Pure."""
    out: dict[str, tuple[str, str]] = {}
    for r in series_rows:
        atype = _DATASET_TYPE.get(r.get("easydata_dataset_code"))
        name = r.get("name", "")
        if not atype or not _CUTOFF_RE.search(name):
            continue
        tenor = tenor_from_name(name)
        if tenor:
            out[r["id"]] = (atype, tenor)
    return out


def collect_points(mapping: dict[str, tuple[str, str]], obs: list[dict]) -> dict[tuple[str, str], list[tuple]]:
    """{(type, tenor): [(date, value), ...]} with ONE value per date (if two sources still
    map to one tenor, the lowest series id wins, so a run is deterministic). Pure."""
    best: dict[tuple[str, str], dict] = {}
    for o in sorted(obs, key=lambda o: o["series_id"], reverse=True):
        v = float(o["value"])
        # A T-Bill/PIB cut-off outside 0.5-40% is a source glitch (EasyData has a
        # 6m T-Bill of 0.1215% on 2007-12-05, when the policy rate was ~10%).
        if not (_MIN_YIELD <= v <= _MAX_YIELD):
            continue
        best.setdefault(mapping[o["series_id"]], {})[o["obs_date"]] = v
    return {k: sorted(d.items()) for k, d in best.items()}


class DeriveAuctionsJob(IngestionJob):
    name = "derive_auctions"
    source = "SBP"

    def run(self, backfill: bool = False) -> dict:
        run_id = self._start_run()
        try:
            srows = db.query(
                "SELECT id, name, easydata_dataset_code FROM series "
                "WHERE easydata_dataset_code = ANY(%(codes)s)",
                {"codes": list(_DATASET_TYPE)},
            )
            mapping = map_sources(srows)
            if not mapping:
                self._finish(run_id, "no_new_data", 0, None, None)
                return {"status": "no_new_data", "rows": 0}
            obs = db.query(
                "SELECT series_id, obs_date, value FROM observations "
                "WHERE series_id = ANY(%(ids)s) AND value IS NOT NULL",
                {"ids": list(mapping)},
            )
            points = collect_points(mapping, obs)
            total = 0
            for (atype, tenor), pts in points.items():
                self._ensure_series(atype, tenor)
                total += self._upsert(atype, tenor, pts)
            self._finish(run_id, "success", total, None, None)
            return {"status": "success", "rows": total, "series": len(points)}
        except Exception as exc:
            self._finish(run_id, "failed", 0, str(exc), None)
            self.alert_failure(run_id, exc, str(exc))
            raise

    @staticmethod
    def _target_id(atype: str, tenor: str) -> str:
        return f"rates.auction.{atype}.{tenor}.cutoff_yield"

    def _ensure_series(self, atype: str, tenor: str) -> None:
        """Create the flagship auction series if absent (it usually already exists from
        sbp_auctions); leave existing metadata untouched."""
        sid = self._target_id(atype, tenor)
        label = {"tbill": "T-Bill", "pib": "PIB"}[atype]
        db.execute(
            """INSERT INTO series (id, module, name, description, unit, frequency, source, tier, is_active)
               VALUES (%s, 'fixed-income', %s, %s, 'percent', 'irregular', 'SBP', 'basic', true)
               ON CONFLICT (id) DO UPDATE SET is_active = true""",
            (sid, f"{label} Auction Cut-off Yield {tenor.upper()}",
             f"Primary-market {label} auction cut-off yield, {tenor} tenor. "
             f"Source: State Bank of Pakistan (via EasyData), compiled by {brand.NAME}."),
        )

    def _upsert(self, atype: str, tenor: str, pts: list[tuple]) -> int:
        if not pts:
            return 0
        sid = self._target_id(atype, tenor)
        with db.connection() as conn:
            with conn.cursor() as cur:
                before = cur.execute("SELECT count(*) FROM observations WHERE series_id=%s", (sid,)).fetchone()[0]
                cur.executemany(
                    """INSERT INTO observations (series_id, obs_date, value, dims, flagged, revised_at)
                       VALUES (%s, %s, %s, '{}'::jsonb, false, now())
                       ON CONFLICT (series_id, obs_date, dims) DO NOTHING""",
                    [(sid, d, v) for d, v in pts],
                )
                cur.executemany(
                    """INSERT INTO auctions (auction_type, tenor, auction_date, cutoff_yield, source)
                       VALUES (%s, %s, %s, %s, 'SBP')
                       ON CONFLICT (auction_type, tenor, auction_date) DO NOTHING""",
                    [(atype, tenor, d, v) for d, v in pts],
                )
                cur.execute(
                    "UPDATE series SET first_date=(SELECT min(obs_date) FROM observations WHERE series_id=%s), "
                    "last_date=(SELECT max(obs_date) FROM observations WHERE series_id=%s) WHERE id=%s",
                    (sid, sid, sid),
                )
                after = cur.execute("SELECT count(*) FROM observations WHERE series_id=%s", (sid,)).fetchone()[0]
        return after - before  # new points only (existing ones are never rewritten)
