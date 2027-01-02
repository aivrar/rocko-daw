"""Roman-numeral harmony and minimum-motion voicings for clip-local MIDI."""

from __future__ import annotations

from functools import lru_cache
from itertools import combinations, product
import re

if __package__:
    from . import music_theory as theory
else:
    import music_theory as theory

SCALES = theory.SCALES
VOICING_STYLES = theory.VOICING_STYLES
_DEGREES = ("I", "II", "III", "IV", "V", "VI", "VII")
_ROMAN = re.compile(r"([b#]?)(VII|VI|IV|V|III|II|I|vii|vi|iv|v|iii|ii|i)(.*)")
_ALIASES = {"o": "dim", "°": "dim", "°7": "dim7", "o7": "dim7", "ø": "m7b5", "ø7": "m7b5"}
_QUALITIES = {
    "5": (0, 7),
    "m": (0, 3, 7),
    "dim": (0, 3, 6),
    "dim7": (0, 3, 6, 9),
    "m7b5": (0, 3, 6, 10),
    "aug": (0, 4, 8),
    "sus2": (0, 2, 7),
    "sus4": (0, 5, 7),
    "7b9": (0, 4, 7, 10, 13),
    "7#9": (0, 4, 7, 10, 15),
    "7alt": (0, 4, 8, 10, 13, 15),
    "7#11": (0, 4, 7, 10, 18),
}
_EXTENSIONS = {
    "": (),
    "add9": (14,),
    "6": (9,),
    "7": (10,),
    "maj7": (11,),
    "maj9": (11, 14),
    "9": (10, 14),
    "11": (10, 14, 17),
    "13": (10, 14, 17, 21),
}


def _key(root, scale):
    if not isinstance(root, str) or root not in theory.ROOT_TO_PC:
        raise theory.MusicTheoryError("theory.bad_field", "Unknown root")
    if not isinstance(scale, str) or scale not in SCALES:
        raise theory.MusicTheoryError("theory.bad_field", "Unknown scale")
    return theory.ROOT_TO_PC[root], SCALES[scale]


def scale_pitches(root: str, scale: str, low_midi: int = 24, high_midi: int = 108) -> list[int]:
    """Return the ascending intersection of a scale and an inclusive MIDI range."""
    tonic, steps = _key(root, scale)
    return [p for p in range(max(0, low_midi), min(127, high_midi) + 1) if (p - tonic) % 12 in steps]


def snap_to_scale(pitch: int, root: str, scale: str) -> int:
    """Use the lower note on an equal-distance tie, as in midi_tools.scale_snap."""
    return min(scale_pitches(root, scale, 0, 127), key=lambda p: abs(p - pitch))


def _degree(text, steps):
    match = _ROMAN.fullmatch(text)
    if not match:
        raise theory.MusicTheoryError("theory.bad_numeral", f"Invalid Roman numeral {text!r}")
    sign, roman, suffix = match.groups()
    degree = _DEGREES.index(roman.upper())
    if sign:
        offset = theory.MAJOR_SCALE_INTERVALS[degree] + (1 if sign == "#" else -1)
    elif len(steps) == 7:
        offset = steps[degree]
    else:
        # Keep Roman functions (especially V) meaningful on non-heptatonic scales.
        reference = SCALES["minor"] if 3 in steps and 4 not in steps else SCALES["major"]
        offset = min(steps, key=lambda n: abs(n - reference[degree]))
    return offset, sign, roman, suffix


def parse_chord_symbol(token: str, root: str, scale: str) -> dict:
    """Resolve the target in the parent key, then apply a local dominant/leading tone.

    Intervals above 12 retain their compound spelling for close-position extensions.
    Accidentals are always relative to the major scale, including in minor keys.
    """
    tonic, steps = _key(root, scale)
    raw = token.strip() if isinstance(token, str) else ""
    head, slash, target = raw.replace("♭", "b").replace("♯", "#").partition("/")
    target_offset = 0
    if slash:
        target_offset, _, _, suffix = _degree(target, steps)
        if suffix:
            raise theory.MusicTheoryError("theory.bad_numeral", f"Invalid target {target!r}")
    sub = head.startswith("subV")
    if sub:
        head = head[3:]
    offset, sign, roman, ext = _degree(head, theory.MAJOR_SCALE_INTERVALS if slash or sub else steps)
    if (sub and roman != "V") or (slash and roman not in ("V", "vii")):
        raise theory.MusicTheoryError("theory.bad_numeral", f"Invalid applied chord {raw!r}")
    if sub:
        offset, sign, ext = 1, "b", ext or "7"
    chord_pc = (tonic + target_offset + offset) % 12
    ext = _ALIASES.get(ext, ext)
    if ext in _QUALITIES:
        quality = ext
        intervals = _QUALITIES[ext]
    else:
        minor = roman.islower() or ext in ("m6", "m7", "m9", "m11", "m13")
        if ext in ("m6", "m7", "m9", "m11", "m13"):
            ext = ext[1:]
        if ext not in _EXTENSIONS:
            raise theory.MusicTheoryError("theory.bad_numeral", f"Unsupported Roman numeral {raw!r}")
        quality = ("m" if minor else "") + ext
        intervals = (0, 3 if minor else 4, 7) + _EXTENSIONS[ext]

    flats = theory._prefer_flats(root, scale, sign)
    name = (theory.FLAT_NAMES if flats else theory.SHARP_NAMES)[chord_pc]
    degree = _DEGREES.index(roman.upper())
    preceding = steps[degree - 1] if len(steps) == 7 else (offset - 1) % 12
    major7 = (preceding - offset) % 12 == 11 and not (sub or slash or ext == "dim")
    return {
        "symbol": name + quality,
        "numeral": raw,
        "root_pc": chord_pc,
        "quality": quality,
        "intervals": list(intervals),
        "pitch_classes": [(chord_pc + i) % 12 for i in intervals],
        "seventh": 11 if major7 else 10,
        "use_flats": flats,
        "explicit": bool(ext),
    }


def with_seventh(chord: dict) -> dict:
    """Supply a diatonic seventh for an unextended triad, preserving legacy labels."""
    if len(chord["intervals"]) != 3:
        return chord
    seventh = chord["seventh"]
    suffix = "" if chord["explicit"] else ("maj7" if seventh == 11 else "7")
    return dict(
        chord,
        intervals=[*chord["intervals"], seventh],
        symbol=chord["symbol"] + suffix,
        quality=chord["quality"] + suffix,
        pitch_classes=[*chord["pitch_classes"], (chord["root_pc"] + seventh) % 12],
    )


def _four_parts(intervals):
    # Drop a neutral fifth before sacrificing the guide tones or top colour.
    if len(intervals) > 4:
        return (0, intervals[1], intervals[3], intervals[-1])
    return intervals


@lru_cache(maxsize=512)
def _satb(pc, intervals, center):
    classes = {(pc + n) % 12 for n in _four_parts(intervals)}
    parts = [
        tuple(n for n in range(center + lo, center + hi + 1) if n % 12 in classes)
        for lo, hi in ((-20, 0), (-12, 7), (-5, 14), (0, 19))
    ]
    options = []
    for bass, tenor, alto, soprano in product(*parts):
        if not (0 < tenor - bass <= 19 and 0 < alto - tenor <= 12 and 0 < soprano - alto <= 12):
            continue
        notes = (bass, tenor, alto, soprano)
        if {n % 12 for n in notes} != classes:
            continue
        penalty = sum(abs(n - center - d) for n, d in zip(notes, (-12, -4, 3, 9))) / 20
        penalty += 1.5 * (bass % 12 != pc)
        if len(classes) == 3 and sum(n % 12 == pc for n in notes) < 2:
            penalty += 1
        options.append((notes, penalty))
    return tuple(sorted(options, key=lambda pair: pair[1])[:32])


_STRINGS = (40, 45, 50, 55, 59, 64)


@lru_cache(maxsize=256)
def _guitar(pc, intervals, barre):
    """Search four-fret hand positions in standard tuning, muting unused strings."""
    classes = {(pc + i) % 12 for i in intervals}
    important = {(pc + i) % 12 for i in _four_parts(intervals) if i != 7}
    options = {}
    for low in range(3):
        first_fret = (pc - _STRINGS[low]) % 12
        if barre and first_fret == 0:
            first_fret = 12
        for position in range(max(int(barre), first_fret - 3), first_fret + 1):
            frets = range(position, position + 4)
            choices = [
                [f for f in frets if (string + f) % 12 in classes] + [None] for string in _STRINGS[low + 1 :]
            ]
            for fingers in product(*choices):
                shape = (first_fret, *fingers)
                played = [f for f in shape if f is not None]
                if len(played) < 3 or (barre and played.count(position) < 2):
                    continue
                # A barre costs one finger. Adjacent notes at a single fret can
                # also be stopped together (e.g. the A-shape ring finger barre).
                fingers_used = int(barre) + sum(
                    f is not None and f > (position if barre else 0) and (i == 0 or shape[i - 1] != f)
                    for i, f in enumerate(shape)
                )
                if fingers_used > 4:
                    continue
                notes = tuple(s + f for s, f in zip(_STRINGS[low:], shape) if f is not None)
                present = {p % 12 for p in notes}
                score = 30 * len(important - present) + 8 * len(classes - present)
                score += 2 * (6 - len(played)) + 2 * shape.count(None) + fingers_used / 3
                score += position * (0.45 if barre else 2) - played.count(0)
                if barre:
                    score += 3 * (first_fret - position)
                options[notes] = min(score, options.get(notes, float("inf")))
    return tuple(sorted(options.items(), key=lambda pair: pair[1])[:12])


def _shells(chord, style):
    tones = chord["intervals"]
    third = tones[1] if len(tones) >= 3 else 4
    fifth = tones[2] if len(tones) >= 3 else 7
    seventh = next((i for i in tones if 9 <= i <= 11), chord["seventh"])
    ninth = next((i for i in tones if 13 <= i <= 15), 14)
    if third == 2:
        # The suspended second already supplies the ninth. Use a fourth
        # in its place to keep both inversions distinct and rootless.
        third = 5
    if 18 in tones:
        fifth = 6
    a = (third, fifth, seventh, ninth)
    b = (seventh, ninth, third + 12, fifth + 12)
    return (a, b) if style.endswith("_a") else (b, a)


def _options(chord, style, center, first):
    pc = chord["root_pc"]
    intervals = tuple(chord["intervals"])
    if style == "satb":
        return _satb(pc, intervals, center)
    if style.startswith("guitar"):
        return _guitar(pc, intervals, style == "guitar_barre")
    if style.startswith("jazz"):
        # A and B are complementary inversions. Start in the requested one
        # and exchange them over fourths to retain common guide tones.
        layouts = list(_shells(chord, style))
    elif style == "power":
        layouts = [(0, 7, 12)]
    else:
        layouts = [intervals]
        compact = sorted({i % 12 for i in intervals})
        for i in range(1, len(compact)):
            layouts.append((*compact[i:], *(n + 12 for n in compact[:i])))

    options = {}
    for inversion, layout in enumerate(layouts):
        if first and inversion:
            continue
        for base in range(center - 36 + pc, center + 13, 12):
            pitches = [base + i for i in layout]
            if style == "drop2" and len(pitches) >= 3:
                pitches[-2] -= 12
            elif style == "open" and len(pitches) >= 3:
                pitches[1] += 12
            elif style in ("bass_and_triad", "orchestral_divisi"):
                bass = center - 12 + pc
                while bass >= pitches[0]:
                    bass -= 12
                if style == "orchestral_divisi":
                    while pitches[0] - bass < 12:
                        bass -= 12
                    pitches[-1] += 12
                pitches.append(bass)
            notes = tuple(sorted(set(pitches)))
            if notes[0] < 0 or notes[-1] > 127:
                continue
            distance = abs((notes[0] + notes[-1]) / 2 - (center + 5))
            penalty = distance * 0.12
            if first and not style.startswith("jazz"):
                penalty += abs(base - center - pc)
            options[notes] = penalty
    return tuple(options.items())


_PAIRS = tuple(combinations(range(4), 2))


def _motion(before, after, satb):
    # Compare ordered voices. When a chord gains or loses voices, match the
    # smaller group to the nearest ordered subset of the larger group.
    if len(before) != len(after):
        small, large = sorted((before, after), key=len)
        return min(
            sum(abs(a - b) for a, b in zip(small, subset)) for subset in combinations(large, len(small))
        ) + 2 * (len(large) - len(small))
    movement = [b - a for a, b in zip(before, after)]
    cost = sum(abs(d) for d in movement)
    if satb:
        for i, j in _PAIRS:
            if movement[i] * movement[j] > 0:
                old = (before[j] - before[i]) % 12
                if old in (0, 7) and (after[j] - after[i]) % 12 == old:
                    cost += 100
        cost += sum(max(0, abs(d) - 5) for d in movement[1:])
    return cost


def _lead(chords, style, center):
    """Shortest path through the layered graph of playable chord shapes."""
    costs = {}
    parents = []
    for index, chord in enumerate(chords):
        options = _options(chord, style, center, index == 0)
        if not options:
            raise theory.MusicTheoryError("theory.bad_field", f"No playable {style} shape for {chord['symbol']}")
        layer, links = {}, {}
        for shape, penalty in options:
            if index:
                cost, links[shape] = min(
                    (prior + _motion(previous, shape, style == "satb"), previous)
                    for previous, prior in costs.items()
                )
            else:
                cost = 0
            layer[shape] = cost + penalty
        parents.append(links)
        costs = layer
    path = [min(costs, key=costs.get)]
    for links in reversed(parents[1:]):
        path.append(links[path[-1]])
    return reversed(path)


def voice_progression(
    root: str,
    scale: str,
    numerals: list[str] | tuple[str, ...],
    *,
    voicing: str = "satb",
    octave: int = 4,
    beats_per_chord: float = 4.0,
    ppq: int = 480,
    velocity: int = 84,
    start_tick: int = 0,
) -> dict:
    """Build clip-local chords and MIDI events, rounding shared tick boundaries once."""
    _key(root, scale)
    if voicing not in VOICING_STYLES or not isinstance(numerals, (list, tuple)) or not numerals:
        raise theory.MusicTheoryError("theory.bad_field", "Expected a voicing style and nonempty numeral list")
    for key, value, low, high in (
        ("octave", octave, 0, 8),
        ("ppq", ppq, 1, 32767),
        ("velocity", velocity, 1, 127),
        ("start_tick", start_tick, 0, 2**63 - 1),
    ):
        if type(value) is not int or not low <= value <= high:
            raise theory.MusicTheoryError("theory.bad_field", f"{key} must be an integer in {low}..{high}")
    if type(beats_per_chord) not in (int, float) or not 1 / ppq <= beats_per_chord <= 1024:
        raise theory.MusicTheoryError("theory.bad_field", "Expected at least one tick and at most 1024 beats")
    parsed = [parse_chord_symbol(token, root, scale) for token in numerals]
    if voicing == "seventh":
        parsed = [with_seventh(chord) for chord in parsed]
    center = min(108, max(24, (octave + 1) * 12))
    chords, notes = [], []
    tick = start_tick
    for index, (chord, pitches) in enumerate(zip(parsed, _lead(parsed, voicing, center)), 1):
        end = start_tick + round(index * beats_per_chord * ppq)
        chords.append(
            dict(
                symbol=chord["symbol"],
                numeral=chord["numeral"],
                root_pc=chord["root_pc"],
                pitches=list(pitches),
                bass_pitch=pitches[0],
                start_tick=tick,
                length_ticks=end - tick,
            )
        )
        notes.extend(dict(pitch=p, start_tick=tick, length_ticks=end - tick, velocity=velocity) for p in pitches)
        tick = end
    return dict(root=root, scale=scale, voicing=voicing, chords=chords, notes=notes)
