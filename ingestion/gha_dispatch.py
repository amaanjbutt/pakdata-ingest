"""The VPS scheduler as the clock for the GitHub Actions ingestion workflows.

GitHub's `schedule:` trigger on the public runner repo amaanjbutt/pakdata-ingest is best-effort, and in
Oct–Nov 2026 it was poor: every workflow started 3–10 h late and about half the slots never ran (`ingest`
2 of 4 a day, `mufap` 1 of 3 weekday slots, `ports`' 10:30 PKT slot at ~18:00). A `workflow_dispatch` starts
at once, so the scheduler sends one at each slot (`schedule.GHA_DISPATCH`, Asia/Karachi times).

The workflows keep their `schedule:` as a backstop: a `gate` job skips a scheduled run when the workflow was
dispatched within its window (a few hours, a week for customs), so while this clock works GitHub's late runs
do nothing, and if it stops (scheduler down, token revoked) the crons take over by themselves.

A run that fails gets one automatic re-run of its failed jobs on fresh runners (`rerun_failed`, every
10 minutes): most failures are a runner that can't reach the VPS or a publisher's minute-long 500.

Token: GHA_DISPATCH_TOKEN, or failing that REQLOG_ARCHIVE_TOKEN — the owner's classic PAT (scopes repo +
workflow, secrets.md → GitHub), which only the scheduler sees (`.env.scheduler`). A fine-grained token with
Actions: read and write on pakdata-ingest alone would be the narrower choice. Unset → nothing is dispatched
and the crons carry on as before.
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import httpx

log = logging.getLogger("pakdata.scheduler")

REPO = os.getenv("GHA_DISPATCH_REPO", "amaanjbutt/pakdata-ingest")
API = "https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches"
RUNS_API = "https://api.github.com/repos/{repo}/actions/runs"
RERUN_WITHIN = timedelta(hours=2)  # a run that failed longer ago is left to the next slot
ALERT_TTL_SECONDS = 6 * 3600
_RETRY_WAITS = (5, 20)  # seconds before the 2nd and 3rd attempt (5xx / 429 / network only)


def token() -> str:
    return os.getenv("GHA_DISPATCH_TOKEN") or os.getenv("REQLOG_ARCHIVE_TOKEN", "")


def configured() -> bool:
    return bool(token())


def payload(inputs: dict) -> dict:
    """The dispatch body. GitHub wants every input as a string (booleans too). Pure."""
    return {"ref": "main", "inputs": {k: (str(v).lower() if isinstance(v, bool) else str(v))
                                      for k, v in inputs.items()}}


def dispatch(workflow: str, inputs: dict | None = None, *,
             post: Callable = httpx.post, sleep: Callable = time.sleep) -> str | None:
    """Ask GitHub to run `workflow` now. Returns None on success, else the error text."""
    tok = token()
    if not tok:
        return "no GHA_DISPATCH_TOKEN / REQLOG_ARCHIVE_TOKEN"
    url = API.format(repo=REPO, workflow=workflow)
    headers = _headers(tok)
    err = ""
    for attempt in range(len(_RETRY_WAITS) + 1):
        if attempt:
            sleep(_RETRY_WAITS[attempt - 1])
        try:
            r = post(url, json=payload(inputs or {}), headers=headers, timeout=20)
        except httpx.HTTPError as exc:
            err = f"{type(exc).__name__}: {exc}"
            continue
        if r.status_code in (200, 204):
            return None
        err = f"HTTP {r.status_code}: {r.text[:300]}"
        if r.status_code < 500 and r.status_code != 429:
            break  # 401/403/404/422: retrying won't help (token, permissions, workflow name, inputs)
    return err.replace(tok, "***")


def _headers(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ingest-scheduler"}


def rerun_candidates(runs: list[dict], workflows: set[str], now: datetime) -> list[dict]:
    """The runs to re-run: first attempts of the ingestion workflows (`workflows`, file names) that
    failed within RERUN_WITHIN of `now`. Pure."""
    out = []
    for r in runs:
        wf = (r.get("path") or "").rsplit("/", 1)[-1]
        if (wf not in workflows or r.get("conclusion") != "failure" or int(r.get("run_attempt") or 1) != 1
                or r.get("event") not in ("workflow_dispatch", "schedule")):
            continue
        try:
            done = datetime.fromisoformat(str(r.get("updated_at")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if timedelta(0) <= now - done <= RERUN_WITHIN:
            out.append(r)
    return out


def rerun_failed(*, get: Callable = httpx.get, post: Callable = httpx.post,
                 now: datetime | None = None) -> list[str]:
    """Re-run, once, the failed jobs of every ingestion workflow run that failed in the last two hours,
    on fresh runners. Returns "<workflow> #<run id>" for each re-run GitHub accepted.

    Most failed runs are blips a fresh runner doesn't meet: since 2026-12-10 a runner sometimes can't
    reach the VPS at all (the tunnel step fails after its retries while another runner connects at
    once), and a publisher answers 500 for a minute (kpt.gov.pk, 2026-12-14). A re-run keeps the run and
    its link, and turns it green if it succeeds; a second failure stays failed (the daily health email
    lists it). Re-runs are safe: every job upserts one value per point."""
    tok = token()
    if not tok:
        return []
    from ingestion.schedule import GHA_DISPATCH

    now = now or datetime.now(timezone.utc)
    since = (now - RERUN_WITHIN - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")  # longest runs ~2 h
    url = RUNS_API.format(repo=REPO)
    r = get(url, params={"status": "failure", "created": f">={since}", "per_page": 50},
            headers=_headers(tok), timeout=20)
    r.raise_for_status()
    started = []
    for run_ in rerun_candidates(r.json().get("workflow_runs") or [], {d.workflow for d in GHA_DISPATCH}, now):
        label = f"{run_['path'].rsplit('/', 1)[-1]} #{run_['id']}"
        resp = post(f"{url}/{run_['id']}/rerun-failed-jobs", headers=_headers(tok), timeout=20)
        if resp.status_code in (200, 201, 204):
            log.info("re-running the failed jobs of %s", label)
            started.append(label)
        else:
            log.warning("re-run of %s refused: HTTP %s %s", label, resp.status_code,
                        (resp.text or "")[:200].replace(tok, "***"))
    return started


def run(workflow: str, inputs: dict | None = None, redis_client=None) -> bool:
    """Scheduler entry point: dispatch, log, and alert (at most once per ALERT_TTL per workflow)."""
    from ingestion import alerting

    err = dispatch(workflow, inputs)
    key = f"pakdata:ghadispatch:{workflow}"
    if err is None:
        log.info("dispatched %s %s", workflow, inputs or {})
        if redis_client is not None:
            try:
                redis_client.delete(key)
            except Exception:  # noqa: BLE001
                pass
        return True
    log.warning("dispatch of %s failed: %s", workflow, err)
    first = True
    if redis_client is not None:
        try:
            first = bool(redis_client.set(key, "1", nx=True, ex=ALERT_TTL_SECONDS))
        except Exception:  # noqa: BLE001 — fail open
            first = True
    if first:
        alerting.alert(f"GitHub Actions dispatch failed: {workflow}",
                       f"{err}\nGitHub's own (late) cron runs it instead until this is fixed — "
                       "check GHA_DISPATCH_TOKEN / REQLOG_ARCHIVE_TOKEN in the VPS .env.scheduler.")
    return False
