"""mufap_debt_trades — trade-level secondary-market debt transactions.

Source: MUFAP "Debt Instruments Daily Trading" (file-list tab 45). Each PDF is a
running month-to-date list of reported trades in TFCs, Sukuks, PIBs and other debt
instruments:

    BATS / Non-BATS | Trade Date | Issue Name (+ nature) | Issue Date | Maturity |
    Listed/Unlisted | Face Value (per cert) | Trade Volume (units) |
    Trade Value (Rs Mn) | Trade Price (% of FV)

pdfplumber finds no ruled tables, so rows are parsed from text lines. The source
inserts spurious spaces inside numbers ("4 ,995.00", "9 8.40"); the four trailing
numbers are split on the boundary that follows each `.dd`, then de-spaced.

`debt_trades` holds, for every month, the lines of MUFAP's last list of it and nothing else. Each list prints the
month again, and not always the same way: an issuer respelled, a trade moved by a day, three trades made one, often
back and forth from one day to the next. Adding up the lists stored such trades twice. Two equal lines are two trades
(`nth`). So that a bad file can't take trades away, a list counts only when it is headed as running from the 1st of its
month and every line of it was read.
"""
from __future__ import annotations

import io
import json
import logging
import re
from collections import Counter
from dataclasses import astuple, dataclass, fields
from datetime import date, datetime, timedelta
from decimal import Decimal

import pdfplumber

from app import db
from ingestion.framework import FetchedFile
from ingestion.jobs.mufap_pkrv import listed_on
from ingestion.listed_files import ListedFile, ListedFilesJob

log = logging.getLogger("pakdata.ingest")

LIST_URL = "https://www.mufap.com.pk/WebRegulations/GetSecpFileById"
FILE_BASE = "https://www.mufap.com.pk"
TAB_ID = 45
INCREMENTAL_FILES = 2  # this month's last list and the month's before; older months' are asked for after these

# Case-insensitive: since mid-2026 MUFAP prints "Non-Bats" (the old upper-case-only
# pattern silently dropped every such trade) and the occasional "Unliisted" typo.
_ROW_RE = re.compile(
    r"^(BATS|Non-BATS)\s+"
    r"(\d{1,2}-[A-Za-z]{3}-\d{2}|\d{1,2}/\d{1,2}/\d{4})\s+"   # "30/08/2024" once, in August 2024
    r"(.+?)\s+"
    r"([A-Za-z]{3}\s+\d{1,2},\s*\d{4})\s+"
    r"([A-Za-z]{3}\s+\d{1,2},\s*\d{4})\s+"
    r"(Listed|Un-?l+i+sted)\s+"
    r"(.+)$",
    re.I,
)
# Split the trailing run of numbers on the space that follows a "…dd" number end.
_NUM_SPLIT = re.compile(r"(?<=\.\d\d)\s+")
_HEADING = re.compile(r"^From ([A-Z][a-z]{2})[a-z]* 1 to \1[a-z]* \d{1,2}, (\d{4})$")
_LIKE_A_TRADE = re.compile(r"^(BATS|Non-?\s?BATS)\b.*\d|\d\.\d", re.I)   # the headings hold no such line

# Values MUFAP mistyped: (trade date, volume, printed value) -> the value. Its lists of 22 to 25 July 2025 print these,
# volume x face value x price gives them, and the lists from the 28th on say 7.70 and 2.20.
MISPRINTS = {(date(2025, 7, 21), 7.0, 7.7): 7.07, (date(2025, 7, 21), 20.0, 2.2): 20.2}


@dataclass
class TradeRow:
    trade_date: date
    bats: str
    issue_name: str
    issue_date: date | None
    maturity_date: date | None
    listed: str
    face_value: float | None
    volume: float | None
    value_mn: float | None
    price_pct: float | None


@dataclass
class TradeList:
    month: date              # its first day
    trades: list[TradeRow]   # as printed: equal lines are as many trades


def _num(s: str) -> float | None:
    s = s.replace(" ", "").replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def _date(s: str, fmts: tuple[str, ...]) -> date | None:
    s = re.sub(r"\s+", " ", s.strip())
    for fmt in fmts:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _page_lines(page) -> list[str]:
    """Text lines rebuilt from word positions, joining words that touch. The PDFs set
    some numbers in pieces with no gap between them — extract_text() reads a volume of
    25.00 as "2 5.00" and 1,500.00 as "1 ,500.00", which shifts every column after it."""
    words = sorted(page.extract_words(x_tolerance=1.5), key=lambda w: (w["top"], w["x0"]))
    lines: list[list[dict]] = []
    for w in words:
        if lines and abs(w["top"] - lines[-1][0]["top"]) < 2.5:
            lines[-1].append(w)
        else:
            lines.append([w])
    out = []
    for ln in lines:
        ln.sort(key=lambda w: w["x0"])
        text = ln[0]["text"]
        for prev, w in zip(ln, ln[1:]):
            text += ("" if w["x0"] - prev["x1"] < 0.5 else " ") + w["text"]
        out.append(text)
    return out


def _numbers(tail: str) -> list[float] | None:
    """Face value, volume, value (Rs mn), price (% of FV) from the trailing columns; None when they aren't four."""
    parts = tail.split()
    if len(parts) != 4:  # older layouts: split only after a "…dd" decimal end
        parts = _NUM_SPLIT.split(tail.strip())
    nums = [_num(x) for x in parts]
    return nums if len(nums) == 4 and None not in nums else None


def _trade(line: str) -> TradeRow | None:
    """The trade a line prints, or None when it can't be read whole."""
    m = _ROW_RE.match(line)
    if not m:
        return None
    bats, td, issue, idate, mdate, listed, tail = m.groups()
    trade_date, nums = _date(td, ("%d-%b-%y", "%d/%m/%Y")), _numbers(tail)
    if trade_date is None or nums is None:
        return None
    face_value, volume, value_mn, price_pct = nums
    return TradeRow(
        trade_date=trade_date,
        bats="BATS" if bats.upper() == "BATS" else "Non-BATS",
        issue_name=re.sub(r"\s+", " ", issue).strip(),
        issue_date=_date(idate, ("%b %d, %Y", "%B %d, %Y")),
        maturity_date=_date(mdate, ("%b %d, %Y", "%B %d, %Y")),
        listed="Listed" if listed.lower() == "listed" else "Unlisted",
        face_value=face_value, volume=volume, price_pct=price_pct,
        value_mn=MISPRINTS.get((trade_date, volume, value_mn), value_mn),
    )


def parse_debt_trades(pdf_bytes: bytes) -> TradeList:
    """A MUFAP daily-trading PDF: the month it runs through and its trades. An error when a line can't be read, as the
    stored month is replaced by what this returns. Pure."""
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        lines = [line.strip() for page in pdf.pages for line in _page_lines(page)]
    heading = next(filter(None, map(_HEADING.match, lines)), None)
    month = _date(f"{heading[1]} 1 {heading[2]}", ("%b %d %Y",)) if heading else None
    if month is None:
        raise ValueError("no trades list: nothing says \"From <month> 1 to <day>\"")
    trades = [(line, _trade(line)) for line in lines if _LIKE_A_TRADE.search(line)]
    bad = [line for line, t in trades if t is None or t.trade_date.replace(day=1) != month]
    if bad:
        raise ValueError(f"{len(bad)} of {len(trades)} trades can't be read or are of another month than "
                         f"{month:%B %Y}: {bad[0]}")
    if not trades:  # MUFAP puts up a month's first list after its first trade
        raise ValueError("no trades read from a MUFAP trades list")
    return TradeList(month, [t for _, t in trades])


def list_day(item: dict) -> date:
    """The day a list runs to: its title's ("… – Oct 31"). The list's own date, which gives the year, can be the day
    it was put up (3 November 2026 for that one). Pure."""
    listed = listed_on(item) or date.today()
    titled = re.search(r"([A-Z][a-z]{2})[a-z]*\.?\s+(\d{1,2})\s*$", str(item.get("Title", "")))
    day = _date(f"{titled.group(1)} {titled.group(2)} {listed.year}", ("%b %d %Y",)) if titled else None
    if day is None:
        return listed
    return day if day <= listed + timedelta(days=31) else day.replace(year=day.year - 1)  # December's, listed in January


def last_lists(files: list[ListedFile]) -> list[ListedFile]:
    """The last list of every month, oldest month first; of two for one day the one listed later. It holds the whole
    month so far, so an earlier one is never read: not even when the last can't be, as it would undo that one. Pure."""
    return list({(f.day.year, f.day.month): f for f in sorted(files, key=lambda f: f.day)}.values())


_COLUMNS = ", ".join([*(f.name for f in fields(TradeRow)), "nth"])


def numbered(trades: list[TradeRow]) -> list[tuple]:
    """Each trade as its row in `debt_trades`, with its number among the equal ones. Pure."""
    seen: Counter = Counter()
    rows = []
    for t in trades:
        line = tuple(Decimal(str(v)) if isinstance(v, float) else v for v in astuple(t))
        seen[line] += 1
        rows.append((*line, seen[line]))
    return rows


class MufapDebtTradesJob(ListedFilesJob):
    name = "mufap_debt_trades"
    source = "MUFAP"

    def _post_json(self, url: str, body: dict) -> str:
        from ingestion import http_client

        return http_client.post(url, json=body, timeout=45).text

    def fetch(self, backfill: bool = False) -> list[FetchedFile]:
        items = json.loads(self._post_json(LIST_URL, {"fk_HeaderSubMenuTabId": TAB_ID}))["data"]
        if isinstance(items, str):
            items = json.loads(items)
        pdfs = [i for i in items if str(i.get("FilePath", "")).lower().split("?")[0].endswith(".pdf")]
        files = []
        for item in pdfs:
            fp = str(item.get("FilePath", ""))
            files.append(ListedFile("debt trades", list_day(item),
                                    fp if fp.startswith("http") else FILE_BASE + "/" + fp.lstrip("/"),
                                    str(item.get("Title", "trades")).strip() + ".pdf"))
        return self.fetch_listed(last_lists(files), INCREMENTAL_FILES, backfill)

    def held_days(self, since: date) -> None:
        """Can't be told from `debt_trades`: most days have no trade. So the months' last lists are read every time."""

    def parse(self, f: FetchedFile) -> list[TradeList]:
        got = parse_debt_trades(f.content)
        if got.month != f.when.replace(day=1):
            raise ValueError(f"MUFAP's list of {f.when} holds the trades of {got.month:%B %Y}")
        return [got]

    def validate(self, records):
        # Dedicated table — the generic catalog gates don't apply.
        return [(r, False) for r in records]

    def upsert(self, validated) -> int:
        """Make every month that was read what its last list says: rows it no longer prints go, new ones come, and the
        others stay as they are."""
        months = {t.month: numbered(t.trades) for t, _ in validated}
        with db.connection() as conn, conn.cursor() as cur:
            # a second run would read the month before this one has written it, and add the same trades
            cur.execute("LOCK TABLE debt_trades IN SHARE ROW EXCLUSIVE MODE")
            for month, rows in months.items():
                cur.execute(f"SELECT id, {_COLUMNS} FROM debt_trades "
                            "WHERE trade_date >= %(month)s AND trade_date < %(month)s + interval '1 month'",
                            {"month": month})
                held = {r[1:]: r[0] for r in cur.fetchall()}
                gone = [held[k] for k in held.keys() - set(rows)]
                new = [r for r in rows if r not in held]
                if gone:
                    cur.execute("DELETE FROM debt_trades WHERE id = ANY(%s)", (gone,))
                if new:
                    cur.executemany(f"INSERT INTO debt_trades ({_COLUMNS}) VALUES ({', '.join(['%s'] * len(new[0]))})", new)
                if gone or new:
                    log.info("%s: %s has %d trades (%d new, %d gone)", self.name, f"{month:%Y-%m}", len(rows), len(new),
                             len(gone))
        return sum(map(len, months.values()))
