"""Pure-Python music-theory chord progression generator for Rocko DAW."""
from __future__ import annotations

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
    "harmonic_minor": (0, 2, 3, 5, 7, 8, 11),
    "melodic_minor": (0, 2, 3, 5, 7, 9, 11),
    "pentatonic_minor": (0, 3, 5, 7, 10),
    "pentatonic_major": (0, 2, 4, 7, 9),
    "blues": (0, 3, 5, 6, 7, 10),
    "whole_tone": (0, 2, 4, 6, 8, 10),
    "diminished_hw": (0, 1, 3, 4, 6, 7, 9, 10),
    "diminished_wh": (0, 2, 3, 5, 6, 8, 9, 11),
    "hirajoshi": (0, 2, 3, 7, 8),
    "double_harmonic": (0, 1, 4, 5, 7, 8, 11),
    "locrian": (0, 1, 3, 5, 6, 8, 10),
    "lydian_dominant": (0, 2, 4, 6, 7, 9, 10),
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

_LEGACY_MODES = ("major", "minor", "dorian", "mixolydian", "phrygian", "lydian")
_FIXED_VOICINGS = ("close", "open", "seventh", "bass_and_triad")
VOICING_STYLES = _FIXED_VOICINGS + (
    "satb", "jazz_rootless_a", "jazz_rootless_b", "drop2", "power",
    "orchestral_divisi", "guitar_open", "guitar_barre",
)
VOICINGS = frozenset(VOICING_STYLES)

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
    if scale in ("minor", "dorian", "phrygian", "harmonic_minor", "melodic_minor",
                 "pentatonic_minor", "blues", "locrian", "hirajoshi"):
        return root in _FLAT_MINOR_ROOTS
    return root in _FLAT_MAJOR_ROOTS


def _midi_to_name(midi_note: int, *, use_flats: bool = False) -> str:
    names = FLAT_NAMES if use_flats else SHARP_NAMES
    octave = (midi_note // 12) - 1
    return f"{names[midi_note % 12]}{octave}"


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

    # Keep the legacy implicit-key, implicit-preset shortcut's validation.
    # An explicit key, progression, or new voicing selects the expanded vocabulary.
    if ("root" not in args and raw_numerals is None and raw_preset is None
            and voicing in _FIXED_VOICINGS and scale not in _LEGACY_MODES):
        raise MusicTheoryError("theory.bad_field", "Specify a root, preset or numerals for this scale")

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

    # Delay this import since harmony shares the key and scale definitions above.
    if __package__:
        from . import harmony
    else:
        import harmony

    # Existing presets rely on fixed root-position octaves, including at key changes.
    led = None
    if voicing not in _FIXED_VOICINGS:
        led = harmony.voice_progression(root, scale, numerals, voicing=voicing, octave=octave)["chords"]

    chords: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    for idx, token in enumerate(numerals):
        chord = harmony.parse_chord_symbol(token, root, scale)
        root_midi = base_midi + (chord["root_pc"] - root_pc) % 12
        if led is None:
            if voicing == "seventh":
                chord = harmony.with_seventh(chord)
            pitches = [root_midi + iv for iv in chord["intervals"]]
            if voicing == "open" and len(pitches) >= 3:
                pitches[1] += 12
            elif voicing == "bass_and_triad":
                pitches.append(root_midi - 12)
            pitches = sorted({max(0, min(127, n)) for n in pitches})
        else:
            pitches = led[idx]["pitches"]
        note_names = [_midi_to_name(n, use_flats=chord["use_flats"]) for n in pitches]
        start_beat = round(idx * beats_per_chord_f, 4)
        start_tick = int(round(start_beat * ppq))
        end_beat = round((idx + 1) * beats_per_chord_f, 4)
        length_ticks = round(end_beat * ppq) - start_tick
        chord_entry = {
            "index": idx,
            "roman": token,
            "label": chord["symbol"],
            "root_midi": root_midi,
            "midi_notes": pitches,
            "note_names": note_names,
            "start_beat": start_beat,
            "duration_beats": beats_per_chord_f,
            "start_tick": start_tick,
            "length_ticks": length_ticks,
        }
        chords.append(chord_entry)

        for pitch, note_name in zip(pitches, note_names):
            events.append(
                {
                    "pitch": pitch,
                    "note_name": note_name,
                    "chord_label": chord["symbol"],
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
