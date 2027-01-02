"""pbs_spi_weekly — parse the PBS weekly SPI (Sensitive Price Indicator) bulletin.

The authoritative per-city data is the SPI **Annexure** ("APPENDIX-A — CONSUMER
PRICES OF ESSENTIAL ITEMS"): a PDF matrix of 51 essential items x 17 cities,
each city reported as MIN / AVG / MAX. We ingest the **AVG** retail price per
item per city, and additionally derive a `national` series as the unweighted
mean of the city AVGs (there is no official per-item national column in the
Annexure — the derivation is documented in the catalog description).

Source layout (verified against real releases):
  - URL: https://www.pbs.gov.pk/wp-content/uploads/2020/07/Annex_DD.MM.YYYY.pdf
  - The date is the "week ended" date, always a **Thursday**; released Friday.
  - Missing/renamed weeks soft-404 with content-type text/html, so we accept a
    candidate only when it is served as application/pdf and begins with %PDF.
  - Each page carries a header row naming ~7 cities as "Lahore (05)" plus a
    MIN/AVG/MAX column triple per city; item rows follow. 17 cities span 3 pages.

Because PDF layouts drift, the parser matches **columns by city header text**
(not fixed positions) and **rows by item-description alias**, and reads the AVG
column as the offset immediately after each city's header cell.
"""
from __future__ import annotations

import io
import re
import sys
from datetime import date, datetime, timedelta

import pdfplumber

from ingestion.commodities_config import CommodityItem, load_cities, load_items
from ingestion.framework import FetchedFile, IngestionJob, Record

ANNEX_URL = "https://www.pbs.gov.pk/wp-content/uploads/2020/07/Annex_{d:%d.%m.%Y}.pdf"
# How many weeks of history a --backfill walk reaches back over.
BACKFILL_WEEKS = 104
# PBS's price-statistics page embeds its weekly SPI archive as a JS array of
# {date, annexure, report} entries (Jul-2023 ->) with irregular file names
# ("SPI20Annex26USCP_07032024.pdf"; some entries even swap the two links), so a
# backfill reads that list instead of guessing URLs.
ARCHIVE_PAGE = "https://www.pbs.gov.pk/price-statistics/"
# PBS's WordPress media library lists every upload, including annexures that the archive list
# links wrongly or not at all: 18 weeks of Jul–Dec 2023 (re-uploaded on 23 Jan 2024 as
# "SPI_AnnexUSCP_26072023.pdf" & co. while the list kept dead links) and 31 Jul 2025
# ("Annex_31.07.202-5.pdf"). A backfill also reads it.
# Searched twice: "Annex" misses the misspelt "SPI_AnexUSCP_10082023.pdf" (10 Aug 2023), "SPI" finds it.
MEDIA_API = ("https://www.pbs.gov.pk/wp-json/wp/v2/media?search={q}&per_page=100&page={page}"
             "&_fields=id,date,source_url")
MEDIA_SEARCHES = ("Annex", "SPI")
MEDIA_PAGES = 10
_NOT_SPI = re.compile(r"CPI|Monthly|Census|Coding|Survey", re.I)
_NAME_DATES = (re.compile(r"(\d{2})[._\-]?(\d{2})[._\-]?(20\d{2})(?!\d)"),  # 26072023, …2002.05.2024
               re.compile(r"(?<!\d)(\d{2})[._\-]?(\d{2})[._\-]?(\d{2})(?!\d)"))     # 070923
# A backfill fetches at most this many missing weeks per run (each annexure is ~4 MB
# and the framework holds a run's files in memory) — re-run until nothing is missing.
BACKFILL_BATCH = 20
# How many recent weeks an incremental fetch probes (newest first).
INCREMENTAL_LOOKBACK_WEEKS = 3
# Incremental runs also fill any week of the last 12 that PBS lists and we lack.
RECENT_LISTED_WEEKS = 12

_CITY_CODE_RE = re.compile(r"\(\s*\d{1,2}\s*\)")
_DATE_PATTERNS = ["%d-%m-%Y", "%d.%m.%Y", "%d-%b-%Y", "%d/%m/%Y", "%B %d, %Y", "%d %B %Y"]


# ---- pure parsing ------------------------------------------------------------

def _parse_date(text: str) -> date | None:
    m = re.search(
        r"(\d{1,2}[-.\/]\d{1,2}[-.\/]\d{2,4}|\d{1,2}[-/\s][A-Za-z]{3,9}[-/\s]\d{2,4}"
        r"|[A-Za-z]+ \d{1,2}, \d{4})",
        text,
    )
    if not m:
        return None
    candidate = m.group(1)
    for fmt in _DATE_PATTERNS:
        try:
            return datetime.strptime(candidate, fmt).date()
        except ValueError:
            continue
    return None


def _to_float(text: str | None) -> float | None:
    if text is None:
        return None
    t = str(text).strip().replace(",", "")
    if not t or t in {"-", "--", "N/A", "n/a"}:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", t)
    return float(m.group(0)) if m else None


def _canon_city(cell: str) -> str:
    """'Islamabad (01)' -> 'islamabad' (strip the (dd) code)."""
    return _CITY_CODE_RE.sub("", cell).strip().lower()


def _norm(text: str) -> str:
    """Lowercase, commas / brackets / asterisks to spaces, whitespace collapsed: "Milk, Fresh,
    Unboiled" and "Milk fresh (Un-boiled)" both read "milk fresh ...". Pure."""
    return " ".join(re.sub(r"[,()*]", " ", (text or "").lower()).split())


def _match_item(label: str, items: list[CommodityItem], unit: str = "") -> CommodityItem | None:
    """The series a row's DESCRIPTION (+ UNIT) belongs to, or None: the first item one of whose
    aliases (substrings) or patterns (regexes, for the 2011-2019 labels) matches. Pure."""
    text = _norm(f"{label} {unit}")
    for it in items:
        if any(_norm(a) in text for a in it.aliases) or any(re.search(p, text) for p in it.patterns):
            return it
    return None


def _city_avg_columns(header: list[str], cities: dict[str, str]) -> dict[int, str]:
    """Map the AVG column index -> canonical city key. A city header cell sits on
    its MIN column; AVG is the next column over. A city marked with an asterisk ("Khuzdar
    (17)*") had no prices collected that week, the footnote says, so its column is not read."""
    out: dict[int, str] = {}
    for idx, cell in enumerate(header):
        if not cell or not _CITY_CODE_RE.search(cell) or "*" in cell:
            continue
        key = cities.get(_canon_city(cell))
        if key:
            out[idx + 1] = key  # AVG is the column after the city's MIN header
    return out


def _find_header(tables: list[list[list]], cities: dict[str, str]) -> list[str] | None:
    """The header row is the one naming >=2 cities (has (dd) codes)."""
    for t in tables:
        for row in t[:6]:
            named = sum(
                1 for c in row
                if c and _CITY_CODE_RE.search(c) and cities.get(_canon_city(c))
            )
            if named >= 2:
                return [c or "" for c in row]
    return None


# A city price this far from the same week's cross-city median is a PDF column
# misread, not a real price (seen 2025-26: Bannu/Islamabad/Multan picked up 15.0
# for loose ghee ~Rs 590/kg and 2.0 for 5-litre cooking oil ~Rs 2,865). Real
# regional dispersion in the SPI stays well inside this band.
OUTLIER_LOW, OUTLIER_HIGH = 0.3, 3.0


def drop_city_outliers(city_vals: dict[str, float]) -> dict[str, float]:
    """Drop city values implausibly far from the item's cross-city median for the
    week, so a misparsed cell can't be stored or skew the derived national mean."""
    if len(city_vals) < 5:
        return city_vals
    vals = sorted(city_vals.values())
    mid = len(vals) // 2
    med = vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2
    if med <= 0:
        return city_vals
    return {c: v for c, v in city_vals.items() if OUTLIER_LOW * med <= v <= OUTLIER_HIGH * med}


_PRICE_TOKEN = re.compile(r"^(?:-|\d[\d,]*\.\d+)$")


def _text_header_cities(line: str, cities: dict[str, str]) -> list[str | None] | None:
    """'SL. ISLAMABAD RAWALPINDI ... SL.' -> city keys in column order (the derived national
    average and the change columns after it are not cities). None if not a city header line.
    A city marked with an asterisk ("QUETTA**") had its prices repeated from the week before
    ("... repeated due to strike", the page's footnote): it keeps its column but reads None."""
    words = line.split()
    if not words or not words[0].lower().startswith("sl"):
        return None
    out: list[str | None] = []
    for w in words[1:]:
        key = cities.get(re.sub(r"[^a-z]", "", w.lower()))
        if not key or key == "national":
            break
        out.append(None if "*" in w else key)
    return out if len(out) >= 2 else None


def parse_text_pages(texts: list[str], items: list[CommodityItem],
                     cities: dict[str, str]) -> dict[str, dict[str, float]]:
    """The annexure's item rows read from page text, for the 2011-2014 layout whose PDFs carry no
    table structure: a header line names the page's cities ("SL. ISLAMABAD RAWALPINDI ..."), and
    each item line is "3 RICE BASMATI BROKEN KG 75.00 77.50 80.00 72.00 ...": serial, description,
    unit, then MIN / AVG / MAX per city. The prices are the first run of decimal figures long
    enough for every city (a unit such as "2.5 Ltr." breaks the run). Pure."""
    by_item: dict[str, dict[str, float]] = {}
    for text in texts:
        page_cities: list[str | None] | None = None
        for line in text.splitlines():
            found = _text_header_cities(line, cities)
            if found:
                page_cities = found
                continue
            words = line.split()
            if not page_cities or len(words) < 3 or not words[0].isdigit():
                continue
            need = 3 * len(page_cities)
            start = None
            run = 0
            for i, w in enumerate(words[1:], start=1):
                run = run + 1 if _PRICE_TOKEN.match(w) else 0
                if run == 1:
                    start = i
                if run >= need:
                    break
            if run < need or start is None or start < 2:
                continue
            it = _match_item(" ".join(words[1:start]), items)
            if it is None:
                continue
            dest = by_item.setdefault(it.id, {})
            for k, city_key in enumerate(page_cities):
                val = _to_float(words[start + 3 * k + 1])  # MIN, AVG, MAX
                if city_key and val is not None and val > 0:
                    dest.setdefault(city_key, val)
    return by_item


def parse_spi_pdf(pdf_bytes: bytes, fallback_date: date | None = None) -> tuple[date, list[Record]]:
    """Parse an SPI Annexure PDF into (week_ended_date, records).

    Produces one AVG record per (item, city) plus a derived `national` mean.
    Pure — no DB/network. Raises ValueError if nothing parses (guards against a
    soft-404 HTML page slipping through as a PDF, or a layout we can't read)."""
    items = load_items()
    cities = load_cities()

    obs_date: date | None = None
    # (item_id) -> {city_key: avg_value}
    by_item: dict[str, dict[str, float]] = {}
    texts: list[str] = []

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            texts.append(page.extract_text() or "")
            if obs_date is None:
                for line in texts[-1].splitlines():
                    if re.search(r"(prices on|week ended|w\.e\.f|for the week|dated)", line, re.I):
                        obs_date = _parse_date(line)
                        if obs_date:
                            break

            tables = page.extract_tables()
            if not tables:
                continue
            header = _find_header(tables, cities)
            if header is None:
                continue
            avg_cols = _city_avg_columns(header, cities)
            if not avg_cols:
                continue
            data = max(tables, key=len)  # the 51-row item table

            for row in data:
                if not row or not row[0] or not str(row[0]).strip().isdigit():
                    continue
                it = _match_item(row[1] if len(row) > 1 else "", items, row[2] if len(row) > 2 else "")
                if it is None:
                    continue
                dest = by_item.setdefault(it.id, {})
                for col_idx, city_key in avg_cols.items():
                    if col_idx >= len(row):
                        continue
                    val = _to_float(row[col_idx])
                    if val is None or val <= 0:  # 0.00 == not sold / not available
                        continue
                    dest.setdefault(city_key, val)  # first page wins if duplicated

    if not by_item:  # 2011-2014 layout: no ruled table, read the text lines
        by_item = parse_text_pages(texts, items, cities)

    if obs_date is None:
        obs_date = fallback_date or date.today()

    # An item priced to an earlier specification (the 2007-08 basket's 10 kg flour bag, 2.5 l oil
    # tin, ... before the week ended 5 Sep 2019) is not the same series: its rows are not read.
    since = {it.id: it.since for it in items if it.since}
    records: list[Record] = []
    for item_id, city_vals in by_item.items():
        if item_id in since and obs_date < since[item_id]:
            continue
        city_vals = drop_city_outliers(city_vals)
        for city_key, val in city_vals.items():
            records.append(Record(item_id, obs_date, val, {"city": city_key}))
        if city_vals:  # derived unweighted national average across reporting cities
            national = round(sum(city_vals.values()) / len(city_vals), 2)
            records.append(Record(item_id, obs_date, national, {"city": "national"}))

    if not records:
        raise ValueError("no commodity rows parsed from SPI Annexure PDF")
    return obs_date, records


# ---- job ---------------------------------------------------------------------

def _recent_thursdays(n: int, ref: date | None = None) -> list[date]:
    """The n most recent Thursdays (SPI week-ended day), newest first."""
    ref = ref or date.today()
    # Monday=0 ... Thursday=3
    offset = (ref.weekday() - 3) % 7
    last_thu = ref - timedelta(days=offset)
    return [last_thu - timedelta(weeks=i) for i in range(n)]


_ARCHIVE_ENTRY = re.compile(r'\{\s*date:\s*"(\d{2}-\d{2}-\d{4})"\s*,(.*?)\}', re.S)


def archive_entries(page_html: str) -> list[tuple[date, str]]:
    """PBS price-statistics page -> [(week-ended date, annexure PDF url)], oldest first.

    Pure. Of an entry's links, the one whose file name says "Annex" is the annexure
    (PBS sometimes files it under `report`); relative links are made absolute."""
    out: dict[date, str] = {}
    for d, body in _ARCHIVE_ENTRY.findall(page_html):
        links = re.findall(r'"([^"]+\.pdf)"', body, re.I)
        annex = [u for u in links if "annex" in u.rsplit("/", 1)[-1].lower()]
        if not annex:
            continue
        url = annex[0] if annex[0].startswith("http") else "https://www.pbs.gov.pk/" + annex[0].lstrip("/")
        out[datetime.strptime(d, "%d-%m-%Y").date()] = url
    return sorted(out.items())


def media_annexes(items: list[dict]) -> list[tuple[date | None, date, str]]:
    """PBS media-library JSON items -> [(date in the file name or None, upload date, url)] for
    the SPI annexure PDFs, oldest upload first. CPI / monthly-price annexes are left out. Pure."""
    out = []
    for x in items:
        url = (x.get("source_url") or "") if isinstance(x, dict) else ""
        name = url.rsplit("/", 1)[-1]
        if not name.lower().endswith(".pdf") or "nex" not in name.lower() or _NOT_SPI.search(name):
            continue
        try:
            uploaded = datetime.fromisoformat((x.get("date") or "")[:19]).date()
        except ValueError:
            continue
        named = None
        for pattern in _NAME_DATES:
            for m in pattern.finditer(name):
                y = int(m.group(3))
                try:
                    named = date(y + 2000 if y < 100 else y, int(m.group(2)), int(m.group(1)))
                    break
                except ValueError:
                    continue
            if named:
                break
        out.append((named, uploaded, url))
    return sorted(out, key=lambda t: (t[1], t[2]))


def _near(d: date, held: set[date], days: int = 2) -> bool:
    return any(abs((d - h).days) <= days for h in held)


class PbsSpiWeeklyJob(IngestionJob):
    name = "pbs_spi_weekly"
    source = "PBS"

    def _get_pdf(self, d: date) -> bytes | None:
        """Fetch the Annexure for a week-ended date, or None if that week's file
        is absent (served as an HTML soft-404 rather than a PDF)."""
        import httpx

        from app.config import settings

        url = ANNEX_URL.format(d=d)
        try:
            resp = httpx.get(
                url, headers={"User-Agent": settings.user_agent},
                timeout=45, follow_redirects=True,
            )
        except httpx.HTTPError:
            self._missed()
            return None
        ctype = resp.headers.get("content-type", "")
        if resp.status_code == 200 and "pdf" in ctype and resp.content[:4] == b"%PDF":
            return resp.content
        self._missed(resp)
        return None

    def _missed(self, resp=None) -> None:
        """Remember a request PBS did not answer: the network error being handled, or a status other than "no such
        file" (a week that isn't out is a 404 or an HTML page). `fetch` raises the first when nothing came in."""
        exc = sys.exc_info()[1]
        if resp is not None and resp.status_code >= 400 and resp.status_code not in (404, 410):
            exc = RuntimeError(f"HTTP Error {resp.status_code}: {resp.url}")
        if exc is not None:
            self._errors = [*getattr(self, "_errors", []), exc]

    def _get(self, url: str) -> bytes | None:
        import httpx

        from app.config import settings

        try:
            resp = httpx.get(url, headers={"User-Agent": settings.user_agent}, timeout=90,
                             follow_redirects=True)
        except httpx.HTTPError:
            self._missed()
            return None
        if resp.status_code == 200 and resp.content[:4] == b"%PDF":
            return resp.content
        self._missed(resp)
        return None

    def _held_weeks(self) -> set[date]:
        from app import db

        return {r["obs_date"] for r in db.query(
            "SELECT DISTINCT obs_date FROM observations WHERE series_id LIKE 'commodities.%%'")}

    def _recent_listed(self, held: set[date], weeks: int = RECENT_LISTED_WEEKS) -> list[FetchedFile]:
        """Weeks of the last `weeks` that PBS's archive list carries and we don't hold.
        PBS moves the release off Thursday around holidays (Wed 13-Aug-2025, 24-Dec-2025,
        4-Feb-2026, 11/18-Mar-2026), and those weeks never matched the Thursday file-name
        probe — nine weeks were missing. The list names the real week-ended date."""
        import httpx

        from app.config import settings

        try:
            page = httpx.get(ARCHIVE_PAGE, headers={"User-Agent": settings.user_agent},
                             timeout=60, follow_redirects=True).text
        except httpx.HTTPError:
            self._missed()
            return []
        cutoff = date.today() - timedelta(weeks=weeks)
        out = []
        for d, url in archive_entries(page):
            if d >= cutoff and d not in held:
                content = self._get(url)
                if content is not None:
                    out.append(FetchedFile(filename=url.rsplit("/", 1)[-1], content=content, when=d))
        return out

    def _media_items(self) -> list[dict]:
        import httpx

        from app.config import settings

        items: dict = {}
        for q in MEDIA_SEARCHES:
            for page in range(1, MEDIA_PAGES + 1):
                try:
                    resp = httpx.get(MEDIA_API.format(q=q, page=page), headers={"User-Agent": settings.user_agent},
                                     timeout=90, follow_redirects=True)
                    batch = resp.json() if resp.status_code == 200 else []
                except (httpx.HTTPError, ValueError):
                    self._missed()
                    break
                if not isinstance(batch, list) or not batch:
                    break  # WordPress answers 400 past the last page
                items.update({x.get("id") or x.get("source_url"): x for x in batch if isinstance(x, dict)})
        return list(items.values())

    def _media_missing(self, held: set[date], limit: int) -> list[FetchedFile]:
        """Annexures in PBS's media library for weeks we don't hold. A file is dated by its own
        header (parse_spi_pdf), never by its name; one whose header week we hold is dropped."""
        out: list[FetchedFile] = []
        got = set(held)
        for named, uploaded, url in media_annexes(self._media_items()):
            if len(out) >= limit:
                break
            guess = named or uploaded - timedelta(days=(uploaded.weekday() - 3) % 7)
            if _near(guess, got) or guess < date(2023, 7, 1):
                continue
            content = self._get(url)
            if content is None:
                continue
            try:
                d, _ = parse_spi_pdf(content, guess)
            except ValueError:
                continue  # not an SPI annexure (other "Annex" uploads share the search)
            if d in got:
                continue
            got.add(d)
            out.append(FetchedFile(filename=url.rsplit("/", 1)[-1], content=content, when=d))
        return out

    def fetch(self, backfill: bool = False) -> list[FetchedFile]:
        self._errors: list[BaseException] = []
        out = self._files(backfill)
        if self._errors and not out:  # blocked or down, not "no bulletin this week"
            raise self._errors[0]
        return out

    def _files(self, backfill: bool) -> list[FetchedFile]:
        out: list[FetchedFile] = []
        if not backfill:
            out = self._recent_listed(self._held_weeks())
        if backfill:
            import httpx

            from app.config import settings

            try:
                page = httpx.get(ARCHIVE_PAGE, headers={"User-Agent": settings.user_agent},
                                 timeout=60, follow_redirects=True).text
            except httpx.HTTPError:
                self._missed()
                page = ""
            held = self._held_weeks()
            todo = [(d, u) for d, u in archive_entries(page) if d not in held]
            for d, url in todo[:BACKFILL_BATCH]:  # oldest first
                content = self._get(url)
                if content is not None:
                    out.append(FetchedFile(filename=url.rsplit("/", 1)[-1], content=content, when=d))
            out += self._media_missing(held | {f.when for f in out}, BACKFILL_BATCH - len(out))
            if out or todo:
                return out
        weeks = BACKFILL_WEEKS if backfill else INCREMENTAL_LOOKBACK_WEEKS
        have = {f.when for f in out}
        for d in _recent_thursdays(weeks):
            if d in have:
                continue
            content = self._get_pdf(d)
            if content is None:
                continue
            out.append(FetchedFile(filename=f"Annex_{d:%d.%m.%Y}.pdf", content=content, when=d))
            if not backfill:
                break  # incremental only needs the newest available week
        return out

    def parse(self, f: FetchedFile) -> list[Record]:
        _, records = parse_spi_pdf(f.content, f.when)
        return records
