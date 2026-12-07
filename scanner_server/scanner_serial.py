"""Threaded serial poller for the BCD996XT (GLG / PWR) with auto port discovery."""
from __future__ import annotations

import logging
import random
import threading
import time
from typing import Callable, Optional

import serial
import serial.tools.list_ports

from .protocol import CR, ScannerState, extract, parse_glg, parse_pwr

log = logging.getLogger("scanner.serial")

StateCallback = Callable[[ScannerState], None]


class ScannerLink:
    """Owns the serial port and keeps a fresh ScannerState via periodic GLG polls."""

    def __init__(self, port: str, baud: int, poll_interval: float, rssi_every: int,
                 reconnect_delay: float, on_state: StateCallback):
        self.port_cfg = port
        self.baud = baud
        self.poll_interval = poll_interval
        self.rssi_every = max(1, rssi_every)
        self.reconnect_delay = reconnect_delay
        self.on_state = on_state
        self.state = ScannerState()
        self._ser: Optional[serial.Serial] = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="scanner-serial", daemon=True)
        self._lock = threading.Lock()
        self.max_misses = 3                          # consecutive lost/garbled replies before the link is declared down
        self._misses = 0
        self._polls = 0
        self._last_port: Optional[str] = None        # where the scanner last answered; probed first

    # ----- lifecycle -----
    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=3)
        self._close()

    # ----- low level -----
    def _close(self):
        try:
            if self._ser:
                self._ser.close()
        except Exception as e:  # noqa: BLE001  (a vanished USB port can fail to close)
            log.debug("close failed: %s", e)
        finally:
            self._ser = None

    def command(self, cmd: str, timeout: float = 1.0) -> str:
        """Send one command and return the single CR-terminated response line."""
        with self._lock:
            if not self._ser:
                raise serial.SerialException("port not open")
            self._ser.reset_input_buffer()
            self._ser.write(cmd.encode("ascii") + CR)
            self._ser.flush()
            deadline = time.monotonic() + timeout
            buf = bytearray()
            while time.monotonic() < deadline:
                b = self._ser.read(1)
                if not b:
                    continue
                if b == CR:
                    return buf.decode("ascii", errors="replace")
                if b != b"\n":
                    buf += b
            raise serial.SerialTimeoutException(f"timeout waiting for {cmd}")

    @staticmethod
    def probe(port: str, baud: int) -> Optional[str]:
        """Open port, send MDL, return model string if a Uniden scanner answers."""
        try:
            with serial.Serial(port, baud, timeout=0.5, write_timeout=0.5) as s:
                for _ in range(2):      # the first reply after opening the port is often empty or has junk in front
                    s.reset_input_buffer()
                    s.write(b"MDL" + CR)
                    resp = extract(s.read_until(CR, 64).decode("ascii", errors="replace").strip(), "MDL")
                    if resp:
                        return resp.split(",", 1)[1]
        except Exception as e:  # noqa: BLE001
            log.debug("probe %s failed: %s", port, e)
        return None

    def _find_port(self) -> Optional[str]:
        if self.port_cfg and self.port_cfg.lower() != "auto":
            return self.port_cfg
        ports = sorted(p.device for p in serial.tools.list_ports.comports())
        if self._last_port in ports:
            ports.remove(self._last_port)
            ports.insert(0, self._last_port)
        log.info("probing serial ports for scanner: %s", ", ".join(ports) or "(none)")
        for dev in ports:
            model = self.probe(dev, self.baud)
            if model:
                log.info("found %s on %s", model, dev)
                return dev
        return None

    def _connect(self) -> bool:
        port = self._find_port()
        if not port:
            self.state.error = "scanner not found"
            return False
        try:
            self._ser = serial.Serial(port, self.baud, timeout=0.3, write_timeout=0.5)
            self.state.port = port
            self.state.model = self._ident("MDL", self.state.model)
            self.state.version = self._ident("VER", self.state.version)
            self.state.connected = True
            self.state.error = ""
            self._last_port = port
            self._misses = 0
            log.info("connected: %s %s on %s @ %d", self.state.model, self.state.version, port, self.baud)
            return True
        except Exception as e:  # noqa: BLE001
            self.state.error = f"open failed: {e}"
            log.warning("could not open %s: %s", port, e)
            self._close()
            return False

    def _ident(self, cmd: str, old: str) -> str:
        """MDL / VER value; a garbled reply keeps what we already knew."""
        body = extract(self.command(cmd), cmd) or extract(self.command(cmd), cmd)
        return body.split(",", 1)[1] if body else old

    # ----- main loop -----
    def _run(self):
        while not self._stop.is_set():
            try:
                wait = self._poll()
            except Exception as e:  # noqa: BLE001  (nothing may end this thread: it is the only thing that reconnects)
                log.exception("serial thread error - carrying on in %.0fs", self.reconnect_delay)
                self.state.error = f"serial thread error: {e}"
                wait = self.reconnect_delay
            if wait > 0:
                self._stop.wait(wait)

    def _poll(self) -> float:
        """One connect attempt or one GLG (/PWR) poll; returns how long to wait before the next."""
        if not self._ser:
            if not self._connect():
                self.state.connected = False
                self.on_state(self.state)
                return self.reconnect_delay
        t0 = time.monotonic()
        try:
            parse_glg(self.command("GLG"), self.state)
            self._polls += 1
            if self._polls % self.rssi_every == 0:
                parse_pwr(self.command("PWR"), self.state)
        except (serial.SerialTimeoutException, ValueError) as e:
            # one lost or garbled reply is routine on this link: keep the last state and ask again
            self._misses += 1
            if isinstance(e, ValueError):
                # The scanner answered, just not with a GLG we can use. An empty or cut-off reply every
                # couple of seconds is normal for this radio, so it is not worth a log line; a long run
                # of them (menu / program mode) is. Reopening the port would not help either way: the
                # stale state makes the recorder fall back to audio level and the health check reports it.
                log.debug("unusable reply (%s)", e)
                if self._misses == 40:
                    log.warning("scanner keeps answering with an unusable reply (%s)", e)
            else:
                if self._misses == 1:
                    log.info("missed reply (%s) - retrying", e)
                if self._misses >= self.max_misses:
                    return self._down(f"{e} ({self._misses} in a row)")
            return self.poll_interval - (time.monotonic() - t0)
        except Exception as e:  # noqa: BLE001  (port gone)
            return self._down(str(e))
        self._misses = 0
        self.state.connected = True
        self.on_state(self.state)
        return self.poll_interval - (time.monotonic() - t0)

    def _down(self, why: str) -> float:
        log.warning("serial error: %s - reconnecting", why)
        self._misses = 0
        self.state.connected = False
        self.state.squelch_open = False
        self.state.error = why
        self._close()
        self.on_state(self.state)
        return self.reconnect_delay


class SimulatedScanner:
    """Fake scanner for development: random talkgroup activity, no hardware."""

    CHANNELS = [
        ("Metro PD", "Dispatch", "PD North", "01549500", "NFM"),
        ("Metro PD", "Dispatch", "PD South", "01551500", "NFM"),
        ("Metro PD", "Tac", "PD Tac 2", "4217", "P25"),
        ("County Fire", "Dispatch", "Fire Dispatch", "01541300", "FM"),
        ("County Fire", "Ops", "Fireground 3", "4660", "P25"),
        ("County EMS", "Dispatch", "EMS Main", "4701", "P25"),
    ]

    def __init__(self, on_state: StateCallback, poll_interval: float = 0.15):
        self.on_state = on_state
        self.poll_interval = poll_interval
        self.state = ScannerState(connected=True, model="BCD996XT (simulated)", version="Version 1.04.00",
                                  port="SIM")
        self.active_until = 0.0
        self.next_start = time.time() + 2.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="scanner-sim", daemon=True)
        self.tx_listeners: list[Callable[[bool, ScannerState], None]] = []

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        rng = random.Random()
        while not self._stop.is_set():
            now = time.time()
            if not self.state.squelch_open and now >= self.next_start:
                sys_, grp, ch, frq, mod = rng.choice(self.CHANNELS)
                st = self.state
                st.system, st.group, st.channel, st.freq_tgid, st.modulation = sys_, grp, ch, frq, mod
                st.freq_mhz = int(frq) / 10000 if len(frq) == 8 else None
                st.tgid = "" if st.freq_mhz else frq
                st.nac = "293" if mod == "P25" else ""
                st.ctcss = "CTCSS 156.7 Hz" if mod != "P25" else ""
                st.squelch_open = True
                st.rssi = rng.randint(350, 900)
                self.active_until = now + rng.uniform(2.5, 9.0)
                for cb in self.tx_listeners:
                    cb(True, st)
            elif self.state.squelch_open and now >= self.active_until:
                self.state.squelch_open = False
                self.state.rssi = rng.randint(0, 60)
                self.next_start = now + rng.uniform(1.5, 7.0)
                for cb in self.tx_listeners:
                    cb(False, self.state)
            self.state.updated = now
            self.on_state(self.state)
            self._stop.wait(self.poll_interval)
