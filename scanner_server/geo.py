"""Turn a location heard on the radio ("425 East and 1100 North", "7371 North 700 West", "Market and 3rd,
Carthage", "Memorial Hospital") into a point on the map.

Works from OpenStreetMap road geometry kept on this machine (area.geo_file in config.yaml, written by
tools/fetch_osm_geo.py), so nothing leaves the PC for the usual cases:

  * county-grid roads and their crossings - the grid is fitted from the roads themselves, so "425 East" has
    a longitude even where the map has no road of that name;
  * rural addresses, which on such a grid are distances from the county's origin (7371 North = 7.371 miles north);
  * crossings of named streets, and named landmarks.

Street addresses in town cannot be worked out from road shapes alone. Those go to OpenStreetMap's public
search service (Nominatim) when `online` is on: at most one request a second, answers cached for good.

Every answer says how exact it is: address, intersection, block, place (a landmark) or street (somewhere
along that street).
"""
from __future__ import annotations

import difflib
import json
import logging
import math
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("scanner.geo")

LAT0 = 39.61
MX, MY = 111320.0 * math.cos(math.radians(LAT0)), 110540.0      # metres per degree of longitude / latitude
DIRS = {"north": "N", "south": "S", "east": "E", "west": "W", "n": "N", "s": "S", "e": "E", "w": "W"}
DIR_WORD = {"N": "north", "S": "south", "E": "east", "W": "west"}
TYPES = {"street": "street", "st": "street", "road": "road", "rd": "road", "avenue": "avenue", "ave": "avenue",
         "drive": "drive", "dr": "drive", "lane": "lane", "ln": "lane", "court": "court", "ct": "court",
         "boulevard": "boulevard", "blvd": "boulevard", "way": "way", "circle": "circle", "cir": "circle",
         "place": "place", "pl": "place", "pike": "pike", "trail": "trail", "parkway": "parkway", "pkwy": "parkway"}
ORDINALS = {"first": "1st", "second": "2nd", "third": "3rd", "fourth": "4th", "fifth": "5th", "sixth": "6th",
            "seventh": "7th", "eighth": "8th", "ninth": "9th", "tenth": "10th", "eleventh": "11th",
            "twelfth": "12th", "thirteenth": "13th", "fourteenth": "14th", "fifteenth": "15th", "sixteenth": "16th"}
NO_LOCATION = re.compile(r"\b(not given|unknown|unclear|no location|not stated|unspecified|none given)\b", re.I)
POI_STOP = {"the", "of", "and", "at", "in", "a", "inc", "llc", "co", "company"}
RANK = {"address": 5, "intersection": 4, "block": 3, "place": 2, "street": 1}
NOMINATIM = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "self-hosted scanner website incident map"


def _xy(lat: float, lon: float) -> tuple[float, float]:
    return lon * MX, lat * MY


def _ll(x: float, y: float) -> tuple[float, float]:
    return y / MY, x / MX


def _seg_point(p, a, b):
    """Closest point to p on segment a-b, and its distance."""
    ax, ay, bx, by = a[0], a[1], b[0], b[1]
    dx, dy = bx - ax, by - ay
    d2 = dx * dx + dy * dy
    t = 0.0 if d2 == 0 else max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / d2))
    q = (ax + t * dx, ay + t * dy)
    return q, math.hypot(p[0] - q[0], p[1] - q[1])


def _seg_seg(a, b, c, d):
    """Closest approach of segments a-b and c-d: (distance, point)."""
    r = (b[0] - a[0], b[1] - a[1])
    s = (d[0] - c[0], d[1] - c[1])
    den = r[0] * s[1] - r[1] * s[0]
    if den:
        t = ((c[0] - a[0]) * s[1] - (c[1] - a[1]) * s[0]) / den
        u = ((c[0] - a[0]) * r[1] - (c[1] - a[1]) * r[0]) / den
        if 0 <= t <= 1 and 0 <= u <= 1:
            return 0.0, (a[0] + t * r[0], a[1] + t * r[1])
    best = (1e18, a)
    for p, (e, f) in ((a, (c, d)), (b, (c, d)), (c, (a, b)), (d, (a, b))):
        q, dist = _seg_point(p, e, f)
        if dist < best[0]:
            best = (dist, ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2))
    return best


class Way:
    __slots__ = ("pts", "box", "home", "name", "length")

    def __init__(self, pts, home: bool, name: str):
        self.pts = pts
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        self.box = (min(xs), min(ys), max(xs), max(ys))
        self.home, self.name = home, name
        self.length = sum(math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(len(pts) - 1))


def _near_boxes(a: Way, b: Way, pad: float) -> bool:
    return not (a.box[2] + pad < b.box[0] or b.box[2] + pad < a.box[0] or a.box[3] + pad < b.box[1] or b.box[3] + pad < a.box[1])


def norm_words(s: str) -> list[str]:
    """Lower-case words with radio/map spelling differences ironed out; routes become one token (sr-3, us-52)."""
    s = s.lower().replace("&", " and ").replace("’", "'")
    s = re.sub(r"(\d),(\d{3})\b", r"\1\2", s)                   # 10,000 -> 10000
    s = re.sub(r"'s\b", "s", s)
    s = re.sub(r"[^a-z0-9\- ]+", " ", s)
    s = re.sub(r"\b(?:indiana\s+)?(?:state\s+(?:road|route|highway)|st\s+rd|state\s+rd|base\s+road|s\s*r|in)[\s\-]*(\d{1,3})\b", r"sr-\1", s)
    s = re.sub(r"\b(?:u\s*s|u\s+s)(?:\s+(?:highway|route|hwy))?[\s\-]*(\d{1,3})\b", r"us-\1", s)
    s = re.sub(r"\b(?:interstate|i)[\s\-]*(\d{2})\b", r"i-\1", s)
    s = re.sub(r"\b(?:highway|hwy|route)\s+(\d{1,3})\b", r"hwy-\1", s)
    s = re.sub(r"\b(?:county\s+(?:road|rd)|co\s+rd|cr)\b", " ", s)
    out = []
    for w in s.split():
        out.append(ORDINALS.get(w, w))
    return out


class Geocoder:
    def __init__(self, base_dir: Path, cache_get: Optional[Callable[[str], Optional[str]]] = None,
                 cache_put: Optional[Callable[[str, str], None]] = None, online: bool = True,
                 area=None, public_url: str = ""):
        self.online = online
        self.area_name = getattr(area, "name", "") or ""
        self.state = getattr(area, "state", "") or ""
        self.main_town = getattr(area, "main_town", "") or ""
        self.user_agent = f"{public_url} scanner incident map" if public_url else USER_AGENT
        # words that only say "here" and are dropped from a spoken location
        here = [re.escape(w.lower()) for w in (self.area_name, self.state) if w]
        self._here = re.compile(r"\b(" + "|".join(here) + r")\b(?!\s+(road|line))", re.I) if here else None
        self._cache_get, self._cache_put = cache_get, cache_put
        self._mem: dict[str, str] = {}
        self._net_lock = threading.Lock()
        self._last_net = 0.0
        self.ready = False
        self.grid: dict[tuple[int, str], list[Way]] = {}
        self.routes: dict[str, list[Way]] = {}
        self.named: dict[str, list[tuple[str, str, Way]]] = {}      # core -> (direction, type, way)
        self.places: dict[str, tuple[float, float, float]] = {}      # name -> x, y, radius
        self.pois: list[tuple[set, str, float, float, bool]] = []
        self.addresses: dict[tuple[str, str], list[tuple[float, float]]] = {}
        self.route_numbers: dict[str, str] = {}                      # "44" -> "sr-44"
        self.fit_lon = self.fit_lat = None                           # (origin, metres per grid unit)
        self.city_lon = self.city_lat = None                         # the same for the main town's house numbers
        self._city_pts: list[tuple[str, int, float, float]] = []
        self.bbox = tuple(getattr(area, "bbox", None) or (-90.0, -180.0, 90.0, 180.0))
        self.centre = _xy(getattr(area, "lat", 0.0) or 0.0, getattr(area, "lon", 0.0) or 0.0)   # until the main town is found
        geo_file = Path(getattr(area, "geo_file", "") or "data/osm/area_geo.json")
        try:
            self._load(json.loads((geo_file if geo_file.is_absolute() else base_dir / geo_file).read_text(encoding="utf-8")))
            self.ready = True
        except (OSError, ValueError, KeyError) as e:
            log.warning("map lookup is off: %s (run tools/fetch_osm_geo.py)", e)

    # ------------------------------------------------------------------ loading
    def _load(self, d: dict) -> None:
        self.bbox = tuple(d.get("bbox") or self.bbox)
        ring = self._stitch(d.get("boundary") or [])
        pts_all = [p for piece in d.get("boundary") or [] for p in piece]
        if pts_all:
            box = (min(p[0] for p in pts_all), min(p[1] for p in pts_all), max(p[0] for p in pts_all), max(p[1] for p in pts_all))
        else:
            box = self.bbox

        def in_home(lat: float, lon: float) -> bool:
            if not (box[0] <= lat <= box[2] and box[1] <= lon <= box[3]):
                return False
            if not ring:
                return True
            inside, j = False, len(ring) - 1
            for i in range(len(ring)):
                (yi, xi), (yj, xj) = ring[i], ring[j]
                if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
                    inside = not inside
                j = i
            return inside

        self.in_home = in_home
        for r in d["roads"]:
            ll = r["pts"]
            if len(ll) < 2:
                continue
            mid = ll[len(ll) // 2]
            way = Way([_xy(a, b) for a, b in ll], in_home(mid[0], mid[1]), r["name"] or r["ref"])
            for ref in re.split(r"\s*;\s*", r.get("ref") or ""):
                m = re.fullmatch(r"(SR|US|I)\s*(\d+)", ref.strip())
                if m:
                    key = f"{m.group(1).lower()}-{m.group(2)}"
                    self.routes.setdefault(key, []).append(way)
                    if way.home:
                        self.route_numbers.setdefault(m.group(2), key)
            for name in [r["name"], *r.get("alt", [])]:
                for part in re.split(r"\s*;\s*", name or ""):
                    self._index_name(part, way)
        for p in d["places"]:
            rad = {"city": 6000, "town": 4500, "village": 2500}.get(p["type"], 2000)
            x, y = _xy(p["lat"], p["lon"])
            key = " ".join(norm_words(p["name"]))
            # two places can share a name: the one nearest the centre of the area wins
            if key not in self.places or math.hypot(x - self.centre[0], y - self.centre[1]) < math.hypot(
                    self.places[key][0] - self.centre[0], self.places[key][1] - self.centre[1]):
                self.places[key] = (x, y, rad)
        seat = " ".join(norm_words(self.main_town))
        if seat and seat in self.places:
            self.centre = self.places[seat][:2]
        for p in d["pois"]:
            for name in [p["name"], *p.get("alt", [])]:
                toks = {w for w in norm_words(name) if w not in POI_STOP}
                if toks:
                    x, y = _xy(p["lat"], p["lon"])
                    self.pois.append((toks, p["name"], x, y, in_home(p["lat"], p["lon"])))
        for a in d.get("addresses", []):
            ref = self._road_ref(norm_words(a["street"]))
            if ref and ref[0] == "named":
                x, y = _xy(a["lat"], a["lon"])
                self.addresses.setdefault((a["n"].strip().lower(), ref[1]), []).append((x, y))
                if a["n"].strip().isdigit() and ref[2] and math.hypot(x - self.centre[0], y - self.centre[1]) < 4000:
                    self._city_pts.append((ref[2], int(a["n"]), x, y))
        self._fit_grid()
        self.city_lon = self._line([(n if d == "E" else -n, x) for d, n, x, _ in self._city_pts if d in "EW"], 150)
        self.city_lat = self._line([(n if d == "N" else -n, y) for d, n, _, y in self._city_pts if d in "NS"], 150)

    @staticmethod
    def _stitch(pieces: list) -> list:
        """Join the boundary's pieces end to end into one ring ([] if they do not close up)."""
        pieces = [list(p) for p in pieces if len(p) > 1]
        if not pieces:
            return []
        ring = pieces.pop(0)
        while pieces:
            for i, p in enumerate(pieces):
                if p[0] == ring[-1]:
                    ring += p[1:]
                elif p[-1] == ring[-1]:
                    ring += p[-2::-1]
                elif p[-1] == ring[0]:
                    ring = p[:-1] + ring
                elif p[0] == ring[0]:
                    ring = p[:0:-1] + ring
                else:
                    continue
                pieces.pop(i)
                break
            else:
                return []
        return ring

    def _index_name(self, name: str, way: Way) -> None:
        ref = self._road_ref(norm_words(name), indexing=True)
        if not ref:
            return
        if ref[0] == "grid":
            if way.home:                # other counties number from their own centre
                self.grid.setdefault((ref[1], ref[2]), []).append(way)
        elif ref[0] == "named":
            self.named.setdefault(ref[1], []).append((ref[2], ref[3], way))

    @staticmethod
    def _line(pts: list[tuple[float, float]], tol: float, least: int = 3):
        """Least-squares straight line through (number, metres) points, dropping the ones that sit off it."""
        pts = sorted(set(pts))
        a = b = 0.0
        for _ in range(3):
            n = len(pts)
            sx, sy = sum(p[0] for p in pts), sum(p[1] for p in pts)
            sxx, sxy = sum(p[0] * p[0] for p in pts), sum(p[0] * p[1] for p in pts)
            den = n * sxx - sx * sx
            if n < least or not den:
                return None
            b = (n * sxy - sx * sy) / den
            a = (sy - b * sx) / n
            keep = [p for p in pts if abs(a + b * p[0] - p[1]) < tol]      # a wrongly named road is no evidence
            if len(keep) == n:
                break
            pts = keep
        return (a, b) if b > 0 else None

    def _fit_grid(self) -> None:
        """Longitude of every "nnn East/West" road and latitude of every "nnn North/South" road as a straight-line
        function of the road number, fitted from the county's own roads that carry such names."""
        def fit(axis_dirs: str, coord: int):
            pts = []
            for (num, d), ways in self.grid.items():
                if d not in axis_dirs:
                    continue
                vals = sorted(p[coord] for w in ways for p in w.pts)
                pts.append((num if d == axis_dirs[0] else -num, vals[len(vals) // 2]))
            return self._line(pts, 400, 6)
        self.fit_lon = fit("EW", 0)     # x metres for a road numbered n East (+) or West (-)
        self.fit_lat = fit("NS", 1)

    # ------------------------------------------------------------------ parsing
    def _road_ref(self, words: list[str], indexing: bool = False):
        """('grid', number, 'E') | ('route', 'sr-3') | ('named', core, direction, type) | None"""
        w = [x for x in words if x]
        if not w:
            return None
        lead = ""
        if len(w) > 1 and w[0] in DIRS and not (len(w) == 2 and w[1] in TYPES):
            lead = DIRS[w[0]]
            rest = w[1:]
        else:
            rest = w[:]
        if len(rest) == 2 and rest[0].isdigit() and rest[1] in DIRS and len(rest[0]) <= 4:
            return ("grid", int(rest[0]), DIRS[rest[1]], lead)
        if not lead and len(w) == 2 and w[0].isdigit() and w[1] in DIRS:
            return ("grid", int(w[0]), DIRS[w[1]], "")
        old = bool(rest and rest[0] == "old")
        body = rest[1:] if old else rest
        if len(body) == 1:
            tok = body[0]
            m = re.fullmatch(r"(sr|us|i|hwy)-(\d+)", tok)
            num = m.group(2) if m else (tok if tok.isdigit() else "")
            key = ""
            if m and m.group(1) != "hwy" and f"{m.group(1)}-{num}" in self.routes:
                key = f"{m.group(1)}-{num}"
            elif num and not indexing:
                key = self.route_numbers.get(num, "")       # "East 44", "County 52", "Highway 3"
            if key and not old:
                return ("route", key, lead)
            if key and old:
                return ("named", "old " + key, lead, "")
        if indexing and old and len(body) >= 1 and re.fullmatch(r"(sr|us)-\d+", body[-1]):
            return ("named", "old " + body[-1], lead, "")
        kind = ""
        if len(rest) > 1 and rest[-1] in TYPES:
            kind, rest = TYPES[rest[-1]], rest[:-1]
        core = " ".join(rest)
        if not core or core.isdigit() or core in DIRS:
            return None
        return ("named", core, lead, kind)

    def _ways(self, ref, town=None) -> list[Way]:
        if ref[0] == "grid":
            return list(self.grid.get((ref[1], ref[2]), []))
        if ref[0] == "route":
            ways = self.routes.get(ref[1], [])
        else:
            entries = self.named.get(ref[1])
            if not entries:
                close = difflib.get_close_matches(ref[1], list(self.named), n=1, cutoff=0.88) if len(ref[1]) > 5 else []
                entries = self.named.get(close[0], []) if close else []
                if ref[3]:
                    entries = [e for e in entries if e[1] == ref[3]]    # a near-miss name must at least be the same kind
            for test in (lambda e: (not ref[3] or e[1] == ref[3]) and (not ref[2] or e[0] == ref[2]),
                         lambda e: not ref[3] or e[1] == ref[3] or not e[1], lambda e: True):
                picked = [e for e in entries if test(e)]
                if picked:
                    break
            else:
                picked = []
            ways = [e[2] for e in picked]
        if town:
            tx, ty, rad = town
            for reach in (rad, rad * 1.75):
                near = [w for w in ways if any(math.hypot(p[0] - tx, p[1] - ty) <= reach for p in w.pts)]
                if near:
                    return near
            if ref[0] == "named":
                return []               # a street of that name in some other town is not the one meant
        return list(ways)

    def _prefer(self, pts: list[tuple[float, float]], town) -> Optional[tuple[float, float]]:
        """Of several candidate points pick the one in the named town, else in the county nearest its main town."""
        if not pts:
            return None
        cx, cy = (town[0], town[1]) if town else self.centre

        def score(p):
            lat, lon = _ll(*p)
            return (0 if self.in_home(lat, lon) or town else 1, math.hypot(p[0] - cx, p[1] - cy))
        return min(pts, key=score)

    def _crossing(self, a, b, town) -> Optional[tuple[float, float]]:
        wa, wb = self._ways(a, town), self._ways(b, town)
        hits = []
        for u in wa:
            for v in wb:
                if u is v or not _near_boxes(u, v, 60):
                    continue
                best = (1e18, None)
                for i in range(len(u.pts) - 1):
                    for j in range(len(v.pts) - 1):
                        dist, p = _seg_seg(u.pts[i], u.pts[i + 1], v.pts[j], v.pts[j + 1])
                        if dist < best[0]:
                            best = (dist, p)
                if best[0] <= 45:
                    hits.append(best[1])
        if hits:
            return self._prefer(hits, town)
        if a[0] == "grid" and b[0] == "grid":
            return self._grid_point(a, b)
        for g, other in ((a, wb), (b, wa)):
            # the map has no road of that number meeting it: use where the grid line itself crosses
            if g[0] == "grid" and other:
                c = self._grid_coord(g[1], g[2])
                p = self._at_coord([w for w in other if w.home] or other, c[0], c[1], self.centre) if c else None
                if p:
                    return p
        return None

    def _grid_coord(self, num: float, d: str) -> Optional[tuple[int, float]]:
        """(axis, metres): axis 0 = x for East/West numbers, 1 = y for North/South."""
        f = self.fit_lon if d in "EW" else self.fit_lat
        if not f:
            return None
        return (0 if d in "EW" else 1), f[0] + f[1] * (num if d in "EN" else -num)

    def _grid_point(self, a, b) -> Optional[tuple[float, float]]:
        ca, cb = self._grid_coord(a[1], a[2]), self._grid_coord(b[1], b[2])
        if not ca or not cb or ca[0] == cb[0]:
            return None
        xy = [0.0, 0.0]
        xy[ca[0]], xy[cb[0]] = ca[1], cb[1]
        return xy[0], xy[1]

    @staticmethod
    def _at_coord(ways: list[Way], axis: int, value: float, hint=None) -> Optional[tuple[float, float]]:
        """Where these roads cross x=value (axis 0) or y=value (axis 1)."""
        hits = []
        for w in ways:
            for i in range(len(w.pts) - 1):
                p, q = w.pts[i], w.pts[i + 1]
                lo, hi = p[axis], q[axis]
                if (lo - value) * (hi - value) <= 0 and lo != hi:
                    t = (value - lo) / (hi - lo)
                    hits.append((p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1])))
        if not hits:
            return None
        if hint:
            return min(hits, key=lambda h: math.hypot(h[0] - hint[0], h[1] - hint[1]))
        return hits[0]

    @staticmethod
    def _nearest_on(ways: list[Way], p) -> tuple[Optional[tuple[float, float]], float]:
        best = (None, 1e18)
        for w in ways:
            for i in range(len(w.pts) - 1):
                q, dist = _seg_point(p, w.pts[i], w.pts[i + 1])
                if dist < best[1]:
                    best = (q, dist)
        return best

    def _address(self, number: int, words: list[str], town, block: bool, online: bool):
        """A house number (or block) on a road. Returns (point, precision, how) or None."""
        ref = self._road_ref(words)
        if not ref:
            return None
        lead = ref[3] if ref[0] == "grid" else ref[2]
        label = ref[1].upper().replace("-", " ") if ref[0] == "route" else ""
        if block:
            number += 50
        exact = "block" if block else "address"
        units = number / 10.0                       # 7371 -> 737.1 on the same scale as road "700"
        if ref[0] == "grid":
            # the road's own number fixes one coordinate, the house number the other
            across = self._grid_coord(ref[1], ref[2])
            if not across:
                return None
            sides = [lead] if lead and (lead in "NS") != (ref[2] in "NS") else (["N", "S"] if ref[2] in "EW" else ["E", "W"])
            ways = self._ways(ref)
            found = []
            for side in sides:
                along = self._grid_coord(units, side)
                xy = [0.0, 0.0]
                xy[across[0]], xy[along[0]] = across[1], along[1]
                snap, dist = self._nearest_on(ways, xy) if ways else (None, 1e18)
                found.append((dist, snap if dist < 500 else tuple(xy), side))
            found.sort(key=lambda f: f[0])
            if len(sides) == 2 and (not ways or found[0][0] > 500):
                return None                         # no "North"/"South" said and the road does not settle it
            return found[0][1], exact, f"grid road {ref[1]} {ref[2]}, {units:g} {found[0][2]}"
        ways = self._ways(ref, town)
        if ref[0] == "named":
            pts = self.addresses.get((str(number - 50 if block else number), ref[1]))
            if pts and not block:
                p = self._prefer(pts, town)
                return p, "address", "mapped address"
        if ref[0] == "named" and online and self.online:
            hit = self._nominatim_address(number - 50 if block else number, words, town)
            if hit:
                return hit[0], ("block" if block else hit[1]), "OpenStreetMap search"
        if not ways:
            return None
        home = [w for w in ways if w.home] or ways
        label = label or home[0].name
        cx, cy = self.centre
        in_city = [w for w in home if any(math.hypot(q[0] - cx, q[1] - cy) < 3000 for q in w.pts)]
        if lead and ref[0] == "named" and in_city and (town is None or town[:2] == self.centre):
            # the main town numbers its houses by the block, not by the county mile: use the town's own scale
            f = self.city_lon if lead in "EW" else self.city_lat
            if f:
                axis, value = (0 if lead in "EW" else 1), f[0] + f[1] * (number if lead in "EN" else -number)
                p = self._at_coord(in_city, axis, value, self.centre)
                if p and math.hypot(p[0] - cx, p[1] - cy) < 4000:
                    return p, "block", f"house numbering along {label}"
        if lead and (ref[0] == "route" or number >= 1000 or not town) and not (town and in_city and number < 1000):
            # rural numbering follows the county grid whatever the road is called
            along = self._grid_coord(units, lead)
            if along:
                p = self._at_coord(home, along[0], along[1], self.centre)
                if p:
                    return p, exact, f"{units:g} {lead} along {label}"
        if ref[0] == "route":
            return None                             # a highway without a usable number is too long to pin
        return self._street(home, town)

    def _street(self, ways: list[Way], town):
        """A street we know but cannot measure along: its middle, marked approximate. Only when that says
        something - a short street, or one inside the named town - and it is not a name found in several places."""
        if not ways:
            return None
        mids = [w.pts[len(w.pts) // 2] for w in ways]
        near = self._prefer(mids, town)
        spread = max(math.hypot(m[0] - near[0], m[1] - near[1]) for m in mids)
        total = sum(w.length for w in ways)
        local = all(w.home for w in ways) or town is not None
        if (total < 2500 or (town and spread < 3000)) and local and spread < 6000:
            return near, "street", f"somewhere on {ways[0].name}"
        return None

    # ------------------------------------------------------------------ online fallback
    def _cached(self, key: str) -> Optional[str]:
        if key in self._mem:
            return self._mem[key]
        if self._cache_get:
            try:
                v = self._cache_get(key)
            except Exception:  # noqa: BLE001
                v = None
            if v is not None:
                self._mem[key] = v
            return v
        return None

    def _store(self, key: str, value: str) -> None:
        self._mem[key] = value
        if self._cache_put:
            try:
                self._cache_put(key, value)
            except Exception:  # noqa: BLE001
                log.debug("geocode cache write failed", exc_info=True)

    def _nominatim(self, query: str) -> list[dict]:
        key = "nominatim:" + query.lower()
        cached = self._cached(key)
        if cached is not None:
            try:
                return json.loads(cached)
            except ValueError:
                return []
        s, w, n, e = self.bbox
        url = NOMINATIM + "?" + urllib.parse.urlencode({
            "format": "jsonv2", "limit": 5, "countrycodes": "us", "addressdetails": 0, "q": query,
            "viewbox": f"{w},{n},{e},{s}", "bounded": 1})
        with self._net_lock:                        # the service allows one request a second
            wait = 1.2 - (time.monotonic() - self._last_net)
            if wait > 0:
                time.sleep(wait)
            try:
                req = urllib.request.Request(url, headers={"User-Agent": self.user_agent, "Accept-Language": "en"})
                with urllib.request.urlopen(req, timeout=12) as r:
                    data = json.loads(r.read().decode("utf-8"))
            except Exception as ex:  # noqa: BLE001 - offline is normal; try again another time (not cached)
                log.info("online address lookup failed: %s", ex)
                return []
            finally:
                self._last_net = time.monotonic()
        out = [{"lat": float(x["lat"]), "lon": float(x["lon"]), "category": x.get("category", ""),
                "type": x.get("type", ""), "name": x.get("display_name", "")[:200]}
               for x in data if isinstance(x, dict) and "lat" in x]
        self._store(key, json.dumps(out))
        return out

    def _town_name(self, town) -> str:
        for name, t in self.places.items():
            if t is town or t == town:
                return name.title()
        return ""

    def _nominatim_address(self, number: int, words: list[str], town):
        street = " ".join(w.replace("sr-", "State Road ").replace("us-", "US ") for w in words)
        where = self._town_name(town) if town else self.area_name
        if not town:
            ref = self._road_ref(words)
            cx, cy = self.centre
            if ref and any(math.hypot(q[0] - cx, q[1] - cy) < 3000 for w in self._ways(ref) for q in w.pts):
                where = self.main_town or where      # no town said: the main town is the usual meaning
        for hit in self._nominatim(", ".join(x for x in (f"{number} {street}", where, self.state) if x)):
            if not (self.bbox[0] <= hit["lat"] <= self.bbox[2] and self.bbox[1] <= hit["lon"] <= self.bbox[3]):
                continue
            # a house or a point interpolated along the street counts; a bare street or town does not
            if hit["category"] in ("place", "building") and hit["type"] in ("house", "yes", "residential", "apartments", "house_number"):
                return _xy(hit["lat"], hit["lon"]), "address"
            if hit["category"] == "building" or (str(number) in hit["name"].split(",")[0] and hit["category"] != "highway"):
                return _xy(hit["lat"], hit["lon"]), "address"
        return None

    # ------------------------------------------------------------------ landmarks
    def _poi(self, words: list[str], town):
        q = {w for w in words if w not in POI_STOP}
        if not q or all(w.isdigit() for w in q):
            return None
        scored = []
        for toks, name, x, y, home in self.pois:
            common = q & toks
            if not common:
                continue
            jac = len(common) / len(q | toks)
            subset = q <= toks and (len(q) >= 2 or len(toks) <= 2)
            if jac >= 0.6 or subset:
                scored.append((jac + (0.3 if subset else 0), name, (x, y), home))
        if not scored:
            return None
        top = max(s[0] for s in scored)
        best = [s for s in scored if s[0] >= top - 0.05]
        if town:
            near = [s for s in best if math.hypot(s[2][0] - town[0], s[2][1] - town[1]) <= town[2] * 1.5]
            if not near and len(best) > 1:
                return None
            best = near or best
        pick = self._prefer([s[2] for s in best], town)
        name = next(s[1] for s in best if s[2] == pick)
        return pick, "place", f"landmark: {name}"

    # ------------------------------------------------------------------ the lookup
    def _town(self, words: list[str]):
        return self.places.get(" ".join(words))

    def _phrase(self, words: list[str], town, online: bool):
        """One phrase with no commas. Returns (point, precision, how) or None."""
        if not words:
            return None
        text = " ".join(words)
        m = re.fullmatch(r"(.+?) between (.+?) and (.+)", text)
        if m:
            a, b, c = (self._road_ref(m.group(i).split()) for i in (1, 2, 3))
            if a and b and c:
                p, q = self._crossing(a, b, town), self._crossing(a, c, town)
                if p and q:
                    return ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2), "block", "between two crossings"
                if p or q:
                    return (p or q), "intersection", "one end of a stretch"
        results = []
        for sep in (" and ", " at ", " near ", " by ", " just past ", " north of ", " south of ", " east of ", " west of ",
                    " off of ", " off ", " to "):
            if sep in f" {text} ":
                left, _, right = text.partition(sep.strip() if text.startswith(sep.strip() + " ") else sep)
                lw, rw = left.split(), right.split()
                if not lw or not rw:
                    continue
                a, b = self._road_ref(self._strip_number(lw)), self._road_ref(rw)
                if a and b:
                    p = self._crossing(a, b, town)
                    if p:
                        exact = sep in (" and ", " at ")
                        results.append((p, "intersection" if exact else "block", "crossing" if exact else f"{sep.strip()} a crossing"))
                        break
                for part in (lw, rw):
                    r = self._single(part, town, online)
                    if r:
                        results.append(r)
                break
        else:
            # "900 West 200 South": two grid roads said one after the other
            if len(words) == 4:
                a, b = self._road_ref(words[:2]), self._road_ref(words[2:])
                if a and b and a[0] == b[0] == "grid" and (a[2] in "EW") != (b[2] in "EW") and self._ways(a) and self._ways(b):
                    p = self._crossing(a, b, town)
                    if p:
                        return p, "intersection", "grid crossing"
            r = self._single(words, town, online)
            if r:
                results.append(r)
        return max(results, key=lambda r: RANK[r[1]]) if results else None

    @staticmethod
    def _strip_number(words: list[str]) -> list[str]:
        """'334 north main street' -> the road part, so "334 North Main Street at ..." can still name a crossing."""
        if len(words) > 2 and words[0].isdigit() and len(words[0]) <= 5 and not (len(words) == 2 and words[1] in DIRS):
            rest = words[2:] if words[1] == "block" else words[1:]
            if rest and rest[0] == "of":
                rest = rest[1:]
            if len(rest) >= 2 and not (len(rest) == 1):
                return rest
        return words

    def _single(self, words: list[str], town, online: bool):
        m = re.fullmatch(r"(\d{1,5})(?: block)?(?: of)? (.+)", " ".join(words))
        if m and not (len(words) == 2 and words[1] in DIRS):
            block = " block" in " ".join(words[:3])
            rest = m.group(2).split()
            # "425 East" alone is a road, not house 425 on "East"
            if not (len(rest) == 1 and rest[0] in DIRS):
                r = self._address(int(m.group(1)), rest, town, block, online)
                if r:
                    return r
        r = self._poi(words, town)
        if r:
            return r
        ref = self._road_ref(words)
        if ref and ref[0] == "named":
            ways = self._ways(ref, town)
            return self._street([w for w in ways if w.home] or ways, town)
        return None

    def locate(self, text: str, online: bool = True) -> Optional[dict]:
        """{'lat', 'lon', 'precision', 'how'} for a spoken location, or None when it cannot be placed."""
        if not self.ready or not text or NO_LOCATION.search(text):
            return None
        text = re.sub(r"\([^)]*\)", " ", text)
        text = re.sub(r"(\d),(\d{3})\b", r"\1\2", text)              # 10,000 block -> 10000 block
        text = re.sub(r"\b(apartment|apt|unit|lot|room|suite|ste)\s*#?\s*[\w\-]+", " ", text, flags=re.I)
        text = re.sub(r"\b(eastbound|westbound|northbound|southbound|area|entrance|intersection of|corner of|the)\b", " ", text, flags=re.I)
        if self._here:
            text = self._here.sub(" ", text)
        segs = [norm_words(s) for s in re.split(r"[,;]", text)]
        segs = [s for s in segs if s]
        town = None
        kept = []
        for s in segs:
            t = self._town(s)
            if t:
                town = town or t
                continue
            # "... in Arlington", "... near Carthage" at the end of a phrase
            for n in (2, 1):
                if len(s) > n + 1 and s[-n - 1] in ("in", "near", "of", "outside", "at") and self._town(s[-n:]):
                    town = town or self._town(s[-n:])
                    s = s[:-n - 1]
                    break
            else:
                for n in (2, 1):
                    if len(s) > n + 1 and self._town(s[-n:]) and s[-n - 1] in TYPES:
                        town = town or self._town(s[-n:])      # "403 North Oxford Street Milroy"
                        s = s[:-n]
                        break
            kept.append(s)
        # "State Road 44, 6900 block": the number said after the road
        for i, s in enumerate(kept):
            if len(s) == 2 and s[0].isdigit() and s[1] == "block" and len(kept) > 1:
                other = kept[i - 1] if i else kept[1]
                merged = s + other
                kept = [k for k in kept if k is not s and k is not other] + [merged]
                break
        results = []
        if len(kept) >= 2:
            r = self._phrase(kept[0] + ["and"] + kept[1], town, online) if len(kept) == 2 and all(
                self._road_ref(k) and self._road_ref(k)[0] == "grid" for k in kept) else None
            if r:
                results.append(r)
        if not results:
            for s in kept:
                r = self._phrase(s, town, online)
                if r:
                    results.append(r)
        if not results:
            return None
        p, precision, how = max(results, key=lambda r: RANK[r[1]])
        lat, lon = _ll(*p)
        if not (self.bbox[0] <= lat <= self.bbox[2] and self.bbox[1] <= lon <= self.bbox[3]):
            return None
        return {"lat": round(lat, 5), "lon": round(lon, 5), "precision": precision, "how": how}
