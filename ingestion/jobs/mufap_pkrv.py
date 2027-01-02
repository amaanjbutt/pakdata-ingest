"""mufap_pkrv — MUFAP rupee yield curves (PKRV conventional + PKISRV Islamic), daily.

Source: MUFAP publishes daily PKRV sheets under the Pricing section. The page is
a JS app, but the underlying data API is a plain POST that returns the full file
list with direct download URLs:

    POST https://www.mufap.com.pk/WebRegulations/GetSecpFileById
         {"fk_HeaderSubMenuTabId": 46}
    -> {"data": [{"Title": "PKRV22072026", "Date": "/Date(ms)/",
                  "FilePath": "/Upload/WebDoc/IndustryStatictics/PKRV...csv"}, ...]}

Recent daily files are small CSVs:

    Tenor,Mid Rate,Change
    1W,11.52,0.00
    ...
    20Y,12.39,0.05

We ingest the Mid Rate per tenor as `pkrv.<tenor>` (e.g. pkrv.3m, pkrv.10y). The
observation date comes from the file Title (PKRV + DDMMYYYY). Some days are an
Excel workbook, and from 2022 to early 2024 the sheet is the brokers' panel under
several headers (parse_pkrv_csv).

Licensing: PKRV are FMAP/MUFAP benchmark rates that can carry redistribution
terms. Per confirmation from the operator, these series are published active.
"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import date, datetime, timedelta, timezone

from app import db
from ingestion.framework import FetchedFile, Record
from ingestion.listed_files import ListedFile, ListedFilesJob

LIST_URL = "https://www.mufap.com.pk/WebRegulations/GetSecpFileById"
FILE_BASE = "https://www.mufap.com.pk"
PKRV_TAB_ID = 46
INCREMENTAL_FILES = 5  # of each curve, read on every run; older days only when we don't hold them (listed_files)

# Canonical PKRV tenor order (mirrors the CSV rows).
TENORS = ["1w", "2w", "1m", "2m", "3m", "4m", "6m", "9m", "1y", "2y", "3y",
          "4y", "5y", "6y", "7y", "8y", "9y", "10y", "15y", "20y"]
# PKISRV (Islamic) publishes a shorter benchmark curve.
PKISRV_TENORS = ["1m", "3m", "6m", "9m", "1y"]


# Older files (to early 2024) are a panel of broker quotes with day-bucket tenors:
# "TENOR,AHL,ALFA,BCAP,...,FMAP" / "0-7days,21.75,..." — the PKRV is the FMAP column.
_AVERAGE = ("fmap", "avg", "average", "avg rate")
_DAY_BUCKETS = {"0-7": "1w", "8-15": "2w", "16-30": "1m", "31-60": "2m", "61-90": "3m",
                "91-120": "4m", "121-180": "6m", "181-270": "9m", "271-365": "1y"}


def listed_on(item: dict) -> date | None:
    """The Pakistani day MUFAP's list gives a file ("/Date(1794423600000)/"). Pure."""
    ms = re.search(r"\d+", str(item.get("Date", "")))
    return (datetime.fromtimestamp(int(ms.group()) / 1000, timezone.utc) + timedelta(hours=5)).date() if ms else None


def daily_files(items: list[dict], prefix: str) -> list[tuple[date, str]]:
    """[(day, url)] of a prefix's daily files in MUFAP's list, newest first; for a day with two files the later one
    comes last, so it is the one kept. The day is the title's, unless the file's name and the list's own date both
    say another: 'PKRV24072024' is also the title of 24 July 2023. Pure."""
    out: list[tuple[date, int, str]] = []
    for item in items:
        path = str(item.get("FilePath", ""))
        m = re.match(rf"^{prefix}(\d{{8}})$", str(item.get("Title", "")).strip())
        if not m or not path.lower().split("?")[0].endswith((".csv", ".xlsx", ".xls")):
            continue
        try:
            day = datetime.strptime(m.group(1), "%d%m%Y").date()
        except ValueError:
            continue
        named = re.search(rf"/{prefix}(\d{{8}})", path)
        listed = listed_on(item)
        if named and listed and named.group(1) != m.group(1):
            day = listed if f"{listed:%d%m%Y}" == named.group(1) else day
        out.append((day, int(item.get("PkId") or 0), FILE_BASE + path))
    return [(d, url) for d, _, url in sorted(out, key=lambda t: (-t[0].toordinal(), t[1]))]


def file_text(content: bytes) -> str:
    """A MUFAP price or yield file as CSV text: some days are an Excel workbook (now and then named .csv), a few of
    2022 the terminal's own page with the columns kept apart by spaces."""
    if content[:4] == b"PK\x03\x04":
        import openpyxl

        sheet = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True).worksheets[0]
        out = io.StringIO()
        csv.writer(out).writerows([f"{c:%Y-%m-%d}" if isinstance(c, datetime) else round(c, 6) if isinstance(c, float)
                                   else c for c in row] for row in sheet.iter_rows(values_only=True))
        return out.getvalue()
    if b"schemas-microsoft-com:office:spreadsheet" in content[:500]:  # 18 March 2026: the workbook saved as XML (.xls)
        import xml.etree.ElementTree as ET

        ss, out = "{urn:schemas-microsoft-com:office:spreadsheet}", io.StringIO()
        for row in ET.fromstring(content).find(f"{ss}Worksheet").iter(f"{ss}Row"):
            cells: list[str] = []
            for cell in row.iter(f"{ss}Cell"):
                cells += [""] * (int(cell.get(f"{ss}Index", 0)) - 1 - len(cells))  # empty cells are left out
                data = cell.find(f"{ss}Data")
                value = "" if data is None else "".join(data.itertext())
                number = data is not None and data.get(f"{ss}Type") == "Number"
                cells.append(str(round(float(value), 6)) if number else value[:10] if data is not None
                             and data.get(f"{ss}Type") == "DateTime" else value)
            csv.writer(out).writerow(cells)
        return out.getvalue()
    text = content.decode("utf-16" if content[:2] == b"\xff\xfe" else "utf-8", errors="replace")
    if "," not in text:
        text = re.sub(r"(?<=\d)[ \t]+(?=\d)|[ \t]{2,}", ",", re.sub(r"(?m)^[ \t]+(?=\d)", "", text))
    return text


def _norm_tenor(text: str) -> str | None:
    """'1 - Month' / '10Y' / '6-Month' / '0-7days' -> '1m' / '10y' / '6m' / '1w'. Pure."""
    s = re.fullmatch(r"(\d+)\s*s", text.strip().lower())  # '1s' … '9s' in June-August 2023: months, between 2wk and 1y
    if s:
        return f"{s.group(1)}m"
    b = re.match(r"^\s*(\d+)\s*-\s*(\d+)\s*days?\s*$", text.strip().lower())
    if b:
        return _DAY_BUCKETS.get(f"{b.group(1)}-{b.group(2)}")
    m = re.search(r"(\d+)\s*[-\s]?\s*(week|month|year|w|m|y)", text.strip().lower())
    if not m:
        return None
    unit = {"week": "w", "month": "m", "year": "y"}.get(m.group(2), m.group(2))
    return f"{m.group(1)}{unit}"


def parse_pkrv_csv(text: str, obs_date: date) -> list[Record]:
    """Parse a daily PKRV CSV (Tenor,Mid Rate,Change) into per-tenor records. Pure."""
    reader = csv.reader(io.StringIO(text))
    rows = [r for r in reader if r]
    if any("kibor" in (c or "").lower() for r in rows[:3] for c in r):
        raise ValueError("not a PKRV CSV (a KIBOR sheet under a PKRV title)")
    # Locate the 'Tenor' header row — older issues carry preamble/title lines
    # above it rather than starting with the header.
    header_idx = None
    for i, row in enumerate(rows[:10]):
        first = (row[0] or "").strip().lower() if row else ""
        if "tenor" in first or first == "userid":  # "userid": the 2022-24 broker-panel files
            header_idx = i
            break
        # June-October 2023 and some days of 2022: the panel without a word over the tenors
        if not first and any((c or "").strip().lower() in _AVERAGE for c in row):
            header_idx = i
            break
    if header_idx is None:
        raise ValueError("not a PKRV CSV (missing Tenor header)")
    # The rate column: "Mid Rate" in the current layout; in the broker-panel layouts the
    # published rate is the panel average — "FMAP" (2023-24) or "Avg" (2022-24). Column 1
    # there is a single broker's quote.
    header = [(c or "").strip().lower() for c in rows[header_idx]]
    col = next((i for i, c in enumerate(header) if c.startswith("mid")), None)
    if col is None:
        col = next((i for i, c in enumerate(header) if c in _AVERAGE), None)
    if col is None:
        if len([c for c in header if c]) > 3:
            raise ValueError(f"PKRV CSV with an unknown rate column: {header}")
        col = 1
    records: list[Record] = []
    for row in rows[header_idx + 1:]:
        if len(row) <= col:
            continue
        tenor = _norm_tenor(next((c for c in row if (c or "").strip()), ""))
        if tenor is None or not re.match(r"^\d+[wmy]$", tenor):
            continue
        try:
            mid = float(str(row[col]).strip())
        except ValueError:
            continue
        if mid <= 0:  # a blank quote, not a rate
            continue
        records.append(Record(f"pkrv.{tenor}", obs_date, mid, {}))
    if not records:
        raise ValueError("no tenor rows parsed from PKRV CSV")
    return records


def parse_pkisrv_csv(text: str, obs_date: date) -> list[Record]:
    """Parse the PKISRV (Islamic) daily CSV. The Shariah yield curve is embedded
    in the right-hand columns under a 'Tenor | PKISRV Rates (Yields)' header
    (the left columns carry per-sukuk instrument prices, ignored here). Pure."""
    reader = csv.reader(io.StringIO(text))
    rows = [r for r in reader if any(c.strip() for c in r)]
    # Locate the curve's header cell to learn which two columns hold tenor+yield.
    tcol = ycol = None
    for row in rows:
        for i, cell in enumerate(row):
            if cell.strip().lower() == "tenor" and i + 1 < len(row):
                tcol, ycol = i, i + 1
                break
        if tcol is not None:
            break
    if tcol is None:
        raise ValueError("PKISRV curve header not found")
    records: list[Record] = []
    for row in rows:
        if len(row) <= ycol:
            continue
        tenor = _norm_tenor(row[tcol])
        if tenor is None or not re.match(r"^\d+[wmy]$", tenor):
            continue
        m = re.search(r"-?\d+(?:\.\d+)?", row[ycol])
        if not m:
            continue
        if float(m.group(0)) <= 0:  # placeholder, not a yield (see parse_pkrv_csv)
            continue
        records.append(Record(f"pkisrv.{tenor}", obs_date, float(m.group(0)), {}))
    if not records:
        raise ValueError("no tenor rows parsed from PKISRV CSV")
    return records


# Curves ingested by this job: (title prefix, series prefix, parser).
_CURVES = [
    ("PKRV", "pkrv", parse_pkrv_csv),
    ("PKISRV", "pkisrv", parse_pkisrv_csv),
]


class MufapPkrvJob(ListedFilesJob):
    name = "mufap_pkrv"
    source = "MUFAP"

    def _all_files(self) -> list[dict]:
        resp = self._post_json(LIST_URL, {"fk_HeaderSubMenuTabId": PKRV_TAB_ID})
        return json.loads(resp)["data"]

    def _post_json(self, url: str, body: dict) -> str:
        from ingestion import http_client

        return http_client.post(url, json=body, timeout=45).text

    def fetch(self, backfill: bool = False) -> list[FetchedFile]:
        items = self._all_files()
        files = [ListedFile(prefix, d, url, f"{prefix}{d:%d%m%Y}.csv")
                 for prefix, _sp, _parser in _CURVES for d, url in daily_files(items, prefix)]
        return self.fetch_listed(files, INCREMENTAL_FILES, backfill)

    def held_days(self, since: date) -> set[tuple[str, date]]:
        kinds = {f"rates.{sp}.{t}": prefix for prefix, sp, _parser in _CURVES for t in TENORS}
        return {(kinds[r["series_id"]], r["obs_date"]) for r in db.query(
            "SELECT series_id, obs_date FROM observations WHERE series_id = ANY(%(ids)s) AND obs_date >= %(since)s",
            {"ids": list(kinds), "since": since})}

    def parse(self, f: FetchedFile) -> list[Record]:
        text = file_text(f.content)
        # Dispatch by filename prefix — longest prefix first so PKISRV beats PKRV.
        for prefix, _sp, parser in sorted(_CURVES, key=lambda c: -len(c[0])):
            if f.filename.upper().startswith(prefix):
                return parser(text, f.when)
        raise ValueError(f"unknown MUFAP curve file: {f.filename}")
