"""Audio preparation and transcript guards for scanner traffic.

Audio (applied only to what Whisper hears; stored recordings stay untouched):
  * band-pass 250-3600 Hz: removes CTCSS sub-audible tones, hum and hiss outside the voice band
  * tone detection: frames where one frequency dominates (fire paging two-tone, MDT beeps, alert
    tones, talk-permit chirps) are found, labelled and silenced so Whisper can't hallucinate on them
  * percentile normalisation so quiet and hot channels reach Whisper at the same level

Text guards (ideas from long-running scanner transcribers, re-implemented here):
  dot-only / "bang" junk, beep-like letter runs, impossible speech rate, repetition cascades,
  majority-word repetition, known subtitle/YouTube hallucinations (blocked or truncated).
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

import numpy as np

try:
    from scipy.signal import butter, sosfiltfilt
except ImportError:  # pragma: no cover
    butter = None


@dataclass
class ToneInfo:
    tone_seconds: float = 0.0
    tone_fraction: float = 0.0
    freqs: list[int] = field(default_factory=list)   # dominant tone frequencies (Hz), rounded

    @property
    def rest_seconds(self) -> float:
        """Non-silent audio that is not tone (what is left for a voice to be in)."""
        if self.tone_fraction <= 0:
            return 0.0
        return max(0.0, self.tone_seconds / self.tone_fraction - self.tone_seconds)

    @property
    def tone_only(self) -> bool:
        # a page is usually followed by the dispatcher's voice: only call it tone-only when little else is there
        return self.tone_fraction >= 0.6 and self.rest_seconds < 1.0

    def label(self) -> str:
        if not self.freqs:
            return "[tones]"
        return "[tones " + " / ".join(f"{f} Hz" for f in self.freqs[:3]) + "]"


_SOS_CACHE: dict[int, object] = {}
MAX_GAIN = 10.0     # +20 dB: lifts a quiet channel, but cannot turn a dead input into full-scale noise


def _bandpass(x: np.ndarray, rate: int) -> np.ndarray:
    if butter is None or len(x) < rate // 10:
        return x
    sos = _SOS_CACHE.get(rate)
    if sos is None:
        sos = butter(4, [250, min(3600, rate / 2 - 100)], btype="band", fs=rate, output="sos")
        _SOS_CACHE[rate] = sos
    return sosfiltfilt(sos, x).astype(np.float32)


def detect_tones(x: np.ndarray, rate: int, frame_s: float = 0.064) -> tuple[np.ndarray, ToneInfo]:
    """Return a boolean mask (per sample) of tonal frames, and a summary."""
    n = int(rate * frame_s)
    if len(x) < n * 3:
        return np.zeros(len(x), bool), ToneInfo()
    frames = len(x) // n
    win = np.hanning(n).astype(np.float32)
    tonal = np.zeros(frames, bool)
    peaks = np.zeros(frames)
    freqs = np.fft.rfftfreq(n, 1 / rate)
    band = (freqs >= 280) & (freqs <= 3400)
    for i in range(frames):
        seg = x[i * n:(i + 1) * n]
        if np.sqrt(np.mean(seg * seg)) < 0.01:          # silence is not a tone
            continue
        p = np.abs(np.fft.rfft(seg * win)) ** 2
        pb = p[band]
        if pb.sum() <= 0:
            continue
        k = int(np.argmax(pb))
        peak_energy = pb[max(0, k - 2):k + 3].sum()
        flat = np.exp(np.mean(np.log(pb + 1e-12))) / (np.mean(pb) + 1e-12)   # spectral flatness
        if peak_energy / pb.sum() > 0.80 and flat < 0.02:
            tonal[i] = True
            peaks[i] = freqs[band][k]
    # a paging/alert tone is a *sustained, steady* single frequency: >= 0.45 s at a constant pitch
    # (speech vowels are shorter and their pitch drifts)
    min_frames = max(3, int(0.45 / frame_s))
    keep = np.zeros(frames, bool)
    i = 0
    while i < frames:
        if not tonal[i]:
            i += 1
            continue
        j = i
        while j + 1 < frames and tonal[j + 1] and abs(peaks[j + 1] - peaks[i]) <= max(12.0, 0.015 * peaks[i]):
            j += 1
        if j - i + 1 >= min_frames:
            keep[i:j + 1] = True
        i = j + 1
    mask = np.repeat(keep, n)
    mask = np.concatenate([mask, np.zeros(len(x) - len(mask), bool)])
    voiced = sum(1 for i in range(frames) if np.sqrt(np.mean(x[i * n:(i + 1) * n] ** 2)) >= 0.01)
    tone_frames = int(keep.sum())
    distinct = []
    for f in sorted(Counter(int(round(p / 10) * 10) for p in peaks[keep]).items(), key=lambda kv: -kv[1]):
        if f[1] >= min_frames and all(abs(f[0] - d) > 40 for d in distinct):
            distinct.append(f[0])
    info = ToneInfo(tone_seconds=round(tone_frames * frame_s, 2),
                    tone_fraction=round(tone_frames / max(1, voiced), 2), freqs=distinct)
    return mask, info


def prepare_audio(audio: np.ndarray, rate: int) -> tuple[np.ndarray, ToneInfo]:
    x = _bandpass(audio.astype(np.float32), rate)
    mask, info = detect_tones(x, rate)
    if mask.any():
        x = x.copy()
        x[mask] = 0.0
    ref = np.percentile(np.abs(x[x != 0]), 99.5) if np.any(x != 0) else 0
    if ref > 1e-4:
        x = np.clip(x * min(0.6 / ref, MAX_GAIN), -1, 1).astype(np.float32)
    return x, info


def silence_tones(audio: np.ndarray, rate: int) -> np.ndarray:
    """Zero the paging/alert tones and level the rest, so a voice after a loud page is heard at normal volume."""
    x = audio.astype(np.float32)
    mask, _ = detect_tones(_bandpass(x, rate), rate)
    if not mask.any():
        return x
    x = x.copy()
    x[mask] = 0.0
    rest = np.abs(x[~mask])
    ref = float(np.percentile(rest, 99.5)) if len(rest) else 0.0     # percentile: tone edges leak past the mask
    if 1e-4 < ref < 0.3:
        x = np.clip(x * min(0.6 / ref, MAX_GAIN), -1, 1).astype(np.float32)
    return x


# ----------------------------------------------------------------------------- text guards
BLOCK_PHRASES = [
    "castingwords", "rev.com", "amara.org", "transcripts translated by", "transcription outsourcing",
    "subtitles by", "captions by", "transcribed by", "translated by", "www.", ".com/",
]
CUTOFF_PHRASES = [
    "thank you for watching", "thanks for watching", "we'll be right back", "we will be right back",
    "stay tuned", "please subscribe", "like and subscribe", "see you in the next video",
    "thank you for your patience", "commercial break",
]
SOLO_HALLUCINATIONS = {"thank you", "thanks", "you", "bye", "okay", "ok", "so", "uh", "um", "hmm",
                       "thank you very much", "i'm sorry", "oh", "yeah"}


def clean_text(text: str, duration: float) -> tuple[str, str]:
    """Return (cleaned text, reason). Empty text means 'nothing usable'."""
    t = (text or "").strip()
    if not t:
        return "", "empty"
    if re.fullmatch(r"[\W_]+", t):
        return "", "punctuation only"
    letters = re.sub(r"[\W_\d]+", "", t).upper()
    if letters and re.fullmatch(r"(BANG|BEEP|BOOP|BUZZ)+", letters):
        return "", "tone/pop word"
    m = re.search(r"([A-Za-z])\1{6,}", t)
    if m:
        head = " ".join(t[:m.start()].split()[:-1]).strip(" ,.-")
        if len(head.split()) >= 3:              # real speech that ends in a stuck letter: keep the speech
            return head, "truncated letter run"
        return "", "letter run (tone/noise)"
    low = t.lower()
    # "a a a a a a" is noise; "S M I T H" is a dispatcher spelling a name, so the letters must repeat
    if any(len(set(r.split())) <= 2 for r in re.findall(r"\b(?:[a-z]\s){5,}", low)):
        return "", "letter run (tone/noise)"
    for p in BLOCK_PHRASES:
        if p in low:
            return "", f"known hallucination ({p})"
    for p in CUTOFF_PHRASES:
        i = low.find(p)
        if i != -1:
            t = t[:i].strip(" ,.-")
            low = t.lower()
            if not t:
                return "", f"known hallucination ({p})"
    words = t.split()
    if duration > 0.5 and len(words) / duration > 7.5:
        return "", f"impossible speech rate ({len(words) / duration:.1f} words/s)"
    # repetition cascade: a 1-3 word phrase repeated 4+ times in a row
    w = [x.lower().strip(".,!?") for x in words]
    for plen in (1, 2, 3):
        for i in range(0, len(w) - plen * 3):
            ph, j, c = w[i:i + plen], i + plen, 1
            while w[j:j + plen] == ph:
                c, j = c + 1, j + plen
            if c >= 4:
                if i >= 3:
                    return " ".join(words[:i + plen]), "truncated repetition"
                return "", "repetition"
    if len(w) > 4:
        word, n = Counter(w).most_common(1)[0]
        if n > len(w) * 0.6:
            return word, "collapsed repetition"
    if low.strip(" .!?,") in SOLO_HALLUCINATIONS:
        return "", "filler hallucination"
    return t, ""
