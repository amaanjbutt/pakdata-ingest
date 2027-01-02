"""Declarative schedule for ingestion jobs (Phase 1).

Schedules are declared here in code — no Airflow, no external config. The
scheduler service (`ingestion.scheduler`) reads this table, wires each job whose
name is present in the `JOBS` registry into APScheduler, and runs a periodic
staleness check driven by each job's `expected_interval`.

Cron fields are interpreted in **Asia/Karachi** (see `app.config.settings.timezone`).
Jobs listed here but not yet in the registry are logged and skipped, so future
sources can be declared ahead of their implementation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta


@dataclass(frozen=True)
class Schedule:
    job: str
    # APScheduler cron fields (Asia/Karachi). Any subset; unspecified => "*".
    cron: dict
    # How long after the last *successful* run before the job is considered stale.
    # Sized generously above the release cadence to avoid false alarms.
    expected_interval: timedelta
    # Some jobs legitimately return no rows most runs (e.g. policy rate changes
    # only on MPC days). For those, staleness is measured from last *run*, not
    # last successful data change.
    stale_on_run: bool = False


DAY = timedelta(days=1)

SCHEDULES: list[Schedule] = [
    # NOTE: easydata_sync + the SBP jobs (sbp_kibor / sbp_policy_rate / sbp_auctions)
    # are NOT scheduled here — their sources (easydata.sbp.org.pk, sbp.org.pk) block
    # the VPS datacenter IP, so they run on GitHub Actions (Azure IPs reach them)
    # writing to this DB over an SSH tunnel (ops/gha-ingest/workflows/ingest.yml).
    # They stay registered so `python -m ingestion.run <job> --force` works anywhere.
    # Daily interbank FX (M2M + bid/offer) is parsed by sbp_kibor from kibor.asp;
    # monthly FX history flows through easydata_sync.
    # Weekly SPI now runs on GitHub Actions (pbs.yml, Fri + Sat) — see MONITORED_EXTERNAL.
    # Derived per-city cost-of-living index — recompute shortly after each SPI
    # ingest (reads the DB, no external fetch).
    Schedule("cost_of_living", {"hour": 15, "minute": 30, "day_of_week": "fri"},
             expected_interval=timedelta(days=9)),
    Schedule("cost_of_living", {"hour": 11, "minute": 30, "day_of_week": "sat"},
             expected_interval=timedelta(days=9)),
    # Derived auction cut-offs (T-Bill/PIB) from the EasyData SIRTBIL/SIRPIBS series —
    # deep history; a cut-off sbp_auctions already stored is never rewritten. Pure DB
    # derivation; run daily after the morning's EasyData syncs land.
    Schedule("derive_auctions", {"hour": 9, "minute": 0},
             expected_interval=timedelta(days=14)),
    # Full KIBOR history (2005→) into the flagship rates.kibor.* ids from the EasyData
    # SIRKIBOR series. Pure DB derivation; the same-day sbp_kibor scrape wins on overlap.
    Schedule("derive_kibor", {"hour": 9, "minute": 15},
             expected_interval=timedelta(days=14)),
    # Punjab AMIS wholesale prices (reachable from the VPS): the ~22 major mandis every
    # evening once the day's prices are in; every market weekly in the quiet early hours.
    Schedule("amis_prices", {"hour": 21, "minute": 30},
             expected_interval=timedelta(days=3)),
    Schedule("amis_prices_all", {"hour": 3, "minute": 30, "day_of_week": "sun"},
             expected_interval=timedelta(days=9)),
    # Sindh AMIS fruit & vegetable rates (reachable from the VPS), entered over the day. Before Punjab's run:
    # at 21:45 it waited for the job lock and was skipped whenever Punjab AMIS was slow (four evenings in a
    # month, 2026-11-27 to 12-22).
    Schedule("sindh_amis_prices", {"hour": 21, "minute": 15},
             expected_interval=timedelta(days=3)),
    # PCGA cotton arrivals by district (pcga.org answers the VPS): a report around the 3rd and the 18th
    # while the ginning factories work (July → April); a check re-reads the newest three twice a day.
    # pcga.org answered 500 at 14:40 on 12-13, 12-15 and 12-16 (2026) and 200 again within hours, so
    # the evening slot heals the afternoon's blip before it alerts (a 5xx alerts only after two in a row).
    Schedule("pcga_cotton_arrivals", {"hour": 14, "minute": 40},
             expected_interval=timedelta(days=3)),
    Schedule("pcga_cotton_arrivals", {"hour": 20, "minute": 40},
             expected_interval=timedelta(days=3)),
    # PSO retail fuel prices run on GitHub Actions (`fuel.yml`) since 2026-12-10 and are monitored below.
    # Port Qasim's daily shipping and cargo statement (pqa.gov.pk answers the VPS): the signed PDF
    # as at 08:00 lands in the album during the morning; re-read the newest five twice a day.
    Schedule("pqa_shipping", {"hour": 11, "minute": 10}, expected_interval=timedelta(days=3)),
    Schedule("pqa_shipping", {"hour": 17, "minute": 10}, expected_interval=timedelta(days=3)),
    # PQA's five-year port performance table (terminal × commodity, 000 t): rewritten about once a year,
    # so a weekly look; quiet weeks are normal.
    Schedule("pqa_port_performance", {"day_of_week": "mon", "hour": 11, "minute": 40},
             expected_interval=timedelta(days=400), stale_on_run=True),
    # The derived layer (real rates, spreads, import cover, essentials
    # inflation, fund-category yields...) — recomputed after its inputs land: the
    # morning EasyData/KIBOR derivations, the evening MUFAP runs, and Saturday's SPI.
    Schedule("derive_indicators", {"hour": 9, "minute": 45},
             expected_interval=timedelta(days=3)),
    Schedule("derive_indicators", {"hour": 23, "minute": 30},
             expected_interval=timedelta(days=3)),
    # Data-quality sweep (quarantine NAV spikes / impossible prices & yields, flag likely SBP
    # unit slips) after the night's MUFAP + EasyData runs, and again after the morning's.
    Schedule("data_quality", {"hour": 5, "minute": 30},
             expected_interval=timedelta(days=3)),
    Schedule("data_quality", {"hour": 12, "minute": 30},
             expected_interval=timedelta(days=3)),
    # MUFAP jobs are NO LONGER scheduled on the VPS. MUFAP's Cloudflare hard-blocks the
    # VPS WARP egress (the whole 104.28.x WARP range → "you have been blocked"; rotation
    # can't escape it), so they now run on GitHub Actions from Azure runner IPs (see
    # `mufap.yml` in the pakdata-ingest repo — an IP-retry matrix, ~1/5 Azure IPs reach
    # MUFAP). They remain REGISTERED (for a manual `--force` fallback) and are MONITORED
    # for staleness below in MONITORED_EXTERNAL.
    # PBS (SPI, CPI, CPI groups, LSM, trade): www.pbs.gov.pk has dropped connections
    # from this VPS since ~2026-10-05, so these run on GitHub Actions (`pbs.yml` in
    # pakdata-ingest, on the days each release can land) and are monitored below.
    # Rebuild the bulletin series + revision vintages when sbp_msb_fetch (GHA) stored a
    # new SBP Monthly Statistical Bulletin issue; a cheap no-op otherwise.
    Schedule("vintages_refresh", {"hour": 6, "minute": 15},
             expected_interval=timedelta(days=3)),
    # SBP's Payment Systems / SME Finance reviews: sbp.org.pk 403s this VPS (since ~Aug-2026),
    # so they run on GitHub Actions (`publications.yml`) and are monitored below.
    # PTA telecom indicators: pta.gov.pk drops connections from this VPS and from GitHub's
    # runners but answers Cloudflare's network, so the job fetches through the relay Worker
    # (ops/relay/; FETCH_RELAY_URL + FETCH_RELAY_KEY in .env). Monthly source; a daily run is
    # ten small pages and reads `no_new_data` until PTA publishes the next month.
    Schedule("pta_telecom", {"hour": 11, "minute": 20}, expected_interval=timedelta(days=40)),
    # PMD Flood Forecasting Division daily flood bulletin (ffd.pmd.gov.pk answers the VPS): issued
    # ~11:00 PKT from 15 June to mid-October; the run re-reads the newest three bulletins, so it
    # stays healthy (unchanged rows) between seasons too.
    Schedule("ffd_river_flows", {"hour": 12, "minute": 50}, expected_interval=timedelta(days=3)),
    # NEPRA's fuel charges and quarterly adjustments: read off its decisions into
    # backend/data/electricity/nepra_fca.json (the decisions are scans; the kit runs on the PC, a new decision
    # every month). The job reads only that file, so a deploy that changes it is loaded the next morning, and
    # a figure set for a quarter in advance the morning after the quarter ends.
    Schedule("nepra_fca", {"hour": 10, "minute": 10}, expected_interval=timedelta(days=3)),
]


# Jobs scheduled EXTERNALLY on GitHub Actions (docs/ingestion.md says which workflow),
# NOT run by this scheduler, but still MONITORED here so their staleness surfaces
# and alerts. Without this, the biggest source (EasyData) fails invisibly.
MONITORED_EXTERNAL: list[Schedule] = [
    Schedule("easydata_sync", {}, expected_interval=timedelta(days=3)),
    # PSO retail fuel prices on GitHub Actions (fuel.yml, 09:05 + 19:05 PKT): psopk.com sits on Cloudflare,
    # and the VPS's route to Cloudflare's Paris edge crawled at ~20 KB/s from 2026-12-10 (the 19:05 run
    # failed); the runners fetch the pages in ~1 s. PSO posts a notice most weekdays; a quiet stretch is
    # normal, hence stale_on_run.
    Schedule("pso_fuel_prices", {}, expected_interval=timedelta(days=3), stale_on_run=True),
    Schedule("sbp_kibor", {}, expected_interval=timedelta(days=4), stale_on_run=True),
    Schedule("sbp_policy_rate", {}, expected_interval=timedelta(days=14), stale_on_run=True),
    Schedule("sbp_auctions", {}, expected_interval=timedelta(days=14), stale_on_run=True),
    # PBS on GitHub Actions (pbs.yml) — same intervals as the old VPS cadence.
    Schedule("pbs_spi_weekly", {}, expected_interval=timedelta(days=9)),
    Schedule("pbs_cpi_monthly", {}, expected_interval=timedelta(days=35)),
    Schedule("pbs_cpi_groups", {}, expected_interval=timedelta(days=40)),
    Schedule("pbs_lsm", {}, expected_interval=timedelta(days=40)),
    Schedule("pbs_external_trade", {}, expected_interval=timedelta(days=40)),
    # The Labour Force Survey and HIES reports: re-read on the 1st of the month, which also looks on PBS's
    # pages for a newer survey (its report needs its own parser; the run leaves a notice, see external_runs).
    Schedule("pbs_lfs", {}, expected_interval=timedelta(days=40), stale_on_run=True),
    Schedule("pbs_hies", {}, expected_interval=timedelta(days=40), stale_on_run=True),
    # publications.yml (Mon + Thu): SBP reviews, quarterly with a lag.
    Schedule("sbp_payment_systems", {}, expected_interval=timedelta(days=130)),
    Schedule("sbp_sme_finance", {}, expected_interval=timedelta(days=130)),
    # SBP Monthly Statistical Bulletin (publications.yml); a new issue roughly monthly.
    Schedule("sbp_msb_fetch", {}, expected_interval=timedelta(days=10)),
    # MUFAP now runs on GitHub Actions (Azure IPs) — see mufap.yml in pakdata-ingest.
    # Not scheduled here; monitored so a persistent GHA/MUFAP outage still surfaces via
    # the hourly staleness_check. Intervals match the old VPS cadence.
    # MUFAP runs on the GHA IP-retry matrix — only ~1/5 Azure IPs reach MUFAP, so
    # ingestion lands probabilistically and a normal unlucky stretch can span several
    # days (weekday-only cron + IP luck). 7 days tolerates that variance so staleness
    # only fires on a genuinely concerning gap, not routine bad luck. (Was 4 → false
    # staleness alerts on self-healing gaps.)
    Schedule("mufap_fund_navs", {}, expected_interval=timedelta(days=7)),
    Schedule("mufap_fund_returns", {}, expected_interval=timedelta(days=7)),
    Schedule("mufap_fund_stats", {}, expected_interval=timedelta(days=7)),
    Schedule("mufap_pkrv", {}, expected_interval=timedelta(days=7)),
    Schedule("mufap_debt_prices", {}, expected_interval=timedelta(days=7)),
    Schedule("mufap_debt_trades", {}, expected_interval=timedelta(days=7)),
    Schedule("mufap_tfc_valuations", {}, expected_interval=timedelta(days=7)),
    Schedule("mufap_fund_portfolio", {}, expected_interval=timedelta(days=10)),
    # ISMO (energy.yml, daily): ismo.gov.pk answers GitHub's runners (and lately the VPS); the
    # merit orders are scanned tables that need OCR, which the api image doesn't ship. Monthly
    # market workbooks; a new merit order every one to two weeks.
    Schedule("ismo_power", {}, expected_interval=timedelta(days=45)),
    Schedule("ismo_merit_order", {}, expected_interval=timedelta(days=30)),
    # FBR (customs.yml): www.fbr.gov.pk times out from the VPS and answers GitHub's runners. The
    # ruling list is read every Monday (a new ruling every few days, but weeks can pass without
    # one); the tariff on the first Monday of each month (a new edition each July).
    Schedule("fbr_valuation_rulings", {}, expected_interval=timedelta(days=10), stale_on_run=True),
    Schedule("fbr_customs_tariff", {}, expected_interval=timedelta(days=40), stale_on_run=True),
    Schedule("fbr_customs_concessions", {}, expected_interval=timedelta(days=40), stale_on_run=True),
    Schedule("fbr_regulatory_duty", {}, expected_interval=timedelta(days=40), stale_on_run=True),
    Schedule("fbr_additional_customs_duty", {}, expected_interval=timedelta(days=40), stale_on_run=True),
    # The Sales Tax Act's Sixth and Eighth Schedules, with the tariff (a new edition after each budget).
    Schedule("fbr_sales_tax_schedules", {}, expected_interval=timedelta(days=40), stale_on_run=True),
    # Karachi Port's daily tonnage + container reports (ports.yml, twice a day): KPT's report host
    # answers GitHub's runners but not the VPS; each report shows only the latest day.
    Schedule("kpt_shipping", {}, expected_interval=timedelta(days=3)),
    # Karachi Port's vessel history (ports.yml, once a day): every ship call since 1 May 2026, arrival
    # and departure; kpt.gov.pk answers GitHub's runners (since Nov 2026) but not the VPS.
    Schedule("kpt_vessel_history", {}, expected_interval=timedelta(days=3)),
]


# Registered jobs run by hand from a workstation (the publishers block the VPS and/or
# GitHub's runners, or the source is annual/one-off): fetch + parse on the PC, then load
# the records inside the api container (docs/ingestion.md). Not scheduled, not monitored.
WORKSTATION: frozenset[str] = frozenset({
    "nepra_generation", "pbs_census_2023", "pbs_census_history", "pbs_economic_census",
    # NEPRA's performance reports of the distribution companies: annual (posted ~Feb) + half-year
    # (Jul-Dec, posted ~Feb); NEPRA answers only Pakistani traffic
    "nepra_disco_performance",
    # the distribution companies' tariff schedules: transcribed into backend/data/electricity/ (the
    # notifications are scans); the job reads only those files, so it runs in the api container after a
    # deploy that changes them. NEPRA's inventory (scripts/nepra_tariff_inventory.py) runs on the PC.
    "nepra_tariffs",
    # the State of Industry Reports: read off the yearly PDF into backend/data/electricity/nepra_soi.json; the
    # job reads only that file. One report a year (~Sep-Jan).
    "nepra_soi",
    "pbs_agri_census", "pbs_pslm", "pbs_trade_hs", "kpt_tonnage_history",
    # WAPDA's river-flow workbook: frozen since 20 Dec 2024, and wapda.gov.pk times out from the VPS
    "wapda_river_flows",
})


@dataclass(frozen=True)
class Dispatch:
    """One slot of a GitHub Actions workflow the VPS scheduler starts (ingestion/gha_dispatch.py)."""
    workflow: str            # file name in amaanjbutt/pakdata-ingest/.github/workflows
    cron: dict               # APScheduler cron fields, Asia/Karachi
    inputs: dict = field(default_factory=dict)


# The workflows' own crons, in PKT (UTC+5), dispatched on time by the scheduler. Keep each in step
# with the `schedule:` block of ops/gha-ingest/workflows/<file> — that cron stays as the backstop.
GHA_DISPATCH: list[Dispatch] = [
    Dispatch("ingest.yml", {"hour": "0,6,12,18", "minute": 0}),                      # 19/01/07/13 UTC
    Dispatch("mufap.yml", {"day_of_week": "mon-fri", "hour": "19,22", "minute": 0}, {"set": "daily"}),
    Dispatch("mufap.yml", {"day_of_week": "tue-sat", "hour": 1, "minute": 0}, {"set": "daily"}),  # 20 UTC Mon-Fri
    Dispatch("mufap.yml", {"day_of_week": "sat", "hour": 11, "minute": 0}, {"set": "daily"}),
    Dispatch("mufap.yml", {"day_of_week": "wed,sat", "hour": 8, "minute": 0}, {"set": "weekly"}),
    Dispatch("pbs.yml", {"hour": "11,15", "minute": 0}),
    Dispatch("energy.yml", {"hour": 8, "minute": 40}),
    Dispatch("dq-verify.yml", {"hour": 3, "minute": 20}),
    Dispatch("publications.yml", {"day_of_week": "mon,thu", "hour": 10, "minute": 30}),
    Dispatch("publications.yml", {"day_of_week": "mon,thu", "hour": 16, "minute": 47}),
    Dispatch("ports.yml", {"hour": "10,17", "minute": 30}),
    Dispatch("fuel.yml", {"hour": "9,19", "minute": 5}),                             # 04:05 + 14:05 UTC
    # `clock`: behave like the Monday cron (tariff editions only in the first week), not a manual run
    Dispatch("customs.yml", {"day_of_week": "mon", "hour": 9, "minute": 20}, {"clock": True}),
]


def expected_intervals() -> dict[str, timedelta]:
    """Tightest expected_interval per job (used by the staleness checker). Covers
    both VPS-scheduled jobs and the externally-scheduled GHA jobs we monitor."""
    out: dict[str, timedelta] = {}
    for s in [*SCHEDULES, *MONITORED_EXTERNAL]:
        cur = out.get(s.job)
        if cur is None or s.expected_interval < cur:
            out[s.job] = s.expected_interval
    return out


def stale_on_run_jobs() -> set[str]:
    return {s.job for s in [*SCHEDULES, *MONITORED_EXTERNAL] if s.stale_on_run}
