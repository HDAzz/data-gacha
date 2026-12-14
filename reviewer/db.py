"""SQLite storage. Each request owns a connection and writes are serialized."""
import hashlib
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
    path TEXT UNIQUE NOT NULL, origin TEXT NOT NULL CHECK(origin IN ('directory','upload')),
    file_size INTEGER, mtime_ns INTEGER, line_count INTEGER DEFAULT 0,
    enabled INTEGER DEFAULT 1, indexed_at TEXT
);
CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL, byte_offset INTEGER NOT NULL, byte_len INTEGER NOT NULL,
    record_uid TEXT UNIQUE NOT NULL, display_id TEXT, stratum TEXT,
    char_len INTEGER, est_tokens INTEGER, msg_count INTEGER,
    has_images INTEGER, has_tools INTEGER, has_reasoning INTEGER, preview TEXT,
    deck_rank REAL NOT NULL, draw_count INTEGER DEFAULT 0, last_drawn_at TEXT,
    cycle_id INTEGER DEFAULT 0, digest BLOB NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS source_line ON records(source_id,line_no);
CREATE INDEX IF NOT EXISTS cycle_rank ON records(cycle_id,deck_rank);
CREATE INDEX IF NOT EXISTS stratum_rank ON records(stratum,cycle_id,deck_rank);
CREATE INDEX IF NOT EXISTS by_display ON records(display_id);
CREATE TABLE IF NOT EXISTS annotations (
    record_uid TEXT PRIMARY KEY REFERENCES records(record_uid) ON DELETE CASCADE,
    verdict TEXT NOT NULL CHECK(verdict IN ('pass','flag','reject')),
    tags_json TEXT NOT NULL DEFAULT '[]', note TEXT NOT NULL DEFAULT '',
    annotator TEXT NOT NULL DEFAULT 'default', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS recent ON annotations(updated_at DESC);
CREATE TABLE IF NOT EXISTS deck_state (key TEXT PRIMARY KEY, value TEXT);
-- Small counters for unfiltered draws and dashboards. Rebuilt on reindex,
-- updated in the same transaction as the corresponding draw or annotation.
CREATE TABLE IF NOT EXISTS progress (
    source_id INTEGER REFERENCES sources(id) ON DELETE CASCADE, stratum TEXT,
    total INTEGER, drawn INTEGER, annotated INTEGER, drawn_annotated INTEGER,
    pass INTEGER, flag INTEGER, reject INTEGER, PRIMARY KEY(source_id,stratum)
);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def rank(seed, uid):
    key = hashlib.blake2b(f"{seed}/{uid}".encode(), digest_size=8).digest()
    return int.from_bytes(key, "big") / 2**64


def connect(workspace):
    conn = sqlite3.connect(Path(workspace) / "reviewer.db", timeout=60, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.create_function("deck_rank", 2, rank, deterministic=True)
    return conn


@contextmanager
def transaction(conn, write=True):
    conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def init(workspace):
    (Path(workspace) / "uploads").mkdir(parents=True, exist_ok=True)
    conn = connect(workspace)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        conn.executemany("INSERT OR IGNORE INTO deck_state VALUES (?,?)", [
            ("current_cycle", "1"), ("shuffle_seed", secrets.token_hex(16)),
            ("active_data_dir", ""), ("last_stratum", "")
        ])
    finally:
        conn.close()


def state(conn, key):
    return conn.execute("SELECT value FROM deck_state WHERE key=?", (key,)).fetchone()[0]


def set_state(conn, **values):
    conn.executemany("UPDATE deck_state SET value=? WHERE key=?",
                     [(str(v), k) for k, v in values.items()])


def rebuild_progress(conn, source_id):
    conn.execute("DELETE FROM progress WHERE source_id=?", (source_id,))
    conn.execute("""
        INSERT INTO progress
        SELECT source_id,stratum,count(*),sum(cycle_id>0),count(verdict),
               sum(cycle_id>0 AND verdict IS NOT NULL),
               count(*) FILTER(WHERE verdict='pass'),count(*) FILTER(WHERE verdict='flag'),
               count(*) FILTER(WHERE verdict='reject')
        FROM records LEFT JOIN annotations USING(record_uid)
        WHERE source_id=? GROUP BY stratum""", (source_id,))
