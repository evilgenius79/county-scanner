"""Download the road, place and landmark geometry the map's local address lookup works from.

    .venv\\Scripts\\python tools\\fetch_osm_geo.py

One request to the public OpenStreetMap Overpass service for the box given as area.bbox in config.yaml
(south, west, north, east: the county plus a few miles, since fire and EMS run over the line). With
area.name set to a county's name as OpenStreetMap has it ("Adams County"), its boundary is fetched too, so
the lookup can prefer places inside it. Writes area.geo_file (a few MB). Run it again now and then to pick
up map edits; the server reads the file at start-up.

Map data (c) OpenStreetMap contributors, ODbL.
"""
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from scanner_server.config import load_config  # noqa: E402

CFG = load_config(ROOT / "config.yaml")
if len(CFG.area.bbox) != 4:
    raise SystemExit("Set area.bbox in config.yaml first: [south, west, north, east] in degrees, "
                     "for example [39.90, -83.90, 40.35, -83.25].")
BBOX = tuple(float(x) for x in CFG.area.bbox)
OUT = CFG.resolve(CFG.area.geo_file)
BOUNDARY = CFG.area.name.replace('"', "")
ENDPOINTS = ("https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter")
POI_KEYS = ("amenity", "shop", "leisure", "tourism", "office", "healthcare", "emergency", "craft", "man_made")

QUERY = """
[out:json][timeout:180][bbox:{s},{w},{n},{e}];
(
  way[highway][highway!~"^(footway|path|cycleway|steps|pedestrian|track|service|construction|proposed|bridleway|corridor)$"];
)->.roads;
.roads out tags geom;
node[place~"^(city|town|village|hamlet|locality|suburb|neighbourhood)$"][name];
out;
(
  nwr[name][~"^(amenity|shop|leisure|tourism|office|healthcare|emergency|craft)$"~"."];
  nwr[name][building][building!~"^(yes|house|residential|garage|shed|detached)$"];
  nwr[name][landuse~"^(cemetery|industrial|commercial|retail)$"];
  nwr[name][building=apartments];
  nwr[name][landuse=residential];
);
out tags center;
nwr["addr:housenumber"]["addr:street"];
out tags center;
{boundary}
"""
BOUNDARY_QUERY = 'rel[boundary=administrative][admin_level=6][name="{name}"];\nout geom;'



def fetch() -> dict:
    q = QUERY.format(s=BBOX[0], w=BBOX[1], n=BBOX[2], e=BBOX[3],
                     boundary=BOUNDARY_QUERY.format(name=BOUNDARY) if BOUNDARY else "")
    last = None
    for url in ENDPOINTS:
        try:
            req = urllib.request.Request(url, data=urllib.parse.urlencode({"data": q}).encode(),
                                         headers={"User-Agent": "self-hosted scanner website (local map data build)"})
            with urllib.request.urlopen(req, timeout=240) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001 - try the next mirror
            last = e
            print(f"{url}: {e}", file=sys.stderr)
            time.sleep(3)
    raise SystemExit(f"download failed: {last}")


def r5(x: float) -> float:
    return round(x, 5)


def main():
    data = fetch()
    roads, places, pois, addrs, boundary = [], [], [], [], []
    for el in data.get("elements", []):
        tags = el.get("tags") or {}
        kind = el["type"]
        if kind == "way" and "highway" in tags and "geometry" in el:
            if not (tags.get("name") or tags.get("ref")):
                continue
            roads.append({"name": tags.get("name", ""), "ref": tags.get("ref", ""), "hw": tags["highway"],
                          "alt": [tags[k] for k in ("alt_name", "old_name", "official_name", "name_1", "tiger:name_base_1")
                                  if tags.get(k)],
                          "pts": [[r5(p["lat"]), r5(p["lon"])] for p in el["geometry"]]})
            continue
        if kind == "relation" and tags.get("boundary") == "administrative":
            for m in el.get("members", []):
                if m.get("role") == "outer" and m.get("geometry"):
                    boundary.append([[r5(p["lat"]), r5(p["lon"])] for p in m["geometry"]])
            continue
        lat = el.get("lat", (el.get("center") or {}).get("lat"))
        lon = el.get("lon", (el.get("center") or {}).get("lon"))
        if lat is None:
            continue
        if kind == "node" and tags.get("place") and tags.get("name"):
            places.append({"name": tags["name"], "type": tags["place"], "lat": r5(lat), "lon": r5(lon)})
        if tags.get("addr:housenumber") and tags.get("addr:street"):
            addrs.append({"n": tags["addr:housenumber"], "street": tags["addr:street"],
                          "city": tags.get("addr:city", ""), "lat": r5(lat), "lon": r5(lon)})
        if tags.get("name") and not tags.get("place") and (
                any(k in tags for k in POI_KEYS) or tags.get("building") or tags.get("landuse")):
            pois.append({"name": tags["name"], "lat": r5(lat), "lon": r5(lon),
                         "kind": next((f"{k}={tags[k]}" for k in (*POI_KEYS, "building", "landuse") if k in tags), ""),
                         "alt": [tags[k] for k in ("alt_name", "short_name", "old_name", "brand", "operator") if tags.get(k)]})
    out = {"fetched_at": time.strftime("%Y-%m-%d %H:%M"), "bbox": BBOX, "roads": roads, "places": places,
           "pois": pois, "addresses": addrs, "boundary": boundary,
           "attribution": "(c) OpenStreetMap contributors, ODbL"}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
    print(f"{OUT}: {len(roads)} road pieces, {len(places)} places, {len(pois)} landmarks, {len(addrs)} addresses, "
          f"{len(boundary)} boundary pieces, {OUT.stat().st_size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
