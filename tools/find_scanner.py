"""Probe every COM port for the BCD996XT and show what it reports.

    .venv\\Scripts\\python tools\\find_scanner.py [--baud 115200] [--port COM7]

Sends MDL / VER / GLG / PWR / STS and prints the raw replies, which is the quickest way to
confirm the cable, the driver and the scanner's serial-port baud setting all agree.
"""
import argparse
import sys
import time
from pathlib import Path

import serial
import serial.tools.list_ports

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scanner_server.protocol import ScannerState, parse_glg, parse_pwr  # noqa: E402


def talk(ser: serial.Serial, cmd: str) -> str:
    ser.reset_input_buffer()
    ser.write(cmd.encode() + b"\r")
    return ser.read_until(b"\r", 2000).decode("ascii", "replace").strip()


def main():
    # scanner display text can contain bytes outside the console code page
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--port", help="probe only this port")
    ap.add_argument("--watch", action="store_true", help="keep polling GLG and print changes")
    a = ap.parse_args()

    ports = [a.port] if a.port else sorted(p.device for p in serial.tools.list_ports.comports())
    if not ports:
        print("no serial ports present - is the USB cable plugged in and its driver installed?")
        return
    for p in serial.tools.list_ports.comports():
        if not a.port or p.device == a.port:
            print(f"{p.device:7} {p.description}  [{p.hwid}]")
    print()
    found = False
    for dev in ports:
        try:
            with serial.Serial(dev, a.baud, timeout=0.6, write_timeout=0.6) as ser:
                mdl = talk(ser, "MDL")
                if not mdl.startswith("MDL,"):
                    print(f"{dev}: no scanner reply ({mdl!r})")
                    continue
                found = True
                print(f"{dev}: {mdl}  {talk(ser, 'VER')}")
                for cmd in ("GLG", "PWR", "STS"):
                    print(f"   {cmd} -> {talk(ser, cmd)}")
                if a.watch:
                    print("\nwatching GLG (Ctrl+C to stop)…")
                    st, last = ScannerState(), None
                    while True:
                        try:
                            parse_glg(talk(ser, "GLG"), st)
                            parse_pwr(talk(ser, "PWR"), st)
                        except ValueError as e:
                            print(f"   (ignored garbled reply: {e})")
                            continue
                        key = (st.squelch_open, st.identity())
                        if key != last:
                            last = key
                            print(f"{time.strftime('%H:%M:%S')} sql={'OPEN ' if st.squelch_open else 'close'} "
                                  f"{st.system} / {st.group} / {st.channel}  "
                                  f"{(str(st.freq_mhz) + ' MHz') if st.freq_mhz else ('TGID ' + st.tgid if st.tgid else '')} {st.modulation} "
                                  f"nac={st.nac} {st.ctcss} rssi={st.rssi}")
                        time.sleep(0.15)
                return
        except KeyboardInterrupt:
            return
        except Exception as e:  # noqa: BLE001
            print(f"{dev}: {e}")
    print("\nNo scanner found. Check: cable in the REAR 'REMOTE/USB' jack, Menu > Settings > Set Serial Port > "
          f"Rear Port = {a.baud}, and that no other program (ProScan/FreeSCAN/Sentinel) has the port open.")


if __name__ == "__main__":
    main()
