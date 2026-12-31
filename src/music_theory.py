"""Pure-Python music-theory chord progression generator for Rocko DAW."""
from __future__ import annotations

import re
from typing import Any

SHARP_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
FLAT_NAMES = ("C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B")

ROOT_TO_PC: dict[str, int] = {
    "C": 0, "C#": 1, "Db": 1, "D": 2, "D#": 3, "Eb": 3,
    "E": 4, "F": 5, "F#": 6, "Gb": 6, "G": 7, "G#": 8,
    "Ab": 8, "A": 9, "A#": 10, "Bb": 10, "B": 11,
}

MAJOR_SCALE_INTERVALS = (0, 2, 4, 5, 7, 9, 11)

SCALES: dict[str, tuple[int, ...]] = {
    "major": (0, 2, 4, 5, 7, 9, 11),
    "minor": (0, 2, 3, 5, 7, 8, 10),
    "dorian": (0, 2, 3, 5, 7, 9, 10),
    "mixolydian": (0, 2, 4, 5, 7, 9, 10),
    "phrygian": (0, 1, 3, 5, 7, 8, 10),
    "lydian": (0, 2, 4, 6, 7, 9, 11),
}

PRESETS: dict[str, dict[str, Any]] = {
    "pop_I_V_vi_IV": {
        "numerals": ("I", "V", "vi", "IV"),
        "default_scale": "major",
    },
    "jazz_ii_V_I": {
        "numerals": ("ii7", "V7", "Imaj7"),
        "default_scale": "major",
    },
    "cinematic_i_VI_III_VII": {
        "numerals": ("i", "VI", "III", "VII"),
        "default_scale": "minor",
    },
    "techno_i_bVII_bVI_V": {
        "numerals": ("i", "bVII", "bVI", "V"),
        "default_scale": "minor",
    },
    "ambient_I_iii_vi_IV": {
        "numerals": ("I", "iii", "vi", "IV"),
        "default_scale": "major",
    },
}

VOICINGS = frozenset({"close", "open", "seventh", "bass_and_triad"})

_ROMAN_DEGREE: dict[str, int] = {
    "I": 0, "II": 1, "III": 2, "IV": 3, "V": 4, "VI": 5, "VII": 6,
}

_ROMAN_RE = re.compile(
    r"^([b#]?)(VII|VI|IV|V|III|II|I|vii|vi|iv|v|iii|ii|i)"
    r"(maj9|maj7|m7b5|dim7|dim|aug|sus2|sus4|add9|m7|7|6|9|o|ø)?\Z"
)

_FLAT_MAJOR_ROOTS = frozenset({"F", "Bb", "Eb", "Ab", "Db", "Gb"})
_FLAT_MINOR_ROOTS = frozenset({"D", "G", "C", "F", "Bb", "Eb", "Ab"})


class MusicTheoryError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _prefer_flats(root: str, scale: str, accidental: str = "") -> bool:
    if accidental == "b":
        return True
    if accidental == "#":
        return False
    if "b" in root:
        return True
    if "#" in root:
        return False
    if scale in ("minor", "dorian", "phrygian"):
        return root in _FLAT_MINOR_ROOTS
    return root in _FLAT_MAJOR_ROOTS


def _midi_to_name(midi_note: int, *, use_flats: bool = False) -> str:
    names = FLAT_NAMES if use_flats else SHARP_NAMES
    octave = (midi_note // 12) - 1
    return f"{names[midi_note % 12]}{octave}"


def _parse_roman(
    token: str,
    root: str,
    root_pc: int,
    scale: str,
    scale_intervals: tuple[int, ...],
    base_midi: int,
    voicing: str,
) -> dict[str, Any]:
    raw = str(token or "").strip()
    match = _ROMAN_RE.fullmatch(raw)
    if not match:
        raise MusicTheoryError(
            "theory.bad_numeral",
            f"Unsupported Roman numeral {token!r}; expected e.g. I, V, vi, bVII, ii7, Imaj7, V7, iio, Isus4",
        )
    accidental, numeral, ext = match.groups()
    degree = _ROMAN_DEGREE[numeral.upper()]
    is_lower = numeral.islower()

    if accidental:
        semitone_offset = MAJOR_SCALE_INTERVALS[degree] + (-1 if accidental == "b" else 1)
    else:
        semitone_offset = scale_intervals[degree]

    chord_pc = (root_pc + semitone_offset) % 12
    chord_root_midi = base_midi + (semitone_offset % 12)

    # Determine base triad intervals and label suffix.
    if ext in ("dim", "dim7", "o"):
        intervals = [0, 3, 6]
        quality_suffix = "dim"
    elif ext in ("m7b5", "ø"):
        intervals = [0, 3, 6, 10]
        quality_suffix = "m7b5"
    elif ext == "aug":
        intervals = [0, 4, 8]
        quality_suffix = "aug"
    elif ext == "sus2":
        intervals = [0, 2, 7]
        quality_suffix = "sus2"
    elif ext == "sus4":
        intervals = [0, 5, 7]
        quality_suffix = "sus4"
    elif is_lower:
        intervals = [0, 3, 7]
        quality_suffix = "m"
    else:
        intervals = [0, 4, 7]
        quality_suffix = ""

    # Apply chord extensions.
    if ext == "dim7":
        intervals.append(9)
        quality_suffix = "dim7"
    elif ext == "maj7":
        intervals.append(11)
        quality_suffix = f"{quality_suffix}maj7"
    elif ext == "maj9":
        intervals.extend([11, 14])
        quality_suffix = f"{quality_suffix}maj9"
    elif ext == "m7":
        intervals = [0, 3, 7, 10]
        quality_suffix = "m7"
    elif ext == "7":
        intervals.append(10)
        quality_suffix = f"{quality_suffix}7"
    elif ext == "6":
        intervals.append(9)
        quality_suffix = f"{quality_suffix}6"
    elif ext == "add9":
        intervals.append(14)
        quality_suffix = f"{quality_suffix}add9"
    elif ext == "9":
        intervals.extend([10, 14])
        quality_suffix = f"{quality_suffix}9"

    # Apply optional voicing adjustments using actual diatonic 7th (6 scale steps above chord root).
    if voicing == "seventh" and len(intervals) == 3:
        seventh_offset = (scale_intervals[(degree + 6) % 7] - semitone_offset) % 12
        seventh = 11 if (seventh_offset == 11 and ext not in ("dim", "o")) else 10
        intervals.append(seventh)
        if not ext:
            quality_suffix = f"{quality_suffix}{'maj7' if seventh == 11 else '7'}"

    raw_notes = [chord_root_midi + iv for iv in intervals]

    if voicing == "open" and len(raw_notes) >= 3:
        # Spread middle voice up an octave for warm pad/piano spacing.
        raw_notes[1] += 12
    elif voicing == "bass_and_triad":
        raw_notes.append(chord_root_midi - 12)

    midi_notes = sorted({max(0, min(127, int(n))) for n in raw_notes})
    use_flats = _prefer_flats(root, scale, accidental)
    chord_root_name = (FLAT_NAMES if use_flats else SHARP_NAMES)[chord_pc]
    label = f"{chord_root_name}{quality_suffix}"

    return {
        "roman": raw,
        "label": label,
        "root_midi": max(0, min(127, int(chord_root_midi))),
        "midi_notes": midi_notes,
        "note_names": [_midi_to_name(n, use_flats=use_flats) for n in midi_notes],
    }


def generate_progression(args: dict[str, Any]) -> dict[str, Any]:
    """Generate a playable chord progression with MIDI notes and beat/tick events."""
    raw_root = args.get("root", "C")
    if not isinstance(raw_root, str) or raw_root.strip() not in ROOT_TO_PC:
        raise MusicTheoryError(
            "theory.bad_field",
            f"root must be one of {sorted(ROOT_TO_PC)}",
        )
    root = raw_root.strip()
    root_pc = ROOT_TO_PC[root]

    raw_preset = args.get("preset")
    raw_numerals = args.get("numerals")
    if raw_numerals is not None:
        if not isinstance(raw_numerals, list) or not (1 <= len(raw_numerals) <= 16):
            raise MusicTheoryError(
                "theory.bad_field",
                "numerals must be a list of 1..16 Roman numeral strings",
            )
        numerals = [str(item).strip() for item in raw_numerals]
        if any(not item or len(item) > 12 for item in numerals):
            raise MusicTheoryError(
                "theory.bad_field",
                "each numeral must be 1..12 characters",
            )
        preset_name = "custom"
        default_scale = "major"
    else:
        preset_name = str(raw_preset or "pop_I_V_vi_IV").strip()
        if preset_name == "custom":
            raise MusicTheoryError(
                "theory.bad_field",
                "numerals is required when preset is 'custom'",
            )
        preset_spec = PRESETS.get(preset_name)
        if preset_spec is None:
            raise MusicTheoryError(
                "theory.bad_field",
                f"preset must be one of {sorted([*PRESETS.keys(), 'custom'])}",
            )
        numerals = list(preset_spec["numerals"])
        default_scale = str(preset_spec["default_scale"])

    raw_scale = args.get("scale")
    scale = str(raw_scale).strip().lower() if raw_scale is not None else default_scale
    if scale not in SCALES:
        raise MusicTheoryError(
            "theory.bad_field",
            f"scale must be one of {sorted(SCALES)}",
        )
    scale_intervals = SCALES[scale]

    voicing = str(args.get("voicing") or "close").strip().lower()
    if voicing not in VOICINGS:
        raise MusicTheoryError(
            "theory.bad_field",
            f"voicing must be one of {sorted(VOICINGS)}",
        )

    octave = args.get("octave", 4)
    if isinstance(octave, bool) or not isinstance(octave, int) or not (1 <= octave <= 6):
        raise MusicTheoryError("theory.bad_field", "octave must be an integer 1..6")

    beats_per_chord = args.get("beats_per_chord", 4)
    if (
        isinstance(beats_per_chord, bool)
        or not isinstance(beats_per_chord, (int, float))
        or not (0.5 <= beats_per_chord <= 16.0)
    ):
        raise MusicTheoryError("theory.bad_field", "beats_per_chord must be a number 0.5..16")
    beats_per_chord_f = round(float(beats_per_chord), 4)

    velocity = args.get("velocity", 92)
    if isinstance(velocity, bool) or not isinstance(velocity, int) or not (1 <= velocity <= 127):
        raise MusicTheoryError("theory.bad_field", "velocity must be an integer 1..127")

    ppq = args.get("ppq", 480)
    if isinstance(ppq, bool) or not isinstance(ppq, int) or not (96 <= ppq <= 960):
        raise MusicTheoryError("theory.bad_field", "ppq must be an integer 96..960")

    base_midi = (octave + 1) * 12 + root_pc
    scale_notes = [max(0, min(127, base_midi + iv)) for iv in scale_intervals]

    chords: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    for idx, token in enumerate(numerals):
        parsed = _parse_roman(
            token,
            root,
            root_pc,
            scale,
            scale_intervals,
            base_midi,
            voicing,
        )
        start_beat = round(idx * beats_per_chord_f, 4)
        start_tick = int(round(start_beat * ppq))
        end_beat = round((idx + 1) * beats_per_chord_f, 4)
        length_ticks = round(end_beat * ppq) - start_tick
        chord_entry = {
            "index": idx,
            "roman": parsed["roman"],
            "label": parsed["label"],
            "root_midi": parsed["root_midi"],
            "midi_notes": parsed["midi_notes"],
            "note_names": parsed["note_names"],
            "start_beat": start_beat,
            "duration_beats": beats_per_chord_f,
            "start_tick": start_tick,
            "length_ticks": length_ticks,
        }
        chords.append(chord_entry)

        for pitch, note_name in zip(parsed["midi_notes"], parsed["note_names"]):
            events.append(
                {
                    "pitch": pitch,
                    "note_name": note_name,
                    "chord_label": parsed["label"],
                    "start_beat": start_beat,
                    "duration_beats": beats_per_chord_f,
                    "start_tick": start_tick,
                    "length_ticks": length_ticks,
                    "velocity": velocity,
                }
            )

    return {
        "root": root,
        "scale": scale,
        "preset": preset_name,
        "voicing": voicing,
        "octave": octave,
        "beats_per_chord": beats_per_chord_f,
        "total_beats": round(len(chords) * beats_per_chord_f, 4),
        "ppq": ppq,
        "scale_notes": scale_notes,
        "chords": chords,
        "events": events,
    }
