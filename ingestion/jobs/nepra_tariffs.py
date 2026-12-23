"""nepra_tariffs - the distribution companies' schedules of electricity tariffs (NEPRA).

What a consumer of each company pays: by tariff class (residential A-1, commercial A-2, general
services A-3, industrial B, bulk C, agriculture D, temporary E, public lighting G, colonies H,
railway traction I, special contracts K) × slab × time-of-use band — fixed charges (Rs per
consumer per month, Rs per kW per month) and variable charges (Rs/kWh as billed, and NEPRA's
determined rate printed beside it). Every notification is kept: each one's rows are the full
schedule in force from its effective date (an amending notification is stored consolidated), so
the schedule on any day is the latest notification in force and the earlier ones are its vintages.

Source: NEPRA's tariff page per company (`https://nepra.org.pk/tariff/Distribution%20<CODE>.php`).
The notifications are Gazette scans and NEPRA's decisions carry an unreliable text layer, so the
schedules are transcribed, not parsed:
    backend/data/electricity/nepra_tariff_notifications.json  every schedule-bearing document NEPRA
        lists (manifest; `scripts/nepra_tariff_inventory.py manifest`, run on a PC NEPRA answers)
    backend/data/electricity/nepra_tariff_schedules.json      the transcribed schedules: sheets (one
        printed schedule each) and the notifications that put them in force, per company
Every transcribed schedule passes `ingestion.nepra_tariffs.check_schedule` (slabs contiguous and
ascending, peak above off-peak, protected below unprotected, charges in range) or the run fails.

This job reads only those files (no network), so it runs anywhere the image is — on the VPS after
a deploy that changes them:
    docker compose -f docker-compose.server.yml exec -T api python -m ingestion.run nepra_tariffs
Tables: electricity_tariff_notifications, electricity_tariffs.
"""
from __future__ import annotations

import io
import json
import logging
import os
import zipfile
from dataclasses import dataclass, field
from datetime import date

from ingestion import nepra_tariffs as T
from ingestion.framework import FetchedFile, IngestionJob

log = logging.getLogger("pakdata.ingest")

DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "data", "electricity")
MANIFEST = "nepra_tariff_notifications.json"
SCHEDULES = "nepra_tariff_schedules.json"
CACHE_KEYS = ("cache:v1:energy:tariffs:v1",)


@dataclass
class NotificationRec:
    id: str
    kind: str
    sro: str | None
    listed_on: date | None
    title: str
    url: str
    discos: list[str]
    notified_on: date | None = None
    effective_from: date | None = None
    amends: list[str] | None = None
    transcribed: bool = False
    notes: list[str] = field(default_factory=list)
    replaced_on: date | None = None


@dataclass
class TariffRec:
    notification_id: str
    disco: str
    effective_from: date
    sheet: str
    row: T.Row


def bundle(manifest: bytes, schedules: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(MANIFEST, manifest)
        z.writestr(SCHEDULES, schedules)
    return buf.getvalue()


def records(manifest: dict, schedules: dict) -> list:
    """The two data files → notification + tariff records. Raises ValueError when a schedule
    fails its checks or names a notification the manifest doesn't list. Pure."""
    notes: dict[str, list[str]] = {}
    out_rows: list[TariffRec] = []
    for s in T.schedules_of(schedules):
        out_rows += [TariffRec(s.notification_id, s.disco, s.effective_from, s.sheet, r) for r in s.rows]
        ns = notes.setdefault(s.notification_id, [])
        ns += [x for x in s.notes if x not in ns]
    by_id = {n["id"]: n for n in schedules.get("notifications", []) if not n.get("of")}
    recs: list = []
    listed = set()
    docs = {d["id"]: d for d in manifest["documents"]}
    for d in manifest["documents"]:
        listed.add(d["id"])
        n = by_id.get(d["id"])
        discos = sorted({c for a in n["applies"] for c in a["discos"]}, key=list(T.PAGES).index) if n else d["discos"]
        recs.append(NotificationRec(
            d["id"], d["kind"], d.get("sro"), date.fromisoformat(d["listed_on"]) if d.get("listed_on") else None,
            d["title"], d["url"], discos,
            T.opt_date(n.get("notified_on")) if n else None,
            date.fromisoformat(n["effective_from"]) if n else None,
            n.get("amends") if n else None, bool(n), notes.get(d["id"], []),
            T.opt_date(n.get("replaced_on")) if n else None))
    # a notification whose schedule changes on a later date (rates for July, for August-September and from
    # October 2022 in one S.R.O.): each later step is its own row, '<id>@<YYYY-MM>', titled with its date
    for n in schedules.get("notifications", []):
        if not n.get("of"):
            continue
        d = docs.get(n["of"])
        if d is None:
            raise ValueError(f"{n['id']}: {n['of']} is not in the manifest")
        eff = date.fromisoformat(n["effective_from"])
        discos = sorted({c for a in n["applies"] for c in a["discos"]}, key=list(T.PAGES).index)
        recs.append(NotificationRec(
            n["id"], d["kind"], d.get("sro"), date.fromisoformat(d["listed_on"]) if d.get("listed_on") else None,
            f"{d['title']} (rates from {eff.day} {eff:%B %Y})", d["url"], discos,
            T.opt_date(n.get("notified_on")), eff, n.get("amends"), True, notes.get(n["id"], []),
            T.opt_date(n.get("replaced_on"))))
    missing = sorted(set(by_id) - listed)
    if missing:
        raise ValueError(f"transcribed notifications not in the manifest: {', '.join(missing)}")
    return recs + out_rows


class NepraTariffsJob(IngestionJob):
    name = "nepra_tariffs"
    source = "NEPRA"

    def fetch(self, backfill: bool = False) -> list[FetchedFile]:
        with open(os.path.join(DATA_DIR, MANIFEST), "rb") as f:
            manifest = f.read()
        with open(os.path.join(DATA_DIR, SCHEDULES), "rb") as f:
            schedules = f.read()
        return [FetchedFile("nepra_tariffs.zip", bundle(manifest, schedules), date.today())]

    def parse(self, f: FetchedFile) -> list:
        with zipfile.ZipFile(io.BytesIO(f.content)) as z:
            manifest = json.loads(z.read(MANIFEST))
            schedules = json.loads(z.read(SCHEDULES))
        return records(manifest, schedules)

    def validate(self, recs):
        return [(r, False) for r in recs]

    def upsert(self, validated) -> int:
        from app import db

        recs = [r for r, _ in validated]
        notes = [r for r in recs if isinstance(r, NotificationRec)]
        rows = [r for r in recs if isinstance(r, TariffRec)]
        if not notes:
            raise ValueError("no tariff documents to load")
        n = 0
        with db.connection() as conn, conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO electricity_tariff_notifications
                    (id, kind, sro, listed_on, notified_on, effective_from, title, url, discos, amends,
                     transcribed, notes, replaced_on, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, now())
                ON CONFLICT (id) DO UPDATE SET
                    kind = EXCLUDED.kind, sro = EXCLUDED.sro, listed_on = EXCLUDED.listed_on,
                    notified_on = EXCLUDED.notified_on, effective_from = EXCLUDED.effective_from,
                    title = EXCLUDED.title, url = EXCLUDED.url, discos = EXCLUDED.discos,
                    amends = EXCLUDED.amends, transcribed = EXCLUDED.transcribed, notes = EXCLUDED.notes,
                    replaced_on = EXCLUDED.replaced_on, updated_at = now()
                WHERE (electricity_tariff_notifications.kind, electricity_tariff_notifications.sro,
                       electricity_tariff_notifications.listed_on, electricity_tariff_notifications.notified_on,
                       electricity_tariff_notifications.effective_from, electricity_tariff_notifications.title,
                       electricity_tariff_notifications.url, electricity_tariff_notifications.discos,
                       electricity_tariff_notifications.amends, electricity_tariff_notifications.transcribed,
                       electricity_tariff_notifications.notes, electricity_tariff_notifications.replaced_on)
                  IS DISTINCT FROM (EXCLUDED.kind, EXCLUDED.sro, EXCLUDED.listed_on, EXCLUDED.notified_on,
                       EXCLUDED.effective_from, EXCLUDED.title, EXCLUDED.url, EXCLUDED.discos, EXCLUDED.amends,
                       EXCLUDED.transcribed, EXCLUDED.notes, EXCLUDED.replaced_on)
                """,
                [(r.id, r.kind, r.sro, r.listed_on, r.notified_on, r.effective_from, r.title, r.url, r.discos,
                  r.amends, r.transcribed, json.dumps(r.notes), r.replaced_on) for r in notes])
            n += len(notes)
            cur.executemany(
                """
                INSERT INTO electricity_tariffs
                    (notification_id, disco, effective_from, item_key, tou, line, class_code, item_name,
                     raw_label, consumer_group, slab_from_kwh, slab_to_kwh, prepaid, fixed_rs_per_consumer,
                     fixed_rs_per_kw, variable_rs_per_kwh, determined_rs_per_kwh, sheet, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (notification_id, disco, item_key, tou) DO UPDATE SET
                    effective_from = EXCLUDED.effective_from, line = EXCLUDED.line,
                    class_code = EXCLUDED.class_code, item_name = EXCLUDED.item_name,
                    raw_label = EXCLUDED.raw_label, consumer_group = EXCLUDED.consumer_group,
                    slab_from_kwh = EXCLUDED.slab_from_kwh, slab_to_kwh = EXCLUDED.slab_to_kwh,
                    prepaid = EXCLUDED.prepaid, fixed_rs_per_consumer = EXCLUDED.fixed_rs_per_consumer,
                    fixed_rs_per_kw = EXCLUDED.fixed_rs_per_kw, variable_rs_per_kwh = EXCLUDED.variable_rs_per_kwh,
                    determined_rs_per_kwh = EXCLUDED.determined_rs_per_kwh, sheet = EXCLUDED.sheet,
                    updated_at = now()
                WHERE (electricity_tariffs.effective_from, electricity_tariffs.line, electricity_tariffs.class_code,
                       electricity_tariffs.item_name, electricity_tariffs.raw_label,
                       electricity_tariffs.consumer_group, electricity_tariffs.slab_from_kwh,
                       electricity_tariffs.slab_to_kwh, electricity_tariffs.prepaid,
                       electricity_tariffs.fixed_rs_per_consumer, electricity_tariffs.fixed_rs_per_kw,
                       electricity_tariffs.variable_rs_per_kwh, electricity_tariffs.determined_rs_per_kwh,
                       electricity_tariffs.sheet)
                  IS DISTINCT FROM (EXCLUDED.effective_from, EXCLUDED.line, EXCLUDED.class_code,
                       EXCLUDED.item_name, EXCLUDED.raw_label, EXCLUDED.consumer_group, EXCLUDED.slab_from_kwh,
                       EXCLUDED.slab_to_kwh, EXCLUDED.prepaid, EXCLUDED.fixed_rs_per_consumer,
                       EXCLUDED.fixed_rs_per_kw, EXCLUDED.variable_rs_per_kwh, EXCLUDED.determined_rs_per_kwh,
                       EXCLUDED.sheet)
                """,
                [(t.notification_id, t.disco, t.effective_from, t.row.item_key, t.row.tou, t.row.line,
                  t.row.class_code, t.row.item_name, t.row.raw_label, t.row.consumer_group, t.row.slab_from,
                  t.row.slab_to, t.row.prepaid, t.row.fixed_per_consumer, t.row.fixed_per_kw, t.row.variable,
                  t.row.determined, t.sheet) for t in rows])
            n += len(rows)
            # a re-transcribed schedule that dropped an item: the item is no longer in that notification
            keep = {(t.notification_id, t.disco, t.row.item_key, t.row.tou) for t in rows}
            ids = sorted({t.notification_id for t in rows})
            if ids:
                cur.execute("SELECT notification_id, disco, item_key, tou FROM electricity_tariffs "
                            "WHERE notification_id = ANY(%s)", (ids,))
                stale = [r for r in cur.fetchall() if tuple(r) not in keep]
                if stale:
                    log.warning("%s: %d rows no longer in their transcribed schedule, removed", self.name, len(stale))
                    cur.executemany("DELETE FROM electricity_tariffs WHERE notification_id=%s AND disco=%s "
                                    "AND item_key=%s AND tou=%s", stale)
        try:
            from app.security import get_redis

            get_redis().delete(*CACHE_KEYS)
        except Exception:  # noqa: BLE001 — the API cache expires within the hour anyway
            pass
        return n
