"""nepra_soi - NEPRA's State of Industry Reports: every power plant's year, and what the power bought from it cost.

One report a year since 2004 (2009 -> read here), each restating the five fiscal years to its date.
Series (annual, dated 30 June, the end of the fiscal year):
    energy.generation.plant_annual         GWh by `plant` (FY2007-08 ->), K-Electric's own plants, small and
    energy.capacity.plant_annual           captive producers and closed stations included; MW (June 2004 ->)
                                           (`unit` for Guddu's blocks)
    energy.generation.national_annual      the national totals printed under those tables (FY2003-04 ->;
    energy.capacity.national_annual        capacity June 2006 ->)
    energy.power_imports.iran              GWh imported from Iran (FY2003-04 ->)
    energy.power_purchases.plant / .total  units bought for the ex-WAPDA companies and K-Electric's share, ...
    energy.energy_payments.plant           ... the energy payment (EPP) and ...
    energy.capacity_payments.plant         ... the capacity payment (CPP) of each plant or seller, VERIFIED
    energy.energy_payments.verified, energy.capacity_payments.verified   their printed totals (FY2017-18 ->)
    energy.energy_payments.fuel, energy.capacity_payments.fuel           the same payments as INVOICED, by `fuel`
    energy.energy_payments.invoiced, energy.capacity_payments.invoiced   their printed totals (FY2017-18 ->)
Invoiced and verified amounts are two tables of the same report and are never mixed in one series. Neither says
the money was paid. NEPRA moved what wind and solar plants are due from the energy to the capacity column in both,
in different years: by fuel from FY2019-20, by plant from FY2022-23 (the 2024 report). Years compare only without
them (or with both columns added up).

A figure a later report changed carries every print that differs (`fy`: [[report, value], ...], oldest
first); the last one is the value. A plant a later report leaves blank after printing a figure for it is
0 from that report on: the report's rows add up to its printed total only that way.

Source: https://nepra.org.pk/publications/State%20of%20Industry%20Reports.php (PDFs; the 2010 and 2012
tables are pictures). The figures are read off the reports and checked before they are committed to
    backend/data/electricity/nepra_soi.json
How the file is made and checked: docs/ingestion.md. This job reads only that file (no network), so it runs
in the api container after a deploy that changes it:
    docker compose -f docker-compose.server.yml exec -T api python -m ingestion.run nepra_soi
It also writes the file's public notes (`observation_notes`: figures NEPRA prints twice, on the wrong row or
with a digit too many), some of them on the months of `energy.generation.plant`.
Vintages: scripts/vintages_nepra_soi.py builds the vintage source (source `nepra_soi`) from the same file.
"""
from __future__ import annotations

import json
import os
from collections import defaultdict
from datetime import date

from app import db
from ingestion.framework import FetchedFile, IngestionJob, Record
from ingestion.plants_pk import PLANTS, plant_fuel

DATA = os.path.join(os.path.dirname(__file__), "..", "..", "data", "electricity", "nepra_soi.json")
SOURCE_URL = "https://nepra.org.pk/publications/State%20of%20Industry%20Reports.php"

GENERATION, CAPACITY = "energy.generation.plant_annual", "energy.capacity.plant_annual"
UNITS_BOUGHT, UNITS_TOTAL = "energy.power_purchases.plant", "energy.power_purchases.total"
ENERGY, ENERGY_TOTAL = "energy.energy_payments.plant", "energy.energy_payments.verified"
CAPACITY_PAY, CAPACITY_PAY_TOTAL = "energy.capacity_payments.plant", "energy.capacity_payments.verified"
ENERGY_FUEL, ENERGY_INVOICED = "energy.energy_payments.fuel", "energy.energy_payments.invoiced"
CAPACITY_FUEL, CAPACITY_INVOICED = "energy.capacity_payments.fuel", "energy.capacity_payments.invoiced"

# rows of the payment table that are a company or a group of stations, not one plant: name -> fuel
SELLERS = {
    "WAPDA hydel stations (together)": "Hydel",
    "GENCO-I (Jamshoro)": "Furnace oil",
    "GENCO-II (Guddu)": "Gas",
    "GENCO-III (Muzaffargarh)": "Furnace oil",
    "GENCO-IV (Lakhra)": "Local coal",
    "Imports from Iran (Tavanir)": "Imports",
    "Small power producers (together)": "Mixed",
}
HYDEL = "WAPDA hydel stations (together)"
EVIDENCE = "nepra_soi: "   # marks the notes this job owns

_FY = "Fiscal years end on 30 June, the date of each figure."
_MOVED = ("Wind and solar plants' amounts are counted as capacity payments from 2022-23 and as energy payments "
          "before that.")
_MOVED_FUEL = ("Wind and solar are counted as capacity payments from 2019-20 and as energy payments before that.")
_VERIFIED = "Amounts verified as payable, from NEPRA's State of Industry Reports."
_INVOICED = ("Amounts invoiced by the power plants (for 2019-20, verified as payable), from NEPRA's State of Industry "
             "Reports.")
_NEGATIVE = "A negative figure is an adjustment of earlier years."


def _c(id: str, name: str, unit: str, lo, hi, description: str, dimensions: dict | None = None) -> dict:
    return dict(id=id, module="energy", name=name, unit=unit, frequency="annual", source="NEPRA", source_url=SOURCE_URL,
                min_value=lo, max_value=hi, description=description, **({"dimensions": dimensions} if dimensions else {}))


CATALOG = [
    _c(GENERATION, "Annual electricity generation by power plant", "gwh", 0, 30_000,
       "Electricity generated in the fiscal year by every power plant in Pakistan, K-Electric's own plants, closed "
       f"stations and small producers included. {_FY}", {"plant": ["Tarbela"]}),
    _c(CAPACITY, "Installed capacity by power plant since 2004", "mw", 0, 10_000,
       "Installed capacity of every power plant in Pakistan on 30 June of each year, K-Electric's own plants, closed "
       "stations and small producers included.", {"plant": ["Tarbela"]}),
    _c("energy.generation.national_annual", "Electricity generation, Pakistan, annual", "gwh", 0, 500_000,
       "Electricity generated in Pakistan in the fiscal year, K-Electric's system and imports from Iran included, as "
       f"totalled in NEPRA's State of Industry Reports. {_FY}"),
    _c("energy.capacity.national_annual", "Installed generation capacity, Pakistan", "mw", 0, 200_000,
       "Installed electricity generation capacity of Pakistan on 30 June of each year, K-Electric's system included."),
    _c("energy.power_imports.iran", "Electricity imported from Iran", "gwh", 0, 5_000,
       f"Electricity Pakistan imported from Iran in the fiscal year. {_FY}"),
    _c(UNITS_BOUGHT, "Electricity bought from each power plant", "gwh", 0, 60_000,
       "Electricity bought in the fiscal year from each power plant or seller on the national grid, in million units "
       f"(GWh), as counted for its payments; it can differ from what the plant generated. {_FY}", {"plant": ["UCH"]}),
    _c(UNITS_TOTAL, "Electricity bought from all power plants", "gwh", 0, 500_000,
       f"Electricity bought in the fiscal year from all power plants on the national grid, in million units (GWh). {_FY}"),
    _c(ENERGY, "Energy payments by power plant", "pkr_mn", -20_000, 1_000_000,
       "What each power plant or seller was due in the fiscal year for the electricity it delivered (mostly fuel), in "
       f"million rupees. {_VERIFIED} {_MOVED} {_NEGATIVE} {_FY}", {"plant": ["UCH"]}),
    _c(ENERGY_TOTAL, "Energy payments to power plants, verified", "pkr_mn", 0, 10_000_000,
       "What all power plants on the national grid were due in the fiscal year for the electricity they delivered, in "
       f"million rupees. {_VERIFIED} {_MOVED} {_FY}"),
    _c(CAPACITY_PAY, "Capacity payments by power plant", "pkr_mn", -20_000, 1_000_000,
       "What each power plant or seller was due in the fiscal year for being available, whether or not it ran, in "
       f"million rupees. {_VERIFIED} {_MOVED} {_NEGATIVE} {_FY}", {"plant": ["UCH"]}),
    _c(CAPACITY_PAY_TOTAL, "Capacity payments to power plants, verified", "pkr_mn", 0, 10_000_000,
       "What all power plants on the national grid were due in the fiscal year for being available, whether or not "
       f"they ran, in million rupees. {_VERIFIED} {_MOVED} {_FY}"),
    _c(ENERGY_FUEL, "Energy payments by fuel, invoiced", "pkr_mn", -20_000, 10_000_000,
       "What power plants on the national grid invoiced in the fiscal year for the electricity they delivered, by fuel, "
       f"in million rupees. {_INVOICED} {_MOVED_FUEL} {_FY}", {"fuel": ["RLNG, gas and diesel"]}),
    _c(ENERGY_INVOICED, "Energy payments to power plants, invoiced", "pkr_mn", 0, 10_000_000,
       "What all power plants on the national grid invoiced in the fiscal year for the electricity they delivered, in "
       f"million rupees. {_INVOICED} {_MOVED_FUEL} {_FY}"),
    _c(CAPACITY_FUEL, "Capacity payments by fuel, invoiced", "pkr_mn", -20_000, 10_000_000,
       "What power plants on the national grid invoiced in the fiscal year for being available, whether or not they "
       f"ran, by fuel, in million rupees. {_INVOICED} {_MOVED_FUEL} {_FY}", {"fuel": ["Nuclear"]}),
    _c(CAPACITY_INVOICED, "Capacity payments to power plants, invoiced", "pkr_mn", 0, 10_000_000,
       "What all power plants on the national grid invoiced in the fiscal year for being available, whether or not "
       f"they ran, in million rupees. {_INVOICED} {_MOVED_FUEL} {_FY}"),
]


def fy_end(fy: str) -> date:
    """'2024-25' -> 30 June 2025."""
    return date(int(fy[:4]) + 1, 6, 30)


def dims_of(row: dict) -> dict:
    return {k: row[k] for k in ("plant", "fuel", "unit") if k in row}


def seller_fuel(name: str) -> str | None:
    return SELLERS.get(name) or plant_fuel(name)


def records(data: dict) -> list[Record]:
    """The data file -> records, each figure's last print. Pure."""
    return [Record(sid, fy_end(fy), prints[-1][1], dims_of(row))
            for sid, rows in data["series"].items() for row in rows for fy, prints in row["fy"].items()]


def _sums(data: dict, sid: str) -> dict[str, float]:
    out: dict[str, float] = defaultdict(float)
    for row in data["series"].get(sid, []):
        for fy, prints in row["fy"].items():
            out[fy] += prints[-1][1]
    return out


# plants - printed total, where a figure we keep is not the one the total was added up from:
# WAPDA's hydel stations are missing from NEPRA's FY2017-18 total, and Master Wind's FY2021-22 units (139.82 GWh)
# are 38.81 in the reports that print that total
KNOWN_GAPS = {(UNITS_BOUGHT, "2017-18"): 26_775.27, (UNITS_BOUGHT, "2021-22"): 101.01}
TOTALS = ((UNITS_BOUGHT, UNITS_TOTAL), (ENERGY, ENERGY_TOTAL), (CAPACITY_PAY, CAPACITY_PAY_TOTAL),
          (ENERGY_FUEL, ENERGY_INVOICED), (CAPACITY_FUEL, CAPACITY_INVOICED))


def check(data: dict) -> list[str]:
    """What must hold before the file is loaded. Pure."""
    problems = []
    names = {p.name for p in PLANTS} | set(SELLERS)
    catalog = {c["id"] for c in CATALOG}
    reports = data["reports"]
    if sorted(reports.values()) != [reports[k] for k in sorted(reports)]:
        problems.append("reports out of date order")
    points = set()
    for sid, rows in data["series"].items():
        if sid not in catalog:
            problems.append(f"{sid}: not in the catalog")
        for row in rows:
            if "plant" in row and row["plant"] not in names:
                problems.append(f"{sid}: {row['plant']!r} is not a registry name")
            for fy, prints in row["fy"].items():
                key = (sid, fy, json.dumps(dims_of(row), sort_keys=True))
                if key in points:
                    problems.append(f"{key} twice")
                points.add(key)
                years = [r for r, _ in prints]
                if years != sorted(set(years)) or any(str(r) not in reports for r in years):
                    problems.append(f"{key}: prints out of order or of an unknown report {years}")
                if any(a[1] == b[1] for a, b in zip(prints, prints[1:])):
                    problems.append(f"{key}: the same figure listed as a change")
                if any(r <= int(fy[:4]) for r in years):
                    problems.append(f"{key}: printed before the year ended")
                if any(round(v, 3) != v for _, v in prints):
                    problems.append(f"{key}: more than 3 decimals")
    for parts, total in TOTALS:
        a, b = _sums(data, parts), _sums(data, total)
        for fy in sorted(b):
            if abs(a.get(fy, 0) - KNOWN_GAPS.get((parts, fy), 0) - b[fy]) > 1.5:
                problems.append(f"{parts} {fy}: rows add up to {a.get(fy, 0):,.2f}, the printed total is {b[fy]:,.2f}")
    seen = set()
    for n in data["notes"]:
        key = (n["series_id"], n["obs_date"], json.dumps(n["dims"], sort_keys=True))
        if key in seen:
            problems.append(f"two notes on {key}")
        seen.add(key)
        if n["series_id"] in catalog:
            y = int(n["obs_date"][:4])
            if (n["series_id"], f"{y - 1}-{y % 100:02d}", key[2]) not in points:
                problems.append(f"a note on a figure that is not there: {key}")
    return problems


class NepraSoiJob(IngestionJob):
    name = "nepra_soi"
    source = "NEPRA"
    notes: list[dict] = []

    def fetch(self, backfill: bool = False) -> list[FetchedFile]:
        with open(DATA, "rb") as f:
            return [FetchedFile("nepra_soi.json", f.read(), date.today())]

    def parse(self, f: FetchedFile) -> list[Record]:
        data = json.loads(f.content)
        problems = check(data)
        if problems:
            raise ValueError("nepra_soi.json: " + "; ".join(problems[:10]))
        self.notes = data["notes"]
        return records(data)

    def upsert(self, validated: list[tuple[Record, bool]]) -> int:
        n = super().upsert(validated)
        self.write_notes()
        return n

    def write_notes(self) -> None:
        """The file's public notes replace the ones this job wrote before; a note written by hand on
        the same point stays."""
        with db.connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM observation_notes WHERE evidence LIKE %s", (EVIDENCE + "%",))
            cur.executemany(
                """INSERT INTO observation_notes (series_id, obs_date, dims, note, kind, evidence)
                   VALUES (%s, %s, %s::jsonb, %s, %s, %s) ON CONFLICT (series_id, obs_date, dims) DO NOTHING""",
                [(n["series_id"], n["obs_date"], json.dumps(n["dims"]), n["note"], n["kind"], EVIDENCE + n["evidence"])
                 for n in self.notes])
