"""Size-rotated log files for the supervisors' child processes.

A file handed straight to a child as its stdout cannot be renamed on Windows while the child
runs, so it could never rotate. Instead the supervisor reads the child's output through a pipe
and writes it here; the file is then only ever open in the supervisor and rotates normally.
"""
import logging
from logging.handlers import RotatingFileHandler


class _Rotating(RotatingFileHandler):
    def doRollover(self):
        try:
            super().doRollover()
        except OSError:      # something else still has the file open: keep appending, try again later
            pass


def rotating(path, max_bytes: int = 5_000_000, backups: int = 3) -> logging.Logger:
    """Logger that writes bare lines to path, keeping path.1 .. path.<backups>."""
    lg = logging.getLogger(f"childlog.{path}")
    if not lg.handlers:
        h = _Rotating(path, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(message)s"))
        lg.addHandler(h)
        lg.setLevel(logging.INFO)
        lg.propagate = False
    return lg


def pump(stream, lg: logging.Logger, on_line=None) -> None:
    """Copy a child's piped output into lg line by line until the pipe closes."""
    for raw in iter(stream.readline, b""):
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        lg.info(line)
        if on_line:
            try:
                on_line(line)
            except Exception:  # noqa: BLE001
                pass
