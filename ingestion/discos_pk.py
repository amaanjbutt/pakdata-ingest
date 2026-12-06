"""Pakistan's electricity distribution companies — one registry for every DISCO spelling.

Series keep the company's short code in the `disco` dimension ("IESCO", "K-Electric" — the
codes the existing ISMO and NEPRA series already use); the site shows `name` and `area` from
here, never the raw publisher label. Add every new spelling a publisher prints as an alias.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Disco:
    code: str        # the `disco` dimension value
    name: str        # full company name
    short: str       # readable short name for tables and charts
    area: str        # service territory, for page copy
    province: str
    aliases: tuple[str, ...] = ()
    slug: str = ""


DISCOS: list[Disco] = [
    Disco("PESCO", "Peshawar Electric Supply Company", "Peshawar", "Khyber Pakhtunkhwa except the former tribal areas",
          "Khyber Pakhtunkhwa"),
    Disco("HAZECO", "Hazara Electric Supply Company", "Hazara", "Hazara division (carved out of PESCO)",
          "Khyber Pakhtunkhwa"),
    Disco("TESCO", "Tribal Areas Electricity Supply Company", "Tribal Areas", "the former tribal areas (merged districts)",
          "Khyber Pakhtunkhwa"),
    Disco("IESCO", "Islamabad Electric Supply Company", "Islamabad", "Islamabad, Rawalpindi, Attock, Jhelum and Chakwal",
          "Islamabad and Punjab"),
    Disco("GEPCO", "Gujranwala Electric Power Company", "Gujranwala",
          "Gujranwala, Sialkot, Gujrat, Hafizabad, Narowal and Mandi Bahauddin", "Punjab"),
    Disco("FESCO", "Faisalabad Electric Supply Company", "Faisalabad",
          "Faisalabad, Sargodha, Jhang, Toba Tek Singh, Mianwali, Khushab, Bhakkar and Chiniot", "Punjab"),
    Disco("LESCO", "Lahore Electric Supply Company", "Lahore", "Lahore, Kasur, Okara, Sheikhupura and Nankana Sahib",
          "Punjab"),
    Disco("MEPCO", "Multan Electric Power Company", "Multan", "southern Punjab (Multan, Bahawalpur and D.G. Khan divisions)",
          "Punjab"),
    Disco("QESCO", "Quetta Electric Supply Company", "Quetta", "Balochistan except Lasbela", "Balochistan"),
    Disco("SEPCO", "Sukkur Electric Power Company", "Sukkur", "upper Sindh (Sukkur and Larkana divisions)", "Sindh"),
    Disco("HESCO", "Hyderabad Electric Supply Company", "Hyderabad", "lower Sindh except Karachi", "Sindh"),
    Disco("K-Electric", "K-Electric", "Karachi", "Karachi and parts of Thatta and Lasbela", "Sindh and Balochistan",
          ("KE", "KESC", "K Electric", "Karachi Electric", "Karachi Electric Supply Company", "K-E", "KEL")),
]
for _d in DISCOS:
    object.__setattr__(_d, "slug", re.sub(r"[^a-z0-9]+", "-", _d.code.lower()).strip("-"))

BY_CODE = {d.code: d for d in DISCOS}
BY_SLUG = {d.slug: d for d in DISCOS}
EX_WAPDA = [d.code for d in DISCOS if d.code != "K-Electric"]


def _key(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


_BY_KEY: dict[str, Disco] = {}
for _d in DISCOS:
    for _n in (_d.code, _d.name, *_d.aliases):
        _BY_KEY.setdefault(_key(_n), _d)


def canon(raw: str) -> str | None:
    """The `disco` code for a publisher label ("K- Electric *", "Iesco", "KESC"), or None."""
    k = _key(re.sub(r"[*†]+", "", raw))
    d = _BY_KEY.get(k)
    return d.code if d else None


def display(code: str) -> str:
    d = BY_CODE.get(code)
    return f"{d.short} ({d.code})" if d and d.code != "K-Electric" else (d.name if d else code)
