"""Keep the scanner server running: start run.py, restart it if it exits, never run two copies.

Run headless with pythonw:   .venv\\Scripts\\pythonw.exe tools\\supervise.py
tools\\install_autostart.ps1 registers it as a Windows logon task. Output goes to data/logs/supervisor.log,
rotated at 5 MB.
"""
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from childlog import pump, rotating  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / ".venv" / "Scripts" / "python.exe"
LOG = ROOT / "data" / "logs"
LOG.mkdir(parents=True, exist_ok=True)
LOCK_PORT = 47979


def port_in_use(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def configured_port() -> int:
    try:
        import yaml
        return int(yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))["server"]["port"])
    except Exception:  # noqa: BLE001
        return 8080


def main():
    # single-instance guard: hold a lock socket for the supervisor's lifetime
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", LOCK_PORT))
    except OSError:
        sys.exit(0)  # another supervisor already running
    out = rotating(LOG / "supervisor.log")     # 5 MB x 3 old files
    delay = 5
    while True:
        port = configured_port()
        while port_in_use(port):          # a server started by hand is still up - wait for it to go away
            time.sleep(30)
        started = time.time()
        out.info(f"{time.strftime('%Y-%m-%d %H:%M:%S')} starting server")
        try:
            # the server's output comes back through a pipe so supervisor.log can rotate (see childlog.py)
            p = subprocess.Popen([str(PY), str(ROOT / "run.py")], cwd=str(ROOT), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            pump(p.stdout, out)
            code = p.wait()
            out.info(f"{time.strftime('%Y-%m-%d %H:%M:%S')} server exited with code {code}")
        except Exception as e:  # noqa: BLE001
            out.info(f"{time.strftime('%Y-%m-%d %H:%M:%S')} supervisor error: {e!r}")
        # back off if it keeps crashing right away, reset once it has run a while
        delay = 5 if time.time() - started > 120 else min(delay * 2, 300)
        time.sleep(delay)


if __name__ == "__main__":
    main()
