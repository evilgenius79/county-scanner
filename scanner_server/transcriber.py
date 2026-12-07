"""GPU speech-to-text worker built on faster-whisper (CTranslate2 + CUDA)."""
from __future__ import annotations

import json
import logging
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from .cleanup import MAX_GAIN, ToneInfo, _bandpass, clean_text, detect_tones, prepare_audio, silence_tones
from .config import TranscriptionCfg
from .prompts import PromptBook

log = logging.getLogger("scanner.stt")

MIN_PEAK_DB = -45.0     # below this the input is dead (unplugged jack: about -68 dBFS; real clips: about -6)
KEEP_SPEECH_S = 2.5     # this much detected speech = a real transmission, even if a guard threw the text away
MAX_BACKLOG = 500       # clips waiting in RAM; beyond this they stay 'queued' in the database for the next start
LOAD_RETRY_S = 60


def _add_nvidia_dll_dirs():
    """Make the pip-installed CUDA runtime (nvidia-cublas-cu12 / nvidia-cudnn-cu12) visible on Windows."""
    if sys.platform != "win32":
        return
    for base in sys.path:
        nv = Path(base) / "nvidia"
        if nv.is_dir():
            for sub in nv.iterdir():
                b = sub / "bin"
                if b.is_dir():
                    try:
                        os.add_dll_directory(str(b))
                    except (OSError, AttributeError):
                        pass
                    os.environ["PATH"] = str(b) + os.pathsep + os.environ.get("PATH", "")


class Transcriber:
    """Background thread: loads the Whisper model once and drains a job queue."""

    def __init__(self, cfg: TranscriptionCfg, sample_rate: int,
                 on_result: Callable[[int, str, list[dict], str, float], None],
                 on_error: Callable[[int, str], None]):
        self.cfg = cfg
        self.rate = sample_rate
        self.on_result, self.on_error = on_result, on_error
        self.q: "queue.Queue[tuple[int, np.ndarray]]" = queue.Queue(
            maxsize=int(getattr(cfg, "max_backlog", MAX_BACKLOG)))
        self.model = None
        self.model_name = cfg.model
        self.device_used = ""
        self.status = "disabled" if not cfg.enabled else "loading"
        self.error = ""
        self.done = 0
        self.total_audio = 0.0
        self.total_time = 0.0
        self.last_guard: dict = {}       # why the latest clip came back empty (read by on_result, same thread)
        self._drop_log = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="transcriber", daemon=True)
        self.prompts: Optional[PromptBook] = None

    def start(self):
        if self.cfg.enabled:
            self._thread.start()

    def stop(self):
        self._stop.set()

    def submit(self, tx_id: int, audio: np.ndarray, context: Optional[dict] = None) -> bool:
        if not self.cfg.enabled:
            return False
        try:
            self.q.put_nowait((tx_id, audio, context or {}))
            return True
        except queue.Full:
            log.error("transcription backlog full (%d, status %s): #%s not queued", self.q.maxsize, self.status, tx_id)
            return False

    def log_drop(self, path: Path, rec: dict):
        """Append one JSON line per discarded clip: why, and what Whisper had actually said."""
        try:
            if self._drop_log is None:
                from logging.handlers import RotatingFileHandler
                path.parent.mkdir(parents=True, exist_ok=True)
                h = RotatingFileHandler(path, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
                h.setFormatter(logging.Formatter("%(message)s"))
                lg = logging.getLogger("scanner.dropped")
                lg.handlers, lg.propagate = [h], False
                lg.setLevel(logging.INFO)
                self._drop_log = lg
            self._drop_log.info(json.dumps(rec, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            log.exception("could not write the dropped-clip log")

    @property
    def backlog(self) -> int:
        return self.q.qsize()

    # ---- model ----
    def _load(self):
        _add_nvidia_dll_dirs()
        from faster_whisper import WhisperModel
        attempts = []
        dev = self.cfg.device
        if dev in ("cuda", "auto"):
            attempts.append(("cuda", self.cfg.compute_type))
        if dev == "cpu" or self.cfg.cpu_fallback or dev == "auto":
            attempts.append(("cpu", "int8"))
        last = None
        for device, ctype in attempts:
            try:
                t0 = time.time()
                log.info("loading whisper model %s on %s (%s)…", self.cfg.model, device, ctype)
                self.model = WhisperModel(self.cfg.model, device=device, compute_type=ctype)
                self.device_used = f"{device}/{ctype}"
                log.info("model ready in %.1fs", time.time() - t0)
                return
            except Exception as e:  # noqa: BLE001
                last = e
                log.error("model load on %s failed: %s", device, e)
        raise RuntimeError(f"could not load model: {last}")

    def _run(self):
        while not self._stop.is_set():
            try:
                self._load()
                self.status, self.error = "ready", ""
                break
            except Exception as e:  # noqa: BLE001
                self.status, self.error = "error", str(e)
                log.error("no speech-to-text (%s); trying again in %ds", e, LOAD_RETRY_S)
                self._stop.wait(LOAD_RETRY_S)
        fails = 0
        while not self._stop.is_set():
            try:
                tx_id, audio, ctx = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.status = "running"
                text, segs, lang, secs = self.transcribe(audio, ctx)
                self.done += 1
                self.total_audio += len(audio) / self.rate
                self.total_time += secs
                self.on_result(tx_id, text, segs, lang, secs)
                fails, self.error = 0, ""
            except Exception as e:  # noqa: BLE001
                fails += 1
                self.error = str(e)
                log.exception("transcription of #%s failed", tx_id)
                try:
                    self.on_error(tx_id, str(e))
                except Exception:  # noqa: BLE001
                    log.exception("could not record the failure of #%s", tx_id)
            finally:
                self.status = "error" if fails >= 3 else "ready"   # one bad clip is not an outage; three in a row is

    # ---- inference ----
    def transcribe(self, audio: np.ndarray, ctx: Optional[dict] = None) -> tuple[str, list[dict], str, float]:
        """Level check + normalisation (or band-pass + tone removal), hint prompt, then text guards."""
        t0 = time.time()
        ctx = ctx or {}
        self.last_guard = {}
        duration = len(audio) / self.rate
        peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
        peak_db = round(20 * float(np.log10(peak + 1e-9)), 1)
        if peak_db < float(getattr(self.cfg, "min_peak_db", MIN_PEAK_DB)):
            # a dead input, amplified, is only noise for Whisper to "hear" words in
            self.last_guard = {"reason": f"input level too low (peak {peak_db:.0f} dBFS)", "raw": "",
                               "peak_db": peak_db, "keep": False}
            return "", [], self.cfg.language or "en", time.time() - t0
        if self.cfg.enhance_audio:
            audio, tones = prepare_audio(audio, self.rate)
        else:   # tested 2026-10-27: filtering was a wash on this audio, so Whisper hears it as recorded
            audio = audio.astype(np.float32)
            _, tones = detect_tones(_bandpass(audio, self.rate), self.rate)   # label paging/alert tones only
            if peak < 0.3:
                audio = audio * min(0.7 / peak, MAX_GAIN)
        prompt = (self.prompts.for_call(ctx.get("system", ""), ctx.get("group", ""), ctx.get("channel", ""))
                  if (self.prompts and self.cfg.county_prompts) else self.cfg.initial_prompt) or None
        if tones.tone_only:
            return tones.label(), [{"start": 0.0, "end": round(duration, 2), "text": tones.label(), "tone": True}], \
                "en", time.time() - t0
        vad = self.cfg.vad_filter
        text, out, raw, why, lang, speech = self._decode(audio, prompt, duration, vad)
        if vad and tones.tone_seconds >= 0.5 and tones.rest_seconds >= 1.0 \
                and (not text or speech < 0.5 * tones.rest_seconds):
            # the VAD is deaf to a dispatcher who follows a loud page: listen again without it, tones silenced
            t2, o2, r2, w2, lang, _ = self._decode(silence_tones(audio, self.rate), prompt, duration, False)
            if len(t2.split()) > len(text.split()):
                log.info("voice after tones: %d words without VAD (%d with)", len(t2.split()), len(text.split()))
                text, out, raw, why = t2, o2, r2, w2
            elif not text:
                raw, why = raw or r2, why or w2
        if not text:
            if not vad:
                speech = _speech_seconds(audio, self.rate)
            keep = bool(raw) and speech >= float(getattr(self.cfg, "keep_speech_seconds", KEEP_SPEECH_S))
            self.last_guard = {"reason": why or "no speech found", "raw": raw, "speech": round(speech, 1),
                               "peak_db": peak_db, "keep": keep}
        if tones.tone_seconds >= 0.5:                 # keep paging/alert tones visible in the feed
            text = (tones.label() + " " + text).strip()
        return text, out, lang, time.time() - t0

    def _decode(self, audio: np.ndarray, prompt: Optional[str], duration: float, vad: bool):
        """One Whisper pass + text guards -> (text, segments, what Whisper said before the guards,
        guard reason, language, seconds of audio the VAD let through)."""
        segments, info = self.model.transcribe(
            audio, language=self.cfg.language or None, beam_size=self.cfg.beam_size, patience=1.5,
            vad_filter=vad, vad_parameters={"min_silence_duration_ms": 400},
            condition_on_previous_text=False, initial_prompt=prompt, suppress_blank=True,
            compression_ratio_threshold=2.2, no_repeat_ngram_size=0,
            word_timestamps=False, temperature=[0.0, 0.2, 0.4])
        out, texts, heard = [], [], []
        for s in segments:
            txt = s.text.strip()
            if not txt:
                continue
            heard.append(txt)
            if s.avg_logprob < self.cfg.min_avg_logprob and s.no_speech_prob > 0.3:
                continue
            if s.no_speech_prob > self.cfg.max_no_speech_prob:
                continue
            out.append({"start": round(s.start, 2), "end": round(s.end, 2), "text": txt,
                        "logprob": round(s.avg_logprob, 3), "no_speech": round(s.no_speech_prob, 3)})
            texts.append(txt)
        raw = " ".join(heard)
        text = " ".join(texts).strip()
        why = "low-confidence segments" if raw and not text else ""
        if _is_hallucination(text, self.cfg.hallucination_phrases):
            text, out, why = "", [], "hallucination phrase"
        if text:
            text, why = clean_text(text, duration)
        if text and prompt and _echoes_prompt(text, prompt):
            text, why = "", "echo of the hint prompt"
        if why:
            log.debug("guard: %s", why)
            if not text:
                out = []
        return text, out, raw, why, info.language, float(info.duration_after_vad or 0.0)


def _speech_seconds(audio: np.ndarray, rate: int) -> float:
    """Seconds of speech by Whisper's own VAD (for when the VAD filter is off)."""
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        ts = get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=400))
        return sum(t["end"] - t["start"] for t in ts) / rate
    except Exception:  # noqa: BLE001
        return 0.0


def _echoes_prompt(text: str, prompt: str) -> bool:
    """Whisper sometimes repeats its hint prompt on unclear audio; catch transcripts made of prompt words."""
    import re as _re
    tw = _re.findall(r"[a-z0-9']+", text.lower())
    pw = set(_re.findall(r"[a-z0-9']+", prompt.lower()))
    if len(tw) == 1:            # "EMS." on its own: on review these were never what was said
        return tw[0] in pw
    return len(tw) >= 2 and sum(w in pw for w in tw) / len(tw) >= 0.75


def _is_hallucination(text: str, phrases: list[str]) -> bool:
    t = text.lower().strip(" .!?,")
    if not t:
        return False
    if t in phrases:
        return True
    words = t.split()
    return len(words) >= 3 and len(set(words)) == 1   # "you you you you"
