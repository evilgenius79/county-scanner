"""SQLite storage with FTS5 full-text search over transcripts."""
from __future__ import annotations

import html
import json
import logging
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

log = logging.getLogger("scanner.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS transmissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at REAL NOT NULL,
    ended_at REAL,
    duration REAL,
    system TEXT DEFAULT '',
    grp TEXT DEFAULT '',
    channel TEXT DEFAULT '',
    freq_mhz REAL,
    tgid TEXT DEFAULT '',
    modulation TEXT DEFAULT '',
    ctcss TEXT DEFAULT '',
    nac TEXT DEFAULT '',
    sys_tag TEXT DEFAULT '',
    chan_tag TEXT DEFAULT '',
    rssi_max INTEGER DEFAULT 0,
    peak_db REAL,
    source TEXT DEFAULT 'scanner',
    audio_path TEXT,
    audio_format TEXT,
    transcript TEXT DEFAULT '',
    transcript_status TEXT DEFAULT 'pending',
    transcript_model TEXT DEFAULT '',
    transcript_lang TEXT DEFAULT '',
    transcript_secs REAL,
    segments_json TEXT DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_tx_started ON transmissions(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_tx_channel ON transmissions(system, grp, channel);
CREATE INDEX IF NOT EXISTS idx_tx_status ON transmissions(transcript_status);
CREATE INDEX IF NOT EXISTS idx_tx_source ON transmissions(source, started_at);

CREATE VIRTUAL TABLE IF NOT EXISTS tx_fts USING fts5(
    transcript, system, grp, channel, tgid,
    content='transmissions', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS tx_ai AFTER INSERT ON transmissions BEGIN
  INSERT INTO tx_fts(rowid, transcript, system, grp, channel, tgid)
  VALUES (new.id, new.transcript, new.system, new.grp, new.channel, new.tgid);
END;
CREATE TRIGGER IF NOT EXISTS tx_ad AFTER DELETE ON transmissions BEGIN
  INSERT INTO tx_fts(tx_fts, rowid, transcript, system, grp, channel, tgid)
  VALUES ('delete', old.id, old.transcript, old.system, old.grp, old.channel, old.tgid);
END;
"""

# Re-index a row only when an indexed column is written (status / review / confidence updates leave FTS alone).
TX_AU = """
CREATE TRIGGER IF NOT EXISTS tx_au AFTER UPDATE OF transcript, system, grp, channel, tgid ON transmissions BEGIN
  INSERT INTO tx_fts(tx_fts, rowid, transcript, system, grp, channel, tgid)
  VALUES ('delete', old.id, old.transcript, old.system, old.grp, old.channel, old.tgid);
  INSERT INTO tx_fts(rowid, transcript, system, grp, channel, tgid)
  VALUES (new.id, new.transcript, new.system, new.grp, new.channel, new.tgid);
END;
"""

COLUMNS = ["id", "started_at", "ended_at", "duration", "system", "grp", "channel", "freq_mhz", "tgid",
           "modulation", "ctcss", "nac", "sys_tag", "chan_tag", "rssi_max", "peak_db", "source", "site",
           "audio_path", "audio_format", "transcript", "transcript_status", "transcript_model",
           "transcript_lang", "transcript_secs", "segments_json"]

# What visitors get (REST and WebSocket). Review text/state, confidence, levels and the file path stay private.
PUBLIC_COLUMNS = ("id", "started_at", "duration", "system", "grp", "channel", "freq_mhz", "tgid", "modulation",
                  "ctcss", "nac", "rssi_max", "source", "site", "audio_format", "transcript",
                  "transcript_status", "transcript_model", "transcript_secs",
                  "ai_text", "ai_category", "ai_location", "ai_flag")

# Columns the Claude pass (scanner_server/ai.py) fills in. ai_status: '' not looked at yet, 'done',
# 'skipped' (nothing worth sending), 'error'. ai_text is '' when the transcript needed no change.
AI_COLUMNS = (("ai_status", "TEXT DEFAULT ''"), ("ai_text", "TEXT DEFAULT ''"), ("ai_category", "TEXT DEFAULT ''"),
              ("ai_location", "TEXT DEFAULT ''"), ("ai_severity", "INTEGER DEFAULT 0"),
              ("ai_flag", "TEXT DEFAULT ''"), ("ai_note", "TEXT DEFAULT ''"), ("ai_model", "TEXT DEFAULT ''"),
              ("ai_at", "REAL"), ("incident_id", "INTEGER"))

AI_SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at REAL NOT NULL, updated_at REAL NOT NULL, created_at REAL NOT NULL,
    title TEXT DEFAULT '', category TEXT DEFAULT '', location TEXT DEFAULT '',
    severity INTEGER DEFAULT 0, summary TEXT DEFAULT '', status TEXT DEFAULT 'open',
    alerted INTEGER DEFAULT 0, model TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_inc_started ON incidents(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_inc_status ON incidents(status, updated_at);
CREATE TABLE IF NOT EXISTS daily_summaries (
    day TEXT PRIMARY KEY, text TEXT DEFAULT '', created_at REAL, final INTEGER DEFAULT 0,
    incidents INTEGER DEFAULT 0, model TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS ai_usage (
    day TEXT NOT NULL, feature TEXT NOT NULL, model TEXT NOT NULL, calls INTEGER DEFAULT 0,
    input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0, cache_read INTEGER DEFAULT 0,
    cache_write INTEGER DEFAULT 0, cost_usd REAL DEFAULT 0,
    PRIMARY KEY (day, feature, model));
CREATE TABLE IF NOT EXISTS geocode_cache (q TEXT PRIMARY KEY, result TEXT, at REAL);
CREATE TABLE IF NOT EXISTS ask_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, ip_hash TEXT DEFAULT '',
    question TEXT DEFAULT '', answer TEXT DEFAULT '', ok INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS period_summaries (
    kind TEXT NOT NULL, start TEXT NOT NULL, text TEXT DEFAULT '', created_at REAL, final INTEGER DEFAULT 0,
    incidents INTEGER DEFAULT 0, model TEXT DEFAULT '', PRIMARY KEY (kind, start));
CREATE INDEX IF NOT EXISTS idx_tx_ai ON transmissions(ai_status, started_at);
CREATE INDEX IF NOT EXISTS idx_tx_incident ON transmissions(incident_id);
"""
_PUB = ", ".join(f"t.{c}" for c in PUBLIC_COLUMNS) + ", t.audio_path"


def public_tx(d: dict[str, Any], segments: bool = False) -> dict[str, Any]:
    """The public view of a transmissions row (a dict from row_to_dict or a Row)."""
    out = {k: d[k] for k in PUBLIC_COLUMNS if k in d.keys()}
    # the page only needs to know whether a clip has audio; say where to fetch it, not where it is stored
    out["has_audio"] = bool(d["audio_path"])
    out["audio_path"] = f"/audio/{d['id']}" if d["audio_path"] else ""
    if "snippet" in d.keys():
        out["snippet"] = d["snippet"]
    if segments:
        segs = d["segments"] if "segments" in d.keys() else []
        out["segments"] = [{"start": g.get("start"), "end": g.get("end"), "text": g.get("text", "")}
                           for g in segs if isinstance(g, dict)]
    return out


class Database:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(SCHEMA)
        self._migrate_fts_trigger()
        self._local = threading.local()     # one read-only connection per reader thread (public reads)
        self._readers: list[sqlite3.Connection] = []
        self._cache: dict[str, tuple[float, Any]] = {}
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(transmissions)")}
        if "site" not in cols:
            self._conn.execute("ALTER TABLE transmissions ADD COLUMN site TEXT DEFAULT ''")
        for col, decl in (("corrected", "TEXT DEFAULT ''"), ("review_status", "TEXT DEFAULT ''"),
                          ("reviewed_at", "REAL"), ("confidence", "REAL"),
                          # hidden from visitors by the site owner (the recording and its text stay stored)
                          ("hidden", "INTEGER DEFAULT 0")):
            if col not in cols:
                self._conn.execute(f"ALTER TABLE transmissions ADD COLUMN {col} {decl}")
        for col, decl in AI_COLUMNS:
            if col not in cols:
                self._conn.execute(f"ALTER TABLE transmissions ADD COLUMN {col} {decl}")
        self._conn.executescript(AI_SCHEMA)
        # where an incident sits on the map; geo_for is the location text the point was worked out from
        inc_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(incidents)")}
        for col, decl in (("lat", "REAL"), ("lon", "REAL"), ("geo_precision", "TEXT DEFAULT ''"),
                          ("geo_how", "TEXT DEFAULT ''"), ("geo_for", "TEXT"),
                          # someone was taken into custody; custody_for is the updated_at it was judged at
                          ("custody", "INTEGER"), ("custody_note", "TEXT DEFAULT ''"), ("custody_for", "REAL"),
                          # when the incident was sent to alert subscribers (NULL = not yet looked at)
                          ("push_at", "REAL"), ("push_sev", "INTEGER"),
                          # the site owner's hand: hidden from visitors; `edited` lists the fields corrected by
                          # hand (the AI pass leaves those alone); pin_locked = the map pin was placed by hand
                          ("hidden", "INTEGER DEFAULT 0"), ("edited", "TEXT DEFAULT ''"),
                          # when it was looked at for the Facebook Page, and the post made (if one was)
                          ("fb_at", "REAL"), ("fb_post_id", "TEXT DEFAULT ''"),
                          ("pin_locked", "INTEGER DEFAULT 0")):
            if col not in inc_cols:
                self._conn.execute(f"ALTER TABLE incidents ADD COLUMN {col} {decl}")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_tx_review ON transmissions(review_status, confidence)")
        # problems visitors report about an incident or a call
        self._conn.executescript(
            "CREATE TABLE IF NOT EXISTS reports (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, "
            "ip_hash TEXT DEFAULT '', kind TEXT NOT NULL, ref_id INTEGER NOT NULL, reason TEXT DEFAULT '', "
            "message TEXT DEFAULT '', contact TEXT DEFAULT '', status TEXT DEFAULT 'new');"
            "CREATE INDEX IF NOT EXISTS idx_reports_status ON reports(status, at DESC);")
        # alert subscribers: a browser's push subscription and the visitor's choices, nothing else
        self._conn.executescript(
            "CREATE TABLE IF NOT EXISTS push_subs ("
            "  endpoint TEXT PRIMARY KEY, p256dh TEXT NOT NULL, auth TEXT NOT NULL, prefs TEXT DEFAULT '{}',"
            "  created_at REAL NOT NULL, updated_at REAL, last_ok REAL, fails INTEGER DEFAULT 0);"
            "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);")
        self._conn.executescript(
            "CREATE TABLE IF NOT EXISTS visits ("
            "  day TEXT NOT NULL, ip_hash TEXT NOT NULL, hits INTEGER NOT NULL DEFAULT 0,"
            "  first_ts REAL, last_ts REAL, last_path TEXT DEFAULT '', user_agent TEXT DEFAULT '',"
            "  client_ip TEXT DEFAULT '',"
            "  PRIMARY KEY (day, ip_hash));"
            "CREATE INDEX IF NOT EXISTS idx_visits_day ON visits(day);"
            "CREATE TABLE IF NOT EXISTS geo_ip ("
            "  ip TEXT PRIMARY KEY, status TEXT DEFAULT '', country TEXT DEFAULT '',"
            "  country_code TEXT DEFAULT '', region TEXT DEFAULT '', city TEXT DEFAULT '',"
            "  lat REAL, lon REAL, isp TEXT DEFAULT '', org TEXT DEFAULT '', fetched_ts REAL);"
            "CREATE TABLE IF NOT EXISTS bot_log ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, day TEXT NOT NULL,"
            "  ip_hash TEXT DEFAULT '', label TEXT DEFAULT '', category TEXT DEFAULT '',"
            "  blocked INTEGER DEFAULT 0, path TEXT DEFAULT '', user_agent TEXT DEFAULT '');"
            "CREATE INDEX IF NOT EXISTS idx_botlog_ts ON bot_log(ts DESC);"
            "CREATE TABLE IF NOT EXISTS listener_sessions ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT, ip_hash TEXT NOT NULL, connected_at REAL NOT NULL,"
            "  ended_at REAL, duration_s REAL DEFAULT 0, audio_s REAL DEFAULT 0,"
            "  path TEXT DEFAULT '', user_agent TEXT DEFAULT '');"
            "CREATE INDEX IF NOT EXISTS idx_sess_ip ON listener_sessions(ip_hash);"
            "CREATE INDEX IF NOT EXISTS idx_sess_conn ON listener_sessions(connected_at DESC);")
        # migrate older DBs that predate the client_ip column on visits
        vcols = {r[1] for r in self._conn.execute("PRAGMA table_info(visits)").fetchall()}
        if "client_ip" not in vcols:
            self._conn.execute("ALTER TABLE visits ADD COLUMN client_ip TEXT DEFAULT ''")
        self._conn.executescript(
            "CREATE TABLE IF NOT EXISTS site_notes ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL NOT NULL, updated_at REAL,"
            "  level TEXT DEFAULT 'info', title TEXT DEFAULT '', body TEXT DEFAULT '',"
            "  active INTEGER DEFAULT 1, pinned INTEGER DEFAULT 0);"
            "CREATE INDEX IF NOT EXISTS idx_notes_live ON site_notes(active, pinned DESC, created_at DESC);")
        # notes the health monitor posts by itself carry the problem code here; '' = written by the admin
        if "auto_code" not in {r[1] for r in self._conn.execute("PRAGMA table_info(site_notes)")}:
            self._conn.execute("ALTER TABLE site_notes ADD COLUMN auto_code TEXT DEFAULT ''")
        self._backfill_confidence()

    def _migrate_fts_trigger(self) -> None:
        """Swap the old update trigger (fired on any column) for TX_AU; a no-op once done."""
        with self._lock:
            row = self._conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='tx_au'").fetchone()
            if row and "UPDATE OF" in (row[0] or ""):
                return
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DROP TRIGGER IF EXISTS tx_au")
                self._conn.execute(TX_AU)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            if row:
                log.info("search-index update trigger narrowed to the indexed columns")

    def _backfill_confidence(self) -> None:
        # only rows that have scored segments but no score yet; tone-only/empty clips legitimately stay NULL
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, segments_json FROM transmissions WHERE confidence IS NULL "
                "AND segments_json LIKE '%\"logprob\"%'").fetchall()
            n = 0
            for r in rows:
                try:
                    segs = json.loads(r["segments_json"] or "[]")
                except json.JSONDecodeError:
                    continue
                conf = _confidence(segs)
                if conf is not None:
                    self._conn.execute("UPDATE transmissions SET confidence=? WHERE id=?", (conf, r["id"]))
                    n += 1
            if n:
                log.info("scored confidence on %d clips", n)

    def _ro(self) -> sqlite3.Connection:
        """This thread's read-only connection: public reads never wait behind the writer lock or each other."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(f"file:{quote(self.path.resolve().as_posix(), safe='/:')}?mode=ro", uri=True,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            self._local.conn = conn
            with self._lock:
                self._readers.append(conn)
        return conn

    def _cached(self, key: str, ttl: float, fn):
        hit = self._cache.get(key)
        now = time.monotonic()
        if hit and now - hit[0] < ttl:
            return hit[1]
        val = fn()
        self._cache[key] = (now, val)
        return val

    def close(self):
        with self._lock:
            for c in self._readers:
                try:
                    c.close()
                except sqlite3.Error:
                    pass
            self._readers.clear()
            self._conn.close()

    # ---------- helpers ----------
    @staticmethod
    def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        if "segments_json" in d:
            try:
                d["segments"] = json.loads(d.pop("segments_json") or "[]")
            except json.JSONDecodeError:
                d["segments"] = []
        return d

    # ---------- writes ----------
    def insert_transmission(self, rec: dict[str, Any]) -> int:
        cols = [c for c in COLUMNS if c != "id" and c in rec]
        sql = f"INSERT INTO transmissions ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"
        with self._lock:
            cur = self._conn.execute(sql, [rec[c] for c in cols])
            return int(cur.lastrowid)

    def update(self, tx_id: int, **fields: Any) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self._lock:
            self._conn.execute(f"UPDATE transmissions SET {sets} WHERE id = ?", [*fields.values(), tx_id])

    # ---------- site notes (visitor-facing announcements) ----------
    NOTE_LEVELS = ("info", "warn", "ok", "maint")

    @staticmethod
    def _note_row(r: sqlite3.Row) -> dict[str, Any]:
        d = dict(r)
        d["active"] = bool(d.get("active"))
        d["pinned"] = bool(d.get("pinned"))
        return d

    def notes_public(self) -> list[dict]:
        """Active notes only, pinned first then newest — what visitors see."""
        rows = self._ro().execute(
            "SELECT id, created_at, updated_at, level, title, body FROM site_notes "
            "WHERE active = 1 ORDER BY pinned DESC, created_at DESC").fetchall()
        return [dict(r) for r in rows]

    # automatic notes (health monitor): at most one per problem code, never mixed up with the admin's own
    def auto_notes(self) -> dict[str, float]:
        """auto_code -> created_at of every automatic note, active or not."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT auto_code, MIN(created_at) FROM site_notes WHERE auto_code <> '' GROUP BY auto_code").fetchall()
        return {r[0]: r[1] for r in rows}

    def auto_note_add(self, code: str, title: str, body: str, since: Optional[float] = None) -> bool:
        now = time.time()
        with self._lock:
            if self._conn.execute("SELECT 1 FROM site_notes WHERE auto_code = ?", (code,)).fetchone():
                return False
            self._conn.execute(
                "INSERT INTO site_notes (created_at, updated_at, level, title, body, active, pinned, auto_code) "
                "VALUES (?, ?, 'warn', ?, ?, 1, 0, ?)", (since or now, now, title, body, code))
            return True

    def auto_note_clear(self, code: str) -> bool:
        with self._lock:
            return self._conn.execute("DELETE FROM site_notes WHERE auto_code = ?", (code,)).rowcount > 0

    def notes_all(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM site_notes ORDER BY pinned DESC, created_at DESC").fetchall()
        return [self._note_row(r) for r in rows]

    def note_get(self, note_id: int) -> Optional[dict]:
        with self._lock:
            r = self._conn.execute("SELECT * FROM site_notes WHERE id = ?", (note_id,)).fetchone()
        return self._note_row(r) if r else None

    def note_add(self, level: str, title: str, body: str,
                 active: bool = True, pinned: bool = False) -> dict:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO site_notes (created_at, updated_at, level, title, body, active, pinned) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (now, now, level, title, body, int(active), int(pinned)))
            nid = int(cur.lastrowid)
        return self.note_get(nid)

    def note_update(self, note_id: int, **fields: Any) -> Optional[dict]:
        allowed = {"level", "title", "body", "active", "pinned"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if "active" in sets:
            sets["active"] = int(bool(sets["active"]))
        if "pinned" in sets:
            sets["pinned"] = int(bool(sets["pinned"]))
        if not sets:
            return self.note_get(note_id)
        sets["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in sets)
        with self._lock:
            cur = self._conn.execute(f"UPDATE site_notes SET {cols} WHERE id = ?",
                                     [*sets.values(), note_id])
            if cur.rowcount == 0:
                return None
        return self.note_get(note_id)

    def note_delete(self, note_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM site_notes WHERE id = ?", (note_id,))
            return cur.rowcount > 0

    def set_transcript(self, tx_id: int, text: str, segments: list[dict], model: str, lang: str,
                       secs: float, status: str = "done") -> None:
        self.update(tx_id, transcript=text, segments_json=json.dumps(segments), transcript_model=model,
                    transcript_lang=lang, transcript_secs=secs, transcript_status=status,
                    confidence=_confidence(segments))

    # ---------- review / training ----------
    def review_queue(self, mode: str = "worst", only_unreviewed: bool = True, system: str = "",
                     grp: str = "", channel: str = "", min_duration: float = 0.0,
                     limit: int = 1, after_id: Optional[int] = None, status: str = "") -> list[dict]:
        where = ["t.transcript_status != 'disabled'", "t.audio_path IS NOT NULL", "t.audio_path <> ''"]
        params: list = []
        # `status` (when set) selects which review state to show and overrides only_unreviewed:
        #   corrected / approved -> that exact state; reviewed -> either; all -> no filter.
        if status == "corrected":
            where.append("t.review_status = 'corrected'")
        elif status == "approved":
            where.append("t.review_status = 'approved'")
        elif status == "reviewed":
            where.append("t.review_status IN ('corrected', 'approved')")
        elif status == "all":
            pass
        elif only_unreviewed:
            where.append("(t.review_status IS NULL OR t.review_status = '')")
        for col, val in (("system", system), ("grp", grp), ("channel", channel)):
            if val:
                where.append(f"t.{col} = ?"); params.append(val)
        if min_duration:
            where.append("t.duration >= ?"); params.append(min_duration)
        if after_id is not None:
            where.append("t.id > ?"); params.append(after_id)
        order = {"worst": "t.confidence IS NULL, t.confidence ASC, t.duration DESC",
                 "newest": "t.started_at DESC", "oldest": "t.started_at ASC",
                 "longest": "t.duration DESC"}.get(mode, "t.confidence ASC")
        sql = (f"SELECT * FROM transmissions t WHERE {' AND '.join(where)} "
               f"ORDER BY {order} LIMIT ?")
        with self._lock:
            rows = self._conn.execute(sql, [*params, limit]).fetchall()
        return [self.row_to_dict(r) for r in rows]

    def save_correction(self, tx_id: int, text: str, status: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE transmissions SET corrected=?, review_status=?, reviewed_at=? WHERE id=?",
                (text, status, time.time(), tx_id))
            return cur.rowcount > 0

    def review_stats(self) -> dict:
        with self._lock:
            total = self._conn.execute(
                "SELECT COUNT(*) FROM transmissions WHERE transcript_status != 'disabled' "
                "AND audio_path IS NOT NULL AND audio_path <> ''").fetchone()[0]
            rows = self._conn.execute(
                "SELECT review_status, COUNT(*) n FROM transmissions "
                "WHERE review_status IS NOT NULL AND review_status <> '' GROUP BY review_status").fetchall()
            by = {r["review_status"]: r["n"] for r in rows}
        done = sum(by.get(k, 0) for k in ("corrected", "approved"))
        return {"total": total, "reviewed": sum(by.values()), "training_ready": done,
                "corrected": by.get("corrected", 0), "approved": by.get("approved", 0),
                "skipped": by.get("skipped", 0), "junk": by.get("junk", 0)}

    def training_rows(self) -> list[dict]:
        """Clips the reviewer kept: 'approved' uses the Whisper draft, 'corrected' uses the edited text."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, audio_path, transcript, corrected, review_status, duration, system, grp, channel "
                "FROM transmissions WHERE review_status IN ('approved','corrected') "
                "AND audio_path IS NOT NULL AND audio_path <> '' ORDER BY id").fetchall()
        out = []
        for r in rows:
            text = (r["corrected"] if r["review_status"] == "corrected" else r["transcript"]) or ""
            text = text.strip()
            if text:
                out.append({"id": r["id"], "audio_path": r["audio_path"], "text": text,
                            "duration": r["duration"], "channel": r["channel"]})
        return out

    def delete(self, tx_id: int) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT audio_path FROM transmissions WHERE id=?", (tx_id,)).fetchone()
            if not row:
                return None
            self._conn.execute("DELETE FROM transmissions WHERE id=?", (tx_id,))
            return row["audio_path"]

    # ---------- reads ----------
    def get(self, tx_id: int) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM transmissions WHERE id=?", (tx_id,)).fetchone()
        return self.row_to_dict(row) if row else None

    def get_public(self, tx_id: int, owner: bool = False) -> Optional[dict]:
        """One call as visitors see it. A hidden call is only returned to the site owner (marked hidden)."""
        row = self._ro().execute(
            f"SELECT {_PUB}, t.segments_json, t.hidden FROM transmissions t WHERE t.id=?", (tx_id,)).fetchone()
        if not row or (row["hidden"] and not owner):
            return None
        out = public_tx(self.row_to_dict(row), segments=True)
        if owner:
            out["hidden"] = bool(row["hidden"])
        return out

    def audio_path(self, tx_id: int, owner: bool = False) -> Optional[str]:
        row = self._ro().execute("SELECT audio_path, hidden FROM transmissions WHERE id=?", (tx_id,)).fetchone()
        return row[0] if row and (owner or not row[1]) else None

    def tx_set_hidden(self, tx_id: int, hidden: bool) -> bool:
        with self._lock:
            return self._conn.execute("UPDATE transmissions SET hidden=? WHERE id=?",
                                      (1 if hidden else 0, tx_id)).rowcount > 0

    def incident_calls_set_hidden(self, inc_id: int, hidden: bool) -> list[int]:
        """Hide (or show again) every call that belongs to an incident. Returns their ids."""
        with self._lock:
            ids = [r[0] for r in self._conn.execute("SELECT id FROM transmissions WHERE incident_id=?", (inc_id,))]
            self._conn.execute("UPDATE transmissions SET hidden=? WHERE incident_id=?", (1 if hidden else 0, inc_id))
        return ids

    def calls_hidden(self, limit: int = 300) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT id, started_at, channel, incident_id FROM transmissions WHERE hidden=1 "
                "ORDER BY started_at DESC LIMIT ?", (limit,))]

    def recent(self, limit: int = 50) -> list[dict]:
        rows = self._ro().execute(
            f"SELECT {_PUB} FROM transmissions t WHERE COALESCE(t.hidden,0)=0 ORDER BY t.started_at DESC LIMIT ?", (limit,)).fetchall()
        return [public_tx(r) for r in rows]

    # ---------- health monitor ----------
    def newest_by_source(self) -> dict[str, float]:
        """source -> start time of its newest stored clip."""
        rows = self._ro().execute("SELECT source, MAX(started_at) FROM transmissions GROUP BY source").fetchall()
        return {r[0] or "": r[1] for r in rows}

    def recent_peaks(self, limit: int = 20) -> list[float]:
        """Peak levels (dBFS) of the newest scanner clips, oldest first."""
        rows = self._ro().execute(
            "SELECT peak_db FROM transmissions WHERE source IN ('scanner','vad') AND peak_db IS NOT NULL "
            "ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
        return [r[0] for r in reversed(rows)]

    def pending_transcriptions(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM transmissions WHERE transcript_status IN ('pending','queued') "
                "ORDER BY started_at ASC").fetchall()
        return [self.row_to_dict(r) for r in rows]

    def search(self, q: str = "", system: str = "", grp: str = "", channel: str = "",
               tgid: str = "", since: Optional[float] = None, until: Optional[float] = None,
               has_transcript: Optional[bool] = None, min_duration: Optional[float] = None,
               limit: int = 50, offset: int = 0, order: str = "desc", device: str = "") -> tuple[list[dict], int]:
        # device filter: which receiver recorded the call (uni = Uniden scanner, plu = Pluto SAFE-T, etc.)
        device_sources = {"uni": ("scanner", "vad"), "plu": ("sdr-p25",), "bus": ("sdr-bus",),
                          "air": ("sdr-air",), "dmr": ("sdr-dmr",)}
        where, params = ["COALESCE(t.hidden,0)=0"], []
        if device in device_sources:
            srcs = device_sources[device]
            where.append("t.source IN (%s)" % ",".join("?" * len(srcs)))
            params.extend(srcs)
        if system:
            where.append("t.system = ?"); params.append(system)
        if grp:
            where.append("t.grp = ?"); params.append(grp)
        if channel:
            where.append("t.channel = ?"); params.append(channel)
        if tgid:
            where.append("t.tgid = ?"); params.append(tgid)
        if since is not None:
            where.append("t.started_at >= ?"); params.append(since)
        if until is not None:
            where.append("t.started_at <= ?"); params.append(until)
        if has_transcript is True:
            where.append("t.transcript <> ''")
        elif has_transcript is False:
            where.append("t.transcript = ''")
        if min_duration:
            where.append("t.duration >= ?"); params.append(min_duration)

        q = (q or "").strip()[:200]
        order_by = f"ORDER BY t.started_at {'ASC' if order == 'asc' else 'DESC'}"
        conn = self._ro()
        try:
            if q:
                match = _fts_query(q)
                base = ("FROM transmissions t JOIN tx_fts f ON f.rowid = t.id "
                        "WHERE tx_fts MATCH ?" + "".join(f" AND {w}" for w in where))
                total = conn.execute(f"SELECT COUNT(*) {base}", [match, *params]).fetchone()[0]
                # pick the page first, then build snippets for those rows only (snippet() is the slow part)
                ids = [r[0] for r in conn.execute(
                    f"SELECT t.id {base} {order_by} LIMIT ? OFFSET ?", [match, *params, limit, offset])]
                rows = conn.execute(
                    f"SELECT {_PUB}, snippet(tx_fts, 0, char(1), char(2), ' … ', 18) AS snippet "
                    "FROM transmissions t JOIN tx_fts f ON f.rowid = t.id "
                    f"WHERE tx_fts MATCH ? AND t.id IN ({','.join('?' * len(ids))}) {order_by}",
                    [match, *ids]).fetchall() if ids else []
            else:
                base = "FROM transmissions t" + (" WHERE " + " AND ".join(where) if where else "")
                total = conn.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
                rows = conn.execute(
                    f"SELECT {_PUB}, NULL AS snippet {base} {order_by} LIMIT ? OFFSET ?",
                    [*params, limit, offset]).fetchall()
        except sqlite3.OperationalError as e:  # bad FTS syntax etc.
            log.debug("search failed: %s", e)
            raise ValueError("search error: could not run that query") from e
        out = [public_tx(r) for r in rows]
        for d in out:   # escape transcript text, then turn the sentinel markers into <mark>
            if d.get("snippet"):
                d["snippet"] = html.escape(d["snippet"]).replace("", "<mark>").replace("", "</mark>")
        return out, int(total)

    def apply_aliases(self, aliases) -> int:
        """Rewrite stored names with full aliases (idempotent). Returns rows changed."""
        n = 0
        with self._lock:
            rows = self._conn.execute("SELECT id, system, grp, channel, tgid, site FROM transmissions").fetchall()
            for r in rows:
                s, g, c, site = aliases.resolve(r["system"] or "", r["grp"] or "", r["channel"] or "",
                                                r["tgid"] or "", r["site"] or "")
                if (s, g, c, site) != (r["system"], r["grp"], r["channel"], r["site"]):
                    self._conn.execute("UPDATE transmissions SET system=?, grp=?, channel=?, site=? WHERE id=?",
                                       (s, g, c, site, r["id"]))
                    n += 1
        return n

    # facets and stats scan the whole table and every page load asks for them: answer from a short-lived copy
    CACHE_TTL = 15.0

    def facets(self) -> dict[str, list[dict]]:
        return self._cached("facets", self.CACHE_TTL, self._facets)

    def _facets(self) -> dict[str, list[dict]]:
        conn = self._ro()
        systems = conn.execute(
            "SELECT system AS name, COUNT(*) AS n FROM transmissions WHERE system<>'' "
            "GROUP BY system ORDER BY n DESC").fetchall()
        groups = conn.execute(
            "SELECT system, grp AS name, COUNT(*) AS n FROM transmissions WHERE grp<>'' "
            "GROUP BY system, grp ORDER BY n DESC").fetchall()
        channels = conn.execute(
            "SELECT system, grp, channel AS name, COUNT(*) AS n FROM transmissions WHERE channel<>'' "
            "GROUP BY system, grp, channel ORDER BY n DESC").fetchall()
        return {"systems": [dict(r) for r in systems], "groups": [dict(r) for r in groups],
                "channels": [dict(r) for r in channels]}

    def stats(self) -> dict[str, Any]:
        return self._cached("stats", self.CACHE_TTL, self._stats)

    def _stats(self) -> dict[str, Any]:
        day_ago = time.time() - 86400
        conn = self._ro()
        total = conn.execute("SELECT COUNT(*), COALESCE(SUM(duration),0) FROM transmissions").fetchone()
        last24 = conn.execute(
            "SELECT COUNT(*) FROM transmissions WHERE started_at >= ?", (day_ago,)).fetchone()[0]
        pending = conn.execute(
            "SELECT COUNT(*) FROM transmissions WHERE transcript_status IN ('pending','queued','running')"
        ).fetchone()[0]
        per_hour = conn.execute(
            "SELECT CAST((started_at / 3600) AS INTEGER) * 3600 AS hour, COUNT(*) AS n "
            "FROM transmissions WHERE started_at >= ? GROUP BY hour ORDER BY hour", (day_ago,)).fetchall()
        top = conn.execute(
            "SELECT system, grp, channel, COUNT(*) AS n, SUM(duration) AS secs FROM transmissions "
            "WHERE started_at >= ? GROUP BY system, grp, channel ORDER BY n DESC LIMIT 10", (day_ago,)
        ).fetchall()
        first = conn.execute("SELECT MIN(started_at) FROM transmissions").fetchone()[0]
        return {"total": total[0], "total_seconds": total[1], "last_24h": last24, "pending_transcripts": pending,
                "per_hour": [dict(r) for r in per_hour], "top_channels": [dict(r) for r in top],
                "first_recording": first}

    # ---------- Claude pass: per-clip results, incidents, daily summaries, spend ----------
    def ai_context(self, tx_id: int, n: int, minutes: float) -> tuple[Optional[dict], list[dict]]:
        """The clip and up to `n` earlier clips on the same channel within `minutes` (oldest first)."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM transmissions WHERE id=?", (tx_id,)).fetchone()
            if not row:
                return None, []
            prev = self._conn.execute(
                "SELECT id, started_at, transcript, ai_text FROM transmissions "
                "WHERE system=? AND grp=? AND channel=? AND tgid=? AND id<>? AND started_at<? AND started_at>=? "
                "AND transcript<>'' ORDER BY started_at DESC LIMIT ?",
                (row["system"], row["grp"], row["channel"], row["tgid"], tx_id, row["started_at"],
                 row["started_at"] - minutes * 60, n)).fetchall()
        return dict(row), [dict(r) for r in reversed(prev)]

    def ai_pending(self, since: float, limit: int) -> list[int]:
        """Transcribed clips the Claude pass has not looked at yet, oldest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM transmissions WHERE (ai_status IS NULL OR ai_status='') AND transcript<>'' "
                "AND transcript_status='done' AND started_at>=? ORDER BY started_at ASC LIMIT ?",
                (since, limit)).fetchall()
        return [r[0] for r in rows]

    def ai_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT COALESCE(ai_status,'') s, COUNT(*) n FROM transmissions WHERE transcript<>'' GROUP BY s").fetchall()
        return {(r["s"] or "waiting"): r["n"] for r in rows}

    def incident_inputs(self, since: float, until: float, limit: int = 250) -> list[dict]:
        """Clips looked at by the Claude pass in [since, until] that belong to no incident yet, oldest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, started_at, duration, system, grp, channel, transcript, ai_text, ai_category, "
                "ai_location, ai_severity FROM transmissions WHERE ai_status='done' AND ai_flag='' "
                "AND incident_id IS NULL AND started_at>=? AND started_at<=? ORDER BY started_at ASC LIMIT ?",
                (since, until, limit)).fetchall()
        return [dict(r) for r in rows]

    def incidents_open(self, since: float, until: float) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT i.*, (SELECT COUNT(*) FROM transmissions t WHERE t.incident_id=i.id) AS clips "
                "FROM incidents i WHERE i.status='open' AND i.updated_at>=? AND i.started_at<=? "
                "ORDER BY i.started_at", (since, until)).fetchall()
        return [dict(r) for r in rows]

    def incident_save(self, inc_id: Optional[int], fields: dict[str, Any], clip_ids: list[int]) -> Optional[int]:
        """Create (inc_id None) or update an incident and attach clips to it. Returns its id, or None when
        an update names an incident that does not exist or a new one has no real clip."""
        now = time.time()
        allowed = ("title", "category", "location", "severity", "summary", "status", "model")
        f = {k: fields[k] for k in allowed if k in fields}
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                ids = [r[0] for r in self._conn.execute(
                    f"SELECT id FROM transmissions WHERE id IN ({','.join('?' * len(clip_ids))})", clip_ids)] if clip_ids else []
                if inc_id is None:
                    if not ids:
                        self._conn.execute("ROLLBACK")
                        return None
                    cur = self._conn.execute(
                        "INSERT INTO incidents (started_at, updated_at, created_at) VALUES (?, ?, ?)", (now, now, now))
                    inc_id = int(cur.lastrowid)
                else:
                    kept = self._conn.execute("SELECT edited FROM incidents WHERE id=?", (inc_id,)).fetchone()
                    if not kept:
                        self._conn.execute("ROLLBACK")
                        return None
                    for k in filter(None, (kept[0] or "").split(",")):      # corrected by hand: leave alone
                        f.pop(k, None)
                if ids:
                    self._conn.execute(
                        f"UPDATE transmissions SET incident_id=? WHERE id IN ({','.join('?' * len(ids))})", [inc_id, *ids])
                span = self._conn.execute(
                    "SELECT MIN(started_at), MAX(started_at + COALESCE(duration,0)) FROM transmissions WHERE incident_id=?",
                    (inc_id,)).fetchone()
                if span and span[0] is not None:
                    f["started_at"], f["updated_at"] = span[0], span[1]
                if f:
                    self._conn.execute(f"UPDATE incidents SET {', '.join(k + '=?' for k in f)} WHERE id=?",
                                       [*f.values(), inc_id])
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return inc_id

    def incidents_close_stale(self, before: float) -> int:
        with self._lock:
            return self._conn.execute(
                "UPDATE incidents SET status='closed' WHERE status='open' AND updated_at<?", (before,)).rowcount

    def ai_waiting_between(self, since: float, until: float) -> int:
        """Transcribed clips in the range that the Claude pass has not looked at yet."""
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) FROM transmissions WHERE (ai_status IS NULL OR ai_status='') AND transcript<>'' "
                "AND transcript_status='done' AND started_at>=? AND started_at<?", (since, until)).fetchone()[0]

    # ---- alert subscribers (push.py)
    def setting_get(self, key: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def setting_put(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute("INSERT INTO settings(key, value) VALUES(?, ?) "
                               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def push_sub_put(self, sub: dict, prefs: dict) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT INTO push_subs(endpoint, p256dh, auth, prefs, created_at, updated_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(endpoint) DO UPDATE SET p256dh=excluded.p256dh, auth=excluded.auth, "
                "prefs=excluded.prefs, updated_at=excluded.updated_at, fails=0",
                (sub["endpoint"], sub["p256dh"], sub["auth"], json.dumps(prefs), now, now))

    def push_sub_delete(self, endpoint: str) -> bool:
        with self._lock:
            return self._conn.execute("DELETE FROM push_subs WHERE endpoint=?", (endpoint,)).rowcount > 0

    @staticmethod
    def _push_row(r) -> dict:
        d = dict(r)
        try:
            d["prefs"] = json.loads(d.get("prefs") or "{}")
        except ValueError:
            d["prefs"] = {}
        return d

    def push_sub_get(self, endpoint: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM push_subs WHERE endpoint=?", (endpoint,)).fetchone()
        return self._push_row(row) if row else None

    def push_subs_all(self) -> list[dict]:
        with self._lock:
            return [self._push_row(r) for r in self._conn.execute("SELECT * FROM push_subs")]

    def push_sub_result(self, endpoint: str, ok: bool) -> None:
        """Note a delivery; a subscription that has failed ten times running is dropped."""
        with self._lock:
            if ok:
                self._conn.execute("UPDATE push_subs SET last_ok=?, fails=0 WHERE endpoint=?", (time.time(), endpoint))
            else:
                self._conn.execute("UPDATE push_subs SET fails=fails+1 WHERE endpoint=?", (endpoint,))
                self._conn.execute("DELETE FROM push_subs WHERE endpoint=? AND fails>=10", (endpoint,))

    def push_count(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM push_subs").fetchone()[0]

    def push_prefs_summary(self) -> list[dict]:
        """Subscribers' choices without their subscriptions, for the admin page."""
        with self._lock:
            return [{"prefs": self._push_row(r)["prefs"], "created_at": r["created_at"], "last_ok": r["last_ok"]}
                    for r in self._conn.execute("SELECT prefs, created_at, last_ok FROM push_subs "
                                                "ORDER BY created_at DESC")]

    def incidents_to_push(self, since: float, created_before: float, min_severity: int, min_clips: int) -> list[dict]:
        """Recent incidents not yet announced that are serious enough: major ones at once, significant ones
        when a second transmission has confirmed them. One announced as significant comes back once if it
        becomes major (`push_sev` is the level it was announced at)."""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM (SELECT {self._INC_PUBLIC}, (SELECT COUNT(*) FROM transmissions t "
                "WHERE t.incident_id=incidents.id) AS clips, push_sev FROM incidents "
                "WHERE COALESCE(hidden,0)=0 AND (push_at IS NULL OR (severity>=3 AND COALESCE(push_sev, severity)<3)) AND severity>=? "
                "AND started_at>=? AND created_at<=?) WHERE severity>=3 OR clips>=? ORDER BY started_at",
                (min_severity, since, created_before, min_clips)).fetchall()
        return [dict(r) for r in rows]

    def incidents_to_post(self, since: float, created_before: float, min_severity: int, min_clips: int) -> list[dict]:
        """Recent incidents not yet considered for the Facebook Page: major ones at once, significant ones
        when a second transmission has confirmed them."""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM (SELECT {self._INC_PUBLIC}, (SELECT COUNT(*) FROM transmissions t "
                "WHERE t.incident_id=incidents.id) AS clips FROM incidents WHERE COALESCE(hidden,0)=0 AND "
                "fb_at IS NULL AND severity>=? AND started_at>=? AND created_at<=? AND title<>'') "
                "WHERE severity>=3 OR clips>=? ORDER BY started_at", (min_severity, since, created_before, min_clips)).fetchall()
        return [dict(r) for r in rows]

    def incident_set_posted(self, inc_id: int, at: float, post_id: str) -> bool:
        """True the first time only, so one incident is posted once."""
        with self._lock:
            return self._conn.execute("UPDATE incidents SET fb_at=?, fb_post_id=? WHERE id=? AND fb_at IS NULL",
                                      (at, post_id, inc_id)).rowcount > 0

    def incident_set_post_id(self, inc_id: int, post_id: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE incidents SET fb_post_id=? WHERE id=?", (post_id, inc_id))

    def incident_post_id(self, inc_id: int) -> str:
        with self._lock:
            r = self._conn.execute("SELECT fb_post_id FROM incidents WHERE id=?", (inc_id,)).fetchone()
        return (r[0] or "") if r else ""

    def incident_set_pushed(self, inc_id: int, at: float, severity: int) -> bool:
        """True the first time at each level only, so one incident is announced once (twice if it turns major)."""
        with self._lock:
            return self._conn.execute(
                "UPDATE incidents SET push_at=?, push_sev=? WHERE id=? AND (push_at IS NULL OR "
                "COALESCE(push_sev, severity)<?)", (at, severity, inc_id, severity)).rowcount > 0

    def incident_mark_alerted(self, inc_id: int) -> bool:
        """True the first time only, so one incident raises one alert."""
        with self._lock:
            return self._conn.execute(
                "UPDATE incidents SET alerted=1 WHERE id=? AND alerted=0", (inc_id,)).rowcount > 0

    _INC_PUBLIC = ("id, started_at, updated_at, title, category, location, severity, summary, status, "
                   "lat, lon, geo_precision")

    def incidents_map(self, since: float, until: float, limit: int = 1500) -> list[dict]:
        """Incidents in a time range for the map page, newest first, with a clip count instead of the clips."""
        rows = self._ro().execute(
            f"SELECT {self._INC_PUBLIC}, (SELECT COUNT(*) FROM transmissions t WHERE t.incident_id=incidents.id) "
            "AS clips FROM incidents WHERE COALESCE(hidden,0)=0 AND started_at>=? AND started_at<? ORDER BY started_at DESC LIMIT ?",
            (since, until, limit)).fetchall()
        return [dict(r) for r in rows]

    def incident_sitemap(self, limit: int = 45000) -> list[dict]:
        """Every incident worth listing for search engines (it has a title), newest first."""
        return [dict(r) for r in self._ro().execute(
            "SELECT id, started_at, updated_at FROM incidents WHERE COALESCE(hidden,0)=0 AND title<>'' ORDER BY started_at DESC LIMIT ?",
            (limit,))]

    def incident_public(self, inc_id: int, owner: bool = False) -> Optional[dict]:
        """One incident with its recorded calls in full, for the incident's own page. A hidden one is only
        returned to the site owner, who also gets the hand-edit details."""
        conn = self._ro()
        r = conn.execute(f"SELECT {self._INC_PUBLIC}, hidden, edited, pin_locked FROM incidents WHERE id=?",
                         (inc_id,)).fetchone()
        if not r or (r["hidden"] and not owner):
            return None
        out = dict(r)
        if not owner:
            for k in ("hidden", "edited", "pin_locked"):
                out.pop(k, None)
        out["clips"] = []
        for c in conn.execute(f"SELECT {_PUB}, t.hidden FROM transmissions t WHERE t.incident_id=? "
                              "ORDER BY t.started_at LIMIT 400", (inc_id,)):
            if c["hidden"] and not owner:
                continue
            tx = public_tx(c)
            if owner:
                tx["hidden"] = bool(c["hidden"])
            out["clips"].append(tx)
        return out

    def incidents_needing_geo(self, limit: int = 12) -> list[dict]:
        """Incidents whose location text has not been looked up yet (or has changed since it was)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, location FROM incidents WHERE COALESCE(geo_for, char(0)) <> location "
                "ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def incident_set_geo(self, inc_id: int, location: str, hit: Optional[dict]) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE incidents SET lat=CASE WHEN pin_locked=1 THEN lat ELSE ? END, "
                "lon=CASE WHEN pin_locked=1 THEN lon ELSE ? END, "
                "geo_precision=CASE WHEN pin_locked=1 THEN geo_precision ELSE ? END, "
                "geo_how=CASE WHEN pin_locked=1 THEN geo_how ELSE ? END, geo_for=? WHERE id=?",
                (hit["lat"] if hit else None, hit["lon"] if hit else None, hit["precision"] if hit else "",
                 hit["how"] if hit else "", location, inc_id))

    # ---------- the site owner's corrections, and problems reported by visitors ----------
    _EDITABLE = ("title", "summary", "location", "category", "severity")

    def incident_edit(self, inc_id: int, fields: dict[str, Any]) -> bool:
        """Apply the owner's corrections. Text fields changed here are remembered in `edited` so the AI pass
        stops rewriting them; `unlock` hands them back. `pin` is (lat, lon), or None to remove the pin."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM incidents WHERE id=?", (inc_id,)).fetchone()
            if not row:
                return False
            sets: dict[str, Any] = {}
            edited = set(filter(None, (row["edited"] or "").split(",")))
            for k in self._EDITABLE:
                if k in fields and fields[k] != row[k]:
                    sets[k] = fields[k]
                    edited.add(k)
            if fields.get("unlock"):
                edited.clear()
                sets["pin_locked"] = 0
                sets["geo_for"] = None              # let the map lookup place it again
            if "hidden" in fields:
                sets["hidden"] = 1 if fields["hidden"] else 0
            if "pin" in fields:
                pin = fields["pin"]
                sets.update(lat=pin[0] if pin else None, lon=pin[1] if pin else None,
                            geo_precision="exact" if pin else "", geo_how="placed by hand" if pin else "",
                            pin_locked=1, geo_for=sets.get("location", row["location"]))
            sets["edited"] = ",".join(sorted(edited))
            self._conn.execute(f"UPDATE incidents SET {', '.join(k + '=?' for k in sets)} WHERE id=?",
                               [*sets.values(), inc_id])
        return True

    def incidents_hidden(self, limit: int = 200) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT id, started_at, title FROM incidents WHERE hidden=1 ORDER BY started_at DESC LIMIT ?", (limit,))]

    def incidents_active(self, since: float, min_severity: int = 2, limit: int = 3) -> list[dict]:
        """Incidents still going on (open, with traffic since `since`), most serious first."""
        return [dict(r) for r in self._ro().execute(
            "SELECT id, started_at, updated_at, title, category, location, severity FROM incidents "
            "WHERE COALESCE(hidden,0)=0 AND status='open' AND updated_at>=? AND severity>=? AND title<>'' "
            "ORDER BY severity DESC, updated_at DESC LIMIT ?", (since, min_severity, limit))]

    def report_add(self, ip_hash: str, kind: str, ref_id: int, reason: str, message: str, contact: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO reports (at, ip_hash, kind, ref_id, reason, message, contact) VALUES (?,?,?,?,?,?,?)",
                (time.time(), ip_hash, kind, ref_id, reason[:60], message[:2000], contact[:200]))
            return int(cur.lastrowid)

    def reports_list(self, limit: int = 200) -> list[dict]:
        """Reports, the ones not yet dealt with first, each with the title of what it is about."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT r.*, CASE r.kind WHEN 'incident' THEN (SELECT title FROM incidents i WHERE i.id=r.ref_id) "
                "ELSE (SELECT channel FROM transmissions t WHERE t.id=r.ref_id) END AS about, "
                "CASE r.kind WHEN 'incident' THEN (SELECT hidden FROM incidents i WHERE i.id=r.ref_id) ELSE 0 END AS hidden "
                "FROM reports r ORDER BY (r.status='new') DESC, r.at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def reports_new(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM reports WHERE status='new'").fetchone()[0]

    def report_set(self, report_id: int, status: str) -> bool:
        with self._lock:
            return self._conn.execute("UPDATE reports SET status=? WHERE id=?", (status, report_id)).rowcount > 0

    def geo_reset(self) -> int:
        """Forget every incident's map position so they are all looked up again."""
        with self._lock:
            return self._conn.execute("UPDATE incidents SET geo_for=NULL").rowcount

    def geo_counts(self) -> dict[str, int]:
        with self._lock:
            r = self._conn.execute(
                "SELECT COUNT(*), SUM(lat IS NOT NULL), SUM(geo_for IS NULL), "
                "SUM(location<>'' AND geo_for IS NOT NULL AND lat IS NULL) FROM incidents").fetchone()
        return {"incidents": r[0] or 0, "placed": r[1] or 0, "waiting": r[2] or 0, "not_found": r[3] or 0}

    def geo_cache_get(self, q: str) -> Optional[str]:
        with self._lock:
            r = self._conn.execute("SELECT result FROM geocode_cache WHERE q=?", (q,)).fetchone()
        return r[0] if r else None

    def geo_cache_put(self, q: str, result: str) -> None:
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO geocode_cache (q, result, at) VALUES (?,?,?)",
                               (q, result, time.time()))

    def ask_log_add(self, ip_hash: str, question: str, answer: str, ok: bool) -> None:
        with self._lock:
            self._conn.execute("INSERT INTO ask_log (at, ip_hash, question, answer, ok) VALUES (?,?,?,?,?)",
                               (time.time(), ip_hash, question[:400], answer[:4000], int(ok)))
            self._conn.execute("DELETE FROM ask_log WHERE id <= (SELECT MAX(id) FROM ask_log) - 2000")

    def ask_log_recent(self, limit: int = 40) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT at, ip_hash, question, answer, ok FROM ask_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def incidents_between(self, since: float, until: float, limit: int = 300) -> list[dict]:
        conn = self._ro()
        rows = conn.execute(
            f"SELECT {self._INC_PUBLIC} FROM incidents WHERE COALESCE(hidden,0)=0 AND started_at>=? AND started_at<? "
            "ORDER BY started_at DESC LIMIT ?", (since, until, limit)).fetchall()
        out = [dict(r) for r in rows]
        if out:
            marks = ",".join("?" * len(out))
            clips: dict[int, list[dict]] = {}
            for c in conn.execute(
                    f"SELECT id, incident_id, started_at, channel FROM transmissions WHERE COALESCE(hidden,0)=0 AND incident_id IN ({marks}) "
                    "ORDER BY started_at", [i["id"] for i in out]):
                clips.setdefault(c["incident_id"], []).append({"id": c["id"], "started_at": c["started_at"],
                                                               "channel": c["channel"]})
            for i in out:
                i["clips"] = clips.get(i["id"], [])
        return out

    def summary_get(self, day: str) -> Optional[dict]:
        r = self._ro().execute("SELECT day, text, created_at, final, incidents FROM daily_summaries WHERE day=?",
                               (day,)).fetchone()
        return dict(r) if r else None

    def summary_put(self, day: str, text: str, final: bool, incidents: int, model: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO daily_summaries (day, text, created_at, final, incidents, model) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(day) DO UPDATE SET text=excluded.text, created_at=excluded.created_at, "
                "final=excluded.final, incidents=excluded.incidents, model=excluded.model",
                (day, text, time.time(), int(final), incidents, model))

    def summary_days(self, limit: int = 60) -> list[str]:
        return [r[0] for r in self._ro().execute(
            "SELECT day FROM daily_summaries WHERE text<>'' ORDER BY day DESC LIMIT ?", (limit,))]

    def incidents_needing_custody(self, quiet_before: float, limit: int = 20) -> list[dict]:
        """Incidents not yet checked for an arrest (or changed since), once their traffic has gone quiet.
        Each comes with the text of its transmissions."""
        with self._lock:
            rows = [dict(r) for r in self._conn.execute(
                "SELECT id, started_at, updated_at, title, category, summary FROM incidents "
                "WHERE COALESCE(custody_for, -1) <> updated_at AND updated_at < ? "
                "ORDER BY started_at DESC LIMIT ?", (quiet_before, limit))]
            for i in rows:
                i["text"] = " / ".join(
                    (r[0] or "").strip() for r in self._conn.execute(
                        "SELECT COALESCE(NULLIF(ai_text, ''), transcript) FROM transmissions WHERE incident_id=? "
                        "ORDER BY started_at", (i["id"],)) if (r[0] or "").strip())
        return rows

    def incident_set_custody(self, inc_id: int, updated_at: float, custody: bool, note: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE incidents SET custody=?, custody_note=?, custody_for=? WHERE id=?",
                               (int(custody), note, updated_at, inc_id))

    def arrests_between(self, since: float, until: float, limit: int = 500) -> list[dict]:
        rows = self._ro().execute(
            f"SELECT {self._INC_PUBLIC}, custody_note FROM incidents WHERE COALESCE(hidden,0)=0 AND custody=1 AND started_at>=? "
            "AND started_at<? ORDER BY started_at DESC LIMIT ?", (since, until, limit)).fetchall()
        return [dict(r) for r in rows]

    # weekly and monthly summaries: kind is 'week' or 'month', start the first day of the period (YYYY-MM-DD)
    def period_get(self, kind: str, start: str) -> Optional[dict]:
        r = self._ro().execute(
            "SELECT kind, start, text, created_at, final, incidents FROM period_summaries WHERE kind=? AND start=?",
            (kind, start)).fetchone()
        return dict(r) if r else None

    def period_put(self, kind: str, start: str, text: str, final: bool, incidents: int, model: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO period_summaries (kind, start, text, created_at, final, incidents, model) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(kind, start) DO UPDATE SET text=excluded.text, "
                "created_at=excluded.created_at, final=excluded.final, incidents=excluded.incidents, "
                "model=excluded.model", (kind, start, text, time.time(), int(final), incidents, model))

    def period_mark_stale(self, kind: str, start: str) -> None:
        """Have this period's summary written again (one of its days was rebuilt)."""
        with self._lock:
            self._conn.execute("UPDATE period_summaries SET final=0, created_at=0 WHERE kind=? AND start=?",
                               (kind, start))

    def period_starts(self, kind: str, limit: int = 60) -> list[str]:
        return [r[0] for r in self._ro().execute(
            "SELECT start FROM period_summaries WHERE kind=? AND text<>'' ORDER BY start DESC LIMIT ?", (kind, limit))]

    def summaries_between(self, first_day: str, last_day: str) -> list[dict]:
        """Daily summaries for the days first_day..last_day inclusive, oldest first."""
        rows = self._ro().execute(
            "SELECT day, text, incidents FROM daily_summaries WHERE day>=? AND day<=? AND text<>'' ORDER BY day",
            (first_day, last_day)).fetchall()
        return [dict(r) for r in rows]

    def period_stats(self, since: float, until: float) -> dict:
        """Counts for a stretch of time: transmissions, incidents, and incidents by type."""
        conn = self._ro()
        tx = conn.execute("SELECT COUNT(*) FROM transmissions WHERE started_at>=? AND started_at<?",
                          (since, until)).fetchone()[0]
        cats = conn.execute(
            "SELECT category, COUNT(*) AS n FROM incidents WHERE COALESCE(hidden,0)=0 AND started_at>=? AND started_at<? "
            "GROUP BY category ORDER BY n DESC", (since, until)).fetchall()
        return {"transmissions": tx or 0, "incidents": sum(r["n"] for r in cats),
                "by_category": [{"category": r["category"], "n": r["n"]} for r in cats]}

    def first_tx_time(self) -> Optional[float]:
        return self._ro().execute("SELECT MIN(started_at) FROM transmissions").fetchone()[0]

    def channel_counts(self, since: float, until: float) -> list[dict]:
        rows = self._ro().execute(
            "SELECT system, channel, COUNT(*) AS n, ROUND(SUM(duration)) AS secs FROM transmissions "
            "WHERE started_at>=? AND started_at<? GROUP BY system, channel ORDER BY n DESC LIMIT 40",
            (since, until)).fetchall()
        return [dict(r) for r in rows]

    def ai_search(self, q: str, since: float, until: float, channel: str, limit: int) -> list[dict]:
        """Read-only clip search for ask-the-archive: FTS over the transcript, or a plain time/channel listing."""
        where, params = ["t.started_at>=?", "t.started_at<?", "t.transcript<>''", "COALESCE(t.hidden,0)=0"], [since, until]
        if channel:
            where.append("(t.channel LIKE ? OR t.grp LIKE ? OR t.system LIKE ?)")
            params += [f"%{channel}%"] * 3
        cols = ("t.id, t.started_at, t.duration, t.system, t.channel, t.transcript, t.ai_text, t.ai_category, "
                "t.ai_location, t.incident_id")
        conn = self._ro()
        try:
            if q.strip():
                rows = conn.execute(
                    f"SELECT {cols} FROM transmissions t JOIN tx_fts f ON f.rowid=t.id WHERE tx_fts MATCH ? AND "
                    + " AND ".join(where) + " ORDER BY t.started_at DESC LIMIT ?",
                    [_fts_query(q[:200]), *params, limit]).fetchall()
            else:
                rows = conn.execute(f"SELECT {cols} FROM transmissions t WHERE " + " AND ".join(where)
                                    + " ORDER BY t.started_at DESC LIMIT ?", [*params, limit]).fetchall()
        except sqlite3.OperationalError:
            return []
        return [dict(r) for r in rows]

    def usage_add(self, feature: str, model: str, inp: int, out: int, cache_read: int, cache_write: int,
                  cost: float) -> None:
        day = datetime.now().strftime("%Y-%m-%d")
        with self._lock:
            self._conn.execute(
                "INSERT INTO ai_usage (day, feature, model, calls, input_tokens, output_tokens, cache_read, "
                "cache_write, cost_usd) VALUES (?,?,?,1,?,?,?,?,?) ON CONFLICT(day, feature, model) DO UPDATE SET "
                "calls=calls+1, input_tokens=input_tokens+excluded.input_tokens, "
                "output_tokens=output_tokens+excluded.output_tokens, cache_read=cache_read+excluded.cache_read, "
                "cache_write=cache_write+excluded.cache_write, cost_usd=cost_usd+excluded.cost_usd",
                (day, feature, model, inp, out, cache_read, cache_write, cost))

    def usage_today(self, feature: str = "") -> float:
        """Estimated spend so far today, for everything or for one feature."""
        day = datetime.now().strftime("%Y-%m-%d")
        with self._lock:
            return float(self._conn.execute(
                "SELECT COALESCE(SUM(cost_usd),0) FROM ai_usage WHERE day=? AND (?='' OR feature=?)",
                (day, feature, feature)).fetchone()[0])

    def usage_report(self, days: int = 30) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT day, feature, model, calls, input_tokens, output_tokens, cache_read, cache_write, "
                "ROUND(cost_usd, 4) AS cost_usd FROM ai_usage WHERE day >= date('now', 'localtime', ?) "
                "ORDER BY day DESC, cost_usd DESC", (f"-{max(0, days - 1)} days",)).fetchall()
        return [dict(r) for r in rows]

    # ---------- visitor tracking (private / admin only) ----------
    def record_visit(self, ip_hash: str, path: str = "", user_agent: str = "",
                     client_ip: str = "", ts: Optional[float] = None) -> None:
        """Count one page view, aggregated per day per visitor IP (raw IP kept for admin geolocation)."""
        ts = ts if ts is not None else time.time()
        day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        with self._lock:
            self._conn.execute(
                "INSERT INTO visits (day, ip_hash, hits, first_ts, last_ts, last_path, user_agent, client_ip) "
                "VALUES (?, ?, 1, ?, ?, ?, ?, ?) "
                "ON CONFLICT(day, ip_hash) DO UPDATE SET "
                "  hits = hits + 1, last_ts = excluded.last_ts, last_path = excluded.last_path, "
                "  user_agent = excluded.user_agent, "
                "  client_ip = CASE WHEN excluded.client_ip <> '' THEN excluded.client_ip ELSE client_ip END",
                (day, ip_hash, ts, ts, path[:200], user_agent[:200], client_ip[:45]))

    def visit_stats(self, days: int = 14) -> dict[str, Any]:
        today = datetime.now().strftime("%Y-%m-%d")
        with self._lock:
            tot = self._conn.execute(
                "SELECT COALESCE(SUM(hits), 0), COUNT(DISTINCT ip_hash) FROM visits").fetchone()
            td = self._conn.execute(
                "SELECT COALESCE(SUM(hits), 0), COUNT(*) FROM visits WHERE day = ?", (today,)).fetchone()
            since = self._conn.execute(
                "SELECT COALESCE(SUM(hits), 0), COUNT(DISTINCT ip_hash) FROM visits "
                "WHERE day >= date('now', 'localtime', ?)", (f"-{max(0, days - 1)} days",)).fetchone()
            daily = self._conn.execute(
                "SELECT day, SUM(hits) AS hits, COUNT(*) AS visitors FROM visits "
                "WHERE day >= date('now', 'localtime', ?) GROUP BY day ORDER BY day",
                (f"-{max(0, days - 1)} days",)).fetchall()
            first = self._conn.execute("SELECT MIN(day) FROM visits").fetchone()[0]
        return {
            "total_hits": int(tot[0]), "unique_total": int(tot[1]),
            "today_hits": int(td[0]), "today_visitors": int(td[1]),
            "window_days": days, "window_hits": int(since[0]), "window_visitors": int(since[1]),
            "daily": [dict(r) for r in daily], "since": first,
        }

    # ---------- bot log (private / admin only) ----------
    def log_bot(self, ip_hash: str, label: str, category: str, blocked: bool,
                path: str = "", user_agent: str = "", ts: Optional[float] = None) -> None:
        ts = ts if ts is not None else time.time()
        day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        with self._lock:
            self._conn.execute(
                "INSERT INTO bot_log (ts, day, ip_hash, label, category, blocked, path, user_agent) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ts, day, ip_hash, label[:80], category[:16], 1 if blocked else 0, path[:200], user_agent[:300]))
            # keep the log bounded: trim to the most recent 20k rows
            self._conn.execute(
                "DELETE FROM bot_log WHERE id < (SELECT MAX(id) - 20000 FROM bot_log)")

    # ---------- listener sessions + per-visitor rollup ----------
    def record_session(self, ip_hash: str, connected_at: float, ended_at: float,
                       duration_s: float, audio_s: float, path: str = "", user_agent: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO listener_sessions (ip_hash, connected_at, ended_at, duration_s, audio_s, path, user_agent) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ip_hash, connected_at, ended_at, duration_s, audio_s, path[:200], user_agent[:300]))

    def visitor_list(self, limit: int = 200) -> list[dict]:
        """One row per (hashed) visitor: page views, days seen, first/last seen, time on site, listen time."""
        with self._lock:
            vis = self._conn.execute(
                "SELECT ip_hash, SUM(hits) AS hits, COUNT(DISTINCT day) AS days, "
                "MIN(first_ts) AS first_ts, MAX(last_ts) AS last_ts FROM visits GROUP BY ip_hash").fetchall()
            sess = self._conn.execute(
                "SELECT ip_hash, COUNT(*) AS sessions, COALESCE(SUM(duration_s),0) AS connect_s, "
                "COALESCE(SUM(audio_s),0) AS listen_s, MAX(ended_at) AS last_session "
                "FROM listener_sessions GROUP BY ip_hash").fetchall()
            # SQLite: bare columns take their value from the row holding MAX(last_ts) → latest UA / IP per visitor
            ua = self._conn.execute(
                "SELECT ip_hash, user_agent, MAX(last_ts) FROM visits WHERE user_agent <> '' "
                "GROUP BY ip_hash").fetchall()
            ips = self._conn.execute(
                "SELECT ip_hash, client_ip, MAX(last_ts) FROM visits WHERE client_ip <> '' "
                "GROUP BY ip_hash").fetchall()
            geo = {r["ip"]: r for r in self._conn.execute(
                "SELECT ip, country, country_code, region, city, lat, lon, isp FROM geo_ip").fetchall()}
        by: dict[str, dict] = {}
        for r in vis:
            by[r["ip_hash"]] = {"id": r["ip_hash"], "hits": int(r["hits"] or 0), "days": int(r["days"] or 0),
                                "first_ts": r["first_ts"], "last_ts": r["last_ts"], "sessions": 0,
                                "connect_s": 0.0, "listen_s": 0.0, "user_agent": "", "ip": "", "location": ""}
        for r in sess:
            d = by.setdefault(r["ip_hash"], {"id": r["ip_hash"], "hits": 0, "days": 0, "first_ts": None,
                                             "last_ts": None, "sessions": 0, "connect_s": 0.0,
                                             "listen_s": 0.0, "user_agent": "", "ip": "", "location": ""})
            d["sessions"] = int(r["sessions"] or 0)
            d["connect_s"] = round(r["connect_s"] or 0.0, 1)
            d["listen_s"] = round(r["listen_s"] or 0.0, 1)
            if r["last_session"] and (d["last_ts"] is None or r["last_session"] > d["last_ts"]):
                d["last_ts"] = r["last_session"]
        for r in ua:
            if r["ip_hash"] in by:
                by[r["ip_hash"]]["user_agent"] = r["user_agent"]
        for r in ips:
            if r["ip_hash"] in by:
                ip = r["client_ip"]
                by[r["ip_hash"]]["ip"] = ip
                g = geo.get(ip)
                if g:
                    by[r["ip_hash"]]["location"] = ", ".join(x for x in (g["city"], g["region"], g["country"]) if x)
        out = sorted(by.values(), key=lambda x: (x["last_ts"] or 0), reverse=True)
        return out[:limit]

    def visitor_detail(self, ip_hash: str) -> dict:
        with self._lock:
            daily = self._conn.execute(
                "SELECT day, hits FROM visits WHERE ip_hash = ? ORDER BY day", (ip_hash,)).fetchall()
            agg = self._conn.execute(
                "SELECT COALESCE(SUM(hits),0) AS hits, COUNT(DISTINCT day) AS days, "
                "MIN(first_ts) AS first_ts, MAX(last_ts) AS last_ts FROM visits WHERE ip_hash = ?",
                (ip_hash,)).fetchone()
            sagg = self._conn.execute(
                "SELECT COUNT(*) AS sessions, COALESCE(SUM(duration_s),0) AS connect_s, "
                "COALESCE(SUM(audio_s),0) AS listen_s FROM listener_sessions WHERE ip_hash = ?",
                (ip_hash,)).fetchone()
            sessions = self._conn.execute(
                "SELECT connected_at, duration_s, audio_s, path, user_agent FROM listener_sessions "
                "WHERE ip_hash = ? ORDER BY connected_at DESC LIMIT 50", (ip_hash,)).fetchall()
            agents = self._conn.execute(
                "SELECT DISTINCT user_agent FROM listener_sessions WHERE ip_hash = ? AND user_agent <> '' LIMIT 10",
                (ip_hash,)).fetchall()
            iprow = self._conn.execute(
                "SELECT client_ip, MAX(last_ts) FROM visits WHERE ip_hash = ? AND client_ip <> ''",
                (ip_hash,)).fetchone()
            ip = iprow[0] if iprow and iprow[0] else ""
            geo = None
            if ip:
                geo = self._conn.execute(
                    "SELECT country, country_code, region, city, lat, lon, isp, org FROM geo_ip WHERE ip = ?",
                    (ip,)).fetchone()
        return {
            "id": ip_hash,
            "hits": int(agg["hits"] or 0), "days": int(agg["days"] or 0),
            "first_ts": agg["first_ts"], "last_ts": agg["last_ts"],
            "sessions": int(sagg["sessions"] or 0),
            "connect_s": round(sagg["connect_s"] or 0.0, 1), "listen_s": round(sagg["listen_s"] or 0.0, 1),
            "daily": [dict(r) for r in daily],
            "session_list": [dict(r) for r in sessions],
            "user_agents": [r["user_agent"] for r in agents],
            "ip": ip,
            "geo": (dict(geo) if geo else None),
        }

    # ---------- IP geolocation (admin only) ----------
    def ips_needing_geo(self, limit: int = 100) -> list[str]:
        """Distinct raw visitor IPs that have never been geolocated."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT v.client_ip FROM visits v "
                "LEFT JOIN geo_ip g ON g.ip = v.client_ip "
                "WHERE v.client_ip <> '' AND g.ip IS NULL LIMIT ?", (limit,)).fetchall()
        return [r[0] for r in rows]

    def geo_put(self, records: list[dict]) -> None:
        """Cache geolocation results. Each record: ip, status, country, country_code, region, city, lat, lon, isp, org."""
        ts = time.time()
        with self._lock:
            for g in records:
                self._conn.execute(
                    "INSERT INTO geo_ip (ip, status, country, country_code, region, city, lat, lon, isp, org, fetched_ts) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(ip) DO UPDATE SET status=excluded.status, country=excluded.country, "
                    "  country_code=excluded.country_code, region=excluded.region, city=excluded.city, "
                    "  lat=excluded.lat, lon=excluded.lon, isp=excluded.isp, org=excluded.org, "
                    "  fetched_ts=excluded.fetched_ts",
                    (g.get("ip", ""), g.get("status", ""), g.get("country", ""), g.get("country_code", ""),
                     g.get("region", ""), g.get("city", ""), g.get("lat"), g.get("lon"),
                     g.get("isp", ""), g.get("org", ""), ts))

    def locations(self) -> list[dict]:
        """One row per raw visitor IP with its geolocation and visit/listen totals, for the map + table."""
        with self._lock:
            vis = self._conn.execute(
                "SELECT client_ip AS ip, MAX(ip_hash) AS ip_hash, SUM(hits) AS hits, "
                "COUNT(DISTINCT day) AS days, MIN(first_ts) AS first_ts, MAX(last_ts) AS last_ts "
                "FROM visits WHERE client_ip <> '' GROUP BY client_ip").fetchall()
            geo = {r["ip"]: r for r in self._conn.execute("SELECT * FROM geo_ip").fetchall()}
            # listen totals are keyed by ip_hash; map each ip_hash to its raw IP
            hash2ip = {r["ip_hash"]: r["ip"] for r in self._conn.execute(
                "SELECT client_ip AS ip, ip_hash, MAX(last_ts) FROM visits "
                "WHERE client_ip <> '' GROUP BY ip_hash").fetchall()}
            listen: dict[str, float] = {}
            for r in self._conn.execute(
                    "SELECT ip_hash, COALESCE(SUM(audio_s),0) AS s FROM listener_sessions GROUP BY ip_hash").fetchall():
                ip = hash2ip.get(r["ip_hash"])
                if ip:
                    listen[ip] = listen.get(ip, 0.0) + (r["s"] or 0.0)
        out = []
        for r in vis:
            ip = r["ip"]
            g = geo.get(ip)
            row = {
                "ip": ip, "ip_hash": r["ip_hash"], "hits": int(r["hits"] or 0), "days": int(r["days"] or 0),
                "first_ts": r["first_ts"], "last_ts": r["last_ts"], "listen_s": round(listen.get(ip, 0.0), 1),
                "status": (g["status"] if g else "pending"),
                "city": (g["city"] if g else ""), "region": (g["region"] if g else ""),
                "country": (g["country"] if g else ""), "country_code": (g["country_code"] if g else ""),
                "lat": (g["lat"] if g else None), "lon": (g["lon"] if g else None),
                "isp": (g["isp"] if g else ""),
            }
            out.append(row)
        out.sort(key=lambda x: (x["last_ts"] or 0), reverse=True)
        return out

    def bot_stats(self, days: int = 14, recent: int = 25) -> dict[str, Any]:
        today = datetime.now().strftime("%Y-%m-%d")
        with self._lock:
            tot = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(blocked), 0) FROM bot_log").fetchone()
            td = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(blocked), 0) FROM bot_log WHERE day = ?", (today,)).fetchone()
            top = self._conn.execute(
                "SELECT label, category, COUNT(*) AS hits, COALESCE(SUM(blocked), 0) AS blocked "
                "FROM bot_log WHERE day >= date('now', 'localtime', ?) "
                "GROUP BY label ORDER BY hits DESC LIMIT 15", (f"-{max(0, days - 1)} days",)).fetchall()
            rows = self._conn.execute(
                "SELECT ts, label, category, blocked, path, user_agent FROM bot_log "
                "ORDER BY ts DESC LIMIT ?", (recent,)).fetchall()
        return {
            "total_seen": int(tot[0]), "total_blocked": int(tot[1]),
            "today_seen": int(td[0]), "today_blocked": int(td[1]),
            "top": [dict(r) for r in top], "recent": [dict(r) for r in rows],
        }


def _confidence(segments: list[dict]) -> Optional[float]:
    """Mean Whisper avg-logprob over speech segments (higher = better); None if only tones/empty."""
    lps = [s["logprob"] for s in segments if isinstance(s, dict) and "logprob" in s]
    return round(sum(lps) / len(lps), 4) if lps else None


def _fts_query(q: str) -> str:
    """Turn user text into a safe FTS5 MATCH expression.

    Quoted phrases are kept; bare words become prefix tokens so 'traff' finds 'traffic'.
    """
    import re
    tokens = re.findall(r'"[^"]+"|\S+', q)
    out = []
    for t in tokens:
        if t.startswith('"') and t.endswith('"') and len(t) > 2:
            out.append(t)
        elif t.upper() in ("AND", "OR", "NOT"):
            out.append(t.upper())
        else:
            clean = re.sub(r'[^\w\-]', '', t)
            if clean:
                out.append(f'"{clean}"*')
    return " ".join(out) if out else '""'
