"""The Master Bus: one track that every other track ends in.

Its record has the ID t-master and holds an ordinary fx_chain. arrangement_render sends the summed
mix through that chain, and then through its own 4x true-peak limiter and TPDF dither. Stems,
freezes and bounces are taken before the Master Bus.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import time

import backends
import db
import fx

MASTER_ID = "t-master"
DEFAULT_CEILING_DBTP = -1.0
ACTIONS = ("get_chain", "set_chain", "auto_master")


class MasterError(backends.BackendError):
    """A Master Bus request that cannot be carried out."""


def _bands(*bands):
    return [dict(zip(("type", "freq", "gain", "q", "mode"), band)) for band in bands]


# The settings of each processor, in signal order. Every profile ends in the true-peak limiter.
PROFILES = {
    "club_techno": {
        "eq_pro": {"bands": _bands(("highpass", 28, 0, .707, "stereo"), ("lowshelf", 62, 1.5, .8, "stereo"),
                                   ("peak", 280, -1.5, 1, "mid"), ("highshelf", 9500, 1.5, .707, "side"))},
        "comp_pro": dict(mode="vca", threshold=-16, ratio=2, knee=6, attack=.03, release=.12, sc_hpf_hz=110,
                         rms_mix=.5, makeup_db=1.5),
        "ms_imager": dict(width=1.1, mono_below_hz=130),
        "saturator_os": dict(mode="tape", drive=1.6, tone=18000, wet=.25),
        "limiter_tp": dict(lookahead_ms=5, release_ms=50),
    },
    "streaming_balanced": {
        "eq_pro": {"bands": _bands(("highpass", 25, 0, .707, "stereo"), ("peak", 250, -.8, .9, "stereo"),
                                   ("highshelf", 11000, 1, .707, "stereo"))},
        "comp_pro": dict(mode="vca", threshold=-18, ratio=1.6, knee=10, attack=.03, release=.2, sc_hpf_hz=90,
                         rms_mix=.7, makeup_db=1),
        "ms_imager": dict(width=1.05, mono_below_hz=130),
        "limiter_tp": dict(lookahead_ms=5, release_ms=80),
    },
    "jazz_acoustic": {
        "eq_pro": {"bands": _bands(("highpass", 25, 0, .707, "stereo"), ("lowshelf", 110, .5, .707, "stereo"),
                                   ("highshelf", 10000, .8, .707, "stereo"))},
        "comp_pro": dict(mode="opto", threshold=-16, ratio=1.4, knee=12, attack=.03, release=.25, sc_hpf_hz=80,
                         rms_mix=1, makeup_db=.5),
        "ms_imager": dict(width=1, mono_below_hz=130),
        "limiter_tp": dict(lookahead_ms=6, release_ms=150),
    },
    "rock_metal": {
        "eq_pro": {"bands": _bands(("highpass", 32, 0, .707, "stereo"), ("peak", 90, 1, 1, "stereo"),
                                   ("peak", 350, -1.5, .9, "stereo"), ("peak", 3200, 1, .8, "mid"),
                                   ("highshelf", 9000, 1.2, .707, "stereo"))},
        "comp_pro": dict(mode="vca", threshold=-16, ratio=2.2, knee=4, attack=.02, release=.1, sc_hpf_hz=100,
                         rms_mix=.4, makeup_db=1.5),
        "ms_imager": dict(width=1.1, mono_below_hz=130),
        "saturator_os": dict(mode="tube", drive=1.5, tone=17000, wet=.2),
        "limiter_tp": dict(lookahead_ms=4, release_ms=50),
    },
    "orchestral_wide": {
        "eq_pro": {"bands": _bands(("highpass", 20, 0, .707, "stereo"), ("highshelf", 9000, 1, .707, "side"))},
        "comp_pro": dict(mode="opto", threshold=-14, ratio=1.3, knee=12, attack=.05, release=.4, sc_hpf_hz=60,
                         rms_mix=1, makeup_db=.3),
        "ms_imager": dict(width=1.2, mono_below_hz=130),
        "limiter_tp": dict(lookahead_ms=8, release_ms=200),
    },
    "hiphop_trap": {
        "eq_pro": {"bands": _bands(("highpass", 24, 0, .707, "stereo"), ("lowshelf", 55, 2, .8, "stereo"),
                                   ("peak", 300, -1.5, 1, "mid"), ("highshelf", 10000, 1.5, .707, "stereo"))},
        "comp_pro": dict(mode="fet", threshold=-14, ratio=2, knee=6, attack=.03, release=.1, sc_hpf_hz=120,
                         rms_mix=.3, makeup_db=1),
        "ms_imager": dict(width=1.08, mono_below_hz=130),
        "saturator_os": dict(mode="tape", drive=1.8, tone=18000, wet=.3),
        "limiter_tp": dict(lookahead_ms=5, release_ms=60),
    },
}


def is_master(track: dict) -> bool:
    """Whether a track record is the Master Bus. Older editors store it as a plain bus."""
    return track.get("id") == MASTER_ID or track.get("kind") == "master"


def find(tracks) -> dict | None:
    found = [t for t in tracks or () if isinstance(t, dict) and is_master(t)]
    return next((t for t in found if t.get("id") == MASTER_ID), found[0] if found else None)


def ceiling(track: dict | None) -> float | None:
    """The ceiling in dBTP that the last active limiter of a Master Bus asks for."""
    for effect in reversed((track or {}).get("fx_chain") or []):
        if isinstance(effect, dict) and effect.get("type") == "limiter_tp" and effect.get("enabled", True) is not False:
            value = (effect.get("params") or {}).get("ceiling_dbtp", DEFAULT_CEILING_DBTP)
            return float(value) if type(value) in (int, float) and -24 <= value <= 0 else None
    return None


def profile_chain(profile: str, ceiling_dbtp: float = DEFAULT_CEILING_DBTP) -> list[dict]:
    """Return the normalized rack of a mastering profile."""
    if profile not in PROFILES:
        raise MasterError("daw.bad_field", f"profile must be one of {', '.join(PROFILES)}")
    if type(ceiling_dbtp) not in (int, float) or not -24 <= ceiling_dbtp <= 0:
        raise MasterError("daw.bad_field", "ceiling_dbtp must be between -24 and 0")
    settings = deepcopy(PROFILES[profile])
    settings["limiter_tp"]["ceiling_dbtp"] = ceiling_dbtp
    return fx.normalize([{"type": kind, "params": params} for kind, params in settings.items()])


def _project(con, pid):
    row = con.execute("SELECT revision FROM daw_projects WHERE id=?", (pid,)).fetchone() if isinstance(pid, str) else None
    if row is None:
        raise MasterError("daw.not_found", f"Missing project {pid!r}")
    return int(row[0])


def _tracks(con, pid):
    rows = con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section='tracks' ORDER BY id", (pid,))
    return [json.loads(raw) for (raw,) in rows]


def _summary(pid, revision, track, action):
    return {"project_id": pid, "revision": revision, "action": action, "track_id": (track or {}).get("id", MASTER_ID),
            "chain": (track or {}).get("fx_chain") or [], "exists": track is not None}


def _apply(con, pid, args):
    """Write the new chain and return the saved record."""
    if args["action"] == "auto_master":
        profile = args.get("profile", "streaming_balanced")
        chain = profile_chain(profile, args.get("ceiling_dbtp", DEFAULT_CEILING_DBTP))
    else:
        profile = None
        try:
            chain = fx.normalize(args.get("chain"))
        except ValueError as exc:
            raise MasterError("daw.bad_field", str(exc)) from exc
    # An existing record keeps its name, level and kind. Only the rack changes.
    track = find(_tracks(con, pid)) or {"id": MASTER_ID, "name": "Master", "kind": "master", "gain": 1.0, "pan": 0.0}
    track = dict(track, fx_chain=chain)
    if profile:
        track["master_profile"] = profile
    else:
        track.pop("master_profile", None)
    raw = json.dumps(track, separators=(",", ":"))
    if len(json.dumps({"ok": True, "records": [raw]}).encode()) >= 35000:
        raise MasterError("daw.response_too_large", "Record exceeds the project readback limit")
    con.execute("INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,'tracks',?,?)",
                (pid, track["id"], raw))
    return track


def master_action(app_dir: Path, con, project: dict, args: dict) -> dict:
    """Read the Master Bus rack, replace it, or set it up from a mastering profile.

    set_chain and auto_master need a request_id and the expected_revision. Repeating a request_id
    with the same arguments returns the first answer without changing anything.
    """
    action, pid = args.get("action"), args.get("project_id", (project or {}).get("id"))
    if action not in ACTIONS:
        raise MasterError("daw.bad_field", f"action must be one of {', '.join(ACTIONS)}")
    if project and project.get("id") != pid:
        raise MasterError("daw.bad_field", "Invalid project_id")
    if action == "get_chain":
        with db.read_tx(con):
            revision = _project(con, pid)
            track = find(_tracks(con, pid))
        limit = ceiling(track)
        return {**_summary(pid, revision, track, action),
                "ceiling_dbtp": DEFAULT_CEILING_DBTP if limit is None else limit,
                "profile": (track or {}).get("master_profile"), "profiles": list(PROFILES)}

    request, expected = args.get("request_id"), args.get("expected_revision")
    if (not isinstance(request, str) or not request.strip() or len(request) > 128
            or type(expected) is not int or expected < 1):
        raise MasterError("daw.bad_field", "request_id and a positive expected_revision are required")
    request = request.strip()
    digest = hashlib.sha256(json.dumps(dict(args, project_id=pid), sort_keys=True,
                                       separators=(",", ":")).encode()).hexdigest()
    with db.tx(con):
        revision = _project(con, pid)
        seen = con.execute("SELECT tool, args_sha256, response_json FROM daw_requests WHERE project_id=? AND request_id=?",
                           (pid, request)).fetchone()
        if seen is not None:
            if seen[0] != "master_action" or seen[1] != digest:
                raise MasterError("daw.request_conflict", "request_id already used with a different or unverifiable command")
            return json.loads(seen[2])
        if revision != expected:
            raise MasterError("daw.revision_conflict", "Revision conflict", current_revision=revision)
        track = _apply(con, pid, args)
        now = time.time_ns()
        con.execute("UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?", (revision + 1, now, pid))
        db.bump(con, "master_action", now)
        result = _summary(pid, revision + 1, track, action)
        if "master_profile" in track:
            result.update(profile=track["master_profile"], ceiling_dbtp=ceiling(track))
        con.execute("INSERT INTO daw_requests (project_id, request_id, tool, args_sha256, response_json, created_at_ns) "
                    "VALUES (?,?,?,?,?,?)",
                    (pid, request, "master_action", digest, json.dumps(result, separators=(",", ":")), now))
        db.prune_requests(con, pid)
    return result
