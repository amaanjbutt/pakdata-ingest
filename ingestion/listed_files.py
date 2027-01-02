"""Files a publisher lists day by day: which of them one run reads (MUFAP's curves, prices, valuations, trades).

A run reads the newest few, stored or not (MUFAP puts corrected ones up), then asks for the listed days of the last
WINDOW_DAYS we don't hold, oldest first. Reading only the newest 5 or 6, as the jobs did until January 2027, left a
hole for good after an outage of more than a week, or after a week of files in a layout we couldn't read yet.

An older file that can't be read never fails the run or makes it `partial`: it is asked for again on every run, and
once it has been within reach for UNREAD_DAYS the run leaves a notice, which the VPS emails (ingestion/external_runs.py).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from app import db
from ingestion import http_client
from ingestion.framework import FetchedFile, IngestionJob

log = logging.getLogger("pakdata.ingest")

WINDOW_DAYS = 90
# Older days asked for in one run. MUFAP turns an address away after many requests, and mufap.yml stops a job after
# 300 seconds. Three runs a day bring back a month's outage in two or three days.
MAX_OLD_DAYS = 10
UNREAD_DAYS = 7


@dataclass(frozen=True)
class ListedFile:
    kind: str       # what MUFAP calls it: "PKRV". The days of each kind are counted apart
    day: date
    url: str
    filename: str


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _turned_away(exc: Exception) -> bool:
    """The publisher blocks this address or is down: asking for the next file won't help."""
    return bool(re.search(r"\b403\b", str(exc))) or http_client.is_transient(exc)


def gap_starts(days: list[date], unread: set[date], good_runs: set[date], today: date) -> list[date]:
    """The first day of every gap in the listed `days` that has been within reach for UNREAD_DAYS: a run went well
    after that day was listed and at least a week ago. After an outage nothing was within reach, so the run that
    catches up says nothing. One day per gap, so that the notice stays the same while the gap grows. Pure."""
    out, before = [], False
    for day in sorted(set(days)):
        if day in unread and not before and any(day < r <= today - timedelta(days=UNREAD_DAYS) for r in good_runs):
            out.append(day)
        before = day in unread
    return out


class ListedFilesJob(IngestionJob):
    def held_days(self, since: date) -> set[tuple[str, date]] | None:
        """The (kind, day) pairs stored from `since` on, or None when the table can't tell."""
        raise NotImplementedError

    def good_runs(self, since: date) -> set[date]:
        return {r["day"] for r in db.query(
            "SELECT DISTINCT (started_at AT TIME ZONE 'UTC')::date AS day FROM ingestion_runs "
            "WHERE job_name = %(job)s AND status IN ('success', 'partial') AND started_at >= %(since)s",
            {"job": self.name, "since": since})}

    def _download(self, f: ListedFile) -> FetchedFile:
        content = self.http_get(f.url)
        if f.filename.endswith(".pdf") and content[:4] != b"%PDF":  # a block page with status 200
            raise ValueError(f"{f.url} is not a PDF ({len(content)} bytes)")
        if content[:200].lstrip().lower().startswith((b"<!doctype html", b"<html")):
            raise ValueError(f"{f.url} is not a data file but a web page")
        return FetchedFile(filename=f.filename, content=content, when=f.day)

    def _readable(self, f: FetchedFile) -> bool:
        try:
            return bool(self.parse(f))
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: can't read %s (%s)", self.name, f.filename, exc)
            return False

    def fetch_listed(self, files: list[ListedFile], newest: int, backfill: bool = False) -> list[FetchedFile]:
        """The `newest` files of each kind and the older ones we don't hold; all of them on a backfill. In the order
        they have to be read: oldest day first, and of two files for one day the one listed later last."""
        files = sorted(files, key=lambda f: f.day)
        kinds = list(dict.fromkeys(f.kind for f in files))
        recent = files if backfill else [f for k in kinds for f in [x for x in files if x.kind == k][-newest:]]
        out: list[tuple[ListedFile, FetchedFile]] = []
        errors: list[Exception] = []
        for f in recent:
            try:
                out.append((f, self._download(f)))
            except Exception as exc:  # noqa: BLE001 — one day's file must not cost the others
                log.warning("%s: %s not downloaded (%s)", self.name, f.filename, exc)
                errors.append(exc)
        if errors and not out:  # blocked or down, not "no new data"
            raise errors[0]
        if not backfill:
            out += self._catch_up(files, recent, out, blocked=any(map(_turned_away, errors)))
        return [got for _, got in sorted(out, key=lambda x: x[0].day)]

    def _catch_up(self, files: list[ListedFile], recent: list[ListedFile], got: list[tuple[ListedFile, FetchedFile]],
                  blocked: bool) -> list[tuple[ListedFile, FetchedFile]]:
        """The older files we don't hold that could be read now, and a notice for each gap that stays."""
        today = _today()
        since = today - timedelta(days=WINDOW_DAYS)
        listed = [f for f in files if f.day >= since]
        held = self.held_days(since)
        missing = {(f.kind, f.day) for f in listed} - (held or set())
        read = {(f.kind, f.day) for f, content in got if (f.kind, f.day) in missing and self._readable(content)}
        unreadable = {(f.kind, f.day) for f, _ in got} & missing - read

        older = missing - {(f.kind, f.day) for f in recent}
        asked = list(dict.fromkeys((f.kind, f.day) for f in listed if (f.kind, f.day) in older))[:MAX_OLD_DAYS]
        out: list[tuple[ListedFile, FetchedFile]] = []
        for f in (f for f in listed if (f.kind, f.day) in asked):
            if blocked:
                break
            try:
                content = self._download(f)
            except Exception as exc:  # noqa: BLE001
                log.warning("%s: %s not downloaded (%s)", self.name, f.filename, exc)
                blocked = _turned_away(exc)
                if not blocked:
                    unreadable.add((f.kind, f.day))
                continue
            if self._readable(content):
                read.add((f.kind, f.day))
                out.append((f, content))
            else:
                unreadable.add((f.kind, f.day))
        if out:
            log.info("%s: caught up on %s", self.name, ", ".join(f"{f.kind} {f.day}" for f, _ in out))

        # What we don't hold is unread whatever the reason. Where the table can't tell, only a file that was tried is.
        unread = missing - read if held is not None else unreadable - read
        if unread:
            good = self.good_runs(since)
            for kind in dict.fromkeys(f.kind for f in listed):
                days = [f.day for f in listed if f.kind == kind]
                for day in gap_starts(days, {d for k, d in unread if k == kind}, good, today):
                    self.notice(f"MUFAP has listed its {kind} file of {day} for over a week and we still can't read or "
                                "download it. The files after it may be missing too. The run's log on GitHub Actions "
                                "says why.")
        return out
