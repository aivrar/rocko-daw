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
from timemap import TimeMap

MAX_STEMS = 24
# Inserts that treat a sum like the sum of its parts. Only these let a bus be split between its members.
_LINEAR_INSERTS = frozenset({"eq3", "lowpass", "highpass", "delay", "chorus", "reverb"})


class BounceError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _track(proj, track_id):
    for track in proj.get("tracks", []):
        if track["id"] == track_id:
            return track
    raise BounceError("daw.not_found", f"Track {track_id!r} not found")


def _clock(proj):
    try:
        return TimeMap.from_project(proj)
    except ValueError as exc:
        raise BounceError("render.bad_field", f"Invalid tempo or meter map: {exc}") from exc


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
            ends[track["id"]] = ref.get("length_ticks") or round(_clock(proj).seconds_to_tick(ref.get("duration_s", 0)))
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
def _staged(app_dir, proj, track_id, kind, *, ticks=None, depth=24, rate=44100, through_buses=False, options=()):
    """Use a private staging name. Publish by hash without replacing existing audio."""
    staged = None
    try:
        parts = [kind]
        if kind == "stems":
            pid = re.sub(r"[^A-Za-z0-9_-]", "_", str(proj["id"]))[:64]
            parts.append(f"{pid}-r{int(proj['revision'])}")
        folder = _directory(app_dir, *parts)
        opts = {**dict(options), "sample_rate": rate, "bit_depth": depth, "master_gain": 1.0,
                "output_name": "print-" + uuid.uuid4().hex}
        if ticks:
            opts["end_seconds"] = _clock(proj).tick_to_seconds(ticks)
        tap = {"pre_fader": kind != "stems", "through_buses": through_buses}
        result = render.render_track(app_dir, proj, track_id, opts, **tap)
        staged = app_dir / result["relative_path"]
        # Integer PCM cannot store over-unity inserts or sums. Only reprint hot tracks.
        peak = result["pre_fader_peak"]
        if peak > 1:
            if kind == "stems":
                # Stems are summed outside the app, where nothing could undo a scale. Float keeps the overs.
                opts["bit_depth"] = 32
            else:
                # One constant scale for the entire file and both channels.
                opts["master_gain"] = 1 / peak
            result = render.render_track(app_dir, proj, track_id, opts, **tap)
            if kind != "stems":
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
    clock = _clock(proj)
    with _staged(app_dir, proj, track_id, kind, ticks=ticks) as (staged, final, audio):
        with wave.open(str(staged), "rb") as wav:
            frames = wav.getnframes()
            length = max(1, round(clock.seconds_to_tick(frames / wav.getframerate())))
        bar = clock.tick_to_bar_beat(length)[0] - 1
        start, span = clock.bar_ticks(bar)
        ref = {k: audio[k] for k in ("relative_path", "sha256", "bytes", "sample_rate",
                                     "sample_width", "channels", "duration_s")}
        if "playback_gain" in audio:
            ref["playback_gain"] = audio["playback_gain"]
        aid = f"aref-{kind}-" + uuid.uuid4().hex[:12]
        ref.update(id=aid, name=name, role="other", frames=frames, length_ticks=length,
                   bpm=clock.bpm_at_tick(0), bars=round(bar + (length - start) / span, 4),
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


class _StemMap:
    """Work out which prints add up to the mix.

    A source or return is normally printed through its parent buses, so its stem is its exact
    share of the mix. Some buses only exist as a whole: returns, buses that receive sends or
    hold clips, frozen or sidechained buses, and buses with an insert that reacts to level.
    Such a bus is printed itself and stands for everything routed into it.
    """

    def __init__(self, proj, ends, *, grouped=False):
        self.tracks = {t["id"]: t for t in proj["tracks"]}
        self.ends, self.grouped = ends, grouped
        try:
            # Stems ignore solo. This also rejects routing cycles and unknown buses.
            graph = render._Routing([dict(t, solo=False) for t in proj["tracks"]])
        except render.ArrangementRenderError as exc:
            raise BounceError(exc.code, str(exc)) from exc
        self.sent = {send["bus_id"] for t in graph.tracks for send in t.get("sends") or []
                     if render._safe_level(send.get("level"), 0, 1.5, 1.0)}
        # A group or return can carry audio even when it has no clips of its own.
        self.audible = set()
        for track in graph.tracks:
            tid = track["id"]
            if ends.get(tid) or tid in self.audible:
                self.audible.add(tid)
                self.audible.update(dest for dest, _, _ in graph.routes[tid] if dest is not None)

    def _is_bus(self, tid):
        return tid in self.tracks and self.tracks[tid].get("kind") in ("bus", "aux")

    def _whole(self, bus):
        track = self.tracks[bus]
        return bool(
            self.grouped or track["kind"] == "aux" or bus in self.sent or self.ends.get(bus)
            or render._frozen(track) or track.get("sidechain_source_track_id")
            or any(isinstance(fx, dict) and fx.get("enabled", True) is not False
                   and fx.get("type") not in _LINEAR_INSERTS for fx in track.get("fx_chain") or ())
        )

    def separable(self, tid):
        """Whether the track has a path of its own through every parent bus to the master."""
        while self._is_bus(tid := str(self.tracks[tid].get("output_bus_id") or "")):
            if self._whole(tid) or self.tracks[tid].get("mute") or self.tracks[tid].get("muted"):
                return False
        return True

    def partition(self):
        return [tid for tid in self.tracks if tid in self.audible and self.separable(tid)
                and (not self._is_bus(tid) or self._whole(tid))]


def export_stems(app_dir: Path, proj: dict, args: dict) -> dict:
    """Print aligned post-fader stems without the master stage.

    By default no audio appears in two stems, and together they add up to the mix before its
    master gain and limiter. Explicit track_ids are printed as given, including whole buses.
    A stem that peaks above full scale is written as 32-bit float instead of clipping.
    """
    ends = _timeline(proj)
    ticks = max(ends.values(), default=0)
    ids = args.get("track_ids")
    stems = _StemMap(proj, ends)
    if ids is None:
        ids = stems.partition()
        if len(ids) > MAX_STEMS:
            # Fewer, larger stems still add up. Dropping the rest would not.
            stems = _StemMap(proj, ends, grouped=True)
            ids = stems.partition()
        if len(ids) > MAX_STEMS:
            raise BounceError("bounce.too_many_stems", f"This mix needs {len(ids)} stems. Group tracks into buses, "
                                                       f"or export up to {MAX_STEMS} at a time with track_ids")
    if not isinstance(ids, list) or not all(isinstance(k, str) for k in ids):
        raise BounceError("daw.bad_field", "track_ids must be a list of track IDs")
    tracks = [_track(proj, tid) for tid in list(dict.fromkeys(ids))[:MAX_STEMS]]
    options = {k: args[k] for k in ("dither", "strict_midi_engine") if k in args}
    result = {"project_id": proj["id"], "revision": proj["revision"], "stems": []}
    for track in tracks:
        tid = track["id"]
        with _staged(app_dir, proj, tid, "stems", ticks=ticks, depth=args.get("bit_depth", 24),
                     rate=args.get("sample_rate", 44100), through_buses=stems.separable(tid),
                     options=options) as (staged, final, audio):
            stem = {k: audio[k] for k in ("relative_path", "sha256", "bytes", "duration_s")}
            stem.update(track_id=tid, name=str(track.get("name") or tid)[:80])
            result["stems"].append(stem)
            if len(json.dumps(result)) >= 35000:
                result["stems"].pop()
                break
            _publish(staged, final, stem["sha256"])
    return result
