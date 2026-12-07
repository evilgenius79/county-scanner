"""Back up the scanner database, aliases and config.

Takes a consistent snapshot of data/scanner.db with SQLite's online backup API (safe while the
server is writing; the source is opened read-only), checks it, gzips it into backups/db/ as
scanner_YYYYMMDD_HHMMSS.db.gz, and copies data/aliases.json and config.yaml next to it with the
same stamp. Keeps the newest --keep sets and deletes older ones (only files matching its own
naming pattern). --mirror DIR also copies the new set to another location (e.g. an Unraid
share); if DIR is missing or unreachable the mirror step is skipped with a warning.

NOTE: the config copy contains the admin token, so treat backups/ (and the mirror) as private.

    .venv\\Scripts\\python.exe tools\\backup.py [--keep 14] [--mirror \\\\TOWER\\backups\\scanner]

Restore: stop the server, gunzip a snapshot over data\\scanner.db (delete scanner.db-wal/-shm).
Exit code 0 = backup made (mirror may have been skipped), 1 = failed. Log: data/logs/backup.log
"""
import argparse
import gzip
import logging
import re
import shutil
import sqlite3
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OWN = re.compile(r"^(scanner|aliases|config)_(\d{8}_\d{6})\.(db\.gz|json|yaml)$")
log = logging.getLogger("backup")


def snapshot(src_db: Path, out_gz: Path) -> int:
    """Online-backup src_db to out_gz. Returns the transmissions row count of the snapshot."""
    tmp = out_gz.with_name(out_gz.name[:-3] + ".tmp")     # scanner_<stamp>.db.tmp
    tmp.unlink(missing_ok=True)
    try:
        src = sqlite3.connect(f"{src_db.as_uri()}?mode=ro", uri=True, timeout=30, isolation_level=None)
        dst = sqlite3.connect(tmp)
        try:
            # pin one read snapshot for both the count and the copy; WAL writers are not blocked
            src.execute("BEGIN")
            src_rows = src.execute("SELECT count(*) FROM transmissions").fetchone()[0]
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")     # single self-contained file (no -wal/-shm)
        finally:
            dst.close()
            src.close()
        chk = sqlite3.connect(f"{tmp.as_uri()}?mode=ro", uri=True)
        try:
            res = chk.execute("PRAGMA integrity_check").fetchall()
            if res != [("ok",)]:
                raise RuntimeError(f"snapshot failed integrity_check: {res[:3]}")
            rows = chk.execute("SELECT count(*) FROM transmissions").fetchone()[0]
        finally:
            chk.close()
        if rows != src_rows:
            raise RuntimeError(f"snapshot has {rows} transmissions, source had {src_rows}")
        part = out_gz.with_name(out_gz.name + ".part")
        with open(tmp, "rb") as fi, gzip.open(part, "wb", compresslevel=6) as fo:
            shutil.copyfileobj(fi, fo, 1024 * 1024)
        part.replace(out_gz)
        return rows
    finally:
        for f in (tmp, tmp.with_name(tmp.name + "-wal"), tmp.with_name(tmp.name + "-shm")):
            f.unlink(missing_ok=True)
        out_gz.with_name(out_gz.name + ".part").unlink(missing_ok=True)


def prune(folder: Path, keep: int) -> None:
    """Delete all but the newest `keep` backup sets. Only touches files matching OWN."""
    sets: dict[str, list[Path]] = {}
    for f in folder.iterdir():
        m = OWN.match(f.name)
        if m and f.is_file():
            sets.setdefault(m.group(2), []).append(f)
    for stamp in sorted(sets)[:-keep] if keep > 0 else []:
        for f in sets[stamp]:
            f.unlink()
            log.info("pruned %s", f)


def main() -> int:
    ap = argparse.ArgumentParser(description="Back up scanner.db, aliases.json and config.yaml")
    ap.add_argument("--db", default=str(ROOT / "data" / "scanner.db"))
    ap.add_argument("--dest", default=str(ROOT / "backups" / "db"))
    ap.add_argument("--keep", type=int, default=14, help="backup sets to keep (default 14)")
    ap.add_argument("--mirror", help="also copy the new set here (skipped if unreachable)")
    a = ap.parse_args()

    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logdir = ROOT / "data" / "logs"
    logdir.mkdir(parents=True, exist_ok=True)
    handlers = [RotatingFileHandler(logdir / "backup.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")]
    if sys.stderr:                                    # None under pythonw
        handlers.append(logging.StreamHandler())
    for h in handlers:
        h.setFormatter(fmt)
    logging.basicConfig(level=logging.INFO, handlers=handlers)

    t0 = time.time()
    src_db, dest = Path(a.db), Path(a.dest)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    made: list[Path] = []
    try:
        if not src_db.exists():
            raise FileNotFoundError(src_db)
        dest.mkdir(parents=True, exist_ok=True)
        wal = src_db.with_name(src_db.name + "-wal")
        need = (src_db.stat().st_size + (wal.stat().st_size if wal.exists() else 0)) * 2 + 50_000_000
        free = shutil.disk_usage(dest).free
        if free < need:
            raise OSError(f"not enough free space in {dest}: {free // 2**20} MB free, need {need // 2**20} MB")

        gz = dest / f"scanner_{stamp}.db.gz"
        rows = snapshot(src_db, gz)
        made.append(gz)
        for name, src in (("aliases", ROOT / "data" / "aliases.json"), ("config", ROOT / "config.yaml")):
            if src.exists():
                out = dest / f"{name}_{stamp}{src.suffix}"
                shutil.copy2(src, out)
                made.append(out)
            else:
                log.warning("%s not found - not backed up", src)
        log.info("backup ok: %s (%.1f MB gz, %d transmissions, integrity ok) + %d file(s) in %.1fs",
                 gz, gz.stat().st_size / 2**20, rows, len(made) - 1, time.time() - t0)
        prune(dest, a.keep)
    except Exception as e:  # noqa: BLE001
        log.exception("BACKUP FAILED: %s", e)
        return 1

    if a.mirror:
        mirror = Path(a.mirror)
        try:
            reachable = mirror.is_dir()
        except OSError:
            reachable = False
        if not reachable:
            log.warning("mirror %s is absent or unreachable - mirror step skipped (local backup is fine)", mirror)
        else:
            try:
                for f in made:
                    part = mirror / (f.name + ".part")
                    shutil.copy2(f, part)
                    part.replace(mirror / f.name)
                prune(mirror, a.keep)
                log.info("mirrored %d file(s) to %s", len(made), mirror)
            except Exception as e:  # noqa: BLE001
                log.exception("MIRROR FAILED (local backup is fine): %s", e)
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
