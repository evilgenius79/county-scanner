"""Audio capture, spectrum analysis, live PCM fan-out and transmission segmentation.

Audio flows:  source (sound card or simulator) -> AudioEngine.process(block)
  - level meter + FFT frame -> EventBus (waterfall)
  - int16 PCM -> EventBus (live listeners)
  - Segmenter: scanner squelch (or audio level fallback) decides when a
    transmission starts/ends; audio is accumulated with pre-roll and handed to
    the Recorder callback when it finishes.
"""
from __future__ import annotations

import logging
import math
import os
import random
import threading
import time
import wave
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from .config import AudioCfg, SpectrumCfg
from .protocol import ScannerState

log = logging.getLogger("scanner.audio")


# ----------------------------------------------------------------------------- sources
class AudioSource:
    def start(self, sink: Callable[[np.ndarray], None]):
        raise NotImplementedError

    def stop(self):
        pass

    @property
    def description(self) -> str:
        return ""


class SoundDeviceSource(AudioSource):
    """Captures mono float32 from a PortAudio input device (line-in / USB sound card).

    A watchdog thread keeps it alive: an input that will not open is retried, and a stream that
    stops delivering blocks (device unplugged / re-enumerated) is closed and reopened."""

    def __init__(self, device: str, sample_rate: int, block_ms: int):
        self.device_cfg = device
        self.sample_rate = sample_rate
        self.block = int(sample_rate * block_ms / 1000)
        self._stream = None
        self._desc = ""
        self._resample_from: Optional[int] = None
        self.error = ""                  # why no audio is arriving ("" while blocks are flowing)
        self.retry_delay = 5.0           # seconds between attempts to open the device
        self.stall_timeout = 5.0         # an open stream silent for this long is reopened
        self._sink: Optional[Callable[[np.ndarray], None]] = None
        self._last_block = 0.0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @staticmethod
    def resolve_device(device: str):
        import sounddevice as sd
        if device == "" or device is None:
            return None
        if device.isdigit():
            return int(device)
        needle = device.lower()
        for i, d in enumerate(sd.query_devices()):
            if d["max_input_channels"] > 0 and needle in d["name"].lower():
                return i
        raise RuntimeError(f"no input device matching {device!r}")

    def start(self, sink):
        self._sink = sink
        self._try_open()
        self._thread = threading.Thread(target=self._watch, name="audio-watch", daemon=True)
        self._thread.start()

    def _open(self):
        import sounddevice as sd
        sink = self._sink
        self._resample_from = None
        dev = self.resolve_device(self.device_cfg)
        info = sd.query_devices(dev if dev is not None else sd.default.device[0], "input")
        self._desc = f"{info['name']} ({sd.query_hostapis(info['hostapi'])['name']})"
        rate = self.sample_rate

        def cb(indata, frames, t, status):
            if status:
                log.debug("audio status: %s", status)
            self._last_block = time.monotonic()
            if self.error:
                self.error = ""
            mono = indata[:, 0].astype(np.float32, copy=True) if indata.ndim > 1 else indata.astype(np.float32)
            if self._resample_from:
                mono = _resample(mono, self._resample_from, self.sample_rate)
            sink(mono)

        self._last_block = time.monotonic()
        try:
            self._stream = sd.InputStream(device=dev, channels=1, samplerate=rate, dtype="float32",
                                          blocksize=self.block, callback=cb)
            self._stream.start()
        except Exception as e:  # noqa: BLE001  (device cannot do 16 kHz -> capture native, resample)
            self._close()
            native = int(info["default_samplerate"])
            log.warning("cannot open %s at %d Hz (%s); capturing at %d Hz and resampling", self._desc, rate, e, native)
            self._resample_from = native
            blk = int(native * self.block / self.sample_rate)
            self._stream = sd.InputStream(device=dev, channels=1, samplerate=native, dtype="float32",
                                          blocksize=blk, callback=cb)
            self._stream.start()
        self._last_block = time.monotonic()
        log.info("audio input: %s @ %d Hz", self._desc, self._resample_from or rate)

    def _try_open(self) -> bool:
        try:
            self._open()
            return True
        except Exception as e:  # noqa: BLE001
            self._close()
            err = str(e) or type(e).__name__
            if err != self.error:        # say it once, not on every retry
                log.error("audio input failed to start: %s - retrying every %.0fs", err, self.retry_delay)
            self.error = err
            return False

    def _close(self):
        stream, self._stream = self._stream, None
        if stream:
            try:
                stream.abort(); stream.close()
            except Exception as e:  # noqa: BLE001  (device already gone)
                log.debug("audio close failed: %s", e)

    def _watch(self):
        bad = bool(self.error)
        while not self._stop.wait(1.0 if self._stream else self.retry_delay):
            try:
                if self._stream:
                    idle = time.monotonic() - self._last_block
                    if self._stream.active and idle < self.stall_timeout:
                        if bad and not self.error:
                            bad = False
                            log.info("audio input recovered: %s", self._desc)
                        continue
                    if not bad:
                        log.warning("audio input stopped delivering blocks (%.0fs) - reopening", idle)
                    self.error = "audio input stalled"
                    self._close()
                bad = True
                self._rescan()
                self._try_open()
            except Exception:  # noqa: BLE001
                log.exception("audio watchdog failed")

    @staticmethod
    def _rescan():
        """PortAudio lists devices only once; start it again so a re-plugged device can be found."""
        import sounddevice as sd
        try:
            sd._terminate(); sd._initialize()
        except Exception as e:  # noqa: BLE001
            log.debug("audio rescan failed: %s", e)

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        self._close()

    @property
    def description(self) -> str:
        return self._desc


def _resample(x: np.ndarray, src: int, dst: int) -> np.ndarray:
    if src == dst:
        return x
    try:
        from scipy.signal import resample_poly
        g = math.gcd(src, dst)
        return resample_poly(x, dst // g, src // g).astype(np.float32)
    except ImportError:
        n = int(len(x) * dst / src)
        return np.interp(np.linspace(0, len(x), n, endpoint=False), np.arange(len(x)), x).astype(np.float32)


class SimulatedSource(AudioSource):
    """Real-time synthetic audio: silence/noise floor, and speech clips (or tones) while the fake
    scanner says the squelch is open.  Looks in tools/sim_audio/*.wav for 16 kHz mono speech."""

    def __init__(self, sample_rate: int, block_ms: int, clip_dir: Optional[Path] = None):
        self.sample_rate = sample_rate
        self.block = int(sample_rate * block_ms / 1000)
        self.active = False
        self._clips: list[np.ndarray] = []
        self._pos = 0
        self._cur: Optional[np.ndarray] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        if clip_dir and clip_dir.exists():
            for p in sorted(clip_dir.glob("*.wav")):
                try:
                    self._clips.append(load_wav_mono16k(p, sample_rate))
                except Exception as e:  # noqa: BLE001
                    log.warning("sim clip %s skipped: %s", p, e)
        log.info("simulated audio: %d speech clips", len(self._clips))

    def set_active(self, active: bool):
        if active and not self.active:
            self._cur = random.choice(self._clips) if self._clips else None
            self._pos = 0
        self.active = active

    def start(self, sink):
        def run():
            rng = np.random.default_rng()
            t = 0
            next_t = time.perf_counter()
            period = self.block / self.sample_rate
            while not self._stop.is_set():
                noise = rng.normal(0, 0.0015, self.block).astype(np.float32)
                if self.active:
                    if self._cur is not None:
                        seg = self._cur[self._pos:self._pos + self.block]
                        self._pos += self.block
                        if len(seg) < self.block:
                            seg = np.pad(seg, (0, self.block - len(seg)))
                            self._pos = 0
                        noise += seg
                    else:
                        tt = (np.arange(self.block) + t) / self.sample_rate
                        f0 = 300 + 200 * math.sin(t / self.sample_rate * 3)
                        voice = sum(0.12 / k * np.sin(2 * math.pi * f0 * k * tt) for k in range(1, 6))
                        noise += (voice * (0.6 + 0.4 * np.sin(2 * math.pi * 4 * tt))).astype(np.float32)
                    noise += rng.normal(0, 0.01, self.block).astype(np.float32)
                t += self.block
                sink(noise)
                next_t += period
                dt = next_t - time.perf_counter()
                if dt > 0:
                    time.sleep(dt)
        self._thread = threading.Thread(target=run, name="audio-sim", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    @property
    def description(self) -> str:
        return "simulated audio source"


def load_wav_mono16k(path: Path, rate: int) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        n, ch, sw, sr = w.getnframes(), w.getnchannels(), w.getsampwidth(), w.getframerate()
        raw = w.readframes(n)
    dtype = {1: np.uint8, 2: np.int16, 4: np.int32}[sw]
    x = np.frombuffer(raw, dtype=dtype).astype(np.float32)
    x = (x - 128) / 128 if sw == 1 else x / float(2 ** (8 * sw - 1))
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return _resample(x, sr, rate)


# ----------------------------------------------------------------------------- segmentation
@dataclass
class Transmission:
    started_at: float
    meta: ScannerState
    source: str                      # "scanner" (squelch from serial) or "vad" (audio level)
    chunks: list[np.ndarray] = field(default_factory=list)
    rssi_max: int = 0
    peak: float = 0.0
    ended_at: float = 0.0
    samples: int = 0

    def audio(self) -> np.ndarray:
        return np.concatenate(self.chunks) if self.chunks else np.zeros(0, np.float32)


FinishedCallback = Callable[[Transmission, np.ndarray], None]


class AudioEngine:
    """Consumes audio blocks, produces spectrum/PCM events and segmented transmissions."""

    def __init__(self, acfg: AudioCfg, scfg: SpectrumCfg, bus, on_finished: FinishedCallback):
        self.acfg, self.scfg, self.bus = acfg, scfg, bus
        self.on_finished = on_finished
        self.rate = acfg.sample_rate
        self.level_db = -120.0
        self.scanner: ScannerState = ScannerState()
        self._scanner_lock = threading.Lock()
        self._preroll: deque[np.ndarray] = deque()
        self._preroll_samples = 0
        self._tx: Optional[Transmission] = None
        self._silence_at: Optional[int] = None       # sample offset in the clip where the squelch closed
        self._fft_buf = np.zeros(0, np.float32)
        self._window = np.hanning(scfg.fft_size).astype(np.float32)
        self._last_fft = 0.0
        self._fft_period = 1.0 / max(1, scfg.fps)
        self.bins = int(scfg.fft_size * scfg.max_freq / self.rate) if scfg.max_freq < self.rate / 2 else scfg.fft_size // 2
        self.stats = {"blocks": 0, "transmissions": 0, "discarded": 0}
        self.on_tx_start: Optional[Callable[[Transmission], None]] = None
        self._pending_id: Optional[tuple] = None     # channel change seen but not yet confirmed
        self._pending_at = 0                         # sample offset in the clip where it was first seen
        self.split_confirm = 0.4                     # seconds a new channel must persist before we split
        self.tail = 0.4                              # seconds kept after the squelch closes

    # ---- inputs ----
    def update_scanner(self, st: ScannerState):
        with self._scanner_lock:
            self.scanner = st

    def _scanner_snapshot(self) -> ScannerState:
        with self._scanner_lock:
            return ScannerState(**self.scanner.to_dict())

    def process(self, block: np.ndarray):
        """Called from the audio thread for every captured block (mono float32 at self.rate)."""
        if self.acfg.gain != 1.0:
            block = block * self.acfg.gain
        self.stats["blocks"] += 1
        now = time.time()                # wall clock: clip timestamps and the age of the serial state
        mono = time.monotonic()

        rms = float(np.sqrt(np.mean(block * block))) if len(block) else 0.0
        self.level_db = 20 * math.log10(rms + 1e-9)

        # live PCM to listeners
        if self.bus.audio_listener_count:
            pcm = np.clip(block * 32767, -32768, 32767).astype("<i2").tobytes()
            self.bus.publish_pcm(pcm)

        # spectrum frame
        self._fft_buf = np.concatenate([self._fft_buf, block])[-self.scfg.fft_size:]
        if len(self._fft_buf) >= self.scfg.fft_size and mono - self._last_fft >= self._fft_period:
            self._last_fft = mono
            spec = np.fft.rfft(self._fft_buf * self._window)
            mag = 20 * np.log10(np.abs(spec[:self.bins]) / (self.scfg.fft_size / 2) + 1e-9)
            u8 = np.clip((mag - self.scfg.floor_db) / (self.scfg.ceil_db - self.scfg.floor_db) * 255, 0, 255)
            self.bus.publish_spectrum(u8.astype(np.uint8).tobytes())

        # segmentation
        st = self._scanner_snapshot()
        serial_fresh = st.connected and (now - st.updated) < 2.0
        if serial_fresh:
            active, source = st.squelch_open, "scanner"
        else:
            active, source = self.level_db > self.acfg.vad_threshold_db, "vad"

        tx = self._tx
        if tx is None:
            self._push_preroll(block)
            if active:
                self._start(now, st, source, list(self._preroll))
            return

        # recording in progress (intervals are counted in samples of the clip, not clock time)
        tx.chunks.append(block)
        tx.samples += len(block)
        if st.rssi > tx.rssi_max:
            tx.rssi_max = st.rssi
        if active:
            # fill in metadata that arrived a poll or two late
            if source == "scanner" and not tx.meta.channel and (st.channel or st.freq_tgid):
                tx.meta = st
            if source == "scanner" and tx.meta.channel and st.channel and st.identity() != tx.meta.identity():
                # another channel; if it came inside the hang window the hang keeps running until confirmed
                if self._pending_id != st.identity():
                    self._pending_id, self._pending_at = st.identity(), tx.samples - len(block)
                elif (tx.samples - self._pending_at) / self.rate >= self.split_confirm:
                    self._split(now, st, source)
                    return
            else:
                self._pending_id = None
                self._silence_at = None
            if tx.samples / self.rate >= self.acfg.max_duration:
                self._finish()
                self._start(now, st, source, [])
            return

        if self._silence_at is None:
            self._silence_at = tx.samples - len(block)
        elif (tx.samples - self._silence_at) / self.rate >= self.acfg.hang_time:
            # keep a short tail; what is cut off becomes the lead-in of the next clip
            self._seed_preroll(self._finish(self._silence_at + int(self.tail * self.rate)))

    # ---- helpers ----
    def _push_preroll(self, block: np.ndarray):
        self._preroll.append(block)
        self._preroll_samples += len(block)
        limit = int(self.acfg.pre_roll * self.rate)
        while self._preroll_samples - len(self._preroll[0]) > limit and len(self._preroll) > 1:
            self._preroll_samples -= len(self._preroll.popleft())

    def _seed_preroll(self, rest: np.ndarray):
        """Refill the pre-roll with audio that was recorded but not saved in the clip just finished."""
        rest = rest[max(0, len(rest) - int(self.acfg.pre_roll * self.rate)):]
        step = max(1, int(self.rate * self.acfg.block_ms / 1000))
        for i in range(0, len(rest), step):
            self._push_preroll(rest[i:i + step])

    def _start(self, now: float, st: ScannerState, source: str, lead: list):
        """Begin a clip whose first audio is `lead` (pre-roll or carried-over audio, ending at `now`)."""
        n = sum(len(c) for c in lead)
        self._tx = Transmission(started_at=now - n / self.rate, meta=st, source=source,
                                chunks=lead, rssi_max=st.rssi, samples=n)
        self._silence_at = None
        self._pending_id = None
        if self.on_tx_start:
            try:
                self.on_tx_start(self._tx)
            except Exception:  # noqa: BLE001
                log.exception("on_tx_start failed")

    def _split(self, now: float, st: ScannerState, source: str):
        """The scanner moved to another channel: end the clip where that began, start the next one there."""
        at = cut = self._pending_at
        if self._silence_at is not None:             # the squelch had closed first: usual tail, then a gap
            cut = min(cut, self._silence_at + int(self.tail * self.rate))
        rest = self._finish(cut)
        lead = rest[max(0, at - cut - int(self.acfg.pre_roll * self.rate)):]
        self._start(now, st, source, [lead])

    def _finish(self, keep: Optional[int] = None) -> np.ndarray:
        """End the current clip after its first `keep` samples (all of it when None).
        Returns the audio left over, which belongs to no clip yet."""
        tx, self._tx = self._tx, None
        self._silence_at = None
        self._pending_id = None
        self._preroll.clear(); self._preroll_samples = 0
        if tx is None:
            return np.zeros(0, np.float32)
        audio = tx.audio()
        rest = audio[len(audio):]
        if keep is not None:
            audio, rest = audio[:max(0, keep)], audio[max(0, keep):]
        tx.peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
        tx.ended_at = tx.started_at + len(audio) / self.rate
        dur = len(audio) / self.rate
        if dur < self.acfg.min_duration:
            self.stats["discarded"] += 1
            log.debug("discarding %.2fs clip", dur)
            return rest
        self.stats["transmissions"] += 1
        try:
            self.on_finished(tx, audio)
        except Exception:  # noqa: BLE001
            log.exception("on_finished failed")
        return rest

    @property
    def recording(self) -> bool:
        return self._tx is not None

    def current(self) -> Optional[Transmission]:
        return self._tx


def write_wav(path: Path, audio: np.ndarray, rate: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = np.clip(audio * 32767, -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(pcm.tobytes())
