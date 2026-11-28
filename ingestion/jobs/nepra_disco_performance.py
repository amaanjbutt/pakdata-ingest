"""nepra_disco_performance - NEPRA's Performance Evaluation Reports of the distribution companies.

Source: NEPRA's "Performance Reports" publications page lists one report per fiscal year for the
distribution companies (FY2012-13 →, each restating the previous two to four years) and, since
Jul–Dec 2024, a half-year report with every table month by month:
    https://nepra.org.pk/publications/Performance%20Reports.php

Series (dimension `disco`, the company code from `ingestion/discos_pk.py`):
    energy.disco.<metric>            annual, dated 30 June of the fiscal year (ingestion/nepra_per.py
                                     METRICS: T&D losses vs target, recovery, SAIFI, SAIDI, load
                                     shedding, complaints, fatal accidents, fault rate, ...)
    energy.disco.<metric>_monthly    month by month from the half-year reports (energy bought / sold /
                                     lost, billing and collection by sector, receivables by debtor)
    energy.disco.consumers_by_category   quarter-end consumers by tariff category

Parsing lives in `ingestion/nepra_per.py` (pure). The newest report's print of a figure is the
current value — reports are read oldest → newest, and the framework keeps the last value per point;
every earlier print is a vintage (`scripts/vintages_nepra_per.py` builds the vintage source).

nepra.org.pk answers only Pakistani traffic, so this runs from the owner's PC when NEPRA posts a
report (the annual one around February, the half-year one around February too):
    ops/deploy/load_from_pc.sh nepra_disco_performance --commit
A report NEPRA lists but no longer serves (FY2023-24's link 404s since 2025) is fetched from the
Internet Archive's copy of the same URL.
"""
from __future__ import annotations

import html
import io
import logging
import re
import zipfile
from dataclasses import dataclass
from datetime import date
from urllib.parse import quote, urljoin

from ingestion import nepra_per as P
from ingestion.framework import FetchedFile, IngestionJob, Record

log = logging.getLogger("pakdata.ingest")

INDEX = "https://nepra.org.pk/publications/Performance%20Reports.php"
SOURCE_URL = INDEX
WAYBACK = "https://archive.org/wayback/available?url="

_DESC_A = "NEPRA's performance evaluation of the distribution companies, by fiscal year (FY2010-11 onward)."
_DESC_M = "NEPRA's half-year performance reports, month by month (July 2024 onward)."


def _catalog() -> list[dict]:
    out = []
    for m in P.METRICS.values():
        out.append(dict(id=P.series_id(m.id), module="energy", name=f"{m.name} by distribution company",
                        unit=m.unit, frequency="annual", source="NEPRA", source_url=SOURCE_URL, min_value=None,
                        max_value=m.max_value, description=f"{m.lead} {_DESC_A}",
                        dimensions={"disco": ["LESCO"]}))
    for m in P.MONTHLY.values():
        dims = {"disco": ["LESCO"]}
        if m.id in ("billing_monthly", "collection_monthly", "recovery_monthly"):
            dims["sector"] = ["total"]
        elif m.id == "receivables_monthly":
            dims["debtor"] = ["total"]
        elif m.id == "consumers_by_category":
            dims["category"] = ["total"]
        out.append(dict(id=P.series_id(m.id), module="energy", name=f"{m.name} by distribution company",
                        unit=m.unit, frequency="quarterly" if m.id == "consumers_by_category" else "monthly",
                        source="NEPRA", source_url=SOURCE_URL, min_value=None, max_value=m.max_value,
                        description=f"{m.lead} {_DESC_M}", dimensions=dims))
    return out


CATALOG = _catalog()


@dataclass(frozen=True)
class Report:
    url: str
    title: str
    fy: int            # start year of the fiscal year it evaluates
    half_year: bool

    @property
    def key(self) -> str:
        return f"{self.fy}-{(self.fy + 1) % 100:02d}" + ("-h1" if self.half_year else "")


_FY = re.compile(r"(20\d\d)\s*[-–]\s*(\d{2,4})")


def list_reports(page: str, base: str = INDEX) -> list[Report]:
    """The distribution-company reports on NEPRA's publications page (title → fiscal year).
    Pure."""
    out: dict[str, Report] = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S | re.I):
        hrefs = re.findall(r'href="([^"]+\.pdf)"', row, re.I)
        if not hrefs:
            continue
        title = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", row))).strip()
        t = title.lower()
        if not re.search(r"distribution compan|discos|dsicos", t):
            continue   # generation, transmission and HSE reports
        half = bool(re.search(r"jul\w*\s*[-–]\s*dec\w*\s*(20\d\d)", t))
        if half:
            fy = int(re.search(r"jul\w*\s*[-–]\s*dec\w*\s*(20\d\d)", t).group(1))
        else:
            m = _FY.search(title)
            if not m:
                m2 = re.search(r"\b(20\d\d)\b", title)
                if not m2:
                    continue
                fy = int(m2.group(1)) - 1   # "PER 2021" = FY2020-21
            else:
                fy = int(m.group(1))
        url = urljoin(base, quote(html.unescape(hrefs[0]), safe="/:%()&,'+"))
        rep = Report(url, title, fy, half)
        out.setdefault(rep.key, rep)
    return sorted(out.values(), key=lambda r: (r.fy + (0.5 if r.half_year else 0)))


def same_figure(a: P.Print, b: P.Print) -> bool:
    """Two prints show the same figure when they agree to the coarser one's decimals (96.13 and
    a later reprint's 96.1) — the rule scripts/vintages_core.py applies to vintage chains. Pure."""
    return abs(a.value - b.value) <= 0.5 * 10 ** -min(a.dp, b.dp) * (1 + 1e-9)


def to_records(prints_by_report: list[list[P.Print]]) -> list[Record]:
    """Reports oldest → newest; within each the year's own table beats a restatement; across
    them the newest print wins — unless it only reprints the same figure with fewer decimals,
    when the finer one stays (otherwise the vintage rebuild would call the rounding a revision).
    Pure."""
    cur: dict[tuple, P.Print] = {}
    for prints in prints_by_report:
        for k, p in P.latest_prints(prints).items():
            old = cur.get(k)
            if old is not None and same_figure(old, p) and old.dp >= p.dp:
                continue
            cur[k] = p
    return [Record(p.series_id, p.period, p.value, p.dims) for p in cur.values()]


BUNDLE = "nepra_per_reports.zip"
_NAME = re.compile(r"nepra_per_(\d{4})-\d{2}(-h1)?\.pdf$")


def bundle(reports: list[tuple[str, bytes]]) -> bytes:
    """Every report in one zip, oldest first: a figure's value depends on all its prints."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for name, body in reports:
            z.writestr(name, body)
    return buf.getvalue()


def unbundle(content: bytes) -> list[tuple[str, bytes]]:
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        return [(n, z.read(n)) for n in z.namelist() if _NAME.match(n)]


def report_prints(name: str, body: bytes) -> list[P.Print]:
    m = _NAME.match(name)
    if not m:
        raise ValueError(f"unexpected file name {name}")
    return P.report_prints(body, int(m.group(1)), half_year=bool(m.group(2)))[0]


class NepraDiscoPerformanceJob(IngestionJob):
    name = "nepra_disco_performance"
    source = "NEPRA"

    def _get_pdf(self, url: str) -> bytes | None:
        try:
            body = self.http_get(url)
            if body[:4] == b"%PDF":
                return body
        except Exception:  # noqa: BLE001 — fall back to the archived copy
            pass
        import json

        host_path = url.split("://", 1)[1]
        candidates = []
        try:  # the archive's nearest capture of this URL
            snap = json.loads(self.http_get(WAYBACK + quote(host_path, safe="/:%")))
            closest = snap.get("archived_snapshots", {}).get("closest") or {}
            if closest.get("available"):
                ts = closest["timestamp"]
                candidates.append(f"https://web.archive.org/web/{ts}id_/{closest['url'].split(f'/{ts}/', 1)[1]}")
        except Exception:  # noqa: BLE001 — the lookup API is flaky; the redirects below still work
            pass
        # "/web/2id_/URL" redirects to the newest capture; NEPRA's pages were captured under www. too
        candidates += [f"https://web.archive.org/web/2id_/https://{h}" for h in (host_path, "www." + host_path)]
        for c in candidates:
            try:
                body = self.http_get(c)
                if body[:4] == b"%PDF":
                    return body
            except Exception:  # noqa: BLE001
                continue
        return None

    def fetch(self, backfill: bool = False) -> list[FetchedFile]:
        page = self.http_get(INDEX).decode("utf-8", "replace")
        reports = list_reports(page)
        if not reports:
            raise RuntimeError("no distribution-company reports found on NEPRA's Performance Reports page")
        got, missing = [], []
        for r in reports:
            body = self._get_pdf(r.url)
            if body is None:
                missing.append(r.key)
                continue
            got.append((f"nepra_per_{r.key}.pdf", body))
        if not got:
            raise RuntimeError(f"none of NEPRA's {len(reports)} distribution reports could be downloaded")
        if missing:
            log.warning("%s: reports unreachable at NEPRA and the archive: %s", self.name, ", ".join(missing))
        return [FetchedFile(filename=BUNDLE, content=bundle(got), when=date.today())]

    def parse(self, f: FetchedFile) -> list[Record]:
        reports = unbundle(f.content) if f.filename.endswith(".zip") else [(f.filename, f.content)]
        prints = []
        for name, body in reports:
            p = report_prints(name, body)
            if not p:
                raise ValueError(f"no DISCO tables parsed from {name}")
            prints.append(p)
        return to_records(prints)
