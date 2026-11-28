"""Parser for NEPRA's Performance Evaluation Reports of the distribution companies.

Each annual report (FY2012-13 →) tables every DISCO's figures for the year against NEPRA's
targets (part 2) and restates the previous four years (part 3, "comparison with last four
years"); the half-year report (Jul–Dec 2024 →) tables every DISCO month by month. The tables
are text, laid out differently almost every year, so this reads them from word positions:

  1. words → lines (same baseline), lines → blocks of consecutive DISCO rows;
  2. a block's header (the lines just above it) holds either fiscal-year columns (a
     comparison table: every value is assigned to the nearest year column) or metric labels
     (a detail table: values are read in column order);
  3. the block is classified by its caption ("Table 17: SAIFI …", "TABLE 17 SAIFI-No.") and
     the numbered section heading above it ("3.3 System Average Interruption Frequency …").

Output: `Print`s — one printed figure (series, DISCO, period, value) with the table it came
from. `latest_prints` keeps one figure per point per report (a year's own detail table beats
its comparison column); across reports the newest report's print is the current value and
every earlier print is a vintage (`scripts/vintages_nepra_per.py`). Pure — no I/O but the
PDF bytes handed in.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import date

from ingestion.discos_pk import canon

# ---------------------------------------------------------------------------------------------
# series


@dataclass(frozen=True)
class Metric:
    id: str
    name: str
    unit: str
    lead: str
    max_value: float


ANNUAL = "energy.disco"
METRICS = {m.id: m for m in [
    Metric("td_losses", "Transmission and distribution losses", "percent",
           "Share of the electricity each distribution company bought that it lost before billing (T&D losses), by fiscal year.", 100),
    Metric("td_losses_target", "Transmission and distribution loss target", "percent",
           "The T&D loss level NEPRA allowed each distribution company in its tariff, by fiscal year.", 100),
    Metric("td_loss_cost", "Cost of losses above NEPRA's target", "pkr_mn",
           "What each distribution company's T&D losses above NEPRA's target cost, Rs million, by fiscal year.", 1e6),
    Metric("recovery", "Bill recovery", "percent",
           "Share of each distribution company's billing that it collected, by fiscal year.", 250),
    Metric("recovery_loss", "Revenue lost to under-recovery", "pkr_mn",
           "Billed revenue each distribution company did not collect against NEPRA's 100% target, Rs million, by fiscal year.", 1e6),
    Metric("billing", "Billing", "pkr_mn", "What each distribution company billed its consumers, Rs million, by fiscal year.", 1e8),
    Metric("collection", "Collection", "pkr_mn", "What each distribution company collected from its consumers, Rs million, by fiscal year.", 1e8),
    Metric("saifi", "Interruption frequency (SAIFI)", "count",
           "System Average Interruption Frequency Index: how many supply interruptions the average consumer of each distribution company had in the year.", 1e5),
    Metric("saifi_target", "Interruption frequency target (SAIFI)", "count",
           "The SAIFI level NEPRA set for each distribution company, interruptions per consumer per year.", 1e5),
    Metric("saidi", "Interruption duration (SAIDI)", "minutes",
           "System Average Interruption Duration Index: total minutes without supply for the average consumer of each distribution company in the year.", 1e7),
    Metric("saidi_target", "Interruption duration target (SAIDI)", "minutes",
           "The SAIDI level NEPRA set for each distribution company, minutes per consumer per year.", 1e7),
    Metric("connections_delayed", "New connections not given on time", "percent",
           "Share of eligible applicants each distribution company did not connect within the time NEPRA's service standards allow, by fiscal year.", 100),
    Metric("load_shedding", "Load shedding", "hours",
           "Average daily hours of load shedding in each distribution company's area, by fiscal year.", 24),
    Metric("load_shedding_monitored", "Load shedding monitored by NEPRA", "hours",
           "Average daily hours of load shedding in each distribution company's area as NEPRA's own monitoring found them, by fiscal year.", 24),
    Metric("voltage_complaints", "Voltage complaints", "count",
           "Number of each distribution company's consumers who complained that their voltage was outside the permitted range, by fiscal year.", 1e7),
    Metric("consumers", "Consumers", "count", "Number of consumers each distribution company serves, as reported for the fiscal year.", 1e8),
    Metric("complaints", "Consumer complaints", "count",
           "Consumer service complaints each distribution company received in the fiscal year.", 1e8),
    Metric("complaint_centres", "Complaint centres", "count", "Number of complaint centres each distribution company runs.", 1e5),
    Metric("fatalities", "Fatal accidents", "count",
           "People killed in electrical accidents on each distribution company's network in the fiscal year, employees and public.", 1e4),
    Metric("fatalities_employees", "Fatal accidents, employees", "count",
           "Employees of each distribution company killed in electrical accidents in the fiscal year.", 1e4),
    Metric("fatalities_public", "Fatal accidents, public", "count",
           "Members of the public killed in electrical accidents on each distribution company's network in the fiscal year.", 1e4),
    Metric("fault_rate", "Fault rate", "per_km",
           "Faults per kilometre of each distribution company's network in the fiscal year.", 1e4),
    Metric("faults", "Network faults", "count", "Faults on each distribution company's network in the fiscal year.", 1e8),
    Metric("network_km", "Network length", "km", "Length of each distribution company's distribution network, km.", 1e7),
]}


def series_id(metric: str) -> str:
    return f"{ANNUAL}.{metric}"


# ---------------------------------------------------------------------------------------------
# geometry


@dataclass
class Word:
    x0: float
    x1: float
    text: str

    @property
    def xc(self) -> float:
        return (self.x0 + self.x1) / 2


@dataclass
class Line:
    top: float
    words: list[Word]

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)


def page_lines(page) -> list[Line]:
    """pdfplumber page → lines of words on one baseline, top to bottom."""
    words = page.extract_words(x_tolerance=1.5, y_tolerance=2, keep_blank_chars=False)
    lines: list[Line] = []
    for w in sorted(words, key=lambda w: (round(w["top"]), w["x0"])):
        if lines and abs(lines[-1].top - w["top"]) <= 3:
            lines[-1].words.append(Word(w["x0"], w["x1"], w["text"]))
        else:
            lines.append(Line(w["top"], [Word(w["x0"], w["x1"], w["text"])]))
    for ln in lines:
        ln.words = _join_spaced(sorted(ln.words, key=lambda w: w.x0))
    return lines


def _join_spaced(words: list[Word]) -> list[Word]:
    """Re-join text set with wide letter spacing ("M E P C O 0 . 4 3"), which the PDF holds as
    one glyph per word: consecutive single characters less than 4pt apart form one word."""
    out: list[Word] = []
    run = False
    for w in words:
        if (len(w.text) == 1 and out and run and w.x0 - out[-1].x1 < 4):
            out[-1] = Word(out[-1].x0, w.x1, out[-1].text + w.text)
            continue
        out.append(w)
        run = len(w.text) == 1
    return out


_NUM = re.compile(r"^\(?[-−–+]?\s?[\d,]*\.?\d+%?\)?%?$")
_DASH = {"-", "–", "—", "N/A", "n/a", "NA", "nil", "Nil"}


def num(tok: str) -> float | None:
    t = tok.strip().replace("−", "-").replace("–", "-").lstrip("+")
    neg = t.startswith("(") and t.endswith(")")
    t = t.strip("()%").replace(" ", "")
    if t.count(",") and not re.fullmatch(r"-?\d{1,3}(,\d{3})+(\.\d+)?", t):
        t = t.replace(",", "")  # "218,16" (a misplaced separator) → 21816
    t = t.replace(",", "")
    try:
        v = float(t)
    except ValueError:
        return None
    return -v if neg else v


def decimals(tok: str) -> int:
    t = tok.strip("()%")
    return len(t.split(".")[1]) if "." in t else 0


def line_disco(ln: Line) -> tuple[str, list[Word], float] | None:
    """(DISCO code, the value words after the name, the name's left x) when the line holds a
    table row: a DISCO name followed by figures. The name need not start the line — a table
    beside a column of prose shares its baselines. A line naming two DISCOs is a chart axis."""
    ws = ln.words
    for i in range(len(ws)):
        for n in (3, 2, 1):
            if i + n > len(ws):
                continue
            code = canon(" ".join(w.text for w in ws[i:i + n]))
            if not code and n == 1 and ws[i].text in ("K-", "K", "K-E"):
                code = "K-Electric"  # "K-" on the row, "Electric" wrapped onto the next line
            if not code:
                continue
            vals = _value_run(ws[i + n:])
            if vals:
                return code, vals, ws[i].x0
            break
    return None


def wrapped_row(lines: list[Line], i: int) -> tuple[str, list[Word], float] | None:
    """A row whose name wrapped around its figures: "K-" just above a line of figures and
    "Electric" just below (the cell is centred vertically), so the figures' line has no name."""
    ln = lines[i]
    vals = _value_run(ln.words)
    if not vals or len(vals) != len(ln.words):
        return None
    near = [lines[j] for j in (i - 1, i + 1)
            if 0 <= j < len(lines) and abs(lines[j].top - ln.top) <= 8 and len(lines[j].words) <= 2
            and not any(_NUM.match(w.text) for w in lines[j].words)]
    if not near:
        return None
    code = canon(" ".join(l.text for l in near)) or (canon(near[0].text) if len(near) == 1 else None)
    return (code, vals, min(w.x0 for l in near for w in l.words)) if code else None


def _value_run(words: list[Word]) -> list[Word]:
    """The figures right after a DISCO name, up to the first word that is not a figure."""
    out = []
    for w in words:
        t = w.text.strip()
        if t in ("*", "**", "%", "+"):
            continue
        if _NUM.match(t) or t in _DASH:
            out.append(w)
        else:
            break
    return out if any(_NUM.match(w.text.strip()) for w in out) else []


@dataclass
class Row:
    disco: str
    top: float
    cells: list[tuple[float, str]]   # (x-centre, token) of each value or dash
    x0: float = 0.0                  # left edge of the DISCO name


@dataclass
class Block:
    page: int
    rows: list[Row]
    header: list[Line]
    caption: str
    heading: str
    years: list[tuple[float, int]] = field(default_factory=list)   # (x-centre, FY start year)
    months: list[tuple[float, date]] = field(default_factory=list)

    @property
    def context(self) -> str:
        return f"{self.caption} || {self.heading} || " + " ".join(l.text for l in self.header)


_FY_TOK = re.compile(r"^(?:FY)?(20\d\d|19\d\d)\s*[-–/]\s*(\d{2}|\d{4})$")
_HEADING = re.compile(r"^(\d{1,2}(?:\.\d{1,2}){1,3})\.?\s+([A-Za-z].{3,})$")
_CAPTION = re.compile(r"^(?:table|TABLE)\s*[-#:]?\s*\d+", re.I)


def _row_cells(words: list[Word]) -> list[tuple[float, str]]:
    out = []
    for w in words:
        t = w.text.strip()
        if _NUM.match(t) or t in _DASH:
            out.append((w.xc, t))
    return out


def _fy_tokens(ln: Line) -> dict[int, float]:
    cols: dict[int, float] = {}
    ws = ln.words
    i = 0
    while i < len(ws):
        t, x = ws[i].text, ws[i].xc
        # "2014-" "15" or "2014" "-" "15" split across words
        if i + 2 < len(ws) and ws[i + 1].text in ("-", "–") and re.fullmatch(r"\d{2,4}", ws[i + 2].text):
            t, x = t + "-" + ws[i + 2].text, (ws[i].x0 + ws[i + 2].x1) / 2
            i += 2
        elif i + 1 < len(ws) and t.endswith("-") and re.fullmatch(r"\d{2,4}", ws[i + 1].text):
            t, x = t + ws[i + 1].text, (ws[i].x0 + ws[i + 1].x1) / 2
            i += 1
        m = _FY_TOK.match(t.replace(" ", ""))
        if m:
            y0, y1 = int(m.group(1)), m.group(2)
            end = int(y1) if len(y1) == 4 else (y0 // 100) * 100 + int(y1)
            if end == y0 + 1:
                cols.setdefault(y0, x)
        i += 1
    return cols


def fy_columns(lines: list[Line]) -> list[tuple[float, int]]:
    """(x-centre, FY start year) of a comparison table's year columns: the header line with
    the most fiscal-year labels (another line's stray "2015-16" must not move a column)."""
    best: dict[int, float] = {}
    for ln in lines:
        cols = _fy_tokens(ln)
        if len(cols) > len(best):
            best = cols
    return sorted((x, y) for y, x in best.items())


def _window(ln: Line, x_left: float) -> Line | None:
    """The part of a line from the table's left edge on (drops a prose column to its left)."""
    ws = [w for w in ln.words if w.x0 >= x_left - 40]
    return Line(ln.top, ws) if ws else None


def blocks(pdf) -> list[Block]:
    """Every table of DISCO rows in the report, with its header, caption and section."""
    out: list[Block] = []
    heading = ""
    for pno, page in enumerate(pdf.pages, 1):
        lines = page_lines(page)
        cur: list[tuple[int, Row]] = []

        def close(cur=cur):
            if len(cur) < 3:
                cur.clear()
                return
            first_i, last_i = cur[0][0], cur[-1][0]
            x_left = min(r.x0 for _, r in cur)
            top, bottom = lines[first_i].top, lines[last_i].top
            hdr = [w for ln in lines[:first_i] if top - ln.top <= 95 and not _HEADING.match(ln.text)
                   for w in [_window(ln, x_left)] if w]
            after = [w for ln in lines[last_i + 1:last_i + 16] if ln.top - bottom <= 110
                     for w in [_window(ln, x_left)] if w]
            cap_i = next((j for j, ln in enumerate(after) if _CAPTION.match(ln.text)), None)
            cap = after[cap_i].text if cap_i is not None else ""
            if (cap_i is not None and re.fullmatch(r"(?i)table\s*\d+\s*", cap) and cap_i + 1 < len(after)
                    and not re.match(r"^\d+(\.\d+)*\s", after[cap_i + 1].text)):
                cap = cap + " " + after[cap_i + 1].text   # a bare "TABLE 17": its title is the next line
            if not cap:
                cap = next((ln.text for ln in reversed(hdr) if _CAPTION.match(ln.text)), "")
            blk = Block(pno, [r for _, r in cur], hdr, cap, heading)
            blk.years = fy_columns(hdr)
            out.append(blk)
            cur.clear()

        for i, ln in enumerate(lines):
            d = line_disco(ln) or wrapped_row(lines, i)
            if not d and _HEADING.match(ln.text) and len(ln.words) <= 18:
                close()
                heading = ln.text
                continue
            if d:
                code, vals, x0 = d
                row = Row(code, ln.top, _row_cells(vals), x0)
                if cur and (ln.top - cur[-1][1].top > 40 or abs(x0 - cur[-1][1].x0) > 60):
                    close()
                cur.append((i, row))
                continue
            if cur and ln.top - cur[-1][1].top > 40:
                close()
        close()
    return out


# ---------------------------------------------------------------------------------------------
# classification


def classify(ctx: str) -> str | None:
    c = ctx.lower().replace("&amp;", "&")
    if "financial" in c and ("recovery" in c or "billing" in c):
        return "recovery_loss"
    if "financial" in c and ("t&d" in c or "t & d" in c or "loss" in c):
        return "td_loss_cost"
    if re.search(r"load[\s-]*shedding", c):   # "Average Duration of Load Shedding" is not SAIDI
        return "load_shedding"
    if "saidi" in c or "duration" in c:
        return "saidi"
    if "saifi" in c or "frequency" in c:
        return "saifi"
    if "voltage" in c:
        return "voltage_complaints"
    if "new connection" in c or "ripe" in c or "pending connection" in c:
        return "connections"
    if "fault" in c:
        return "fault_rate"
    if "fatal" in c or "safety" in c or "accident" in c:
        return "fatalities"
    if "complain" in c:
        return "complaints"
    if "recovery" in c or "collection" in c:
        return "recovery"
    if "t&d" in c or "t & d" in c or "transmission and distribution" in c or "losses" in c:
        return "td_losses"
    return None


def topic(blk: Block) -> str | None:
    """A table's topic from its caption first, then its section heading, then its header.
    Ranking / weightage tables are NEPRA's scoring, not data. A "Financial impact" section
    (its heading often wraps) is decided on caption + heading + header together."""
    hdr = " ".join(l.text for l in blk.header)
    allx = f"{blk.caption} {blk.heading} {hdr}".lower()
    if re.search(r"ranking|weightage|marks|score|rating", f"{blk.caption} {blk.heading} {hdr}".lower()):
        return None
    if "....." in hdr or re.search(r"without\s+lt", f"{blk.caption} {hdr}".lower()):
        return None   # a contents page; SAIFI/SAIDI "without LT interruptions" (the with-LT table is the series)
    if "financial" in f"{blk.caption} {blk.heading}".lower():
        return "recovery_loss" if re.search(r"recovery|billing|collection", allx) else "td_loss_cost"
    for part in (blk.caption, blk.heading, hdr):
        t = classify(part)
        if t:
            return t
    return None


# ---------------------------------------------------------------------------------------------
# prints


@dataclass(frozen=True)
class Print:
    series_id: str
    disco: str
    period: date
    value: float
    dp: int
    table: str        # "detail" (the year's own table), "comparison", "chapter" (FY2012-13's company tables), "monthly"
    page: int
    extra: tuple = ()  # further dimensions, e.g. (("sector", "private"),)

    @property
    def dims(self) -> dict[str, str]:
        return {"disco": self.disco, **dict(self.extra)}


def fy_end(y0: int) -> date:
    return date(y0 + 1, 6, 30)


# detail tables: value positions → metrics (None = skip), per topic
_DETAIL = {
    "td_losses": ["td_losses", "td_losses_target"],
    "recovery": ["recovery"],
    "saifi": ["saifi", "saifi_target"],
    "saidi": ["saidi", "saidi_target"],
    "connections": ["connections_delayed"],
    "load_shedding": ["load_shedding"],
    "voltage_complaints": ["voltage_complaints", "consumers"],
    "complaints": ["complaints", "complaint_centres"],
    "fault_rate": ["network_km", "faults", "fault_rate"],
}
_COMPARISON = {
    "td_losses": "td_losses", "recovery": "recovery", "saifi": "saifi", "saidi": "saidi",
    "connections": "connections_delayed", "load_shedding": "load_shedding",
    "voltage_complaints": "voltage_complaints", "complaints": "complaints", "fatalities": "fatalities",
    "fault_rate": "fault_rate",
}


def _money_scale(header: str) -> float:
    """Rs million per printed unit, from the table's own column labels (the prose nearby talks
    in billions even when the table is in millions)."""
    c = header.lower()
    if re.search(r"million|mln|\bmn\b", c):
        return 1.0
    return 1000.0 if re.search(r"bln|billion|\bbn\b", c) else 1.0


COUNTS = {"complaints", "voltage_complaints", "consumers", "faults", "complaint_centres", "fatalities",
          "fatalities_employees", "fatalities_public"}
_DOT_THOUSANDS = re.compile(r"^\d{1,3}(\.\d{3})+$")


def count_value(metric: str, tok: str) -> float | None:
    """A count printed "62.167" is 62,167 (a point used as the thousands separator; counts
    have no fractions)."""
    if metric in COUNTS and _DOT_THOUSANDS.match(tok.strip()):
        return float(tok.replace(".", ""))
    return num(tok)


def block_prints(blk: Block, report_fy: int) -> list[Print]:
    t = topic(blk)
    if t is None:
        return []
    out: list[Print] = []
    if len(blk.years) >= 2:  # comparison table: assign every value to its nearest year column
        metric = _COMPARISON.get(t)
        if not metric:
            return []
        xs = [x for x, _ in blk.years]
        for r in blk.rows:
            used: set[int] = set()
            for xc, tok in r.cells:
                j = min(range(len(xs)), key=lambda k: abs(xs[k] - xc))
                if j in used or abs(xs[j] - xc) > 45:
                    continue
                used.add(j)
                v = count_value(metric, tok)
                if v is not None:
                    out.append(Print(series_id(metric), r.disco, fy_end(blk.years[j][1]), v, decimals(tok),
                                     "comparison", blk.page))
        return out
    # detail table: the report's own year; values in column order
    hdr = " ".join(l.text for l in blk.header).lower()
    ctx = f"{blk.caption} {blk.heading} {hdr}".lower()
    if re.search(r"jul\w*\s*-\s*dec|31st\s+dec|as on 31", ctx):
        return []   # a half-year table printed alongside the annual figures
    if t == "connections" and re.search(r"domestic|category|aging|ageing|up to 1", ctx):
        return []   # pending connections by category / by age (not in the annual series)
    period = fy_end(report_fy)
    for r in blk.rows:
        toks = [tok for _, tok in r.cells]
        vals = [num(tok) for tok in toks]
        if t in ("td_loss_cost", "recovery_loss"):
            keep = [k for k, tok in enumerate(toks) if "%" not in tok]   # "(99.3%)" collection ratios
            toks, vals = [toks[k] for k in keep], [vals[k] for k in keep]
            if not vals or vals[-1] is None:
                continue
            scale = _money_scale(hdr)
            metric = "td_loss_cost" if t == "td_loss_cost" else "recovery_loss"
            out.append(Print(series_id(metric), r.disco, period, round(vals[-1] * scale, 6), decimals(toks[-1]),
                             "detail", blk.page))
            if t == "recovery_loss" and "billing" in hdr and "collection" in hdr and len(vals) >= 3:
                for k, m in ((0, "billing"), (1, "collection")):
                    if vals[k] is not None:
                        out.append(Print(series_id(m), r.disco, period, round(vals[k] * scale, 6), decimals(toks[k]),
                                         "detail", blk.page))
            continue
        if t == "complaints" and "cent" not in hdr and "consumer" in hdr:
            names = ["consumers", "complaints"]   # FY2014-15: consumers | complaints | % | per day
        elif t == "fatalities":
            names = ["fatalities_employees", "fatalities_public", "fatalities"]
            if len(vals) < 3:
                names = ["fatalities"]   # "Reported figures of fatalities | Target"
        elif t == "load_shedding" and "monitored" in hdr:
            names = ["load_shedding", "load_shedding_monitored"]
        else:
            names = _DETAIL.get(t, [])
        for k, m in enumerate(names):
            v = count_value(m, toks[k]) if k < len(toks) else None
            if v is not None:
                out.append(Print(series_id(m), r.disco, period, v, decimals(toks[k]), "detail", blk.page))
    return out


def report_prints(pdf_bytes: bytes, report_fy: int, half_year: bool = False) -> tuple[list[Print], list[Block]]:
    """Every figure a report prints. `report_fy` = the fiscal year it evaluates (its start
    year); a half-year report is read month by month."""
    import pdfplumber

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        bl = blocks(pdf)
        prints: list[Print] = []
        if half_year:
            return half_year_prints(bl), bl
        for b in bl:
            prints += block_prints(b, report_fy)
        if report_fy <= 2012:
            prints += chapter_prints(pdf, report_fy)
    return prints, bl


def report_published(pdf_bytes: bytes) -> date | None:
    """When the report was produced: the PDF's own modification (else creation) date — NEPRA's
    page carries no dates."""
    import pdfplumber

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        meta = pdf.metadata or {}
    for key in ("ModDate", "CreationDate"):
        m = re.match(r"D:(\d{4})(\d{2})(\d{2})", str(meta.get(key) or ""))
        if m:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return None


def latest_prints(prints: list[Print]) -> dict[tuple, Print]:
    """One print per point within a report: the year's own detail table beats a comparison
    column; among equals the first table printed wins."""
    best: dict[tuple, Print] = {}
    for p in prints:
        k = (p.series_id, p.disco, p.period, p.extra)
        cur = best.get(k)
        if cur is None or (cur.table != "detail" and p.table == "detail"):
            best[k] = p
    return best


# ---------------------------------------------------------------------------------------------
# FY2012-13 report: one "TABLE-II" per company, parameters as numbered rows × three years

_CHAPTER_ROWS = [  # (description keywords, metric) — first match wins
    (r"technical\s+losses", "td_losses"),
    (r"percentage\s+of\s+recovery|recovery", "recovery"),
    (r"consumers\s+served", "consumers"),
    (r"saifi", "saifi"),
    (r"saidi", "saidi"),
    (r"%\s*age\s+consumers.*not\s+given|percentage.*not\s+given", "connections_delayed"),
    (r"complaints\s+about\s+voltage", "voltage_complaints"),
    (r"load[\s-]*shedding", "load_shedding"),
    (r"complaints\s+received", "complaints"),
    (r"faults\s*/\s*km", "fault_rate"),
    (r"length\s+of\s+distribution", "network_km"),
    (r"distribution\s+system\s+faults", "faults"),
]


def _chapter_disco(lines: list[Line]) -> str | None:
    for ln in lines[:6]:
        m = re.search(r"\(([A-Za-z\- ]{2,12})\)", ln.text)
        code = canon(m.group(1)) if m else None
        if code:
            return code
        if re.search(r"K\W*ELECTRIC", ln.text, re.I):
            return "K-Electric"
    return None


def chapter_prints(pdf, report_fy: int) -> list[Print]:
    out: list[Print] = []
    for pno, page in enumerate(pdf.pages, 1):
        lines = page_lines(page)
        cols: list[tuple[float, int]] = []
        for ln in lines[:12]:
            ys = [(w.xc, int(w.text[:4])) for w in ln.words if re.fullmatch(r"20\d\d[-‐­]*(\d\d)?", w.text)]
            if len(ys) >= 2:
                cols = ys
                break
        disco = _chapter_disco(lines) if cols else None
        if not cols or not disco:
            continue
        rows = [i for i, ln in enumerate(lines) if ln.words and re.fullmatch(r"\d{1,2}", ln.words[0].text)
                and ln.words[0].x0 < cols[0][0] - 150]
        for k, i in enumerate(rows):
            lo = rows[k - 1] + 1 if k else 0
            hi = rows[k + 1] if k + 1 < len(rows) else len(lines)
            desc = " ".join(lines[j].text for j in range(lo, hi)
                            if j == i or abs(lines[j].top - lines[i].top) <= 16)
            metric = next((m for pat, m in _CHAPTER_ROWS if re.search(pat, desc, re.I)), None)
            if metric is None:
                continue
            for xc, y0 in cols:
                w = next((w for w in lines[i].words[1:] if abs(w.xc - xc) <= 40 and _NUM.match(w.text)), None)
                if w is None:
                    continue
                v = count_value(metric, w.text)
                if v is not None:
                    out.append(Print(series_id(metric), disco, fy_end(y0), v, decimals(w.text), "chapter", pno))
    return out


# ---------------------------------------------------------------------------------------------
# half-year reports (Jul–Dec 2024 →): one table per topic per month

MONTHLY = {m.id: m for m in [
    Metric("energy_purchased_monthly", "Electricity bought, monthly", "gwh",
           "Electricity each distribution company bought or generated in the month (GWh).", 1e5),
    Metric("energy_sold_monthly", "Electricity sold, monthly", "gwh",
           "Electricity each distribution company billed to its consumers in the month (GWh).", 1e5),
    Metric("energy_lost_monthly", "Electricity lost, monthly", "gwh",
           "Electricity each distribution company bought but did not bill in the month (GWh), its T&D losses.", 1e5),
    Metric("td_losses_monthly", "Transmission and distribution losses, monthly", "percent",
           "Share of the electricity each distribution company bought in the month that it lost before billing.", 100),
    Metric("billing_monthly", "Billing, monthly", "pkr_mn",
           "What each distribution company billed in the month, Rs million (dimension sector: private, government, total).", 1e7),
    Metric("collection_monthly", "Collection, monthly", "pkr_mn",
           "What each distribution company collected in the month, Rs million (dimension sector: private, government, total).", 1e7),
    Metric("recovery_monthly", "Bill recovery, monthly", "percent",
           "Collection as a share of billing for each distribution company in the month (dimension sector).", 1000),
    Metric("receivables_monthly", "Receivables, monthly", "pkr_mn",
           "What each distribution company's consumers owed it at the end of the month, Rs million, by debtor "
           "(federal government, defence, power sector, AJ&K, provincial governments, private, total).", 1e8),
    Metric("consumers_by_category", "Consumers by category", "count",
           "Number of each distribution company's consumers at the end of the quarter, by tariff category.", 1e8),
]}

_MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                         "september", "october", "november", "december"], 1)}
_TITLE = re.compile(r"(january|february|march|april|may|june|july|august|september|october|november|december)"
                    r"\W{0,3}(20\d\d)", re.I)
_CATEGORIES = ["domestic", "commercial", "industrial", "agricultural", "bulk", "general_services", "public_lighting",
               "other", "total"]
_DEBTORS = [(0, "federal_government"), (1, "defence"), (2, "power_sector"), (3, "ajk"), (5, "provincial_governments"),
            (7, "private"), (8, "total")]


def month_end(y: int, m: int) -> date:
    return date.fromordinal(date(y + (m == 12), m % 12 + 1, 1).toordinal() - 1)


def half_year_prints(bl: list[Block]) -> list[Print]:
    """The monthly tables of a half-year report: each is titled "<topic> - <Month> <year>"
    (cumulative "Progressive" tables are skipped — the months add up to them)."""
    out: list[Print] = []
    for b in bl:
        title = next((ln.text for ln in reversed(b.header) if _TITLE.search(ln.text)), "")
        t = title.lower()
        if not title or "progressive" in t or re.search(r"jul\w*\s*[-–]\s*(sep|dec)", t):
            continue
        m = _TITLE.search(title)
        period = month_end(int(m.group(2)), _MONTHS[m.group(1).lower()])

        def put(metric: str, disco: str, tok: str, **dims: str) -> None:
            v = num(tok)
            if v is not None:
                out.append(Print(f"{ANNUAL}.{metric}", disco, period, v, decimals(tok), "monthly", b.page,
                                 tuple(sorted(dims.items()))))

        for r in b.rows:
            toks = [tok for _, tok in r.cells]
            if t.startswith("number of consumers") and len(toks) == 9:
                for k, cat in enumerate(_CATEGORIES):
                    put("consumers_by_category", r.disco, toks[k], category=cat)
            elif re.match(r"trans\w* and d\w* loss", t) and len(toks) == 8:
                put("energy_purchased_monthly", r.disco, toks[4])
                put("energy_sold_monthly", r.disco, toks[5])
                put("energy_lost_monthly", r.disco, toks[6])
                put("td_losses_monthly", r.disco, toks[7])
            elif t.startswith("billing & collection") and "as on" not in t and len(toks) == 9:
                for k, sector in ((0, "private"), (3, "government"), (6, "total")):
                    put("billing_monthly", r.disco, toks[k], sector=sector)
                    put("collection_monthly", r.disco, toks[k + 1], sector=sector)
                    put("recovery_monthly", r.disco, toks[k + 2], sector=sector)
            elif t.startswith("receivables") and len(toks) == 9:
                for k, debtor in _DEBTORS:
                    put("receivables_monthly", r.disco, toks[k], debtor=debtor)
    return out
