"""The customs and sales tax documents FBR replaces every fiscal year and a person has to add.

The regulatory duty and additional customs duty SROs, the Fifth Schedule and the Sales Tax Act are new files every
year, and each job reads them from a fixed list (`SROS`, `RULES`, `EDITIONS`). A list nobody extended reads last
year's file again and looks healthy, so `scheduler.editions_check` looks every day: from 15 June for the year that
starts on 1 July. The tariff's job finds its new edition on FBR's page by itself; what counts there is the table.
"""
from __future__ import annotations

from datetime import date, timedelta

from ingestion.jobs import (
    fbr_additional_duty, fbr_customs_concessions, fbr_regulatory_duty, fbr_sales_tax_schedules,
)
from ingestion.jobs.fbr_customs_tariff import fiscal_year

LEAD = timedelta(days=16)   # 15 June looks at the year that starts on 1 July
TARIFF_MONTHS = (11, 12, 1, 2, 3, 4, 5)   # FBR puts the tariff up between August and November

# what, where it is listed, when FBR put up the FY2026-27 file
LISTS = (
    ("the regulatory duty SRO", "ingestion/jobs/fbr_regulatory_duty.py SROS", fbr_regulatory_duty.SROS, "30 June"),
    ("the additional customs duty SRO", "ingestion/jobs/fbr_additional_duty.py RULES", fbr_additional_duty.RULES,
     "30 June"),
    ("the Sales Tax Act", "ingestion/jobs/fbr_sales_tax_schedules.py EDITIONS", fbr_sales_tax_schedules.EDITIONS,
     "17 July"),
    ("the Fifth Schedule (concessions)", "ingestion/jobs/fbr_customs_concessions.py EDITIONS",
     fbr_customs_concessions.EDITIONS, "25 August"),
)


def missing(today: date, tariff_fy: int | None) -> tuple[str, list[str]]:
    """(fiscal year, each document that year still lacks). `tariff_fy`: the newest year in customs_tariff."""
    d = today + LEAD
    fy = d.year + (d.month >= 7)
    out = [f"{what}: add it to {where} (the last one went up on {posted})"
           for what, where, years, posted in LISTS if max(years) < fy]
    if today.month in TARIFF_MONTHS and (tariff_fy or 0) < fy:
        out.append("the customs tariff: fbr_customs_tariff has not found it on FBR's tariff page; add its file to "
                   "ingestion/jobs/fbr_customs_tariff.py EDITIONS")
    return fiscal_year(fy), out
