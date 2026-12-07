"""Entry point:  python run.py [--config config.yaml] [--simulate] [--port 8080]"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import uvicorn

sys.path.insert(0, str(Path(__file__).parent))

from scanner_server.config import load_config  # noqa: E402
from scanner_server.main import create_app  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="Scanner website: live audio, transcripts, incidents, archive")
    ap.add_argument("--config", default=str(Path(__file__).parent / "config.yaml"))
    ap.add_argument("--simulate", action="store_true", help="no hardware: fake scanner + synthetic audio")
    ap.add_argument("--no-stt", action="store_true", help="disable speech-to-text")
    ap.add_argument("--host")
    ap.add_argument("--port", type=int)
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args()

    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    cfg = load_config(args.config)
    from logging.handlers import RotatingFileHandler
    logdir = cfg.resolve("data/logs"); logdir.mkdir(parents=True, exist_ok=True)
    fh = RotatingFileHandler(logdir / "server.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    logging.getLogger().addHandler(fh)
    if args.simulate:
        cfg.scanner.simulate = True
    if cfg.scanner.simulate:
        # keep fake traffic out of the real archive
        cfg.database.path = "data/scanner-sim.db"
        cfg.recording.dir = "recordings-sim"
    if args.no_stt:
        cfg.transcription.enabled = False
    if args.host:
        cfg.server.host = args.host
    if args.port:
        cfg.server.port = args.port

    app = create_app(cfg)
    logging.getLogger("scanner").info("open http://localhost:%d/  (simulate=%s)", cfg.server.port, cfg.scanner.simulate)
    uvicorn.run(app, host=cfg.server.host, port=cfg.server.port, log_level="warning", ws_ping_interval=20,
                ws_ping_timeout=20, ws_max_size=65536, server_header=False, proxy_headers=False,
                date_header=True, timeout_keep_alive=15, limit_concurrency=400)


if __name__ == "__main__":
    main()
