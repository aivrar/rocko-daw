"""Closed-Loop Autonomous Mastery Engine (`auto_produce`) for Rocko DAW (Wave 4 / v2.0.0).

Composes (or audits an existing project), renders a bounded stereo mixdown, evaluates it
through `critic.evaluate_audio`, plans surgical non-destructive DAW edits for detected
faults (plus optional reference matching via `master.build_matched_chain`), re-renders,
and keeps improvements ONLY when `critic.compare_ab` confirms a win — otherwise rolls back
`daw_records` and `bpm` atomically to the exact pre-iteration snapshot.

Pure Python stdlib ONLY (`requirements: []`), strictly off C:.
"""
from __future__ import annotations

from contextlib import closing, suppress
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time
from typing import Any
import uuid

import arrangement_render
import audio_meter
import automation
import backends
import composer
import db
import fx
import genres
import main
import master
import midi_tools
import music_theory as theory
import producer
from timemap import PPQ, TimeMap

try:
    import critic  # type: ignore
except ImportError:  # pragma: no cover - Track 4A concurrent bootstrap
    critic = None  # type: ignore[assignment]

MAX_PREVIEW_SECONDS = 90.0
MAX_RESPONSE_BYTES = 24_000
VALID_ENGINES = frozenset({"auto", "midi_composer", "synth_kit"})
VALID_CRITIC_MODES = frozenset({"auto", "deterministic"})


class ReviseError(backends.BackendError):
    """An autonomous production / revision request that cannot be carried out."""


def _critic_module():
    global critic
    if critic is None:
        try:
            import critic as _critic_mod  # type: ignore
        except ImportError as exc:
            raise ReviseError("revise.critic_unavailable", "Audio critic module (src/critic.py) is not installed") from exc
        critic = _critic_mod
    return critic


def _bounded_int(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not (low <= value <= high):
        raise ReviseError("daw.bad_field", f"{name} must be an integer in {low}..{high}")
    return value


def _bounded_float(value: Any, name: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReviseError("daw.bad_field", f"{name} must be a number in {low}..{high}")
    fval = float(value)
    if not math.isfinite(fval) or not (low <= fval <= high):
        raise ReviseError("daw.bad_field", f"{name} must be a number in {low}..{high}")
    return fval


def _snapshot_project(con: sqlite3.Connection, pid: str) -> dict[str, Any]:
    """Capture an exact in-memory snapshot of project metadata and all `daw_records`."""
    row = con.execute("SELECT name, bpm, revision FROM daw_projects WHERE id=?", (pid,)).fetchone()
    if row is None:
        raise ReviseError("daw.not_found", f"Project {pid!r} not found")
    rows = con.execute(
        "SELECT section, id, record_json FROM daw_records WHERE project_id=? ORDER BY section, id",
        (pid,),
    ).fetchall()
    return {
        "name": str(row["name"]),
        "bpm": int(row["bpm"]),
        "revision": int(row["revision"]),
        "records": [(str(r[0]), str(r[1]), str(r[2])) for r in rows],
    }


def _restore_project_state(
    con: sqlite3.Connection,
    pid: str,
    snap: dict[str, Any],
    *,
    restore_revision: bool = False,
) -> None:
    """Atomically restore `daw_records` and `daw_projects.bpm` from a snapshot."""
    con.execute("DELETE FROM daw_records WHERE project_id=?", (pid,))
    con.executemany(
        "INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
        [(pid, sec, rid, raw) for sec, rid, raw in snap["records"]],
    )
    if restore_revision:
        con.execute(
            "UPDATE daw_projects SET bpm=?, revision=? WHERE id=?",
            (int(snap["bpm"]), int(snap["revision"]), pid),
        )
    else:
        con.execute("UPDATE daw_projects SET bpm=? WHERE id=?", (int(snap["bpm"]), pid))


def _clone_into_memory(snap: dict[str, Any], pid: str) -> sqlite3.Connection:
    """Build an isolated in-memory SQLite workspace from a live project snapshot."""
    work = sqlite3.connect(":memory:", isolation_level=None)
    work.row_factory = sqlite3.Row
    work.executescript(db.SCHEMA_SQL)
    now = time.time_ns()
    work.execute(
        "INSERT INTO daw_projects (id, name, bpm, revision, created_at_ns, updated_at_ns) VALUES (?,?,?,?,?,?)",
        (pid, snap["name"], int(snap["bpm"]), int(snap["revision"]), now, now),
    )
    work.executemany(
        "INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
        [(pid, sec, rid, raw) for sec, rid, raw in snap["records"]],
    )
    return work


def _load_section(con: sqlite3.Connection, pid: str, section: str) -> list[dict[str, Any]]:
    rows = con.execute(
        "SELECT record_json FROM daw_records WHERE project_id=? AND section=? ORDER BY id",
        (pid, section),
    ).fetchall()
    return [json.loads(r[0]) for r in rows]


def _save_record(con: sqlite3.Connection, pid: str, section: str, record: dict[str, Any]) -> None:
    raw = json.dumps(record, separators=(",", ":"))
    if len(json.dumps({"ok": True, "records": [raw]}).encode("utf-8")) >= 35000:
        raise ReviseError("daw.response_too_large", f"Updated {section} record exceeds readback limit")
    con.execute(
        "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
        (pid, section, str(record["id"]), raw),
    )


def _is_drum_track(track: dict[str, Any]) -> bool:
    if track.get("channel") == 9:
        return True
    role = str(track.get("role") or "").strip().lower()
    if role in ("drums", "drum", "kick", "snare", "hats", "hat", "perc", "percussion", "riser", "impact"):
        return True
    voice = str(track.get("voice") or "").strip().lower()
    if voice in ("drums", "percussion"):
        return True
    inst = track.get("instrument")
    if isinstance(inst, dict):
        if inst.get("engine") == "drum_kit":
            return True
        if "drum" in str(inst.get("patch_id") or "").lower():
            return True
    words = set(str(track.get("name") or "").lower().replace("-", " ").replace("_", " ").split())
    return bool(words & {"drums", "drum", "kick", "hats", "hihat", "snare", "perc", "percussion"})


def _is_bass_track(track: dict[str, Any]) -> bool:
    role = str(track.get("role") or "").strip().lower()
    if role in ("bass", "sub", "rumble", "808"):
        return True
    words = set(str(track.get("name") or "").lower().replace("-", " ").replace("_", " ").split())
    return bool(words & {"bass", "sub", "rumble", "808"})


def _is_lead_or_top_track(track: dict[str, Any]) -> bool:
    role = str(track.get("role") or "").strip().lower()
    if role in ("lead", "hats", "hat", "perc", "synth", "guitar", "brass", "arp", "vocals", "motif"):
        return True
    words = set(str(track.get("name") or "").lower().replace("-", " ").replace("_", " ").split())
    return bool(words & {"lead", "hats", "top", "tops", "guitar", "synth", "brass", "vocal", "vocals"})


def _is_source_track(track: dict[str, Any]) -> bool:
    if master.is_master(track):
        return False
    return track.get("kind", "midi") not in ("bus", "aux", "master")


def _get_or_create_master(tracks_by_id: dict[str, dict[str, Any]]) -> dict[str, Any]:
    existing = master.find(tracks_by_id.values())
    if existing is not None:
        return existing
    rec = {
        "id": master.MASTER_ID,
        "name": "Master",
        "kind": "master",
        "gain": 1.0,
        "pan": 0.0,
        "fx_chain": [],
    }
    tracks_by_id[rec["id"]] = rec
    return rec


def _normalize_chain(chain: list[dict[str, Any]]) -> list[dict[str, Any]]:
    try:
        return fx.normalize(chain)
    except ValueError as exc:
        raise ReviseError("revise.fx_invalid", str(exc)) from exc


def _upsert_effect_before_limiter(track: dict[str, Any], kind: str, params: dict[str, Any]) -> None:
    chain = deepcopy(list(track.get("fx_chain") or []))
    for slot in chain:
        if isinstance(slot, dict) and slot.get("type") == kind:
            slot["params"] = {**(slot.get("params") or {}), **params}
            slot.pop("enabled", None)
            track["fx_chain"] = _normalize_chain(chain)
            return
    new_slot = {"type": kind, "params": dict(params)}
    lim_idx = next((i for i in range(len(chain) - 1, -1, -1) if chain[i].get("type") == "limiter_tp"), None)
    if len(chain) >= fx.MAX_CHAIN:
        # Replace a non-limiter slot rather than blowing MAX_CHAIN.
        drop_idx = next((i for i in range(len(chain) - 1, -1, -1) if chain[i].get("type") != "limiter_tp"), 0)
        chain.pop(drop_idx)
        lim_idx = next((i for i in range(len(chain) - 1, -1, -1) if chain[i].get("type") == "limiter_tp"), None)
    if lim_idx is not None:
        chain.insert(lim_idx, new_slot)
    else:
        chain.append(new_slot)
    track["fx_chain"] = _normalize_chain(chain)


def _upsert_eq_pro_band(
    track: dict[str, Any],
    *,
    band_type: str,
    freq: float,
    gain: float,
    q: float,
    mode: str = "stereo",
    match_range: tuple[float, float] | None = None,
    match_types: tuple[str, ...] | None = None,
    prepend: bool = False,
) -> None:
    chain = deepcopy(list(track.get("fx_chain") or []))
    eq_slot = next((s for s in chain if isinstance(s, dict) and s.get("type") == "eq_pro"), None)
    if eq_slot is None:
        if len(chain) >= fx.MAX_CHAIN:
            drop_idx = next((i for i in range(len(chain) - 1, -1, -1) if chain[i].get("type") != "limiter_tp"), 0)
            chain.pop(drop_idx)
        eq_slot = {"type": "eq_pro", "params": {"bands": []}}
        chain.insert(0, eq_slot)
    eq_slot.pop("enabled", None)
    params = eq_slot.setdefault("params", {})
    bands = list(params.get("bands") or [])

    new_band = {"type": band_type, "freq": float(freq), "gain": float(gain), "q": float(q), "mode": mode}
    allowed_types = match_types or (band_type,)
    replaced = False
    for idx, b in enumerate(bands):
        b_type = str(b.get("type", "peak"))
        b_freq = float(b.get("freq", 1000.0))
        if b_type in allowed_types and (match_range is None or match_range[0] <= b_freq <= match_range[1]):
            bands[idx] = new_band
            replaced = True
            break
    if not replaced:
        if len(bands) >= fx.MAX_BANDS:
            # Replace the most neutral band (gain closest to 0) if rack is full.
            drop_idx = min(range(len(bands)), key=lambda i: abs(float(bands[i].get("gain", 0.0))))
            bands.pop(drop_idx)
        if prepend:
            bands.insert(0, new_band)
        else:
            bands.append(new_band)
    params["bands"] = bands
    track["fx_chain"] = _normalize_chain(chain)


def _ensure_master_limiter(track: dict[str, Any], ceiling_dbtp: float = -1.0) -> None:
    chain = [
        deepcopy(s)
        for s in (track.get("fx_chain") or [])
        if isinstance(s, dict) and s.get("type") != "limiter_tp"
    ]
    if len(chain) >= fx.MAX_CHAIN:
        chain = chain[: fx.MAX_CHAIN - 1]
    chain.append({
        "type": "limiter_tp",
        "params": {
            "ceiling_dbtp": float(ceiling_dbtp),
            "lookahead_ms": 5.0,
            "release_ms": 60.0,
            "oversample": 4,
        },
    })
    track["fx_chain"] = _normalize_chain(chain)


def _tame_eq_band_boosts(
    track: dict[str, Any],
    *,
    lo_hz: float,
    hi_hz: float,
    replacement_db: float,
    tame_eq3_mid: bool = False,
    tame_eq3_high: bool = False,
    clamp_lp_q: float | None = None,
) -> bool:
    """Neutralize planted/excessive EQ boosts or resonant Q spikes on a track."""
    chain = deepcopy(list(track.get("fx_chain") or []))
    changed = False
    for slot in chain:
        if not isinstance(slot, dict) or slot.get("enabled", True) is False:
            continue
        kind = slot.get("type")
        params = slot.get("params") or {}
        if kind == "eq_pro":
            bands = list(params.get("bands") or [])
            for b in bands:
                b_type = str(b.get("type", "peak"))
                b_freq = float(b.get("freq", 1000.0))
                b_gain = float(b.get("gain", 0.0))
                if b_type in ("peak", "lowshelf", "highshelf") and lo_hz <= b_freq <= hi_hz and b_gain > 0.5:
                    b["gain"] = float(replacement_db)
                    changed = True
            params["bands"] = bands
        elif kind == "eq3":
            if tame_eq3_mid:
                mid_f = float(params.get("mid_freq", 1000.0))
                mid_g = float(params.get("mid_gain", 0.0))
                if lo_hz <= mid_f <= hi_hz and mid_g > 0.5:
                    params["mid_gain"] = float(replacement_db)
                    changed = True
            if tame_eq3_high:
                hi_g = float(params.get("high_gain", 0.0))
                if hi_g > 2.0:
                    params["high_gain"] = float(replacement_db)
                    changed = True
        elif kind == "lowpass" and clamp_lp_q is not None:
            if float(params.get("q", 0.707)) > clamp_lp_q:
                params["q"] = float(clamp_lp_q)
                changed = True
    if changed:
        track["fx_chain"] = _normalize_chain(chain)
    return changed


def _project_total_ticks(clips: list[dict[str, Any]], notes: list[dict[str, Any]]) -> int:
    max_tick = 0
    clip_starts: dict[str, int] = {}
    for c in clips:
        if c.get("muted"):
            continue
        st = int(c.get("start_tick") or 0)
        ln = int(c.get("length_ticks") or 0)
        clip_starts[str(c["id"])] = st
        if st + ln > max_tick:
            max_tick = st + ln
    for n in notes:
        cid = str(n.get("clip_id") or "")
        if cid in clip_starts:
            end = clip_starts[cid] + int(n.get("start_tick") or 0) + int(n.get("length_ticks") or 120)
            if end > max_tick:
                max_tick = end
    return max_tick


def _upsert_automation_lane(
    con: sqlite3.Connection,
    pid: str,
    track_id: str,
    param: str,
    points: list[dict[str, Any]],
) -> None:
    lane = automation.normalize_lane({
        "track_id": track_id,
        "param": param,
        "generated": True,
        "points": points,
    })
    _save_record(con, pid, "automation", lane)


def plan_targeted_fixes(
    con: sqlite3.Connection,
    pid: str,
    eval_cur: dict[str, Any],
    genre: str,
    root: str,
    scale: str,
    iteration: int,
    *,
    app_dir: Path | None = None,
    reference_wav_path: str | None = None,
    cur_render_path: str | None = None,
    master_profile: str = "streaming_balanced",
) -> list[str]:
    """Translate critic faults (and optional reference match) into surgical non-destructive DAW edits.

    Mutates `con` directly for project `pid` (caller owns snapshot/rollback) and returns a
    concise list of human-readable descriptions of every applied fix.
    """
    tracks = _load_section(con, pid, "tracks")
    clips = _load_section(con, pid, "clips")
    notes = _load_section(con, pid, "notes")
    lanes = _load_section(con, pid, "automation")

    tracks_by_id: dict[str, dict[str, Any]] = {str(t["id"]): t for t in tracks}
    dirty_tracks: set[str] = set()
    dirty_clips: dict[str, dict[str, Any]] = {}
    fixes: list[str] = []

    raw_faults = eval_cur.get("faults") if isinstance(eval_cur, dict) else []
    fault_list = [f for f in (raw_faults or []) if isinstance(f, dict) and f.get("code")]
    fault_codes = {str(f["code"]) for f in fault_list}
    metrics = (eval_cur.get("metrics") or {}) if isinstance(eval_cur, dict) else {}

    # 0. Optional reference-matched mastering on iteration 1.
    if reference_wav_path and iteration == 1 and app_dir is not None:
        ref_prof = master.analyze_reference_profile(app_dir, reference_wav_path)
        mix_prof = master.analyze_reference_profile(app_dir, cur_render_path) if cur_render_path else None
        matched_chain = master.build_matched_chain(
            ref_prof,
            mix_prof,
            base_profile=master_profile if master_profile in master.PROFILES else "streaming_balanced",
            ceiling_dbtp=master.DEFAULT_CEILING_DBTP,
        )
        m_track = _get_or_create_master(tracks_by_id)
        m_track["fx_chain"] = matched_chain
        m_track["master_profile"] = master_profile if master_profile in master.PROFILES else "streaming_balanced"
        dirty_tracks.add(m_track["id"])
        fixes.append("master.match_reference(t-master)")

    # 1. muddy_lowmid_buildup: carve 260-340 Hz (-2.5..-4.5 dB, Q=1.1) on melodic/pad/bass + master HPF/carve.
    if "muddy_lowmid_buildup" in fault_codes:
        track_cut = -3.2 if iteration == 1 else -4.3
        master_cut = -2.8 if iteration == 1 else -3.8
        freq = 280.0 if iteration == 1 else 310.0
        touched = 0
        for tid, tr in list(tracks_by_id.items()):
            if not _is_source_track(tr) or _is_drum_track(tr):
                continue
            _tame_eq_band_boosts(tr, lo_hz=110.0, hi_hz=500.0, replacement_db=track_cut, tame_eq3_mid=True)
            _upsert_eq_pro_band(
                tr,
                band_type="peak",
                freq=freq,
                gain=track_cut,
                q=1.1,
                mode="stereo",
                match_range=(140.0, 480.0),
                match_types=("peak",),
            )
            if not _is_bass_track(tr):
                _upsert_eq_pro_band(
                    tr,
                    band_type="highpass",
                    freq=110.0,
                    gain=0.0,
                    q=0.707,
                    mode="stereo",
                    match_range=(20.0, 140.0),
                    match_types=("highpass",),
                    prepend=True,
                )
            dirty_tracks.add(tid)
            touched += 1
        m_track = _get_or_create_master(tracks_by_id)
        _tame_eq_band_boosts(m_track, lo_hz=110.0, hi_hz=500.0, replacement_db=master_cut, tame_eq3_mid=True)
        _upsert_eq_pro_band(
            m_track,
            band_type="highpass",
            freq=28.0,
            gain=0.0,
            q=0.707,
            mode="stereo",
            match_range=(20.0, 45.0),
            match_types=("highpass",),
            prepend=True,
        )
        _upsert_eq_pro_band(
            m_track,
            band_type="peak",
            freq=290.0 if iteration == 1 else 320.0,
            gain=master_cut,
            q=1.1,
            mode="stereo",
            match_range=(140.0, 480.0),
            match_types=("peak",),
        )
        dirty_tracks.add(m_track["id"])
        fixes.append(f"eq_pro low-mid carve ({track_cut:+.1f}dB@{int(freq)}Hz) on {touched} tracks + t-master")

    # 2. harsh_resonant_spike: deesser (6500 Hz) + eq_pro cut (-3.0 dB @ resonance_hz / 4200 Hz) on lead/hats/master.
    if "harsh_resonant_spike" in fault_codes:
        raw_res_hz = metrics.get("resonance_hz")
        target_hz = (
            round(float(raw_res_hz), 1)
            if isinstance(raw_res_hz, (int, float)) and not isinstance(raw_res_hz, bool) and 2500.0 <= float(raw_res_hz) <= 8000.0
            else 4200.0
        )
        cut_db = -3.0 if iteration == 1 else -4.5
        cut_q = 1.6 if target_hz != 4200.0 else 1.2
        touched = 0
        for tid, tr in list(tracks_by_id.items()):
            if not _is_source_track(tr):
                continue
            tamed = _tame_eq_band_boosts(
                tr,
                lo_hz=2000.0,
                hi_hz=12000.0,
                replacement_db=cut_db,
                tame_eq3_mid=True,
                tame_eq3_high=True,
                clamp_lp_q=1.2,
            )
            if _is_lead_or_top_track(tr) or tamed:
                _upsert_eq_pro_band(
                    tr,
                    band_type="peak",
                    freq=target_hz,
                    gain=cut_db,
                    q=cut_q,
                    mode="stereo",
                    match_range=(2400.0, 8200.0),
                    match_types=("peak",),
                )
                if _is_lead_or_top_track(tr):
                    _upsert_effect_before_limiter(
                        tr,
                        "deesser",
                        {"freq_hz": 6500.0, "threshold_db": -24.0, "ratio": 4.0, "range_db": 9.0},
                    )
                dirty_tracks.add(tid)
                touched += 1
        m_track = _get_or_create_master(tracks_by_id)
        _tame_eq_band_boosts(
            m_track,
            lo_hz=2000.0,
            hi_hz=12000.0,
            replacement_db=-2.5,
            tame_eq3_mid=True,
            tame_eq3_high=True,
            clamp_lp_q=1.2,
        )
        _upsert_eq_pro_band(
            m_track,
            band_type="peak",
            freq=target_hz,
            gain=-3.0 if iteration == 1 else -4.2,
            q=cut_q,
            mode="stereo",
            match_range=(2400.0, 8200.0),
            match_types=("peak",),
        )
        _upsert_effect_before_limiter(
            m_track,
            "deesser",
            {"freq_hz": 6500.0, "threshold_db": -22.0, "ratio": 3.5, "range_db": 6.0},
        )
        dirty_tracks.add(m_track["id"])
        fixes.append(f"deesser(6500Hz) + eq_pro({cut_db:+.1f}dB@{int(target_hz)}Hz) on {touched} tracks + t-master")

    # 3. phase_inversion_mono_loss: ms_imager(width=0.95, mono_below_hz=140) on bass & t-master.
    if "phase_inversion_mono_loss" in fault_codes:
        target_w = 0.95 if iteration == 1 else 0.70
        mono_hz = 140.0 if iteration == 1 else 180.0
        touched = 0
        for tid, tr in list(tracks_by_id.items()):
            if not _is_source_track(tr):
                continue
            has_wide = any(
                isinstance(e, dict)
                and e.get("type") == "ms_imager"
                and (float((e.get("params") or {}).get("width", 1.0)) > 1.05 or float((e.get("params") or {}).get("side_gain_db", 0.0)) > 0.0)
                for e in (tr.get("fx_chain") or [])
            )
            if _is_bass_track(tr) or has_wide:
                _upsert_effect_before_limiter(
                    tr,
                    "ms_imager",
                    {"width": target_w, "mono_below_hz": mono_hz, "side_gain_db": 0.0},
                )
                dirty_tracks.add(tid)
                touched += 1
        m_track = _get_or_create_master(tracks_by_id)
        _upsert_effect_before_limiter(
            m_track,
            "ms_imager",
            {"width": target_w, "mono_below_hz": mono_hz, "side_gain_db": 0.0},
        )
        dirty_tracks.add(m_track["id"])
        fixes.append(f"ms_imager(width={target_w}, mono_below_hz={int(mono_hz)}) on {touched} tracks + t-master")

    # 4. clipping_true_peak: limiter_tp(-1.0 dBTP, 4x) on t-master + pull down hot track gains -2 dB.
    if "clipping_true_peak" in fault_codes:
        m_track = _get_or_create_master(tracks_by_id)
        _ensure_master_limiter(m_track, ceiling_dbtp=-1.0)
        if float(m_track.get("gain", 1.0)) > 1.0:
            m_track["gain"] = round(min(1.0, float(m_track["gain"]) * (10.0 ** (-2.0 / 20.0))), 4)
        for slot in m_track.get("fx_chain") or []:
            if slot.get("type") == "comp_pro" and float((slot.get("params") or {}).get("makeup_db", 0.0)) > 2.0:
                slot["params"]["makeup_db"] = round(float(slot["params"]["makeup_db"]) - 2.0, 2)
        m_track["fx_chain"] = _normalize_chain(m_track["fx_chain"])
        dirty_tracks.add(m_track["id"])

        att = 10.0 ** (-2.0 / 20.0)
        source_tracks = [tr for tr in tracks_by_id.values() if _is_source_track(tr) and not tr.get("mute") and not tr.get("muted")]
        hot_tracks = [tr for tr in source_tracks if float(tr.get("gain", 1.0)) > 0.75] or source_tracks
        for tr in hot_tracks:
            tr["gain"] = round(max(0.15, float(tr.get("gain", 1.0)) * att), 4)
            dirty_tracks.add(str(tr["id"]))
        for c in clips:
            if float(c.get("gain_db") or 0.0) > 2.0:
                c["gain_db"] = round(float(c["gain_db"]) - 2.0, 2)
                dirty_clips[str(c["id"])] = c
        fixes.append(f"limiter_tp(-1.0dBTP, 4x) on t-master + pulled down {len(hot_tracks)} hot tracks by -2dB")

    # 5. out_of_key_clash: scale_snap all non-drum MIDI tracks to (root, scale).
    if "out_of_key_clash" in fault_codes:
        notes_by_clip: dict[str, list[dict[str, Any]]] = {}
        for n in notes:
            notes_by_clip.setdefault(str(n.get("clip_id") or ""), []).append(n)
        snapped_notes = 0
        snapped_tracks = 0
        for tid, tr in tracks_by_id.items():
            if not _is_source_track(tr) or _is_drum_track(tr):
                continue
            track_clips = [c for c in clips if str(c.get("track_id") or "") == tid and not c.get("muted")]
            track_notes = [n for c in track_clips for n in notes_by_clip.get(str(c["id"]), [])]
            if not track_notes:
                continue
            updated = midi_tools.transform_notes(track_notes, "scale_snap", {"root": root, "scale": scale})
            changed_here = 0
            for old, new in zip(track_notes, updated):
                if old != new:
                    _save_record(con, pid, "notes", new)
                    changed_here += 1
            if changed_here:
                snapped_notes += changed_here
                snapped_tracks += 1
        if snapped_notes:
            fixes.append(f"scale_snap({snapped_notes} notes across {snapped_tracks} tracks -> {root} {scale})")

    # 6. monotonous_static_loop: expressive section-contour automation + gentle MIDI humanize.
    if "monotonous_static_loop" in fault_codes:
        total_ticks = _project_total_ticks(clips, notes)
        if total_ticks >= 4 * PPQ:
            t0 = 0
            t1 = int(round(total_ticks * 0.25))
            t2 = int(round(total_ticks * 0.55))
            t3 = int(round(total_ticks * 0.80))
            t4 = total_ticks
            lanes_added = 0
            for tid, tr in tracks_by_id.items():
                if not _is_source_track(tr) or tr.get("mute") or tr.get("muted"):
                    continue
                if _is_drum_track(tr) or _is_bass_track(tr):
                    _upsert_automation_lane(
                        con,
                        pid,
                        tid,
                        "gain_db",
                        [
                            {"tick": t0, "value": -2.5, "curve": "linear"},
                            {"tick": t1, "value": 0.0, "curve": "linear"},
                            {"tick": t2, "value": 1.2, "curve": "linear"},
                            {"tick": t3, "value": 0.0, "curve": "linear"},
                            {"tick": t4, "value": -3.0, "curve": "linear"},
                        ],
                    )
                    lanes_added += 1
                else:
                    _upsert_automation_lane(
                        con,
                        pid,
                        tid,
                        "lowpass_hz",
                        [
                            {"tick": t0, "value": 2200.0, "curve": "linear"},
                            {"tick": t1, "value": 6800.0, "curve": "linear"},
                            {"tick": t2, "value": 15500.0, "curve": "linear"},
                            {"tick": t3, "value": 12500.0, "curve": "linear"},
                            {"tick": t4, "value": 3000.0, "curve": "linear"},
                        ],
                    )
                    _upsert_automation_lane(
                        con,
                        pid,
                        tid,
                        "gain_db",
                        [
                            {"tick": t0, "value": -5.0, "curve": "linear"},
                            {"tick": t1, "value": -1.5, "curve": "linear"},
                            {"tick": t2, "value": 1.5, "curve": "linear"},
                            {"tick": t3, "value": 0.0, "curve": "linear"},
                            {"tick": t4, "value": -5.0, "curve": "linear"},
                        ],
                    )
                    _upsert_automation_lane(
                        con,
                        pid,
                        tid,
                        "reverb_wet",
                        [
                            {"tick": t0, "value": 0.26, "curve": "linear"},
                            {"tick": t1, "value": 0.14, "curve": "linear"},
                            {"tick": t2, "value": 0.18, "curve": "linear"},
                            {"tick": t3, "value": 0.22, "curve": "linear"},
                            {"tick": t4, "value": 0.32, "curve": "linear"},
                        ],
                    )
                    lanes_added += 3

            # Humanize MIDI note velocity & micro-timing for organic life.
            clip_bounds: dict[str, tuple[int, int]] = {}
            for c in clips:
                ln = int(c.get("length_ticks") or 0)
                off = int(c.get("offset_ticks") or 0)
                if ln > 0:
                    clip_bounds[str(c["id"])] = (off, off + ln)
            fresh_notes = _load_section(con, pid, "notes")
            humanized = 0
            if fresh_notes:
                h_notes = midi_tools.transform_notes(
                    fresh_notes,
                    "humanize",
                    {"timing_ticks": 9, "velocity_range": 8, "seed": 100 + iteration},
                    clip_bounds=clip_bounds,
                )
                for old, new in zip(fresh_notes, h_notes):
                    if old != new:
                        _save_record(con, pid, "notes", new)
                        humanized += 1
            fixes.append(f"section-contour automation ({lanes_added} lanes) + humanized {humanized} MIDI notes")

    # 7. dead_silence_dropout: lift severe gain dips and bridge uncovered timeline gaps.
    if "dead_silence_dropout" in fault_codes:
        bridged = 0
        # 7a. Lift extreme gain_db / lowpass_hz automation dips that mute playback.
        for lane in lanes:
            if not lane.get("enabled", True):
                continue
            param = lane.get("param")
            pts = deepcopy(lane.get("points") or [])
            lane_changed = False
            if param == "gain_db":
                for pt in pts:
                    if float(pt.get("value", 0.0)) < -18.0:
                        pt["value"] = -6.0
                        lane_changed = True
            elif param == "lowpass_hz":
                for pt in pts:
                    if float(pt.get("value", 20000.0)) < 180.0:
                        pt["value"] = 650.0
                        lane_changed = True
            if lane_changed:
                _save_record(con, pid, "automation", automation.normalize_lane({**lane, "points": pts}))
                bridged += 1

        # 7b. Find timeline gaps between active clips and extend preceding clip/pad sustain.
        active_clips = [
            c
            for c in clips
            if not c.get("muted")
            and int(c.get("length_ticks") or 0) > 0
            and str(c.get("track_id") or "") in tracks_by_id
            and _is_source_track(tracks_by_id[str(c["track_id"])])
            and not tracks_by_id[str(c["track_id"])].get("mute")
            and not tracks_by_id[str(c["track_id"])].get("muted")
        ]
        active_clips.sort(key=lambda c: (int(c.get("start_tick") or 0), int(c.get("length_ticks") or 0)))
        if active_clips:
            intervals: list[tuple[int, int]] = []
            for c in active_clips:
                s = int(c.get("start_tick") or 0)
                e = s + int(c.get("length_ticks") or 0)
                if not intervals or s > intervals[-1][1]:
                    intervals.append((s, e))
                else:
                    intervals[-1] = (intervals[-1][0], max(intervals[-1][1], e))
            gaps = [
                (intervals[i][1], intervals[i + 1][0])
                for i in range(len(intervals) - 1)
                if intervals[i + 1][0] - intervals[i][1] >= PPQ
            ]
            # Also check leading silence before first clip if >= 2 beats.
            if intervals[0][0] >= 2 * PPQ:
                first_clip = active_clips[0]
                shift = intervals[0][0]
                first_clip["start_tick"] = 0
                first_clip["length_ticks"] = int(first_clip["length_ticks"]) + shift
                if first_clip.get("kind") == "audio" or first_clip.get("audio_ref_id"):
                    first_clip["loop_enabled"] = True
                    first_clip.setdefault("loop_length_ticks", max(PPQ, int(first_clip["length_ticks"]) - shift))
                dirty_clips[str(first_clip["id"])] = first_clip
                bridged += 1

            for gap_start, gap_end in gaps:
                # Prefer unmuting a muted clip covering the gap, else extend a preceding pad/melodic clip.
                muted_bridge = next(
                    (
                        c
                        for c in clips
                        if c.get("muted")
                        and int(c.get("start_tick") or 0) <= gap_start
                        and int(c.get("start_tick") or 0) + int(c.get("length_ticks") or 0) >= gap_end
                    ),
                    None,
                )
                if muted_bridge is not None:
                    muted_bridge["muted"] = False
                    dirty_clips[str(muted_bridge["id"])] = muted_bridge
                    bridged += 1
                    continue
                preceding = [
                    c
                    for c in active_clips
                    if int(c.get("start_tick") or 0) + int(c.get("length_ticks") or 0) == gap_start
                ]
                if not preceding:
                    preceding = [c for c in active_clips if int(c.get("start_tick") or 0) < gap_start]
                if preceding:
                    def _pad_priority(c: dict[str, Any]) -> int:
                        role = str(tracks_by_id[str(c["track_id"])].get("role") or "").lower()
                        return 0 if role in ("pad", "strings", "chord", "piano") else 1 if not _is_drum_track(tracks_by_id[str(c["track_id"])]) else 2

                    chosen = min(preceding, key=_pad_priority)
                    old_len = int(chosen["length_ticks"])
                    new_len = gap_end - int(chosen.get("start_tick") or 0)
                    if new_len > old_len:
                        chosen["length_ticks"] = new_len
                        chosen["loop_enabled"] = True
                        if not chosen.get("loop_length_ticks"):
                            chosen["loop_length_ticks"] = max(PPQ, old_len)
                        dirty_clips[str(chosen["id"])] = chosen
                        bridged += 1
        if bridged:
            fixes.append(f"bridged {bridged} silence dropout gap(s)/automation dip(s)")

    # 8. boundary_click_dc_offset: 25 Hz highpass on t-master + >= 24 tick fades on audio clips.
    if "boundary_click_dc_offset" in fault_codes:
        m_track = _get_or_create_master(tracks_by_id)
        _upsert_eq_pro_band(
            m_track,
            band_type="highpass",
            freq=25.0,
            gain=0.0,
            q=0.707,
            mode="stereo",
            match_range=(20.0, 35.0),
            match_types=("highpass",),
            prepend=True,
        )
        dirty_tracks.add(m_track["id"])
        faded = 0
        for c in clips:
            is_audio = c.get("kind") == "audio" or bool(c.get("audio_ref_id"))
            if not is_audio:
                continue
            max_fade = max(0, int(c.get("length_ticks") or 0) // 2)
            target_fade = min(24, max_fade)
            cur_in = int(c.get("fade_in_ticks") or 0)
            cur_out = int(c.get("fade_out_ticks") or 0)
            if cur_in < target_fade or cur_out < target_fade:
                c["fade_in_ticks"] = max(cur_in, target_fade)
                c["fade_out_ticks"] = max(cur_out, target_fade)
                dirty_clips[str(c["id"])] = c
                faded += 1
        fixes.append(f"highpass(25Hz) on t-master + >=24-tick fades on {faded} audio clip(s)")

    # 9. Gentle polish fallback if critic says needs revision with no explicit fault codes yet.
    if not fixes and eval_cur.get("verdict") != "release_ready":
        m_track = master.find(tracks_by_id.values())
        if m_track is None or not m_track.get("fx_chain"):
            m_track = _get_or_create_master(tracks_by_id)
            prof = master_profile if master_profile in master.PROFILES else "streaming_balanced"
            m_track["fx_chain"] = master.profile_chain(prof, master.DEFAULT_CEILING_DBTP)
            m_track["master_profile"] = prof
            dirty_tracks.add(m_track["id"])
            fixes.append(f"applied baseline master profile ({prof}) on t-master")
        elif metrics.get("true_peak_dbtp") is not None and float(metrics["true_peak_dbtp"]) > -0.8:
            _ensure_master_limiter(m_track, ceiling_dbtp=-1.0)
            dirty_tracks.add(m_track["id"])
            fixes.append("enforced limiter_tp(-1.0dBTP) headroom on t-master")

    # Persist all mutated tracks and clips with full validation.
    for tid in sorted(dirty_tracks):
        tr = tracks_by_id[tid]
        main._validate_track_record(tr)
        _save_record(con, pid, "tracks", tr)
    for cid in sorted(dirty_clips):
        valid_clip = automation.validate_clip_record(dirty_clips[cid])
        _save_record(con, pid, "clips", valid_clip)

    return fixes


def _resolve_project_duration_s(project: dict[str, Any]) -> float:
    max_tick = _project_total_ticks(project.get("clips") or [], project.get("notes") or [])
    if max_tick <= 0:
        return 0.0
    try:
        tm = TimeMap.from_project(project)
        return float(tm.tick_to_seconds(max_tick))
    except ValueError:
        bpm = max(20, int(project.get("bpm") or 120))
        return max_tick / ((bpm / 60.0) * PPQ)


def _render_candidate(
    app_dir: Path,
    work_con: sqlite3.Connection,
    pid: str,
    *,
    sample_rate: int,
    bit_depth: int,
    output_name: str,
) -> tuple[str, float]:
    proj_state = main._load(work_con, pid, sections=main.SECTIONS)
    duration_s = _resolve_project_duration_s(proj_state)
    if duration_s <= 0.0:
        raise ReviseError("revise.empty_project", "Project has no active audio clips or MIDI notes to render")
    render_args: dict[str, Any] = {
        "format": "wav",
        "sample_rate": sample_rate,
        "bit_depth": bit_depth,
        "output_name": output_name,
    }
    if duration_s > MAX_PREVIEW_SECONDS:
        render_args["start_seconds"] = 0.0
        render_args["end_seconds"] = MAX_PREVIEW_SECONDS
    try:
        res = arrangement_render.render_arrangement(app_dir, proj_state, render_args)
    except arrangement_render.ArrangementRenderError as exc:
        raise ReviseError(exc.code, str(exc)) from None
    rel = str(res.get("relative_path") or "")
    if not rel:
        raise ReviseError("revise.render_failed", "Arrangement render did not produce a WAV path")
    return rel, duration_s


def _stored_producer_meta(con: sqlite3.Connection, pid: str) -> dict[str, Any]:
    row = con.execute(
        "SELECT record_json FROM daw_records WHERE project_id=? AND section='meta' AND id='producer'",
        (pid,),
    ).fetchone()
    if row is None:
        return {}
    try:
        doc = json.loads(row[0])
        return doc if isinstance(doc, dict) else {}
    except ValueError:
        return {}


def _resolve_audio_ref_relpath(con: sqlite3.Connection, pid: str, ref_id: str) -> str:
    row = con.execute(
        "SELECT record_json FROM daw_records WHERE project_id=? AND section='audio_refs' AND id=?",
        (pid, ref_id),
    ).fetchone()
    if row is None:
        raise ReviseError("daw.not_found", f"Audio reference {ref_id!r} not found")
    rec = json.loads(row[0])
    rel = str(rec.get("relative_path") or "").strip()
    if not rel:
        raise ReviseError("daw.bad_field", f"Audio reference {ref_id!r} has no relative_path")
    return rel


def _trim_result_to_budget(result: dict[str, Any]) -> dict[str, Any]:
    """Ensure the returned JSON strictly stays under MAX_RESPONSE_BYTES (< 24 KB)."""
    if len(json.dumps(result, separators=(",", ":")).encode("utf-8")) <= MAX_RESPONSE_BYTES:
        return result
    trimmed = deepcopy(result)
    for item in trimmed.get("iterations") or []:
        if isinstance(item, dict) and isinstance(item.get("fixes_applied"), list):
            item["fixes_applied"] = [str(s)[:100] for s in item["fixes_applied"][:8]]
        if isinstance(item, dict) and isinstance(item.get("rollback_reason"), str):
            item["rollback_reason"] = item["rollback_reason"][:100]
    return trimmed


def auto_produce(app_dir: Path, con: sqlite3.Connection, project: dict | None, args: dict) -> dict:
    """Compose (or audit an existing song), evaluate with critic, and iteratively self-improve.

    Revision-checked and `request_id`-idempotent. Any iteration that fails the loudness-matched
    A/B gate (`critic.compare_ab(...)[keep_b] is False`) is rolled back atomically to the exact
    pre-iteration project state.
    """
    critic_mod = _critic_module()
    root_dir = Path(app_dir).resolve()
    try:
        backends.assert_off_c_drive(root_dir, "auto_produce workspace")
    except backends.BackendError as exc:
        raise ReviseError(exc.code, str(exc)) from None

    if not isinstance(args, dict):
        raise ReviseError("daw.bad_field", "args must be an object")

    pid = args.get("project_id", (project or {}).get("id") if isinstance(project, dict) else None)
    if not isinstance(pid, str) or not pid.strip():
        raise ReviseError("daw.bad_field", "project_id is required")
    pid = pid.strip()
    if isinstance(project, dict) and project.get("id") and project.get("id") != pid:
        raise ReviseError("daw.bad_field", "Invalid project_id")

    req_raw = args.get("request_id")
    expected = args.get("expected_revision")
    if (
        not isinstance(req_raw, str)
        or not req_raw.strip()
        or len(req_raw) > 128
        or type(expected) is not int
        or expected < 1
    ):
        raise ReviseError("daw.bad_field", "request_id and a positive expected_revision are required")
    req_id = req_raw.strip()

    prompt = args.get("prompt", "")
    if not isinstance(prompt, str) or len(prompt) > 1000:
        raise ReviseError("daw.bad_field", "prompt must be a string of at most 1000 characters")

    bars = _bounded_int(args.get("bars", 16), "bars", 4, 128)
    seed = _bounded_int(args.get("seed", 0), "seed", 0, 2**32 - 1)
    max_iterations = _bounded_int(args.get("max_iterations", 2), "max_iterations", 0, 4)
    target_score = _bounded_float(args.get("target_score", 85.0), "target_score", 50.0, 100.0)

    critic_mode = str(args.get("critic_mode", "auto") or "auto").strip().lower()
    if critic_mode not in VALID_CRITIC_MODES:
        raise ReviseError("daw.bad_field", f"critic_mode must be one of {sorted(VALID_CRITIC_MODES)}")

    engine = str(args.get("engine", "auto") or "auto").strip().lower()
    if engine not in VALID_ENGINES:
        raise ReviseError("daw.bad_field", f"engine must be one of {sorted(VALID_ENGINES)}")

    sample_rate = args.get("sample_rate", 44100)
    if isinstance(sample_rate, bool) or sample_rate not in (44100, 48000):
        raise ReviseError("daw.bad_field", "sample_rate must be 44100 or 48000")

    bit_depth = args.get("bit_depth", 24)
    if isinstance(bit_depth, bool) or bit_depth not in (16, 24):
        raise ReviseError("daw.bad_field", "bit_depth must be 16 or 24")

    skip_compose = args.get("skip_compose", False)
    if not isinstance(skip_compose, bool):
        raise ReviseError("daw.bad_field", "skip_compose must be a boolean")

    bpm_arg = args.get("bpm")
    if bpm_arg is not None:
        bpm_arg = _bounded_int(bpm_arg, "bpm", 20, 320)

    raw_ref_path = args.get("reference_wav_path")
    raw_ref_id = args.get("reference_audio_ref_id")
    if raw_ref_path is not None and not isinstance(raw_ref_path, (str, Path)):
        raise ReviseError("daw.bad_field", "reference_wav_path must be a string")
    if raw_ref_id is not None and not isinstance(raw_ref_id, str):
        raise ReviseError("daw.bad_field", "reference_audio_ref_id must be a string")
    ref_path_str = str(raw_ref_path).strip() if raw_ref_path is not None else ""
    ref_id_str = (raw_ref_id or "").strip()
    if ref_path_str and ref_id_str:
        raise ReviseError("daw.bad_field", "Provide at most one of reference_wav_path or reference_audio_ref_id")

    canonical_args = {
        k: (str(v) if isinstance(v, Path) else v)
        for k, v in args.items()
    }
    canonical_args["project_id"] = pid
    digest = hashlib.sha256(
        json.dumps(canonical_args, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    # Phase 1: Consistent read check for replay, revision, snapshot, and metadata defaults.
    with db.read_tx(con):
        row = con.execute("SELECT id, name, bpm, revision FROM daw_projects WHERE id=?", (pid,)).fetchone()
        if row is None:
            raise ReviseError("daw.not_found", f"Project {pid!r} not found")
        seen = con.execute(
            "SELECT tool, args_sha256, response_json FROM daw_requests WHERE project_id=? AND request_id=?",
            (pid, req_id),
        ).fetchone()
        if seen is not None:
            if seen[0] != "auto_produce" or seen[1] != digest:
                raise ReviseError(
                    "daw.request_conflict",
                    "request_id already used with a different or unverifiable command",
                )
            return json.loads(seen[2])
        cur_rev = int(row["revision"])
        if cur_rev != expected:
            raise ReviseError("daw.revision_conflict", "Revision conflict", current_revision=cur_rev)
        initial_snap = _snapshot_project(con, pid)
        stored_meta = _stored_producer_meta(con, pid)
        if ref_id_str:
            ref_path_str = _resolve_audio_ref_relpath(con, pid, ref_id_str)

    if ref_path_str:
        try:
            audio_meter.resolve_meter_wav_path(root_dir, ref_path_str)
        except audio_meter.AudioMeterError as exc:
            raise ReviseError(exc.code, str(exc)) from None

    # Resolve genre, root, scale, master_profile, target_lufs.
    stored_brief = stored_meta.get("musical_brief") if isinstance(stored_meta.get("musical_brief"), dict) else {}
    raw_genre = args.get("genre") or args.get("style")
    if raw_genre is None:
        if skip_compose:
            raw_genre = stored_meta.get("genre") or stored_meta.get("style") or genres.match_genre_from_prompt(prompt) or "dark_minimal_techno"
        else:
            raw_genre = genres.match_genre_from_prompt(prompt) or "dark_minimal_techno"
    if not isinstance(raw_genre, str) or raw_genre.strip().lower() not in genres.GENRE_PACKS:
        raise ReviseError("daw.bad_field", f"Unknown genre/style {raw_genre!r}")
    genre = raw_genre.strip().lower()
    pack = genres.GENRE_PACKS[genre]

    root_val = args.get("root") or (stored_brief.get("root") if skip_compose else None) or pack["default_root"]
    scale_val = args.get("scale") or (stored_brief.get("scale") if skip_compose else None) or pack["default_scale"]
    if not isinstance(root_val, str) or root_val not in theory.ROOT_TO_PC:
        raise ReviseError("daw.bad_field", f"Unknown root {root_val!r}")
    if not isinstance(scale_val, str) or scale_val not in theory.SCALES:
        raise ReviseError("daw.bad_field", f"Unknown scale {scale_val!r}")

    if engine == "synth_kit" and genre not in producer.STYLE_TEMPLATES:
        raise ReviseError(
            "daw.bad_field",
            f"Genre {genre!r} requires engine='midi_composer' (synth_kit supports {', '.join(producer.STYLE_TEMPLATES)})",
        )
    if engine == "synth_kit" and not skip_compose and bars < 16:
        raise ReviseError("daw.bad_field", "synth_kit requires bars >= 16 (use engine='midi_composer' or 'auto')")

    master_profile = str(pack.get("master_profile") or "streaming_balanced")
    target_lufs = float(pack.get("target_lufs", -14.0))

    run_tag = uuid.uuid4().hex[:10]
    created_renders: list[Path] = []
    winning_render_abs: Path | None = None

    try:
        with closing(_clone_into_memory(initial_snap, pid)) as work_con:
            # --- Step 1: Draft 1 (compose unless skip_compose=True) ---
            if not skip_compose:
                work_proj = main._load(work_con, pid, sections=("tracks", "clips", "audio_refs", "markers", "meta"))
                use_midi = (
                    engine == "midi_composer"
                    or (engine == "auto" and (genre not in producer.STYLE_TEMPLATES or bars < 16))
                )
                compose_args: dict[str, Any] = {
                    "project_id": pid,
                    "request_id": f"ap-draft1-{run_tag}",
                    "expected_revision": int(work_proj["revision"]),
                    "genre": genre,
                    "style": genre,
                    "root": root_val,
                    "scale": scale_val,
                    "bars": bars,
                    "seed": seed,
                    "prompt": prompt,
                }
                if bpm_arg is not None:
                    compose_args["bpm"] = bpm_arg
                if args.get("meter") is not None:
                    compose_args["meter"] = args["meter"]
                try:
                    if use_midi:
                        composer.commit_composition(root_dir, work_con, work_proj, compose_args)
                    else:
                        compose_args["engine"] = "synth_kit"
                        producer.commit_session_plan(root_dir, work_con, work_proj, compose_args)
                except (composer.ComposerError, producer.ProducerError, backends.BackendError) as exc:
                    raise ReviseError(getattr(exc, "code", "revise.compose_failed"), str(exc)) from None

            draft1_rel, _dur_s = _render_candidate(
                root_dir,
                work_con,
                pid,
                sample_rate=sample_rate,
                bit_depth=bit_depth,
                output_name=f"{pid}-ap-{run_tag}-draft1",
            )
            created_renders.append((root_dir / draft1_rel).resolve())

            # --- Step 2: Evaluate Draft 1 ---
            try:
                eval_draft1 = critic_mod.evaluate_audio(
                    root_dir,
                    draft1_rel,
                    genre=genre,
                    root=root_val,
                    scale=scale_val,
                    prompt=prompt,
                    mode=critic_mode,
                    target_lufs=target_lufs,
                    read_only=False,
                )
            except Exception as exc:
                raise ReviseError(getattr(exc, "code", "revise.critic_failed"), str(exc)) from None

            draft1_score = round(float(eval_draft1["score"]), 2)
            draft1_fault_count = len(eval_draft1.get("faults") or [])
            best_eval = eval_draft1
            best_render_rel = draft1_rel
            best_snap = _snapshot_project(work_con, pid)
            iterations: list[dict[str, Any]] = []

            # --- Step 3: Iterative Surgical Revision Loop ---
            for iteration in range(1, max_iterations + 1):
                cur_verdict = str(best_eval.get("verdict") or "")
                cur_score = float(best_eval["score"])
                if cur_verdict == "release_ready" and cur_score >= target_score and not (ref_path_str and iteration == 1):
                    break

                pre_snap = _snapshot_project(work_con, pid)
                fixes_applied = plan_targeted_fixes(
                    work_con,
                    pid,
                    best_eval,
                    genre,
                    root_val,
                    scale_val,
                    iteration,
                    app_dir=root_dir,
                    reference_wav_path=ref_path_str if iteration == 1 else None,
                    cur_render_path=best_render_rel,
                    master_profile=master_profile,
                )
                if not fixes_applied:
                    break

                cand_rel, _ = _render_candidate(
                    root_dir,
                    work_con,
                    pid,
                    sample_rate=sample_rate,
                    bit_depth=bit_depth,
                    output_name=f"{pid}-ap-{run_tag}-iter{iteration}",
                )
                created_renders.append((root_dir / cand_rel).resolve())

                try:
                    cand_eval = critic_mod.evaluate_audio(
                        root_dir,
                        cand_rel,
                        genre=genre,
                        root=root_val,
                        scale=scale_val,
                        prompt=prompt,
                        mode=critic_mode,
                        target_lufs=target_lufs,
                        read_only=False,
                    )
                    ab = critic_mod.compare_ab(best_eval, cand_eval)
                except Exception as exc:
                    raise ReviseError(getattr(exc, "code", "revise.critic_failed"), str(exc)) from None

                keep_b = bool(ab.get("keep_b", False))
                cand_score = round(float(cand_eval["score"]), 2)
                delta_score = round(float(ab.get("delta_score", cand_score - cur_score)), 2)
                cand_faults = [
                    str(f.get("code"))
                    for f in (cand_eval.get("faults") or [])
                    if isinstance(f, dict) and f.get("code")
                ]

                iter_entry: dict[str, Any] = {
                    "iteration": iteration,
                    "score": cand_score,
                    "verdict": str(cand_eval.get("verdict") or ""),
                    "fault_codes": cand_faults,
                    "fixes_applied": fixes_applied,
                    "kept": keep_b,
                    "delta_score": delta_score,
                }
                if not keep_b:
                    reason = str(ab.get("summary") or "Candidate did not improve upon current best")[:160]
                    iter_entry["rollback_reason"] = reason
                iterations.append(iter_entry)

                if keep_b:
                    best_eval = cand_eval
                    best_render_rel = cand_rel
                    best_snap = _snapshot_project(work_con, pid)
                else:
                    # Atomic rollback to exact pre-iteration snapshot and halt blind retries.
                    _restore_project_state(work_con, pid, pre_snap)
                    best_snap = pre_snap
                    break

            # --- Step 4: Final Atomic Commit to live SQLite database ---
            final_score = round(float(best_eval["score"]), 2)
            final_verdict = str(best_eval.get("verdict") or "")
            final_fault_count = len(best_eval.get("faults") or [])
            kept_any = any(bool(it["kept"]) for it in iterations)
            improved = bool(
                final_score > draft1_score
                or (kept_any and final_fault_count < draft1_fault_count)
            )
            ears_mode = str(best_eval.get("ears_mode") or critic_mode or "deterministic")

            # Prepare updated meta/producer provenance without disturbing any rolled-back musical records.
            work_meta = _stored_producer_meta(work_con, pid)
            prov = deepcopy(work_meta.get("provenance")) if isinstance(work_meta.get("provenance"), dict) else {}
            history = list(prov.get("auto_produce_runs") or [])[-7:]
            history.append({
                "genre": genre,
                "draft1_score": draft1_score,
                "final_score": final_score,
                "final_verdict": final_verdict,
                "iterations_run": len(iterations),
                "improved": improved,
                "final_render_path": best_render_rel,
            })
            prov["auto_produce_runs"] = history
            updated_meta = {
                **work_meta,
                "id": "producer",
                "style": work_meta.get("style") or genre,
                "genre": work_meta.get("genre") or genre,
                "provenance": prov,
            }

            with db.tx(con):
                row = con.execute("SELECT revision FROM daw_projects WHERE id=?", (pid,)).fetchone()
                if row is None:
                    raise ReviseError("daw.not_found", f"Project {pid!r} not found")
                seen = con.execute(
                    "SELECT tool, args_sha256, response_json FROM daw_requests WHERE project_id=? AND request_id=?",
                    (pid, req_id),
                ).fetchone()
                if seen is not None:
                    if seen[0] != "auto_produce" or seen[1] != digest:
                        raise ReviseError(
                            "daw.request_conflict",
                            "request_id already used with a different or unverifiable command",
                        )
                    return json.loads(seen[2])
                live_rev = int(row["revision"])
                if live_rev != expected:
                    raise ReviseError("daw.revision_conflict", "Revision conflict", current_revision=live_rev)

                _restore_project_state(con, pid, best_snap, restore_revision=False)
                _save_record(con, pid, "meta", updated_meta)
                main._validate_integrity(con, pid)

                final_rev = live_rev + 1
                now = time.time_ns()
                con.execute(
                    "UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?",
                    (final_rev, now, pid),
                )
                db.bump(con, "auto_produce", now)

                result = _trim_result_to_budget({
                    "project_id": pid,
                    "revision": final_rev,
                    "genre": genre,
                    "draft1_score": draft1_score,
                    "final_score": final_score,
                    "final_verdict": final_verdict,
                    "improved": improved,
                    "iterations_run": len(iterations),
                    "iterations": iterations,
                    "final_render_path": best_render_rel,
                    "ears_mode": ears_mode,
                })
                con.execute(
                    "INSERT INTO daw_requests (project_id, request_id, tool, args_sha256, response_json, created_at_ns) "
                    "VALUES (?,?,?,?,?,?)",
                    (pid, req_id, "auto_produce", digest, json.dumps(result, separators=(",", ":")), now),
                )
                db.prune_requests(con, pid)

            winning_render_abs = (root_dir / best_render_rel).resolve()
            return result
    finally:
        # Remove superseded or rejected candidate renders; keep only the committed winner.
        for path in created_renders:
            if winning_render_abs is None or path != winning_render_abs:
                with suppress(OSError):
                    path.unlink(missing_ok=True)
