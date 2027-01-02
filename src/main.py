"""Rocko DAW backend entrypoint. Exposes invoke(tool, arguments, context)."""
from __future__ import annotations

import base64
from collections import OrderedDict
from functools import lru_cache, partial
from graphlib import CycleError, TopologicalSorter
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
from subprocess import DEVNULL, run as _run_preview
import sys
from threading import Lock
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
import critic  # noqa: E402
import elastic  # noqa: E402
import instruments  # noqa: E402
import master  # noqa: E402
import midi_io  # noqa: E402
import midi_tools  # noqa: E402
import midi_render as mr  # noqa: E402
import music_theory as mt  # noqa: E402
import fx  # noqa: E402
import revise  # noqa: E402
import sample_prep as sp  # noqa: E402
import sfx  # noqa: E402

SECTIONS = ("meta", "tracks", "clips", "notes", "audio_refs", "automation", "markers")
MAX_IMPORT_NOTES = 32000
MAX_IMPORT_RECORD_BYTES = 16_384
MAX_EDITS_PER_CALL = 250
AUDIO_READ_MAX_CHUNK = 25500
MAX_AUDIO_IMPORT_BYTES = 96 * 1024 * 1024
WRITES = frozenset({
    "project_create", "project_edit", "clip_action", "midi_import", "midi_render", "pack_set",
    "sfx_generate", "fx_chain_set", "track_action", "midi_transform",
    "backend_install", "backend_remove", "overtone_enhance", "ace_flash_render", "groova_render",
    "sample_prep", "stem_split", "audio_import_chunk", "automation_set", "arrangement_apply", "arrangement_render",
    "auto_produce",
})


class DawError(backends.BackendError):
    """Keep a shared error base when the host loads this file as rocko_app_entry."""


def _proj(con: sqlite3.Connection, pid: str):
    if not isinstance(pid, str) or not pid.strip():
        raise DawError("daw.bad_field", "project_id is required")
    row = con.execute(
        "SELECT id, name, bpm, revision FROM daw_projects WHERE id=?", (pid,)
    ).fetchone()
    if row is None:
        raise DawError("daw.not_found", f"Project {pid!r} not found")
    return row, int(row["revision"])


def _load(con: sqlite3.Connection, pid: str, *, sections=SECTIONS[1:]) -> dict:
    with db.read_tx(con):
        row, rev = _proj(con, pid)
        out = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": rev}
        for sec in sections:
            rows = con.execute(
                "SELECT record_json FROM daw_records WHERE project_id=? AND section=? ORDER BY id",
                (pid, sec),
            ).fetchall()
            out[sec] = [json.loads(r[0]) for r in rows]
        return out


def _json_size(obj) -> int:
    return len(json.dumps(obj).encode("utf-8"))


def _validate_meta_readback_size(con: sqlite3.Connection, pid: str) -> None:
    """Ensure combined project_read(section='meta') stays safely under the 36,000 B host limit."""
    row = con.execute("SELECT id, name, bpm, revision FROM daw_projects WHERE id=?", (pid,)).fetchone()
    if row is None:
        return
    meta = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": int(row["revision"]) + 1}
    producer_meta = con.execute(
        "SELECT record_json FROM daw_records WHERE project_id=? AND section='meta' AND id='producer'", (pid,)
    ).fetchone()
    if producer_meta:
        meta.update({k: v for k, v in json.loads(producer_meta[0]).items() if k != "id"})
    timeline_meta = con.execute(
        "SELECT record_json FROM daw_records WHERE project_id=? AND section='meta' AND id='timeline'", (pid,)
    ).fetchone()
    if timeline_meta:
        tl = json.loads(timeline_meta[0])
        for key in ("tempo_map", "meter_map", "time_signature"):
            if key in tl:
                meta[key] = tl[key]
    envelope = {
        "ok": True,
        "project_id": pid,
        "section": "meta",
        "revision": int(row["revision"]) + 1,
        "bpm": int(row["bpm"]),
        "name": row["name"],
        "records": [json.dumps(meta)],
        "total": 1,
    }
    if _json_size(envelope) >= 35000:
        raise DawError("daw.response_too_large", "Combined meta/timeline record exceeds the project readback limit")


def _sync_timeline_bpm(con: sqlite3.Connection, pid: str, bpm: int) -> None:
    """Keep an existing meta/timeline record's tick-0 tempo in sync with a project BPM update."""
    saved = con.execute(
        "SELECT record_json FROM daw_records WHERE project_id=? AND section='meta' AND id='timeline'",
        (pid,),
    ).fetchone()
    if not saved:
        return
    timeline = json.loads(saved[0])
    points = timeline.get("tempo_map") or []
    origin = next((point for point in points if point.get("tick") == 0), {"tick": 0, "curve": "step"})
    timeline["bpm"] = int(bpm)
    timeline["tempo_map"] = [dict(origin, bpm=int(bpm)), *(p for p in points if p.get("tick") != 0)]
    _put_record(con, pid, "meta", timeline)
    _validate_meta_readback_size(con, pid)


def _record_json(rec: dict, *, max_bytes: int | None = None) -> str:
    raw = json.dumps(rec, separators=(",", ":"))
    if max_bytes is not None and len(raw.encode("utf-8")) > max_bytes:
        raise DawError("daw.too_large", f"Record exceeds {max_bytes} bytes")
    if _json_size({"ok": True, "records": [raw]}) >= 35000:
        raise DawError("daw.response_too_large", "Record exceeds the project readback limit")
    return raw


def _replay(con, pid, req_id, tool, args):
    canonical = json.dumps(args, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    row = con.execute(
        "SELECT tool, args_sha256, response_json FROM daw_requests WHERE project_id=? AND request_id=?",
        (pid, req_id),
    ).fetchone()
    if row is None:
        return digest, None
    if row[0] != tool or row[1] != digest:
        raise DawError("daw.request_conflict", "request_id already used with a different or unverifiable command")
    return digest, json.loads(row[2])


def _remember(con, pid, req_id, tool, digest, res):
    _success(res)  # Check the complete host envelope before committing this command.
    con.execute(
        "INSERT INTO daw_requests (project_id, request_id, tool, args_sha256, response_json, created_at_ns) "
        "VALUES (?,?,?,?,?,?)",
        (pid, req_id, tool, digest, json.dumps(res, separators=(",", ":")), time.time_ns()),
    )
    db.prune_requests(con, pid)
    return res


def _fill_page(result, key, records):
    remaining = (35950 if key == "projects" else 35999) - _json_size({"ok": True, **result})
    for item in records:
        remaining -= _json_size(item) + (2 if result[key] else 0)
        if remaining < 0 and key == "records" and not result[key] and "name" in result:
            # A long escaped project name can consume the readback margin. Meta always has it.
            remaining += _json_size({"name": result.pop("name")})
        if remaining < 0:
            if not result[key]:
                raise DawError("daw.response_too_large", "A saved record exceeds the response limit")
            break
        result[key].append(item)


def project_list(con: sqlite3.Connection, a: dict) -> dict:
    offset = a.get("offset", 0)
    if type(offset) is not int or not 0 <= offset <= 2**63 - 1:
        raise DawError("daw.bad_field", "offset must be a non-negative integer")
    rows = con.execute(
        "SELECT id, name, revision FROM daw_projects ORDER BY updated_at_ns DESC, id LIMIT 201 OFFSET ?",
        (offset,),
    ).fetchall()
    result = {"projects": []}
    _fill_page(result, "projects", (dict(r) for r in rows[:200]))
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
            producer_meta = con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section='meta' AND id='producer'", (pid,)).fetchone()
            if producer_meta:
                meta.update({k: v for k, v in json.loads(producer_meta[0]).items() if k != "id"})
            timeline_meta = con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section='meta' AND id='timeline'", (pid,)).fetchone()
            if timeline_meta:
                tl = json.loads(timeline_meta[0])
                for key in ("tempo_map", "meter_map", "time_signature"):
                    if key in tl:
                        meta[key] = tl[key]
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


def _tracks_by_id(con, pid):
    rows = con.execute(
        "SELECT id, record_json FROM daw_records WHERE project_id=? AND section='tracks' ORDER BY id", (pid,)
    )
    return {tid: json.loads(raw) for tid, raw in rows}


def _validate_track_record(rec):
    if rec.get("kind", "midi") not in ("midi", "audio", "bus", "aux", "sampler", "master"):
        raise DawError("daw.bad_field", "Unknown track kind")
    for key, low, high in (("gain", 0, 4), ("pan", -1, 1)):
        value = rec.get(key, 0)
        if type(value) not in (int, float) or not low <= value <= high:
            raise DawError("daw.bad_field", f"Track {key} must be a finite number in {low}..{high}")
    for key in ("output_bus_id", "sidechain_source_track_id", "frozen_audio_ref_id"):
        if key in rec and not isinstance(rec[key], str):
            raise DawError("daw.bad_field", f"{key} must be a string")
    if "frozen" in rec and type(rec["frozen"]) is not bool:
        raise DawError("daw.bad_field", "frozen must be a boolean")
    pads = rec.get("drum_pads", [])
    if not isinstance(pads, list) or any(
        not isinstance(p, dict) or type(p.get("note")) is not int or not 0 <= p["note"] <= 127
        or (p.get("audio_ref_id") is not None and not isinstance(p["audio_ref_id"], str))
        for p in pads
    ) or len({p["note"] for p in pads}) != len(pads):
        raise DawError("daw.bad_field", "Drum pads require unique MIDI notes and optional audio reference IDs")
    sends = rec.get("sends", [])
    if not isinstance(sends, list) or len(sends) > 8:
        raise DawError("daw.bad_field", "sends must be a list of at most eight sends")
    for send in sends:
        if (not isinstance(send, dict) or send.keys() != {"bus_id", "level", "pre_fader"}
                or not isinstance(send["bus_id"], str) or not send["bus_id"].strip()
                or type(send["level"]) not in (int, float) or not 0 <= send["level"] <= 1.5
                or type(send["pre_fader"]) is not bool):
            raise DawError("daw.bad_field", "Each send requires bus_id, level 0..1.5 and boolean pre_fader")


def _detect_routing_cycle(tracks_by_id):
    """A bus depends on its inputs. A sidechain receiver depends on its source."""
    graph = TopologicalSorter()
    for tid, track in tracks_by_id.items():
        if track.get("output_bus_id"):
            graph.add(track["output_bus_id"], tid)
        for send in track.get("sends", []):
            graph.add(send["bus_id"], tid)
        if track.get("sidechain_source_track_id"):
            graph.add(tid, track["sidechain_source_track_id"])
    try:
        graph.prepare()
    except CycleError:
        return True
    return False


def _validate_routing(tracks):
    for track in tracks.values():
        source = track.get("sidechain_source_track_id")
        if source and source not in tracks:
            raise DawError("daw.dangling_reference", f"Missing sidechain source {source!r}")
        for send in track.get("sends", []):
            target = send["bus_id"]
            if target not in tracks:
                raise DawError("daw.dangling_reference", f"Missing routing target {target!r}")
            if tracks[target].get("kind") not in ("bus", "aux"):
                raise DawError("daw.bad_field", "Output and send targets must be buses or aux tracks")
        output = track.get("output_bus_id")
        if output and (output in tracks or output.lower() != "master"):
            if output not in tracks:
                raise DawError("daw.dangling_reference", f"Missing routing target {output!r}")
            if tracks[output].get("kind") not in ("bus", "aux", "master"):
                raise DawError("daw.bad_field", "Output and send targets must be buses or aux tracks")
    if _detect_routing_cycle(tracks):
        raise DawError("daw.routing_cycle", "Track routing would create a feedback loop")


def _validate_integrity(con: sqlite3.Connection, pid: str) -> None:
    tracks = _tracks_by_id(con, pid)
    _validate_routing(tracks)
    audio_ref_ids = {
        r[0]
        for r in con.execute(
            "SELECT id FROM daw_records WHERE project_id=? AND section='audio_refs'", (pid,)
        )
    }
    for tid, track in tracks.items():
        refs = [track.get("frozen_audio_ref_id")]
        for p in track.get("drum_pads", []):
            refs.append(p.get("audio_ref_id"))
            for layer in p.get("velocity_layers", ()) or ():
                if isinstance(layer, dict):
                    refs.append(layer.get("audio_ref_id"))
            for rr in p.get("round_robin", ()) or ():
                if isinstance(rr, str):
                    refs.append(rr)
                elif isinstance(rr, dict):
                    refs.append(rr.get("audio_ref_id"))
        for aid in refs:
            if aid and aid not in audio_ref_ids:
                raise DawError("daw.dangling_reference", f"Track {tid!r} references missing audio_ref {aid!r}")
    clip_ids = set()
    for cid, raw in con.execute(
        "SELECT id, record_json FROM daw_records WHERE project_id=? AND section='clips'", (pid,)
    ):
        clip = json.loads(raw)
        if clip.get("track_id") not in tracks:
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
        if lane.get("track_id") not in tracks:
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
        digest, replay = _replay(con, pid, req_id, "project_edit", a)
        if replay is not None:
            return replay
        row, rev = _proj(con, pid)
        if rev != exp:
            raise DawError(
                "daw.revision_conflict",
                f"Revision conflict: expected {exp}, current is {rev}",
                current_revision=rev,
            )
        cur_name = row["name"]
        cur_bpm = int(row["bpm"])
        project_bpm_set = explicit_timeline = False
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
                project_bpm_set |= rid == "project" and rec.get("bpm") is not None
                explicit_timeline |= rid == "timeline"
                con.execute(
                    "UPDATE daw_projects SET name=?, bpm=? WHERE id=?", (cur_name, cur_bpm, pid)
                )
                if rid == "timeline" or any(k in rec for k in ("tempo_map", "meter_map", "time_signature")):
                    import timemap
                    prev_tl = con.execute(
                        "SELECT record_json FROM daw_records WHERE project_id=? AND section='meta' AND id='timeline'",
                        (pid,),
                    ).fetchone()
                    tl_rec = json.loads(prev_tl[0]) if prev_tl else {"id": "timeline"}
                    tl_rec["id"] = "timeline"
                    tl_rec["bpm"] = cur_bpm
                    for key in ("tempo_map", "meter_map", "time_signature"):
                        if key in rec:
                            tl_rec[key] = rec[key]
                    try:
                        tm_check = timemap.TimeMap(
                            bpm=cur_bpm,
                            tempo_map=tl_rec.get("tempo_map") or None,
                            meter_map=tl_rec.get("meter_map") or None,
                        )
                    except ValueError as exc:
                        raise DawError("daw.bad_field", f"Invalid timeline map: {exc}") from None
                    tl_rec["tempo_map"] = tm_check.tempo_events()
                    tl_rec["meter_map"] = tm_check.meter_events()
                    _put_record(con, pid, "meta", tl_rec)
                    _validate_meta_readback_size(con, pid)
            elif op == "put":
                try:
                    rec = json.loads(ed.get("record") or "{}")
                except (ValueError, TypeError):
                    raise DawError("daw.bad_field", "Invalid JSON in edit record") from None
                if not isinstance(rec, dict):
                    raise DawError("daw.bad_field", "record must be JSON object")
                rec["id"] = rid
                if sec == "tracks":
                    _validate_track_record(rec)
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
                _put_record(con, pid, sec, rec)
            else:
                con.execute(
                    "DELETE FROM daw_records WHERE project_id=? AND section=? AND id=?",
                    (pid, sec, rid),
                )
            applied += 1

        # Resolve the whole batch first. An explicit timeline wins in either edit order.
        if project_bpm_set and not explicit_timeline:
            _sync_timeline_bpm(con, pid, cur_bpm)
        _validate_meta_readback_size(con, pid)

        _validate_integrity(con, pid)
        new_rev = rev + 1
        now = time.time_ns()
        con.execute(
            "UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?",
            (new_rev, now, pid),
        )
        db.bump(con, "project_edit", now)
        res = {"project_id": pid, "revision": new_rev, "applied": applied}
        return _remember(con, pid, req_id, "project_edit", digest, res)


def _put_record(con, pid, section, record):
    con.execute(
        "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
        (pid, section, record["id"], _record_json(record)),
    )


def _check_action(con, a, tool):
    pid, req_id, expected = a.get("project_id"), a.get("request_id"), a.get("expected_revision")
    if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128 or type(expected) is not int or expected < 1:
        raise DawError("daw.bad_field", "request_id and a positive expected_revision are required")
    _, rev = _proj(con, pid)
    digest, replay = _replay(con, pid, req_id.strip(), tool, a)
    if replay is None and rev != expected:
        raise DawError("daw.revision_conflict", "Revision conflict", current_revision=rev)
    return rev, digest, replay


def _project_action(con, a, tool, apply):
    with db.tx(con):
        rev, digest, replay = _check_action(con, a, tool)
        if replay is not None:
            return replay
        pid = a["project_id"]
        result = {"project_id": pid, **apply(con, a)}
        if "action" in a:
            result.setdefault("action", a["action"])
        # Bounce edits own their revision and watermark. Export leaves the project unchanged.
        if "revision" not in result:
            result["revision"] = rev + 1
            now = time.time_ns()
            con.execute("UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?", (rev + 1, now, pid))
            db.bump(con, tool, now)
        return _remember(con, pid, a["request_id"].strip(), tool, digest, result)


_TRACK_NOTES = (
    "project_id=? AND section='notes' AND json_extract(record_json,'$.clip_id') IN "
    "(SELECT id FROM daw_records WHERE project_id=? AND section='clips' AND json_extract(record_json,'$.track_id')=?)"
)


def _target_notes(con, pid, *, track_id=None, clip_id=None):
    if track_id is not None:
        condition, args = _TRACK_NOTES, (pid, pid, track_id)
    else:
        condition = "project_id=? AND section='notes' AND json_extract(record_json,'$.clip_id')=?"
        args = (pid, clip_id)
    # Snapshot before inserting copies. Stable ordering also fixes the RNG draw order.
    rows = con.execute("SELECT record_json FROM daw_records WHERE " + condition + " ORDER BY id", args)
    return [json.loads(raw) for (raw,) in rows]


_GENERATIVE_MIDI_ACTIONS = frozenset({
    "generate_chords", "generate_bass", "generate_drums", "generate_motif", "arpeggiate", "cc_ramp",
})


def _transform_target(con, a):
    pid = a["project_id"]
    if ("clip_id" in a) == ("track_id" in a):
        raise DawError("daw.bad_field", "Provide exactly one of clip_id or track_id")
    field, section = ("clip_id", "clips") if "clip_id" in a else ("track_id", "tracks")
    target = a[field]
    if not isinstance(target, str) or not target.strip():
        raise DawError("daw.bad_field", f"{field} must be a nonempty string")
    row = con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section=? AND id=?",
                      (pid, section, target)).fetchone()
    if not row:
        raise DawError("daw.not_found", f"Unknown {field}")
    action = a.get("action")
    params = dict(a)
    if "params_json" in params:
        raw_pj = params.pop("params_json")
        if not isinstance(raw_pj, str) or len(raw_pj) > 16384:
            raise DawError("daw.bad_field", "params_json must be a JSON string")
        try:
            extra = json.loads(raw_pj) if raw_pj else {}
        except ValueError:
            raise DawError("daw.bad_field", "params_json must be a JSON object") from None
        if not isinstance(extra, dict):
            raise DawError("daw.bad_field", "params_json must be a JSON object")
        params.update(extra)
    if action in _GENERATIVE_MIDI_ACTIONS:
        try:
            gen = midi_tools.generate_midi(action, params)
        except midi_tools.MidiToolsError as exc:
            raise DawError(exc.code, str(exc)) from None
        gen_notes = gen.get("notes") or []
        gen_cc = gen.get("cc_events") or []
        if section == "clips":
            clip = json.loads(row[0])
            cid = clip["id"]
        else:
            max_end = max((n["start_tick"] + n["length_ticks"] for n in gen_notes), default=1920)
            cid = "clip-" + uuid.uuid4().hex[:10]
            clip = {
                "id": cid,
                "track_id": target,
                "kind": "midi",
                "name": str(params.get("name") or action.replace("_", " ").title())[:80],
                "start_tick": int(params.get("start_tick") or 0),
                "length_ticks": max(1920, max_end),
            }
        if gen_notes:
            end_need = max(n["start_tick"] + n["length_ticks"] for n in gen_notes)
            clip["length_ticks"] = max(int(clip.get("length_ticks") or 1920), end_need)
        if gen_cc:
            existing_cc = list(clip.get("cc_events") or [])
            existing_cc.extend(gen_cc)
            existing_cc.sort(key=lambda ev: (int(ev["tick"]), int(ev["cc"])))
            clip["cc_events"] = existing_cc
        try:
            clip = auto_mod.validate_clip_record(clip)
        except ValueError as exc:
            raise DawError("daw.bad_field", str(exc)) from None
        _put_record(con, pid, "clips", clip)
        for idx, note in enumerate(gen_notes):
            nid = f"n-{cid}-{uuid.uuid4().hex[:8]}-{idx}"
            _put_record(con, pid, "notes", {"id": nid, "clip_id": cid, **note})
        return {
            "clip_id": cid,
            "notes_modified": len(gen_notes),
            "cc_events_added": len(gen_cc),
        }
    notes = _target_notes(con, pid, track_id=a.get("track_id"), clip_id=a.get("clip_id"))
    bounds = {}
    if action in ("quantize", "humanize", "apply_groove"):
        rows = con.execute("SELECT id, record_json FROM daw_records WHERE project_id=? AND section='clips'", (pid,))
        for cid, raw in rows:
            clip = json.loads(raw)
            length = clip.get("length_ticks") or 0
            offset = clip.get("offset_ticks") or 0
            if length > 0:
                bounds[cid] = (offset, offset + length)
    try:
        updated = midi_tools.transform_notes(notes, action, params, clip_bounds=bounds)
    except midi_tools.MidiToolsError as exc:
        raise DawError(exc.code, str(exc)) from None
    modified = 0
    for old, new in zip(notes, updated):
        if old != new:
            _put_record(con, pid, "notes", new)
            modified += 1
    return {"notes_modified": modified}


def midi_transform(con: sqlite3.Connection, a: dict) -> dict:
    return _project_action(con, a, "midi_transform", _transform_target)


def _track_name(name):
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
        raise DawError("daw.bad_field", "name must be 1..80 characters")
    return name.strip()


def _new_bus(con, pid, a):
    kind = a.get("kind", "bus")
    defaults = {"bus": ("Bus", "#38bdf8"), "aux": ("Aux", "#a78bfa"), "sampler": ("Drum Rack", "#f59e0b")}
    if not isinstance(kind, str) or kind not in defaults:
        raise DawError("daw.bad_field", "kind must be bus, aux or sampler")
    name, color = defaults[kind]
    track = {
        "id": "t-" + uuid.uuid4().hex, "kind": kind, "name": _track_name(a.get("name", name)),
        "color": color, "gain": 1.0, "pan": 0.0, "mute": False, "solo": False, "fx_chain": [],
    }
    if kind == "aux":
        track["fx_chain"] = _fx_chain([{"type": "reverb", "params": {"wet": 1.0}}])
    elif kind == "sampler":
        rows = con.execute(
            "SELECT id, json_extract(record_json,'$.role') AS role FROM daw_records "
            "WHERE project_id=? AND section='audio_refs' ORDER BY id", (pid,)
        )
        track["voice"] = "drums"
        track["drum_pads"] = midi_tools.build_default_drum_pads([dict(row) for row in rows])
    return track


def _duplicate_track(con, pid, source):
    tid = source["id"]
    new_id = "t-" + uuid.uuid4().hex
    name = str(source.get("name") or "Track")[:75] + " Copy"
    clip_ids = {}
    rows = con.execute(
        "SELECT section, record_json FROM daw_records WHERE project_id=? AND section IN ('clips','automation') "
        "AND json_extract(record_json,'$.track_id')=?", (pid, tid),
    ).fetchall()
    for section, raw in rows:
        rec = json.loads(raw)
        if section == "clips":
            rec_id = "clip-" + uuid.uuid4().hex
            clip_ids[rec["id"]] = rec_id
        else:
            rec_id = auto_mod.deterministic_lane_id(new_id, rec["param"])
        _put_record(con, pid, section, {**rec, "id": rec_id, "track_id": new_id})
    for note in _target_notes(con, pid, track_id=tid):
        note.update(id="n-" + uuid.uuid4().hex, clip_id=clip_ids[note["clip_id"]])
        _put_record(con, pid, "notes", note)
    return {**source, "id": new_id, "name": name}


def _delete_track(con, pid, tid, remaining):
    con.execute("DELETE FROM daw_records WHERE " + _TRACK_NOTES, (pid, pid, tid))
    con.execute(
        "DELETE FROM daw_records WHERE project_id=? AND section IN ('clips','automation') "
        "AND json_extract(record_json,'$.track_id')=?", (pid, tid),
    )
    con.execute("DELETE FROM daw_midi_uploads WHERE project_id=? AND track_id=?", (pid, tid))
    con.execute("DELETE FROM daw_records WHERE project_id=? AND section='tracks' AND id=?", (pid, tid))
    for track in remaining:
        for key in ("output_bus_id", "sidechain_source_track_id"):
            if track.get(key) == tid:
                del track[key]
        if "sends" in track:
            track["sends"] = [s for s in track["sends"] if s["bus_id"] != tid]


def _edit_tracks(con, a):
    pid, tid, action = a["project_id"], a.get("track_id"), a.get("action")
    tracks = _tracks_by_id(con, pid)
    if action != "create_bus":
        if not isinstance(tid, str) or not tid.strip():
            raise DawError("daw.bad_field", "track_id is required")
        if tid not in tracks:
            raise DawError("daw.not_found", "Unknown track_id")
        track = tracks[tid]
    if action in ("rename", "set_routing"):
        if action == "rename":
            track["name"] = _track_name(a.get("name"))
        else:
            fields = ("output_bus_id", "sends", "sidechain_source_track_id")
            if not any(k in a for k in fields):
                raise DawError("daw.bad_field", "Provide at least one routing field")
            for key in fields:
                if key in a:
                    if key != "sends" and a[key] == "":
                        track.pop(key, None)
                    else:
                        track[key] = a[key]
            _validate_track_record(track)
            _validate_routing(tracks)
        _put_record(con, pid, "tracks", track)
        return {"track_id": tid}

    ordered = sorted(tracks.values(), key=lambda t: t["order"] if type(t.get("order")) is int else 0)
    if action == "create_bus":
        track = _new_bus(con, pid, a)
        ordered.append(track)
        tid = track["id"]
    elif action == "duplicate":
        copy = _duplicate_track(con, pid, track)
        ordered.insert(ordered.index(track) + 1, copy)
        tid = copy["id"]
    elif action == "delete":
        ordered.remove(track)
        _delete_track(con, pid, tid, ordered)
    elif action == "reorder":
        order = a.get("order")
        if type(order) is not int or not 0 <= order < len(ordered):
            raise DawError("daw.bad_field", "order must be a valid zero-based track index")
        ordered.remove(track)
        ordered.insert(order, track)
    else:
        raise DawError("daw.bad_field", "Invalid track action")
    for index, rec in enumerate(ordered):
        _put_record(con, pid, "tracks", {**rec, "order": index})
    return {"track_id": tid}


def _bounce_action(con, a, *, folder):
    try:
        import bounce as bounce_mod
    except ModuleNotFoundError as exc:
        if exc.name != "bounce":
            raise
        raise DawError("daw.not_ready", "Track rendering is unavailable in this installation") from None
    action, tid = a["action"], a.get("track_id")
    if action != "export_stems" and (not isinstance(tid, str) or not tid.strip()):
        raise DawError("daw.bad_field", "track_id is required")
    project = _load(con, a["project_id"], sections=SECTIONS)
    try:
        if action == "freeze":
            return bounce_mod.freeze_track(folder, con, project, tid)
        if action == "unfreeze":
            return bounce_mod.unfreeze_track(con, project, tid)
        if action == "bounce_in_place":
            return bounce_mod.bounce_track_in_place(folder, con, project, tid)
        return bounce_mod.export_stems(folder, project, a)
    except bounce_mod.BounceError as exc:
        raise DawError(exc.code, str(exc)) from None


def track_action(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    apply = _edit_tracks
    if a.get("action") in ("freeze", "unfreeze", "bounce_in_place", "export_stems"):
        apply = partial(_bounce_action, folder=folder)
    return _project_action(con, a, "track_action", apply)


def _copy_or_split_notes(con, pid, clip, right, cut):
    cid, new_id = clip["id"], right["id"]
    # Snapshot before moving rows or inserting copies into the same table.
    rows = con.execute(
        "SELECT record_json FROM daw_records WHERE project_id=? AND section='notes' "
        "AND json_extract(record_json, '$.clip_id')=?", (pid, cid),
    ).fetchall()
    notes = [json.loads(raw) for (raw,) in rows]
    period = None
    if cut is not None and clip.get("loop_enabled") and notes:
        period = clip.get("loop_length_ticks")
        if not period:
            # Match the implicit whole-bar period used by MIDI export and the renderer.
            end = max(n.get("start_tick", 0) + n.get("length_ticks", 480) for n in notes)
            period = max(1920, ((end + 1919) // 1920) * 1920)
            clip["loop_length_ticks"] = right["loop_length_ticks"] = period
    affected = 0
    for note in notes:
        if cut is None:
            note["id"] = "n-" + uuid.uuid4().hex
        else:
            start = note.get("start_tick", 0)
            length = note.get("length_ticks", 480)
            if type(start) is not int or type(length) is not int or length <= 0:
                raise DawError("daw.bad_field", "Invalid MIDI note timing")
            end = start + length
            if period and cut + right["length_ticks"] > period:
                # Rotate the loop pattern without expanding long repetitions into millions of notes.
                # The left clip still needs its original pattern for any earlier full cycles.
                if start < cut:
                    if cut < period and end > cut:
                        _put_record(con, pid, "notes", {**note, "length_ticks": cut - start})
                    note["id"] = "n-" + uuid.uuid4().hex
                phase = (start - cut) % period
                until_wrap = period - phase
                if length > until_wrap:
                    _put_record(con, pid, "notes", {
                        **note, "id": "n-" + uuid.uuid4().hex, "clip_id": new_id,
                        "start_tick": 0, "length_ticks": length - until_wrap,
                    })
                note.update(clip_id=new_id, start_tick=phase, length_ticks=min(length, until_wrap))
                _put_record(con, pid, "notes", note)
                affected += 1
                continue
            if end <= cut:
                continue
            if start < cut:
                _put_record(con, pid, "notes", {**note, "length_ticks": cut - start})
                note["id"] = "n-" + uuid.uuid4().hex
                note["length_ticks"] = end - cut
            note["start_tick"] = max(0, start - cut)
        note["clip_id"] = new_id
        _put_record(con, pid, "notes", note)
        affected += 1
    return affected


def clip_action(con: sqlite3.Connection, a: dict) -> dict:
    pid = a.get("project_id")
    req_id = str(a.get("request_id") or "").strip()
    exp = a.get("expected_revision")
    action = a.get("action")
    if not req_id or type(exp) is not int or exp < 1:
        raise DawError("daw.bad_field", "request_id and a positive expected_revision are required")
    with db.tx(con):
        digest, replay = _replay(con, pid, req_id, "clip_action", a)
        if replay is not None:
            return replay
        _, rev = _proj(con, pid)
        if rev != exp:
            raise DawError("daw.revision_conflict", "Revision conflict", current_revision=rev)
        if action not in ("delete", "duplicate", "split", "clear_track_notes"):
            raise DawError("daw.bad_field", "Invalid clip action")
        clear = action == "clear_track_notes"
        field = "track_id" if clear else "clip_id"
        target = a.get(field)
        if not isinstance(target, str) or not target.strip():
            raise DawError("daw.bad_field", f"{field} is required")
        row = con.execute(
            "SELECT record_json FROM daw_records WHERE project_id=? AND section=? AND id=?",
            (pid, "tracks" if clear else "clips", target),
        ).fetchone()
        if row is None:
            raise DawError("daw.not_found", f"Unknown {field}")
        res = {"project_id": pid, "revision": rev + 1, "action": action, field: target}
        if clear:
            affected = con.execute("DELETE FROM daw_records WHERE " + _TRACK_NOTES, (pid, pid, target)).rowcount
        elif action == "delete":
            affected = con.execute(
                "DELETE FROM daw_records WHERE project_id=? AND section='notes' "
                "AND json_extract(record_json,'$.clip_id')=?", (pid, target),
            ).rowcount
            con.execute("DELETE FROM daw_records WHERE project_id=? AND section='clips' AND id=?", (pid, target))
        else:
            clip = json.loads(row[0])
            start = clip.get("start_tick") or 0
            length = clip.get("length_ticks") or 1920
            new_id = "clip-" + uuid.uuid4().hex
            right = {**clip, "id": new_id, "start_tick": start + length}
            note_cut = None
            if action == "split":
                tick = a.get("split_tick")
                if type(tick) is not int or not start < tick < start + length:
                    raise DawError("daw.bad_field", "split_tick must be inside the clip")
                cut = tick - start
                right.update(start_tick=tick, length_ticks=length - cut)
                clip["length_ticks"] = cut
                offset = clip.get("offset_ticks") or 0
                src_cut = offset + cut
                if clip.get("kind") == "audio" or clip.get("audio_ref_id") or clip.get("relative_path"):
                    if clip.get("loop_enabled") and clip.get("loop_length_ticks"):
                        src_cut %= clip["loop_length_ticks"]
                    right.update(offset_ticks=src_cut, fade_in_ticks=0)
                    clip["fade_out_ticks"] = 0
                    note_cut = cut
                elif offset and clip.get("loop_enabled") and src_cut <= auto_mod.MAX_TIMELINE_TICK:
                    # Keep the source pattern intact across repeated sustains. Rotating it
                    # at a trim would retrigger a crossing gate on every subsequent loop.
                    right["offset_ticks"] = src_cut
                else:
                    # Left notes retain source coordinates. Rebase right notes exactly once.
                    note_cut = src_cut
                    right["offset_ticks"] = 0
            affected = _copy_or_split_notes(con, pid, clip, right, note_cut)
            if action == "split":
                _put_record(con, pid, "clips", clip)
            try:
                _put_record(con, pid, "clips", auto_mod.validate_clip_record(right))
            except ValueError as exc:
                raise DawError("daw.bad_field", str(exc)) from None
            res["clip_id"] = new_id
        res["notes_affected"] = affected
        now = time.time_ns()
        con.execute("UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?", (rev + 1, now, pid))
        db.bump(con, "clip_action", now)
        return _remember(con, pid, req_id, "clip_action", digest, res)


def _unpack_fx_chain(raw_chain, raw_chain_json=None):
    if raw_chain is None and raw_chain_json is not None:
        if not isinstance(raw_chain_json, str):
            raise DawError("daw.bad_field", "chain_json must be a JSON string")
        try:
            raw_chain = json.loads(raw_chain_json)
        except ValueError:
            raise DawError("daw.bad_field", "chain_json must be valid JSON") from None
    if not isinstance(raw_chain, list):
        return raw_chain
    unpacked = []
    for effect in raw_chain:
        if not isinstance(effect, dict):
            unpacked.append(effect)
            continue
        item = dict(effect)
        kind = item.get("type")
        params = item.get("params")
        if (
            isinstance(params, dict)
            and "params_json" in params
            and kind not in ("eq_pro", "vst3_plugin")
        ):
            raw_pj = params.get("params_json")
            if len(params) > 1 or not isinstance(raw_pj, str) or len(raw_pj) > fx.MAX_TEXT:
                raise DawError("daw.bad_field", f"{kind} takes either params or a params_json string")
            try:
                parsed = json.loads(raw_pj) if raw_pj else {}
            except ValueError:
                raise DawError("daw.bad_field", f"{kind}.params_json must be a JSON object") from None
            if not isinstance(parsed, dict):
                raise DawError("daw.bad_field", f"{kind}.params_json must be a JSON object")
            item["params"] = parsed
        unpacked.append(item)
    return unpacked


def _fx_chain(chain, chain_json=None):
    try:
        return fx.normalize(_unpack_fx_chain(chain, chain_json))
    except ValueError as exc:
        raise DawError("daw.bad_field", str(exc)) from None


def fx_chain_set(con: sqlite3.Connection, a: dict) -> dict:
    pid, tid = a.get("project_id"), a.get("track_id")
    expected = a.get("expected_revision")
    if not isinstance(tid, str) or not 1 <= len(tid) <= 120:
        raise DawError("daw.bad_field", "track_id must be 1..120 characters")
    if type(expected) is not int or expected < 1:
        raise DawError("daw.bad_field", "expected_revision must be >= 1")
    chain = _fx_chain(a.get("chain"), a.get("chain_json"))
    with db.tx(con):
        _, rev = _proj(con, pid)
        if expected != rev:
            raise DawError("daw.revision_conflict", f"Revision conflict: expected {expected}, current is {rev}",
                           current_revision=rev)
        row = con.execute(
            "SELECT record_json FROM daw_records WHERE project_id=? AND section='tracks' AND id=?", (pid, tid)
        ).fetchone()
        if row is None:
            if tid == master.MASTER_ID:
                track = {"id": master.MASTER_ID, "name": "Master", "kind": "master", "gain": 1.0, "pan": 0.0, "fx_chain": chain}
                con.execute(
                    "INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                    (pid, "tracks", tid, _record_json(track)),
                )
            else:
                raise DawError("daw.dangling_reference", "Track not found")
        else:
            track = json.loads(row[0])
            track["fx_chain"] = chain
            con.execute(
                "UPDATE daw_records SET record_json=? WHERE project_id=? AND section='tracks' AND id=?",
                (_record_json(track), pid, tid),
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


def _midi_import_clips(base: dict, notes):
    """Keep all notes on the first clip and spill expression onto aligned clips.

    Compact JSON uses ASCII escapes. Count each array entry and its punctuation
    once, then check the complete encoded record again at insertion.
    """
    clip = dict(base)
    size = len(_record_json(clip))
    index = 1
    for key in ("cc_events", "pitch_bend", "aftertouch"):
        for event in getattr(notes, key, ()):
            event_size = len(json.dumps(event, separators=(",", ":")))
            # A new field adds ,"key":[] around the first event, later entries just a comma.
            extra = event_size + (1 if key in clip else len(key) + 6)
            if size + extra > MAX_IMPORT_RECORD_BYTES:
                yield clip
                index += 1
                clip = dict(base, id=f"{base['id']}-{index:04d}", name=f"MIDI expression {index}")
                size = len(_record_json(clip))
                extra = event_size + len(key) + 6
            clip.setdefault(key, []).append(event)
            size += extra
    yield clip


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
        digest, replay = _replay(con, pid, req_id, "midi_import", a)
        if replay is not None:
            return replay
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
            for key in ("cc_events", "pitch_bend", "aftertouch"):
                events = getattr(notes, key, None)
                if events:
                    max_end = max(max_end, events[-1]["tick"])
            if max_end > auto_mod.MAX_TIMELINE_TICK:
                raise DawError("daw.too_large", "MIDI import exceeds the project timeline")
            clip = {
                "id": clip_id,
                "track_id": track_id,
                "start_tick": 0,
                "length_ticks": max(1920, max_end),
                "name": "Imported MIDI",
            }
            for count, part in enumerate(_midi_import_clips(clip, notes), 1):
                con.execute(
                    "INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                    (pid, "clips", part["id"], _record_json(part, max_bytes=MAX_IMPORT_RECORD_BYTES)),
                )
            if count > 1:
                res["clips_imported"] = count
                res["warnings"] = [f"Dense MIDI expression preserved across {count} aligned clips. "
                                   "Move these clips together to keep controllers in sync."]
            for idx, n in enumerate(notes):
                nid = f"n-{clip_id}-{idx}"
                nrec = {"id": nid, "clip_id": clip_id, **n}
                con.execute(
                    "INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                    (pid, "notes", nid, _record_json(nrec, max_bytes=MAX_IMPORT_RECORD_BYTES)),
                )
            res["clip_id"] = clip_id
            res["notes_imported"] = len(notes)

        con.execute(
            "UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?",
            (new_rev, now, pid),
        )
        db.bump(con, "midi_import", now)
        return _remember(con, pid, req_id, "midi_import", digest, res)


def midi_export(con: sqlite3.Connection, a: dict) -> dict:
    pid = a.get("project_id")
    off = a.get("offset", 0)
    if type(off) is not int or off < 0:
        raise DawError("daw.bad_field", "offset must be a non-negative integer")
    try:
        project = _load(con, pid, sections=SECTIONS)  # Includes revision & timeline meta in the same read transaction.
        rev = project["revision"]
        data = midi_io.build(project)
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
    proj = _load(con, pid, sections=SECTIONS)
    rev = proj["revision"]
    renders = folder / "data" / "renders"
    paths = (renders, *(renders / f"{pid}-r{rev}.{suffix}" for suffix in ("mid", "wav")))
    if any(backends.is_c_drive_path(path) for path in paths):
        raise DawError("daw.output_failed", "Render outputs require a non-system drive")
    engine = str(a.get("engine") or "fluidsynth")
    try:
        return mr.render(folder, pid, rev, None, engine=engine, project=proj)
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
        result = backends.overtone_enhance(con, proj, a, folder)
        _warm_preview_cache(folder, folder / result["relative_path"], result["sha256"])
        return result
    except backends.BackendError as exc:
        raise DawError(exc.code, str(exc), **exc.extra) from None


def ace_flash_render(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    pid = a.get("project_id")
    row, rev = _proj(con, pid)
    proj = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": rev}
    try:
        result = backends.ace_flash_render(con, proj, a, folder)
        _warm_preview_cache(folder, folder / result["relative_path"], result["sha256"])
        return result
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
        result = sp.prepare_sample(con, proj, a, folder)
        _warm_preview_cache(folder, folder / result["relative_path"], result["sha256"])
        return result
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
            if ex_id == lane_id and ex_lane.get("track_id") != tid:
                raise DawError("daw.bad_field", "lane_id belongs to a different track")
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
        digest, replay = _replay(con, pid, req_id, "arrangement_apply", a)
        if replay is not None:
            return replay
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
            _sync_timeline_bpm(con, pid, new_bpm)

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
                if ex_lane.get("generated") is True and str(ex_lane.get("track_id", "")).startswith("t-arr-"):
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
                old = json.loads(prev[0])
                for key in ("gain", "pan", "mute", "solo", "name", "fx_chain"):
                    if key in old:
                        rec[key] = old[key]
            _put_record(con, pid, "tracks", rec)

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
        import genres as genre_mod
        import producer
        old_meta = con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section='meta' AND id='producer'",(pid,)).fetchone()
        old_provenance = json.loads(old_meta[0]).get("provenance",{}) if old_meta else {}
        previous = old_provenance.get("revisions",[])
        brief = plan["musical_brief"]
        style = (
            plan["genre"]
            if plan["genre"] in producer.STYLE_TEMPLATES or plan["genre"] in genre_mod.GENRE_PACKS
            else "dark_minimal_techno"
        )
        provenance = producer._provenance(a.get("prompt") or old_provenance.get("brief", ""),brief,previous)
        provenance["decisions"].append(f"Long-form arrangement: {plan['total_bars']} bars")
        _put_record(con,pid,"meta",{"id":"producer","style":style,"musical_brief":brief,"provenance":provenance})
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
        return _remember(con, pid, req_id, "arrangement_apply", digest, res)


def stem_split(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    deadline = time.monotonic() + 240
    pid = a.get("project_id")
    row, rev = _proj(con, pid)
    proj = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": rev}
    try:
        try:
            import separation
        except ImportError:
            result = sp.split_audio_to_stems(con, proj, a, folder, deadline=deadline)
            result["separator_used"] = "instant_dsp"
        else:
            try:
                result = separation.separate_audio(folder, con, proj, a, deadline=deadline)
            except separation.SeparationError as exc:
                raise DawError(exc.code, str(exc)) from None
        for stem in result["stems"]:
            digest = stem.pop("sha256", None)
            if digest:
                _warm_preview_cache(folder, folder / stem["relative_path"], digest, deadline=deadline)
        return result
    except sp.SamplePrepError as exc:
        raise DawError(exc.code, str(exc)) from None


def _undo_append(path: Path, offset: int) -> None:
    if not offset:
        path.unlink(missing_ok=True)
    else:
        with path.open("r+b") as fh:
            fh.truncate(offset)


def audio_import_chunk(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    """Serialize file appends with the SQLite writer lock. Only the final chunk edits the project."""
    pid = a.get("project_id")
    upload_id = str(a.get("upload_id") or "").strip()
    req_id = str(a.get("request_id") or "").strip()
    exp = a.get("expected_revision")
    off = a.get("offset", 0)
    done = a.get("done", False)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", upload_id) or not req_id:
        raise DawError("daw.bad_field", "A safe upload_id (<=64 chars) and request_id are required")
    if type(off) is not int or off < 0 or type(done) is not bool:
        raise DawError("daw.bad_field", "Invalid offset or done flag")
    if done and (type(exp) is not int or exp < 1):
        raise DawError("daw.bad_field", "expected_revision must be >= 1")
    try:
        chunk = base64.b64decode(a.get("base64", ""), validate=True)
    except (ValueError, TypeError):
        raise DawError("daw.bad_field", "Invalid base64 chunk") from None

    with db.tx(con) as rollback:
        digest, replay = _replay(con, pid, req_id, "audio_import_chunk", a)
        if replay is not None:
            return replay
        row_p, rev = _proj(con, pid)
        if done and rev != exp:
            raise DawError("daw.revision_conflict", "Revision conflict", current_revision=rev)
        proj_key = hashlib.sha256(pid.encode("utf-8")).hexdigest()[:16]
        uploads = folder / "data" / "jobs" / ".uploads"
        part = uploads / f"{proj_key}_{upload_id}.wav.part"
        backends._assert_no_symlinks(folder / "data", part, "audio staging path")
        uploads.mkdir(parents=True, exist_ok=True)
        size = part.stat().st_size if part.exists() else 0
        if off != size:
            raise DawError("daw.bad_offset", f"Expected offset {size}, got {off}")
        end = off + len(chunk)
        if end > MAX_AUDIO_IMPORT_BYTES:
            raise DawError("daw.too_large", f"Audio upload exceeds {MAX_AUDIO_IMPORT_BYTES} byte limit")
        with part.open("ab") as fh:
            rollback.callback(_undo_append, part, off)
            fh.write(chunk)
        res = {"project_id": pid, "upload_id": upload_id, "next_offset": end, "revision": rev, "done": done}
        if not done:
            return _remember(con, pid, req_id, "audio_import_chunk", digest, res)

        imp_dir = folder / "data" / "outputs" / "imports" / proj_key
        backends._assert_no_symlinks(folder / "data", imp_dir, "audio import directory")
        imp_dir.mkdir(parents=True, exist_ok=True)
        raw_name = str(a.get("name") or "Imported Audio").strip()[:80]
        slug = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("._-") or "import"
        staged_path = imp_dir / f".stage-{uuid.uuid4().hex}.wav"
        rollback.callback(staged_path.unlink, missing_ok=True)
        try:
            wav_info, peaks = sp.convert_import(part, staged_path, MAX_AUDIO_IMPORT_BYTES)
        except sp.SamplePrepError as exc:
            raise DawError(exc.code, str(exc)) from None
        sr = wav_info["sample_rate"]
        final_p = imp_dir / f"{slug}-{wav_info['sha256'][:12]}.wav"
        rel_out = final_p.relative_to(folder).as_posix()
        bpm = int(row_p["bpm"])
        actual_bars = round((wav_info["frames"] / float(sr)) / (4.0 * 60.0 / bpm), 4)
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
        backends._assert_no_symlinks(imp_dir, final_p, "imported WAV")
        if not final_p.exists():
            staged_path.replace(final_p)
            rollback.callback(final_p.unlink, missing_ok=True)
        else:
            staged_path.unlink()
        res.update(audio_ref_id=aref_id, relative_path=rel_out, duration_s=wav_info["duration_s"],
                   bars=actual_bars, revision=rev + 1)
        now = time.time_ns()
        con.execute("UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?", (rev + 1, now, pid))
        db.bump(con, "audio_import_chunk", now)
        _remember(con, pid, req_id, "audio_import_chunk", digest, res)
        # Release the upload ID while locked. A failed COMMIT restores the original prefix.
        completed = uploads / f".finished-{uuid.uuid4().hex}.wav.part"
        part.rename(completed)
        rollback.callback(completed.rename, part)
    try:
        completed.unlink(missing_ok=True)
    except OSError:
        pass  # The upload sweeper retries locked files.
    _warm_preview_cache(folder, final_p, wav_info["sha256"])
    return res


def arrangement_render(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    pid = a.get("project_id")
    proj = _load(con, pid, sections=SECTIONS)
    try:
        result = arr_render.render_arrangement(folder, proj, a)
        if result.get("done") and result.get("relative_path"):
            path = _render_read_path(folder, result["relative_path"])
            result["file_size_bytes"] = path.stat().st_size
            result["resolved_path"] = str(path.resolve())
        return result
    except arr_render.ArrangementRenderError as exc:
        raise DawError(exc.code, str(exc)) from None


def audio_elastic(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    pid = a.get("project_id")
    row, rev = _proj(con, pid)
    proj = {"id": row["id"], "name": row["name"], "bpm": int(row["bpm"]), "revision": rev}
    try:
        result = elastic.elastic_action(folder, con, proj, a)
        if result.get("relative_path") and result.get("audio_ref_id"):
            ref_path = folder / result["relative_path"]
            if ref_path.is_file():
                with ref_path.open("rb") as fh:
                    _warm_preview_cache(folder, ref_path, hashlib.file_digest(fh, "sha256").hexdigest())
        return result
    except elastic.ElasticError as exc:
        raise DawError(exc.code, str(exc), **exc.extra) from None


def instrument_action(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    payload = dict(a)
    if "params_json" in payload:
        raw = payload.pop("params_json")
        if not isinstance(raw, str) or len(raw) > 16384:
            raise DawError("daw.bad_field", "params_json must be a JSON string")
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            raise DawError("daw.bad_field", "params_json must be a JSON object") from None
        if not isinstance(parsed, dict):
            raise DawError("daw.bad_field", "params_json must be a JSON object")
        payload["params"] = parsed
    if "pad_json" in payload:
        raw = payload.pop("pad_json")
        if not isinstance(raw, str) or len(raw) > 16384:
            raise DawError("daw.bad_field", "pad_json must be a JSON string")
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            raise DawError("daw.bad_field", "pad_json must be a JSON object") from None
        if not isinstance(parsed, dict):
            raise DawError("daw.bad_field", "pad_json must be a JSON object")
        payload["pad"] = parsed
    try:
        res = instruments.instrument_action(folder, con, None, payload)
    except backends.BackendError as exc:
        raise DawError(exc.code, str(exc), **exc.extra) from None
    if payload.get("action") in ("install_pack", "remove_pack"):
        with db.tx(con):
            db.bump(con, f"instrument_action:{payload['action']}", time.time_ns())
    return {k: v for k, v in res.items() if k != "ok"} if isinstance(res, dict) else res


def master_action(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    payload = dict(a)
    if payload.get("action") == "set_chain" and ("chain" in payload or "chain_json" in payload):
        payload["chain"] = _unpack_fx_chain(payload.get("chain"), payload.pop("chain_json", None))
    try:
        return master.master_action(folder, con, None, payload)
    except master.MasterError as exc:
        raise DawError(exc.code, str(exc), **exc.extra) from None


def ai_critic(con: sqlite3.Connection, a: dict, folder: Path, *, ro: bool = False) -> dict:
    try:
        if a.get("action") == "align_lyrics":
            pid = a.get("project_id")
            rel = a.get("relative_path") or a.get("wav_path")
            rid = a.get("audio_ref_id")
            if rid:
                if not pid:
                    raise DawError("daw.bad_field", "project_id is required when audio_ref_id is given")
                row = con.execute(
                    "SELECT record_json FROM daw_records WHERE project_id=? AND section='audio_refs' AND id=?",
                    (pid, rid),
                ).fetchone()
                if row is None:
                    raise DawError("daw.not_found", f"Audio reference {rid!r} not found")
                rel = json.loads(row[0]).get("relative_path")
            if not rel:
                raise DawError("daw.bad_field", "wav_path, relative_path, or audio_ref_id is required")
            path = am.resolve_meter_wav_path(folder, str(rel))[0]
            return backends.align_vocals_lyrics(
                folder,
                path,
                str(a.get("lyrics") or ""),
                language=str(a.get("language") or "en"),
            )
        return critic.critic_action(folder, con, None, {**a, "read_only": ro})
    except backends.BackendError as exc:
        raise DawError(exc.code, str(exc), **exc.extra) from None
    except am.AudioMeterError as exc:
        raise DawError(exc.code, str(exc)) from None


def auto_produce(con: sqlite3.Connection, a: dict, folder: Path) -> dict:
    try:
        return revise.auto_produce(folder, con, None, a)
    except backends.BackendError as exc:
        raise DawError(exc.code, str(exc), **exc.extra) from None


def _encode_preview_ogg_opus(path: Path, folder: Path, *, deadline=None) -> bytes | None:
    """Transcode a WAV deterministically to compact 48 kbps stereo Ogg Opus in RAM (~25x smaller)."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return None
    try:
        env = backends.runtime_tmp_env(folder, create_dirs=False)[0]
        timeout = 60 if deadline is None else min(60, deadline - time.monotonic())
        if timeout <= 0:
            return None
        proc = _run_preview(
            [
                ffmpeg_bin, "-hide_banner", "-loglevel", "error",
                "-i", str(path), "-vn",
                "-c:a", "libopus", "-b:a", "48k",
                "-f", "ogg", "-bitexact", "pipe:1",
            ],
            stdin=DEVNULL,
            capture_output=True,
            timeout=timeout,
            env=env,
        )
        if proc.returncode == 0 and proc.stdout and len(proc.stdout) < path.stat().st_size:
            return proc.stdout
    except Exception:
        return None
    return None


@lru_cache(maxsize=128)
def _media_digest(path: Path, inode: int, size: int, mtime_ns: int) -> str:
    # Audio-ref metadata is editable. Derive the cache key from the actual media.
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _warm_preview_cache(folder: Path, wav_path: Path, sha256: str, *, deadline=None) -> None:
    """Best-effort atomic publication after a successful audio write."""
    cache = folder / "data" / "cache" / "previews"
    target = cache / f"{sha256}.ogg"
    try:
        backends._assert_no_symlinks(folder / "data", target, "preview cache")
        if target.is_file() and target.stat().st_size:
            return
        if deadline is not None and time.monotonic() >= deadline:
            return
        encoded = _encode_preview_ogg_opus(wav_path, folder, deadline=deadline)
        if not encoded:
            return
        cache.mkdir(parents=True, exist_ok=True)
        tmp = cache / f".{uuid.uuid4().hex}.tmp"
        try:
            tmp.write_bytes(encoded)
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
    except (OSError, backends.BackendError):
        pass  # The committed WAV remains usable without a disk preview.


_PREVIEW_RAM_LIMIT = 16 * 1024 * 1024
_PREVIEW_RAM_CACHE: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()
_PREVIEW_RAM_LOCK = Lock()


def _cached_preview(path: Path, folder: Path) -> Path | bytes | None:
    stat = path.stat()
    digest = _media_digest(path, stat.st_ino, stat.st_size, stat.st_mtime_ns)
    target = folder / "data" / "cache" / "previews" / f"{digest}.ogg"
    try:
        backends._assert_no_symlinks(folder / "data", target, "preview cache")
        if target.is_file() and target.stat().st_size:
            return target
    except (OSError, backends.BackendError):
        pass

    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _PREVIEW_RAM_LOCK:
        if key in _PREVIEW_RAM_CACHE:
            _PREVIEW_RAM_CACHE.move_to_end(key)
            return _PREVIEW_RAM_CACHE[key] or None
        encoded = _encode_preview_ogg_opus(path, folder) or b""
        # Keep raw pagination stable for failed or oversized transcodes.
        if len(encoded) > _PREVIEW_RAM_LIMIT:
            encoded = b""
        _PREVIEW_RAM_CACHE[key] = encoded
        while len(_PREVIEW_RAM_CACHE) > 128 or sum(map(len, _PREVIEW_RAM_CACHE.values())) > _PREVIEW_RAM_LIMIT:
            _PREVIEW_RAM_CACHE.popitem(last=False)
        return encoded or None


def _render_read_path(folder: Path, relative_path: str) -> Path:
    rel = relative_path.replace("\\", "/")
    if (not rel.startswith("data/renders/") or ":" in rel or "\x00" in rel
            or ".." in rel.split("/")):
        raise DawError("sample.unsafe_path", "Render path must stay inside data/renders/")
    folder = folder.resolve()
    renders = folder / "data/renders"
    candidate = folder / rel
    backends._assert_no_symlinks(folder, candidate, "render")
    backends._assert_no_symlinks(renders, candidate, "render")
    current = folder
    for part in candidate.relative_to(folder).parts:
        current /= part
        if sp._is_symlink_or_junction(current):
            raise DawError("sample.symlink_forbidden", "Render path must not traverse links")
    path = candidate.resolve()
    if not path.is_relative_to(renders) or not path.is_file():
        raise DawError("sample.not_found", "Render file not found inside data/renders/")
    if path.stat().st_size > 4 * 1024 * 1024 * 1024:
        raise DawError("sample.too_large", "Render exceeds 4 GiB byte limit")
    return path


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
        if (rel or "").replace("\\", "/").startswith("data/renders/"):
            path = _render_read_path(folder, rel)
        else:
            path = sp._checked_data_file(folder, rel or "")
        backends.assert_off_c_drive(path, "audio read")
    except sp.SamplePrepError as exc:
        raise DawError(exc.code, str(exc)) from None

    cached = _cached_preview(path, folder) if preview and path.stat().st_size <= sp.MAX_SAMPLE_BYTES else None
    media = cached or path
    encoding = "ogg-opus" if cached else "raw"
    total = len(media) if isinstance(media, bytes) else media.stat().st_size
    if off > total:
        raise DawError("daw.bad_offset", f"offset {off} exceeds file size {total}")
    if isinstance(media, bytes):
        chunk = media[off:off + lim]
    else:
        with media.open("rb") as fh:
            fh.seek(off)
            chunk = fh.read(lim)
    end = off + len(chunk)
    return {
        "project_id": pid,
        **({"audio_ref_id": aref_id} if aref_id else {}),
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


def media_analyze(con, a, folder, *, ro=False):
    import producer

    pid, rid = a.get("project_id"), a.get("audio_ref_id")
    save = a.get("save_to_ref", False)
    if type(save) is not bool or bool(rid) == bool(a.get("relative_path")) or (save and not rid):
        raise DawError("daw.bad_field", "Choose one audio_ref_id or relative_path. Saving requires an audio_ref_id")
    if "target_bpm" in a and (type(a["target_bpm"]) is not int or not 20 <= a["target_bpm"] <= 320):
        raise DawError("daw.bad_field", "target_bpm must be an integer in 20..320")
    if rid:
        with db.read_tx(con):
            if save:
                rev, _, replay = _check_action(con, a, "media_analyze")
                if replay is not None:
                    return replay
            else:
                _, rev = _proj(con, pid)
            row = con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section='audio_refs' AND id=?",
                              (pid, rid)).fetchone()
            if row is None:
                raise DawError("daw.not_found", "Audio reference not found")
            ref = json.loads(row[0])
    else:
        ref = {"relative_path": a["relative_path"]}
    metrics = producer.analyze(folder, ref, a.get("prompt", ""), a.get("target_bpm"), a.get("target_key"),
                               read_only=bool(ro or not save))
    if not rid:
        return metrics
    result = dict(metrics, audio_ref_id=rid)
    if not save:
        return dict(result, project_id=pid, revision=rev)

    def persist(con, _):
        ref["analysis"] = {key: metrics[key] for key in producer.ANALYSIS_SAVE_FIELDS if key in metrics and metrics[key] is not None}
        _put_record(con, pid, "audio_refs", ref)
        return result

    # Recheck the request and revision under the writer lock after metering.
    return _project_action(con, a, "media_analyze", persist)


def producer_session(con, a, folder):
    import producer

    action = a.get("action")
    if action == "status":
        return producer.producer_status(folder)
    if action not in ("plan", "commit", "generate_takes", "promote_take", "audition", "revise"):
        raise DawError("daw.bad_field", "Unknown producer action")
    proj = _load(con, a.get("project_id"), sections=SECTIONS if action in ("audition", "revise") else ("tracks", "clips", "audio_refs", "markers", "meta"))
    if action == "plan":
        result = producer.build_session_plan(folder, proj, a)
        points = [dict(point, track_id=lane["track_id"], param=lane["param"])
                  for lane in result.pop("automation") for point in lane["points"]]
        result["provenance"].update(planned_clips=result.pop("clips"), automation=points)
        for track in result["tracks"]:
            track["fx_chain"] = [{"type":effect["type"], **effect.get("params", {})} for effect in track["fx_chain"]]
    elif action == "commit":
        result = producer.commit_session_plan(folder, con, proj, a)
    elif action == "generate_takes":
        result = producer.generate_and_rank_takes(folder, con, proj, a)
    elif action == "audition":
        result = producer.audition_session(folder, proj, a)
    elif action == "revise":
        result = producer.revise_session(con, proj, a)
    else:
        result = producer.promote_take(con, proj, a)
    # The host limits every closed object to 32 properties. Keep settings and
    # take-group identity in their corresponding structured result objects.
    for key in ("style", "bpm", "root", "scale", "bars"):
        if key in result:
            result.setdefault("musical_brief", {})[key] = result.pop(key)
    if "take_group_id" in result:
        result.setdefault("provenance", {})["take_group_id"] = result.pop("take_group_id")
    return result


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
    if _json_size(result) >= 36000:
        raise DawError("daw.response_too_large", "Response exceeds the size limit")
    return result


def invoke(tool: str, arguments: dict, context: dict) -> dict:
    try:
        a = arguments if isinstance(arguments, dict) else {}
        ro = bool(context.get("read_only"))
        write = (tool in WRITES or (tool == "media_analyze" and a.get("save_to_ref") is True)
                 or (tool == "audio_elastic" and a.get("action") != "detect_transients")
                 or (tool == "instrument_action" and a.get("action") != "catalog")
                 or (tool == "master_action" and a.get("action") != "get_chain")
                 or (tool == "ai_critic" and a.get("action") == "qualify")
                 or (tool == "producer_session" and a.get("action") in ("commit", "generate_takes", "promote_take", "revise")))
        if write and ro:
            raise DawError("daw.read_only", "this call is read-only")
        # Preserve the lexical data directory for link checks. Neither tool uses SQLite.
        if tool == "audio_meter":
            return _success(audio_meter(a, Path(context["db_path"]).parent.parent, context))
        if tool == "chord_progression_generate":
            return _success(chord_progression_generate(a))
        db_path = Path(context["db_path"]).resolve()
        if write and backends.is_c_drive_path(db_path):
            raise DawError("daw.output_failed", "Writes require an app workspace off the system drive")
        folder = db_path.parent.parent
        con = db.connect(context["db_path"], not write, no_sidecars=tool in ("audio_read", "media_analyze")
                         or (tool == "audio_elastic" and a.get("action") == "detect_transients")
                         or (tool == "instrument_action" and a.get("action") == "catalog")
                         or (tool == "master_action" and a.get("action") == "get_chain")
                         or (tool == "ai_critic" and a.get("action") != "qualify")
                         or (tool == "producer_session" and a.get("action") == "audition"))
        try:
            if tool in ("pack_list", "pack_set", "pack_update_plan"):
                res = _packs(tool, a, context, con)
            elif tool == "backend_status":
                res = backend_status(a, folder)
            elif tool == "ai_critic":
                res = ai_critic(con, a, folder, ro=ro)
            elif tool in ("producer_session", "media_analyze"):
                import producer
                try:
                    res = media_analyze(con, a, folder, ro=ro) if tool == "media_analyze" else producer_session(con, a, folder)
                except (producer.ProducerError, sp.SamplePrepError, am.AudioMeterError) as exc:
                    raise DawError(exc.code, str(exc)) from None
            elif tool in ("track_action", "midi_render", "sfx_generate", "backend_install", "backend_remove",
                          "overtone_enhance", "ace_flash_render", "groova_render", "audio_elastic",
                          "instrument_action", "master_action", "auto_produce",
                          "sample_prep", "stem_split", "audio_import_chunk", "arrangement_render", "audio_read"):
                res = globals()[tool](con, a, folder)
            elif tool == "ace_flash_plan":
                res = ace_flash_plan(con, a, folder)
            elif tool in (
                "project_list",
                "project_create",
                "project_read",
                "project_edit",
                "clip_action",
                "midi_transform",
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
    except backends.BackendError as e:
        result = {"ok": False, "error": {"code": e.code, "message": str(e)[:300], **e.extra}}
        if _json_size(result) >= 36000:
            return {"ok": False, "error": {"code": "daw.response_too_large", "message": "Error exceeds size limit"}}
        return result
    except sqlite3.OperationalError as e:
        return {"ok": False, "error": {"code": "daw.not_ready", "message": str(e)[:200]}}
    except Exception as e:
        return {"ok": False, "error": {"code": "daw.internal", "message": str(e)[:200]}}
