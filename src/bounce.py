"""Isolated track prints and aligned stem sets, backed by the arrangement mixer."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
import time
import uuid
import wave

import arrangement_render as render
import automation
import db


class BounceError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _track(proj, track_id):
    for track in proj.get("tracks", []):
        if track["id"] == track_id:
            return track
    raise BounceError("daw.not_found", f"Track {track_id!r} not found")


def _timeline(proj):
    """Find the common end in ticks, including implicit MIDI lengths and frozen audio."""
    note_ends = {}
    for note in proj.get("notes", []):
        cid = note.get("clip_id")
        end = max(0, int(note.get("start_tick") or 0)) + max(1, int(note.get("length_ticks") or 120))
        note_ends[cid] = max(end, note_ends.get(cid, 0))
    refs = {ref["id"]: ref for ref in proj.get("audio_refs", [])}
    ends = {}
    for clip in proj.get("clips", []):
        if clip.get("muted"):
            continue
        tid = clip["track_id"]
        if clip.get("audio_ref_id") not in refs and clip["id"] not in note_ends:
            continue
        length = int(clip.get("length_ticks") or 0)
        if not length:
            length = note_ends.get(clip["id"], 0) - int(clip.get("offset_ticks") or 0)
        if length > 0:
            ends[tid] = max(ends.get(tid, 0), int(clip.get("start_tick") or 0) + length)
    for track in proj["tracks"]:
        if render._frozen(track):
            ref = refs.get(track["frozen_audio_ref_id"], {})
            ends[track["id"]] = ref.get("length_ticks") or round(
                ref.get("duration_s", 0) * proj["bpm"] * render.PPQ / 60
            )
    return ends


def _peaks(path: Path) -> list[int]:
    """Read at most one small PCM page at once, even for multi-hour prints."""
    peaks = []
    with wave.open(str(path), "rb") as wav:
        count = wav.getnframes()
        for i in range(128):
            start = i * count // 128
            remaining = max(1, (i + 1) * count // 128 - start)
            wav.setpos(start)
            peak = 0.0
            while remaining:
                n = min(32768, remaining)
                left, right = render._decode_pcm(wav.readframes(n), wav.getsampwidth(), 2)
                peak = max(peak, max(map(abs, left)), max(map(abs, right)))
                remaining -= n
            peaks.append(round(100 * peak))
    return peaks


def _directory(app_dir, *parts):
    path = render._prepare_renders_dir(app_dir)
    for part in parts:
        path /= part
        if render._is_symlink_or_junction(path):
            raise BounceError("render.symlink_forbidden", "Render directory must not traverse links")
        path.mkdir(exist_ok=True)
    return path


@contextmanager
def _staged(app_dir, proj, track_id, kind, *, ticks=None, depth=24, rate=44100):
    """Use a private staging name. Publish by hash without replacing existing audio."""
    staged = None
    try:
        parts = [kind]
        if kind == "stems":
            pid = re.sub(r"[^A-Za-z0-9_-]", "_", str(proj["id"]))[:64]
            parts.append(f"{pid}-r{int(proj['revision'])}")
        folder = _directory(app_dir, *parts)
        opts = {"sample_rate": rate, "bit_depth": depth, "master_gain": 1.0,
                "output_name": "print-" + uuid.uuid4().hex}
        if ticks:
            opts["end_seconds"] = ticks * 60 / (proj["bpm"] * render.PPQ)
        result = render.render_track(app_dir, proj, track_id, opts, pre_fader=kind != "stems")
        staged = app_dir / result["relative_path"]
        # Integer PCM cannot store over-unity inserts or sums. Only reprint hot
        # tracks, with one constant scale for the entire file and both channels.
        peak = result.get("pre_fader_peak", 0)
        if peak > 1:
            opts["master_gain"] = 1 / peak
            result = render.render_track(app_dir, proj, track_id, opts, pre_fader=True)
            result["playback_gain"] = peak
        prefix = ""
        if kind == "stems":
            prefix = re.sub(r"[^A-Za-z0-9_-]", "_", track_id)[:40] + "-"
        final = folder / f"{prefix}{result['sha256']}.wav"
        if render._is_symlink_or_junction(final):
            raise BounceError("render.symlink_forbidden", "Render target must not be a link")
        result["relative_path"] = final.relative_to(app_dir).as_posix()
        yield staged, final, result
    except render.ArrangementRenderError as exc:
        raise BounceError(exc.code, str(exc)) from exc
    except (OSError, wave.Error) as exc:
        raise BounceError("bounce.io_error", str(exc)) from exc
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def _publish(staged, final, digest):
    if final.exists():
        if render._sha256_file_streaming(final)[0] != digest:
            raise BounceError("bounce.hash_mismatch", "Existing print does not match its content hash")
    else:
        staged.rename(final)


@contextmanager
def _edit(con, proj, action):
    """Compare and bump under the writer lock, also usable inside track_action's transaction."""
    pid, rev = proj["id"], proj["revision"]
    now = time.time_ns()
    con.execute("SAVEPOINT track_print")
    try:
        updated = con.execute(
            "UPDATE daw_projects SET revision=revision+1, updated_at_ns=? WHERE id=? AND revision=?",
            (now, pid, rev),
        )
        if updated.rowcount != 1:
            raise BounceError("daw.revision_conflict", "Project changed since the track was loaded")
        yield {"project_id": pid, "revision": rev + 1}
        db.bump(con, action, now)
        con.execute("RELEASE track_print")
    except BaseException:
        con.execute("ROLLBACK TO track_print")
        con.execute("RELEASE track_print")
        raise


def _put(con, pid, section, record):
    raw = json.dumps(record, separators=(",", ":"))
    if len(json.dumps({"ok": True, "records": [raw]})) >= 35000:
        raise BounceError("daw.response_too_large", "Record exceeds the project readback limit")
    con.execute(
        "INSERT OR REPLACE INTO daw_records (project_id,section,id,record_json) VALUES (?,?,?,?)",
        (pid, section, record["id"], raw),
    )


def _print_track(app_dir, con, proj, track_id, kind):
    track = _track(proj, track_id)
    pid = proj["id"]
    name = str(track.get("name") or track_id)
    # Include insert tails after a short clip while the rest of the song plays.
    ticks = max(_timeline(proj).values(), default=0)
    with _staged(app_dir, proj, track_id, kind, ticks=ticks) as (staged, final, audio):
        with wave.open(str(staged), "rb") as wav:
            frames = wav.getnframes()
            length = max(1, round(frames * proj["bpm"] * render.PPQ / (60 * wav.getframerate())))
        ref = {k: audio[k] for k in ("relative_path", "sha256", "bytes", "sample_rate",
                                     "sample_width", "channels", "duration_s")}
        if "playback_gain" in audio:
            ref["playback_gain"] = audio["playback_gain"]
        aid = f"aref-{kind}-" + uuid.uuid4().hex[:12]
        ref.update(id=aid, name=name, role="other", frames=frames, length_ticks=length,
                   bpm=proj["bpm"], bars=round(length / (4 * render.PPQ), 4),
                   peaks=_peaks(staged), dsp_applied=[kind])
        with _edit(con, proj, kind) as result:
            _put(con, pid, "audio_refs", ref)
            result.update(track_id=track_id, audio_ref_id=aid, relative_path=ref["relative_path"],
                          duration_s=ref["duration_s"])
            if kind == "freeze":
                original = dict(track, frozen=True, frozen_audio_ref_id=aid,
                                frozen_at_revision=proj["revision"])
                result["bytes"] = audio["bytes"]
            else:
                original = dict(track, mute=True, solo=False)
                new_id = "track-bounce-" + uuid.uuid4().hex[:12]
                clip_id = "clip-bounce-" + uuid.uuid4().hex[:12]
                # Keep fader, pan and send taps live, with inserts already printed.
                live = {k: track[k] for k in ("gain", "pan", "solo", "sends", "output_bus_id") if k in track}
                if track.get("kind") in ("bus", "aux"):
                    live.setdefault("gain", 1.0)
                new = dict(live, id=new_id, name=name + " (Bounce)", kind="audio", mute=False)
                _put(con, pid, "tracks", new)
                for receiver in proj.get("tracks", []):
                    if receiver["id"] != track_id and receiver.get("sidechain_source_track_id") == track_id:
                        _put(con, pid, "tracks", dict(receiver, sidechain_source_track_id=new_id))
                for lane in proj.get("automation", []):
                    if lane.get("track_id") == track_id and lane.get("param") == "pan":
                        lane_id = automation.deterministic_lane_id(new_id, "pan")
                        _put(con, pid, "automation", dict(lane, track_id=new_id, id=lane_id))
                _put(con, pid, "clips", {
                    "id": clip_id, "track_id": new_id, "name": new["name"], "kind": "audio",
                    "audio_ref_id": aid, "relative_path": ref["relative_path"], "start_tick": 0,
                    "length_ticks": length, "loop_enabled": False, "gain_db": 0.0,
                })
                result.update(new_track_id=new_id, clip_id=clip_id)
            _put(con, pid, "tracks", original)
            _publish(staged, final, ref["sha256"])
    return result


def freeze_track(app_dir: Path, con: sqlite3.Connection, proj: dict, track_id: str) -> dict:
    return _print_track(app_dir, con, proj, track_id, "freeze")


def unfreeze_track(con: sqlite3.Connection, proj: dict, track_id: str) -> dict:
    track = dict(_track(proj, track_id), frozen=False)
    track.pop("frozen_audio_ref_id", None)
    track.pop("frozen_at_revision", None)
    with _edit(con, proj, "unfreeze") as result:
        _put(con, proj["id"], "tracks", track)
        result["track_id"] = track_id
    return result


def bounce_track_in_place(app_dir: Path, con: sqlite3.Connection, proj: dict, track_id: str) -> dict:
    return _print_track(app_dir, con, proj, track_id, "bounce")


def export_stems(app_dir: Path, proj: dict, args: dict) -> dict:
    ends = _timeline(proj)
    ticks = max(ends.values(), default=0)
    ids = args.get("track_ids")
    if ids is None:
        # A group or return can carry audio even when it has no clips of its own.
        try:
            graph = render._Routing([dict(t, solo=False) for t in proj["tracks"]])
        except render.ArrangementRenderError as exc:
            raise BounceError(exc.code, str(exc)) from exc
        populated = set()
        for track in graph.tracks:
            tid = track["id"]
            if ends.get(tid) or tid in populated:
                populated.add(tid)
                populated.update(dest for dest, _, _ in graph.routes[tid] if dest is not None)
        ids = [t["id"] for t in proj["tracks"] if t["id"] in populated]
    if not isinstance(ids, list) or not all(isinstance(k, str) for k in ids):
        raise BounceError("daw.bad_field", "track_ids must be a list of track IDs")
    tracks = [_track(proj, tid) for tid in list(dict.fromkeys(ids))[:24]]
    result = {"project_id": proj["id"], "revision": proj["revision"], "stems": []}
    for track in tracks:
        tid = track["id"]
        with _staged(app_dir, proj, tid, "stems", ticks=ticks, depth=args.get("bit_depth", 16),
                     rate=args.get("sample_rate", 44100)) as (staged, final, audio):
            stem = {k: audio[k] for k in ("relative_path", "sha256", "bytes", "duration_s")}
            stem.update(track_id=tid, name=str(track.get("name") or tid)[:80])
            result["stems"].append(stem)
            if len(json.dumps(result)) >= 35000:
                result["stems"].pop()
                break
            _publish(staged, final, stem["sha256"])
    return result
