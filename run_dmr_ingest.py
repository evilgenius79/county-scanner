"""DMR/NXDN call ingester: receives SDRTrunk 'RdioScanner' call uploads and files them
into the police-scanner archive, reusing the scanner's own Whisper for transcription.

Flow (no changes to the running scanner needed):
  SDRTrunk  --RdioScanner HTTP POST-->  this service (127.0.0.1:7981/api/call-upload)
     -> save call audio into the scanner's recordings tree
     -> INSERT a transmissions row (source='sdr-dmr', transcript_status='pending')
     -> POST the scanner's /api/admin/retranscribe/{id}  (its GPU Whisper does the STT)
  The call then shows up in the scanner's /archive and search like any other.

Run:  python run_dmr_ingest.py [--config config.yaml] [--port 7981]

LEGACY: the SDRTrunk route is not in use (trunk-recorder + run_p25_ingest.py replaced it) and
nothing starts this script. Kept working in case SDRTrunk is used again.
"""
from __future__ import annotations

import argparse
import logging
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Form, Request, UploadFile, File
from fastapi.responses import JSONResponse, PlainTextResponse

import sys
sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent / "tools"))
from scanner_server.config import load_config  # noqa: E402
from ingest_common import Notifier, audio_duration, ingest_token  # noqa: E402

log = logging.getLogger("dmr")


def _slug(s: str) -> str:
    keep = "".join(c if c.isalnum() else "_" for c in (s or "").strip())
    return keep.strip("_")[:32] or "unknown"


# columns we set; everything else uses table defaults
_INSERT = (
    "INSERT INTO transmissions "
    "(started_at, ended_at, duration, system, grp, channel, freq_mhz, tgid, modulation, "
    " source, audio_path, audio_format, transcript_status) "
    "VALUES (:started_at, :ended_at, :duration, :system, :grp, :channel, :freq_mhz, :tgid, "
    ":modulation, :source, :audio_path, :audio_format, 'pending')"
)


def create_app(cfg, scanner_base_url: str, admin_token: str):
    rec_root = cfg.resolve(cfg.recording.dir).resolve()
    db_path = cfg.resolve(cfg.database.path)
    rec_root.mkdir(parents=True, exist_ok=True)
    app = FastAPI(title="DMR ingest", docs_url=None, redoc_url=None)
    state = {"calls": 0, "last": None, "errors": 0}
    notify = Notifier(scanner_base_url, admin_token, log)   # background retries; never blocks an upload

    def store_call(audio_bytes: bytes, ext: str, meta: dict) -> int:
        ts = meta["started_at"]
        dt = datetime.fromtimestamp(ts)
        day = rec_root / dt.strftime("%Y") / dt.strftime("%m") / dt.strftime("%d")
        day.mkdir(parents=True, exist_ok=True)
        stem = dt.strftime("%H%M%S_%f")[:-3] + "_" + _slug(meta.get("channel") or meta.get("tgid") or "dmr")
        path = day / f"{stem}.{ext}"
        path.write_bytes(audio_bytes)
        rel = str(path.relative_to(rec_root)).replace("\\", "/")
        dur = meta["duration"] = audio_duration(path)   # the upload carries no length; measure the audio
        row = {
            "started_at": ts, "ended_at": ts + dur, "duration": dur,
            "system": meta.get("system", "DMR"), "grp": meta.get("grp", ""),
            "channel": meta.get("channel", ""), "freq_mhz": meta.get("freq_mhz"),
            "tgid": str(meta.get("tgid", "")), "modulation": meta.get("modulation", "DMR"),
            "source": "sdr-dmr", "audio_path": rel, "audio_format": ext,
        }
        conn = sqlite3.connect(db_path, timeout=30)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            cur = conn.execute(_INSERT, row)
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    def kick_transcription(tx_id: int):
        notify.post(f"/api/admin/retranscribe/{tx_id}")

    @app.get("/")
    async def status():
        return JSONResponse({"service": "dmr-ingest", **state})

    @app.post("/api/call-upload")
    async def call_upload(
        request: Request,
        audio: UploadFile = File(None),
        key: str = Form(None), system: str = Form(None), systemLabel: str = Form(None),
        test: str = Form(None), dateTime: str = Form(None), frequency: str = Form(None),
        talkgroup: str = Form(None), talkgroupLabel: str = Form(None),
        talkgroupGroup: str = Form(None), talkgroupTag: str = Form(None),
        source: str = Form(None), audioName: str = Form(None), audioType: str = Form(None),
    ):
        # SDRTrunk's connectivity test posts test=1 with no audio -> ack it
        if test and test not in ("0", "false", "False"):
            return PlainTextResponse("incomplete call data: no talkgroup", status_code=200)
        if audio is None:
            return PlainTextResponse("no audio", status_code=200)
        data = await audio.read()
        ext = "mp3"
        name = (audioName or audio.filename or "")
        if "." in name:
            ext = name.rsplit(".", 1)[-1].lower()
            if ext not in ("mp3", "wav", "m4a", "opus", "ogg"):
                ext = "mp3"
        try:
            ts = float(dateTime) if dateTime else time.time()
            if ts > 1e12:   # milliseconds
                ts /= 1000.0
        except ValueError:
            ts = time.time()
        meta = {
            "started_at": ts,
            "system": systemLabel or (f"DMR sys {system}" if system else "DMR"),
            "grp": talkgroupGroup or "",
            "channel": talkgroupLabel or (talkgroup or ""),
            "tgid": talkgroup or "",
            "freq_mhz": (float(frequency) / 1e6) if (frequency or "").isdigit() else None,
            "modulation": (talkgroupTag or "DMR").upper() if (talkgroupTag or "").upper() in ("DMR", "NXDN") else "DMR",
            "duration": 0.0,
        }
        try:
            tx_id = store_call(data, ext, meta)
        except Exception as e:  # noqa: BLE001
            state["errors"] += 1
            log.exception("store failed: %s", e)
            return PlainTextResponse("server error", status_code=500)
        state["calls"] += 1
        state["last"] = {"id": tx_id, "system": meta["system"], "channel": meta["channel"],
                         "tgid": meta["tgid"], "at": ts}
        log.info("call #%d  %s / %s / tg %s  (%d bytes)", tx_id, meta["system"], meta["channel"],
                 meta["tgid"], len(data))
        kick_transcription(tx_id)
        return PlainTextResponse("Call imported successfully.", status_code=200)

    return app


def main():
    ap = argparse.ArgumentParser(description="DMR/NXDN call ingester -> scanner archive")
    ap.add_argument("--config", default=str(Path(__file__).parent / "config.yaml"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7981)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    cfg = load_config(a.config)
    scanner_url = f"http://127.0.0.1:{cfg.server.port}"
    app = create_app(cfg, scanner_url, ingest_token(cfg))
    log.info("DMR ingest on http://%s:%d/api/call-upload  (archive -> %s)", a.host, a.port, scanner_url)
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
