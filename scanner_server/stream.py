"""Live audio as an ordinary MP3 stream (/live.mp3).

A phone's own audio player keeps a stream like this going with the screen locked, in the background and over
Bluetooth, which sound made by the page itself (the WebSocket audio) cannot do. One ffmpeg process encodes the
radio audio for everyone; it runs only while somebody is listening.
"""
from __future__ import annotations

import asyncio
import logging
import queue
import shutil
import subprocess
import threading
import time
from collections import deque
from typing import Optional

log = logging.getLogger("scanner.stream")

_LINGER = 20.0          # seconds the encoder keeps running after the last listener leaves
_BURST = 6.0            # seconds of recent audio a new listener is given at once: phones wait for about this
                        # much before they start playing, so handing it over at once starts the sound immediately
_CLIENT_CHUNKS = 96     # a listener this far behind (about 20 s) is dropped


class LiveStream:
    def __init__(self, bus, ffmpeg: str, rate: int, bitrate_k: int = 48, max_clients: int = 50,
                 enabled: bool = True):
        self.bus, self.rate, self.max_clients = bus, rate, max_clients
        self.bitrate_k = max(16, min(128, int(bitrate_k)))
        self.ffmpeg = shutil.which(ffmpeg) or ""
        self.enabled = bool(enabled and self.ffmpeg)
        if enabled and not self.ffmpeg:
            log.warning("ffmpeg not found - the MP3 live stream is off (the page falls back to its own audio)")
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._proc: Optional[subprocess.Popen] = None
        self._inq: "queue.Queue[Optional[bytes]]" = queue.Queue(maxsize=120)
        self._clients: set[asyncio.Queue] = set()
        self._recent: deque[bytes] = deque()
        self._recent_bytes = 0
        self._burst_bytes = int(self.bitrate_k * 125 * _BURST)
        self._idle_since = 0.0
        self.served = 0                 # listeners since the server started

    @property
    def clients(self) -> int:
        return len(self._clients)

    # ---------------------------------------------------------------- listeners (event loop only)
    def open(self) -> Optional[asyncio.Queue]:
        """A queue of MP3 chunks for one listener; None ends it. Returns None when the stream is off or full."""
        if not self.enabled or self.loop is None or len(self._clients) >= self.max_clients:
            return None
        if self._proc is None and not self._start():
            return None
        q: asyncio.Queue = asyncio.Queue(maxsize=_CLIENT_CHUNKS)
        for chunk in self._recent:
            q.put_nowait(chunk)
        self._clients.add(q)
        self.served += 1
        return q

    def close(self, q: asyncio.Queue) -> None:
        self._clients.discard(q)
        if not self._clients:
            self._idle_since = time.monotonic()

    def stop(self) -> None:
        self._end(self._proc)

    # ---------------------------------------------------------------- the encoder
    def _start(self) -> bool:
        cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-fflags", "nobuffer", "-probesize", "32",
               "-analyzeduration", "0", "-f", "s16le", "-ar", str(self.rate), "-ac", "1", "-i", "pipe:0",
               "-ac", "1", "-ar", "32000", "-codec:a", "libmp3lame", "-b:a", f"{self.bitrate_k}k",
               "-reservoir", "0", "-write_xing", "0", "-id3v2_version", "0", "-flush_packets", "1",
               "-f", "mp3", "pipe:1"]
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as e:
            log.error("live stream encoder did not start: %s", e)
            return False
        self._proc = proc
        self._inq = queue.Queue(maxsize=120)
        self._recent.clear()
        self._recent_bytes = 0
        self._idle_since = time.monotonic()
        threading.Thread(target=self._writer, args=(proc, self._inq), name="stream-in", daemon=True).start()
        threading.Thread(target=self._reader, args=(proc,), name="stream-out", daemon=True).start()
        self.bus.add_pcm_tap(self._feed)
        log.info("live stream encoder started (%d kbit/s)", self.bitrate_k)
        return True

    def _feed(self, pcm: bytes) -> None:
        """Audio thread: hand a block to the encoder without ever waiting for it."""
        try:
            self._inq.put_nowait(pcm)
        except queue.Full:
            pass

    @staticmethod
    def _writer(proc: subprocess.Popen, inq: "queue.Queue[Optional[bytes]]") -> None:
        try:
            while True:
                pcm = inq.get()
                if pcm is None:
                    break
                proc.stdin.write(pcm)
        except (OSError, ValueError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def _reader(self, proc: subprocess.Popen) -> None:
        buf = b""
        try:
            while True:
                data = proc.stdout.read(4096)
                if not data:
                    break
                buf += data
                if len(buf) >= 1200:                # about a fifth of a second
                    self._to_loop(self._deliver, proc, buf)
                    buf = b""
        except (OSError, ValueError):
            pass
        self._to_loop(self._end, proc)

    def _to_loop(self, fn, *args) -> None:
        loop = self.loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:
            pass

    def _deliver(self, proc: subprocess.Popen, chunk: bytes) -> None:
        if proc is not self._proc:
            return
        self._recent.append(chunk)
        self._recent_bytes += len(chunk)
        while self._recent_bytes - len(self._recent[0]) >= self._burst_bytes:
            self._recent_bytes -= len(self._recent.popleft())
        for q in list(self._clients):
            try:
                q.put_nowait(chunk)
            except asyncio.QueueFull:               # not reading: let it go, the player reconnects if it is alive
                self._clients.discard(q)
                self._finish(q)
        if not self._clients and time.monotonic() - self._idle_since > _LINGER:
            self._end(proc)

    @staticmethod
    def _finish(q: asyncio.Queue) -> None:
        while True:
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                break
        q.put_nowait(None)

    def _end(self, proc: Optional[subprocess.Popen]) -> None:
        """Stop the encoder (asked to, idle, or it died) and end every listener's stream."""
        if proc is None or proc is not self._proc:
            return
        self._proc = None
        self.bus.remove_pcm_tap(self._feed)
        try:
            self._inq.put_nowait(None)
        except queue.Full:
            pass
        try:
            proc.kill()
        except OSError:
            pass
        for q in list(self._clients):
            self._finish(q)
        self._clients.clear()
        log.info("live stream encoder stopped")
