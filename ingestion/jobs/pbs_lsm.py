"""pbs_lsm - PBS Large Scale Manufacturing output (Quantum Index, QIM), monthly.

Source: the "Download QIM Series" workbook linked on PBS's industry page and on every monthly
QIM release. Until the May-2026 release it sat at one fixed URL,
    https://www.pbs.gov.pk/wp-content/uploads/2020/07/Trend-sheet.xlsx
but from June 2026 PBS uploads each month's copy under a new name
(`QIM-Series-Base-Year-2015-16-11.xlsx` for August 2026) and the fixed file stopped at May
2026 — the job read it for three months and stored nothing new. So the job now follows the
link: the industry page's QIM-Series/Trend-sheet workbook, else the newest such upload in
PBS's WordPress media library (`/wp-json/wp/v2/media`), else the old fixed URL.
It is the full monthly history in one sheet:

    Months            QIM      Monthly %Change      Cummulative
                               MoM        YoY       QIM        %Change
    2016-07-15 ...    91.71    -4.64      0.83      91.71      0.83

The date cell is the release/reference date; we key each observation to the
month end of its year+month. We store the QIM index and its MoM / YoY changes
as generic series (cumulative columns are fiscal-YtD and derivable, so skipped).

The page link and the media library can disagree for a while after a release (on 20 Nov 2026 a
run read October's workbook again and flipped two months back: fake revisions), so when they name
different files the job reads both and keeps the one with the newest month.

Every workbook is also a vintage: PBS restates the last year or so of months with each release.
After a successful run the job adds the workbook to `vintage_source_files` (`pbs_qim.json`, source
`pbs_qim`) as an issue dated by its upload, holding only the prints that are new or changed, and
the VPS's `vintages_refresh` rebuilds first prints and revisions from it.
`scripts/vintages_lsm.py` built the source from every release in the media library: six PDFs
(Nov 2023 → May 2025, two decimals) and every workbook (Jul 2025 →).
"""
from __future__ import annotations

import calendar
import io
import json
import logging
import re
from datetime import date, datetime

from ingestion.framework import FetchedFile, IngestionJob, Record, canonicalize_id

log = logging.getLogger(__name__)

QIM_URL = "https://www.pbs.gov.pk/wp-content/uploads/2020/07/Trend-sheet.xlsx"
INDUSTRY_PAGE = "https://www.pbs.gov.pk/industry-2/"
MEDIA_API = ("https://www.pbs.gov.pk/wp-json/wp/v2/media?search={q}&per_page=100"
             "&orderby=date&order=desc&_fields=date,source_url")
MEDIA_SEARCHES = ("QIM-Series", "Trend-sheet")
_QIM_FILE = re.compile(r"(?:QIM[-_ ]?Series|Trend[-_ ]?sheet)[^\"'/<>]*\.xlsx$", re.I)
_QIM_LINK = re.compile(r"""href=["']([^"']+?/(?:QIM[-_ ]?Series|Trend[-_ ]?sheet)[^"'/<>]*\.xlsx)["']""", re.I)

# Column index -> series id (0-based within the sheet row).
_COLUMNS = {1: "lsm.qim", 2: "lsm.qim.mom", 3: "lsm.qim.yoy"}
ALL_SERIES = list(_COLUMNS.values())

VINTAGE_SOURCE = "pbs_qim"         # observation_revisions.source
VINTAGE_FILE = "pbs_qim.json"      # its row in vintage_source_files
_DP = 4                            # decimals kept (parse_qim_xlsx rounds to 4)


def _month_end(d: datetime) -> date:
    return date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])


def _num(v) -> float | None:
    if v is None:
        return None
    try:
        return round(float(v), _DP)
    except (TypeError, ValueError):
        return None


def parse_qim_xlsx(content: bytes) -> list[Record]:
    """Parse the QIM trend-sheet workbook into records. Pure - no DB/network."""
    import openpyxl

    ws = openpyxl.load_workbook(io.BytesIO(content), data_only=True).active
    records: list[Record] = []
    seen: set[tuple[str, date]] = set()

    for row in ws.iter_rows(values_only=True):
        if not row or not isinstance(row[0], datetime):
            continue
        obs_date = _month_end(row[0])
        for col, sid in _COLUMNS.items():
            if col >= len(row):
                continue
            val = _num(row[col])
            if val is None:
                continue
            key = (sid, obs_date)
            if key in seen:
                continue
            seen.add(key)
            records.append(Record(sid, obs_date, val, {}))

    if not records:
        raise ValueError("no QIM rows parsed from trend sheet")
    return records


def newest_month(records: list[Record]) -> date:
    return max(r.obs_date for r in records)


def qim_link(page_html: str) -> str | None:
    """PBS page HTML → the absolute URL of the QIM-Series / Trend-sheet workbook it links. Pure."""
    m = _QIM_LINK.search(page_html)
    if not m:
        return None
    url = m.group(1)
    return url if url.startswith("http") else "https://www.pbs.gov.pk/" + url.lstrip("/")


def qim_uploads(media_json: str) -> list[tuple[date, str]]:
    """PBS WordPress media-library JSON → [(upload date, url)] of the QIM-Series / Trend-sheet
    .xlsx uploads, oldest first. Pure."""
    try:
        items = json.loads(media_json)
    except ValueError:
        return []
    out = []
    for x in items if isinstance(items, list) else []:
        url = (x.get("source_url") or "") if isinstance(x, dict) else ""
        if not _QIM_FILE.search(url.rsplit("/", 1)[-1]):
            continue
        try:
            out.append((datetime.fromisoformat((x.get("date") or "")[:19]), url))
        except ValueError:
            continue
    return [(d.date(), u) for d, u in sorted(out)]


def newest_qim_upload(media_json: str) -> str | None:
    """PBS WordPress media-library JSON → the newest QIM-Series / Trend-sheet .xlsx upload. Pure."""
    files = qim_uploads(media_json)
    return files[-1][1] if files else None


# ---- vintages ---------------------------------------------------------------------------

def _latest_prints(issues: list[dict]) -> dict[tuple[str, str], tuple[float, int]]:
    """{(series id, period): (its latest print, decimals printed)} over vintages_core issues with
    pinned rows. Pure."""
    last: dict[tuple[str, str], tuple[float, int]] = {}
    for iss in sorted(issues, key=lambda i: (i["published"], i["issue"])):
        for row in iss["rows"]:
            for d, (v, dp) in row["values"].items():
                last[(row["series_id"], d)] = (v, dp)
    return last


def vintage_issue(issue: str, published: date, records: list[Record], previous: list[dict],
                  dp: int = _DP) -> dict | None:
    """One release as a vintages_core issue (pinned rows, source pbs_qim) holding only the prints
    that are new or differ from that point's latest print in `previous`. `dp`: decimals the release
    prints (workbooks 4, the older PDF releases 2). A print with more decimals than the last one is
    kept even when it agrees at the coarser precision: it is the figure later prints compare with
    (vintages_core reads the pair as one print, not a revision). None when there are none (a
    workbook read again), or when the release ends before the newest month already kept: a stale
    copy must not read as a revision back. Pure."""
    last = _latest_prints(previous)
    if last and records and newest_month(records).isoformat() < max(d for _sid, d in last):
        return None
    rows: dict[str, dict] = {}
    for r in records:
        sid, d = canonicalize_id(r.series_id), r.obs_date.isoformat()
        v = round(float(r.value), dp)
        if (sid, d) in last:
            lv, ldp = last[(sid, d)]
            if dp <= ldp and abs(lv - v) <= 0.5 * 10 ** -dp * (1 + 1e-9):
                continue
        row = rows.setdefault(sid, {"label": sid, "series_id": sid, "dims": {}, "scale": 1.0, "values": {}})
        row["values"][d] = [v, dp]
    if not rows:
        return None
    # supersedes_live: every workbook the job reads lands here, so a live revision on these points
    # repeats one of these prints (dated by the upload) — vintages_core drops the live copy
    return {"issue": issue, "published": published.isoformat(), "source": VINTAGE_SOURCE, "freq": "monthly",
            "supersedes_live": True, "rows": [rows[k] for k in sorted(rows)]}


def vintage_issues(releases: list[tuple]) -> list[dict]:
    """[(file name, upload date, records[, decimals printed])] → the pbs_qim source: one issue per
    release that printed something new, oldest upload first. Decimals default to the workbooks' 4
    (scripts/vintages_lsm.py passes 2 for the PDF releases). Pure."""
    issues: list[dict] = []
    for name, published, records, *dp in sorted(releases, key=lambda w: (w[1], w[0])):
        iss = vintage_issue(f"{published.isoformat()}_{name}", published, records, issues, *dp)
        if iss:
            issues.append(iss)
    return issues


class PbsLsmJob(IngestionJob):
    name = "pbs_lsm"
    source = "PBS"

    def uploads(self) -> list[tuple[date, str]]:
        """Every QIM workbook in PBS's media library, [(upload date, url)] oldest first."""
        out: dict[str, date] = {}
        for q in MEDIA_SEARCHES:
            try:
                for d, u in qim_uploads(self.http_get(MEDIA_API.format(q=q)).decode("utf-8", "replace")):
                    out[u] = d
            except Exception:  # noqa: BLE001 — the page link (or the fixed URL) still works
                continue
        return sorted((d, u) for u, d in out.items())

    def _current(self) -> tuple[str, date | None, bytes]:
        """(url, upload date, content) of the workbook with the newest month among the one the
        industry page links and the newest media-library upload; the old fixed URL as a last resort."""
        uploads = self.uploads()
        uploaded = {u: d for d, u in uploads}
        candidates: list[str] = []
        try:
            link = qim_link(self.http_get(INDUSTRY_PAGE).decode("utf-8", "replace"))
            if link:
                candidates.append(link)
        except Exception:  # noqa: BLE001 — fall through to the media library
            pass
        if uploads and uploads[-1][1] not in candidates:
            candidates.append(uploads[-1][1])
        best: tuple | None = None
        for url in candidates or [QIM_URL]:
            try:
                content = self.http_get(url)
                month = newest_month(parse_qim_xlsx(content))
            except Exception:  # noqa: BLE001 — an unreadable candidate loses to the other
                continue
            key = (month, uploaded.get(url) or date.min)
            if best is None or key > best[0]:
                best = (key, url, content)
        if best is None:
            raise RuntimeError(f"no readable QIM workbook among {candidates or [QIM_URL]}")
        return best[1], uploaded.get(best[1]), best[2]

    def fetch(self, backfill: bool = False) -> list[FetchedFile]:
        # One workbook holds the full history; incremental == backfill (upserts
        # keep it idempotent).
        url, uploaded, content = self._current()
        self._workbook = (url.rsplit("/", 1)[-1], uploaded or date.today(), content)
        return [FetchedFile(filename="qim_trend.xlsx", content=content,
                            when=date.today())]

    def parse(self, f: FetchedFile) -> list[Record]:
        return parse_qim_xlsx(f.content)

    def run(self, backfill: bool = False) -> dict:
        result = super().run(backfill=backfill)
        if result.get("status") in ("success", "partial") and getattr(self, "_workbook", None):
            try:
                self._add_vintage()
            except Exception as exc:  # noqa: BLE001 — the data is stored; the vintage waits a run
                log.warning("pbs_lsm: vintage source not updated: %s", exc)
        return result

    def _add_vintage(self) -> None:
        from app import db

        row = db.query_one("SELECT payload FROM vintage_source_files WHERE name = %s", (VINTAGE_FILE,))
        if not row:
            return  # not loaded yet: scripts/vintages_lsm.py builds it
        name, published, content = self._workbook
        issues = row["payload"]
        iss = vintage_issue(f"{published.isoformat()}_{name}", published, parse_qim_xlsx(content), issues)
        if iss is None:
            return
        db.execute("UPDATE vintage_source_files SET payload = %s::jsonb, updated_at = now() WHERE name = %s",
                   (json.dumps([*issues, iss]), VINTAGE_FILE))
        log.info("pbs_lsm: vintage issue %s added (%d prints)", iss["issue"],
                 sum(len(r["values"]) for r in iss["rows"]))
