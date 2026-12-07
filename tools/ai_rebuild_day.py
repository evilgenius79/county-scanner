"""Group one or more past days' labelled clips into incidents and write their summaries.

    .venv\\Scripts\\python tools\\ai_rebuild_day.py 2026-11-19 [2026-11-20 ...]

Uses the key and settings in config.yaml and the live database (safe while the server runs: SQLite WAL,
short writes). Clips must already have been through the per-clip pass (admin page -> AI -> "Process older
clips"); the output says how many have not. Costs a few cents per day of traffic.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scanner_server.ai import Assistant  # noqa: E402
from scanner_server.config import load_config  # noqa: E402
from scanner_server.db import Database  # noqa: E402


def main():
    days = sys.argv[1:]
    if not days:
        sys.exit(__doc__)
    cfg = load_config(ROOT / "config.yaml")
    db = Database(cfg.resolve(cfg.database.path))
    ai = Assistant(cfg.ai, db, cfg.base_dir, lambda msg: None)
    if not ai.ready:
        sys.exit("Claude features are " + ai.state())
    for day in days:
        r = ai.rebuild_day(day)
        print(f"{day}: {r['incidents_changed']} incidents created/updated, "
              f"{r['clips_not_yet_labelled']} clips not yet labelled, summary "
              f"{'written' if r['summary'] else 'not written (nothing notable)'}")
    print(f"estimated spend today: ${db.usage_today():.3f}")
    db.close()


if __name__ == "__main__":
    main()
