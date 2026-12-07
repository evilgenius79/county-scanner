"""Automatic posts to the site's Facebook Page.

The site owner connects the Page once on the admin page (their own Meta app's id and secret, and a token from
Meta's Graph API Explorer). The server swaps that for the Page's long-lived token and keeps only that, in the
database. After that a sweep every minute posts each new significant incident once, with a link to its page,
and each morning posts yesterday's summary.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Optional

from .push import DEFAULT_TYPES, TYPES, _KIND, _NO_PLACE

log = logging.getLogger("scanner.facebook")

_KEYS = ("fb_page_id", "fb_page_name", "fb_page_token")


class FacebookError(Exception):
    """A refusal from Facebook, in words the admin page can show."""

    def __init__(self, message: str, code: Optional[int] = None):
        super().__init__(message)
        self.code = code


class Facebook:
    def __init__(self, cfg, db, base_url: str, area_label: str = "the local area"):
        self.cfg, self.db, self.base, self.area_label = cfg, db, base_url.rstrip("/"), area_label
        self.api = f"https://graph.facebook.com/{cfg.graph_version}"
        self.error = ""             # why posting stopped (shown on the admin page), "" when all is well
        self.posted = 0             # posts made since the server started
        self.last_post = 0.0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------ settings (kept in the database)
    def _get(self, key: str) -> str:
        return self.db.setting_get(key) or ""

    def options(self) -> dict:
        try:
            o = json.loads(self._get("fb_options") or "{}")
        except ValueError:
            o = {}
        types = [t for t in o.get("types", DEFAULT_TYPES) if t in TYPES]
        return {"enabled": bool(o.get("enabled", True)), "incidents": bool(o.get("incidents", True)),
                "daily": bool(o.get("daily", True)), "types": types or list(DEFAULT_TYPES),
                "level": 3 if o.get("level") == 3 else 2}

    def set_options(self, o: dict) -> dict:
        cur = self.options()
        for k in ("enabled", "incidents", "daily"):
            if isinstance(o.get(k), bool):
                cur[k] = o[k]
        if isinstance(o.get("types"), list):
            cur["types"] = [t for t in o["types"] if t in TYPES] or cur["types"]
        if o.get("level") in (2, 3):
            cur["level"] = o["level"]
        self.db.setting_put("fb_options", json.dumps(cur))
        return cur

    @property
    def connected(self) -> bool:
        return bool(self._get("fb_page_id") and self._get("fb_page_token"))

    def status(self) -> dict:
        return {"available": self.cfg.enabled, "connected": self.connected, "page_id": self._get("fb_page_id"),
                "page_name": self._get("fb_page_name"), "error": self.error, "options": self.options(),
                "types": [{"id": k, "label": v[0]} for k, v in TYPES.items()],
                "posted_since_start": self.posted, "last_post": self.last_post,
                "last_daily": self._get("fb_last_daily")}

    # ------------------------------------------------------------------ talking to Facebook
    def _call(self, method: str, path: str, **params: Any) -> dict:
        import requests
        try:
            r = requests.request(method, f"{self.api}/{path.lstrip('/')}", timeout=20,
                                 **({"params": params} if method == "GET" else {"data": params}))
        except requests.RequestException as e:
            raise FacebookError(f"Facebook could not be reached ({type(e).__name__}).") from None
        try:
            d = r.json()
        except ValueError:
            raise FacebookError(f"Facebook gave an unreadable answer (HTTP {r.status_code}).") from None
        if isinstance(d, dict) and d.get("error"):
            err = d["error"]
            raise FacebookError(str(err.get("error_user_msg") or err.get("message") or "Facebook refused the request.")[:300],
                                err.get("code"))
        return d if isinstance(d, dict) else {}

    def connect(self, app_id: str, app_secret: str, user_token: str, page_id: str = "") -> dict:
        """Swap a short-lived token from the Graph API Explorer for the Page's long-lived one and keep it.
        The app secret and the user token are used here and not stored."""
        long_user = self._call("GET", "oauth/access_token", grant_type="fb_exchange_token", client_id=app_id,
                               client_secret=app_secret, fb_exchange_token=user_token).get("access_token")
        if not long_user:
            raise FacebookError("Facebook did not return a long-lived token.")
        pages = self._call("GET", "me/accounts", access_token=long_user,
                           fields="id,name,access_token,tasks", limit=100).get("data") or []
        if page_id:
            pages = [p for p in pages if p.get("id") == page_id]
        if not pages:
            raise FacebookError("No Page was found for that token. In the Graph API Explorer, tick the Page when "
                                "it asks which Pages the app may use.")
        if len(pages) > 1:
            return {"choose": [{"id": p["id"], "name": p.get("name", "")} for p in pages]}
        page = pages[0]
        if "CREATE_CONTENT" not in (page.get("tasks") or ["CREATE_CONTENT"]):
            raise FacebookError("That account is not allowed to post on the Page.")
        self.db.setting_put("fb_page_id", page["id"])
        self.db.setting_put("fb_page_name", page.get("name", ""))
        self.db.setting_put("fb_page_token", page["access_token"])
        self.error = ""
        log.info("Facebook Page connected: %s", page.get("name", page["id"]))
        return {"connected": True, "page_name": page.get("name", "")}

    def disconnect(self) -> None:
        for k in _KEYS:
            self.db.setting_put(k, "")
        self.error = ""

    def post(self, message: str, link: str = "") -> str:
        """Publish one post on the Page. Returns the post's id."""
        if not self.connected:
            raise FacebookError("No Facebook Page is connected.")
        params = {"message": message, "access_token": self._get("fb_page_token")}
        if link:
            params["link"] = link
            self._warm(link)
        try:
            post_id = self._call("POST", f"{self._get('fb_page_id')}/feed", **params).get("id", "")
        except FacebookError as e:
            if e.code in (190, 200, 10, 3):         # the token or the permission is no longer good
                self.error = f"Facebook stopped accepting posts: {e}. Connect the Page again."
                log.error(self.error)
            raise
        self.error = ""
        self.posted += 1
        self.last_post = time.time()
        return post_id

    def _warm(self, link: str) -> None:
        """Have Facebook read the linked page and fetch its picture before the post is made. A link Facebook
        has never seen is otherwise shown with whatever small image it can find, stretched to fill the card."""
        token = self._get("fb_page_token")
        for attempt in range(3):
            try:
                d = self._call("POST", "", id=link, scrape="true", access_token=token)
            except FacebookError as e:
                log.info("Facebook could not pre-read %s: %s", link, e)
                return
            if d.get("image") and attempt:          # read once, then confirmed with its picture in place
                return
            time.sleep(4.0)

    def delete(self, post_id: str) -> bool:
        if not (post_id and self.connected):
            return False
        try:
            self._call("DELETE", post_id, access_token=self._get("fb_page_token"))
            return True
        except FacebookError as e:
            log.warning("Facebook post %s not removed: %s", post_id, e)
            return False

    # ------------------------------------------------------------------ what gets posted
    @staticmethod
    def _first_sentences(text: str, n: int, limit: int) -> str:
        parts = re.split(r"(?<=[.!?])\s", " ".join(str(text or "").split()))
        out = " ".join(parts[:n])
        return out if len(out) <= limit else out[:limit - 1].rsplit(" ", 1)[0] + "…"

    def incident_text(self, inc: dict) -> str:
        title = str(inc.get("title") or "").strip() or "Incident heard on the radio"
        d = datetime.fromtimestamp(inc["started_at"])
        when = d.strftime("%I:%M %p").lstrip("0")
        place = str(inc.get("location") or "").strip()
        head = f"{when} · {place}" if place and not _NO_PLACE.search(place) else when
        body = self._first_sentences(inc.get("summary", ""), 1, 260)
        return "\n\n".join(x for x in (title, head, body, "Heard on public-safety radio. Details are unconfirmed "
                                       "and may be wrong. Listen to the recordings:") if x)

    def wants(self, inc: dict, o: dict) -> bool:
        return inc.get("severity", 0) >= o["level"] and _KIND.get(inc.get("category"), "other") in o["types"]

    def sweep(self) -> int:
        """Post what is due. Returns how many posts were made."""
        if not (self.cfg.enabled and self.connected) or self.error:
            return 0
        o = self.options()
        if not o["enabled"]:
            return 0
        now, made = time.time(), 0
        if o["incidents"]:
            for inc in self.db.incidents_to_post(now - self.cfg.max_age_minutes * 60, now - 90,
                                                 self.cfg.min_severity, self.cfg.min_clips):
                if not self.wants(inc, o):
                    self.db.incident_set_posted(inc["id"], now, "")
                    continue
                if not self.db.incident_set_posted(inc["id"], now, ""):
                    continue
                try:
                    post_id = self.post(self.incident_text(inc), f"{self.base}/i/{inc['id']}")
                except FacebookError as e:
                    log.warning("incident #%d not posted to Facebook: %s", inc["id"], e)
                    if self.error:
                        break
                    continue
                self.db.incident_set_post_id(inc["id"], post_id)
                made += 1
                log.info("incident #%d posted to Facebook", inc["id"])
        if o["daily"] and not self.error and datetime.now().hour >= self.cfg.daily_hour:
            day = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
            if self._get("fb_last_daily") != day:
                s = self.db.summary_get(day)
                if s and s.get("text") and s.get("final"):
                    self.db.setting_put("fb_last_daily", day)       # once, whether or not Facebook takes it
                    nice = datetime.strptime(day, "%Y-%m-%d")
                    text = (f"Yesterday on the radio in {self.area_label} ({nice.strftime('%A, %B')} {nice.day})\n\n"
                            f"{self._first_sentences(s['text'], 6, 900)}\n\n"
                            "Written by AI from radio traffic; details are unconfirmed. Full summary and recordings:")
                    try:
                        self.post(text, f"{self.base}/today?day={day}")
                        made += 1
                        log.info("daily summary for %s posted to Facebook", day)
                    except FacebookError as e:
                        log.warning("daily summary not posted to Facebook: %s", e)
        return made

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self.cfg.enabled and self._thread is None:
            self._thread = threading.Thread(target=self._run, name="facebook-sweep", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(60.0):
            try:
                self.sweep()
            except Exception:  # noqa: BLE001 - the sweep must outlive one bad pass
                log.exception("Facebook sweep failed")
