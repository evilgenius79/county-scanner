"""Thread-safe fan-out of events from worker threads to asyncio WebSocket clients."""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Any, Optional

log = logging.getLogger("scanner.bus")

SPECTRUM_TAG = 0x01
PCM_TAG = 0x02
_STATE_PREFIX = '{"type": "state"'      # how publish_json serialises a scanner-state message


def _droppable(item: Any) -> bool:
    """Frames a client can lose without harm: spectrum/audio (binary) and scanner state (repeats every second)."""
    return isinstance(item, (bytes, bytearray)) or item.startswith(_STATE_PREFIX)


class Subscriber:
    def __init__(self, maxsize: int = 200):
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self.want_audio = False
        self.dropped = 0

    def offer(self, item: Any, droppable: bool):
        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            self.dropped += 1
            if droppable:
                return
            # make room for an important control message: drop the oldest binary/state frame, and only
            # if there is none the oldest message (a lost `transcript` leaves a card on "transcribing…")
            items = []
            while True:
                try:
                    items.append(self.queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            for i, old in enumerate(items):
                if _droppable(old):
                    del items[i]
                    break
            else:
                del items[:1]
            for it in (*items, item):
                self.queue.put_nowait(it)


class EventBus:
    def __init__(self):
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._subs: set[Subscriber] = set()
        self._lock = threading.Lock()
        self._pcm_taps: list = []   # called on the audio thread with each block of live audio (the MP3 stream)
        self.outgoing = None        # optional hook: msg dict -> msg dict, applied to every JSON event before it is sent

    def attach_loop(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop

    def subscribe(self) -> Subscriber:
        s = Subscriber()
        with self._lock:
            self._subs.add(s)
        return s

    def unsubscribe(self, s: Subscriber):
        with self._lock:
            self._subs.discard(s)

    @property
    def listener_count(self) -> int:
        with self._lock:
            return len(self._subs)

    @property
    def audio_listener_count(self) -> int:
        with self._lock:
            return sum(1 for s in self._subs if s.want_audio) + len(self._pcm_taps)

    def add_pcm_tap(self, fn) -> None:
        with self._lock:
            if fn not in self._pcm_taps:
                self._pcm_taps.append(fn)

    def remove_pcm_tap(self, fn) -> None:
        with self._lock:
            if fn in self._pcm_taps:
                self._pcm_taps.remove(fn)

    # --- publishing (safe from any thread) ---
    def publish_json(self, msg: dict):
        if self.outgoing:
            msg = self.outgoing(msg)
        self._dispatch(json.dumps(msg, default=str), droppable=msg.get("type") == "state", audio_only=False)

    def publish_spectrum(self, payload: bytes):
        self._dispatch(bytes([SPECTRUM_TAG]) + payload, droppable=True, audio_only=False)

    def publish_pcm(self, payload: bytes):
        with self._lock:
            taps = list(self._pcm_taps)
        for fn in taps:
            fn(payload)
        self._dispatch(bytes([PCM_TAG]) + payload, droppable=True, audio_only=True)

    def _dispatch(self, item: Any, droppable: bool, audio_only: bool):
        loop = self.loop
        if loop is None or loop.is_closed():
            return
        with self._lock:
            subs = [s for s in self._subs if (s.want_audio or not audio_only)]
        if not subs:
            return

        def _deliver():
            for s in subs:
                s.offer(item, droppable)

        try:
            loop.call_soon_threadsafe(_deliver)
        except RuntimeError:
            pass
