"""Uniden BCD996XT remote-control protocol helpers (ASCII, CR-terminated).

Reference: "BCD996XT Operation Specification" section 7.13 REMOTE COMMAND
(published by Uniden).  Serial format: 8N1, no flow
control, 4800-115200 bps (default 115200 after reset).  Every command is a
3-letter keyword followed by comma separated fields and a carriage return.
The scanner answers one line per command; the next command must wait for it.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict, field
import re
import time
from typing import Optional

CR = b"\r"

_CTCSS = [67.0, 69.3, 71.9, 74.4, 77.0, 79.7, 82.5, 85.4, 88.5, 91.5, 94.8, 97.4, 100.0,
          103.5, 107.2, 110.9, 114.8, 118.8, 123.0, 127.3, 131.8, 136.5, 141.3, 146.2,
          151.4, 156.7, 159.8, 162.2, 165.5, 167.9, 171.3, 173.8, 177.3, 179.9, 183.5,
          186.2, 189.9, 192.8, 196.6, 199.5, 203.5, 206.5, 210.7, 218.1, 225.7, 229.1,
          233.6, 241.8, 250.3, 254.1]
_DCS = ["023", "025", "026", "031", "032", "036", "043", "047", "051", "053", "054", "065",
        "071", "072", "073", "074", "114", "115", "116", "122", "125", "131", "132", "134",
        "143", "145", "152", "155", "156", "162", "165", "172", "174", "205", "212", "223",
        "225", "226", "243", "244", "245", "246", "251", "252", "255", "261", "263", "265",
        "266", "271", "274", "306", "311", "315", "325", "331", "332", "343", "346", "351",
        "356", "364", "365", "371", "411", "412", "413", "423", "431", "432", "445", "446",
        "452", "454", "455", "462", "464", "465", "466", "503", "506", "516", "523", "526",
        "532", "546", "565", "606", "612", "624", "627", "631", "632", "654", "662", "664",
        "703", "712", "723", "731", "732", "734", "743", "754"]


def decode_ctcss_dcs(code: str) -> str:
    """Map the GLG [CTCSS/DCS] numeric code (0-231) to human text."""
    if code in ("", None):
        return ""
    try:
        n = int(code)
    except ValueError:
        return code
    if n == 0:
        return ""
    if n == 127:
        return "SEARCH"
    if 64 <= n <= 113:
        return f"CTCSS {_CTCSS[n - 64]:.1f} Hz"
    if 128 <= n <= 231:
        return f"DCS {_DCS[n - 128]}"
    return str(n)


_FREQ_DOT = re.compile(r"^\d{1,4}\.\d{3,4}$")


def parse_frequency(raw: str) -> Optional[float]:
    """Frequency field in either format the radio uses:
    - 8 digits without decimal point (spec, PWR reply):   08510125 -> 851.0125 MHz
    - with decimal point (GLG reply on firmware 1.04):    0151.1000 -> 151.1000 MHz
    Anything else (talkgroup IDs such as 4217, 12-034, I-1234) returns None."""
    raw = (raw or "").strip()
    if len(raw) == 8 and raw.isdigit():
        return int(raw) / 10000.0
    if _FREQ_DOT.match(raw):
        return float(raw)
    return None


def extract(line: str, keyword: str) -> Optional[str]:
    """Return the part of a reply starting at 'KEYWORD,' - tolerates garbage prefixed to the line."""
    i = line.find(keyword + ",")
    return line[i:] if i >= 0 else None


@dataclass
class ScannerState:
    connected: bool = False
    model: str = ""
    version: str = ""
    port: str = ""
    squelch_open: bool = False
    muted: bool = False
    freq_tgid: str = ""
    freq_mhz: Optional[float] = None
    tgid: str = ""
    modulation: str = ""
    attenuator: bool = False
    ctcss_code: str = ""
    ctcss: str = ""
    system: str = ""
    group: str = ""
    channel: str = ""
    site: str = ""
    sys_tag: str = ""
    chan_tag: str = ""
    nac: str = ""
    rssi: int = 0
    rssi_freq_mhz: Optional[float] = None
    updated: float = field(default_factory=time.time)
    error: str = ""

    def identity(self) -> tuple:
        """Fields that define 'the same channel' for transmission splitting."""
        return (self.system, self.group, self.channel, self.freq_tgid)

    def to_dict(self) -> dict:
        return asdict(self)


def parse_glg(line: str, st: ScannerState) -> ScannerState:
    """Parse: GLG,[FRQ/TGID],[MOD],[ATT],[CTCSS/DCS],[NAME1],[NAME2],[NAME3],[SQL],[MUT],[SYS_TAG],[CHAN_TAG],[P25NAC]
    Raises ValueError (and leaves `st` untouched) when the line is not a well-formed GLG reply."""
    body = extract(line.strip(), "GLG")
    if body is None:
        raise ValueError(f"not a GLG response: {line!r}")
    fields = body.split(",")[1:]
    # A line that lost bytes on the wire must not become a state: nothing is written to `st` unless
    # the reply has the right shape.  The idle reply (all fields empty) may be shorter than 12 fields.
    flags = ("0", "1") if fields[0] else ("", "0", "1")
    if any(fields[12:]) or (fields[0] and len(fields) < 9):
        raise ValueError(f"bad GLG field count: {line!r}")
    fields += [""] * (12 - len(fields))
    frq, mod, att, ctc, n1, n2, n3, sql, mut, stag, ctag, nac = fields[:12]
    if att not in ("", "0", "1") or sql not in flags or mut not in flags:
        raise ValueError(f"bad GLG flags: {line!r}")
    st.freq_tgid = frq
    f = parse_frequency(frq)
    st.freq_mhz = f
    st.tgid = "" if f is not None else frq
    st.modulation = mod
    st.attenuator = att == "1"
    st.ctcss_code = ctc
    st.ctcss = decode_ctcss_dcs(ctc)
    st.system, st.group, st.channel = n1.strip(), n2.strip(), n3.strip()
    st.squelch_open = sql == "1"
    st.muted = mut == "1"
    st.sys_tag = "" if stag in ("", "NONE") else stag
    st.chan_tag = "" if ctag in ("", "NONE") else ctag
    st.nac = "" if nac in ("", "NONE") else nac
    st.updated = time.time()
    return st


def parse_pwr(line: str, st: ScannerState) -> ScannerState:
    """Parse: PWR,[RSSI],[FRQ]  (RSSI 0-1023 A/D value)"""
    body = extract(line.strip(), "PWR")
    parts = body.split(",") if body else []
    if len(parts) >= 3:
        try:
            st.rssi = int(parts[1])
        except ValueError:
            pass
        st.rssi_freq_mhz = parse_frequency(parts[2])
    return st


def rssi_percent(rssi: int) -> int:
    return max(0, min(100, round(rssi * 100 / 1023)))
