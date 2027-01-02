"""Loader for the EasyData series mapping (ingestion/easydata_series.json)."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from functools import lru_cache

_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "easydata_series.json")

# SBP's own descriptions sometimes point at a file on its site ("For details on the questions; please refer to
# https://…pdf", "The details of country wise revisions are available at: http://…pdf"). The catalog says what
# a series is; links to the publisher's files are not public copy (docs/decisions.md, 2026-11-13).
_LINK_SENTENCE = re.compile(r"\s*(?:For details on the questions;? please refer to|The details of country[- ]wise "
                            r"revisions are available at:?)\s*\S+", re.I)
_URL = re.compile(r"\s*(?:https?://|www\.)\S+")
_REMITTER = re.compile(r"\.?\s+Data is based on original country of remitter from July; ?2019\.?")


def public_description(text: str) -> str:
    """SBP's series description without links to its files. Pure."""
    text = _REMITTER.sub(". From July 2019, by the remitter's original country.", text or "")
    text = _URL.sub("", _LINK_SENTENCE.sub("", text))
    return re.sub(r"\s{2,}", " ", text).strip()


@dataclass(frozen=True)
class EasyDataSeries:
    easydata_key: str
    id: str
    module: str
    name: str
    description: str
    unit: str
    frequency: str
    source: str
    tier: str
    min_value: float | None
    max_value: float | None
    max_step: float | None
    backfill_start: str
    easydata_dataset_code: str | None = None
    easydata_last_refresh: str | None = None
    # Older-vintage series whose history the 2026-08-19 vintage merge copied into a continuous
    # series (e.g. federal tax revenue FY2011-14 into the FY2011 → series) and then deleted: still
    # listed here because SBP still serves them — dq_audit re-reads them to confirm the merged
    # points — but never catalogued or pulled again (they would be duplicates of the merged series).
    merged_into: str | None = None


def load_series(include_merged: bool = False) -> list[EasyDataSeries]:
    """Configured series, without the merged older-vintage members unless `include_merged`."""
    return list(_load(_CONFIG_PATH, include_merged))


@lru_cache(maxsize=2)
def _load(path: str, include_merged: bool) -> tuple[EasyDataSeries, ...]:
    """Read once per process: the sync maps every payload through this, and the file is 15 MB."""
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    out: list[EasyDataSeries] = []
    for s in cfg["series"]:
        if s.get("merged_into") and not include_merged:
            continue
        out.append(
            EasyDataSeries(
                easydata_key=s["easydata_key"],
                id=s["id"],
                module=s["module"],
                name=s["name"],
                description=public_description(s.get("description", "")),
                unit=s.get("unit", ""),
                frequency=s["frequency"],
                source=s.get("source", "SBP"),
                tier=s.get("tier", "basic"),
                min_value=s.get("min_value"),
                max_value=s.get("max_value"),
                max_step=s.get("max_step"),
                backfill_start=s.get("backfill_start", "2000-01-01"),
                easydata_dataset_code=s.get("easydata_dataset_code"),
                easydata_last_refresh=s.get("easydata_last_refresh"),
                merged_into=s.get("merged_into"),
            )
        )
    return tuple(out)


def merged_members() -> dict[str, list[EasyDataSeries]]:
    """{merged series id: the older-vintage members whose history it holds}."""
    out: dict[str, list[EasyDataSeries]] = {}
    for s in load_series(include_merged=True):
        if s.merged_into:
            out.setdefault(s.merged_into, []).append(s)
    return out


def by_easydata_key() -> dict[str, EasyDataSeries]:
    return {s.easydata_key: s for s in load_series()}
