"""Durable SQLite storage for rocko-daw projects, tracks, clips, notes, and watermark."""
from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
import time

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS daw_projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    bpm INTEGER NOT NULL DEFAULT 120,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at_ns INTEGER NOT NULL,
    updated_at_ns INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS daw_records (
    project_id TEXT NOT NULL,
    section TEXT NOT NULL,
    id TEXT NOT NULL,
    record_json TEXT NOT NULL,
    PRIMARY KEY (project_id, section, id)
);
CREATE TABLE IF NOT EXISTS daw_requests (
    project_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at_ns INTEGER NOT NULL,
    PRIMARY KEY (project_id, request_id)
);
CREATE TABLE IF NOT EXISTS daw_midi_uploads (
    project_id TEXT NOT NULL,
    track_id TEXT NOT NULL,
    data BLOB NOT NULL,
    PRIMARY KEY (project_id, track_id)
);
"""


def connect(db_path: str, read_only: bool = False) -> sqlite3.Connection:
    con = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    if not read_only:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.executescript(SCHEMA_SQL)
    else:
        # Ensure tables exist if DB was freshly initialized by host
        row = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daw_projects'"
        ).fetchone()
        if row is None:
            con.executescript(SCHEMA_SQL)
    return con


@contextmanager
def tx(con: sqlite3.Connection):
    con.execute("BEGIN IMMEDIATE")
    try:
        yield
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise


def bump(con: sqlite3.Connection, label: str, now_ns: int | None = None) -> int:
    """Advance host app_state watermark when app_state table exists."""
    ts = now_ns or time.time_ns()
    has_state = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='app_state'"
    ).fetchone()
    if not has_state:
        return 1
    row = con.execute("SELECT state_json, state_revision FROM app_state WHERE id = 1").fetchone()
    if row is None:
        return 1
    try:
        doc = json.loads(row[0] or "{}")
        if not isinstance(doc, dict):
            doc = {}
    except Exception:
        doc = {}
    new_rev = int(row[1] or 0) + 1
    daw = doc.get("daw")
    if not isinstance(daw, dict):
        daw = {}
    daw["rev"] = new_rev
    daw["last"] = label
    daw["updated_at_ns"] = ts
    doc["daw"] = daw
    con.execute(
        "UPDATE app_state SET state_json=?, state_revision=?, updated_at_ns=? WHERE id=1",
        (json.dumps(doc, separators=(",", ":")), new_rev, ts),
    )
    return new_rev
