"""Track automation lanes and audio/loop clip validation for Rocko DAW."""
from __future__ import annotations

import bisect
import hashlib
import json
import math
from typing import Any

PPQ = 480
# Up to 4+ hours at 320 BPM (480 PPQ * 4 beats/bar * 25000 bars).
MAX_TIMELINE_TICK = 48_000_000
# Bounded so any single persisted automation lane fits cleanly inside the 36 KB bridge readback budget.
MAX_POINTS_PER_LANE = 500
MAX_SERIALIZED_LANE_CHARS = 30_000
VALID_CURVES = frozenset({"linear", "exp", "step"})

# param -> (min_value, max_value, default_value, log_scale)
AUTOMATION_PARAMS: dict[str, tuple[float, float, float, bool]] = {
    "lowpass_hz": (20.0, 20000.0, 20000.0, True),
    "lowpass_q": (0.5, 18.0, 0.707, False),
    "highpass_hz": (20.0, 12000.0, 20.0, True),
    "gain_db": (-60.0, 12.0, 0.0, False),
    "pan": (-1.0, 1.0, 0.0, False),
    "reverb_wet": (0.0, 1.0, 0.0, False),
    "delay_wet": (0.0, 1.0, 0.0, False),
    "sidechain_depth": (0.0, 1.0, 0.0, False),
}


def deterministic_lane_id(track_id: str, param: str) -> str:
    """Bounded (<= 48 chars), unique, deterministic lane id for (track_id, param)."""
    raw = f"auto-{track_id}-{param}"
    if len(raw) <= 80:
        return raw
    digest = hashlib.sha256(f"{track_id}\0{param}".encode("utf-8")).hexdigest()[:16]
    return f"auto-{digest}-{param}"


def _finite_number(value: Any, name: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number between {low} and {high}")
    fval = float(value)
    if not math.isfinite(fval) or not (low <= fval <= high):
        raise ValueError(f"{name} must be between {low} and {high}")
    return fval


def _bounded_int(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer between {low} and {high}")
    if not (low <= value <= high):
        raise ValueError(f"{name} must be an integer between {low} and {high}")
    return value


def normalize_points(points: Any, param: str) -> list[dict[str, Any]]:
    if param not in AUTOMATION_PARAMS:
        raise ValueError(f"Unsupported automation param {param!r}; expected one of {sorted(AUTOMATION_PARAMS)}")
    low, high, _, _ = AUTOMATION_PARAMS[param]
    if not isinstance(points, list):
        raise ValueError("points must be a list of {tick, value, curve?} objects")
    if len(points) > MAX_POINTS_PER_LANE:
        raise ValueError(f"automation lane exceeds {MAX_POINTS_PER_LANE} breakpoints")

    by_tick: dict[int, dict[str, Any]] = {}
    for idx, pt in enumerate(points):
        if not isinstance(pt, dict):
            raise ValueError(f"points[{idx}] must be an object")
        unexpected = set(pt) - {"tick", "value", "curve"}
        if unexpected:
            raise ValueError(f"points[{idx}] has unsupported fields: {', '.join(sorted(unexpected))}")
        if "tick" not in pt or "value" not in pt:
            raise ValueError(f"points[{idx}] requires tick and value")
        tick = _bounded_int(pt["tick"], f"points[{idx}].tick", 0, MAX_TIMELINE_TICK)
        val = _finite_number(pt["value"], f"points[{idx}].value", low, high)
        curve = str(pt.get("curve") or "linear").strip().lower()
        if curve not in VALID_CURVES:
            raise ValueError(f"points[{idx}].curve must be one of {sorted(VALID_CURVES)}")
        by_tick[tick] = {"tick": tick, "value": round(val, 6), "curve": curve}

    return [by_tick[t] for t in sorted(by_tick)]


def normalize_lane(record: Any, *, lane_id: str | None = None) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise ValueError("automation lane record must be an object")
    track_id = str(record.get("track_id") or "").strip()
    if not (1 <= len(track_id) <= 120):
        raise ValueError("automation lane track_id must be 1..120 characters")
    param = str(record.get("param") or "").strip()
    if param not in AUTOMATION_PARAMS:
        raise ValueError(f"automation param must be one of {sorted(AUTOMATION_PARAMS)}")
    rid = str(lane_id if lane_id is not None else record.get("id") or deterministic_lane_id(track_id, param)).strip()
    if not (1 <= len(rid) <= 120):
        raise ValueError("automation lane id must be 1..120 characters")
    points = normalize_points(record.get("points", []), param)
    enabled = record.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("automation enabled must be boolean")
    generated = record.get("generated", False)
    if not isinstance(generated, bool):
        raise ValueError("automation generated must be boolean")
    lane = {
        "id": rid,
        "track_id": track_id,
        "param": param,
        "enabled": enabled,
        "points": points,
    }
    if generated:
        lane["generated"] = True
    # Guarantee serialized readback (matching main.py _success() default JSON spacing) fits bridge budget!
    encoded_record = json.dumps(lane, separators=(",", ":"))
    envelope_est = len(json.dumps({"ok": True, "records": [encoded_record]}))
    if envelope_est > MAX_SERIALIZED_LANE_CHARS:
        raise ValueError("automation lane exceeds serialized readback size limit; reduce breakpoints")
    return lane


def evaluate_lane(points: list[dict[str, Any]], tick: float, param: str) -> float:
    """Evaluate an automation lane at a fractional tick using O(log N) lookup."""
    low, high, default, log_scale = AUTOMATION_PARAMS[param]
    if not points:
        return default
    t = float(tick)
    if t <= points[0]["tick"]:
        return float(points[0]["value"])
    if t >= points[-1]["tick"]:
        return float(points[-1]["value"])

    ticks = [p["tick"] for p in points]
    idx = bisect.bisect_right(ticks, t) - 1
    idx = max(0, min(len(points) - 2, idx))
    p0 = points[idx]
    p1 = points[idx + 1]
    t0, v0 = float(p0["tick"]), float(p0["value"])
    t1, v1 = float(p1["tick"]), float(p1["value"])
    if t1 <= t0:
        return v1
    curve = p0.get("curve", "linear")
    if curve == "step":
        return v0
    frac = max(0.0, min(1.0, (t - t0) / (t1 - t0)))
    if curve == "exp":
        if log_scale and v0 > 0.0 and v1 > 0.0:
            val = v0 * ((v1 / v0) ** frac)
        else:
            shaped = (math.exp(3.0 * frac) - 1.0) / (math.exp(3.0) - 1.0)
            val = v0 + (v1 - v0) * shaped
    else:
        if log_scale and v0 > 0.0 and v1 > 0.0:
            val = v0 * ((v1 / v0) ** frac)
        else:
            val = v0 + (v1 - v0) * frac
    return max(low, min(high, val))


def evaluate_lane_fast(
    ticks: list[int],
    values: list[float],
    curves: list[str],
    tick: float,
    param: str,
) -> float:
    """Fast pre-extracted evaluator for chunked streaming audio rendering."""
    low, high, default, log_scale = AUTOMATION_PARAMS[param]
    n = len(ticks)
    if n == 0:
        return default
    t = float(tick)
    if t <= ticks[0]:
        return values[0]
    if t >= ticks[-1]:
        return values[-1]
    idx = bisect.bisect_right(ticks, t) - 1
    if idx < 0:
        idx = 0
    elif idx >= n - 1:
        idx = n - 2
    t0, t1 = ticks[idx], ticks[idx + 1]
    v0, v1 = values[idx], values[idx + 1]
    if t1 <= t0:
        return v1
    curve = curves[idx]
    if curve == "step":
        return v0
    frac = (t - t0) / (t1 - t0)
    if curve == "exp":
        if log_scale and v0 > 0.0 and v1 > 0.0:
            val = v0 * ((v1 / v0) ** frac)
        else:
            shaped = (math.exp(3.0 * frac) - 1.0) / (math.exp(3.0) - 1.0)
            val = v0 + (v1 - v0) * shaped
    else:
        if log_scale and v0 > 0.0 and v1 > 0.0:
            val = v0 * ((v1 / v0) ** frac)
        else:
            val = v0 + (v1 - v0) * frac
    return max(low, min(high, val))


def validate_clip_record(clip: dict[str, Any]) -> dict[str, Any]:
    """Validate optional audio/loop clip attributes while preserving MIDI clip compatibility."""
    out = dict(clip)
    if "start_tick" in out and out["start_tick"] is not None:
        out["start_tick"] = _bounded_int(out["start_tick"], "clip.start_tick", 0, MAX_TIMELINE_TICK)
    if "length_ticks" in out and out["length_ticks"] is not None:
        out["length_ticks"] = _bounded_int(out["length_ticks"], "clip.length_ticks", 1, MAX_TIMELINE_TICK)
    if "kind" in out and out["kind"] is not None:
        kind = str(out["kind"]).strip().lower()
        if kind not in {"midi", "audio"}:
            raise ValueError("clip.kind must be 'midi' or 'audio'")
        out["kind"] = kind
    if "audio_ref_id" in out and out["audio_ref_id"] is not None:
        aref = str(out["audio_ref_id"]).strip()
        if not (1 <= len(aref) <= 120):
            raise ValueError("clip.audio_ref_id must be 1..120 characters")
        out["audio_ref_id"] = aref
    for bfield in ("loop_enabled", "reverse", "muted"):
        if bfield in out and out[bfield] is not None:
            if not isinstance(out[bfield], bool):
                raise ValueError(f"clip.{bfield} must be boolean")
    if "loop_length_ticks" in out and out["loop_length_ticks"] is not None:
        out["loop_length_ticks"] = _bounded_int(out["loop_length_ticks"], "clip.loop_length_ticks", 1, MAX_TIMELINE_TICK)
    if "offset_ticks" in out and out["offset_ticks"] is not None:
        out["offset_ticks"] = _bounded_int(out["offset_ticks"], "clip.offset_ticks", 0, MAX_TIMELINE_TICK)
    if "gain_db" in out and out["gain_db"] is not None:
        out["gain_db"] = round(_finite_number(out["gain_db"], "clip.gain_db", -60.0, 12.0), 3)
    if "fade_in_ticks" in out and out["fade_in_ticks"] is not None:
        out["fade_in_ticks"] = _bounded_int(out["fade_in_ticks"], "clip.fade_in_ticks", 0, MAX_TIMELINE_TICK)
    if "fade_out_ticks" in out and out["fade_out_ticks"] is not None:
        out["fade_out_ticks"] = _bounded_int(out["fade_out_ticks"], "clip.fade_out_ticks", 0, MAX_TIMELINE_TICK)
    for name in ("fade_in_curve", "fade_out_curve"):
        if name in out and out[name] is not None:
            out[name] = _finite_number(out[name], f"clip.{name}", -1.0, 1.0)
    if "hp_hz" in out and out["hp_hz"] is not None:
        out["hp_hz"] = round(_finite_number(out["hp_hz"], "clip.hp_hz", 20.0, 12000.0), 2)
    if "lp_hz" in out and out["lp_hz"] is not None:
        out["lp_hz"] = round(_finite_number(out["lp_hz"], "clip.lp_hz", 20.0, 20000.0), 2)
    return out


MARKER_KINDS = frozenset({"section", "chord", "cue"})


def validate_marker_record(marker: dict[str, Any], *, marker_id: str | None = None) -> dict[str, Any]:
    """Validate a timeline marker or chord flag record."""
    if not isinstance(marker, dict):
        raise ValueError("marker record must be an object")
    rid = str(marker_id if marker_id is not None else marker.get("id") or "").strip()
    if not (1 <= len(rid) <= 80):
        raise ValueError("marker.id must be 1..80 characters")
    name = str(marker.get("name") or "").strip()[:64]
    if not name:
        raise ValueError("marker.name is required")
    tick = _bounded_int(marker.get("tick", 0), "marker.tick", 0, MAX_TIMELINE_TICK)
    kind = str(marker.get("kind") or "section").strip().lower()
    if kind not in MARKER_KINDS:
        raise ValueError(f"marker.kind must be one of {sorted(MARKER_KINDS)}")
    out = {"id": rid, "tick": tick, "name": name, "kind": kind}
    color = str(marker.get("color") or "").strip()[:24]
    if color:
        out["color"] = color
    return out
