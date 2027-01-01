"""Deterministic, copy-on-write edits of clip-local MIDI notes."""
from __future__ import annotations

import random

if __package__:
    from . import music_theory
else:
    import music_theory


class MidiToolsError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.code = "daw.bad_field"


SCALES = {
    **music_theory.SCALES,
    "pentatonic_minor": (0, 3, 5, 7, 10),
    "pentatonic_major": (0, 2, 4, 7, 9),
    "harmonic_minor": (0, 2, 3, 5, 7, 8, 11),
}


def _number(values, key, default, low, high, *, integer=False):
    value = values.get(key, default)
    if type(value) not in ((int,) if integer else (int, float)) or not low <= value <= high:
        kind = "an integer" if integer else "a number"
        raise MidiToolsError(f"{key} must be {kind} in {low}..{high}")
    return value


def _scale_map(params):
    root = params.get("root", "C")
    scale = params.get("scale", "major")
    if isinstance(root, str):
        root = music_theory.ROOT_TO_PC.get(root.strip().capitalize())
    if type(root) is not int or not 0 <= root <= 11:
        raise MidiToolsError("root must be a note name or pitch class 0..11")
    if not isinstance(scale, str) or scale not in SCALES:
        raise MidiToolsError("Unknown scale")
    candidates = [p for p in range(128) if (p - root) % 12 in SCALES[scale]]
    # Ascending candidates break ties downward, including at octave boundaries.
    return [min(candidates, key=lambda p: abs(p - pitch)) for pitch in range(128)]


def transform_notes(notes: list[dict], action: str, params: dict, *,
                    clip_bounds: dict | None = None) -> list[dict]:
    """Validate once per command, preserving order, IDs and unrelated note fields."""
    if not isinstance(notes, list) or not isinstance(params, dict):
        raise MidiToolsError("Expected a list of notes and a parameter object")
    if action == "quantize":
        grid = _number(params, "grid_ticks", 240, 60, 1920, integer=True)
        max_start = _number(params, "max_start_tick", 2**63 - 1, 0, 2**63 - 1, integer=True)
        strength = _number(params, "strength", 1, 0, 1)
        swing = _number(params, "swing", 0, 0, 0.75)
    elif action == "humanize":
        seed = params.get("seed", 0)
        if type(seed) is not int:
            raise MidiToolsError("seed must be an integer")
        rng = random.Random(seed)
        timing = _number(params, "timing_ticks", 8, 0, 120, integer=True)
        velocity = _number(params, "velocity_range", 5, 0, 64, integer=True)
        duration = _number(params, "duration_pct", 0, 0, 40)
    elif action == "transpose":
        shift = _number(params, "semitones", 0, -48, 48, integer=True)
    elif action == "scale_snap":
        scale_map = _scale_map(params)
    elif action == "velocity_curve":
        low = _number(params, "min_velocity", 1, 1, 127, integer=True)
        high = _number(params, "max_velocity", 127, low, 127, integer=True)
        curve = _number(params, "curve", 1, 0.1, 10)
        accent = _number(params, "downbeat_accent", 0, 0, 127, integer=True)
    else:
        raise MidiToolsError("Unknown MIDI transform")

    result = []
    for original in notes:
        if not isinstance(original, dict):
            raise MidiToolsError("Each note must be an object")
        note = original.copy()
        if action in ("quantize", "humanize", "velocity_curve"):
            start = _number(note, "start_tick", 0, 0, 2**63 - 1, integer=True)
        if action in ("humanize", "velocity_curve"):
            vel = _number(note, "velocity", 90, 1, 127, integer=True)
        if action == "quantize":
            index = (2 * start + grid) // (2 * grid)
            target = index * grid + (index % 2) * swing * grid * 0.5
            note["start_tick"] = min(max_start, round(start + strength * (target - start)))
        elif action == "humanize":
            note["start_tick"] = max(0, start + rng.randint(-timing, timing))
            note["velocity"] = min(127, max(1, vel + rng.randint(-velocity, velocity)))
            if duration:
                length = _number(note, "length_ticks", 480, 1, 2**63 - 1, integer=True)
                note["length_ticks"] = max(1, round(length * (1 + rng.uniform(-duration, duration) / 100)))
        elif action == "velocity_curve":
            # 480 PPQ, with the first beat of each four-beat bar accented.
            boost = accent if start % 1920 == 0 else 0
            scaled = low + (high - low) * ((vel - 1) / 126) ** curve
            note["velocity"] = min(high, round(scaled) + boost)
        else:
            pitch = _number(note, "pitch", None, 0, 127, integer=True)
            note["pitch"] = scale_map[pitch] if action == "scale_snap" else min(127, max(0, pitch + shift))
        if action in ("quantize", "humanize") and clip_bounds and note["clip_id"] in clip_bounds:
            lo, end = clip_bounds[note["clip_id"]]
            # Preserve intentionally trimmed material outside the visible source interval.
            if lo <= start < end:
                pos = max(lo, note["start_tick"])
                if pos >= end:
                    pos = max(lo, end - grid) if action == "quantize" else end - 1
                note["start_tick"] = pos
        result.append(note)
    return result


# Each row gives the display name, preferred role and optional sample-bank aliases.
_PADS = (
    ("Kick", "kick"), ("Rim", "rim", "rimshot"), ("Snare", "snare"), ("Clap", "clap"),
    ("Perc", "perc"), ("Sub", "sub", "rumble", "bass"), ("Closed Hat", "closed_hat", "hats", "hat"),
    ("Low Tom", "low_tom", "tom"), ("Pedal Hat", "pedal_hat"), ("Mid Tom", "mid_tom"),
    ("Open Hat", "open_hat", "hats"), ("High Tom", "high_tom"), ("Shaker", "shaker"),
    ("Crash", "crash", "impact"), ("FX", "fx", "riser"), ("Ride", "ride"),
)


def build_default_drum_pads(audio_refs: list[dict]) -> list[dict]:
    by_role = {}
    for ref in audio_refs:
        role = ref.get("role")
        if isinstance(role, str) and isinstance(ref.get("id"), str) and ref["id"]:
            by_role.setdefault(role.strip().lower().replace(" ", "_").replace("-", "_"), ref["id"])
    pads = []
    for pitch, (name, *roles) in enumerate(_PADS, 36):
        pad = {"note": pitch, "name": name, "role": roles[0], "gain": 1.0, "pan": 0.0}
        for role in roles:
            if role in by_role:
                pad["audio_ref_id"] = by_role[role]
                break
        pads.append(pad)
    return pads
