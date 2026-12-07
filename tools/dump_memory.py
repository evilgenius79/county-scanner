"""Read-only dump of everything programmed in the BCD996XT (systems, sites, frequencies, groups, channels, TGIDs).

    .venv\\Scripts\\python tools\\dump_memory.py [--port COM5] [--out data/scanner_memory]

Enters Program Mode (PRG), walks the memory with GET commands only (SIN/TRN/SIF/TFQ/GIN/CIN/TIN),
exits with EPG and presses SCAN so the radio resumes scanning.  Nothing is written to the scanner.
Stop the web server first - it owns the COM port.  Writes <out>.json and <out>.txt.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import serial
import serial.tools.list_ports

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scanner_server.protocol import decode_ctcss_dcs, parse_frequency  # noqa: E402

END = {"-1", "", None}


class Radio:
    def __init__(self, port: str, baud: int):
        self.ser = serial.Serial(port, baud, timeout=1.5, write_timeout=1.0)
        self.raw: list[str] = []

    def cmd(self, c: str) -> list[str]:
        self.ser.reset_input_buffer()
        self.ser.write(c.encode() + b"\r")
        line = self.ser.read_until(b"\r", 4000).decode("ascii", "replace").strip()
        self.raw.append(f"{c} -> {line}")
        key = c.split(",")[0]
        i = line.find(key + ",")
        if i < 0:
            raise RuntimeError(f"{c!r} -> {line!r}")
        parts = line[i:].split(",")
        if parts[1:2] in (["ERR"], ["NG"]):
            raise RuntimeError(f"{c!r} -> {line!r}")
        return parts

    def walk(self, head: str, getter, fwd_pos: int):
        """Follow a linked list from head using the FWD_INDEX field position."""
        idx, seen, out = head, set(), []
        while idx not in END and idx not in seen and len(out) < 5000:
            seen.add(idx)
            rec = getter(idx)
            out.append(rec)
            idx = rec["_fwd"]
        return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="auto")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--out", default="data/scanner_memory")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass

    port = a.port
    if port == "auto":
        for p in sorted(x.device for x in serial.tools.list_ports.comports()):
            try:
                with serial.Serial(p, a.baud, timeout=0.5, write_timeout=0.5) as s:
                    s.write(b"MDL\r")
                    if s.read_until(b"\r", 64).startswith(b"MDL,"):
                        port = p
                        break
            except Exception:  # noqa: BLE001
                pass
        if port == "auto":
            sys.exit("scanner not found on any COM port (is the server still running?)")

    r = Radio(port, a.baud)
    model = r.cmd("MDL")[1]
    ver = r.cmd("VER")[1]
    print(f"{model} {ver} on {port}")
    dump = {"model": model, "version": ver, "read_at": time.strftime("%Y-%m-%d %H:%M:%S"), "systems": []}

    if r.cmd("PRG")[1] != "OK":
        sys.exit("scanner refused Program Mode (close menus / direct entry on the radio and retry)")
    try:
        count = int(r.cmd("SCT")[1])
        print(f"{count} systems")
        head = r.cmd("SIH")[1]

        def get_sys(idx):
            p = r.cmd(f"SIN,{idx}")
            return {"index": idx, "type": p[1], "name": p[2], "quick_key": p[3], "hold": p[4],
                    "lockout": p[5] == "1", "delay": p[6], "_fwd": p[13], "_grp_head": p[14],
                    "seq": p[16], "number_tag": p[23], "protect": p[27] == "1" if len(p) > 27 else False}

        def get_grp(idx):
            p = r.cmd(f"GIN,{idx}")
            return {"index": idx, "kind": p[1], "name": p[2], "quick_key": p[3], "lockout": p[4] == "1",
                    "_fwd": p[6], "_chn_head": p[8]}

        def get_chn(idx):
            p = r.cmd(f"CIN,{idx}")
            f = parse_frequency(p[2])
            return {"index": idx, "name": p[1], "freq_mhz": f if f is not None else p[2], "mod": p[3],
                    "tone": decode_ctcss_dcs(p[4]), "lockout": p[6] == "1", "priority": p[7] == "1",
                    "att": p[8] == "1", "_fwd": p[12], "audio_type": p[16], "nac": p[17], "number_tag": p[18]}

        def get_site(idx):
            p = r.cmd(f"SIF,{idx}")
            return {"index": idx, "name": p[2], "quick_key": p[3], "hold": p[4], "lockout": p[5] == "1",
                    "mod": p[6], "att": p[7] == "1", "_fwd": p[12], "_chn_head": p[14],
                    "band_type": p[23] if len(p) > 23 else ""}

        def get_tfq(idx):
            p = r.cmd(f"TFQ,{idx}")
            f = parse_frequency(p[1])
            return {"index": idx, "freq_mhz": f if f is not None else p[1], "lcn": p[2], "lockout": p[3] == "1",
                    "_fwd": p[5]}

        def get_tgid(idx):
            p = r.cmd(f"TIN,{idx}")
            return {"index": idx, "name": p[1], "tgid": p[2], "lockout": p[3] == "1", "priority": p[4] == "1",
                    "_fwd": p[8], "audio_type": p[12] if len(p) > 12 else ""}

        for s in r.walk(head, get_sys, 13):
            print(f"  [{s['type']}] {s['name']}" + ("  (LOCKED OUT)" if s["lockout"] else ""))
            if s["type"] == "CNV":
                s["groups"] = r.walk(s["_grp_head"], get_grp, 6)
                for g in s["groups"]:
                    g["channels"] = r.walk(g["_chn_head"], get_chn, 12)
                    print(f"      group {g['name']}: {len(g['channels'])} channels")
            else:
                t = r.cmd(f"TRN,{s['index']}")
                s["trunk"] = {"id_search": t[1] == "1", "fleet_map": t[9], "mot_id_hex": t[25] == "1" if len(t) > 25 else None,
                              "p25nac": t[28] if len(t) > 28 else ""}
                s["sites"] = r.walk(s["_grp_head"], get_site, 12)
                for site in s["sites"]:
                    site["frequencies"] = r.walk(site["_chn_head"], get_tfq, 5)
                    print(f"      site {site['name']}: {len(site['frequencies'])} frequencies")
                s["groups"] = r.walk(t[21], get_grp, 6)
                for g in s["groups"]:
                    g["tgids"] = r.walk(g["_chn_head"], get_tgid, 8)
                    print(f"      tg group {g['name']}: {len(g['tgids'])} talkgroups")
            dump["systems"].append(s)
    finally:
        try:
            r.cmd("EPG")
        finally:
            time.sleep(0.3)
            r.cmd("KEY,S,P")          # EPG leaves the radio in Hold - resume scanning
            r.ser.close()

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)

    def strip(o):
        if isinstance(o, dict):
            return {k: strip(v) for k, v in o.items() if not k.startswith("_")}
        if isinstance(o, list):
            return [strip(x) for x in o]
        return o

    out.with_suffix(".json").write_text(json.dumps(strip(dump), indent=1), encoding="utf-8")
    out.with_suffix(".raw.txt").write_text("\n".join(r.raw), encoding="utf-8")
    lines = [f"{model} {ver}  dumped {dump['read_at']}", ""]
    for s in dump["systems"]:
        lo = " [L/O]" if s["lockout"] else ""
        lines.append(f"SYSTEM {s['name']!r} type={s['type']} qk={s['quick_key']} hold={s['hold']}{lo}")
        if s["type"] == "CNV":
            for g in s["groups"]:
                lines.append(f"  GROUP {g['name']!r} qk={g['quick_key']}" + (" [L/O]" if g["lockout"] else ""))
                for c in g["channels"]:
                    fl = "".join(x for x, ok in (("L", c["lockout"]), ("P", c["priority"]), ("A", c["att"])) if ok)
                    lines.append(f"    {c['freq_mhz']:>10}  {c['mod']:<4} {c['tone']:<16} {c['name']:<16} {fl}")
        else:
            tr = s["trunk"]
            lines.append(f"  trunk: id_search={tr['id_search']} fleetmap={tr['fleet_map']} nac={tr['p25nac']}")
            for site in s["sites"]:
                lines.append(f"  SITE {site['name']!r} mod={site['mod']} qk={site['quick_key']}" + (" [L/O]" if site["lockout"] else ""))
                lines.append("    " + ", ".join(str(f["freq_mhz"]) + (" L/O" if f["lockout"] else "") for f in site["frequencies"]))
            for g in s["groups"]:
                lines.append(f"  TG GROUP {g['name']!r} qk={g['quick_key']}" + (" [L/O]" if g["lockout"] else ""))
                for t in g["tgids"]:
                    fl = "".join(x for x, ok in (("L", t["lockout"]), ("P", t["priority"])) if ok)
                    lines.append(f"    {t['tgid']:>8}  {t['name']:<16} {fl}")
        lines.append("")
    out.with_suffix(".txt").write_text("\n".join(lines), encoding="utf-8")
    print(f"\nwrote {out.with_suffix('.txt')} and {out.with_suffix('.json')}")


if __name__ == "__main__":
    main()
