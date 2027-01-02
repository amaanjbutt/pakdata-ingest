"""The search index for everything that is not a series: one row per findable thing.

`/v1/search?kinds=all` (and the site's ⌘K, /coverage and dashboard search) looks these up
next to the series catalog: trade products and partner countries, districts, power plants,
mandi crops and markets, river gauging sites, electricity distribution companies, mutual funds, AMCs
and debt securities. Each row carries the page
it opens (`url`) and a `haystack` of every name it goes by (official text, PBS's abbreviation,
Urdu names, plant aliases), trigram-indexed.

`refresh()` rebuilds the table in one transaction (~25k rows, a few seconds); the scheduler
runs it nightly and the loaders call it after a load.
"""
from __future__ import annotations

import logging
import math
import re
from urllib.parse import quote

from app import db

log = logging.getLogger(__name__)

KINDS = ("trade_product", "trade_country", "district", "plant", "mandi_crop", "mandi_market",
         "fund", "amc", "security", "river_site", "disco")


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def plant_path(name: str) -> str:
    return f"/energy/plants/{_slug(name)}"


def site_path(name: str) -> str:
    return f"/water/{_slug(name)}"


def market_path(slug: str) -> str:
    return f"/mandi/market/{slug}"


def security_path(code: str) -> str:
    """A code's "/" is "~" in the address (JCL/SUK/041018 -> /securities/JCL~SUK~041018)."""
    return "/securities/" + quote(code.replace("/", "~"), safe="")


def amc_slug(name: str) -> str:
    """/amcs/{slug} — the same rule as amcSlug in frontend/src/lib/pakdata/slugs.ts."""
    s = re.sub(r"\b(limited|ltd|pvt|private)\b\.?", " ", name.lower().replace("&", " and "))
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def _hay(*parts) -> str:
    return " ".join(str(p) for p in parts if p).lower()


def _fy_span(f0, f1) -> str:
    return f"FY{f0 - 1}-{str(f0)[2:]} to FY{f1 - 1}-{str(f1)[2:]}" if f0 and f1 else ""


def _rows_trade(cur) -> list[tuple]:
    """Products (every code, plus each HS-4 heading) and partners, each opening its own page
    (/trade/products/{code}-{slug}, /trade/partners/{slug}). A code in FBR's customs tariff is also
    found by its dotted PCT code, its tariff wording and "customs duty" (the page shows its duty)."""
    from app.api.trade import heading_name, partner_path, product_path
    from ingestion.trade_names import heading_text

    cur.execute("SELECT max(fy) FROM trade_hs")
    fy = (cur.fetchone() or [None])[0]
    cur.execute("""SELECT code, sum(value_pkr_th) FROM trade_hs
                   WHERE fy >= %s AND country = 'All countries' AND code <> 'TOTAL' GROUP BY code""",
                ((fy or 0) - 2,))
    value = {c: float(v or 0) for c, v in cur.fetchall()}
    duty: dict[str, tuple] = {}
    cur.execute("SELECT to_regclass('customs_tariff') IS NOT NULL")
    if cur.fetchone()[0]:
        cur.execute("""SELECT DISTINCT ON (t.code) t.code, t.description, d.rate_pct, d.rate_text, t.fy
                       FROM customs_tariff t
                       LEFT JOIN customs_tariff_duties d ON d.code = t.code AND d.fy = t.fy AND d.component = 'cd'
                       ORDER BY t.code, t.fy DESC""")
        duty = {c: (desc, pct, txt, fy) for c, desc, pct, txt, fy in cur.fetchall()}
    cur.execute("""SELECT code, classification, coalesce(display_name, description), short_name, description,
                          hs_heading, first_fy, last_fy
                   FROM trade_hs_codes WHERE classification <> 'total'""")
    out = []
    headings: dict[str, list] = {}
    for code, cl, name, short, raw, heading, f0, f1 in cur.fetchall():
        label = "HS" if cl == "HS" else "SITC"
        sub = f"Traded product · {label} {code} · {_fy_span(f0, f1)}".strip(" ·")
        tariff = duty.get(code)
        if tariff:
            _, pct, txt, fy = tariff
            rate = f"{pct:g}%" if pct is not None else txt
            sub += f" · customs duty {rate} (FY{fy - 1}-{str(fy)[2:]})" if rate else ""
        out.append(("trade_product", code, name, sub, product_path(code, name), math.log10(1 + value.get(code, 0)),
                    _hay(name, short, raw, heading, code, "export import trade",
                         *((f"{code[:4]}.{code[4:]}", tariff[0], "customs duty tariff") if tariff else ()))))
        if cl == "HS" and len(code) == 8:
            h = headings.setdefault(code[:4], [f0, f1, 0.0])
            if f0 and h[0]:
                h[0] = min(h[0], f0)
            if f1 and h[1]:
                h[1] = max(h[1], f1)
            h[2] += value.get(code, 0)
    for hs4, (f0, f1, v) in headings.items():
        name = heading_name(hs4)
        out.append(("trade_product", hs4, name, f"Product heading · HS {hs4} · {_fy_span(f0, f1)}".strip(" ·"),
                    product_path(hs4, name), math.log10(1 + v),
                    _hay(name, heading_text(hs4), hs4, "export import trade heading")))
    cur.execute("SELECT country, min(fy), max(fy) FROM trade_hs WHERE country <> 'All countries' GROUP BY 1")
    for country, f0, f1 in cur.fetchall():
        out.append(("trade_country", country, f"Trade with {country}",
                    f"Exports and imports by product, {_fy_span(f0, f1)}",
                    partner_path(country), 3.0, _hay(country, "trade exports imports partner")))
    return out


def _rows_districts(cur) -> list[tuple]:
    from app.api.regional import _districts

    out = []
    for d in _districts():
        pop = d.get("population")
        sub = f"District, {d['province']}" + (f" · population {int(pop):,}" if pop else "")
        out.append(("district", f"{d['province']}|{d['district']}", d["district"], sub,
                    f"/districts/{_slug(d['district'])}", 4.0 + math.log10(1 + (pop or 0)) / 2,
                    _hay(d["district"], d["province"], "district population census literacy profile")))
    return out


def _rows_plants(cur) -> list[tuple]:
    from ingestion.plants_pk import PLANTS

    cur.execute("""SELECT DISTINCT dims->>'plant' FROM observations
                   WHERE series_id IN ('energy.generation.plant', 'energy.generation.plant_daily',
                                       'energy.power.merit_order.specific_cost')""")
    present = {r[0] for r in cur.fetchall()}
    # closed stations, K-Electric's own plants and captive producers have yearly figures only
    cur.execute("""SELECT DISTINCT dims->>'plant' FROM observations
                   WHERE series_id IN ('energy.generation.plant_annual', 'energy.capacity.plant_annual')""")
    yearly = {r[0] for r in cur.fetchall()}
    out = []
    for p in PLANTS:
        if p.name not in present and p.name not in yearly:
            continue
        out.append(("plant", p.name, p.name, "Power plant" + (f" · {p.fuel}" if p.fuel != "Not stated" else ""),
                    plant_path(p.name), 3.0 if p.name in present else 2.0,
                    _hay(p.name, p.fuel, *p.aliases, "power plant electricity generation")))
    return out


def _rows_discos(cur) -> list[tuple]:
    """Each distribution company NEPRA evaluates, opening the comparison page at its row, and each
    company's electricity tariff (one builder: `refresh` replaces a kind's rows per builder)."""
    from ingestion.discos_pk import DISCOS

    cur.execute("SELECT DISTINCT disco FROM electricity_tariffs")
    tariffs = {r[0] for r in cur.fetchall()}
    cur.execute("SELECT DISTINCT dims->>'disco' FROM observations WHERE series_id = 'energy.disco.td_losses'")
    present = {r[0] for r in cur.fetchall()}
    out = []
    for d in DISCOS:
        if d.code not in tariffs:
            continue
        who = d.name if d.code == "K-Electric" else f"{d.short} ({d.code})"
        out.append(("disco", f"tariff:{d.code}", f"Electricity tariff, {who}",
                    "Rates per unit, slabs and fixed charges", f"/energy/tariffs?disco={d.code}", 3.0,
                    _hay(d.code, d.name, d.short, d.area, *d.aliases,
                         "electricity tariff bill rate per unit kwh slab fixed charges protected unprotected "
                         "lifeline peak off-peak bijli")))
    for d in DISCOS:
        if d.code not in present:
            continue
        title = d.name if d.code == "K-Electric" else f"{d.name} ({d.code})"
        out.append(("disco", d.code, title, f"Electricity distribution company · {d.area}",
                    f"/energy/discos#{d.slug}", 3.5,
                    _hay(d.code, d.name, d.short, d.area, d.province, *d.aliases,
                         "electricity distribution company disco power losses load shedding recovery saidi saifi")))
    return out


def _rows_river_sites(cur) -> list[tuple]:
    from ingestion.water_pk import SITES

    cur.execute("""SELECT DISTINCT dims->>'site' FROM observations
                   WHERE series_id IN ('water.ffd.river_flow', 'water.wapda.river_flow')""")
    present = {r[0] for r in cur.fetchall()}
    out = []
    for s in SITES:
        if s.name not in present:
            continue
        out.append(("river_site", s.name, f"{s.name}: {s.river} river flow", f"{s.kind.capitalize()} · {s.province}",
                    site_path(s.name), 3.0,
                    _hay(s.name, s.river, s.kind, *s.aliases, "river flow inflow outflow cusecs dam barrage water")))
    return out


def _rows_mandi(cur) -> list[tuple]:
    cur.execute("""SELECT coalesce(crop_key, slug), province, coalesce(display_name, name), name, urdu_name, category
                   FROM agri_commodities""")
    crops: dict[str, dict] = {}
    for crop, prov, name, raw, urdu, cat in sorted(cur.fetchall(), key=lambda r: r[1] != "Punjab"):
        c = crops.setdefault(crop, {"name": name, "cat": cat, "provinces": set(), "words": []})
        c["provinces"].add(prov)
        c["words"] += [name, raw, urdu]
    out = []
    for crop, c in crops.items():
        where = " and ".join(sorted(c["provinces"]))
        out.append(("mandi_crop", crop, f"{c['name']}: mandi rates", f"Wholesale prices · {where}",
                    f"/mandi/{crop}", 4.0, _hay(*c["words"], c["cat"], "mandi wholesale price rate")))
    cur.execute("SELECT slug, coalesce(display_name, name), name, province, coalesce(region, province), is_major "
                "FROM agri_markets")
    for slug, name, raw, prov, region, major in cur.fetchall():
        # Punjab's daily report also covers Karachi, Hyderabad, Quetta and Gwadar
        title = f"{name} mandi" if region == prov else f"{name} mandi (Punjab's report)"
        out.append(("mandi_market", slug, title, f"Wholesale market · {region}", market_path(slug),
                    1.5 if region != prov else 3.5 if major else 2.5, _hay(name, raw, region, "mandi market wholesale")))
    return out


def _rows_funds(cur) -> list[tuple]:
    cur.execute("""SELECT f.fund_id, f.name, f.amc, f.category FROM funds f
                   WHERE EXISTS (SELECT 1 FROM fund_navs n WHERE n.fund_id = f.fund_id
                                 AND n.obs_date > current_date - 60)""")
    out, amcs = [], {}
    for fid, name, amc, cat in cur.fetchall():
        out.append(("fund", str(fid), name, f"Mutual fund · {amc or ''}{' · ' + cat if cat else ''}",
                    f"/funds/{fid}", 3.0, _hay(name, amc, cat, "mutual fund nav")))
        if amc:
            amcs[amc] = amcs.get(amc, 0) + 1
    for amc, n in amcs.items():
        out.append(("amc", amc, amc, f"Asset manager · {n} funds", f"/amcs/{amc_slug(amc)}", 3.5,
                    _hay(amc, "asset management company amc")))
    cur.execute("SELECT code, security_type, coalesce(name, sbp_code, code) FROM securities")
    for code, typ, name in cur.fetchall():
        label = {"pib_floating": "Floating-rate PIB", "gis_sukuk": "GoP Ijara Sukuk",
                 "tfc_sukuk": "Corporate TFC / sukuk"}.get(typ, "Debt security")
        out.append(("security", code, name if name != code else code, f"{label} · {code}",
                    security_path(code), 2.0, _hay(code, name, label, "bond debt security")))
    return out


BUILDERS = (_rows_trade, _rows_districts, _rows_plants, _rows_mandi, _rows_funds, _rows_river_sites, _rows_discos)


def refresh() -> dict:
    """Rebuild search_entities in one transaction. A builder that fails keeps its old rows."""
    counts: dict[str, int] = {}
    with db.connection() as conn:
        with conn.cursor() as cur:
            for build in BUILDERS:
                try:
                    with conn.transaction():
                        rows = build(cur)
                        kinds = sorted({r[0] for r in rows})
                        if not rows:
                            continue
                        cur.execute("DELETE FROM search_entities WHERE kind = ANY(%s)", (kinds,))
                        with cur.copy("COPY search_entities (kind, key, title, subtitle, url, boost, haystack) "
                                      "FROM STDIN") as cp:
                            for r in rows:
                                cp.write_row(r)
                        for k in kinds:
                            counts[k] = sum(1 for r in rows if r[0] == k)
                except Exception:  # noqa: BLE001 — one source must not empty the whole index
                    log.exception("search_entities: %s failed", build.__name__)
        conn.commit()
    log.info("search_entities.refresh: %s", counts)
    return counts
