"""Shared helpers for the ingest scripts (run_p25_ingest.py, run_airband.py, run_dmr_ingest.py):
which token to use, the real length of an audio file, and announce/retranscribe POSTs to the
main server that retry in the background instead of being lost when the server is restarting.
"""
import heapq
import threading
import time
import urllib.error
import urllib.request


def ingest_token(cfg) -> str:
    """server.ingest_token when set (loopback-only, announce/retranscribe only), else the admin token."""
    return (getattr(cfg.server, "ingest_token", "") or "").strip() or cfg.server.admin_token


def audio_duration(path) -> float:
    """Decoded length of an audio file in seconds; 0.0 if it cannot be read."""
    try:
        import av   # ships with faster-whisper
        with av.open(str(path)) as c:
            return round(sum(f.samples / f.sample_rate for f in c.decode(audio=0)), 2)
    except Exception:  # noqa: BLE001
        return 0.0


class Notifier:
    """POST admin paths to the main server from a background thread. A connection error, timeout
    or 5xx/429 is retried after each of DELAYS (about 9 minutes in all - longer than a server
    restart plus model load), then given up with a warning. Other statuses (403 bad token,
    404 row gone) are not retried. post() never blocks, so ingest of the next call carries on."""
    DELAYS = (2, 5, 15, 30, 60, 120, 300)
    MAX_PENDING = 500

    def __init__(self, base_url: str, token: str, log, timeout: float = 10):
        self.base_url, self.token, self.log, self.timeout = base_url, token, log, timeout
        self._heap: list[tuple[float, int, str, int]] = []     # (due, seq, path, attempt)
        self._seq = 0
        self._cv = threading.Condition()
        threading.Thread(target=self._run, name="notify", daemon=True).start()

    def post(self, path: str) -> None:
        self._push(time.time(), path, 0)

    def pending(self) -> int:
        with self._cv:
            return len(self._heap)

    def _push(self, due: float, path: str, attempt: int) -> None:
        with self._cv:
            if len(self._heap) >= self.MAX_PENDING:
                self.log.warning("%s dropped: %d notifications already waiting", path, len(self._heap))
                return
            self._seq += 1
            heapq.heappush(self._heap, (due, self._seq, path, attempt))
            self._cv.notify()

    def _send(self, path: str) -> tuple[bool, str]:
        """(retry?, error text); error text '' = delivered."""
        req = urllib.request.Request(f"{self.base_url}{path}", data=b"", method="POST",
                                     headers={"X-Admin-Token": self.token})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return False, "" if r.status == 200 else f"HTTP {r.status}"
        except urllib.error.HTTPError as e:
            return e.code >= 500 or e.code == 429, f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001  (refused, reset, timeout: server down or restarting)
            return True, str(e)

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._heap or self._heap[0][0] > time.time():
                    self._cv.wait(self._heap[0][0] - time.time() if self._heap else None)
                _, _, path, attempt = heapq.heappop(self._heap)
            try:
                retry, err = self._send(path)
                if not err:
                    if attempt:
                        self.log.info("%s delivered on attempt %d", path, attempt + 1)
                elif retry and attempt < len(self.DELAYS):
                    self.log.warning("%s failed (%s); retry %d/%d in %ds", path, err, attempt + 1,
                                     len(self.DELAYS), self.DELAYS[attempt])
                    self._push(time.time() + self.DELAYS[attempt], path, attempt + 1)
                else:
                    self.log.warning("%s failed (%s); giving up after %d attempt(s)", path, err, attempt + 1)
            except Exception as e:  # noqa: BLE001
                self.log.warning("%s notifier error: %s", path, e)
