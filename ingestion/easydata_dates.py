"""One date per period for SBP EasyData's monthly, quarterly, half-yearly and yearly tables.

In those tables a date stands for the whole period and is its last day. SBP types another day now and then
(30 October, 28 February in a leap year) and sometimes adds the right one weeks later without taking the
first away: 216 monthly series held two points for the same month by January 2027, and 1,200 more had a
month whose date was a day or two short. Everything that reads EasyData goes through `one_per_period`: the
sync that stores the points and the audit that compares them, or the audit would put the second date back.
Pure, no database or network.
"""
from __future__ import annotations

import calendar
from datetime import date
from typing import Iterable

PERIODIC = frozenset({"monthly", "quarterly", "half_yearly", "annual"})

# Tables whose points carry a day of their own, kept as SBP gives it: the last Friday of the month, the day a
# rate took effect.
OWN_DAY = frozenset({"TS_GP_BAM_SIRFE25_M", "TS_GP_MFS_TAOSB_M", "TS_GP_MFS_TDOSB_M", "TS_GP_MFS_TIOSB_M"})

# How far before the period's last day a date still counts as a mistyped last day. Further off it means
# something: the confidence surveys are dated the 1st.
SLIP_DAYS = 3

# Single dates read wrong by more than that, or in an OWN_DAY table.
TYPED: dict[tuple[str, date], date] = {
    # February 2015 of the foreign-investment summary. TS_GP_FI_FIPK_M has the same 90.081412 on 28 February.
    ("TS_GP_FI_SUMFIPK_M", date(2015, 2, 1)): date(2015, 2, 28),
    # Every other month of this table since November 2021 is dated its last day.
    ("TS_GP_BAM_SIRFE25_M", date(2026, 7, 30)): date(2026, 7, 31),
}

# Months SBP lists under two days with different figures, and which row is the one it publishes elsewhere.
# The later day is taken unless this says "earlier"; an entry also stops the audit's notice about the month.
SETTLED: dict[tuple[str, date], str] = {
    # M3 archive workbook: coins 9,025.14779, other deposits 4,524,726.09 = the 31 August rows.
    ("TS_GP_BAM_M3_M", date(2022, 8, 31)): "later",
    # Statistical bulletins of November and December 2026, table 2.1. July and August: all 77 and 73 of 77
    # figures are the 30th's (the other four were revised again); the 31st is an older print, 51.2 million
    # off on federal securities. October: all 77 are the 31st's; the 30th is rounded to a million.
    ("TS_GP_BAM_CBS_M", date(2026, 7, 31)): "earlier",
    ("TS_GP_BAM_CBS_M", date(2026, 8, 31)): "earlier",
    ("TS_GP_BAM_CBS_M", date(2026, 10, 31)): "later",
}


def dataset_code(easydata_key: str) -> str:
    """The table a series key belongs to: 'TS_GP_BAM_CBS_M.CBS005000' -> 'TS_GP_BAM_CBS_M'."""
    return easydata_key.split(".", 1)[0]


def period_date(code: str, frequency: str, d: date) -> date:
    """The date we store for a point SBP dates `d`."""
    if (code, d) in TYPED:
        return TYPED[code, d]
    if frequency not in PERIODIC or code in OWN_DAY:
        return d
    last = d.replace(day=calendar.monthrange(d.year, d.month)[1])
    return last if (last - d).days <= SLIP_DAYS else d


def one_per_period(easydata_key: str, frequency: str, points: Iterable[tuple[date, float | None]]
                   ) -> tuple[dict[date, float | None], list[tuple[date, float | None, float | None]]]:
    """({date: value}, [(date, kept, other)]) for the points SBP lists for one series: one point per period,
    and the periods it lists under two days with figures that differ."""
    code = dataset_code(easydata_key)
    rows: dict[date, dict[date, float | None]] = {}
    for d, v in points:
        rows.setdefault(period_date(code, frequency, d), {})[d] = v
    out: dict[date, float | None] = {}
    twice: list[tuple[date, float | None, float | None]] = []
    for period, days in rows.items():
        pick = min if SETTLED.get((code, period)) == "earlier" else max
        out[period] = days[pick(days)]
        twice += [(period, out[period], v) for v in days.values() if v != out[period]]
    return out, twice


def unsettled(easydata_key: str, twice: list[tuple[date, float | None, float | None]],
              rel: float = 1e-4) -> list[tuple[date, float | None, float | None]]:
    """The periods of `twice` nobody has checked yet whose figures differ by more than rounding."""
    code = dataset_code(easydata_key)
    return [(d, a, b) for d, a, b in twice if (code, d) not in SETTLED
            and (a is None or b is None or abs(a - b) > rel * max(abs(a), abs(b)))]
