"""NEPRA's schedules of electricity tariffs for the distribution companies — pure helpers.

Two halves:

1. **Inventory.** NEPRA keeps one tariff page per company
   (`https://nepra.org.pk/tariff/Distribution%20<CODE>.php`): a table per year (2004 →) of
   date | title | link. `list_documents` reads one page; `classify` sorts each document by what
   it carries:
     schedule    a notification (S.R.O.) carrying the company's Schedule of Electricity Tariffs,
                 or amending it (the Federal Government's notifications under section 31(7))
     motion      NEPRA's decision on a Federal Government motion for the consumer-end (uniform)
                 tariff — its annexes carry the uniform schedule the notifications then adopt
     determination  NEPRA's determination of one company's tariff (annex: the determined schedule)
     qta         quarterly / periodic adjustments (Rs/kWh by category)
     fca         monthly fuel charges adjustments (Rs/kWh)
     other       power purchase approvals, reviews, packages, …
   The manifest (`backend/data/electricity/nepra_tariff_notifications.json`) is built from it
   by `scripts/nepra_tariff_inventory.py` on a machine NEPRA answers (it answers only Pakistani
   traffic).

2. **Schedules.** A notification's schedule as printed (a "sheet": rows of printed label, sr.
   no. and the charges columns) → canonical rows: tariff class (A-1 residential, B-2 industrial,
   …), slab, consumer group (lifeline / protected / unprotected), time of use, fixed charges
   (Rs per consumer per month, Rs per kW per month) and variable charges (Rs/kWh: the applicable
   rate consumers are billed, and NEPRA's determined rate for the company). `canon_row` maps a
   printed label to its canonical item; `check_schedule` runs the checks every transcription
   must pass (the same checks the DeepSeek kit's validator runs).

Pure — no I/O.
"""
from __future__ import annotations

import html as _html
import re
from dataclasses import dataclass, field
from datetime import date
from urllib.parse import quote, urljoin

from ingestion.discos_pk import canon as canon_disco

BASE = "https://nepra.org.pk/tariff/"
PAGES = {  # company code -> its tariff page
    "IESCO": "Distribution IESCO.php", "PESCO": "Distribution PESCO.php", "TESCO": "Distribution TESCO.php",
    "HAZECO": "Distribution HAZECO.php", "GEPCO": "Distribution GEPCO.php", "FESCO": "Distribution FESCO.php",
    "LESCO": "Distribution LESCO.php", "MEPCO": "Distribution MEPCO.php", "QESCO": "Distribution QESCO.php",
    "SEPCO": "Distribution SEPCO.php", "HESCO": "Distribution HESCO.php", "K-Electric": "Distribution K-Electric.php",
}


def page_url(code: str) -> str:
    return BASE + quote(PAGES[code])


# ---------------------------------------------------------------------------------------------
# inventory

_DATE = re.compile(r"(?<!\d)(\d{1,2})[-./](\d{1,2})[-./](\d{4})(?!\d)")


@dataclass(frozen=True)
class Document:
    listed_on: date | None
    title: str
    url: str
    kind: str = "other"
    sro: str | None = None          # '45(I)/2026'

    @property
    def key(self) -> str:
        return self.url


def _date(s: str) -> date | None:
    m = _DATE.search(s or "")
    if not m:
        return None
    d, mo, y = (int(x) for x in m.groups())
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def _text(cell: str) -> str:
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", cell))).strip()


def absolute(href: str, base: str = BASE) -> str:
    """A page link → absolute URL. NEPRA's links are relative to /tariff/ and mostly
    %-encoded already; a few carry raw spaces or a stray 'tariff/' prefix. Pure."""
    h = _html.unescape(href).strip()
    if h.lower().startswith("tariff/tariff/"):
        h = h[len("tariff/"):]
    return urljoin(base, quote(h, safe="/:%()&,'+=?#~!$*;@"))


def list_documents(page: str, base: str = BASE) -> list[Document]:
    """Every row of one company's tariff page, newest first as listed. A row whose date
    cell spans two rows (rowspan) hands its date to the next row; a row with no date of its
    own takes one printed in its title or link. Pure."""
    out: list[Document] = []
    carry: date | None = None
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S | re.I):
        cells = [_text(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)]
        cells = [c for c in cells if c and c.lower() != "view"]
        hrefs = [h for h in re.findall(r'href="([^"]+)"', row, re.I) if not h.startswith("#")]
        d = _date(cells[0]) if cells and _DATE.fullmatch(cells[0].strip()) else None
        rest = cells[1:] if d else cells
        if d and not rest and not hrefs:
            carry = d
            continue
        if not hrefs:
            continue
        title = " ".join(rest)
        m = _DATE.match(title)
        if d is None and m:
            d = _date(m.group(0))
            title = title[m.end():].strip()
        if d is None:
            d = carry or _date(hrefs[0].replace("%20", " "))
        carry = None
        title = re.sub(r"\s+", " ", title).strip()
        if not title:
            continue
        out.append(Document(d, title, absolute(hrefs[0], base), classify(title), sro_number(title)))
    return out


_SRO = re.compile(r"S\.?\s*R\.?\s*[O0]\.?\s*(?:No\.?\s*)?(\d{1,4})\s*\(?\s*[I1l]?\s*[)0]?\s*/?\s*(\d{4})?", re.I)


def sro_number(title: str) -> str | None:
    """'Notification S.R.O No. 45(I)/2026 IESCO' → '45(I)/2026'; the year is the notified
    year when the title prints only the number. Pure."""
    m = _SRO.search(title)
    if not m:
        return None
    n, y = m.group(1), m.group(2)
    return f"{int(n)}(I)/{y}" if y else f"{int(n)}(I)"


def classify(title: str) -> str:
    """What a listed document carries (module docstring). Pure."""
    t = " ".join(title.lower().split())
    if re.search(r"fuel (charges?|price) adjustment", t):
        return "fca"
    if re.search(r"periodic(al)? adjustment|quarterly adjustment|quarterly tariff adjustment", t):
        return "qta"
    if re.search(r"\bfca\b|monthly adjustment of power purchase price|adjustment for power purchase price for the month", t):
        return "fca"
    if re.search(r"power acquisition|purchase of power|bagasse|\bppa\b|\bpar\b|energy purchase agreement|"
                 r"heat rate|insurance component|performance test|interconnection|net.?meter|wheeling|"
                 r"security deposit|use of system charges|transmission|ntdc|cppa|power purchase price forecast|"
                 r"sugar mill|solar power project", t):
        return "other"
    notification = bool(re.search(r"notif|s\.?\s?r\.?\s?o\b|s\.r\.0", t))
    if notification and re.search(r"schedule[- ]?(i|ii|of (electricity )?tariff)|schedule of tariff|"
                                  r"tariff rationali[sz]ation|of tariff for|federal government is pleased|"
                                  r"notifications? of discos|notifications? of nepra determination|"
                                  r"for 8 disco|for eight", t):
        return "schedule"
    if notification and re.fullmatch(r"(federal government )?notification\W*s\.?\s?r\.?\s?o\.?\s*(no\.?)?\s*[\d()i1l/ ]+"
                                     r"\W*[a-z\- ]{2,14}", t):
        return "schedule"   # 'Notification S.R.O No. 45(I)/2026 IESCO'
    if re.search(r"motion (filed )?by the (federal government|ministry of energy|mo ?e)|reconsideration request|"
                 r"request for reconsideration|policy guidelines|rationali[sz]ation of tariff|uniform tariff|"
                 r"consumer end tariff.*(federal|motion)", t) and not re.search(r"review|package|leave for", t):
        return "motion"
    if re.search(r"determination|indexation|annual adjustment|rebasing", t) and re.search(
            r"consumer.end tariff|distribution tariff|supply of (electric )?power tariff|indexation|"
            r"multi.?year tariff|rebasing|tariff for the fy|tariff pertaining", t) and not re.search(
            r"review|corrigendum", t):
        return "determination"
    return "other"


# ---------------------------------------------------------------------------------------------
# tariff classes (registry: the readable names the site shows; never the printed label)


@dataclass(frozen=True)
class TariffClass:
    code: str        # 'A-1'
    name: str        # 'Residential'
    group: str       # section heading the site groups by
    order: int


CLASSES: dict[str, TariffClass] = {c.code: c for c in [
    TariffClass("A-1", "Residential", "Residential", 10),
    TariffClass("A-2", "Commercial", "Commercial", 20),
    TariffClass("A-3", "General services", "General services", 30),
    TariffClass("B-1", "Industrial, up to 25 kW (400/230 V)", "Industrial", 40),
    TariffClass("B-2", "Industrial, 25–500 kW (400 V)", "Industrial", 41),
    TariffClass("B-3", "Industrial, up to 5,000 kW (11/33 kV)", "Industrial", 42),
    TariffClass("B-4", "Industrial, all loads (66/132 kV and above)", "Industrial", 43),
    TariffClass("B-5", "Industrial, all loads (220 kV and above)", "Industrial", 44),
    TariffClass("B-P", "Industrial, prepaid", "Industrial", 45),
    TariffClass("C-1", "Bulk supply at 400/230 V", "Bulk supply", 50),
    TariffClass("C-2", "Bulk supply at 11/33 kV, up to 5,000 kW", "Bulk supply", 51),
    TariffClass("C-3", "Bulk supply at 66 kV and above", "Bulk supply", 52),
    TariffClass("C-P", "Bulk supply, prepaid", "Bulk supply", 53),
    TariffClass("D-1", "Agricultural tube-wells, SCARP", "Agriculture", 60),
    TariffClass("D-2", "Agricultural tube-wells", "Agriculture", 61),
    TariffClass("D-P", "Agricultural tube-wells, prepaid", "Agriculture", 62),
    TariffClass("E-1", "Temporary supply, residential and commercial", "Temporary supply", 70),
    TariffClass("E-2", "Temporary supply, industrial and bulk", "Temporary supply", 71),
    TariffClass("F", "Seasonal industrial supply", "Other", 80),
    TariffClass("G", "Public lighting", "Other", 81),
    TariffClass("H", "Residential colonies attached to industrial premises", "Other", 82),
    TariffClass("I", "Railway traction", "Other", 83),
    TariffClass("J-1", "Special contract, 66 kV and above, 20 MW and above", "Other", 86),
    TariffClass("J-2", "Special contract J-2", "Other", 87),
    TariffClass("J-3", "Special contract J-3", "Other", 88),
    TariffClass("K-1", "Special contract: Azad Jammu & Kashmir", "Other", 84),
    TariffClass("K-2", "Special contract: Rawat Lab", "Other", 85),
]}

GROUPS = ["Residential", "Commercial", "General services", "Industrial", "Bulk supply", "Agriculture",
          "Temporary supply", "Other"]

TOU = ("", "peak", "off_peak")
CONSUMER_GROUPS = ("lifeline", "protected", "unprotected")


@dataclass
class Row:
    """One canonical schedule line for one company (one time-of-use band)."""
    class_code: str
    item_key: str            # stable across notifications: 'A-1:unprotected:201-300', 'B-2:tou'
    item_name: str           # readable, from the canonical fields
    raw_label: str           # the printed label, as transcribed
    tou: str = ""            # '', 'peak', 'off_peak'
    consumer_group: str | None = None
    slab_from: int | None = None   # units (kWh) a month
    slab_to: int | None = None
    prepaid: bool = False
    fixed_per_consumer: float | None = None   # Rs per consumer per month
    fixed_per_kw: float | None = None         # Rs per kW per month
    variable: float | None = None             # Rs/kWh, the applicable (billed) rate
    determined: float | None = None           # Rs/kWh, NEPRA's determined rate
    line: int = 0
    withheld: tuple = ()          # columns left blank: no copy of the schedule settles them


_SLAB = re.compile(r"(?:(?P<upto>up\s*to|upto)\s*(?P<u>\d+)|(?P<a>\d{1,3})\s*[-–]\s*(?P<b>\d{2,4})|above\s*(?P<above>\d+))"
                   r"\s*(units?)?", re.I)


# a load bracket printed before the slab: 'For Sanctioned load up to 5 kW', 'peak load requirement less than 5 kW'
_LOAD = re.compile(r"(sanctioned|peak)\s+load(\s+requirement)?\s+(up\s*to|upto|less\s+than|below|exceeding|of)\s*\d+\s*kw", re.I)


def _slab(label: str) -> tuple[int | None, int | None]:
    m = _SLAB.search(label)
    if not m:
        return None, None
    if m.group("u"):
        return 1, int(m.group("u"))
    if m.group("above"):
        return int(m.group("above")) + 1, None
    a, b = int(m.group("a")), int(m.group("b"))
    # '50-100 Units' (K-Electric's print) is the slab after 'Up to 50': 51-100
    return (a + 1 if a > 1 and a % 50 == 0 else a), b


def _slab_text(lo: int | None, hi: int | None) -> str:
    if lo is None:
        return ""
    if hi is None:
        return f"above {lo - 1:,} units"
    return f"{lo:,}–{hi:,} units"


def canon_row(section: str, label: str, tou: str = "", group_hint: str | None = None) -> tuple[str, str, str, dict]:
    """(class_code, item_key, item_name, extra fields) for one printed line. `section` is the
    printed section ('A-1', 'A-2', 'B', 'C', 'D', 'E', 'G', 'H', 'I', 'K' …) or a printed sr. no.
    that names the class ('B1', 'C-1(b)', 'D-2'); `label` the printed particulars; `group_hint`
    the bracket the line sits in on the page ('lifeline' / 'protected' / 'unprotected').
    Raises ValueError for a line it cannot place. Pure."""
    s = re.sub(r"[\s_]", "", section.upper())
    lab = " ".join(label.split())
    low = lab.lower()
    prepaid = bool(re.search(r"pre-?\s?paid", low))
    extra: dict = {"prepaid": prepaid}

    def item(code: str, key: str, name: str) -> tuple[str, str, str, dict]:
        if code not in CLASSES:
            raise ValueError(f"unknown tariff class {code!r} for {label!r}")
        return code, f"{code}:{key}", name, extra

    # temporary supply wherever it is printed (K-Electric prints E-1(i) inside A-1)
    if re.search(r"temporary", low) or s.startswith("E"):
        both = f"{s.lower()} {low}"
        if re.search(r"bulk|e-?2\s*\(ii\)", both):
            m = re.search(r"(400\s*v|11\s*kv)", low)
            sub = ("400v" if "400" in m.group(1) else "11kv") if m else ""
            return item("E-2", f"bulk-{sub}" if sub else "bulk",
                        "Temporary, bulk supply" + (f" ({'400 V' if sub == '400v' else '11 kV'})" if sub else ""))
        if re.search(r"residential|e-?1\s*\(i\)(?!i)", both):
            return item("E-1", "residential", "Temporary, residential")
        if re.search(r"commercial|e-?1\s*\(ii\)", both):
            return item("E-1", "commercial", "Temporary, commercial")
        if re.search(r"industrial|e-?2", both):
            return item("E-2", "industrial", "Temporary, industrial")
        # 'Temporary Supply' printed under a section
        sec = {"A1": ("E-1", "residential", "Temporary, residential"), "A-1": ("E-1", "residential", "Temporary, residential"),
               "A2": ("E-1", "commercial", "Temporary, commercial"), "A-2": ("E-1", "commercial", "Temporary, commercial"),
               "B": ("E-2", "industrial", "Temporary, industrial")}.get(s)
        if sec:
            return item(*sec)
        raise ValueError(f"temporary supply line {label!r} under {section!r}")

    if s in ("A1", "A-1"):
        if prepaid:
            return item("A-1", "prepaid", "Residential, prepaid")
        # 'exceeding 5 kW' is the load; 'For Consumption exceeding 50 Units' (2015 prints) is a slab heading
        if tou or re.search(r"time of use|\btou\b|5\s*kw\s*(&|and)?\s*above|exceeding\s*5\s*kw", low):
            extra["load"] = ">=5kW"
            return item("A-1", "tou", "Residential, 5 kW and above (time of use)")
        # 'For Sanctioned load up to 5 kW - Up to 50 Units' (2010 prints): the load is not the slab
        lo, hi = _slab(_LOAD.sub(" ", lab))
        if lo is None:
            raise ValueError(f"residential line without a slab: {label!r}")
        grp = ("lifeline" if re.search(r"life\s*line", low) else
               "protected" if re.search(r"(?<!un)(?<!un-)protected", low) and not re.search(r"un-?\s?protected", low)
               else "unprotected" if re.search(r"un-?\s?protected", low) else group_hint)
        if grp is None:
            raise ValueError(f"residential slab without a group: {label!r}")
        extra.update(consumer_group=grp, slab_from=lo, slab_to=hi)
        name = {"lifeline": "Lifeline", "protected": "Protected", "unprotected": "Unprotected"}[grp]
        return item("A-1", f"{grp}:{lo}-{hi if hi is not None else ''}", f"{name}, {_slab_text(lo, hi)}")

    if s in ("A2", "A-2"):
        if prepaid:
            return item("A-2", "prepaid", "Commercial, prepaid")
        if re.search(r"vehicle|evcs|charging", low):
            return item("A-2", "evcs", "Electric vehicle charging stations")
        if tou or re.search(r"time of use|tou", low):
            return item("A-2", "tou", "Commercial, 5 kW and above (time of use)")
        if re.search(r"less than\s*5|below\s*5|<\s*5|up\s*to\s*5\s*kw", low):
            return item("A-2", "lt5kw", "Commercial, under 5 kW")
        if re.search(r"5\s*kw\s*(&|and)?\s*above|exceeding\s*5\s*kw|regular", low):
            return item("A-2", "ge5kw", "Commercial, 5 kW and above")
        raise ValueError(f"commercial line {label!r}")

    if s in ("A3", "A-3"):
        if prepaid:
            return item("A-3", "prepaid", "General services, prepaid")
        return item("A-3", "general", "General services")

    if s.startswith("B"):
        if prepaid:
            return item("B-P", "prepaid", "Industrial, prepaid")
        m = re.match(r"B-?(\d)", s) or re.match(r"b-?(\d)", low)
        n = m.group(1) if m else None
        if n is None:
            if re.search(r"upto\s*25|up\s*to\s*25|less than\s*5\s*kw\s*/\s*25|<\s*25", low):
                n = "1"
            elif re.search(r"25\s*-\s*500|exceeding\s*25", low):
                n = "2"
            elif re.search(r"11\s*,?\s*33\s*kv|11\s*kv", low):
                n = "3"
            elif re.search(r"220\s*kv", low):
                n = "5"
            elif re.search(r"66\s*kv|132\s*kv", low):
                n = "4"
        if n is None:
            raise ValueError(f"industrial line {label!r} under {section!r}")
        code = f"B-{n}"
        if tou or re.search(r"time of use|tou|peak", low):
            return item(code, "tou", f"{CLASSES[code].name} (time of use)")
        return item(code, "flat", CLASSES[code].name)

    if s.startswith("C"):
        if prepaid:
            return item("C-P", "prepaid", "Bulk supply, prepaid")
        m = re.match(r"C-?(\d)", s)
        n = m.group(1) if m else None
        if n is None:
            if re.search(r"400\s*/\s*230|400\s*v", low):
                n = "1"
            elif re.search(r"11\s*,?\s*33\s*kv", low):
                n = "2"
            elif re.search(r"66\s*kv|132\s*kv", low):
                n = "3"
        if n is None:
            raise ValueError(f"bulk-supply line {label!r} under {section!r}")
        code = f"C-{n}"
        if tou or re.search(r"time of use|tou", low):
            return item(code, "tou", f"{CLASSES[code].name} (time of use)")
        if n == "1":
            if re.search(r"less than\s*5|<\s*5|up\s*to\s*5\s*kw|\(a\)|1\s*a\)", low + " " + s.lower()):
                return item(code, "lt5kw", "Bulk supply at 400/230 V, under 5 kW")
            return item(code, "ge5kw", "Bulk supply at 400 V, 5–500 kW")
        return item(code, "flat", CLASSES[code].name)

    if s.startswith("D"):
        if prepaid:
            return item("D-P", "prepaid", "Agricultural tube-wells, prepaid")
        scarp = bool(re.search(r"scarp", low)) or s.startswith("D-1") or s.startswith("D1")
        code = "D-1" if scarp else "D-2"
        if tou or re.search(r"time of use|tou", low):
            return item(code, "tou", f"{CLASSES[code].name} (time of use)")
        if scarp and re.search(r"less than\s*5|<\s*5", low):
            return item(code, "lt5kw", "Agricultural tube-wells, SCARP, under 5 kW")
        return item(code, "flat", CLASSES[code].name)

    if s.startswith("F"):
        return item("F", "seasonal", "Seasonal industrial supply")
    if s.startswith("G") or re.search(r"public lighting|street lighting", low):
        return item("G", "street", "Public lighting")
    # railway traction is printed as I, J or H in different years: the label decides
    if re.search(r"rail\s*w?a?y", low) or (s.startswith("I") and not re.search(r"colon", low)):
        return item("I", "traction", "Railway traction")
    if s.startswith("H") or re.search(r"residential colon", low):
        return item("H", "colonies", "Residential colonies attached to industrial premises")
    if s.startswith("J") and not re.search(r"rawat|azad|ajk|kashmir", low):
        # special contracts under the NEPRA (Supply of Power) Regulations 2015 (2019 -> 2021 prints)
        m = re.match(r"J-?(\d)", s)
        n = m.group(1) if m else ("1" if re.search(r"20\s*mw", low) else None)
        if n is None:
            raise ValueError(f"special contract line {label!r} under {section!r}")
        code = f"J-{n}"
        volt = "" if n == "1" else ("-11kv" if re.search(r"11\s*,?\s*33\s*kv|11\s*kv", low) else "-66kv")
        vname = "" if n == "1" else (", 11/33 kV" if volt == "-11kv" else ", 66 kV and above")
        if tou or re.search(r"time of use|tou", low):
            return item(code, f"tou{volt}", f"{CLASSES[code].name}{vname} (time of use)")
        return item(code, f"flat{volt}", f"{CLASSES[code].name}{vname}")
    if s.startswith("K") or s.startswith("J"):
        if re.search(r"rawat", low):
            return item("K-2", "rawat", "Special contract: Rawat Lab")
        if tou or re.search(r"time of use|tou", low):
            return item("K-1", "tou", "Special contract: Azad Jammu & Kashmir (time of use)")
        return item("K-1", "ajk", "Special contract: Azad Jammu & Kashmir")
    raise ValueError(f"unknown section {section!r} for {label!r}")


# ---------------------------------------------------------------------------------------------
# checks every transcription must pass


def _num(v) -> float | None:
    if v is None or v == "" or v == "-":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace(",", "").strip()
    if s in ("-", "—", "–"):
        return None
    if "?" in s:
        raise ValueError(f"unreadable cell {v!r}")
    return float(s)


@dataclass
class Problem:
    where: str
    message: str

    def __str__(self) -> str:
        return f"{self.where}: {self.message}"


def check_schedule(rows: list[Row], where: str = "") -> list[Problem]:
    """The checks a schedule must pass before it is stored. Returns the problems (empty = ok).
    Pure.

    - every line has a variable charge (a fixed-charge-only line is allowed only for the
      time-of-use line that carries the fixed charge on its peak band)
    - charges are in range: 0 < variable ≤ 200 Rs/kWh, fixed ≤ 10,000 Rs/consumer, ≤ 5,000 Rs/kW
    - residential slabs: within each group they are contiguous and ascending, and the
      unprotected rate rises (never falls) slab by slab; a protected slab is cheaper than the
      unprotected slab of the same units; lifeline is cheaper than protected
    - time of use: every peak band has an off-peak band and peak is not below off-peak (a flat
      time-of-use rate is printed for some years, e.g. agricultural tube-wells)
    - no item appears twice
    """
    out: list[Problem] = []
    seen: set[tuple[str, str]] = set()
    by_key: dict[tuple[str, str], Row] = {}
    for r in rows:
        k = (r.item_key, r.tou)
        if k in seen:
            out.append(Problem(where, f"{r.item_key} {r.tou or 'flat'} appears twice"))
        seen.add(k)
        by_key[k] = r
        if r.variable is None and r.determined is None and not r.withheld:
            out.append(Problem(where, f"{r.item_key} {r.tou}: no variable charge"))
        for name, v, hi in (("variable", r.variable, 200), ("determined", r.determined, 200)):
            if v is not None and not (0 < v <= hi):
                out.append(Problem(where, f"{r.item_key} {r.tou}: {name} charge {v} out of range"))
        if r.fixed_per_consumer is not None and not (0 <= r.fixed_per_consumer <= 10000):
            out.append(Problem(where, f"{r.item_key}: fixed charge {r.fixed_per_consumer} Rs/consumer out of range"))
        if r.fixed_per_kw is not None and not (0 <= r.fixed_per_kw <= 5000):
            out.append(Problem(where, f"{r.item_key}: fixed charge {r.fixed_per_kw} Rs/kW out of range"))
    # time of use
    for (key, tou), r in by_key.items():
        if tou == "peak":
            off = by_key.get((key, "off_peak"))
            if off is None:
                out.append(Problem(where, f"{key}: peak without off-peak"))
                continue
            for name in ("variable", "determined"):
                p, o = getattr(r, name), getattr(off, name)
                if p is not None and o is not None and p < o:
                    out.append(Problem(where, f"{key}: {name} peak {p} below off-peak {o}"))
        if tou == "off_peak" and (key, "peak") not in by_key:
            out.append(Problem(where, f"{key}: off-peak without peak"))
    # residential slabs
    res = [r for r in rows if r.class_code == "A-1" and r.consumer_group and r.slab_from is not None and not r.prepaid]
    for grp in CONSUMER_GROUPS:
        g = sorted([r for r in res if r.consumer_group == grp], key=lambda r: r.slab_from)
        for a, b in zip(g, g[1:]):
            if a.slab_to is None or b.slab_from != a.slab_to + 1:
                out.append(Problem(where, f"{grp} slabs not contiguous: {a.item_key} then {b.item_key}"))
            if grp == "unprotected" and a.variable is not None and b.variable is not None and b.variable < a.variable:
                out.append(Problem(where, f"unprotected rate falls from {a.item_key} ({a.variable}) to {b.item_key} ({b.variable})"))
    unprot = {(r.slab_from, r.slab_to): r for r in res if r.consumer_group == "unprotected"}
    for r in res:
        if r.consumer_group == "protected":
            u = unprot.get((r.slab_from, r.slab_to))
            if u and r.variable is not None and u.variable is not None and not r.variable < u.variable:
                out.append(Problem(where, f"protected {r.item_key} ({r.variable}) not below unprotected ({u.variable})"))
    life = [r for r in res if r.consumer_group == "lifeline" and r.variable is not None]
    prot = [r for r in res if r.consumer_group == "protected" and r.variable is not None]
    if life and prot and max(r.variable for r in life) > min(r.variable for r in prot):
        out.append(Problem(where, "a lifeline rate is above a protected rate"))
    return out


# ---------------------------------------------------------------------------------------------
# sheets: a schedule as transcribed


@dataclass
class Sheet:
    """One printed schedule (an annex): its lines in print order. `columns` names what each
    value column holds: 'fixed_per_consumer', 'fixed_per_kw', 'variable', 'determined', or a
    company code for a cross-company table of determined rates."""
    id: str
    columns: list[str]
    lines: list[dict] = field(default_factory=list)   # {section, sr, label, tou, group, values: [...]}
    withheld: dict = field(default_factory=dict)       # line number (1-based) -> columns left blank


def sheet_rows(sheet: Sheet, company: str | None = None) -> list[Row]:
    """A transcribed sheet → canonical rows. For a cross-company sheet (columns hold company
    codes) `company` picks the column read as the determined rate. Pure; raises ValueError on
    a line it cannot place or a cell it cannot read."""
    rows: list[Row] = []
    for i, ln in enumerate(sheet.lines, 1):
        tou = {"peak": "peak", "off-peak": "off_peak", "off_peak": "off_peak", "offpeak": "off_peak"}.get(
            (ln.get("tou") or "").strip().lower(), "")
        code, key, name, extra = canon_row(ln["section"], ln["label"], tou, ln.get("group"))
        vals = dict(zip(sheet.columns, ln.get("values") or []))
        r = Row(code, key, name, ln["label"], tou, extra.get("consumer_group"), extra.get("slab_from"),
                extra.get("slab_to"), bool(extra.get("prepaid")), line=i)
        r.fixed_per_consumer = _num(vals.get("fixed_per_consumer"))
        r.fixed_per_kw = _num(vals.get("fixed_per_kw"))
        r.variable = _num(vals.get("variable"))
        r.determined = _num(vals.get(company)) if company and company in vals else _num(vals.get("determined"))
        r.withheld = tuple(sheet.withheld.get(i, ()))
        rows.append(r)
    return rows


def sheets_of(doc: dict) -> dict[str, Sheet]:
    """The data file's sheets ({id: {columns, lines: [[section, label, tou, group, *cells]]}})
    → Sheets. Pure."""
    out = {}
    for sid, s in doc.get("sheets", {}).items():
        lines = [{"section": ln[0], "label": ln[1], "tou": ln[2], "group": ln[3] or None, "values": ln[4:]}
                 for ln in s["lines"]]
        withheld: dict = {}
        for ln_no, col in s.get("withheld", []):
            withheld.setdefault(int(ln_no), []).append(col)
        out[sid] = Sheet(sid, list(s["columns"]), lines, withheld)
    return out


@dataclass
class Schedule:
    """One company's schedule as notified: the full schedule in force from `effective_from`."""
    notification_id: str
    disco: str
    notified_on: date | None        # None: a schedule known from the company's own page, which names no notification
    effective_from: date
    sheet: str
    rows: list[Row]
    notes: list[str] = field(default_factory=list)
    replaced_on: date | None = None  # the day a schedule that is not held replaced it


def opt_date(v: str | None) -> date | None:
    return date.fromisoformat(v) if v else None


def schedules_of(doc: dict) -> list[Schedule]:
    """Every (notification × company) schedule in the data file, each checked: raises
    ValueError listing every problem. Pure."""
    sheets = sheets_of(doc)
    out: list[Schedule] = []
    problems: list[str] = []
    for n in doc.get("notifications", []):
        for a in n["applies"]:
            sheet = sheets[a["sheet"]]
            try:
                rows = sheet_rows(sheet)
            except ValueError as exc:
                problems.append(f"{a['sheet']}: {exc}")
                continue
            # a check a printed (and confirmed) schedule fails on purpose: kept as printed (sheet "as_printed")
            accepted = set(doc["sheets"][a["sheet"]].get("as_printed") or [])
            problems += [str(p) for p in check_schedule(rows, a["sheet"]) if p.message not in accepted]
            for d in a["discos"]:
                if canon_disco(d) != d:
                    problems.append(f"{n['id']}: unknown company {d!r}")
                out.append(Schedule(n["id"], d, opt_date(n.get("notified_on")),
                                    date.fromisoformat(n["effective_from"]), a["sheet"],
                                    [Row(**{**r.__dict__}) for r in rows],
                                    list(doc["sheets"][a["sheet"]].get("notes") or []), opt_date(n.get("replaced_on"))))
    if problems:
        raise ValueError("; ".join(sorted(set(problems))))
    return out


def merge_determined(rows: list[Row], determined: list[Row]) -> list[Row]:
    """Fill each row's determined rate from a company's own determined schedule (matched on
    item and time of use). Pure."""
    by = {(r.item_key, r.tou): r.determined for r in determined if r.determined is not None}
    for r in rows:
        if (r.item_key, r.tou) in by:
            r.determined = by[(r.item_key, r.tou)]
    return rows


def disco_of(text: str) -> str | None:
    return canon_disco(text)
