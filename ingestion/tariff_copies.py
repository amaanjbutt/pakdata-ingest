"""Distribution companies' own copies of a schedule of electricity tariffs — pure helpers.

The companies print the schedule NEPRA's notifications put in force on their websites (an HTML table, an
Excel sheet or a PDF made from one). Those copies are typed text, so they check a transcribed schedule cell
by cell: `keyed()` turns a copy into rows keyed like `nepra_tariffs.canon_row` (item key, time-of-use
band) with every number the row prints, and `unconfirmed()` lists a sheet's values the copy does not
print on the matching row.

A copy's columns differ by company and year (NEPRA's rate, the subsidy, the rate billed, peak and
off-peak side by side), so a row keeps all its numbers in print order rather than naming them.

Pure — no I/O (callers pass the page text or the spreadsheet bytes).
"""
from __future__ import annotations

import re

from ingestion import nepra_tariffs as T

_HEADINGS = [(r"residential\s+colon", "H"), (r"railway", "I"), (r"special\s+contract", "K"), (r"seasonal", "F"),
             (r"public\s+lighting|street\s+light", "G"), (r"temporary", "E"), (r"agricultur", "D"),
             (r"single[\s-]*point|bulk\s+supply|purchase\s+in\s+bulk", "C"), (r"industrial\s+supply", "B"),
             (r"general\s+services", "A-3"), (r"commercial", "A-2"), (r"residential", "A-1")]
_HEADING_TEXT = re.compile(r"general\s+supply|industrial\s+supply|single[\s-]*point|bulk|agricultur|temporary|"
                           r"seasonal|public\s+lighting|residential\s+colon|railway|special\s+contract|"
                           r"general\s+services|commercial|residential", re.I)
_NUM = re.compile(r"^\(?-?[\d,]*\.?\d+\)?$")
_SR = re.compile(r"^\s*([A-K]\s*-?\s*\d[\w() ]{0,6}|[a-e]\s*\)|\(?[ivx]{1,4}\)?|[a-e]\.|\d{1,2})\s*$", re.I)
_CLASS_SR = re.compile(r"^\s*([A-K])\s*-?\s*(\d)", re.I)
_GROUPS = [(r"^\s*un-?\s*protected\s*$", "unprotected"), (r"^\s*protected\s*$", "protected"),
           (r"^\s*life\s*-?\s*line\s*$", "lifeline")]


def _clean(s) -> str:
    return re.sub(r"\s+", " ", str(s or "").replace("\xa0", " ")).strip()


def _norm(v: str) -> str:
    """A printed number -> '12.30' / '1000'; nil and blanks -> ''."""
    s = v.replace(",", "").replace(" ", "").strip("()")
    if s in ("", "-", "—", "–"):
        return ""
    try:
        f = float(s)
    except ValueError:
        return s
    return f"{f:.2f}" if ("." in s or f != int(f)) else str(int(f))


def _is_num(c: str) -> bool:
    c = c.strip()
    return c in ("-", "—", "–") or (bool(_NUM.match(c.replace(" ", ""))) and any(ch.isdigit() for ch in c))


def _grid(table) -> list[list[str]]:
    """One HTML table -> rows of cell texts, colspans and rowspans spread out."""
    grid, spans = [], {}
    for tr in table.find_all("tr"):
        row, col, ci = [], 0, 0
        cells = tr.find_all(["td", "th"])
        while ci < len(cells) or col in spans:
            if col in spans:
                txt, left = spans[col]
                row.append(txt)
                if left <= 1:
                    del spans[col]
                else:
                    spans[col] = (txt, left - 1)
                col += 1
                continue
            c = cells[ci]
            ci += 1
            txt = _clean(c.get_text(" "))
            cs = int(re.sub(r"\D", "", c.get("colspan", "1") or "1") or 1)
            rs = int(re.sub(r"\D", "", c.get("rowspan", "1") or "1") or 1)
            for k in range(min(cs, 30)):
                row.append(txt if k == 0 else "")
                if rs > 1:
                    spans[col] = (txt, rs - 1)
                col += 1
        if any(row):
            grid.append(row)
    return grid


def html_rows(html: str) -> list[list[str]]:
    """A company's tariff page -> rows: every innermost table, each preceded by the class heading printed
    above it (e.g. 'A-1 GENERAL SUPPLY TARIFF - RESIDENTIAL' outside the table)."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    leaf = [t for t in soup.find_all("table") if not t.find("table")]
    ids = set(map(id, leaf))
    rows: list[list[str]] = []
    for t in leaf:
        for s in t.find_all_previous(string=True, limit=60):
            p = s.find_parent("table")
            if p is not None and id(p) in ids and p is not t:
                break
            txt = _clean(s)
            if txt and _HEADING_TEXT.search(txt) and len(txt) < 200:
                rows.append([txt])
                break
        rows += _grid(t)
    return rows


def xls_rows(content: bytes) -> list[list[str]]:
    """An Excel (.xls) copy -> rows of cell texts."""
    import xlrd

    rows = []
    for sh in xlrd.open_workbook(file_contents=content).sheets():
        for r in range(sh.nrows):
            vals = []
            for c in sh.row_values(r):
                if isinstance(c, float):
                    vals.append(f"{c:.2f}" if c != int(c) or c < 100 else f"{int(c)}")
                else:
                    vals.append(str(c))
            rows.append(vals)
    return rows


def _canon(sec: str, label: str, tou: str, grp: str | None):
    t = {"off-peak": "off_peak"}.get(tou, tou)
    if re.search(r"agricultur", label, re.I) and not re.search(r"scarp", label, re.I) \
            and sec.upper().replace(" ", "").startswith("D-1"):
        sec = "D-2"   # 2013-2015 prints number the agricultural time-of-use line D-1(b) too
    try:
        return T.canon_row(sec, label, t, grp)[1]
    except ValueError:
        return None


def keyed(rows: list[list[str]]) -> dict[tuple[str, str], list[list[str]]]:
    """Rows of a copy -> {(item_key, tou): [numbers printed on each matching row, in order]}. A row under a
    'Peak | Off-Peak' header counts for both bands. Pure."""
    out: dict[tuple[str, str], list[list[str]]] = {}
    sec = None
    prev_label, grp_ctx, tou_ctx, hdr = "", None, False, None
    any_group = any(re.match(rx, c or "", re.I) for r in rows for c in r for rx, _ in _GROUPS)
    for cells in rows:
        cells = [_clean(c) for c in cells if _clean(c)]
        if not cells:
            continue
        joined = " ".join(dict.fromkeys(cells))
        nums = [c for c in cells if _is_num(c)]
        real = [c for c in nums if any(ch.isdigit() for ch in c)]
        if not real and re.search(r"tariff|supply|lighting|traction|contract|colon", joined, re.I) and len(joined) < 260:
            h = next((s for rx, s in _HEADINGS if re.search(rx, joined, re.I)), None)
            if h:
                sec, prev_label, grp_ctx, tou_ctx, hdr = h, "", None, False, None
                continue
        if any(re.fullmatch(r"peak", c, re.I) for c in cells) and any(re.fullmatch(r"off.?peak", c, re.I) for c in cells):
            tou_ctx = True
        grp = next((g for c in cells for rx, g in _GROUPS if re.match(rx, c, re.I)), None)
        if grp:
            grp_ctx = grp
        words = list(dict.fromkeys(c for c in cells if not _is_num(c) and not any(re.match(rx, c, re.I) for rx, _ in _GROUPS)))
        sr = words[0] if words and _SR.match(words[0]) else ""
        label = " ".join(w for w in words if w != sr)
        if sr and _CLASS_SR.match(sr):
            hdr = (sr, label) if not real else None
        if not real:
            if label and not re.search(r"peak", label, re.I) and not re.match(r"^(for consumption|time of use)", label, re.I):
                prev_label = label
            continue
        if sec is None:
            if not re.search(r"\d+\s*units|life\s*line", label, re.I):
                continue
            sec = "A-1"
        if not label or re.match(r"^\s*(time\s*of\s*use|tou|peak|off.?peak)", label, re.I):
            label = f"{prev_label} - {label or 'Time of Use'}"
        elif not re.search(r"time\s*of\s*use|peak", label, re.I):
            prev_label = label
        s, lab = (sr, label) if _CLASS_SR.match(sr) else (sec, label)
        if hdr and not _CLASS_SR.match(sr):
            s, lab = hdr[0], f"{hdr[1]} - {label}"
        g = grp or grp_ctx
        if s.upper().replace(" ", "").startswith(("A-1", "A1")) and g is None and not any_group \
                and re.search(r"\d+\s*units", lab, re.I):
            g = "lifeline" if re.search(r"up\s*to\s*50\b|life\s*line", lab, re.I) else "unprotected"
        keys = []
        for tou in ("", "peak") if (tou_ctx or re.search(r"time\s*of\s*use|peak", lab, re.I)) else ("",):
            k = _canon(s, lab, tou, g)
            if k and k.endswith(":tou"):
                keys += [(k, "peak"), (k, "off_peak")]
            elif k and not tou:
                keys.append((k, ""))
        for k in dict.fromkeys(keys):
            out.setdefault(k, []).append([_norm(c) for c in nums])
    return out


def unconfirmed(sheet: T.Sheet, copy: dict, columns=("variable",)) -> list[tuple[str, str, str, str]]:
    """A sheet's values (in `columns`) the copy does not print on the matching row: [(item, tou, column,
    value)]. Items the copy does not print at all are skipped. Pure."""
    out = []
    for r in T.sheet_rows(sheet):
        rows = copy.get((r.item_key, r.tou))
        if not rows:
            continue
        for col in columns:
            v = getattr(r, col)
            if v is None:
                continue
            want = f"{v:.2f}" if v != int(v) or col in ("variable", "determined") else str(int(v))
            if not any(want in nums or (col.startswith("fixed") and f"{v:.2f}" in nums) for nums in rows):
                out.append((r.item_key, r.tou, col, want))
    return out
