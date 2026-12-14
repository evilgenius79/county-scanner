"""Alerts to visitors' phones and browsers (Web Push).

A visitor turns alerts on at /alerts and chooses the kinds of incident, how serious, and optionally the towns.
The browser's push subscription and those choices are all that is stored - no name, number or address.
A sweep every 30 seconds sends each new significant incident once, to the subscribers whose choices it fits.
"""
from __future__ import annotations

import base64
import json
import logging
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

log = logging.getLogger("scanner.push")

# the choices on the alerts page -> the incident categories they cover
TYPES: dict[str, tuple[str, tuple[str, ...]]] = {
    "fire": ("Fires", ("fire",)),
    "crash": ("Crashes", ("crash",)),
    "police": ("Police incidents", ("law_enforcement",)),
    "medical": ("Medical calls", ("medical",)),
    "weather": ("Weather and hazards", ("weather", "hazard")),
    "other": ("Everything else", ("welfare_check", "alarm", "traffic_stop", "other")),
}
DEFAULT_TYPES = ["fire", "crash", "police", "weather"]
_KIND = {cat: kind for kind, (_, cats) in TYPES.items() for cat in cats}       # incident category -> choice
_NO_PLACE = re.compile(r"\b(not given|unknown|unclear|no location)\b", re.I)   # a location that says nothing

# towns offered on the alerts page (name, lat, lon, radius km); positions are refreshed from the map data
TOWNS: list[tuple[str, float, float, float]] = []      # set in config.yaml (area.towns)

# only real browser push services are accepted as endpoints, so the server can never be pointed elsewhere
_PUSH_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com", ".push.services.mozilla.com",
               ".push.apple.com", ".notify.windows.com")
_B64 = re.compile(r"^[A-Za-z0-9_\-+/=]{16,200}$")


def _unb64(s: str) -> bytes:
    s = s.replace("+", "-").replace("/", "_").rstrip("=")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def valid_subscription(sub: Any) -> Optional[dict]:
    """The three fields of a browser push subscription, or None when it is not one."""
    if not isinstance(sub, dict):
        return None
    endpoint, keys = sub.get("endpoint"), sub.get("keys")
    if not isinstance(endpoint, str) or not isinstance(keys, dict) or len(endpoint) > 1000:
        return None
    try:
        u = urlparse(endpoint)
    except ValueError:
        return None
    host = (u.hostname or "").lower()
    if u.scheme != "https" or u.port not in (None, 443) or not any(
            host == h or (h.startswith(".") and host.endswith(h)) for h in _PUSH_HOSTS):
        return None
    p256dh, auth = keys.get("p256dh"), keys.get("auth")
    if not (isinstance(p256dh, str) and isinstance(auth, str) and _B64.match(p256dh) and _B64.match(auth)):
        return None
    try:                        # a browser's key is an uncompressed P-256 point, its secret 16 bytes
        from cryptography.hazmat.primitives.asymmetric import ec
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), _unb64(p256dh))
        if len(_unb64(auth)) != 16:
            return None
    except Exception:  # noqa: BLE001 - not a key
        return None
    return {"endpoint": endpoint, "p256dh": p256dh, "auth": auth}


def clean_prefs(prefs: Any, towns: list[str]) -> dict:
    """A visitor's choices, reduced to what the server understands."""
    prefs = prefs if isinstance(prefs, dict) else {}
    types = [t for t in prefs.get("types", []) if t in TYPES] if isinstance(prefs.get("types"), list) else []
    chosen = [t for t in prefs.get("towns", []) if t in towns] if isinstance(prefs.get("towns"), list) else []
    return {"types": types or list(DEFAULT_TYPES), "level": 3 if prefs.get("level") == 3 else 2, "towns": chosen}


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    x = math.radians(lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
    return 6371.0 * math.hypot(x, math.radians(lat2 - lat1))


class Pusher:
    def __init__(self, cfg, db, base_dir: Path, area=None, site_name: str = "Scanner", public_url: str = ""):
        self.cfg, self.db, self.site_name = cfg, db, site_name
        # the push services want an address for whoever runs the sender
        self.contact = cfg.contact or (public_url if public_url.startswith("https://") else "mailto:webmaster@example.org")
        self.ready = False
        self.error = ""
        self.public_key = ""
        self.sent = 0               # notifications delivered since the server started
        self.last_sent = 0.0
        self._vapid = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="push")
        self.towns = [(str(t[0]), float(t[1]), float(t[2]), float(t[3]) if len(t) > 3 else 2.5)
                      for t in (getattr(area, "towns", None) or TOWNS) if len(t) >= 3]
        geo_file = Path(getattr(area, "geo_file", "") or "data/osm/area_geo.json")
        self._load_towns(geo_file if geo_file.is_absolute() else base_dir / geo_file)
        if not cfg.enabled:
            return
        try:
            from cryptography.hazmat.primitives import serialization
            from py_vapid import Vapid02
            pem = db.setting_get("push_vapid_private")
            if pem:
                self._vapid = Vapid02.from_pem(pem.encode("ascii"))
            else:                   # first run: the site's own signing key, kept in the database from then on
                self._vapid = Vapid02()
                self._vapid.generate_keys()
                db.setting_put("push_vapid_private", self._vapid.private_pem().decode("ascii"))
            raw = self._vapid.public_key.public_bytes(serialization.Encoding.X962,
                                                      serialization.PublicFormat.UncompressedPoint)
            self.public_key = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
            self.ready = True
        except Exception as e:  # noqa: BLE001 - alerts are an extra; the site runs without them
            self.error = f"{type(e).__name__}: {e}"
            log.error("alerts are off: %s", self.error)

    def _load_towns(self, path: Path) -> None:
        try:
            places = {p["name"]: p for p in json.loads(path.read_text(encoding="utf-8")).get("places", [])}
        except (OSError, ValueError, KeyError, TypeError):
            return
        self.towns = [(n, places[n]["lat"], places[n]["lon"], r) if n in places else (n, la, lo, r)
                      for n, la, lo, r in self.towns]

    @property
    def town_names(self) -> list[str]:
        return [t[0] for t in self.towns]

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self.ready and self._thread is None:
            self._thread = threading.Thread(target=self._run, name="push-sweep", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _run(self) -> None:
        while not self._stop.wait(30.0):
            try:
                self.sweep()
            except Exception:  # noqa: BLE001 - the sweep must outlive one bad pass
                log.exception("alert sweep failed")

    # ------------------------------------------------------------------ matching
    def _towns_of(self, inc: dict) -> set[str]:
        """The towns an incident belongs to: named in its title or location, or pinned within the town."""
        text = f"{inc.get('title', '')} {inc.get('location', '')}".lower()
        found = {n for n in self.town_names if re.search(rf"\b{re.escape(n.lower())}\b", text)}
        if inc.get("lat") is not None and inc.get("lon") is not None:
            found |= {n for n, la, lo, r in self.towns if _km(inc["lat"], inc["lon"], la, lo) <= r}
        return found

    def wants(self, prefs: dict, inc: dict, towns: Optional[set[str]] = None) -> bool:
        if inc.get("severity", 0) < prefs.get("level", 2):
            return False
        kind = _KIND.get(inc.get("category"), "other")      # a category no choice names is "everything else"
        if kind not in prefs.get("types", []):
            return False
        chosen = prefs.get("towns") or []
        if not chosen:
            return True         # the whole county
        return bool((self._towns_of(inc) if towns is None else towns) & set(chosen))

    # ------------------------------------------------------------------ sending
    def _deliver(self, sub: dict, payload: dict, ttl: int) -> str:
        """One notification. 'ok'; 'gone' (the browser no longer has the subscription); 'refused' (the push
        service will not take it, or the keys cannot be used); 'later' (throttled, an outage, network trouble)."""
        import requests
        from pywebpush import WebPushException, webpush
        try:
            webpush({"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
                    data=json.dumps(payload, ensure_ascii=False), vapid_private_key=self._vapid,
                    vapid_claims={"sub": self.contact}, ttl=ttl, timeout=10, headers={"Urgency": "high"})
        except WebPushException as e:
            code = getattr(e.response, "status_code", None)
            if code in (404, 410):
                return "gone"
            log.warning("alert not delivered (%s): %s", code, str(e)[:160])
            return "refused" if code is not None and 400 <= code < 500 and code != 429 else "later"
        except requests.RequestException as e:      # network trouble on our side
            log.warning("alert not delivered: %s: %s", type(e).__name__, str(e)[:160])
            return "later"
        except Exception as e:  # noqa: BLE001 - keys that cannot be encrypted to: never going to work
            log.warning("alert not delivered: %s: %s", type(e).__name__, str(e)[:160])
            return "refused"
        return "ok"

    def _send(self, sub: dict, payload: dict, ttl: int) -> bool:
        """One notification to a stored subscription, with the bookkeeping: a subscription that is gone is
        removed, one that keeps being refused is dropped after ten tries, and a passing outage counts for nothing."""
        how = self._deliver(sub, payload, ttl)
        if how == "gone":                           # the visitor turned alerts off or removed the app
            self.db.push_sub_delete(sub["endpoint"])
        elif how == "refused":
            self.db.push_sub_result(sub["endpoint"], False)
        elif how == "ok":
            self.db.push_sub_result(sub["endpoint"], True)
        return how == "ok"

    def welcome(self, sub: dict) -> str:
        """The first notification to a new subscription. It tells the visitor alerts are on, and proves the
        subscription is a real one before it is stored. Returns 'ok', 'gone', 'refused' or 'later'."""
        if not self.ready:
            return "later"
        return self._deliver(sub, {"title": "Alerts are on", "tag": "welcome", "url": "/alerts",
                                   "body": "You will be told here when a serious incident is heard on the radio."},
                             300)

    def notification(self, inc: dict) -> dict:
        # the first sentence only: a notification is read at a glance, the rest is one tap away
        body = re.split(r"(?<=[.!?])\s", " ".join(str(inc.get("summary", "")).split()), maxsplit=1)[0]
        if len(body) > 180:
            body = body[:179].rsplit(" ", 1)[0] + "…"
        place = str(inc.get("location", "")).strip()
        if place and not _NO_PLACE.search(place) and place.split(",")[0].strip().lower() not in f"{inc.get('title', '')} {body}".lower():
            body = f"{place}. {body}" if body else place
        return {"title": str(inc.get("title", "")).strip() or "Incident heard on the radio",
                "body": (body + " " if body else "") + "Heard on the radio; details may be wrong.",
                "url": f"/i/{inc['id']}", "tag": f"inc-{inc['id']}"}

    def sweep(self) -> int:
        """Send every new incident that is due, once. Returns how many notifications went out."""
        if not self.ready:
            return 0
        now = time.time()
        total = 0
        # an incident waits a minute so the map lookup can place it before towns are matched
        for inc in self.db.incidents_to_push(now - self.cfg.max_age_minutes * 60, now - 60,
                                             self.cfg.min_severity, self.cfg.min_clips):
            if not self.db.incident_set_pushed(inc["id"], now, inc["severity"]):
                continue
            towns = self._towns_of(inc)
            subs = [s for s in self.db.push_subs_all() if self.wants(s["prefs"], inc, towns)]
            if inc.get("push_sev"):                 # announced before at a lower level: only those not yet told
                before = {**inc, "severity": inc["push_sev"]}
                subs = [s for s in subs if not self.wants(s["prefs"], before, towns)]
            if not subs:
                continue
            payload = self.notification(inc)
            ok = sum(self._pool.map(lambda s: self._send(s, payload, 3600), subs))
            total += ok
            log.info("alert for incident #%d (%s, severity %s) sent to %d of %d subscribers",
                     inc["id"], inc.get("category"), inc.get("severity"), ok, len(subs))
        if total:
            self.sent += total
            self.last_sent = now
        return total

    def send_test(self, endpoint: str) -> bool:
        sub = self.db.push_sub_get(endpoint)
        if not sub or not self.ready:
            return False
        return self._send(sub, {"title": "Alerts are working", "tag": "test", "url": "/alerts",
                                "body": f"This is a test from {self.site_name}. Real alerts will look like this."},
                          300)

    # ------------------------------------------------------------------ the owner's own devices
    def owner_endpoints(self) -> list[str]:
        try:
            v = json.loads(self.db.setting_get("push_owner") or "[]")
        except ValueError:
            v = []
        return [e for e in v if isinstance(e, str)] if isinstance(v, list) else []

    def owner_set(self, endpoint: str, on: bool) -> bool:
        """Mark a device that already has alerts on as the owner's (or stop). False if it has no alerts on."""
        eps = [e for e in self.owner_endpoints() if e != endpoint]
        if on:
            if not self.db.push_sub_get(endpoint):
                return False
            eps = (eps + [endpoint])[-10:]
        self.db.setting_put("push_owner", json.dumps(eps))
        return True

    def owner_notify(self, title: str, body: str, tag: str = "site", url: str = "/admin") -> int:
        """Tell the owner's devices that something on the site needs looking at. Does not wait for delivery."""
        if not self.ready:
            return 0
        subs = [s for s in (self.db.push_sub_get(e) for e in self.owner_endpoints()) if s]
        payload = {"title": title, "body": body, "tag": tag, "url": url}
        for s in subs:
            try:
                self._pool.submit(self._send, s, payload, 6 * 3600)
            except RuntimeError:            # shutting down
                return 0
        if subs:
            log.info("owner told on %d device(s): %s", len(subs), title)
        return len(subs)

    def status(self) -> dict:
        return {"ready": self.ready, "error": self.error, "subscribers": self.db.push_count(),
                "sent_since_start": self.sent, "last_sent": self.last_sent}
