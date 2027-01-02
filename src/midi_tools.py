"""Deterministic, copy-on-write edits of clip-local MIDI notes."""
from __future__ import annotations

from collections import defaultdict
import random

if __package__:
    from . import groove, harmony, music_theory
else:
    import groove
    import harmony
    import music_theory


class MidiToolsError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.code = "daw.bad_field"


SCALES = dict(music_theory.SCALES)
_MAX_TICK = 2**63 - 1


def _number(values, key, default, low, high, *, integer=False):
    value = values.get(key, default)
    if type(value) not in ((int,) if integer else (int, float)) or not low <= value <= high:
        kind = "an integer" if integer else "a number"
        raise MidiToolsError(f"{key} must be {kind} in {low}..{high}")
    return value


def _seed(params):
    seed = params.get("seed", 0)
    if type(seed) is not int:
        raise MidiToolsError("seed must be an integer")
    return seed


def _choice(params, name, default, choices):
    value = params.get(name, default)
    if not isinstance(value, str) or value not in choices:
        raise MidiToolsError(f"Unknown {name}")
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
    if action in ("apply_groove", "strum", "legato"):
        return _time_transform(notes, action, params, clip_bounds)
    if action == "quantize":
        grid = _number(params, "grid_ticks", 240, 60, 1920, integer=True)
        max_start = _number(params, "max_start_tick", 2**63 - 1, 0, 2**63 - 1, integer=True)
        strength = _number(params, "strength", 1, 0, 1)
        swing = _number(params, "swing", 0, 0, 0.75)
    elif action == "humanize":
        rng = random.Random(_seed(params))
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


def _time_transform(notes, action, params, clip_bounds):
    groups = defaultdict(lambda: defaultdict(list))
    result = []
    for i, original in enumerate(notes):
        if not isinstance(original, dict):
            raise MidiToolsError("Each note must be an object")
        start = _number(original, "start_tick", 0, 0, _MAX_TICK, integer=True)
        if action != "legato":
            _number(original, "pitch", 60, 0, 127, integer=True)
        if original.get("clip_id") is not None and not isinstance(original["clip_id"], (str, int)):
            raise MidiToolsError("Expected a clip ID")
        _number(original, "channel", 0, 0, 15, integer=True)
        if action == "apply_groove":
            _number(original, "velocity", 90, 1, 127, integer=True)
        else:
            _number(original, "length_ticks", 480, 1, _MAX_TICK, integer=True)
            groups[original.get("clip_id"), original.get("channel", 0)][start].append(i)
            result.append(original.copy())

    if action == "apply_groove":
        pocket = _choice(params, "groove", "straight", groove.GROOVE_TEMPLATES)
        ppq = _number(params, "ppq", 480, 1, 32767, integer=True)
        amount = _number(params, "amount", 1, 0, 1)
        result = groove.apply_groove(notes, pocket, ppq=ppq, amount=amount, seed=_seed(params))
    elif action == "strum":
        spread = _number(params, "spread_ticks", 18, 0, _MAX_TICK, integer=True)
        pattern = _choice(params, "pattern", "down_up", ("down", "up", "down_up", "up_down", "random"))
        rng = random.Random(_seed(params))
        for onsets in groups.values():
            for index, (start, indices) in enumerate(sorted(onsets.items())):
                pitches = [result[i].get("pitch", 60) for i in indices]
                offsets = groove.strum_offsets(pitches, spread, pattern, index, rng)
                for i, delay in zip(indices, offsets):
                    if "length_ticks" in result[i]:
                        delay = min(delay, result[i]["length_ticks"] - 1)
                    result[i]["start_tick"] = min(start + delay, _MAX_TICK)
    else:
        gap = _number(params, "gap_ticks", 0, 0, _MAX_TICK, integer=True)
        limit = _number(params, "max_length_ticks", _MAX_TICK, 1, _MAX_TICK, integer=True)
        for onsets in groups.values():
            starts = sorted(onsets)
            for index, start in enumerate(starts):
                for i in onsets[start]:
                    length = result[i].get("length_ticks", 480)
                    if index + 1 < len(starts):
                        length = max(1, starts[index + 1] - start - gap)
                    result[i]["length_ticks"] = min(limit, length)

    for before, after in zip(notes, result):
        start = before.get("start_tick", 0)
        bounds = (clip_bounds or {}).get(before.get("clip_id"))
        if bounds and bounds[0] <= start < bounds[1]:
            if action == "legato":
                after["length_ticks"] = min(after["length_ticks"], bounds[1] - start)
            else:
                after["start_tick"] = max(bounds[0], min(bounds[1] - 1, after["start_tick"]))
        if action == "strum" and "length_ticks" in before:
            after["length_ticks"] = max(1, before["length_ticks"] - (after["start_tick"] - start))
    return result


def _input_chords(chords, action):
    """Accept the timeline returned by either harmony or the legacy progression API."""
    if not isinstance(chords, list) or not 1 <= len(chords) <= 1024:
        raise MidiToolsError("Expected a list of 1..1024 chords")
    normalized = []
    previous = -1
    for chord in chords:
        if not isinstance(chord, dict):
            raise MidiToolsError("Each chord must be an object")
        start = _number(chord, "start_tick", None, 0, _MAX_TICK, integer=True)
        _number(chord, "length_ticks", None, 1, _MAX_TICK - start, integer=True)
        if start <= previous:
            raise MidiToolsError("Chord starts must be strictly increasing")
        previous = start
        pitches = chord.get("pitches", chord.get("midi_notes", []))
        if not isinstance(pitches, (list, tuple)) or len(pitches) > 128 or any(
                type(p) is not int or not 0 <= p <= 127 for p in pitches):
            raise MidiToolsError("Expected a list of MIDI pitches")
        for name in ("root_pc", "root_midi", "bass_pitch"):
            if name in chord:
                _number(chord, name, None, 0, 11 if name == "root_pc" else 127, integer=True)
        if not pitches and (action != "generate_bass" or not any(
                k in chord for k in ("root_pc", "root_midi", "bass_pitch"))):
            raise MidiToolsError("Missing chord pitches")
        normalized.append(dict(chord, pitches=list(pitches)))
    return normalized


def _check_size(count):
    # Bound expansion before allocating notes, especially for one-tick arpeggios.
    if count > 262144:
        raise MidiToolsError("Too many generated MIDI events")


def generate_midi(action: str, params: dict) -> dict:
    """Validate a generation command and return detached notes, controllers and chords."""
    if not isinstance(params, dict) or action not in (
            "generate_chords", "generate_bass", "generate_drums", "generate_motif", "arpeggiate", "cc_ramp"):
        raise MidiToolsError("Expected a known generation action and parameter object")

    def integer(name, default, low=0, high=_MAX_TICK):
        return _number(params, name, default, low, high, integer=True)

    ppq = integer("ppq", 480, 1, 32767)
    seed = _seed(params)
    start = integer("start_tick", 0)
    velocity = integer("velocity", 86 if action == "arpeggiate" else 84, 1, 127)
    result = dict(notes=[], cc_events=[], chords=[])
    if action == "cc_ramp":
        result["cc_events"] = groove.cc_expression_ramp(
            start, integer("end_tick", start + 4 * ppq, start + 1),
            cc=integer("cc", 11, 0, 127), start_val=integer("start_val", 64, 0, 127),
            end_val=integer("end_val", 112, 0, 127), steps=integer("steps", 16, 2, 65536),
            curve=_choice(params, "curve", "arch", ("linear", "exp", "arch", "swell", "fade")))
        return result
    if action == "generate_drums":
        bars = integer("bars", 4, 1, 4096)
        num = integer("numerator", 4, 1, 255)
        den = integer("denominator", 4, 1, 256)
        if den & (den - 1) or round(num * ppq * 4 / den) < 1:
            raise MidiToolsError("Expected a power-of-two denominator and at least one tick per bar")
        _check_size(bars * max(1, round(num * 16 / den)) * 4)
        result["notes"] = groove.generate_drums(
            bars, style=_choice(params, "style", "straight", groove.DRUM_STYLES),
            numerator=num, denominator=den, ppq=ppq, seed=seed, start_tick=start,
            fill_every_bars=integer("fill_every_bars", 4), intensity=_number(params, "intensity", 0.8, 0, 1))
        return result

    preset = _choice(params, "preset", "pop_I_V_vi_IV", (*music_theory.PRESETS, "custom"))
    spec = music_theory.PRESETS.get(preset, {})
    root = _choice(params, "root", "C", music_theory.ROOT_TO_PC)
    default_scale = spec.get("default_scale", "major")
    if "chords" in params and "preset" not in params and action in ("generate_bass", "generate_motif"):
        default_scale = "minor"
    scale = _choice(params, "scale", default_scale, SCALES)
    octave = integer("octave", {"generate_bass": 2, "generate_motif": 5}.get(action, 4), 0, 8)
    if "chords" in params and action != "generate_chords":
        chords = _input_chords(params["chords"], action)
    else:
        numerals = params.get("numerals", spec.get("numerals"))
        if not isinstance(numerals, (tuple, list)) or not 1 <= len(numerals) <= 1024:
            raise MidiToolsError("Expected 1..1024 Roman numerals")
        try:
            progression = harmony.voice_progression(
                root, scale, numerals, voicing=_choice(params, "voicing", "satb", harmony.VOICING_STYLES),
                octave=octave if action in ("generate_chords", "arpeggiate") else 4,
                beats_per_chord=_number(params, "beats_per_chord", 4, 1 / ppq, 1024),
                ppq=ppq, velocity=velocity, start_tick=start)
        except music_theory.MusicTheoryError as exc:
            raise MidiToolsError(str(exc)) from None
        chords = progression["chords"]
        if action == "generate_chords":
            result["notes"] = progression["notes"]
    result["chords"] = chords
    if action == "generate_bass":
        _check_size(sum(1 + c["length_ticks"] * 4 // ppq for c in chords))
        result["notes"] = groove.generate_bass(
            chords, root=root, scale=scale, ppq=ppq, seed=seed, octave=octave,
            style=_choice(params, "style", "pulse", groove.BASS_STYLES),
            groove=_choice(params, "groove", "straight", groove.GROOVE_TEMPLATES))
    elif action == "generate_motif":
        style = _choice(params, "style", "lyrical", groove.MOTIF_STYLES)
        result["notes"] = groove.generate_motif(
            chords, root=root, scale=scale, bars=integer("bars", 8, 1, 4096), ppq=ppq, seed=seed,
            octave=octave, density=_number(params, "density", 0.55, 0, 1), style=style,
            variation=_choice(params, "variation", "antecedent_consequent",
                              groove.MOTIF_VARIATIONS))
    elif action == "arpeggiate":
        rate = integer("rate_ticks", 120, 1)
        octaves = integer("octaves", 1, 1, 11)
        pattern = _choice(params, "pattern", "up", ("up", "down", "updown", "downup", "random", "chordal"))
        _check_size(sum((1 + (c["length_ticks"] - 1) // rate) *
                        (len(c["pitches"]) * octaves if pattern == "chordal" else 1) for c in chords))
        result["notes"] = groove.arpeggiate(
            chords, pattern=pattern, rate_ticks=rate, octaves=octaves, seed=seed,
            velocity=velocity, gate=_number(params, "gate", 0.85, 0.000001, 1))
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


PAD_FIELDS = frozenset({
    "note", "name", "role", "audio_ref_id", "velocity_layers", "round_robin", "choke_group",
    "attack_s", "hold_s", "decay_s", "sustain", "release_s", "pitch_semitones", "filter_hz",
    "filter_q", "drive", "pan", "gain", "gain_db", "play_mode", "start_s", "end_s", "chromatic",
})


def pad_gain_from_db(gain_db: float) -> float:
    return min(4.0, round(10.0 ** (gain_db / 20.0), 6))


def _sample_id(value):
    if not isinstance(value, str) or not value.strip():
        raise MidiToolsError("Expected a nonempty sample audio_ref_id")
    return value


def validate_sampler_pad(pad: dict, note: int | None = None) -> dict:
    """Validate a detached pad. Legacy pads can get their note from a map key."""
    if not isinstance(pad, dict):
        raise MidiToolsError("Sampler pad must be an object")
    result = dict(pad)
    if note is not None:
        if "note" in pad and pad["note"] != note:
            raise MidiToolsError("Sampler note conflicts with pad key")
        result.setdefault("note", note)
    if "note" in result:
        _number(result, "note", None, 0, 127, integer=True)
    if pad.get("audio_ref_id") is not None:
        _sample_id(pad["audio_ref_id"])
    for key in ("name", "role"):
        if key in pad and not isinstance(pad[key], str):
            raise MidiToolsError(f"Pad {key} must be a string")
    if "chromatic" in pad and type(pad["chromatic"]) is not bool:
        raise MidiToolsError("chromatic must be boolean")
    if "play_mode" in pad:
        _choice(pad, "play_mode", None, ("one_shot", "gate"))
    if "gain_db" in pad:
        gain_db = _number(pad, "gain_db", None, -48, 24)
        result.setdefault("gain", pad_gain_from_db(gain_db))
    _number(pad, "choke_group", 0, 0, 16, integer=True)
    for key, low, high in (
        ("attack_s", 0, 60), ("hold_s", 0, 3600), ("decay_s", 0, 60),
        ("sustain", 0, 1), ("release_s", 0, 60), ("pitch_semitones", -24, 24),
        ("filter_hz", 0, 96000), ("filter_q", 0.05, 24), ("drive", 0, 24),
        ("gain", 0, 4), ("pan", -1, 1), ("start_s", 0, 86400),
    ):
        if key in pad:
            _number(pad, key, None, low, high)
    if pad.get("end_s") is not None:
        if _number(pad, "end_s", None, 0, 86400) <= pad.get("start_s", 0):
            raise MidiToolsError("end_s must be greater than start_s")
    if "round_robin" in pad:
        if not isinstance(pad["round_robin"], list):
            raise MidiToolsError("round_robin must be a list of sample IDs")
        result["round_robin"] = [_sample_id(rid) for rid in pad["round_robin"]]
    if "velocity_layers" in pad:
        if not isinstance(pad["velocity_layers"], list):
            raise MidiToolsError("velocity_layers must be a list")
        layers = []
        for layer in pad["velocity_layers"]:
            if not isinstance(layer, dict):
                raise MidiToolsError("Each velocity layer must be an object")
            lo = _number(layer, "min_vel", None, 0, 127, integer=True)
            hi = _number(layer, "max_vel", None, lo, 127, integer=True)
            layers.append(dict(min_vel=lo, max_vel=hi, audio_ref_id=_sample_id(layer.get("audio_ref_id"))))
        layers.sort(key=lambda x: x["min_vel"])
        if any(a["max_vel"] >= b["min_vel"] for a, b in zip(layers, layers[1:])):
            raise MidiToolsError("Velocity layers must not overlap")
        result["velocity_layers"] = layers
    return result


def normalize_sampler_pads(pads: list[dict] | dict) -> list[dict]:
    """Accept note-indexed legacy maps and the project's drum_pads list."""
    if isinstance(pads, dict):
        values = []
        for key, pad in pads.items():
            if isinstance(key, str) and key.isdecimal() and len(key) <= 3:
                key = int(key)
            if type(key) is not int:
                raise MidiToolsError("Pad keys must be MIDI notes")
            values.append(validate_sampler_pad(pad, key))
    elif isinstance(pads, list):
        values = [validate_sampler_pad(pad) for pad in pads]
    else:
        raise MidiToolsError("Expected a list or map of sampler pads")
    if any("note" not in p for p in values) or len({p["note"] for p in values}) != len(values):
        raise MidiToolsError("Each pad needs a unique MIDI note")
    return sorted(values, key=lambda p: p["note"])
