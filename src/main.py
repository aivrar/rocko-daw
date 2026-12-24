"""Rocko DAW backend entrypoint. Exposes invoke(tool, arguments, context)."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import sqlite3
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db  # noqa: E402
import ace_flash  # noqa: E402
import midi_io  # noqa: E402
import midi_render as mr  # noqa: E402

SECTIONS = ("meta", "tracks", "clips", "notes", "audio_refs")
WRITES = frozenset({"project_create", "project_edit", "midi_import", "midi_render", "pack_set"})


class DawError(RuntimeError):
    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra


def _proj(con: sqlite3.Connection, pid: str):
    if not isinstance(pid, str) or not pid.strip():
        raise DawError("daw.bad_field", "project_id is required")
    row = con.execute(
        "SELECT id, name, bpm, revision FROM daw_projects WHERE id=?", (pid,)
    ).fetchone()
    if row is None:
        raise DawError("daw.not_found", f"Project {pid!r} not found")
    return row, int(row["revision"])


def _load(con: sqlite3.Connection, pid: str) -> dict:
    row, rev = _proj(con, pid)
    out = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": rev}
    for sec in ("tracks", "clips", "notes", "audio_refs"):
        rows = con.execute(
            "SELECT record_json FROM daw_records WHERE project_id=? AND section=? ORDER BY id",
            (pid, sec),
        ).fetchall()
        out[sec] = [json.loads(r[0]) for r in rows]
    return out


def project_list(con: sqlite3.Connection, _a: dict) -> dict:
    rows = con.execute(
        "SELECT id, name, revision FROM daw_projects ORDER BY updated_at_ns DESC LIMIT 200"
    ).fetchall()
    return {
        "projects": [{"id": r["id"], "name": r["name"], "revision": int(r["revision"])} for r in rows]
    }


def project_create(con: sqlite3.Connection, a: dict) -> dict:
    name = str(a.get("name") or "").strip()
    if not 1 <= len(name) <= 120:
        raise DawError("daw.bad_field", "name must be 1..120 characters")
    bpm = a.get("bpm", 120)
    if isinstance(bpm, bool) or not isinstance(bpm, int) or not 20 <= bpm <= 320:
        raise DawError("daw.bad_field", "bpm must be an integer 20..320")
    pid = "proj-" + uuid.uuid4().hex[:12]
    now = time.time_ns()
    with db.tx(con):
        con.execute(
            "INSERT INTO daw_projects (id, name, bpm, revision, created_at_ns, updated_at_ns) VALUES (?,?,?,1,?,?)",
            (pid, name, bpm, now, now),
        )
        db.bump(con, "project_create", now)
    return {"project_id": pid, "revision": 1, "bpm": bpm}


def project_read(con: sqlite3.Connection, a: dict) -> dict:
    pid = a.get("project_id")
    row, rev = _proj(con, pid)
    sec = a.get("section")
    if sec not in SECTIONS:
        raise DawError("daw.bad_field", f"section must be one of {SECTIONS}")
    if sec == "meta":
        meta = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": rev}
        return {
            "project_id": pid,
            "section": sec,
            "revision": rev,
            "bpm": int(row["bpm"]),
            "name": row["name"],
            "records": [json.dumps(meta)],
            "total": 1,
        }
    off = int(a.get("offset") or 0)
    lim = max(1, min(500, int(a.get("limit") or 200)))
    total = con.execute(
        "SELECT COUNT(*) FROM daw_records WHERE project_id=? AND section=?", (pid, sec)
    ).fetchone()[0]
    rows = con.execute(
        "SELECT record_json FROM daw_records WHERE project_id=? AND section=? ORDER BY id LIMIT ? OFFSET ?",
        (pid, sec, lim, off),
    ).fetchall()
    return {
        "project_id": pid,
        "section": sec,
        "revision": rev,
        "bpm": int(row["bpm"]),
        "name": row["name"],
        "records": [r[0] for r in rows],
        "total": int(total),
    }


def _validate_integrity(con: sqlite3.Connection, pid: str) -> None:
    track_ids = {
        r[0]
        for r in con.execute(
            "SELECT id FROM daw_records WHERE project_id=? AND section='tracks'", (pid,)
        )
    }
    clip_ids = set()
    for cid, raw in con.execute(
        "SELECT id, record_json FROM daw_records WHERE project_id=? AND section='clips'", (pid,)
    ):
        clip = json.loads(raw)
        if clip.get("track_id") not in track_ids:
            raise DawError(
                "daw.dangling_reference",
                f"Clip {cid!r} references missing track {clip.get('track_id')!r}",
            )
        clip_ids.add(cid)
    for nid, raw in con.execute(
        "SELECT id, record_json FROM daw_records WHERE project_id=? AND section='notes'", (pid,)
    ):
        note = json.loads(raw)
        if note.get("clip_id") not in clip_ids:
            raise DawError(
                "daw.dangling_reference",
                f"Note {nid!r} references missing clip {note.get('clip_id')!r}",
            )


def project_edit(con: sqlite3.Connection, a: dict) -> dict:
    pid = a.get("project_id")
    req_id = str(a.get("request_id") or "").strip()
    if not req_id:
        raise DawError("daw.bad_field", "request_id is required")
    exp = a.get("expected_revision")
    if isinstance(exp, bool) or not isinstance(exp, int) or exp < 1:
        raise DawError("daw.bad_field", "expected_revision must be >= 1")
    edits = a.get("edits")
    if not isinstance(edits, list):
        raise DawError("daw.bad_field", "edits must be a list")

    with db.tx(con):
        replay = con.execute(
            "SELECT response_json FROM daw_requests WHERE project_id=? AND request_id=?",
            (pid, req_id),
        ).fetchone()
        if replay is not None:
            return json.loads(replay[0])
        row, rev = _proj(con, pid)
        if rev != exp:
            raise DawError(
                "daw.revision_conflict",
                f"Revision conflict: expected {exp}, current is {rev}",
                current_revision=rev,
            )
        applied = 0
        for ed in edits:
            op = ed.get("op")
            sec = ed.get("section")
            rid = str(ed.get("id") or "").strip()
            if op not in ("put", "delete") or sec not in SECTIONS or not rid:
                raise DawError("daw.bad_field", "Invalid edit entry")
            if sec == "meta":
                if op != "put":
                    raise DawError("daw.bad_field", "Cannot delete meta")
                rec = json.loads(ed.get("record") or "{}")
                new_name = str(rec.get("name") or row["name"]).strip()[:120]
                new_bpm = int(rec.get("bpm") or row["bpm"])
                if not 20 <= new_bpm <= 320:
                    raise DawError("daw.bad_field", "bpm out of range 20..320")
                con.execute(
                    "UPDATE daw_projects SET name=?, bpm=? WHERE id=?", (new_name, new_bpm, pid)
                )
            elif op == "put":
                rec = json.loads(ed.get("record") or "{}")
                if not isinstance(rec, dict):
                    raise DawError("daw.bad_field", "record must be JSON object")
                rec["id"] = rid
                con.execute(
                    "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                    (pid, sec, rid, json.dumps(rec, separators=(",", ":"))),
                )
            else:
                con.execute(
                    "DELETE FROM daw_records WHERE project_id=? AND section=? AND id=?",
                    (pid, sec, rid),
                )
            applied += 1

        _validate_integrity(con, pid)
        new_rev = rev + 1
        now = time.time_ns()
        con.execute(
            "UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?",
            (new_rev, now, pid),
        )
        db.bump(con, "project_edit", now)
        res = {"project_id": pid, "revision": new_rev, "applied": applied}
        con.execute(
            "INSERT INTO daw_requests (project_id, request_id, response_json, created_at_ns) VALUES (?,?,?,?)",
            (pid, req_id, json.dumps(res, separators=(",", ":")), now),
        )
        return res


def midi_import(con: sqlite3.Connection, a: dict) -> dict:
    pid = a.get("project_id")
    track_id = str(a.get("track_id") or "").strip()
    req_id = str(a.get("request_id") or "").strip()
    exp = a.get("expected_revision")
    off = a.get("offset", 0)
    b64 = a.get("base64", "")
    done = bool(a.get("done"))
    if not req_id or not track_id:
        raise DawError("daw.bad_field", "request_id and track_id are required")
    if type(off) is not int or off < 0:
        raise DawError("daw.bad_field", "offset must be a non-negative integer")
    try:
        chunk = base64.b64decode(b64, validate=True)
    except Exception:
        raise DawError("daw.bad_field", "Invalid base64 chunk")

    with db.tx(con):
        replay = con.execute(
            "SELECT response_json FROM daw_requests WHERE project_id=? AND request_id=?",
            (pid, req_id),
        ).fetchone()
        if replay is not None:
            return json.loads(replay[0])
        _, rev = _proj(con, pid)
        if rev != exp:
            raise DawError(
                "daw.revision_conflict",
                f"Revision conflict: expected {exp}, current is {rev}",
                current_revision=rev,
            )
        has_track = con.execute(
            "SELECT 1 FROM daw_records WHERE project_id=? AND section='tracks' AND id=?",
            (pid, track_id),
        ).fetchone()
        if not has_track:
            raise DawError("daw.dangling_reference", f"Track {track_id!r} not found")

        row = con.execute(
            "SELECT data FROM daw_midi_uploads WHERE project_id=? AND track_id=?",
            (pid, track_id),
        ).fetchone()
        buf = b"" if (off == 0 or row is None) else bytes(row[0])
        if off != len(buf):
            raise DawError("daw.bad_offset", f"Expected offset {len(buf)}, got {off}")
        buf = buf + chunk
        if len(buf) > 512 * 1024:
            raise DawError("daw.too_large", "MIDI upload exceeds 512 KiB limit")

        now = time.time_ns()
        new_rev = rev + 1
        res: dict = {"next_offset": len(buf), "revision": new_rev}
        if not done:
            con.execute(
                "INSERT OR REPLACE INTO daw_midi_uploads (project_id, track_id, data) VALUES (?,?,?)",
                (pid, track_id, sqlite3.Binary(buf)),
            )
        else:
            con.execute(
                "DELETE FROM daw_midi_uploads WHERE project_id=? AND track_id=?",
                (pid, track_id),
            )
            notes = midi_io.parse(buf)
            clip_id = "clip-" + uuid.uuid4().hex[:10]
            max_end = max((n["start_tick"] + n["length_ticks"] for n in notes), default=1920)
            clip = {
                "id": clip_id,
                "track_id": track_id,
                "start_tick": 0,
                "length_ticks": max(1920, max_end),
                "name": "Imported MIDI",
            }
            con.execute(
                "INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                (pid, "clips", clip_id, json.dumps(clip, separators=(",", ":"))),
            )
            for idx, n in enumerate(notes):
                nid = f"n-{clip_id}-{idx}"
                nrec = {"id": nid, "clip_id": clip_id, **n}
                con.execute(
                    "INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                    (pid, "notes", nid, json.dumps(nrec, separators=(",", ":"))),
                )
            res["clip_id"] = clip_id
            res["notes_imported"] = len(notes)

        con.execute(
            "UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?",
            (new_rev, now, pid),
        )
        db.bump(con, "midi_import", now)
        con.execute(
            "INSERT INTO daw_requests (project_id, request_id, response_json, created_at_ns) VALUES (?,?,?,?)",
            (pid, req_id, json.dumps(res, separators=(",", ":")), now),
        )
        return res


def midi_export(con: sqlite3.Connection, a: dict) -> dict:
    pid = a.get("project_id")
    _, rev = _proj(con, pid)
    off = a.get("offset", 0)
    if type(off) is not int or off < 0:
        raise DawError("daw.bad_field", "offset must be a non-negative integer")
    data = midi_io.build(_load(con, pid))
    chunk = data[off : off + 12000]
    end = off + len(chunk)
    return {
        "base64": base64.b64encode(chunk).decode(),
        "next_offset": end,
        "done": end >= len(data),
        "revision": rev,
    }


def midi_render(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    pid = a.get("project_id")
    _, rev = _proj(con, pid)
    proj = _load(con, pid)
    engine = str(a.get("engine") or "fluidsynth")
    try:
        return mr.render(folder, pid, rev, midi_io.build(proj), engine=engine, project=proj)
    except mr.RenderError as exc:
        raise DawError(exc.code, str(exc)) from None


def ace_flash_plan(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    pid = a.get("project_id")
    row, rev = _proj(con, pid)
    proj = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": rev}
    try:
        return ace_flash.build_plan(proj, a, folder)
    except ace_flash.AceFlashError as exc:
        raise DawError(exc.code, str(exc)) from None


def _packs(tool: str, a: dict, ctx: dict, con: sqlite3.Connection) -> dict:
    try:
        import packs
    except ImportError:
        raise DawError("daw.packs_missing", "src/packs.py is not installed")
    if tool != "pack_set":
        res = packs.handle(tool, a, ctx, con)
    else:
        with db.tx(con):
            res = packs.handle(tool, a, ctx, con)
            if not isinstance(res, dict) or res.get("ok") is not False:
                db.bump(con, "packs", time.time_ns())
    if isinstance(res, dict) and res.get("ok") is False:
        err = res.get("error") or {}
        raise DawError(str(err.get("code") or "pack.error"), str(err.get("message") or "Pack error"))
    return {k: v for k, v in res.items() if k != "ok"} if isinstance(res, dict) else {}


def invoke(tool: str, arguments: dict, context: dict) -> dict:
    try:
        a = arguments if isinstance(arguments, dict) else {}
        ro = bool(context.get("read_only"))
        if tool in WRITES and ro:
            raise DawError("daw.read_only", "this call is read-only")
        folder = Path(context["db_path"]).parent.parent
        con = db.connect(context["db_path"], ro)
        try:
            if tool in ("pack_list", "pack_set", "pack_update_plan"):
                res = _packs(tool, a, context, con)
            elif tool == "midi_render":
                res = midi_render(con, a, folder)
            elif tool == "ace_flash_plan":
                res = ace_flash_plan(con, a, folder)
            elif tool in (
                "project_list",
                "project_create",
                "project_read",
                "project_edit",
                "midi_import",
                "midi_export",
            ):
                res = globals()[tool](con, a)
            else:
                raise DawError("daw.unknown_tool", "unknown tool")
        finally:
            con.close()
        return {"ok": True, **res}
    except DawError as e:
        return {"ok": False, "error": {"code": e.code, "message": str(e), **e.extra}}
    except sqlite3.OperationalError as e:
        return {"ok": False, "error": {"code": "daw.not_ready", "message": str(e)[:200]}}
    except Exception as e:
        return {"ok": False, "error": {"code": "daw.internal", "message": str(e)[:200]}}
