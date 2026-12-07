"""Optional per-county Whisper hint prompts built from OpenStreetMap names (transcription.county_prompts).

Whisper only reads roughly the last 224 tokens of a prompt, so each county gets its own short, dense list:
agencies, towns, the state/US routes, and the most-used named roads. A call is matched to a county by its
group/channel/system name. The names come from data/osm/counties.json:
{"<County>": {"places": [{"name", "type"}], "roads": [{"name"}], "refs": ["SR 3", ...]}}
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROUTE_WORDS = {"US": "US", "SR": "State Road", "I": "Interstate"}


def _route(ref: str) -> str:
    m = re.match(r"(US|SR|I)\s*(\d+)(.*)", ref)
    if not m:
        return ref
    return f"{ROUTE_WORDS[m.group(1)]} {m.group(2)}{m.group(3)}".strip()


class PromptBook:
    def __init__(self, osm_path: Path, area=None):
        self.prompts: dict[str, str] = {}
        state = getattr(area, "state", "") or ""
        agencies = getattr(area, "agencies", None) or {}
        base = f"{state} police, fire and EMS radio dispatch.".strip()
        data = {}
        if osm_path.exists():
            data = json.loads(osm_path.read_text(encoding="utf-8"))
        for county, d in data.items():
            towns = [p["name"] for p in d.get("places", []) if p["type"] in ("city", "town", "village")]
            hamlets = [p["name"] for p in d.get("places", []) if p["type"] == "hamlet"][:10]
            routes = sorted({_route(r) for r in d.get("refs", []) if not r.endswith("Truck")})
            named = []
            for r in d.get("roads", []):
                n = r["name"]
                if re.search(r"\d", n) or n in named:      # numbered grid roads are left to Whisper
                    continue
                named.append(n)
                if len(named) >= 18:
                    break
            parts = [base, agencies[county] + "." if agencies.get(county) else "",
                     "Towns: " + ", ".join(towns + hamlets) + "." if towns else "",
                     "Routes: " + ", ".join(routes) + "." if routes else "",
                     "Roads: " + ", ".join(named) + "." if named else ""]
            self.prompts[county] = " ".join(p for p in parts if p)
        self.prompts["default"] = (base + " " + ", ".join(f"{c} County" for c in data) + ".").strip() if data else base

    def for_call(self, system: str = "", group: str = "", channel: str = "") -> str:
        hay = f"{group} {channel} {system}".lower()
        for county in self.prompts:
            if county != "default" and county.lower() in hay:
                return self.prompts[county]
        return self.prompts["default"]
