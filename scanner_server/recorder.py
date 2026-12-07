"""Persist finished transmissions: write audio file (ffmpeg encode), DB row, publish events, queue STT."""
from __future__ import annotations

import logging
import queue
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import numpy as np

from .audio import Transmission, write_wav
from .config import RecordingCfg
from .db import Database

log = logging.getLogger("scanner.rec")


class Recorder:
    def __init__(self, cfg: RecordingCfg, base_dir: Path, db: Database, bus, transcriber, rate: int):
        self.cfg = cfg
        self.root = (base_dir / cfg.dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db, self.bus, self.stt, self.rate = db, bus, transcriber, rate
        self.ffmpeg = shutil.which(cfg.ffmpeg) or cfg.ffmpeg
        self.fmt = cfg.format.lower()
        if self.fmt != "wav" and not shutil.which(cfg.ffmpeg):
            log.warning("ffmpeg not found - falling back to WAV recordings")
            self.fmt = "wav"
        self.q: "queue.Queue[tuple[Transmission, np.ndarray]]" = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="recorder", daemon=True)
        self._stop = threading.Event()

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()

    # called from the audio thread
    def on_finished(self, tx: Transmission, audio: np.ndarray):
        self.q.put((tx, audio))

    def _run(self):
        while not self._stop.is_set():
            try:
                tx, audio = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._store(tx, audio)
            except Exception:  # noqa: BLE001
                log.exception("failed to store transmission")

    def _store(self, tx: Transmission, audio: np.ndarray):
        m = tx.meta
        dt = datetime.fromtimestamp(tx.started_at)
        day_dir = self.root / dt.strftime("%Y") / dt.strftime("%m") / dt.strftime("%d")
        stem = dt.strftime("%H%M%S_%f")[:-3] + "_" + _slug(m.channel or m.freq_tgid or "unknown")
        wav_path = day_dir / f"{stem}.wav"
        write_wav(wav_path, audio, self.rate)
        final = wav_path
        if self.fmt in ("mp3", "opus"):
            out = day_dir / f"{stem}.{self.fmt}"
            if self._encode(wav_path, out):
                final = out
                if not self.cfg.keep_wav:
                    wav_path.unlink(missing_ok=True)
        rec = {
            "started_at": tx.started_at, "ended_at": tx.ended_at, "duration": round(len(audio) / self.rate, 2),
            "system": m.system, "grp": m.group, "channel": m.channel, "freq_mhz": m.freq_mhz, "tgid": m.tgid,
            "modulation": m.modulation, "site": m.site, "ctcss": m.ctcss, "nac": m.nac, "sys_tag": m.sys_tag,
            "chan_tag": m.chan_tag, "rssi_max": tx.rssi_max, "peak_db": round(20 * np.log10(tx.peak + 1e-9), 1),
            "source": tx.source, "audio_path": str(final.relative_to(self.root)).replace("\\", "/"),
            "audio_format": final.suffix.lstrip("."),
            "transcript_status": "queued" if self.stt and self.stt.cfg.enabled else "disabled",
        }
        tx_id = self.db.insert_transmission(rec)
        row = self.db.get(tx_id)
        log.info("#%d %s / %s / %s  %.1fs -> %s", tx_id, m.system, m.group, m.channel or m.freq_tgid,
                 rec["duration"], rec["audio_path"])
        self.bus.publish_json({"type": "tx_new", "tx": row})
        if self.stt and self.stt.cfg.enabled:
            self.stt.submit(tx_id, audio, {"system": m.system, "group": m.group, "channel": m.channel})

    def _encode(self, wav: Path, out: Path) -> bool:
        if self.fmt == "mp3":
            args = ["-codec:a", "libmp3lame", "-b:a", self.cfg.bitrate]
        else:
            args = ["-codec:a", "libopus", "-b:a", self.cfg.bitrate, "-application", "voip"]
        cmd = [self.ffmpeg, "-y", "-loglevel", "error", "-i", str(wav), "-ac", "1", *args, str(out)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if r.returncode != 0:
                log.error("ffmpeg failed: %s", r.stderr.strip())
                return False
            return True
        except Exception as e:  # noqa: BLE001
            log.error("ffmpeg error: %s", e)
            return False

    def audio_file(self, rel: str) -> Optional[Path]:
        p = (self.root / rel).resolve()
        if self.root in p.parents and p.is_file():
            return p
        return None

    def load_audio(self, rel: str) -> Optional[np.ndarray]:
        """Decode a stored clip back to float32 16 kHz mono (for re-transcription)."""
        p = self.audio_file(rel)
        if not p:
            return None
        if p.suffix == ".wav":
            from .audio import load_wav_mono16k
            return load_wav_mono16k(p, self.rate)
        cmd = [self.ffmpeg, "-loglevel", "error", "-i", str(p), "-f", "f32le", "-ac", "1", "-ar", str(self.rate), "-"]
        r = subprocess.run(cmd, capture_output=True, timeout=120)
        if r.returncode != 0:
            return None
        return np.frombuffer(r.stdout, dtype=np.float32)


def _slug(s: str) -> str:
    keep = "".join(c if c.isalnum() else "_" for c in s.strip())
    return keep.strip("_")[:32] or "unknown"
