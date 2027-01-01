"""Durable SQLite storage for rocko-daw projects, tracks, clips, notes, and watermark."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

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
    tool TEXT,
    args_sha256 TEXT,
    response_json TEXT NOT NULL,
    created_at_ns INTEGER NOT NULL,
    PRIMARY KEY (project_id, request_id)
);
CREATE INDEX IF NOT EXISTS daw_requests_recent ON daw_requests(project_id, created_at_ns DESC);
CREATE TABLE IF NOT EXISTS daw_midi_uploads (
    project_id TEXT NOT NULL,
    track_id TEXT NOT NULL,
    data BLOB NOT NULL,
    PRIMARY KEY (project_id, track_id)
);
"""


def connect(db_path: str, read_only: bool = False, *, no_sidecars: bool = False) -> sqlite3.Connection:
    path = Path(db_path).resolve()
    target = str(path)
    if read_only:
        target = path.as_uri() + "?mode=ro" if path.exists() else ":memory:"
        if no_sidecars and target != ":memory:":
            # A normal read-only open can create -wal and -shm on an idle WAL database.
            # Keep SQLite's live WAL view when a writer has uncheckpointed commits.
            wal = Path(f"{path}-wal")
            if not wal.exists():
                target += "&immutable=1"
            elif not Path(f"{path}-shm").exists():
                raise sqlite3.OperationalError("WAL index unavailable for read-only audio lookup")
    con = sqlite3.connect(target, uri=read_only, timeout=5.0, isolation_level=None)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA temp_store=MEMORY")
        if read_only:
            table = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daw_projects'"
            ).fetchone()
            if table is None:
                # Support first reads before the project schema has been initialized.
                con.executescript(SCHEMA_SQL.replace("CREATE TABLE", "CREATE TEMP TABLE"))
        else:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            con.executescript(SCHEMA_SQL)
            with tx(con):
                columns = {r[1] for r in con.execute("PRAGMA table_info(daw_requests)")}
                if not {"tool", "args_sha256"} <= columns:
                    # Legacy responses have no verifiable arguments. Reserve their IDs until pruned.
                    for column in ("tool", "args_sha256"):
                        if column not in columns:
                            con.execute(f"ALTER TABLE daw_requests ADD COLUMN {column} TEXT")
                    for (pid,) in con.execute("SELECT DISTINCT project_id FROM daw_requests").fetchall():
                        prune_requests(con, pid)
                if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daw_audio_uploads'").fetchone():
                    con.execute("DELETE FROM daw_audio_uploads")
                _expire_uploads(path.parent)
    except BaseException:
        con.close()
        raise
    return con


def prune_requests(con: sqlite3.Connection, pid: str) -> None:
    con.execute(
        "DELETE FROM daw_requests WHERE rowid IN (SELECT rowid FROM daw_requests "
        "WHERE project_id=? ORDER BY created_at_ns DESC, rowid DESC LIMIT -1 OFFSET 500)",
        (pid,),
    )


def _expire_uploads(data: Path) -> None:
    """Called under the writer lock so an active append cannot race cleanup."""
    uploads = data / "jobs" / ".uploads"
    cutoff = time.time() - 24 * 3600
    try:
        if not uploads.is_dir() or uploads.resolve() != uploads:
            return
        for part in uploads.glob("*.wav.part"):
            try:
                if not part.is_symlink() and part.is_file() and part.stat().st_mtime < cutoff:
                    part.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        # A locked or concurrently removed file can wait for the next write.
        pass


@contextmanager
def tx(con: sqlite3.Connection):
    con.execute("BEGIN IMMEDIATE")
    try:
        with ExitStack() as rollback:
            yield rollback
            con.execute("COMMIT")
            rollback.pop_all()
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise


@contextmanager
def read_tx(con: sqlite3.Connection):
    """Consistent read snapshot across multiple SELECT statements."""
    if con.in_transaction:
        yield
        return
    con.execute("BEGIN DEFERRED")
    try:
        yield
        if con.in_transaction:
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
