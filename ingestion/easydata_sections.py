"""Where an SBP series sits in its table — for series whose SBP name repeats inside one table.

SBP's data API lists a table's series flat, in table order, with only the leaf label: the
external debt servicing table has "Paris club" four times (principal / interest × government /
PSE-guaranteed debt), the IIP table has "Between fellow enterprises" four times (assets /
liabilities × equity / debt). The hierarchy that tells them apart is in SBP's own published
table (indentation, numbered headings), not in the API. This registry writes that hierarchy
down as code ranges, read off SBP's tables on sbp.org.pk (2026-11-28):

  - Pakistan External Debt/Liabilities Servicing (`pakdebtsvr.pdf`, Principal and Interest pages)
  - International Investment Position of Pakistan, BPM6 and BPM5 summaries (`Invest-BPM6/5`)
  - Import Payments by Commodities and Groups (`Import_Payments_by_Commodities_and_Groups.pdf`)
  - Gross Government Domestic Debt and Liabilities (`D-Debt-Liabilities.pdf`)
  - Repatriation of Profit/Dividend on Foreign Investment by Sector (`Repatriation_PD.pdf`)
  - Reserve Money, Asset Quality of the Banking System, External Debt by Sector, HS-2 trade

`scripts/disambiguate_series_names.py` uses `section_qualifier` for series whose names still
collide after frequency, years, table, unit and SBP's own series name — before it falls back to
SBP's series code. `fix_label` corrects the few SBP labels that are plainly wrong (the value
matches a different line of SBP's own table, or its printed table words the line differently), both
where a name is composed (`discover_easydata.parse_dataset_meta`) and after a names swap; SBP's raw
label stays in the series description or in `easydata_series_names`.
"""
from __future__ import annotations

import re

# dataset code -> (first code, last code, label): inclusive ranges in SBP's code order. A series
# gets the label of every range that contains its code, outermost first; a label equal to the
# series' own leaf (its section heading) is skipped.
SECTIONS: dict[str, list[tuple[str, str, str]]] = {
    "TS_GP_ED_PKEDLSER_Q": [
        ("DS00010", "DS00300", "principal"),
        ("DS00020", "DS00110", "government debt"),
        ("DS00120", "DS00140", "to IMF"),
        ("DS00150", "DS00180", "foreign exchange liabilities"),
        ("DS00190", "DS00240", "PSEs guaranteed debt"),
        ("DS00310", "DS00390", "short-term principal"),
        ("DS00320", "DS00350", "government debt"),
        ("DS00400", "DS00450", "rescheduled or rolled over"),
        ("DS00460", "DS00860", "interest"),
        ("DS00470", "DS00610", "government debt"),
        ("DS00480", "DS00570", "long term"),
        ("DS00580", "DS00610", "short term"),
        ("DS00620", "DS00640", "to IMF"),
        ("DS00650", "DS00680", "foreign exchange liabilities"),
        ("DS00690", "DS00740", "PSEs guaranteed debt"),
        ("DS00750", "DS00770", "PSEs non-guaranteed debt"),
        ("DS00780", "DS00800", "scheduled banks' borrowing"),
        ("DS00820", "DS00840", "private non-guaranteed debt"),
    ],
    "TS_GP_BOP_IIPBPM6_Q": [
        ("P00020", "P00390", "assets"),
        ("P00400", "P00690", "liabilities"),
        ("P00030", "P00110", "direct investment"), ("P00410", "P00490", "direct investment"),
        ("P00040", "P00070", "equity"), ("P00420", "P00450", "equity"),
        ("P00080", "P00110", "debt instruments"), ("P00460", "P00490", "debt instruments"),
        ("P00120", "P00220", "portfolio investment"), ("P00500", "P00600", "portfolio investment"),
        ("P00130", "P00170", "equity"), ("P00510", "P00550", "equity"),
        ("P00180", "P00220", "debt securities"), ("P00560", "P00600", "debt securities"),
        ("P00240", "P00300", "other investment"), ("P00620", "P00680", "other investment"),
        ("P00310", "P00390", "reserve assets"),
        ("P00350", "P00390", "other reserve assets"),
    ],
    "TS_GP_BOP_IIPBPM5_Q": [
        ("P00020", "P00250", "assets"),
        ("P00260", "P00380", "liabilities"),
        ("P00030", "P00050", "direct investment abroad"),
        ("P00270", "P00290", "direct investment in Pakistan"),
        ("P00060", "P00080", "portfolio investment"), ("P00300", "P00320", "portfolio investment"),
        ("P00100", "P00140", "other investment"), ("P00340", "P00380", "other investment"),
        ("P00150", "P00250", "reserve assets"),
        ("P00190", "P00230", "foreign exchange"),
    ],
    "TS_GP_MFS_ASTQLTYB_Q": [
        ("AQ60", "AQ90", "non-performing loans"),
        ("AQ110", "AQ140", "specific provisions"),
    ],
    "TS_GP_BOP_MRECCG_M": [
        ("IMP00230", "IMP00360", "transport group"),
        ("IMP00250", "IMP00280", "completely built units"),
        ("IMP00290", "IMP00320", "completely knocked down"),
        ("IMP00370", "IMP00420", "petroleum group"),
        ("IMP00430", "IMP00480", "textile group"),
        ("IMP00490", "IMP00540", "agricultural and other chemicals group"),
    ],
    # HS-2 tables: a section heading and one of its chapters share a label
    "TS_GP_BOP_MRECCOM_M": [
        ("IMPA01100", "IMPA01100", "HS section XIX"), ("IMPA01110", "IMPA01110", "HS chapter 93"),
        ("IMPA01120", "IMPA01120", "HS section XX"), ("IMPA01150", "IMPA01150", "HS chapter 96"),
    ],
    "TS_GP_BOP_XRECCOM_M": [
        ("EXPA01100", "EXPA01100", "HS section XIX"), ("EXPA01110", "EXPA01110", "HS chapter 93"),
        ("EXPA01120", "EXPA01120", "HS section XX"), ("EXPA01150", "EXPA01150", "HS chapter 96"),
    ],
    # R000050 closes the components block (currency + cash in tills + other deposits + banks'
    # deposits with SBP); R000300 closes the sources block (SBP's net foreign + domestic assets)
    "TS_GP_BAM_RM_Q": [("R000050", "R000050", "sum of components"),
                       ("R000300", "R000300", "from SBP's net assets")],
    "TS_GP_BAM_RM_W": [("R000050", "R000050", "sum of components"),
                       ("R000300", "R000300", "from SBP's net assets")],
}

# SBP labels that are wrong — the value is a different line of SBP's own published table.
# easydata_key -> (SBP's label, the line it is)
LABEL_FIXES: dict[str, tuple[str, str]] = {
    # D-Debt-Liabilities.pdf Sep-26: III. Unfunded Debt 3,399; Saving Schemes 3,322 — CGD00300 is
    # 3,399.4 (the total), CGD00310 3,321.5
    "TS_GP_BAM_CENGOVTD_M.CGD00300": ("Unfunded- Saving Schemes (Net of Prize Bonds)", "Unfunded Debt (total)"),
    # Repatriation_PD.pdf Oct-26, Others: FDI 9.0, FPI 1.2, total 10.3 — PRS1520 is 9.05, PRS1530 1.21
    "TS_GP_FI_REPATSEC_M.PRS1520": ("on FPI by Others", "on FDI by Others"),
    # NetinflowSummary.pdf: Foreign Public Investment (173.4 in Oct-26) = Portfolio Investment (173.4) +
    # nothing else this month; FI00090 is the first line (it adds to FI00020 to make FI00010), FI00100 the second
    "TS_GP_FI_SUMFIPK_M.FI00090": ("Net Foreign Public Portfolio Investment", "Net Foreign Public Investment"),
    # External debt by sector: Banks = short-term STO00240-280 + long-term STO00290-330; SBP's labels
    # for the long-term block repeat "Short-term" (STO00290 reads "Long-term Short-term Banks")
    "TS_GP_ED_EDSEC_Q.STO00290": ("Long-term Short-term Banks", "Long-term Banks"),
    "TS_GP_ED_EDSEC_Q.STO00300": ("Short-term Banks", "Long-term Banks"),
    "TS_GP_ED_EDSEC_Q.STO00310": ("Short-term Banks", "Long-term Banks"),
    "TS_GP_ED_EDSEC_Q.STO00320": ("Short-term Banks", "Long-term Banks"),
    "TS_GP_ED_EDSEC_Q.STO00330": ("Short-term Banks", "Long-term Banks"),
}

# SBP labels that are wrong all through one table: dataset code -> [(SBP's words, the words it prints)]
TABLE_LABEL_FIXES: dict[str, list[tuple[str, str]]] = {
    # Loans to the textile sector: SBP's API itself says "Preparation and spinning of textile Fixed
    # Investments_Synthetic Fixed Investmentbre" (an "FI" spelled out inside words; its raw names read
    # 2027-01-02). Its printed table says "Preparation and spinning of textile fibres" and "Synthetic fibre"
    # (Development_Finance_Institutions13_june_2025.pdf, 9.13). "under Fixed Investment" is the real category.
    "TS_GP_BAM_LTTS_HY": [("textile Fixed Investments", "textile fibres"),
                          ("Synthetic Fixed Investmentbre", "Synthetic fibre")],
}

# Tables whose labels carry footnote numbers glued to the last word ("PSEs non-guaranteed debt1")
FOOTNOTED = {"TS_GP_ED_PKEDLSER_Q"}
_FOOTNOTE = re.compile(r"(?<=[a-z'])[1-9](?=$| —| ·| \()")


def _code_key(code: str) -> tuple[str, int]:
    m = re.match(r"([A-Z&]*?)(\d+)$", code)
    return (m.group(1), int(m.group(2))) if m else (code, -1)


def section_labels(easydata_key: str, leaf: str = "") -> list[str]:
    """Labels of the table sections that contain this series, outermost first. Pure."""
    ds, _, code = easydata_key.partition(".")
    ranges = SECTIONS.get(ds)
    if not ranges or not code:
        return []
    k = _code_key(code)
    hits = [(lo, hi, label) for lo, hi, label in ranges
            if _code_key(lo)[0] == k[0] and _code_key(lo) <= k <= _code_key(hi)]
    hits.sort(key=lambda h: _code_key(h[1])[1] - _code_key(h[0])[1], reverse=True)  # widest first
    # the series' own heading ("Long term (> 1 year )", "PSEs non-guaranteed debt1") isn't repeated
    own = _FOOTNOTE.sub("", re.split(r" (?:—|·) ", leaf)[0]).strip().lower()
    out: list[str] = []
    for _, _, label in hits:
        if not own.startswith(label.lower()) and label not in out:
            out.append(label)
    return out


def section_qualifier(easydata_key: str, leaf: str = "") -> str:
    return ", ".join(section_labels(easydata_key, leaf))


def fix_label(easydata_key: str, dataset_code: str | None, name: str) -> str:
    """The series name with SBP's wrong label and footnote numbers corrected. Pure."""
    fix = LABEL_FIXES.get(easydata_key)
    if fix and fix[0] in name:
        name = name.replace(fix[0], fix[1], 1)
    for wrong, right in TABLE_LABEL_FIXES.get(dataset_code or "", ()):
        name = name.replace(wrong, right)
    if dataset_code in FOOTNOTED:
        name = _FOOTNOTE.sub("", name)
    return name
