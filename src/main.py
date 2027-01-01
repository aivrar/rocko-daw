"""Rocko DAW backend entrypoint. Exposes invoke(tool, arguments, context)."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db  # noqa: E402
import ace_flash  # noqa: E402
import arrangement_plan as arr_plan  # noqa: E402
import arrangement_render as arr_render  # noqa: E402
import audio_meter as am  # noqa: E402
import automation as auto_mod  # noqa: E402
import backends  # noqa: E402
import midi_io  # noqa: E402
import midi_render as mr  # noqa: E402
import music_theory as mt  # noqa: E402
import fx  # noqa: E402
import sample_prep as sp  # noqa: E402
import sfx  # noqa: E402

SECTIONS = ("meta", "tracks", "clips", "notes", "audio_refs", "automation", "markers")
MAX_IMPORT_NOTES = 4000
MAX_EDITS_PER_CALL = 250
AUDIO_READ_MAX_CHUNK = 25500
MAX_AUDIO_IMPORT_BYTES = 24 * 1024 * 1024
WRITES = frozenset({
    "project_create", "project_edit", "midi_import", "midi_render", "pack_set",
    "sfx_generate", "fx_chain_set",
    "backend_install", "backend_remove", "overtone_enhance", "ace_flash_render", "groova_render",
    "sample_prep", "stem_split", "audio_import_chunk", "automation_set", "arrangement_apply", "arrangement_render",
})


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
    with db.read_tx(con):
        row, rev = _proj(con, pid)
        out = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": rev}
        for sec in ("tracks", "clips", "notes", "audio_refs", "automation", "markers"):
            rows = con.execute(
                "SELECT record_json FROM daw_records WHERE project_id=? AND section=? ORDER BY id",
                (pid, sec),
            ).fetchall()
            out[sec] = [json.loads(r[0]) for r in rows]
        return out


def _fill_page(result, key, records):
    remaining = 35000 - len(json.dumps({"ok": True, **result}))
    for item in records:
        remaining -= len(json.dumps(item)) + 2
        if remaining < 0:
            if not result[key]:
                raise DawError("daw.response_too_large", "A saved record exceeds the response limit")
            break
        result[key].append(item)


def project_list(con: sqlite3.Connection, a: dict) -> dict:
    offset = a.get("offset", 0)
    if type(offset) is not int or not 0 <= offset <= 200:
        raise DawError("daw.bad_field", "offset must be an integer 0..200")
    rows = con.execute(
        "SELECT id, name, revision FROM daw_projects ORDER BY updated_at_ns DESC, id LIMIT ? OFFSET ?",
        (max(0, 200 - offset), offset),
    ).fetchall()
    result = {"projects": []}
    _fill_page(result, "projects", (dict(r) for r in rows))
    if len(result["projects"]) < len(rows):
        result["next_offset"] = offset + len(result["projects"])
    return result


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


def _safe_automation_readback(raw_json: str) -> str:
    """Recover legacy oversized automation lanes safely so projects never become unloadable."""
    if len(json.dumps({"ok": True, "records": [raw_json]})) <= auto_mod.MAX_SERIALIZED_LANE_CHARS:
        return raw_json
    try:
        lane = json.loads(raw_json)
        pts = lane.get("points") or []
        if isinstance(pts, list) and len(pts) > 2:
            target = min(len(pts), auto_mod.MAX_POINTS_PER_LANE)
            while target >= 2:
                step = (len(pts) - 1) / float(target - 1)
                sampled = [pts[int(round(i * step))] for i in range(target)]
                trial = {**lane, "points": sampled, "truncated_legacy": True}
                encoded = json.dumps(trial, separators=(",", ":"))
                if len(json.dumps({"ok": True, "records": [encoded]})) <= auto_mod.MAX_SERIALIZED_LANE_CHARS:
                    return encoded
                target = max(2, int(target * 0.75)) if target > 2 else 0
    except Exception:
        pass
    return raw_json


def project_read(con: sqlite3.Connection, a: dict) -> dict:
    pid = a.get("project_id")
    sec = a.get("section")
    if sec not in SECTIONS:
        raise DawError("daw.bad_field", f"section must be one of {SECTIONS}")
    with db.read_tx(con):
        row, rev = _proj(con, pid)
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
        result = {
            "project_id": pid,
            "section": sec,
            "revision": rev,
            "bpm": int(row["bpm"]),
            "name": row["name"],
            "records": [],
            "total": int(total),
        }
        items = (_safe_automation_readback(r[0]) if sec == "automation" else r[0] for r in rows)
        _fill_page(result, "records", items)
        return result


def _validate_integrity(con: sqlite3.Connection, pid: str) -> None:
    track_ids = {
        r[0]
        for r in con.execute(
            "SELECT id FROM daw_records WHERE project_id=? AND section='tracks'", (pid,)
        )
    }
    audio_ref_ids = {
        r[0]
        for r in con.execute(
            "SELECT id FROM daw_records WHERE project_id=? AND section='audio_refs'", (pid,)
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
        aref_id = clip.get("audio_ref_id")
        if aref_id is not None and aref_id not in audio_ref_ids:
            raise DawError(
                "daw.dangling_reference",
                f"Clip {cid!r} references missing audio_ref {aref_id!r}",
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
    for aid, raw in con.execute(
        "SELECT id, record_json FROM daw_records WHERE project_id=? AND section='automation'", (pid,)
    ):
        lane = json.loads(raw)
        if lane.get("track_id") not in track_ids:
            raise DawError(
                "daw.dangling_reference",
                f"Automation lane {aid!r} references missing track {lane.get('track_id')!r}",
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
    if len(edits) > MAX_EDITS_PER_CALL:
        raise DawError("daw.bad_field", f"edits exceeds {MAX_EDITS_PER_CALL} items per call")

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
        cur_name = row["name"]
        cur_bpm = int(row["bpm"])
        applied = 0
        for ed in edits:
            if not isinstance(ed, dict):
                raise DawError("daw.bad_field", "Each edit entry must be an object")
            op = ed.get("op")
            sec = ed.get("section")
            rid = str(ed.get("id") or "").strip()
            if op not in ("put", "delete") or sec not in SECTIONS or not rid:
                raise DawError("daw.bad_field", "Invalid edit entry")
            if sec == "meta":
                if op != "put":
                    raise DawError("daw.bad_field", "Cannot delete meta")
                try:
                    rec = json.loads(ed.get("record") or "{}")
                except (ValueError, TypeError):
                    raise DawError("daw.bad_field", "Invalid JSON in meta record") from None
                if not isinstance(rec, dict):
                    raise DawError("daw.bad_field", "record must be JSON object")
                if "name" in rec and rec["name"] is not None:
                    new_name = str(rec["name"]).strip()[:120]
                    if not new_name:
                        raise DawError("daw.bad_field", "name must be 1..120 characters")
                else:
                    new_name = cur_name
                if "bpm" in rec and rec["bpm"] is not None:
                    raw_bpm = rec["bpm"]
                    if isinstance(raw_bpm, bool) or not isinstance(raw_bpm, int):
                        raise DawError("daw.bad_field", "bpm must be an integer 20..320")
                    new_bpm = raw_bpm
                else:
                    new_bpm = cur_bpm
                if not 20 <= new_bpm <= 320:
                    raise DawError("daw.bad_field", "bpm out of range 20..320")
                cur_name, cur_bpm = new_name, new_bpm
                con.execute(
                    "UPDATE daw_projects SET name=?, bpm=? WHERE id=?", (cur_name, cur_bpm, pid)
                )
            elif op == "put":
                try:
                    rec = json.loads(ed.get("record") or "{}")
                except (ValueError, TypeError):
                    raise DawError("daw.bad_field", "Invalid JSON in edit record") from None
                if not isinstance(rec, dict):
                    raise DawError("daw.bad_field", "record must be JSON object")
                rec["id"] = rid
                if sec == "tracks":
                    if "fx_chain" in rec:
                        rec["fx_chain"] = _fx_chain(rec["fx_chain"])
                    else:
                        previous = con.execute(
                            "SELECT record_json FROM daw_records WHERE project_id=? AND section='tracks' AND id=?",
                            (pid, rid),
                        ).fetchone()
                        if previous:
                            old_rack = json.loads(previous[0]).get("fx_chain")
                            if old_rack is not None:
                                rec["fx_chain"] = old_rack
                elif sec == "clips":
                    try:
                        rec = auto_mod.validate_clip_record(rec)
                    except ValueError as exc:
                        raise DawError("daw.bad_field", str(exc)) from None
                elif sec == "automation":
                    try:
                        rec = auto_mod.normalize_lane(rec, lane_id=rid)
                    except ValueError as exc:
                        raise DawError("daw.bad_field", str(exc)) from None
                    # Enforce unique (track_id, param) lane per project
                    for ex_id, ex_raw in con.execute(
                        "SELECT id, record_json FROM daw_records WHERE project_id=? AND section='automation'",
                        (pid,),
                    ).fetchall():
                        if ex_id == rid:
                            continue
                        ex_lane = json.loads(ex_raw)
                        if ex_lane.get("track_id") == rec["track_id"] and ex_lane.get("param") == rec["param"]:
                            con.execute(
                                "DELETE FROM daw_records WHERE project_id=? AND section='automation' AND id=?",
                                (pid, ex_id),
                            )
                elif sec == "markers":
                    try:
                        rec = auto_mod.validate_marker_record(rec, marker_id=rid)
                    except ValueError as exc:
                        raise DawError("daw.bad_field", str(exc)) from None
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


def _fx_chain(chain):
    try:
        return fx.normalize(chain)
    except ValueError as exc:
        raise DawError("daw.bad_field", str(exc)) from None


def fx_chain_set(con: sqlite3.Connection, a: dict) -> dict:
    pid, tid = a.get("project_id"), a.get("track_id")
    expected = a.get("expected_revision")
    if not isinstance(tid, str) or not 1 <= len(tid) <= 120:
        raise DawError("daw.bad_field", "track_id must be 1..120 characters")
    if type(expected) is not int or expected < 1:
        raise DawError("daw.bad_field", "expected_revision must be >= 1")
    chain = _fx_chain(a.get("chain"))
    with db.tx(con):
        _, rev = _proj(con, pid)
        if expected != rev:
            raise DawError("daw.revision_conflict", f"Revision conflict: expected {expected}, current is {rev}",
                           current_revision=rev)
        row = con.execute(
            "SELECT record_json FROM daw_records WHERE project_id=? AND section='tracks' AND id=?", (pid, tid)
        ).fetchone()
        if row is None:
            raise DawError("daw.dangling_reference", "Track not found")
        track = json.loads(row[0])
        track["fx_chain"] = chain
        con.execute(
            "UPDATE daw_records SET record_json=? WHERE project_id=? AND section='tracks' AND id=?",
            (json.dumps(track, separators=(",", ":")), pid, tid),
        )
        now = time.time_ns()
        con.execute("UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?", (rev + 1, now, pid))
        db.bump(con, "fx_chain_set", now)
    return {"project_id": pid, "track_id": tid, "revision": rev + 1, "chain": chain}


def sfx_generate(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    pid = a.get("project_id")
    _proj(con, pid)
    try:
        return sfx.generate(folder, pid, a)
    except ValueError as exc:
        raise DawError("daw.bad_field", str(exc)) from None
    except OSError as exc:
        raise DawError("daw.output_failed", str(exc)[:250]) from None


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
    if isinstance(exp, bool) or not isinstance(exp, int) or exp < 1:
        raise DawError("daw.bad_field", "expected_revision must be >= 1")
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
            try:
                notes = midi_io.parse(buf)
            except ValueError as exc:
                raise DawError("daw.bad_field", f"Invalid MIDI file: {exc}") from None
            if len(notes) > MAX_IMPORT_NOTES:
                raise DawError(
                    "daw.too_large",
                    f"MIDI import exceeds {MAX_IMPORT_NOTES} note limit ({len(notes)} notes)",
                )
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
    try:
        data = midi_io.build(_load(con, pid))
    except ValueError as exc:
        raise DawError("daw.too_large", str(exc)) from None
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
    renders = folder / "data" / "renders"
    paths = (renders, *(renders / f"{pid}-r{rev}.{suffix}" for suffix in ("mid", "wav")))
    if any(backends.is_c_drive_path(path) for path in paths):
        raise DawError("daw.output_failed", "Render outputs require a non-system drive")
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


def backend_status(a: dict, folder: Path) -> dict:
    try:
        return backends.backend_status(folder, backend=a.get("backend"))
    except backends.BackendError as exc:
        raise DawError(exc.code, str(exc), **exc.extra) from None


def backend_install(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    try:
        res = backends.backend_install(
            folder,
            str(a.get("backend") or ""),
            accept_license=a.get("accept_license", False),
            force=a.get("force", False),
            soundfont_preset=str(a.get("soundfont_preset") or "generaluser_gs"),
            timeout_seconds=a.get("timeout_seconds", 300),
        )
    except backends.BackendError as exc:
        raise DawError(exc.code, str(exc), **exc.extra) from None
    with db.tx(con):
        db.bump(con, f"backend_install:{res['backend']}", time.time_ns())
    return res


def backend_remove(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    try:
        res = backends.backend_remove(folder, str(a.get("backend") or ""))
    except backends.BackendError as exc:
        raise DawError(exc.code, str(exc), **exc.extra) from None
    with db.tx(con):
        db.bump(con, f"backend_remove:{res['backend']}", time.time_ns())
    return res


def overtone_enhance(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    pid = a.get("project_id")
    row, rev = _proj(con, pid)
    proj = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": rev}
    try:
        return backends.overtone_enhance(con, proj, a, folder)
    except backends.BackendError as exc:
        raise DawError(exc.code, str(exc), **exc.extra) from None


def ace_flash_render(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    pid = a.get("project_id")
    row, rev = _proj(con, pid)
    proj = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": rev}
    try:
        return backends.ace_flash_render(con, proj, a, folder)
    except backends.BackendError as exc:
        raise DawError(exc.code, str(exc), **exc.extra) from None


def groova_render(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    pid = a.get("project_id")
    row, rev = _proj(con, pid)
    proj = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": rev}
    try:
        return backends.groova_render(con, proj, a, folder)
    except backends.BackendError as exc:
        raise DawError(exc.code, str(exc), **exc.extra) from None


def sample_prep(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    pid = a.get("project_id")
    row, rev = _proj(con, pid)
    proj = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": rev}
    try:
        return sp.prepare_sample(con, proj, a, folder)
    except sp.SamplePrepError as exc:
        raise DawError(exc.code, str(exc)) from None


def automation_set(con: sqlite3.Connection, a: dict) -> dict:
    pid = a.get("project_id")
    tid = str(a.get("track_id") or "").strip()
    param = str(a.get("param") or "").strip()
    expected = a.get("expected_revision")
    if not (1 <= len(tid) <= 120):
        raise DawError("daw.bad_field", "track_id must be 1..120 characters")
    if param not in auto_mod.AUTOMATION_PARAMS:
        raise DawError("daw.bad_field", f"param must be one of {sorted(auto_mod.AUTOMATION_PARAMS)}")
    if isinstance(expected, bool) or not isinstance(expected, int) or expected < 1:
        raise DawError("daw.bad_field", "expected_revision must be >= 1")
    lane_id = str(a.get("lane_id") or auto_mod.deterministic_lane_id(tid, param)).strip()
    delete_lane = bool(a.get("delete", False))
    try:
        lane = None if delete_lane else auto_mod.normalize_lane(
            {
                "id": lane_id,
                "track_id": tid,
                "param": param,
                "enabled": a.get("enabled", True),
                "points": a.get("points", []),
            },
            lane_id=lane_id,
        )
    except ValueError as exc:
        raise DawError("daw.bad_field", str(exc)) from None

    with db.tx(con):
        _, rev = _proj(con, pid)
        if expected != rev:
            raise DawError(
                "daw.revision_conflict",
                f"Revision conflict: expected {expected}, current is {rev}",
                current_revision=rev,
            )
        has_tr = con.execute(
            "SELECT 1 FROM daw_records WHERE project_id=? AND section='tracks' AND id=?",
            (pid, tid),
        ).fetchone()
        if not has_tr:
            raise DawError("daw.dangling_reference", f"Track {tid!r} not found")
        # Remove any existing duplicate lanes for (track_id, param)
        for ex_id, ex_raw in con.execute(
            "SELECT id, record_json FROM daw_records WHERE project_id=? AND section='automation'",
            (pid,),
        ).fetchall():
            ex_lane = json.loads(ex_raw)
            if ex_lane.get("track_id") == tid and ex_lane.get("param") == param:
                if delete_lane or ex_id != lane_id:
                    con.execute(
                        "DELETE FROM daw_records WHERE project_id=? AND section='automation' AND id=?",
                        (pid, ex_id),
                    )
        if delete_lane:
            con.execute(
                "DELETE FROM daw_records WHERE project_id=? AND section='automation' AND id=?",
                (pid, lane_id),
            )
        else:
            con.execute(
                "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                (pid, "automation", lane_id, json.dumps(lane, separators=(",", ":"))),
            )
        now = time.time_ns()
        new_rev = rev + 1
        con.execute("UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?", (new_rev, now, pid))
        db.bump(con, "automation_set", now)
    return {
        "project_id": pid,
        "lane_id": lane_id,
        "track_id": tid,
        "param": param,
        "deleted": delete_lane,
        "point_count": 0 if lane is None else len(lane["points"]),
        "revision": new_rev,
    }


def arrangement_plan(con: sqlite3.Connection, a: dict) -> dict:
    pid = a.get("project_id")
    with db.read_tx(con):
        row, rev = _proj(con, pid)
        proj = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": rev}
        try:
            return arr_plan.build_plan(con, proj, a)
        except arr_plan.ArrangementPlanError as exc:
            raise DawError(exc.code, str(exc)) from None


def arrangement_apply(con: sqlite3.Connection, a: dict) -> dict:
    """Atomically plan & apply a complete arrangement in one revision-checked transaction."""
    pid = a.get("project_id")
    req_id = str(a.get("request_id") or "").strip()
    if not req_id:
        raise DawError("daw.bad_field", "request_id is required")
    exp = a.get("expected_revision")
    if isinstance(exp, bool) or not isinstance(exp, int) or exp < 1:
        raise DawError("daw.bad_field", "expected_revision must be >= 1")
    replace_generated = bool(a.get("replace_generated", True))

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
        proj = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": rev}
        try:
            plan = arr_plan.build_full_plan(con, proj, a)
        except arr_plan.ArrangementPlanError as exc:
            raise DawError(exc.code, str(exc)) from None

        if not plan["clips"]:
            raise DawError(
                "arrangement.empty_bank",
                "No samples available to arrange; add samples to the project or omit empty sample_bank",
            )

        new_bpm = int(plan["bpm"])
        if new_bpm != int(row["bpm"]):
            con.execute("UPDATE daw_projects SET bpm=? WHERE id=?", (new_bpm, pid))

        removed_clips = 0
        removed_lanes = 0
        if replace_generated:
            cur_c = con.execute(
                "DELETE FROM daw_records WHERE project_id=? AND section='clips' AND id LIKE 'c-arr-%'",
                (pid,),
            )
            removed_clips = int(cur_c.rowcount or 0)
            # Delete ONLY planner-generated automation lanes — preserve ALL user-created automation!
            for ex_id, ex_raw in con.execute(
                "SELECT id, record_json FROM daw_records WHERE project_id=? AND section='automation'",
                (pid,),
            ).fetchall():
                try:
                    ex_lane = json.loads(ex_raw)
                except Exception:
                    continue
                if ex_lane.get("generated") is True:
                    con.execute(
                        "DELETE FROM daw_records WHERE project_id=? AND section='automation' AND id=?",
                        (pid, ex_id),
                    )
                    removed_lanes += 1

        new_track_ids = {t["id"] for t in plan["tracks"]}
        for tr in plan["tracks"]:
            prev = con.execute(
                "SELECT record_json FROM daw_records WHERE project_id=? AND section='tracks' AND id=?",
                (pid, tr["id"]),
            ).fetchone()
            rec = dict(tr)
            if prev:
                old_rack = json.loads(prev[0]).get("fx_chain")
                if old_rack is not None:
                    rec["fx_chain"] = old_rack
            con.execute(
                "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                (pid, "tracks", rec["id"], json.dumps(rec, separators=(",", ":"))),
            )

        if replace_generated:
            # Prune obsolete generated tracks ONLY when they have no remaining clips AND no user automation
            referenced_tids = {
                json.loads(r[0]).get("track_id")
                for r in con.execute(
                    "SELECT record_json FROM daw_records WHERE project_id=? AND section IN ('clips', 'automation')",
                    (pid,),
                ).fetchall()
            }
            for (tid,) in con.execute(
                "SELECT id FROM daw_records WHERE project_id=? AND section='tracks' AND id LIKE 't-arr-%'",
                (pid,),
            ).fetchall():
                if tid not in new_track_ids and tid not in referenced_tids:
                    con.execute(
                        "DELETE FROM daw_records WHERE project_id=? AND section='tracks' AND id=?",
                        (pid, tid),
                    )

        for clip in plan["clips"]:
            try:
                valid_clip = auto_mod.validate_clip_record(clip)
            except ValueError as exc:
                raise DawError("daw.bad_field", str(exc)) from None
            con.execute(
                "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                (pid, "clips", valid_clip["id"], json.dumps(valid_clip, separators=(",", ":"))),
            )

        applied_lanes = 0
        for lane in plan["automation"]:
            try:
                valid_lane = auto_mod.normalize_lane(lane, lane_id=lane["id"])
            except ValueError as exc:
                raise DawError("daw.bad_field", str(exc)) from None
            # Preserve any manual user-created automation on (track_id, param)!
            has_manual = False
            for ex_id, ex_raw in con.execute(
                "SELECT id, record_json FROM daw_records WHERE project_id=? AND section='automation'",
                (pid,),
            ).fetchall():
                ex_lane = json.loads(ex_raw)
                if ex_lane.get("track_id") == valid_lane["track_id"] and ex_lane.get("param") == valid_lane["param"]:
                    if ex_lane.get("generated") is not True:
                        has_manual = True
                        break
                    if ex_id != valid_lane["id"]:
                        con.execute(
                            "DELETE FROM daw_records WHERE project_id=? AND section='automation' AND id=?",
                            (pid, ex_id),
                        )
            if has_manual:
                continue
            con.execute(
                "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                (pid, "automation", valid_lane["id"], json.dumps(valid_lane, separators=(",", ":"))),
            )
            applied_lanes += 1

        _validate_integrity(con, pid)
        new_rev = rev + 1
        now = time.time_ns()
        con.execute("UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?", (new_rev, now, pid))
        db.bump(con, "arrangement_apply", now)
        res = {
            "project_id": pid,
            "revision": new_rev,
            "genre": plan["genre"],
            "bpm": new_bpm,
            "root": plan["root"],
            "scale": plan["scale"],
            "seed": plan["seed"],
            "total_bars": plan["total_bars"],
            "total_ticks": plan["total_ticks"],
            "duration_s": plan["duration_s"],
            "total_sections": plan["total_sections"],
            "tracks_applied": len(plan["tracks"]),
            "clips_applied": len(plan["clips"]),
            "automation_lanes_applied": applied_lanes,
            "removed_stale_clips": removed_clips,
            "removed_stale_lanes": removed_lanes,
        }
        con.execute(
            "INSERT INTO daw_requests (project_id, request_id, response_json, created_at_ns) VALUES (?,?,?,?)",
            (pid, req_id, json.dumps(res, separators=(",", ":")), now),
        )
        return res


def stem_split(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    pid = a.get("project_id")
    row, rev = _proj(con, pid)
    proj = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": rev}
    try:
        return sp.split_audio_to_stems(con, proj, a, folder)
    except sp.SamplePrepError as exc:
        raise DawError(exc.code, str(exc)) from None


def audio_import_chunk(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    """Import a browser-decoded stereo/mono PCM WAV in bounded base64 chunks into the project."""
    pid = a.get("project_id")
    upload_id = str(a.get("upload_id") or "").strip()
    req_id = str(a.get("request_id") or "").strip()
    exp = a.get("expected_revision")
    off = a.get("offset", 0)
    b64 = a.get("base64", "")
    done = bool(a.get("done"))
    if not upload_id or len(upload_id) > 64 or not req_id:
        raise DawError("daw.bad_field", "upload_id (<=64 chars) and request_id are required")
    if isinstance(exp, bool) or not isinstance(exp, int) or exp < 1:
        raise DawError("daw.bad_field", "expected_revision must be >= 1")
    if type(off) is not int or off < 0:
        raise DawError("daw.bad_field", "offset must be a non-negative integer")
    try:
        chunk = base64.b64decode(b64, validate=True)
    except Exception:
        raise DawError("daw.bad_field", "Invalid base64 chunk")

    staged_path: Path | None = None
    try:
        with db.tx(con):
            replay = con.execute(
                "SELECT response_json FROM daw_requests WHERE project_id=? AND request_id=?",
                (pid, req_id),
            ).fetchone()
            if replay is not None:
                return json.loads(replay[0])
            row_p, rev = _proj(con, pid)
            if rev != exp:
                raise DawError(
                    "daw.revision_conflict",
                    f"Revision conflict: expected {exp}, current is {rev}",
                    current_revision=rev,
                )
            row_u = con.execute(
                "SELECT data FROM daw_audio_uploads WHERE project_id=? AND upload_id=?",
                (pid, upload_id),
            ).fetchone()
            buf = b"" if (off == 0 or row_u is None) else bytes(row_u[0])
            if off != len(buf):
                raise DawError("daw.bad_offset", f"Expected offset {len(buf)}, got {off}")
            buf = buf + chunk
            if len(buf) > MAX_AUDIO_IMPORT_BYTES:
                raise DawError("daw.too_large", f"Audio upload exceeds {MAX_AUDIO_IMPORT_BYTES} byte limit")

            now = time.time_ns()
            new_rev = rev + 1
            res: dict = {"project_id": pid, "upload_id": upload_id, "next_offset": len(buf), "revision": new_rev, "done": done}
            if not done:
                con.execute(
                    "INSERT OR REPLACE INTO daw_audio_uploads (project_id, upload_id, data) VALUES (?,?,?)",
                    (pid, upload_id, sqlite3.Binary(buf)),
                )
            else:
                con.execute(
                    "DELETE FROM daw_audio_uploads WHERE project_id=? AND upload_id=?",
                    (pid, upload_id),
                )
                import hashlib as _hl
                import re as _re
                proj_key = _hl.sha256(pid.encode("utf-8")).hexdigest()[:16]
                imp_dir = folder / "data" / "outputs" / "imports" / proj_key
                imp_dir.mkdir(parents=True, exist_ok=True)
                raw_name = str(a.get("name") or "Imported Audio").strip()[:80]
                slug = _re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("._-") or "import"
                staged_path = imp_dir / f".stage-{slug}-{uuid.uuid4().hex[:8]}.wav"
                staged_path.write_bytes(buf)
                try:
                    left, right, sr = sp.read_wav_stereo_float(staged_path)
                except sp.SamplePrepError as exc:
                    raise DawError(exc.code, str(exc)) from None
                wav_info = sp.write_wav_stereo_pcm16(staged_path, left, right, sr)
                final_p = imp_dir / f"{slug}-{wav_info['sha256'][:12]}.wav"
                rel_out = final_p.relative_to(folder).as_posix()
                bpm = int(row_p["bpm"])
                actual_bars = round((wav_info["frames"] / float(sr)) / (4.0 * 60.0 / bpm), 4)
                peaks = sp.compute_waveform_peaks(left, right, num_bins=128)
                aref_id = "aref-imp-" + uuid.uuid4().hex[:10]
                role = str(a.get("role") or "other").strip().lower()
                if role not in sp.SAMPLE_ROLES:
                    role = "other"
                aref_rec = {
                    "id": aref_id,
                    "name": raw_name,
                    "role": role,
                    "bpm": bpm,
                    "bars": actual_bars,
                    "relative_path": rel_out,
                    "sha256": wav_info["sha256"],
                    "bytes": wav_info["bytes"],
                    "sample_rate": wav_info["sample_rate"],
                    "channels": wav_info["channels"],
                    "sample_width": wav_info["sample_width"],
                    "duration_s": wav_info["duration_s"],
                    "peaks": peaks,
                    "dsp_applied": ["import"],
                }
                con.execute(
                    "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                    (pid, "audio_refs", aref_id, json.dumps(aref_rec, separators=(",", ":"))),
                )
                track_id = str(a.get("track_id") or "").strip() or None
                start_tick = int(a.get("start_tick") or 0)
                if start_tick < 0 or start_tick > auto_mod.MAX_TIMELINE_TICK:
                    start_tick = 0
                if track_id:
                    has_tr = con.execute(
                        "SELECT 1 FROM daw_records WHERE project_id=? AND section='tracks' AND id=?",
                        (pid, track_id),
                    ).fetchone()
                    if not has_tr:
                        raise DawError("daw.dangling_reference", f"Track {track_id!r} not found")
                    clip_id = "clip-imp-" + uuid.uuid4().hex[:10]
                    clip_len = max(120, int(round(actual_bars * 4 * 480)))
                    clip_rec = {
                        "id": clip_id,
                        "track_id": track_id,
                        "kind": "audio",
                        "name": raw_name,
                        "audio_ref_id": aref_id,
                        "relative_path": rel_out,
                        "start_tick": start_tick,
                        "length_ticks": clip_len,
                        "loop_enabled": False,
                        "gain_db": 0.0,
                        "fade_in_ticks": 0,
                        "fade_out_ticks": 0,
                    }
                    con.execute(
                        "INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                        (pid, "clips", clip_id, json.dumps(clip_rec, separators=(",", ":"))),
                    )
                    res["clip_id"] = clip_id
                    res["track_id"] = track_id
                if not final_p.exists():
                    staged_path.replace(final_p)
                else:
                    staged_path.unlink(missing_ok=True)
                staged_path = None
                res["audio_ref_id"] = aref_id
                res["relative_path"] = rel_out
                res["duration_s"] = wav_info["duration_s"]
                res["bars"] = actual_bars

            con.execute(
                "UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?",
                (new_rev, now, pid),
            )
            db.bump(con, "audio_import_chunk", now)
            con.execute(
                "INSERT INTO daw_requests (project_id, request_id, response_json, created_at_ns) VALUES (?,?,?,?)",
                (pid, req_id, json.dumps(res, separators=(",", ":")), now),
            )
            return res
    finally:
        if staged_path is not None:
            staged_path.unlink(missing_ok=True)


def arrangement_render(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    pid = a.get("project_id")
    proj = _load(con, pid)
    try:
        return arr_render.render_arrangement(folder, proj, a)
    except arr_render.ArrangementRenderError as exc:
        raise DawError(exc.code, str(exc)) from None


def _encode_preview_ogg_opus(path: Path) -> bytes | None:
    """Transcode a WAV deterministically to compact 48 kbps stereo Ogg Opus in RAM (~25x smaller)."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return None
    try:
        proc = subprocess.run(
            [
                ffmpeg_bin, "-hide_banner", "-loglevel", "error",
                "-i", str(path), "-vn",
                "-c:a", "libopus", "-b:a", "48k",
                "-f", "ogg", "-bitexact", "pipe:1",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
        )
        if proc.returncode == 0 and proc.stdout and len(proc.stdout) < path.stat().st_size:
            return proc.stdout
    except Exception:
        return None
    return None


def audio_read(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    pid = a.get("project_id")
    _proj(con, pid)
    aref_id = str(a.get("audio_ref_id") or "").strip() or None
    rel = str(a.get("relative_path") or "").strip() or None
    if not aref_id and not rel:
        raise DawError("daw.bad_field", "audio_ref_id or relative_path is required")
    if aref_id:
        row = con.execute(
            "SELECT record_json FROM daw_records WHERE project_id=? AND section='audio_refs' AND id=?",
            (pid, aref_id),
        ).fetchone()
        if row is None:
            raise DawError("daw.not_found", f"audio_ref {aref_id!r} not found")
        aref = json.loads(row[0])
        rel = str(aref.get("relative_path") or "").strip()
    off = a.get("offset", 0)
    lim = a.get("limit", AUDIO_READ_MAX_CHUNK)
    preview = bool(a.get("preview", False))
    if isinstance(off, bool) or not isinstance(off, int) or off < 0:
        raise DawError("daw.bad_field", "offset must be a non-negative integer")
    if isinstance(lim, bool) or not isinstance(lim, int) or not (1 <= lim <= AUDIO_READ_MAX_CHUNK):
        raise DawError("daw.bad_field", f"limit must be an integer 1..{AUDIO_READ_MAX_CHUNK}")
    try:
        path = sp._checked_data_file(folder, rel or "")
    except sp.SamplePrepError as exc:
        raise DawError(exc.code, str(exc)) from None

    encoding = "raw"
    preview_bytes = _encode_preview_ogg_opus(path) if preview else None
    if preview_bytes is not None:
        encoding = "ogg-opus"
        total = len(preview_bytes)
        if off > total:
            raise DawError("daw.bad_offset", f"offset {off} exceeds preview size {total}")
        chunk = preview_bytes[off : off + lim]
    else:
        total = path.stat().st_size
        if off > total:
            raise DawError("daw.bad_offset", f"offset {off} exceeds file size {total}")
        with path.open("rb") as fh:
            fh.seek(off)
            chunk = fh.read(lim)
    end = off + len(chunk)
    return {
        "project_id": pid,
        "audio_ref_id": aref_id,
        "relative_path": path.relative_to(folder.resolve()).as_posix(),
        "encoding": encoding,
        "total_bytes": total,
        "base64": base64.b64encode(chunk).decode("ascii"),
        "next_offset": end,
        "done": end >= total,
    }


def chord_progression_generate(a: dict) -> dict:
    try:
        return mt.generate_progression(a)
    except mt.MusicTheoryError as exc:
        raise DawError(exc.code, str(exc)) from None


def audio_meter(a: dict, folder: Path, ctx: dict) -> dict:
    ws_dir = ctx.get("workspace_dir") or ctx.get("workspace_root") if isinstance(ctx, dict) else None
    try:
        return am.analyze_wav(folder, a, workspace_dir=ws_dir)
    except am.AudioMeterError as exc:
        raise DawError(exc.code, str(exc)) from None


def _packs(tool: str, a: dict, ctx: dict, con: sqlite3.Connection) -> dict:
    try:
        import packs
    except ImportError:
        raise DawError("daw.packs_missing", "src/packs.py is not installed")
    if tool != "pack_set":
        res = packs.handle(tool, a, ctx, con)
        if isinstance(res, dict) and res.get("ok") is False:
            err = res.get("error") or {}
            raise DawError(str(err.get("code") or "pack.error"), str(err.get("message") or "Pack error"))
    else:
        with db.tx(con):
            res = packs.handle(tool, a, ctx, con)
            if isinstance(res, dict) and res.get("ok") is False:
                err = res.get("error") or {}
                raise DawError(str(err.get("code") or "pack.error"), str(err.get("message") or "Pack error"))
            db.bump(con, "packs", time.time_ns())
    return {k: v for k, v in res.items() if k != "ok"} if isinstance(res, dict) else {}


def _success(res: dict) -> dict:
    result = {"ok": True, **res}
    if len(json.dumps(result)) >= 36000:
        raise DawError("daw.response_too_large", "Response exceeds the size limit")
    return result


def invoke(tool: str, arguments: dict, context: dict) -> dict:
    try:
        a = arguments if isinstance(arguments, dict) else {}
        ro = bool(context.get("read_only"))
        if tool in WRITES and ro:
            raise DawError("daw.read_only", "this call is read-only")
        # Preserve the lexical data directory for link checks. Neither tool uses SQLite.
        if tool == "audio_meter":
            return _success(audio_meter(a, Path(context["db_path"]).parent.parent, context))
        if tool == "chord_progression_generate":
            return _success(chord_progression_generate(a))
        db_path = Path(context["db_path"]).resolve()
        if tool in WRITES and backends.is_c_drive_path(db_path):
            raise DawError("daw.output_failed", "Writes require an app workspace off the system drive")
        folder = db_path.parent.parent
        con = db.connect(context["db_path"], tool not in WRITES)
        try:
            if tool in ("pack_list", "pack_set", "pack_update_plan"):
                res = _packs(tool, a, context, con)
            elif tool == "backend_status":
                res = backend_status(a, folder)
            elif tool in ("midi_render", "sfx_generate", "backend_install", "backend_remove",
                          "overtone_enhance", "ace_flash_render", "groova_render",
                          "sample_prep", "stem_split", "audio_import_chunk", "arrangement_render", "audio_read"):
                res = globals()[tool](con, a, folder)
            elif tool == "ace_flash_plan":
                res = ace_flash_plan(con, a, folder)
            elif tool in (
                "project_list",
                "project_create",
                "project_read",
                "project_edit",
                "midi_import",
                "midi_export",
                "fx_chain_set",
                "automation_set",
                "arrangement_plan",
                "arrangement_apply",
            ):
                res = globals()[tool](con, a)
            else:
                raise DawError("daw.unknown_tool", "unknown tool")
        finally:
            con.close()
        return _success(res)
    except DawError as e:
        return {"ok": False, "error": {"code": e.code, "message": str(e)[:300], **e.extra}}
    except sqlite3.OperationalError as e:
        return {"ok": False, "error": {"code": "daw.not_ready", "message": str(e)[:200]}}
    except Exception as e:
        return {"ok": False, "error": {"code": "daw.internal", "message": str(e)[:200]}}
