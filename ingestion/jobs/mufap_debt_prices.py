"""mufap_debt_prices - daily per-instrument prices for government debt securities.

Sourced from the same tab-46 file list as the yield curves. Three eras of layout
exist, so files are dispatched by CONTENT rather than filename (MUFAP shipped
sukuk data under PKRV-titled files at times):

  1. PKFRV<DDMMYYYY>.csv - floating-rate PIBs
         Bond Code,Price,Net Change
         PIBFR10YQ2030-10-22,98.71,-0.02
     Until mid-2025, and now and then since (40 days in 2026), MUFAP puts up the brokers' own table instead:
         ,Issue Date,Maturity date,Coupon Frequency,AHL,C&M,...,,FMA
         PIB-FRB-12,22-Oct-20,22-Oct-30,Quarterly,99.07,98.42,...,,98.77
     and on some days of 2022-2024 a sheet that names the bond by its maturity only:
         User,Coupon Frequency,BMA,...,Fma
         GOPFB-31-05-2028,Half-Yearly,99.25,...,99.24
     Tenor, coupon and maturity make the current code, so a bond keeps one name: PIB-FRB-12 = PIBFR10YQ2030-10-22.

  2. Current PKISRV layout - GoP Ijara Sukuk in the left-hand columns
         FMA Code,SBP Code,Price,Change
         GOPIS-27-06-10-2026,GIS (FRR) -08,99.58,0.00
     (the right-hand columns carry the PKISRV curve, owned by mufap_pkrv)

  3. Legacy sukuk layouts
         A) broker-quote matrix   Name,,,AHL,C&M,...,Average
                                  GOPISV-30-04-2025,,,100.95,...,100.79
            also written GOPIS 30-04-2025, GOPIS-20-30-04-2025 and GOPIS-VRR-29-07-2025
         B) Reuters revaluation   SECURITY,MATURITY,AHL,ALFA,...,AVG. RATE
                                  GOPIS-VRR,9-Oct-24, 100.10 ,..., 100.18
     Both quote several brokers plus a consensus average in the LAST column;
     that average is the price we store.

All three sukuk schemes encode the same two facts - rate type and maturity - so
they normalise to a single canonical code:

    GOPIS-<VRR|FRR>-<YYYY-MM-DD maturity>

with rate_type and maturity_date stored as first-class columns. That keeps one
instrument identity across eras instead of three aliases for the same security.
"""
from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app import db
from ingestion.framework import FetchedFile
from ingestion.jobs.mufap_pkrv import daily_files, file_text
from ingestion.listed_files import WINDOW_DAYS, ListedFile, ListedFilesJob

LIST_URL = "https://www.mufap.com.pk/WebRegulations/GetSecpFileById"
TAB_ID = 46
INCREMENTAL_FILES = 5  # of each kind, read on every run; older days only when we don't hold them (listed_files)

# Title prefixes to walk. PKRV is included because some legacy sukuk pricing was
# published under PKRV-titled files; pure curve files are skipped by the
# content dispatcher.
_SOURCES = ["PKFRV", "PKISRV", "PKRV"]
_PRICED_IN = {"pib_floating": "PKFRV", "gis_sukuk": "PKISRV"}

_MATURITY_FORMATS = ("%d-%b-%y", "%d-%b-%Y", "%d/%m/%Y", "%Y-%m-%d")
# Current scheme: GOPIS-<issue no>-<dd-mm-yyyy maturity>
_MODERN_CODE_RE = re.compile(r"^GOPIS-(\d+)-(\d{1,2})-(\d{1,2})-(\d{4})$", re.I)
# Legacy A: GOPISV-/GOPISF-<dd-mm-yyyy>, or the type as VRR/FRR, an issue number or nothing
_LEGACY_CODE_RE = re.compile(r"^GOPIS(?:([VF])|[-\s]+([VF])RR|-\d{1,2}(?=-))?[-\s]*(\d{1,2})[-/](\d{1,2})[-/](\d{4})$",
                             re.I)
# The three sukuk (all variable rate) whose old names don't say the type
_UNTYPED = {date(2025, 4, 30): "VRR", date(2025, 5, 29): "VRR", date(2025, 6, 24): "VRR"}
# Two fixed-rate sukuk (SBP's GIS (FRR) - 14 and - 31) that MUFAP's files of 21, 22 and 25 Sep 2023 call GOPISV
_FIXED_RATE = {date(2027, 11, 16), date(2028, 9, 20)}
# Floating-rate PIBs in the brokers' table and in the sheet named by maturity
_PIB_NO_RE = re.compile(r"^PIB-?FRB-?\d+$", re.I)
_GOPFB_RE = re.compile(r"^GOPFB-?(.*)$", re.I)
# The sheet by maturity doesn't say the tenor; the brokers' tables do (issue date beside maturity).
_TENOR = {(date.fromisoformat(day), kind[0]): int(kind[1:]) for kind, days in {
    "Q2": "2022-11-05 2023-08-26 2023-12-30 2024-09-08 2025-02-09 2025-04-06 2025-09-21",
    "Q3": "2023-10-22 2024-10-07 2025-04-07 2025-09-08 2026-02-09 2026-09-21 2026-10-19",
    "Q5": "2025-10-22",
    "Q10": "2030-10-22",
    "S3": "2023-06-18 2023-12-31",
    "S5": "2025-06-18 2026-05-06 2027-11-17 2028-04-06 2028-08-10 2028-09-21 2028-10-19 2028-12-14 2029-02-07",
    "S10": "2028-05-31 2028-06-28 2028-08-09 2029-02-21 2029-03-21 2029-04-18 2029-05-30 2029-06-27 2029-07-25 "
           "2029-08-22 2030-06-18 2031-11-04 2033-12-14 2034-02-07 2034-04-18",
}.items() for day in days.split()}
# One bond, two names at MUFAP: the coupon letter (MUFAP's own later code is kept) and a maturity a day off
_SAME_BOND = {"PIBFR10YQ2033-12-14": "PIBFR10YS2033-12-14", "PIBFR3YS2027-02-07": "PIBFR3YQ2027-02-07"}
_SAME_DAY = {date(2023, 6, 19): date(2023, 6, 18)}
_CONSENSUS = {"fma", "fmap", "average", "avg", "avg.", "avgrate", "avg.rate", "price"}
# Legacy B: a bare GOPIS-VRR / GOPIS-FRR with maturity in the next column
_REUTERS_SEC_RE = re.compile(r"^GOPIS[-\s]*(VRR|FRR)$", re.I)
_RATE_TYPE_RE = re.compile(r"\b(VRR|FRR)\b", re.I)


@dataclass
class PriceRow:
    code: str
    security_type: str
    sbp_code: str | None
    price: float | None
    net_change: float | None
    rate_type: str | None = None       # sukuk: 'VRR' | 'FRR'
    maturity_date: date | None = None


def _num(text) -> float | None:
    if text is None:
        return None
    t = str(text).strip().replace(",", "")
    if not t or t in {"-", "--", "N/A"}:
        return None
    try:
        return float(t.split()[-1])  # "0 99.98": the cell before ran into this one (2023-08-15)
    except ValueError:
        return None


def _parse_maturity(text: str) -> date | None:
    """A maturity, or an issue date. One before 1950 is a century out: the files of 24 May and 30 November 2022
    print the bonds of 2030 and 2031 as 1930 and 1931."""
    t = (text or "").strip()
    for fmt in _MATURITY_FORMATS:
        try:
            d = datetime.strptime(t, fmt).date()
        except ValueError:
            continue
        return d.replace(year=d.year + 100) if d.year < 1950 else d
    return None


def _day(cell: str) -> date | None:
    """A date cell of the brokers' tables; some files hold Excel serials (43251 = 2018-05-31), and the ones
    from 2030 a century too early (11631 = 1931-11-04, which is 2031-11-04)."""
    t = re.sub(r"\s+", "", cell or "")
    if re.fullmatch(r"[1-6]\d{4}", t):
        return date(1899, 12, 30) + timedelta(days=int(t) + (36525 if int(t) < 30000 else 0))
    return _parse_maturity(t)


def _consensus_col(rows: list[list[str]]) -> int | None:
    """Index of the average column: the last header cell that names it."""
    for row in rows:
        hits = [i for i, c in enumerate(row) if re.sub(r"\s+", "", c or "").lower() in _CONSENSUS]
        if hits:
            return hits[-1]
    return None


def _canonical(rate_type: str, maturity: date) -> str:
    return f"GOPIS-{rate_type.upper()}-{maturity:%Y-%m-%d}"


def _last_number(cells: list) -> float | None:
    """The consensus average sits in the last populated numeric column."""
    for cell in reversed(cells):
        v = _num(cell)
        if v is not None:
            return v
    return None


def _rows(text: str) -> list[list[str]]:
    return [r for r in csv.reader(io.StringIO(text)) if any((c or "").strip() for c in r)]


PRICE_MIN, PRICE_MAX = 50.0, 150.0


# ---- floating-rate PIBs ------------------------------------------------------

def parse_pkfrv_csv(text: str) -> list[PriceRow]:
    """Floating-rate PIB prices: Bond Code, Price, Net Change. Pure."""
    out: list[PriceRow] = []
    for row in _rows(text):
        code = (row[0] or "").strip()
        if not code or not re.match(r"^PIB", code, re.I):
            continue
        price = _num(row[1]) if len(row) > 1 else None
        # Prices are per 100 of face value. 11 files (2023-08..2024-07) carried an extra
        # column and put Excel date serials (43251 = 2018-05-31) where the price sits.
        if price is None or not (PRICE_MIN <= price <= PRICE_MAX):
            continue
        out.append(PriceRow(code=_SAME_BOND.get(code, code), security_type="pib_floating", sbp_code=None,
                            price=price,
                            net_change=_num(row[2]) if len(row) > 2 else None))
    if not out:
        raise ValueError("no PIB floating-rate rows parsed from PKFRV CSV")
    return out


def _coupon(cells: list[str]) -> str | None:
    """S (half-yearly, semi-annual) or Q (quarterly, also as QRTLY), as in the current codes."""
    for c in cells:
        if c[:1].lower() in ("h", "s", "q"):
            return "Q" if c[0].lower() == "q" else "S"
    return None


def parse_pib_brokers(text: str) -> list[PriceRow]:
    """Floating-rate PIBs in the brokers' tables, one quote per broker and the average we store. Pure."""
    rows = _rows(text)
    col = _consensus_col(rows)
    if col is None and any("maturity" in (c or "").lower() for c in rows[0]):
        raise ValueError("the broker table has no average column")  # 2023-07-14
    out: list[PriceRow] = []
    for row in rows:
        cells = [re.sub(r"\s+", "", c or "") for c in row]
        at = next((i for i, c in enumerate(cells[:3]) if c), 0)
        days = [d for d in map(_day, cells[at + 1:at + 6]) if d]
        coupon = _coupon(cells[at + 1:])
        named = _GOPFB_RE.match(cells[at])
        if _PIB_NO_RE.match(cells[at]) and len(days) == 2:
            maturity, tenor = days[1], round((days[1] - days[0]).days / 365.25)
        elif named:
            dmy = re.fullmatch(r"(\d{1,2})-(\d{1,2})-(\d{4})", named[1])
            maturity = _day(f"{dmy[3]}-{int(dmy[2]):02d}-{int(dmy[1]):02d}") if dmy else (days or [None])[0]
            maturity = _SAME_DAY.get(maturity, maturity)
            tenor = _TENOR.get((maturity, coupon))
        else:
            continue
        price = _last_number(cells[at + 1:]) if col is None else _num(cells[col]) if col < len(cells) else None
        if not maturity or not tenor or not coupon or price is None or not (PRICE_MIN <= price <= PRICE_MAX):
            continue
        code = f"PIBFR{tenor}Y{coupon}{maturity:%Y-%m-%d}"
        out.append(PriceRow(code=_SAME_BOND.get(code, code), security_type="pib_floating", sbp_code=None,
                            price=price, net_change=None))
    seen = Counter(r.code for r in out)  # two bonds with one maturity can't be told apart by maturity alone
    out = [r for r in out if seen[r.code] == 1]
    if not out:
        raise ValueError("no floating-rate PIB rows parsed from a broker table")
    return out


# ---- GoP Ijara Sukuk (three schemes, one canonical output) -------------------

def parse_pkisrv_instruments_csv(text: str) -> list[PriceRow]:
    """Current PKISRV layout. Strict on purpose: it requires the issue-numbered
    code AND an SBP code naming the rate type. Being permissive here previously
    swallowed the legacy layouts and stored broker quotes (and Excel date
    serials) in the sbp_code field. Pure."""
    out: list[PriceRow] = []
    for row in _rows(text):
        if len(row) < 3:
            continue
        m = _MODERN_CODE_RE.match((row[0] or "").strip())
        if not m:
            continue
        sbp = (row[1] or "").strip()
        rt = _RATE_TYPE_RE.search(sbp)
        if not rt:
            continue  # not this layout - let the legacy parsers try
        _seq, dd, mm, yyyy = m.groups()
        maturity = _parse_maturity(f"{yyyy}-{int(mm):02d}-{int(dd):02d}")
        price = _num(row[2])
        if maturity is None or price is None or price <= 0:
            continue
        rate_type = rt.group(1).upper()
        out.append(PriceRow(code=_canonical(rate_type, maturity),
                            security_type="gis_sukuk", sbp_code=sbp or None,
                            price=price,
                            net_change=_num(row[3]) if len(row) > 3 else None,
                            rate_type=rate_type, maturity_date=maturity))
    if not out:
        raise ValueError("no sukuk rows parsed from PKISRV CSV")
    return out


def parse_legacy_broker_quotes(text: str) -> list[PriceRow]:
    """Legacy A - broker-quote matrix keyed by GOPISV/GOPISF-<dd-mm-yyyy>. Pure."""
    out: list[PriceRow] = []
    rows = _rows(text)
    col = _consensus_col(rows)
    for row in rows:
        if row[0].strip().upper() == "GOPIS" and len(row) > 2 and _day(row[1]):  # the name split over two cells
            row = [f"GOPIS {_day(row[1]):%d-%m-%Y}", *row[2:]]
        m = _LEGACY_CODE_RE.match((row[0] or "").strip())
        if not m:
            continue
        short, long, dd, mm, yyyy = m.groups()
        maturity = _parse_maturity(f"{yyyy}-{int(mm):02d}-{int(dd):02d}")
        if maturity is None:
            continue
        rate_type = f"{(short or long).upper()}RR" if short or long else _UNTYPED.get(maturity)
        if maturity in _FIXED_RATE:
            rate_type = "FRR"
        price = _last_number(row[1:]) if col is None else _num(row[col]) if col < len(row) else None
        if price is None or price <= 0 or rate_type is None:
            continue
        out.append(PriceRow(code=_canonical(rate_type, maturity),
                            security_type="gis_sukuk", sbp_code=f"GIS ({rate_type})",
                            price=price, net_change=None,
                            rate_type=rate_type, maturity_date=maturity))
    if not out:
        raise ValueError("no legacy broker-quote rows parsed")
    return out


def parse_legacy_reuters(text: str) -> list[PriceRow]:
    """Legacy B - Reuters revaluation export (SECURITY + MATURITY columns). Pure."""
    out: list[PriceRow] = []
    for row in _rows(text):
        if len(row) < 3:
            continue
        m = _REUTERS_SEC_RE.match((row[0] or "").strip())
        if not m:
            continue
        maturity = _parse_maturity(row[1])
        if maturity is None:
            continue
        price = _last_number(row[2:])
        if price is None or price <= 0:
            continue
        rate_type = m.group(1).upper()
        out.append(PriceRow(code=_canonical(rate_type, maturity),
                            security_type="gis_sukuk", sbp_code=f"GIS ({rate_type})",
                            price=price, net_change=None,
                            rate_type=rate_type, maturity_date=maturity))
    if not out:
        raise ValueError("no legacy Reuters revaluation rows parsed")
    return out


def parse_debt_csv(text: str) -> list[PriceRow]:
    """Dispatch by content, not filename. Returns [] for pure yield-curve files
    (owned by mufap_pkrv) so they are skipped quietly rather than counted as
    failures."""
    head = text[:4000].lower()
    if re.search(r"^\s*tenor\s*,\s*mid rate", text, re.I | re.M) and "gopis" not in head:
        return []

    ordered = []
    if re.search(r"^\s*bond code", text, re.I | re.M) or "pibfr" in head:
        ordered.append(parse_pkfrv_csv)
    if re.search(r"pi\s*b-?\s*frb|gopfb", head):
        ordered.append(parse_pib_brokers)
    if "avg. rate" in head or "revaluation" in head:
        ordered.append(parse_legacy_reuters)
    if re.search(r"gopis[vf]-\d|fixing", head):
        ordered.append(parse_legacy_broker_quotes)
    # Strict current-layout parser, then the remaining fallbacks.
    ordered += [parse_pkisrv_instruments_csv, parse_legacy_reuters,
                parse_legacy_broker_quotes, parse_pkfrv_csv]

    tried = set()
    for fn in ordered:
        if fn in tried:
            continue
        tried.add(fn)
        try:
            rows = fn(text)
        except ValueError:
            continue
        # On eight days of June 2024 a second sukuk stands under the name of the one above it: the first row is the
        # bond's own (its price follows from the day before).
        return list({r.code: r for r in reversed(rows)}.values())[::-1]
    return []


class MufapDebtPricesJob(ListedFilesJob):
    name = "mufap_debt_prices"
    source = "MUFAP"

    def _post_json(self, url: str, body: dict) -> str:
        from ingestion import http_client

        return http_client.post(url, json=body, timeout=45).text

    def fetch(self, backfill: bool = False) -> list[FetchedFile]:
        items = json.loads(self._post_json(LIST_URL, {"fk_HeaderSubMenuTabId": TAB_ID}))["data"]
        files = [ListedFile(prefix, d, url, f"{prefix}{d:%d%m%Y}.csv")
                 for prefix in _SOURCES for d, url in daily_files(items, prefix)]
        return self.fetch_listed(files, INCREMENTAL_FILES, backfill)

    def held_days(self, since: date) -> set[tuple[str, date]]:
        held = {(_PRICED_IN[r["security_type"]], r["obs_date"]) for r in db.query(
            "SELECT DISTINCT s.security_type, p.obs_date FROM security_prices p JOIN securities s USING (code) "
            "WHERE p.obs_date >= %(since)s AND s.security_type = ANY(%(types)s)",
            {"since": since, "types": list(_PRICED_IN)})}
        # a PKRV file is the curve, which mufap_pkrv reads: a day of it without prices is no gap
        return held | {("PKRV", since + timedelta(days=n)) for n in range(WINDOW_DAYS + 1)}

    def parse(self, f: FetchedFile):
        """Returns (obs_date, PriceRow) pairs - this job writes dedicated
        securities tables, so it overrides validate/upsert below."""
        return [(f.when, r) for r in parse_debt_csv(file_text(f.content))]

    def validate(self, records):
        # Dedicated securities tables - the generic catalog gates do not apply.
        return [(r, False) for r in records]

    def upsert(self, validated) -> int:
        pairs = [r for r, _ in validated]
        if not pairs:
            return 0
        # executemany sends the rows in batches: one round trip each over the runner's tunnel took up to 168 of the
        # 300 seconds the job has, before it also caught up on older days
        with db.connection() as conn, conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO securities (code, security_type, sbp_code,
                                        rate_type, maturity_date,
                                        first_seen, last_seen, updated_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s, now())
                ON CONFLICT (code) DO UPDATE SET
                    security_type=EXCLUDED.security_type,
                    sbp_code=COALESCE(EXCLUDED.sbp_code, securities.sbp_code),
                    rate_type=COALESCE(EXCLUDED.rate_type, securities.rate_type),
                    maturity_date=COALESCE(EXCLUDED.maturity_date,
                                           securities.maturity_date),
                    first_seen=LEAST(securities.first_seen, EXCLUDED.first_seen),
                    last_seen=GREATEST(securities.last_seen, EXCLUDED.last_seen),
                    updated_at=now()
                WHERE (securities.security_type, securities.sbp_code, securities.rate_type,
                       securities.maturity_date, securities.first_seen, securities.last_seen)
                      IS DISTINCT FROM (EXCLUDED.security_type, COALESCE(EXCLUDED.sbp_code, securities.sbp_code),
                                        COALESCE(EXCLUDED.rate_type, securities.rate_type),
                                        COALESCE(EXCLUDED.maturity_date, securities.maturity_date),
                                        LEAST(securities.first_seen, EXCLUDED.first_seen),
                                        GREATEST(securities.last_seen, EXCLUDED.last_seen))
                """,
                [(r.code, r.security_type, r.sbp_code, r.rate_type, r.maturity_date, obs_date, obs_date)
                 for obs_date, r in pairs])
            cur.executemany(
                """
                INSERT INTO security_prices (code, obs_date, price, net_change, revised_at)
                VALUES (%s,%s,%s,%s, now())
                ON CONFLICT (code, obs_date) DO UPDATE SET
                    price=EXCLUDED.price, net_change=EXCLUDED.net_change,
                    revised_at=now()
                WHERE (security_prices.price, security_prices.net_change)
                      IS DISTINCT FROM (EXCLUDED.price, EXCLUDED.net_change)
                """,
                [(r.code, obs_date, r.price, r.net_change) for obs_date, r in pairs])
        return len(pairs)
