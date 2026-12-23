"""nepra_fca - NEPRA's fuel charges adjustments: the monthly change in electricity bills for fuel costs.

Every month NEPRA decides how far the fuel cost of the electricity bought by the distribution
companies differed from the reference cost in their tariff, and lets the difference be charged
(positive) or refunded (negative) on a later month's bills, in rupees per unit (kWh).

Series (monthly, dated at the end of the month whose fuel costs are adjusted):
    energy.fca_uniform                     the ex-WAPDA companies' adjustment, one national figure
                                           (Aug 2009 ->); from June 2025 K-Electric's consumers pay it too
    energy.fca_uniform_actual_fuel_cost    the actual fuel cost per unit it compares ...
    energy.fca_uniform_reference_fuel_cost ... with the reference fuel cost per unit in the tariff
    energy.fca_k_electric                  K-Electric's adjustment (Jul 2009 ->)
    energy.disco.fca                       the adjustment NEPRA works out for each ex-WAPDA company from
                                           its own purchases (May 2023 ->, dimension `disco`); the
                                           consumers are billed the uniform figure
    energy.fca_forward                     the forward-looking adjustment set for a quarter in advance
                                           (quarterly, Oct-Dec 2026 ->), dated at the quarter's end and
                                           loaded once that date has passed
    energy.disco.ppp_adjustment            each ex-WAPDA company's own monthly power purchase price adjustment
                                           before the national figure (Oct 2008 - Jul 2009, dimension `disco`)
Quarterly adjustments (capacity, transmission and other non-fuel power purchase costs; quarterly, dated at
the end of the period adjusted, which was a half-year in 2018-2020):
    energy.qta_uniform                     the uniform rate billed to the ex-WAPDA companies' consumers
                                           (Jul 2018 ->); from April 2023 K-Electric's consumers pay it too
    energy.disco.qta                       the adjustment NEPRA works out for each ex-WAPDA company (`disco`)
    energy.qta_k_electric                  K-Electric's own consumer-end quarterly adjustment (2005 - Mar 2016)

Source: NEPRA's decisions, listed on each distribution company's tariff page
(`https://nepra.org.pk/tariff/Distribution%20<CODE>.php`). They are scans (the text layer NEPRA adds
is unreliable), so the figures are read off the pages and checked before they are committed to
    backend/data/electricity/nepra_fca.json
with the decision and page each figure is printed on, and every print of a figure a later decision
revised (the 2013 re-determination of July 2012 - May 2013, K-Electric's 2019 re-determination of
July 2016 - June 2019, corrigenda, review motions). How the file is made and checked: docs/ingestion.md.

This job reads only that file (no network), so it runs in the api container after a deploy that
changes it:
    docker compose -f docker-compose.server.yml exec -T api python -m ingestion.run nepra_fca
Vintages: scripts/vintages_nepra_fca.py builds the vintage source (source `nepra_fca`) from the same file.
"""
from __future__ import annotations

import calendar
import json
import os
from datetime import date

from ingestion.framework import FetchedFile, IngestionJob, Record

DATA = os.path.join(os.path.dirname(__file__), "..", "..", "data", "electricity", "nepra_fca.json")
SOURCE_URL = "https://nepra.org.pk/tariff/Distribution%20LESCO.php"

_SIGN = "Positive is charged to consumers, negative refunded."
_WHEN = "Dated by the month whose fuel costs it adjusts; it is usually billed two months later."
_QWHEN = ("Dated at the end of the period whose costs it adjusts (a quarter; a half-year in 2018-2020); it is "
          "billed over about three months after NEPRA decides it.")

CATALOG = [
    dict(id="energy.fca_uniform", module="energy", unit="pkr_per_kwh", frequency="monthly", source="NEPRA",
         source_url=SOURCE_URL, min_value=-20, max_value=20,
         name="Fuel charges adjustment, ex-WAPDA distribution companies",
         description="The monthly fuel charges adjustment NEPRA allows on the bills of the ex-WAPDA distribution "
                     f"companies, in rupees per unit, one national figure for all of them. {_SIGN} From June 2025 "
                     f"K-Electric's consumers pay the same figure. {_WHEN}"),
    dict(id="energy.fca_uniform_actual_fuel_cost", module="energy", unit="pkr_per_kwh", frequency="monthly",
         source="NEPRA", source_url=SOURCE_URL, min_value=0, max_value=60,
         name="Actual fuel cost per unit, ex-WAPDA distribution companies",
         description="The fuel cost per unit of the electricity bought for the ex-WAPDA distribution companies in "
                     "the month, which the fuel charges adjustment compares with the reference cost in the tariff."),
    dict(id="energy.fca_uniform_reference_fuel_cost", module="energy", unit="pkr_per_kwh", frequency="monthly",
         source="NEPRA", source_url=SOURCE_URL, min_value=0, max_value=60,
         name="Reference fuel cost per unit, ex-WAPDA distribution companies",
         description="The fuel cost per unit the tariff of the ex-WAPDA distribution companies assumes for the "
                     "month. The fuel charges adjustment is the actual cost minus this reference."),
    dict(id="energy.fca_k_electric", module="energy", unit="pkr_per_kwh", frequency="monthly", source="NEPRA",
         source_url="https://nepra.org.pk/tariff/Distribution%20K-Electric.php", min_value=-20, max_value=20,
         name="Fuel charges adjustment, K-Electric",
         description=f"The monthly fuel charges adjustment on K-Electric's bills, in rupees per unit. {_SIGN} "
                     "Until May 2025 NEPRA decided it from K-Electric's own fuel costs; from June 2025 it is the "
                     f"national figure of the ex-WAPDA companies. {_WHEN}"),
    dict(id="energy.disco.fca", module="energy", unit="pkr_per_kwh", frequency="monthly", source="NEPRA",
         source_url=SOURCE_URL, min_value=-20, max_value=20, dimensions={"disco": ["LESCO"]},
         name="Fuel charges adjustment worked out by distribution company",
         description="The fuel charges adjustment NEPRA works out for each ex-WAPDA distribution company from "
                     "the electricity it bought in the month, in rupees per unit, since May 2023. Consumers are "
                     "billed the single national figure, which averages them."),
    dict(id="energy.fca_forward", module="energy", unit="pkr_per_kwh", frequency="quarterly", source="NEPRA",
         source_url=SOURCE_URL, min_value=-20, max_value=20,
         name="Forward-looking fuel charges adjustment",
         description="The fuel charges adjustment NEPRA sets in advance for a quarter, in rupees per unit, "
                     "billed in the three months after the quarter begins to consumers of the ex-WAPDA companies "
                     "and K-Electric. It replaces billing the monthly adjustment from October 2026. Dated at the "
                     "end of the quarter it covers."),
    dict(id="energy.disco.ppp_adjustment", module="energy", unit="pkr_per_kwh", frequency="monthly", source="NEPRA",
         source_url=SOURCE_URL, min_value=-20, max_value=20, dimensions={"disco": ["LESCO"]},
         name="Monthly power purchase price adjustment by distribution company, 2008-09",
         description="Each ex-WAPDA distribution company's own monthly adjustment for the change in its power "
                     f"purchase price, in rupees per unit, October 2008 to July 2009, before NEPRA set one national "
                     f"fuel charges adjustment for all of them from August 2009. {_SIGN}"),
    dict(id="energy.qta_uniform", module="energy", unit="pkr_per_kwh", frequency="quarterly", source="NEPRA",
         source_url=SOURCE_URL, min_value=-20, max_value=20,
         name="Quarterly tariff adjustment, ex-WAPDA distribution companies",
         description="The quarterly adjustment NEPRA allows on the bills of the ex-WAPDA distribution companies "
                     "for the change in capacity, transmission and other power purchase costs that the monthly fuel "
                     f"charges adjustment does not cover, in rupees per unit, one rate for all of them. {_SIGN} From "
                     "April 2023 K-Electric's consumers pay the same rate. " + _QWHEN),
    dict(id="energy.disco.qta", module="energy", unit="pkr_per_kwh", frequency="quarterly", source="NEPRA",
         source_url=SOURCE_URL, min_value=-40, max_value=40, dimensions={"disco": ["LESCO"]},
         name="Quarterly tariff adjustment worked out by distribution company",
         description="The quarterly adjustment NEPRA works out for each ex-WAPDA distribution company from its own "
                     "power purchase costs and sales, in rupees per unit. Consumers are billed the single uniform "
                     "rate. " + _QWHEN),
    dict(id="energy.qta_k_electric", module="energy", unit="pkr_per_kwh", frequency="quarterly", source="NEPRA",
         source_url="https://nepra.org.pk/tariff/Distribution%20K-Electric.php", min_value=-20, max_value=20,
         name="Quarterly tariff adjustment, K-Electric, 2005-2016",
         description="The uniform change NEPRA allowed in K-Electric's consumer-end tariff for each quarter's "
                     "variation in fuel prices and power purchase costs, in rupees per unit, for all consumers "
                     f"except lifeline consumers, January 2005 to March 2016. {_SIGN} In 2013-2015 it nets in the "
                     "return of a share of K-Electric's profits. Dated at the end of the quarter it adjusts."),
]


def month_end(ym: str) -> date:
    y, m = int(ym[:4]), int(ym[5:7])
    return date(y, m, calendar.monthrange(y, m)[1])


def records(data: dict, today: date | None = None) -> list[Record]:
    """The data file -> records. Pure."""
    today = today or date.today()
    out = []
    for r in data["uniform"]:
        d = month_end(r["month"])
        out.append(Record("energy.fca_uniform", d, r["value"]))
        if r.get("actual_fuel_cost") is not None:
            out.append(Record("energy.fca_uniform_actual_fuel_cost", d, r["actual_fuel_cost"]))
        if r.get("reference_fuel_cost") is not None:
            out.append(Record("energy.fca_uniform_reference_fuel_cost", d, r["reference_fuel_cost"]))
    out += [Record("energy.fca_k_electric", month_end(r["month"]), r["value"]) for r in data["k_electric"]]
    out += [Record("energy.disco.fca", month_end(r["month"]), r["value"], {"disco": r["disco"]}) for r in data["worked_out"]]
    out += [Record("energy.fca_forward", month_end(r["to"]), r["value"]) for r in data["forward"]
            if month_end(r["to"]) <= today]
    out += [Record("energy.disco.ppp_adjustment", month_end(r["month"]), r["value"], {"disco": r["disco"]})
            for r in data.get("ppp_monthly", [])]
    out += [Record("energy.qta_uniform", month_end(r["to"]), r["value"]) for r in data.get("qta_uniform", [])]
    out += [Record("energy.disco.qta", month_end(r["to"]), r["value"], {"disco": r["disco"]})
            for r in data.get("qta_worked_out", [])]
    out += [Record("energy.qta_k_electric", month_end(r["to"]), r["value"]) for r in data.get("qta_k_electric", [])]
    return out


# data file key -> series, for the figures that carry their decision (and every print when revised)
SERIES_KEYS = {"uniform": "energy.fca_uniform", "k_electric": "energy.fca_k_electric", "worked_out": "energy.disco.fca",
               "ppp_monthly": "energy.disco.ppp_adjustment", "qta_uniform": "energy.qta_uniform",
               "qta_worked_out": "energy.disco.qta", "qta_k_electric": "energy.qta_k_electric"}


def check(data: dict) -> list[str]:
    """What must hold before the file is loaded. Pure."""
    problems = []
    for name in SERIES_KEYS:
        seen = set()
        for r in data.get(name, []):
            key = (r.get("disco"), r.get("month") or r["to"])
            if key in seen:
                problems.append(f"{name}: {key} twice")
            seen.add(key)
            if r["decision"] not in data["decisions"]:
                problems.append(f"{name} {key}: decision {r['decision']} not listed")
            prints = r.get("prints") or []
            if prints and abs(prints[-1][0] - r["value"]) > 1e-9:
                problems.append(f"{name} {key}: the last print {prints[-1][0]} is not the value {r['value']}")
            if prints and [p[2] for p in prints] != sorted(p[2] for p in prints):
                problems.append(f"{name} {key}: prints out of date order")
            # a float artefact (Ps -12.207 / 100 = -0.12207000000000001) would become a 17-decimal vintage
            if any(round(v, 6) != v for v in [r["value"], *(p[0] for p in prints)]):
                problems.append(f"{name} {key}: more than 6 decimals in {r['value']}")
    for name in ("qta_uniform", "qta_worked_out", "qta_k_electric"):
        for r in data.get(name, []):
            if not r["from"] <= r["to"]:
                problems.append(f"{name} {r}: period ends before it starts")
    for r in data["uniform"]:
        a, ref = r.get("actual_fuel_cost"), r.get("reference_fuel_cost")
        if a is not None and ref is not None and abs((a - ref) - r["value"]) > 0.00051:
            problems.append(f"uniform {r['month']}: actual {a} - reference {ref} != {r['value']}")
    return problems


class NepraFcaJob(IngestionJob):
    name = "nepra_fca"
    source = "NEPRA"

    def fetch(self, backfill: bool = False) -> list[FetchedFile]:
        with open(DATA, "rb") as f:
            return [FetchedFile("nepra_fca.json", f.read(), date.today())]

    def parse(self, f: FetchedFile) -> list[Record]:
        data = json.loads(f.content)
        problems = check(data)
        if problems:
            raise ValueError("nepra_fca.json: " + "; ".join(problems[:10]))
        return records(data)
