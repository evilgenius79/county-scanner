"""FastAPI application: REST API, WebSocket live feed, static UI, and wiring of all workers."""
from __future__ import annotations

import asyncio
import hashlib
import html
import ipaddress
import json
import logging
import math
import re
import statistics
import time
import urllib.request
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi import Path as PathParam
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, share
from .ai import CATEGORY_LABELS, Assistant, day_bounds, period_bounds, period_start
from .facebook import Facebook, FacebookError
from .geo import Geocoder
from .aliases import Aliases
from .audio import AudioEngine, SimulatedSource, SoundDeviceSource, Transmission
from .bus import EventBus
from .config import Config
from .db import Database, public_tx
from .protocol import ScannerState, rssi_percent
from .push import DEFAULT_TYPES as PUSH_DEFAULT_TYPES
from .push import TYPES as PUSH_TYPES
from .push import Pusher, clean_prefs, valid_subscription
from .recorder import Recorder
from .scanner_serial import ScannerLink, SimulatedScanner
from .security import SecurityMiddleware, limit_key
from .stream import LiveStream
from .transcriber import Transcriber

log = logging.getLogger("scanner.web")
STATIC = Path(__file__).parent / "static"
MAX_ID = 2 ** 53        # ids and offsets above this cannot be real; refuse them (422) before SQLite overflows

# first field of a remote command that must never be sent from the web (they wipe / reprogram the scanner)
_CMD_DENY = ("CLR", "PRG")


def valid_scanner_command(cmd) -> bool:
    """True for one well-formed remote command: printable ASCII only (no CR/LF, so a second command
    cannot ride along), a 3-letter command word, and not one of the refused words."""
    if not isinstance(cmd, str) or not 3 <= len(cmd) <= 200:
        return False
    if any(not 0x20 <= ord(c) <= 0x7E for c in cmd):
        return False
    word = cmd.split(",")[0].strip().upper()
    return len(word) == 3 and word.isalpha() and word not in _CMD_DENY


TxId = Annotated[int, PathParam(ge=0, le=MAX_ID)]


class Static(StaticFiles):
    """Static files and pages that browsers always revalidate (ETag / Last-Modified still earn a 304), so an
    edit shows on the next load; a name the OS cannot open (e.g. `x?y.js` on Windows) is a 404, not a 500."""

    async def get_response(self, path: str, scope):
        try:
            resp = await super().get_response(path, scope)
        except OSError:
            raise HTTPException(status_code=404, detail="not found") from None
        resp.headers["cache-control"] = "no-cache"
        return resp


class Health:
    """Notices the failures that used to go unseen for days: clips recorded from a silent input, a source
    that stopped producing clips, a dead serial link, audio input or transcriber. `check()` runs every
    health.check_interval seconds; active problems show in /api/status and as an automatic site note."""

    TITLES = {"audio_silent": "Scanner audio is silent", "source_stale": "No new recordings",
              "serial_down": "Scanner data link is down", "audio_input": "Audio input problem",
              "transcriber": "Transcription is down"}
    SOURCES = {"scanner": "the main scanner", "sdr-air": "the airband receiver", "sdr-bus": "the school-bus receiver",
               "sdr-p25": "the P25 receiver", "sdr-dmr": "the DMR receiver"}

    def __init__(self, core: "App"):
        self.core = core
        self.cfg = core.cfg.health
        self.peaks: deque = deque(core.db.recent_peaks(self.cfg.silent_clips), maxlen=max(1, self.cfg.silent_clips))
        self.problems: dict[str, dict] = {}     # key -> {"code", "message", "since"}
        self._bad: dict[str, float] = {}        # condition -> when it was first seen wrong
        self._blocks = -1                       # audio block counter at the previous check

    def note_peak(self, peak: float):
        """Called for every finished scanner clip, kept or not (silent ones are deleted after transcription)."""
        self.peaks.append(20 * math.log10(peak + 1e-9))

    def _lasting(self, key: str, wrong: bool, seconds: float, now: float) -> bool:
        """True once `wrong` has held for `seconds` without a break."""
        if not wrong:
            self._bad.pop(key, None)
            return False
        return now - self._bad.setdefault(key, now) >= seconds

    def _find(self, now: float) -> dict[str, tuple[str, str]]:
        core, cfg, found = self.core, self.cfg, {}
        peaks = list(self.peaks)
        if len(peaks) >= self.peaks.maxlen and statistics.median(peaks) < cfg.silent_peak_db:
            found["audio_silent"] = ("audio_silent", "The scanner is being recorded but its audio is silent, so new "
                                     "clips are empty. The audio cable or input needs checking.")
        newest = core.db.newest_by_source()
        for src, hours in cfg.stale_hours.items():
            last = max((newest.get(s) or 0) for s in (("scanner", "vad") if src == "scanner" else (src,)))
            if last and now - last > float(hours) * 3600:      # a source that has never recorded is not "stale"
                found[f"source_stale:{src}"] = ("source_stale", f"No new recordings from {self.SOURCES.get(src, src)} "
                                                f"in more than {float(hours):g} hours. It may be down.")
        st = core.scanner_state
        if self._lasting("serial", bool(core.scanner) and (not st.connected or now - st.updated > 30),
                         cfg.serial_down_minutes * 60, now):
            found["serial_down"] = ("serial_down", "The data link to the scanner is down, so new clips are missing "
                                    "their channel names.")
        blocks = core.engine.stats["blocks"]
        stalled = self._lasting("blocks", blocks == self._blocks, 120, now)
        self._blocks = blocks
        if core.audio_fault() or stalled:
            found["audio_input"] = ("audio_input", "No audio is arriving from the sound input, so nothing is being "
                                    "recorded.")
        stt = core.stt
        thread = getattr(stt, "_thread", None)
        if stt.cfg.enabled and (stt.status == "error" or (thread is not None and not thread.is_alive())
                                or self._lasting("stt", stt.status == "loading", cfg.stt_loading_minutes * 60, now)):
            found["transcriber"] = ("transcriber", "Transcription is not running. New clips will have no text "
                                    "until it is fixed.")
        return found

    def check(self) -> None:
        now = time.time()
        found = self._find(now)
        notes = self.core.db.auto_notes()
        problems, changed = {}, False
        for key, (code, message) in found.items():
            problems[key] = self.problems.get(key)
            if not problems[key]:
                # a note left by the previous run means the problem predates this restart
                problems[key] = {"code": code, "message": message, "since": int(notes.get(key, now))}
                log.error("health: %s - %s", key, message)
                if key not in notes:            # new now, not one already announced before a restart
                    self._tell(self.TITLES.get(code, code), message, key)
                if self.cfg.site_notes:
                    changed |= self.core.db.auto_note_add(key, self.TITLES.get(code, code), message,
                                                          problems[key]["since"])
        for key, p in self.problems.items():
            if key not in found:
                log.info("health: %s cleared after %.0f min", key, (now - p["since"]) / 60)
                mins = (now - p["since"]) / 60
                self._tell("Fixed: " + self.TITLES.get(p["code"], p["code"]),
                           "Working again after " + (f"{mins:.0f} minutes." if mins < 120 else f"{mins / 60:.1f} hours."), key)
        self.problems = problems        # swapped whole, so a reader never sees it half-built
        # notes for problems that are over, including ones left behind by a previous run
        for key in notes:
            if key not in found or not self.cfg.site_notes:
                changed |= self.core.db.auto_note_clear(key)
        if changed:
            self.core.bus.publish_json({"type": "notes"})

    def _tell(self, title: str, body: str, key: str) -> None:
        try:
            self.core.push.owner_notify(title, body, tag="health-" + key)
        except Exception:  # noqa: BLE001 - telling the owner must never break the check
            log.exception("owner alert failed")

    def public(self) -> dict:
        problems = sorted(self.problems.values(), key=lambda p: p["since"])
        return {"ok": not problems, "problems": [dict(p) for p in problems]}


class App:
    """Holds every long-lived component so the FastAPI handlers can reach them."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.started = time.time()
        self.bus = EventBus()
        self.db = Database(cfg.resolve(cfg.database.path))
        self.aliases = Aliases(cfg.resolve("data/aliases.json"))
        from .prompts import PromptBook
        self.prompt_book = PromptBook(cfg.resolve("data/osm/counties.json"), cfg.area)
        changed = self.db.apply_aliases(self.aliases)
        if changed:
            log.info("expanded names on %d stored transmissions", changed)
        self.stt = Transcriber(cfg.transcription, cfg.audio.sample_rate, self._on_transcript, self._on_stt_error)
        self.stt.prompts = self.prompt_book
        self.recorder = Recorder(cfg.recording, cfg.base_dir, self.db, self.bus, self.stt, cfg.audio.sample_rate)
        self.engine = AudioEngine(cfg.audio, cfg.spectrum, self.bus, self._on_finished)
        self.engine.on_tx_start = self._on_tx_start
        self.stream = LiveStream(self.bus, cfg.recording.ffmpeg, cfg.audio.sample_rate, cfg.server.live_stream_kbps,
                                 cfg.server.max_live_listeners, cfg.server.live_stream)
        self.health = Health(self)
        self.bus.outgoing = self._public_event
        # the address visitors use; a site not yet given one works from this machine's own address
        self.base_url = cfg.server.public_url.rstrip("/") or f"http://localhost:{cfg.server.port}"
        self.ai = Assistant(cfg.ai, self.db, cfg.base_dir, self.bus.publish_json, area=cfg.area)
        self.geo = Geocoder(cfg.base_dir, self.db.geo_cache_get, self.db.geo_cache_put, online=cfg.ai.map_online_lookup,
                            area=cfg.area, public_url=cfg.server.public_url)
        self.push = Pusher(cfg.push, self.db, cfg.base_dir, area=cfg.area, site_name=cfg.server.site_name,
                           public_url=cfg.server.public_url)
        self.facebook = Facebook(cfg.facebook, self.db, self.base_url, cfg.area.label)
        self._last_state_push = 0.0
        self._last_state_key = None
        self.scanner_state = ScannerState()
        self.audio_error = ""

        if cfg.scanner.simulate:
            self.scanner = SimulatedScanner(self._on_scanner_state, cfg.scanner.poll_interval)
            self.source = SimulatedSource(cfg.audio.sample_rate, cfg.audio.block_ms,
                                          cfg.base_dir / "tools" / "sim_audio")
            self.scanner.tx_listeners.append(lambda active, st: self.source.set_active(active))
        else:
            self.scanner = ScannerLink(cfg.scanner.port, cfg.scanner.baud, cfg.scanner.poll_interval,
                                       cfg.scanner.rssi_every, cfg.scanner.reconnect_delay,
                                       self._on_scanner_state) if cfg.scanner.port else None
            self.source = SoundDeviceSource(cfg.audio.device, cfg.audio.sample_rate, cfg.audio.block_ms)

    # ---- lifecycle ----
    def start(self, loop: asyncio.AbstractEventLoop):
        self.bus.attach_loop(loop)
        self.stream.loop = loop
        self.stt.start()
        self.recorder.start()
        self.ai.start()
        self.push.start()
        self.facebook.start()
        # re-queue anything that was waiting when we last shut down
        for row in self.db.pending_transcriptions():
            audio = self.recorder.load_audio(row["audio_path"] or "")
            if audio is not None and self.stt.cfg.enabled:
                self.db.update(row["id"], transcript_status="queued")
                self.stt.submit(row["id"], audio, {"system": row["system"], "group": row["grp"], "channel": row["channel"]})
        if self.scanner:
            self.scanner.start()
        try:
            self.source.start(self.engine.process)
        except Exception as e:  # noqa: BLE001
            self.audio_error = str(e)
            log.error("audio input failed to start: %s", e)

    def stop(self):
        self.stream.stop()
        for c in (self.source, self.scanner, self.stt, self.recorder, self.ai, self.push, self.facebook):
            try:
                if c:
                    c.stop()
            except Exception:  # noqa: BLE001
                pass
        self.db.close()

    # ---- callbacks from worker threads ----
    def _on_scanner_state(self, raw: ScannerState):
        st = ScannerState(**raw.to_dict())      # private snapshot; the serial thread keeps rewriting `raw`
        self.aliases.apply_state(st)
        self.scanner_state = st
        self.engine.update_scanner(st)
        key = (st.connected, st.squelch_open, st.identity(), st.rssi // 40)
        now = time.time()
        if key != self._last_state_key or now - self._last_state_push > 1.0:
            self._last_state_key, self._last_state_push = key, now
            self.bus.publish_json({"type": "state", "state": self.state_dict()})

    def _on_finished(self, tx: Transmission, audio):
        if tx.source in ("scanner", "vad"):
            self.health.note_peak(tx.peak)
        self.recorder.on_finished(tx, audio)

    def _public_event(self, msg: dict) -> dict:
        """Every WebSocket event passes through here: visitors get the public view of a clip, no raw errors."""
        kind = msg.get("type")
        if kind == "tx_new" and isinstance(msg.get("tx"), dict):
            return {**msg, "tx": public_tx(msg["tx"])}
        if kind == "transcript":
            msg = {k: v for k, v in msg.items() if k != "segments"}
            if msg.get("error"):
                msg["error"] = "transcription failed"
        return msg

    def audio_fault(self) -> str:
        """Why no audio is arriving ('' when it is)."""
        return getattr(self.source, "error", "") or self.audio_error or ""

    def _on_tx_start(self, tx: Transmission):
        m = tx.meta
        self.bus.publish_json({"type": "tx_start", "started_at": tx.started_at, "source": tx.source,
                               "system": m.system, "group": m.group, "channel": m.channel,
                               "freq_mhz": m.freq_mhz, "tgid": m.tgid, "modulation": m.modulation})

    def _on_transcript(self, tx_id: int, text: str, segs: list[dict], lang: str, secs: float):
        if not text.strip() and self.cfg.transcription.drop_silent:
            # Only a first pass may delete. A clip that already has text or a review decision is being
            # re-transcribed: keep it (and what the reviewer typed) even if Whisper hears nothing now.
            row = self.db.get(tx_id) or {}
            g = self.stt.last_guard          # why the text is empty, and what Whisper had said (same thread)
            if any((row.get(k) or "").strip() for k in ("transcript", "corrected", "review_status")):
                self.db.update(tx_id, transcript_status="done")
                log.info("#%d re-transcribe found no speech; kept the existing text", tx_id)
                self.bus.publish_json({"type": "transcript", "id": tx_id, "transcript": row.get("transcript") or "",
                                       "transcript_status": "done"})
                return
            why, keep = g.get("reason") or "no speech detected", bool(g.get("keep"))
            # every discard leaves a trace: a wrong guard is found by reading data/logs/dropped.jsonl
            self.stt.log_drop(self.cfg.resolve("data/logs/dropped.jsonl"), {
                "time": time.strftime("%Y-%m-%d %H:%M:%S"), "id": tx_id, "action": "kept" if keep else "dropped",
                "reason": why, "raw": g.get("raw", ""), "speech_s": g.get("speech"), "peak_db": g.get("peak_db"),
                "duration": row.get("duration"), "system": row.get("system"), "channel": row.get("channel"),
                "source": row.get("source"), "audio_path": row.get("audio_path")})
            if not keep:
                self._drop(tx_id, why if not g.get("raw") else f"{why}: {g['raw'][:120]!r}")
                return
            # Whisper said something, a guard threw it away, and the clip holds real speech:
            # keep the recording with an empty transcript rather than delete a real transmission
            log.info("#%d kept without text (%s: %r)", tx_id, why, g.get("raw", "")[:120])
        self.db.set_transcript(tx_id, text, segs, self.stt.model_name, lang, round(secs, 2))
        self.bus.publish_json({"type": "transcript", "id": tx_id, "transcript": text, "segments": segs,
                               "transcript_secs": round(secs, 2), "transcript_status": "done",
                               "model": self.stt.model_name})
        if text.strip() and self.ai.ready:
            self.db.update(tx_id, ai_status="")     # new text: whatever the Claude pass said before is stale
            self.ai.submit(tx_id)

    def _drop(self, tx_id: int, why: str):
        rel = self.db.delete(tx_id)
        if rel:
            try:
                p = self.recorder.audio_file(rel)
                if p:
                    p.unlink(missing_ok=True)
            except OSError as e:     # e.g. a listener is playing it (Windows): the row is gone, the file is left behind
                log.warning("#%d dropped but its audio file was not removed (%s): %s", tx_id, rel, e)
        self.engine.stats["discarded"] += 1
        log.info("#%d dropped (%s)", tx_id, why)
        self.bus.publish_json({"type": "tx_deleted", "id": tx_id, "reason": "no speech detected"})

    def _on_stt_error(self, tx_id: int, err: str):
        self.db.update(tx_id, transcript_status="error")
        self.bus.publish_json({"type": "transcript", "id": tx_id, "transcript": "", "transcript_status": "error",
                               "error": err[:200]})

    # ---- status ----
    def state_dict(self, full: bool = False) -> dict:
        """Scanner state. Visitors (full=False) do not get the COM port, firmware version or raw error text."""
        st = self.scanner_state
        d = st.to_dict()
        d["rssi_pct"] = rssi_percent(st.rssi)
        d["recording"] = self.engine.recording
        d["level_db"] = round(self.engine.level_db, 1)
        d["age"] = round(time.time() - st.updated, 2)
        if not full:
            d["port"] = "serial" if st.port else ""
            d["version"] = ""
            d["error"] = "scanner link down" if st.error else ""
        return d

    def geocode_pending(self, limit: int = 12) -> int:
        """Work out a map position for incidents that do not have one yet. Returns how many were looked at."""
        if not self.geo.ready:
            return 0
        rows = self.db.incidents_needing_geo(limit)
        for row in rows:
            hit = self.geo.locate(row["location"]) if row["location"] else None
            self.db.incident_set_geo(row["id"], row["location"], hit)
        return len(rows)

    def status_dict(self, full: bool = False) -> dict:
        """What /api/status and the WebSocket hello carry; full=True (admin token) adds device names and errors."""
        fault = self.audio_fault()
        source = self.source.description
        if not full:
            fault = "no audio input" if fault else ""
            source = source if self.cfg.scanner.simulate else ("line input" if source else "")
        return {
            "version": __version__, "uptime": round(time.time() - self.started),
            "site_name": self.cfg.server.site_name, "site_subtitle": self.cfg.server.site_subtitle,
            "scanner": self.state_dict(full),
            "audio": {"source": source, "sample_rate": self.cfg.audio.sample_rate, "stream": self.stream.enabled,
                      "error": fault, "blocks": self.engine.stats["blocks"],
                      "level_db": round(self.engine.level_db, 1), "recording": self.engine.recording},
            "recording": {"format": self.recorder.fmt, "count": self.engine.stats["transmissions"],
                          "discarded": self.engine.stats["discarded"]},
            "transcription": {"enabled": self.stt.cfg.enabled, "model": self.stt.model_name,
                              "device": self.stt.device_used, "status": self.stt.status,
                              "error": self.stt.error if full else ("transcription error" if self.stt.error else ""),
                              "backlog": self.stt.backlog, "done": self.stt.done,
                              "speed_x": round(self.stt.total_audio / self.stt.total_time, 1) if self.stt.total_time else None},
            "listeners": self.bus.listener_count, "audio_listeners": self.bus.audio_listener_count,
            "spectrum": {"bins": self.engine.bins, "max_freq": self.cfg.spectrum.max_freq, "fps": self.cfg.spectrum.fps},
            "simulate": self.cfg.scanner.simulate,
            "health": self.health.public(),
            "ai": self.ai.status(full),
        }


def create_app(cfg: Config) -> FastAPI:
    core = App(cfg)

    async def watch_health():
        while True:
            try:
                await asyncio.to_thread(core.health.check)
            except Exception:  # noqa: BLE001 - the watcher must outlive whatever it is watching
                log.exception("health check failed")
            await asyncio.sleep(max(5.0, cfg.health.check_interval))

    async def run_ai():
        # incident grouping, summaries and re-queueing of clips the Claude pass has not seen (ai.py decides what is due)
        while True:
            await asyncio.sleep(60.0)
            try:
                await asyncio.to_thread(core.ai.tick)
            except Exception:  # noqa: BLE001
                log.exception("AI periodic task failed")

    async def run_geo():
        # map positions for new incidents (local road data; the odd street address goes to OpenStreetMap's search)
        while True:
            await asyncio.sleep(45.0)
            try:
                while await asyncio.to_thread(core.geocode_pending) >= 12:
                    await asyncio.sleep(1.0)
            except Exception:  # noqa: BLE001
                log.exception("map lookup task failed")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        core.start(asyncio.get_running_loop())
        tasks = [asyncio.create_task(watch_health())]
        if core.geo.ready:
            tasks.append(asyncio.create_task(run_geo()))
        if core.ai.ready:
            tasks.append(asyncio.create_task(run_ai()))
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            core.stop()

    app = FastAPI(title=cfg.server.site_name, version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.core = core
    if cfg.server.cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=cfg.server.cors_origins, allow_methods=["*"],
                           allow_headers=["*"])
    static = Static(directory=str(STATIC))
    app.mount("/static", static, name="static")

    _LOADING = '<div class="empty-state"><span class="spin"></span>loading…</div>'
    _pages: dict[str, tuple[float, str]] = {}
    _base = core.base_url
    _area = cfg.area
    _contact = cfg.server.contact.strip()
    # words the pages leave open for the station to fill in (config.yaml: server and area)
    _tokens = {
        "{{site}}": html.escape(cfg.server.site_name),
        "{{area}}": html.escape(_area.label),
        "{{place}}": html.escape(_area.place),
        "{{contact_line}}": f"You can also send a message to {html.escape(_contact)}." if _contact else "",
        "{{centre}}": f"{_area.lat},{_area.lon},{_area.zoom if (_area.lat or _area.lon) else 2}",
    }

    def _source(name: str) -> str:
        """A page's HTML with the station's own words filled in, re-read when the file changes."""
        path = STATIC / name
        mtime = path.stat().st_mtime
        hit = _pages.get(name)
        if not hit or hit[0] != mtime:
            text = path.read_text(encoding="utf-8")
            for k, v in _tokens.items():
                text = text.replace(k, v)
            hit = _pages[name] = (mtime, text)
        return hit[1]

    _share_image = cfg.resolve(cfg.server.share_image) if cfg.server.share_image else STATIC / "og.png"

    @app.get("/share.png", include_in_schema=False)
    async def share_image():
        """The picture shown when a link to the site is shared."""
        p = _share_image if _share_image.is_file() else STATIC / "og.png"
        return FileResponse(p, media_type="image/png", headers={"cache-control": "public, max-age=3600"})

    async def page(request: Request, name: str, preview: Optional[dict] = None, status: int = 200) -> Response:
        """A page of the site. With `preview` (at least {"path": ...}) the link-preview tags are written in."""
        if preview is None:
            if not name.endswith(".html"):
                return await static.get_response(name, request.scope)
            return HTMLResponse(_source(name), status_code=status, headers={"cache-control": "no-cache"})
        src = _source(name)
        for old, new in (preview.get("fill") or {}).items():      # content written in for search engines
            src = src.replace(old, new, 1)
        body = share.render(src, site=cfg.server.site_name, url=_base + preview["path"],
                            image=_base + "/share.png?v=2", title=preview.get("title"),
                            description=preview.get("description"), kind=preview.get("kind", "website"),
                            index=preview.get("index", True))
        return HTMLResponse(body, status_code=status, headers={"cache-control": "no-cache"})

    _visit_salt = (cfg.server.admin_token or "scanner") + "|visit-salt"

    def _hash_ip(ip: str) -> str:
        return hashlib.sha256((_visit_salt + (ip or "")).encode()).hexdigest()[:16]

    def bot_sink(ip, ua, path, label, category, blocked):
        try:
            asyncio.get_running_loop().run_in_executor(
                None, core.db.log_bot, _hash_ip(ip), label, category, bool(blocked), path, ua)
        except Exception:  # noqa: BLE001
            log.debug("bot log failed", exc_info=True)

    app.add_middleware(SecurityMiddleware, allowed_networks=cfg.server.allowed_networks,
                       trusted_proxies=cfg.server.trusted_proxies, rate_per_sec=cfg.server.rate_limit_per_sec,
                       burst=cfg.server.rate_limit_burst, ws_per_ip=cfg.server.max_ws_per_ip,
                       block_bots=cfg.server.block_bots, block_empty_ua=cfg.server.block_empty_user_agent,
                       bot_sink=(bot_sink if cfg.server.log_bots else None),
                       block_countries=cfg.server.block_countries,
                       admin_token=cfg.server.admin_token, ingest_token=cfg.server.ingest_token,
                       max_body=cfg.server.max_body_bytes)

    def admin(request: Request):
        # the middleware has already refused a bad token (before reading the body); this keeps every admin
        # route shut should a request ever reach it another way
        role = (request.scope.get("state") or {}).get("role", "")
        if not SecurityMiddleware.may_use(role, request.method, request.scope.get("path", "")):
            raise HTTPException(status_code=403, detail="admin token required")

    def count_visit(request: Request, path: str) -> None:
        """Record a page view keyed by a salted hash of the visitor's real IP; the raw IP is kept for admin geolocation."""
        try:
            ip = getattr(request.state, "real_ip", None) or (request.client.host if request.client else "")
            ua = request.headers.get("user-agent", "")
            asyncio.get_running_loop().run_in_executor(
                None, lambda: core.db.record_visit(_hash_ip(ip), path, ua, ip))
        except Exception:  # noqa: BLE001 - visitor counting must never break a page load
            log.debug("visit count failed", exc_info=True)

    def _geo_classify_local(ip: str):
        """Return a geo record for non-routable IPs (LAN/Tailscale/loopback) so they are not sent to the API."""
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return {"ip": ip, "status": "unknown"}
        if addr.is_loopback:
            return {"ip": ip, "status": "local", "country": "Localhost", "city": "This server"}
        # Tailscale CGNAT range 100.64.0.0/10 and ordinary private/link-local ranges
        in_tailscale = addr in ipaddress.ip_network("100.64.0.0/10")
        if addr.is_private or addr.is_link_local or addr.is_reserved or in_tailscale:
            return {"ip": ip, "status": "local",
                    "country": "Local network", "city": ("Tailscale" if in_tailscale else "LAN")}
        return None  # routable → geolocate via API

    def geolocate_pending(limit: int = 100) -> int:
        """Look up any visitor IPs that have no geolocation yet. Returns how many were resolved.

        Routable IPs are sent (HTTP) to ip-api.com's free batch endpoint; private/LAN/Tailscale IPs
        are labelled locally and never leave this machine. Results are cached so each IP is looked up once.
        """
        pending = core.db.ips_needing_geo(limit)
        if not pending:
            return 0
        records, remote = [], []
        for ip in pending:
            local = _geo_classify_local(ip)
            if local is not None:
                records.append(local)
            else:
                remote.append(ip)
        if remote:
            try:
                body = json.dumps([{"query": ip} for ip in remote[:100]]).encode()
                req = urllib.request.Request(
                    "http://ip-api.com/batch?fields=status,message,country,countryCode,"
                    "region,regionName,city,lat,lon,isp,org,query",
                    data=body, headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=10) as resp:
                    data = json.loads(resp.read().decode())
                for item in (data if isinstance(data, list) else []):
                    records.append({
                        "ip": item.get("query", ""), "status": item.get("status", ""),
                        "country": item.get("country", ""), "country_code": item.get("countryCode", ""),
                        "region": item.get("regionName", ""), "city": item.get("city", ""),
                        "lat": item.get("lat"), "lon": item.get("lon"),
                        "isp": item.get("isp", ""), "org": item.get("org", "")})
            except Exception:  # noqa: BLE001 - geolocation is best-effort; leave those IPs pending
                log.debug("ip geolocation failed", exc_info=True)
        if records:
            core.db.geo_put(records)
        return len(records)

    def _period_query(request: Request, names: tuple[str, ...]) -> str:
        """'?day=2026-12-05' (or week=, month=) when the address asks for one, so each day's page has its own
        address in link previews and search results; anything else in the query is left out."""
        for name in names:
            v = request.query_params.get(name, "")
            if re.fullmatch(r"\d{4}-\d{2}" if name == "month" else r"\d{4}-\d{2}-\d{2}", v):
                return f"?{name}={v}"
        return ""

    # ---------------- pages ----------------
    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def index(request: Request):
        count_visit(request, "/")
        return await page(request, "index.html", {"path": "/"})

    @app.get("/archive", response_class=HTMLResponse, include_in_schema=False)
    async def archive(request: Request):
        count_visit(request, "/archive")
        return await page(request, "archive.html", {"path": "/archive"})

    @app.get("/today", response_class=HTMLResponse, include_in_schema=False)
    async def today_page(request: Request):
        count_visit(request, "/today")
        return await page(request, "today.html", {"path": "/today" + _period_query(request, ("day", "week", "month"))})

    @app.get("/map", response_class=HTMLResponse, include_in_schema=False)
    async def map_page(request: Request):
        count_visit(request, "/map")
        return await page(request, "map.html", {"path": "/map" + _period_query(request, ("day",))})

    @app.get("/ask", response_class=HTMLResponse, include_in_schema=False)
    async def ask_page(request: Request):
        count_visit(request, "/ask")
        return await page(request, "ask.html", {"path": "/ask"})

    @app.get("/privacy", response_class=HTMLResponse, include_in_schema=False)
    async def privacy_page(request: Request):
        return await page(request, "privacy.html", {"path": "/privacy"})

    @app.get("/alerts", response_class=HTMLResponse, include_in_schema=False)
    async def alerts_page(request: Request):
        count_visit(request, "/alerts")
        return await page(request, "alerts.html", {"path": "/alerts"})

    # the notification worker has to be served from the top of the site to cover every page
    @app.get("/sw.js", include_in_schema=False)
    async def service_worker(request: Request):
        return await page(request, "sw.js")

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def manifest():
        return JSONResponse({
            "name": cfg.server.site_name, "short_name": "Scanner", "description": cfg.server.site_subtitle,
            "start_url": "/", "scope": "/", "display": "standalone",
            "background_color": "#0b0f14", "theme_color": "#0b0f14",
            "icons": [{"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
                      {"src": "/static/icon-maskable-512.png", "sizes": "512x512", "type": "image/png",
                       "purpose": "maskable"}]},
            media_type="application/manifest+json", headers={"cache-control": "no-cache"})

    @app.get("/t/{tx_id}", response_class=HTMLResponse, include_in_schema=False)
    async def permalink(tx_id: TxId, request: Request):
        count_visit(request, f"/t/{tx_id}")
        tx = await asyncio.to_thread(core.db.get_public, tx_id)
        if not tx:
            return await page(request, "transmission.html", {"path": f"/t/{tx_id}", "index": False}, 404)
        title, description = share.tx_meta(tx)
        return await page(request, "transmission.html", {
            "path": f"/t/{tx_id}", "title": title, "description": description, "kind": "article",
            "fill": {f'<div id="tx">{_LOADING}</div>': f'<div id="tx">{share.tx_html(tx)}</div>'}})

    @app.get("/i/{inc_id}", response_class=HTMLResponse, include_in_schema=False)
    async def incident_page(inc_id: TxId, request: Request):
        count_visit(request, f"/i/{inc_id}")
        inc = await asyncio.to_thread(core.db.incident_public, inc_id)
        if not inc:
            return await page(request, "incident.html", {"path": f"/i/{inc_id}", "index": False}, 404)
        title, description = share.incident_meta(inc)
        head, calls = share.incident_html(inc)
        return await page(request, "incident.html", {
            "path": f"/i/{inc_id}", "title": title, "description": description, "kind": "article",
            "fill": {f'<div id="inc">{_LOADING}</div>': f'<div id="inc">{head}</div>',
                     '<div class="results" id="clips"></div>': f'<div class="results" id="clips">{calls}</div>'}})

    @app.get("/review", response_class=HTMLResponse, include_in_schema=False)
    async def review_page(request: Request):
        return await page(request, "review.html")

    @app.get("/admin", response_class=HTMLResponse, include_in_schema=False)
    async def admin_page(request: Request):
        return await page(request, "admin.html")

    _ROBOTS = (
        "# Public pages may be indexed; data endpoints and AI/training crawlers are not welcome.\n"
        "User-agent: GPTBot\nDisallow: /\n"
        "User-agent: ClaudeBot\nDisallow: /\n"
        "User-agent: anthropic-ai\nDisallow: /\n"
        "User-agent: CCBot\nDisallow: /\n"
        "User-agent: Google-Extended\nDisallow: /\n"
        "User-agent: PerplexityBot\nDisallow: /\n"
        "User-agent: Bytespider\nDisallow: /\n"
        "User-agent: Amazonbot\nDisallow: /\n"
        "User-agent: Omgili\nDisallow: /\n"
        "User-agent: AhrefsBot\nDisallow: /\n"
        "User-agent: SemrushBot\nDisallow: /\n"
        "User-agent: MJ12bot\nDisallow: /\n"
        "User-agent: DataForSeoBot\nDisallow: /\n"
        # link-preview fetchers (someone shared a link) may read a shared call or incident
        "User-agent: facebookexternalhit\nUser-agent: Facebot\nUser-agent: Twitterbot\nUser-agent: Discordbot\n"
        "User-agent: Slackbot\nUser-agent: Slackbot-LinkExpanding\nUser-agent: TelegramBot\n"
        "User-agent: WhatsApp\nUser-agent: LinkedInBot\nUser-agent: SkypeUriPreview\n"
        "Disallow: /api/\nDisallow: /audio/\nDisallow: /review\nDisallow: /admin\n"
        "User-agent: *\n"
        # the read-only data the pages are drawn from may be fetched, so search engines see the pages filled in
        "Allow: /api/today\nAllow: /api/summary\nAllow: /api/incidents/\nAllow: /api/transmissions/\n"
        "Allow: /api/status\nAllow: /api/notes\n"
        "Disallow: /api/\nDisallow: /audio/\nDisallow: /review\nDisallow: /admin\n"
        "Crawl-delay: 10\n"
        f"Sitemap: {_base}/sitemap.xml\n"
    )

    _sitemap: dict = {"at": 0.0, "xml": ""}

    @app.get("/sitemap.xml", include_in_schema=False)
    async def sitemap():
        """The main pages, each day that has a summary, and every incident (rebuilt at most every 10 minutes)."""
        if time.time() - _sitemap["at"] > 600:
            rows = await asyncio.to_thread(core.db.incident_sitemap)
            days = await asyncio.to_thread(core.db.summary_days, 3650)
            urls = [f"<url><loc>{_base}{p}</loc><changefreq>{f}</changefreq></url>" for p, f in (
                ("/", "always"), ("/today", "hourly"), ("/map", "hourly"), ("/archive", "hourly"),
                ("/ask", "monthly"), ("/alerts", "monthly"), ("/privacy", "yearly"))]
            urls += [f"<url><loc>{_base}/today?day={d}</loc></url>" for d in days]
            urls += [f"<url><loc>{_base}/i/{r['id']}</loc><lastmod>"
                     f"{datetime.fromtimestamp(r['updated_at'] or r['started_at']).strftime('%Y-%m-%d')}</lastmod></url>"
                     for r in rows]
            _sitemap.update(at=time.time(), xml='<?xml version="1.0" encoding="UTF-8"?>'
                            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + "".join(urls) + "</urlset>")
        return Response(_sitemap["xml"], media_type="application/xml")

    @app.get("/robots.txt", include_in_schema=False)
    async def robots():
        return PlainTextResponse(_ROBOTS, media_type="text/plain")

    # ---------------- API ----------------
    @app.get("/api/status")
    async def status(request: Request):
        return core.status_dict(full=getattr(request.state, "role", "") == "admin")

    @app.get("/api/transmissions")
    async def list_transmissions(
        q: str = "", system: str = "", grp: str = Query("", alias="group"), channel: str = "", tgid: str = "",
        since: Optional[float] = None, until: Optional[float] = None,
        has_transcript: Optional[bool] = None, min_duration: Optional[float] = None,
        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=MAX_ID), order: str = "desc",
        device: str = "",
    ):
        try:
            rows, total = await asyncio.to_thread(
                core.db.search, q, system, grp, channel, tgid, since, until, has_transcript, min_duration,
                limit, offset, order, device)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"total": total, "limit": limit, "offset": offset, "items": rows}

    @app.get("/api/transmissions/{tx_id}")
    async def get_transmission(tx_id: TxId):
        row = await asyncio.to_thread(core.db.get_public, tx_id)
        if not row:
            raise HTTPException(status_code=404, detail="not found")
        return row

    @app.get("/api/incidents/{inc_id}")
    async def get_incident(inc_id: TxId):
        """One incident with its recorded calls, for the incident's own (shareable) page."""
        inc = await asyncio.to_thread(core.db.incident_public, inc_id)
        if not inc:
            raise HTTPException(status_code=404, detail="not found")
        inc["categories"] = CATEGORY_LABELS
        return inc

    @app.get("/api/active")
    async def active_incidents():
        """Incidents going on right now (traffic in the last 30 minutes), for the banner on the live page."""
        rows = await asyncio.to_thread(core.db.incidents_active, time.time() - 1800)
        return {"incidents": rows, "categories": CATEGORY_LABELS}

    report_hits: dict[str, list[float]] = {}
    _REASONS = {"wrong": "Something here is wrong", "remove": "A person named here asks for it to be removed",
                "location": "The location is wrong", "other": "Something else"}

    @app.post("/api/report")
    async def report_problem(request: Request, body: dict):
        """A visitor reports a problem with an incident or a call; it lands on the admin page."""
        ip = getattr(request.state, "real_ip", None) or (request.client.host if request.client else "")
        who, now = limit_key(ip), time.time()
        hits = [t for t in report_hits.get(who, []) if now - t < 3600]
        if len(hits) >= 5:
            raise HTTPException(status_code=429, detail="Too many reports from this connection. Try again in an hour.")
        kind, ref = body.get("kind"), body.get("id")
        message = " ".join(str(body.get("message") or "").split())[:2000]
        if kind not in ("incident", "call") or not isinstance(ref, int) or not 0 <= ref <= MAX_ID:
            raise HTTPException(status_code=400, detail="That report could not be read.")
        if len(message) < 10:
            raise HTTPException(status_code=400, detail="Please say what the problem is, in a sentence or two.")
        found = await asyncio.to_thread(core.db.incident_public if kind == "incident" else core.db.get_public, ref)
        if not found:
            raise HTTPException(status_code=404, detail="That page no longer exists.")
        report_hits[who] = hits + [now]
        if len(report_hits) > 5000:
            for k in [k for k, v in report_hits.items() if not v or now - v[-1] > 3600]:
                report_hits.pop(k, None)
        reason = body.get("reason") if body.get("reason") in _REASONS else "other"
        contact = " ".join(str(body.get("contact") or "").split())[:200]
        await asyncio.to_thread(core.db.report_add, _hash_ip(ip), kind, ref, reason, message, contact)
        return {"ok": True}

    @app.get("/api/admin/reports", dependencies=[Depends(admin)])
    async def admin_reports():
        return {"reports": await asyncio.to_thread(core.db.reports_list), "reasons": _REASONS,
                "hidden": await asyncio.to_thread(core.db.incidents_hidden),
                "hidden_calls": await asyncio.to_thread(core.db.calls_hidden)}

    @app.post("/api/admin/reports/{report_id}", dependencies=[Depends(admin)])
    async def admin_report_set(report_id: TxId, body: dict):
        status = body.get("status")
        if status not in ("new", "done"):
            raise HTTPException(status_code=400, detail="status must be new or done")
        if not await asyncio.to_thread(core.db.report_set, report_id, status):
            raise HTTPException(status_code=404, detail="not found")
        return {"ok": True}

    @app.get("/api/admin/transmission/{tx_id}", dependencies=[Depends(admin)])
    async def admin_transmission(tx_id: TxId):
        """A call as the owner sees it: hidden ones included."""
        row = await asyncio.to_thread(core.db.get_public, tx_id, True)
        if not row:
            raise HTTPException(status_code=404, detail="not found")
        return row

    @app.post("/api/admin/transmission/{tx_id}", dependencies=[Depends(admin)])
    async def admin_transmission_hide(tx_id: TxId, body: dict):
        """Hide one recorded call from visitors (Live, Archive, search, its own page, its audio), or show it again."""
        if not isinstance(body.get("hidden"), bool):
            raise HTTPException(status_code=400, detail="hidden must be true or false")
        if not await asyncio.to_thread(core.db.tx_set_hidden, tx_id, body["hidden"]):
            raise HTTPException(status_code=404, detail="not found")
        if body["hidden"]:
            core.bus.publish_json({"type": "tx_deleted", "id": tx_id})
        return {"ok": True}

    @app.get("/api/admin/incident/{inc_id}", dependencies=[Depends(admin)])
    async def admin_incident(inc_id: TxId):
        """An incident as the owner sees it: hidden ones included, with the hand-edit details."""
        inc = await asyncio.to_thread(core.db.incident_public, inc_id, True)
        if not inc:
            raise HTTPException(status_code=404, detail="not found")
        inc["categories"] = CATEGORY_LABELS
        return inc

    @app.post("/api/admin/incident/{inc_id}", dependencies=[Depends(admin)])
    async def admin_incident_edit(inc_id: TxId, body: dict):
        """Correct an incident by hand: its words, category, level, map pin, or hide it from visitors."""
        f: dict = {}
        for k, limit in (("title", 200), ("summary", 4000), ("location", 300)):
            if isinstance(body.get(k), str):
                f[k] = " ".join(body[k].split())[:limit]
        if body.get("category") in CATEGORY_LABELS:
            f["category"] = body["category"]
        if isinstance(body.get("severity"), int) and 0 <= body["severity"] <= 3:
            f["severity"] = body["severity"]
        if isinstance(body.get("hidden"), bool):
            f["hidden"] = body["hidden"]
        if body.get("unlock") is True:
            f["unlock"] = True
        if "pin" in body:
            pin = body["pin"]
            if pin is None:
                f["pin"] = None
            elif (isinstance(pin, list) and len(pin) == 2 and all(isinstance(x, (int, float)) for x in pin)
                  and -90 <= pin[0] <= 90 and -180 <= pin[1] <= 180
                  # within about 150 miles of the area when the station has said where it is
                  and (not (_area.lat or _area.lon) or (abs(pin[0] - _area.lat) <= 2.5 and abs(pin[1] - _area.lon) <= 3.0))):
                f["pin"] = (float(pin[0]), float(pin[1]))
            else:
                raise HTTPException(status_code=400, detail=f"The pin must be a latitude and longitude in or near {_area.label}.")
        if not f and not isinstance(body.get("hide_calls"), bool):
            raise HTTPException(status_code=400, detail="nothing to change")
        if f and not await asyncio.to_thread(core.db.incident_edit, inc_id, f):
            raise HTTPException(status_code=404, detail="not found")
        if isinstance(body.get("hide_calls"), bool):        # its recorded calls too, everywhere on the site
            ids = await asyncio.to_thread(core.db.incident_calls_set_hidden, inc_id, body["hide_calls"])
            if body["hide_calls"]:
                for tx_id in ids:
                    core.bus.publish_json({"type": "tx_deleted", "id": tx_id})
        _sitemap["at"] = 0.0
        removed = False
        if f.get("hidden"):                 # a hidden incident's Facebook post comes down too
            post_id = await asyncio.to_thread(core.db.incident_post_id, inc_id)
            if post_id and await asyncio.to_thread(core.facebook.delete, post_id):
                await asyncio.to_thread(core.db.incident_set_post_id, inc_id, "")
                removed = True
        return {"ok": True, "facebook_post_removed": removed}

    # ---- the site's Facebook Page (facebook.py): connect it, choose what is posted
    def _fb(fn, *a):
        try:
            return fn(*a)
        except FacebookError as e:
            raise HTTPException(status_code=409, detail=str(e)) from None

    @app.get("/api/admin/facebook", dependencies=[Depends(admin)])
    async def facebook_status():
        return await asyncio.to_thread(core.facebook.status)

    @app.post("/api/admin/facebook/connect", dependencies=[Depends(admin)])
    async def facebook_connect(body: dict):
        vals = [str(body.get(k) or "").strip() for k in ("app_id", "app_secret", "user_token")]
        if not all(vals) or not vals[0].isdigit() or any(len(v) > 600 for v in vals):
            raise HTTPException(status_code=400, detail="Fill in the app ID, the app secret and the token.")
        page_id = str(body.get("page_id") or "").strip()
        return await asyncio.to_thread(_fb, core.facebook.connect, *vals, page_id if page_id.isdigit() else "")

    @app.post("/api/admin/facebook/settings", dependencies=[Depends(admin)])
    async def facebook_settings(body: dict):
        return {"options": await asyncio.to_thread(core.facebook.set_options, body)}

    @app.post("/api/admin/facebook/test", dependencies=[Depends(admin)])
    async def facebook_test():
        """One real, public post on the Page, to prove the connection."""
        post_id = await asyncio.to_thread(
            _fb, core.facebook.post,
            f"{cfg.server.site_name} is now on Facebook. Significant incidents heard on public-safety radio in "
            f"{_area.label} will be posted here, with a link to the recordings.", _base + "/")
        return {"ok": True, "post_id": post_id}

    @app.post("/api/admin/facebook/disconnect", dependencies=[Depends(admin)])
    async def facebook_disconnect():
        await asyncio.to_thread(core.facebook.disconnect)
        return {"ok": True}

    @app.get("/api/facets")
    async def facets():
        return await asyncio.to_thread(core.db.facets)

    @app.get("/api/stats")
    async def stats():
        return await asyncio.to_thread(core.db.stats)

    @app.get("/api/notes")
    async def notes():
        """Active admin announcements shown to visitors on the live page."""
        return {"notes": await asyncio.to_thread(core.db.notes_public)}

    def _day(day: str) -> str:
        """A local calendar day as YYYY-MM-DD; '' or 'today' mean today."""
        if day in ("", "today"):
            return time.strftime("%Y-%m-%d")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD")
        try:
            day_bounds(day)
        except (ValueError, OverflowError, OSError):
            raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD") from None
        return day

    @app.get("/api/today")
    async def today(day: str = ""):
        """The AI-written summary and incident list for one local day (empty until the Claude features run)."""
        day = _day(day)
        since, until = day_bounds(day)
        incidents = await asyncio.to_thread(core.db.incidents_between, since, until)
        summary = await asyncio.to_thread(core.db.summary_get, day)
        days = await asyncio.to_thread(core.db.summary_days)
        return {"day": day, "enabled": core.ai.ready, "categories": CATEGORY_LABELS,
                "summary": ({"text": summary["text"], "created_at": summary["created_at"], "final": bool(summary["final"])}
                            if summary and summary["text"] else None),
                "incidents": incidents, "days": days}

    @app.get("/api/summary")
    async def period_summary(kind: str = "week", start: str = ""):
        """The AI-written summary of one week (Sunday to Saturday) or calendar month. `start` is any day in
        it (default: the one in progress). Lists the significant incidents and the days that have a summary."""
        if kind not in ("week", "month"):
            raise HTTPException(status_code=400, detail="kind must be week or month")
        start = period_start(kind, datetime.strptime(_day(start), "%Y-%m-%d"))
        since, until = period_bounds(kind, start)
        last_day = datetime.fromtimestamp(until - 3600).strftime("%Y-%m-%d")
        summary = await asyncio.to_thread(core.db.period_get, kind, start)
        incidents = await asyncio.to_thread(core.db.incidents_map, since, until, 5000)
        stats = await asyncio.to_thread(core.db.period_stats, since, until)
        days = await asyncio.to_thread(core.db.summaries_between, start, last_day)
        arrests = await asyncio.to_thread(core.db.arrests_between, since, until)
        return {"kind": kind, "start": start, "end": last_day, "enabled": core.ai.ready,
                "categories": CATEGORY_LABELS,
                "summary": ({"text": summary["text"], "created_at": summary["created_at"], "final": bool(summary["final"])}
                            if summary and summary["text"] else None),
                "incidents": [i for i in incidents if i["severity"] >= 2], "stats": stats,
                "arrests": arrests,
                "days": [{"day": d["day"], "incidents": d["incidents"]} for d in days],
                "periods": await asyncio.to_thread(core.db.period_starts, kind)}

    @app.get("/api/map")
    async def incident_map(day: str = "", days: float = Query(1.0, gt=0, le=90)):
        """Incidents for the map page: one local day (`day`) or the last `days` days. Those the lookup could
        not place come back with lat/lon null so the page can still list them."""
        if day:
            since, until = day_bounds(_day(day))
        else:
            until = time.time() + 1
            since = until - days * 86400
        rows = await asyncio.to_thread(core.db.incidents_map, since, until)
        return {"since": since, "until": until, "categories": CATEGORY_LABELS, "incidents": rows,
                "centre": [_area.lat, _area.lon]}

    # ---------------- ask the archive (visitors) ----------------
    ask_hits: dict[str, list[float]] = {}
    ask_cache: dict[str, tuple[float, dict]] = {}
    ask_slots = asyncio.Semaphore(2)

    def _ask_open() -> bool:
        return core.ai.ready and cfg.ai.ask and cfg.ai.ask_public

    @app.get("/api/ask")
    async def ask_info():
        return {"enabled": _ask_open(), "per_hour": cfg.ai.ask_public_per_hour, "max_length": 300}

    @app.post("/api/ask")
    async def ask_public(request: Request, body: dict):
        """A visitor's question about the archive. Limited per visitor, per day (estimated spend) and to two at once."""
        if not _ask_open():
            raise HTTPException(status_code=503, detail="Questions are switched off at the moment.")
        question = " ".join(str(body.get("question", "")).split())
        if len(question) < 5:
            raise HTTPException(status_code=400, detail="Please type a question.")
        if len(question) > 300:
            raise HTTPException(status_code=400, detail="Please keep the question under 300 characters.")
        now = time.time()
        key = question.lower()
        cached = ask_cache.get(key)
        if cached and now - cached[0] < 900:
            return cached[1]
        ip = getattr(request.state, "real_ip", None) or (request.client.host if request.client else "")
        who = limit_key(ip)
        is_admin = getattr(request.state, "role", "") == "admin"
        hits = [t for t in ask_hits.get(who, []) if now - t < 3600]
        if not is_admin and len(hits) >= cfg.ai.ask_public_per_hour:
            wait = max(1, round((3600 - (now - hits[0])) / 60))
            raise HTTPException(status_code=429, detail=f"That is the limit of {cfg.ai.ask_public_per_hour} questions "
                                                        f"an hour. Try again in about {wait} minutes.")
        if ask_slots.locked():
            raise HTTPException(status_code=429, detail="Busy answering other questions. Try again in a minute.")
        ask_hits[who] = hits + [now]
        if len(ask_hits) > 5000:
            for k in [k for k, v in ask_hits.items() if not v or now - v[-1] > 3600]:
                ask_hits.pop(k, None)
        async with ask_slots:
            try:
                result = await asyncio.to_thread(core.ai.ask, question, True)
            except Exception as e:  # noqa: BLE001
                budget = type(e).__name__ == "BudgetReached"
                log.warning("visitor question failed: %s: %s", type(e).__name__, str(e)[:200])
                await asyncio.to_thread(core.db.ask_log_add, _hash_ip(ip), question, type(e).__name__, False)
                raise HTTPException(
                    status_code=429 if budget else 502,
                    detail="Today's allowance of questions has been used up. It starts again at midnight." if budget
                    else "The question could not be answered just now. Please try again in a little while.") from None
        ask_cache[key] = (now, result)
        if len(ask_cache) > 500:
            for k in [k for k, v in ask_cache.items() if now - v[0] > 900]:
                ask_cache.pop(k, None)
        await asyncio.to_thread(core.db.ask_log_add, _hash_ip(ip), question, result.get("answer", ""), True)
        return result

    # ---- alerts (web push): a visitor's browser subscription and choices, see push.py
    push_hits: dict[str, list[float]] = {}

    def _push_limit(request: Request, per_hour: int = 30) -> None:
        ip = getattr(request.state, "real_ip", None) or (request.client.host if request.client else "")
        who, now = limit_key(ip), time.time()
        hits = [t for t in push_hits.get(who, []) if now - t < 3600]
        if len(hits) >= per_hour and getattr(request.state, "role", "") != "admin":
            raise HTTPException(status_code=429, detail="Too many changes. Try again in a while.")
        push_hits[who] = hits + [now]
        if len(push_hits) > 5000:
            for k in [k for k, v in push_hits.items() if not v or now - v[-1] > 3600]:
                push_hits.pop(k, None)

    @app.get("/api/push")
    async def push_info():
        return {"enabled": core.push.ready, "key": core.push.public_key,
                "types": [{"id": k, "label": v[0]} for k, v in PUSH_TYPES.items()],
                "default_types": PUSH_DEFAULT_TYPES, "towns": core.push.town_names}

    @app.post("/api/push/subscribe")
    async def push_subscribe(request: Request, body: dict):
        """Turn alerts on for one browser, or change its choices."""
        if not core.push.ready:
            raise HTTPException(status_code=503, detail="Alerts are switched off at the moment.")
        _push_limit(request)
        sub = valid_subscription(body.get("subscription"))
        if not sub:
            raise HTTPException(status_code=400, detail="That browser's alert details could not be read.")
        known = await asyncio.to_thread(core.db.push_sub_get, sub["endpoint"])
        if not known and await asyncio.to_thread(core.db.push_count) >= cfg.push.max_subscribers:
            raise HTTPException(status_code=503, detail="Alerts are full at the moment.")
        prefs = clean_prefs(body.get("prefs"), core.push.town_names)
        if not known:
            # a first notification, which also proves the subscription is real before a place is kept for it
            how = await asyncio.to_thread(core.push.welcome, sub)
            if how == "later":
                raise HTTPException(status_code=503, detail="Alerts could not be turned on just now. Please try again in a few minutes.")
            if how != "ok":
                raise HTTPException(status_code=400, detail="This browser's alert details were not accepted. Please try again.")
        await asyncio.to_thread(core.db.push_sub_put, sub, prefs)
        return {"ok": True, "prefs": prefs, "welcomed": not known}

    @app.post("/api/push/unsubscribe")
    async def push_unsubscribe(request: Request, body: dict):
        _push_limit(request)
        endpoint = body.get("endpoint")
        if isinstance(endpoint, str) and len(endpoint) <= 1000:
            await asyncio.to_thread(core.db.push_sub_delete, endpoint)
        return {"ok": True}

    @app.post("/api/push/test")
    async def push_test(request: Request, body: dict):
        """Send one test notification to the browser asking for it."""
        _push_limit(request, 10)
        endpoint = body.get("endpoint")
        if not isinstance(endpoint, str) or len(endpoint) > 1000:
            raise HTTPException(status_code=400, detail="Turn alerts on first.")
        if not await asyncio.to_thread(core.push.send_test, endpoint):
            raise HTTPException(status_code=409, detail="The test could not be sent. Turn alerts off and on again.")
        return {"ok": True}

    @app.post("/api/admin/push/owner", dependencies=[Depends(admin)])
    async def push_owner(body: dict):
        """Whether this device gets the owner's "something is wrong with the site" alerts; `on` changes it."""
        endpoint = body.get("endpoint")
        if not isinstance(endpoint, str) or not endpoint or len(endpoint) > 1000:
            raise HTTPException(status_code=400, detail="Turn alerts on for this device first, on the Alerts page.")
        if isinstance(body.get("on"), bool):
            if not await asyncio.to_thread(core.push.owner_set, endpoint, body["on"]):
                raise HTTPException(status_code=409, detail="Turn alerts on for this device first, on the Alerts page.")
            if body["on"]:
                await asyncio.to_thread(core.push.owner_notify, "Problem alerts are on",
                                        "This device will be told when the radio audio, the data cable or "
                                        "transcription stops working, and when it is fixed.", "owner-on")
        eps = await asyncio.to_thread(core.push.owner_endpoints)
        return {"on": endpoint in eps, "devices": len(eps)}

    @app.get("/api/admin/push", dependencies=[Depends(admin)])
    async def push_admin():
        return {"status": await asyncio.to_thread(core.push.status),
                "subscribers": await asyncio.to_thread(core.db.push_prefs_summary)}

    @app.get("/audio/{tx_id}")
    async def audio(tx_id: TxId, request: Request):
        rel = await asyncio.to_thread(core.db.audio_path, tx_id, getattr(request.state, "role", "") == "admin")
        if not rel:
            raise HTTPException(status_code=404, detail="not found")
        p = core.recorder.audio_file(rel)
        if not p:
            raise HTTPException(status_code=404, detail="audio file missing")
        media = {"mp3": "audio/mpeg", "opus": "audio/ogg", "wav": "audio/wav"}.get(p.suffix.lstrip("."), "application/octet-stream")
        return FileResponse(p, media_type=media, filename=p.name)

    # ---------------- admin ----------------
    @app.post("/api/admin/retranscribe/{tx_id}", dependencies=[Depends(admin)])
    async def retranscribe(tx_id: TxId):
        row = core.db.get(tx_id)
        if not row:
            raise HTTPException(status_code=404, detail="not found")
        audio = await asyncio.to_thread(core.recorder.load_audio, row["audio_path"] or "")
        if audio is None:
            raise HTTPException(status_code=404, detail="audio missing")
        core.db.update(tx_id, transcript_status="queued")
        ok = core.stt.submit(tx_id, audio, {"system": row["system"], "group": row["grp"], "channel": row["channel"]})
        if not ok and core.stt.cfg.enabled:
            raise HTTPException(status_code=503, detail="transcription backlog full")
        return {"ok": True, "queued": core.stt.backlog}

    @app.post("/api/admin/announce/{tx_id}", dependencies=[Depends(admin)])
    async def announce(tx_id: TxId):
        """Push an externally-inserted transmission (e.g. airband/DMR) onto the live feed as a tx_new
        card, so it shows on the live page in its time slot just like a scanner clip. The transcript
        fills in later via the normal `transcript` event once the shared Whisper finishes."""
        row = core.db.get(tx_id)
        if not row:
            raise HTTPException(status_code=404, detail="not found")
        core.bus.publish_json({"type": "tx_new", "tx": row})
        return {"ok": True}

    @app.delete("/api/admin/transmissions/{tx_id}", dependencies=[Depends(admin)])
    async def delete_transmission(tx_id: TxId):
        rel = core.db.delete(tx_id)
        if rel is None:
            raise HTTPException(status_code=404, detail="not found")
        p = core.recorder.audio_file(rel)
        if p:
            p.unlink(missing_ok=True)
        core.bus.publish_json({"type": "tx_deleted", "id": tx_id})
        return {"ok": True}

    @app.post("/api/admin/scanner/command", dependencies=[Depends(admin)])
    async def scanner_command(body: dict):
        """Send a raw remote command (e.g. {"cmd": "KEY,H,P"}) - requires the real serial link."""
        if not isinstance(core.scanner, ScannerLink):
            raise HTTPException(status_code=400, detail="no serial scanner link")
        cmd = body.get("cmd")
        cmd = cmd.strip() if isinstance(cmd, str) else ""
        if not valid_scanner_command(cmd):
            raise HTTPException(status_code=400, detail="refused")
        try:
            resp = await asyncio.to_thread(core.scanner.command, cmd)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=str(e))
        return {"response": resp}

    # ---------------- Claude features (admin) ----------------
    def _ai_ready():
        if not core.ai.ready:
            raise HTTPException(status_code=400, detail="Claude features are " + core.ai.state())

    @app.get("/api/admin/ai", dependencies=[Depends(admin)])
    async def ai_status(days: int = Query(30, ge=1, le=365)):
        return {"status": await asyncio.to_thread(core.ai.status, True),
                "usage": await asyncio.to_thread(core.db.usage_report, days)}

    @app.post("/api/admin/ai/backfill", dependencies=[Depends(admin)])
    async def ai_backfill(body: dict):
        """Queue older transcribed clips for the Claude pass. {"days": 7}"""
        _ai_ready()
        try:
            days = float(body.get("days", 1))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="days must be a number") from None
        if not 0 < days <= 400:
            raise HTTPException(status_code=400, detail="days must be between 0 and 400")
        n = await asyncio.to_thread(core.ai.backfill, days, 20000)
        return {"queued": n, "backlog": core.ai.backlog}

    @app.post("/api/admin/ai/summarize", dependencies=[Depends(admin)])
    async def ai_summarize(body: dict):
        """Group one day's labelled clips into incidents and rewrite its summary. {"day": "YYYY-MM-DD"}"""
        _ai_ready()
        day = _day(str(body.get("day", "")))
        try:
            return await asyncio.to_thread(core.ai.rebuild_day, day)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"{type(e).__name__}: {str(e)[:200]}") from None

    @app.get("/api/admin/ask/log", dependencies=[Depends(admin)])
    async def ask_log():
        """What visitors have asked lately (visitor shown as the same salted hash the visitor pages use)."""
        return {"items": await asyncio.to_thread(core.db.ask_log_recent, 40)}

    @app.get("/api/admin/map", dependencies=[Depends(admin)])
    async def map_status():
        return {"ready": core.geo.ready, **(await asyncio.to_thread(core.db.geo_counts))}

    @app.post("/api/admin/map/rebuild", dependencies=[Depends(admin)])
    async def map_rebuild():
        """Look every incident's location up again (after new map data, or to retry ones that failed)."""
        return {"reset": await asyncio.to_thread(core.db.geo_reset)}

    @app.post("/api/admin/ask", dependencies=[Depends(admin)])
    async def ai_ask(body: dict):
        question = str(body.get("question", "")).strip()
        if not question:
            raise HTTPException(status_code=400, detail="empty question")
        _ai_ready()
        if not cfg.ai.ask:
            raise HTTPException(status_code=400, detail="ask-the-archive is turned off")
        try:
            return await asyncio.to_thread(core.ai.ask, question)
        except Exception as e:  # noqa: BLE001
            budget = type(e).__name__ == "BudgetReached"
            raise HTTPException(status_code=429 if budget else 502,
                                detail="daily AI budget reached" if budget
                                else f"{type(e).__name__}: {str(e)[:200]}") from None

    # ---------------- site notes (visitor-facing announcements) ----------------
    _NOTE_LEVELS = {"info", "warn", "ok", "maint"}

    @app.get("/api/admin/notes", dependencies=[Depends(admin)])
    async def admin_notes_list():
        return {"notes": await asyncio.to_thread(core.db.notes_all)}

    @app.post("/api/admin/notes", dependencies=[Depends(admin)])
    async def admin_notes_create(body: dict):
        level = str(body.get("level", "info")).strip().lower()
        if level not in _NOTE_LEVELS:
            raise HTTPException(status_code=400, detail="bad level")
        title = str(body.get("title", "")).strip()[:120]
        text = str(body.get("body", "")).strip()[:2000]
        if not title and not text:
            raise HTTPException(status_code=400, detail="empty note")
        note = await asyncio.to_thread(core.db.note_add, level, title, text,
                                       bool(body.get("active", True)), bool(body.get("pinned", False)))
        core.bus.publish_json({"type": "notes"})
        return note

    @app.patch("/api/admin/notes/{note_id}", dependencies=[Depends(admin)])
    async def admin_notes_update(note_id: TxId, body: dict):
        fields: dict = {}
        if "level" in body:
            lv = str(body["level"]).strip().lower()
            if lv not in _NOTE_LEVELS:
                raise HTTPException(status_code=400, detail="bad level")
            fields["level"] = lv
        if "title" in body:
            fields["title"] = str(body["title"]).strip()[:120]
        if "body" in body:
            fields["body"] = str(body["body"]).strip()[:2000]
        if "active" in body:
            fields["active"] = bool(body["active"])
        if "pinned" in body:
            fields["pinned"] = bool(body["pinned"])
        note = await asyncio.to_thread(lambda: core.db.note_update(note_id, **fields))
        if note is None:
            raise HTTPException(status_code=404, detail="not found")
        core.bus.publish_json({"type": "notes"})
        return note

    @app.delete("/api/admin/notes/{note_id}", dependencies=[Depends(admin)])
    async def admin_notes_delete(note_id: TxId):
        ok = await asyncio.to_thread(core.db.note_delete, note_id)
        if not ok:
            raise HTTPException(status_code=404, detail="not found")
        core.bus.publish_json({"type": "notes"})
        return {"ok": True}

    # ---------------- transcript review (training-data collection) ----------------
    @app.get("/api/admin/check", dependencies=[Depends(admin)])
    async def admin_check():
        return {"ok": True}

    @app.get("/api/admin/visitors", dependencies=[Depends(admin)])
    async def admin_visitors(days: int = Query(14, ge=1, le=90)):
        stats = await asyncio.to_thread(core.db.visit_stats, days)
        stats["online_now"] = core.bus.listener_count
        bots = await asyncio.to_thread(core.db.bot_stats, days, 0)
        stats["bots"] = {"today_seen": bots["today_seen"], "today_blocked": bots["today_blocked"],
                         "total_seen": bots["total_seen"], "total_blocked": bots["total_blocked"]}
        return stats

    @app.get("/api/admin/bots", dependencies=[Depends(admin)])
    async def admin_bots(days: int = Query(14, ge=1, le=90), recent: int = Query(25, ge=0, le=200)):
        return await asyncio.to_thread(core.db.bot_stats, days, recent)

    @app.get("/api/admin/visitor-list", dependencies=[Depends(admin)])
    async def admin_visitor_list(limit: int = Query(200, ge=1, le=1000)):
        return {"visitors": await asyncio.to_thread(core.db.visitor_list, limit)}

    @app.get("/api/admin/visitor/{ip_hash}", dependencies=[Depends(admin)])
    async def admin_visitor_detail(ip_hash: str):
        return await asyncio.to_thread(core.db.visitor_detail, ip_hash)

    @app.get("/api/admin/locations", dependencies=[Depends(admin)])
    async def admin_locations(lookup: bool = True):
        """Visitor locations for the map. Resolves any not-yet-geolocated IPs first (bounded)."""
        resolved = 0
        if lookup:
            resolved = await asyncio.to_thread(geolocate_pending, 100)
        points = await asyncio.to_thread(core.db.locations)
        pending = sum(1 for p in points if p["status"] in ("", "pending"))
        return {"points": points, "resolved": resolved, "pending": pending}

    @app.get("/api/admin/review/stats", dependencies=[Depends(admin)])
    async def review_stats():
        return await asyncio.to_thread(core.db.review_stats)

    @app.get("/api/admin/review/next", dependencies=[Depends(admin)])
    async def review_next(
        mode: str = "worst", only_unreviewed: bool = True, system: str = "",
        grp: str = Query("", alias="group"), channel: str = "", min_duration: float = 0.0,
        limit: int = Query(1, ge=1, le=20), after_id: Optional[int] = Query(None, ge=0, le=MAX_ID),
        status: str = "",
    ):
        rows = await asyncio.to_thread(core.db.review_queue, mode, only_unreviewed, system, grp,
                                       channel, min_duration, limit, after_id, status)
        return {"items": rows}

    @app.post("/api/admin/review/{tx_id}", dependencies=[Depends(admin)])
    async def save_review(tx_id: TxId, body: dict):
        status = str(body.get("status", "")).strip()
        if status not in ("corrected", "approved", "skipped", "junk"):
            raise HTTPException(status_code=400, detail="bad status")
        text = str(body.get("text", "")).strip()[:2000]
        if status == "junk":
            rel = core.db.delete(tx_id)
            if rel:
                pth = core.recorder.audio_file(rel)
                if pth:
                    pth.unlink(missing_ok=True)
            core.bus.publish_json({"type": "tx_deleted", "id": tx_id})
            return {"ok": True, "deleted": True, "stats": core.db.review_stats()}
        ok = await asyncio.to_thread(core.db.save_correction, tx_id, text, status)
        if not ok:
            raise HTTPException(status_code=404, detail="not found")
        return {"ok": True, "stats": core.db.review_stats()}

    @app.post("/api/admin/export/training", dependencies=[Depends(admin)])
    async def export_training(body: dict = None):
        rows = await asyncio.to_thread(core.db.training_rows)
        if not rows:
            raise HTTPException(status_code=400, detail="no reviewed clips yet")
        import random as _r
        out_dir = cfg.resolve("data/training")
        out_dir.mkdir(parents=True, exist_ok=True)
        rng = _r.Random(13); rng.shuffle(rows)
        n_val = max(1, int(len(rows) * 0.1))
        splits = {"val": rows[:n_val], "train": rows[n_val:]}
        rec_root = core.recorder.root
        written = {}
        for name, items in splits.items():
            path = out_dir / f"{name}.jsonl"
            with open(path, "w", encoding="utf-8") as f:
                for it in items:
                    ap = (rec_root / it["audio_path"]).resolve()
                    f.write(json.dumps({"audio": str(ap), "text": it["text"],
                                        "duration": it["duration"], "id": it["id"]}) + "\n")
            written[name] = len(items)
        return {"ok": True, "dir": str(out_dir), "train": written["train"], "val": written["val"]}

    # ---------------- live audio as an MP3 stream ----------------
    _streams_by_ip: dict[str, int] = {}

    @app.get("/live.mp3", include_in_schema=False)
    async def live_mp3(request: Request):
        """The radio as an endless MP3, for the page's audio player (and any player that takes a stream address)."""
        ip = getattr(request.state, "real_ip", None) or (request.client.host if request.client else "")
        key = limit_key(ip)
        if _streams_by_ip.get(key, 0) >= cfg.server.max_ws_per_ip:
            raise HTTPException(status_code=429, detail="too many streams")
        q = core.stream.open()
        if q is None:
            raise HTTPException(status_code=503, detail="live stream unavailable")
        _streams_by_ip[key] = _streams_by_ip.get(key, 0) + 1

        async def body():
            try:
                while True:
                    chunk = await q.get()
                    if chunk is None:
                        break
                    yield chunk
            finally:
                core.stream.close(q)
                _streams_by_ip[key] -= 1
                if _streams_by_ip[key] <= 0:
                    _streams_by_ip.pop(key, None)

        return StreamingResponse(body(), media_type="audio/mpeg", headers={
            "cache-control": "no-store, no-transform", "x-accel-buffering": "no", "accept-ranges": "none"})

    # ---------------- WebSocket ----------------
    @app.websocket("/ws/live")
    async def ws_live(ws: WebSocket):
        if core.bus.listener_count >= cfg.server.max_live_listeners:
            await ws.close(code=1013)
            return
        await ws.accept()
        sub = core.bus.subscribe()
        # per-session listen tracking (connect time + accumulated audio-on time), filed on disconnect
        connected_at = time.time()
        audio_accum = 0.0
        audio_since = None
        sess_ip = _hash_ip((ws.scope.get("state") or {}).get("real_ip") or
                           (ws.client.host if ws.client else ""))
        sess_ua = ws.headers.get("user-agent", "")
        sess_path = ws.headers.get("referer", "")
        diag_left = 80                            # what the page's audio player reports about itself, for the log

        def set_audio(on: bool, over_socket: bool = True):
            nonlocal audio_accum, audio_since
            now = time.time()
            if on and audio_since is None:
                audio_since = now
            elif not on and audio_since is not None:
                audio_accum += now - audio_since
                audio_since = None
            sub.want_audio = on and over_socket

        try:
            hello = {"type": "hello", "status": core.status_dict(),
                     "recent": await asyncio.to_thread(core.db.recent, 40)}
            cur = core.engine.current()
            if cur:
                m = cur.meta
                hello["current"] = {"started_at": cur.started_at, "system": m.system, "group": m.group,
                                    "channel": m.channel, "freq_mhz": m.freq_mhz, "tgid": m.tgid,
                                    "modulation": m.modulation, "source": cur.source}
            await ws.send_text(json.dumps(hello, default=str))

            async def reader():
                nonlocal diag_left
                while True:
                    msg = await ws.receive_text()
                    try:
                        data = json.loads(msg)
                    except json.JSONDecodeError:
                        continue
                    if "audio" in data:
                        set_audio(bool(data["audio"]))
                    elif "listening" in data:               # playing /live.mp3: count the time, send no audio here
                        set_audio(bool(data["listening"]), over_socket=False)
                    if "diag" in data and diag_left > 0:
                        diag_left -= 1
                        log.info("live audio [%s] %s | %s", sess_ip[:6],
                                 re.sub(r"[^ -~]", "?", str(data["diag"]))[:300], sess_ua[:140])
                    if data.get("ping"):
                        await ws.send_text(json.dumps({"type": "pong", "t": time.time()}))

            async def writer():
                while True:
                    item = await sub.queue.get()
                    if isinstance(item, (bytes, bytearray)):
                        await ws.send_bytes(item)
                    else:
                        await ws.send_text(item)

            r, w = asyncio.create_task(reader()), asyncio.create_task(writer())
            done, pending = await asyncio.wait({r, w}, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            for t in done:
                exc = t.exception()
                if exc and not isinstance(exc, WebSocketDisconnect):
                    log.debug("ws ended: %r", exc)
        except WebSocketDisconnect:
            pass
        finally:
            core.bus.unsubscribe(sub)
            set_audio(False)                      # flush any open audio interval
            ended = time.time()
            duration = ended - connected_at
            if duration >= 1.0:                   # ignore instant connect/drops
                try:
                    asyncio.get_running_loop().run_in_executor(
                        None, core.db.record_session, sess_ip, connected_at, ended,
                        round(duration, 1), round(audio_accum, 1), sess_path, sess_ua)
                except Exception:  # noqa: BLE001
                    log.debug("session log failed", exc_info=True)

    return app
