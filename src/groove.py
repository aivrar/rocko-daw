"""Deterministic, clip-local MIDI generators. All timing is in ticks at the supplied PPQ."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
import math
import random

if __package__:
    from . import harmony
else:
    import harmony


def _pocket(offsets, accents, drum_offsets=None, jitter=0):
    # One cell per sixteenth, measured in ticks at 480 PPQ. Accents are additive.
    return dict(offsets=offsets, accents=accents, drum_offsets=drum_offsets or {}, jitter=jitter)


GROOVE_TEMPLATES = {
    "straight": _pocket((0,) * 4, (0,) * 4),
    "mpc_16th": _pocket((0, 32, 0, 32), (5, -7, 1, -5)),
    "dilla_drunk": _pocket(
        (0, 25, -7, 35, 1, 31, -10, 20), (4, -8, 2, -9, 6, -6, -1, -7), {36: -5, 38: 22, 40: 22, 42: -6, 46: 5}, 3
    ),
    "jazz_triplet": _pocket((0, 40, 80, 40), (4, -9, -4, -8), {38: 6, 51: -2}),
    "funk_16th": _pocket((0, 8, -3, 11), (7, -8, 3, -4), {38: 4, 42: -3}, 2),
    "bossa_clave": _pocket(
        (0, -2, 4, -3, 1, 3, -4, 2) * 2, (6, -5, -4, 5, -2, -5, 3, -5, -2, -4, 6, -4, -3, 4, -2, -5)
    ),
    "reggae_one_drop": _pocket((0, 9, 12, 9) * 4, (-3, -6, 4, -8) * 2 + (8, -6, 5, -8) * 2, {37: 8}),
    "dnb_break": _pocket((0, 6, -4, 10, 0, -6, 7, -3), (5, -10, 2, -6, 6, -8, 3, -7), {38: -2}, 2),
    "trap_triplet": _pocket((0, 40, 0, -40), (7, -6, 1, -6)),
    "waltz_3_4": _pocket((0, 2, 3, 4, -6, 0, 1, 2, 6, 5, 3, 1), (9, -6, 0, -6, 2, -5, -2, -5, 0, -6, -4, -7)),
    "odd_5_4": _pocket((0, 5, -1, 6) * 5, (8, -6, 2, -5, 1, -6, 2, -5, 0, -5, 1, -6, 6, -5, 1, -5, 1, -5, 0, -6)),
    "odd_7_8": _pocket(
        (0, 5, -1, 6, 0, 6, -1, 5, 1, 7, 1, 6, -3, 4), (8, -6, 0, -5, 5, -7, 1, -7, 6, -7, 0, -5, 0, -7)
    ),
}


def euclidean_pattern(pulses: int, steps: int, rotation: int = 0) -> list[int]:
    """Bjorklund's recursive grouping, aligned to a hit. Positive rotation delays it."""
    if any(type(v) is not int for v in (pulses, steps, rotation)) or not 0 <= pulses <= steps:
        raise ValueError("Expected integer 0 <= pulses <= steps and integer rotation")
    if pulses == 0 or pulses == steps:
        return [int(pulses > 0)] * steps
    counts, remainders = [], [pulses]
    divisor = steps - pulses
    while remainders[-1] > 1:
        q, r = divmod(divisor, remainders[-1])
        divisor = remainders[-1]
        counts.append(q)
        remainders.append(r)
    counts.append(divisor)
    pattern = []

    def build(level):
        if level < 0:
            pattern.append(int(level == -2))
            return
        for _ in range(counts[level]):
            build(level - 1)
        if remainders[level]:
            build(level - 2)

    build(len(counts) - 1)
    start = (pattern.index(1) - rotation) % steps
    return pattern[start:] + pattern[:start]


def _velocity(v):
    return min(127, max(1, round(v)))


def _note(pitch, tick, length, velocity):
    return dict(pitch=pitch, start_tick=tick, length_ticks=max(1, length), velocity=_velocity(velocity))


def apply_groove(
    notes: list[dict], groove: str = "straight", *, amount: float = 1.0, ppq: int = 480, seed: int = 0
) -> list[dict]:
    """Offset from the closest grid cell without quantizing away existing timing."""
    if groove not in GROOVE_TEMPLATES or not 0 <= amount <= 1 or ppq <= 0:
        raise ValueError("Expected a known groove, amount 0..1 and positive PPQ")
    pocket = GROOVE_TEMPLATES[groove]
    rng = random.Random(seed)
    result = []
    for note in notes:
        tick = note.get("start_tick", 0)
        cell = round(tick * 4 / ppq) % len(pocket["offsets"])
        offset = pocket["offsets"][cell] + pocket["drum_offsets"].get(note.get("pitch"), 0)
        jitter = pocket["jitter"]
        if jitter:
            offset += rng.randint(-jitter, jitter)
        position = max(0, tick + round(offset * amount * ppq / 480))
        velocity = _velocity(note.get("velocity", 90) + pocket["accents"][cell] * amount)
        result.append(dict(note, start_tick=position, velocity=velocity))
    return result


# Kick and backbeat positions in sixteenths, top subdivision, cymbal, pocket.
# Patterns repeat for long bars. Compound time is grouped separately below.
_BOSSA_CLAVE = tuple(i for i, hit in enumerate(euclidean_pattern(5, 16, -6)) if hit)
_DRUMS = {
    "straight": ((0, 8), (4, 12), 2, 42, "straight"),
    "techno": ((0, 4, 8, 12), (4, 12), 2, 42, "straight"),
    "house": ((0, 4, 8, 12), (4, 12), 1, 42, "mpc_16th"),
    "dnb": ((0, 10), (4, 12), 1, 42, "dnb_break"),
    "dubstep": ((0, 6, 13), (8,), 2, 42, "straight"),
    "trap": ((0, 7, 10, 14), (8,), 2, 42, "straight"),
    "boom_bap": ((0, 3, 10), (4, 12), 2, 42, "mpc_16th"),
    "lofi": ((0, 7, 10), (4, 12), 2, 42, "dilla_drunk"),
    "rock": ((0, 6, 8, 10), (4, 12), 2, 42, "straight"),
    "metal": ((0, 2, 3, 6, 7, 8, 10, 11, 14, 15), (4, 12), 2, 51, "straight"),
    "jazz": ((0, 8), (6, 12), 2, 51, "jazz_triplet"),
    "funk": ((0, 3, 6, 10, 13), (4, 12), 1, 42, "funk_16th"),
    "bossa": ((0, 3, 8, 11), _BOSSA_CLAVE, 2, 42, "bossa_clave"),
    "reggae": ((8,), (8,), 2, 42, "reggae_one_drop"),
    "waltz": ((0,), (4, 8), 2, 42, "waltz_3_4"),
    "orchestral_perc": ((0, 8, 14), (6, 12), 4, 45, "straight"),
    "pop": ((0, 6, 8), (4, 12), 2, 42, "straight"),
    "synthwave": ((0, 4, 8, 12), (4, 12), 1, 42, "straight"),
    "odd_meter": ((0, 6, 12), (4, 10), 2, 51, "straight"),
}
DRUM_STYLES = tuple(_DRUMS)
_FILLS = ((38, 48, 45, 43), (48, 38, 43, 41), (38, 38, 45, 41), (45, 48, 38, 43))


def _playable(hits):
    """Resolve collisions *after* groove and tick rounding, strongest articulations first."""
    slots = defaultdict(list)
    for hit in hits:
        slots[hit["start_tick"]].append(hit)
    for tick in sorted(slots):
        used = set()
        hands = 0
        for hit in sorted(slots[tick], key=lambda h: -h["velocity"]):
            pitch = hit["pitch"]
            if pitch in used or (pitch in (42, 44, 46) and used.intersection((42, 44, 46))):
                continue
            if pitch not in (36, 44):
                if hands == 2:
                    continue
                hands += 1
            used.add(pitch)
            yield hit


def generate_drums(
    bars: int,
    *,
    style: str = "straight",
    numerator: int = 4,
    denominator: int = 4,
    ppq: int = 480,
    seed: int = 0,
    fill_every_bars: int = 4,
    intensity: float = 0.8,
    start_tick: int = 0,
) -> list[dict]:
    """Play a metered drum part, ending fills at the next phrase's downbeat."""
    if style not in _DRUMS or min(numerator, denominator, ppq) <= 0 or not 0 <= intensity <= 1:
        raise ValueError("Invalid drum style, time signature, PPQ or intensity")
    bar_ticks = int(round(numerator * ppq * 4 / denominator))
    if bar_ticks < 1 or min(start_tick, bars, fill_every_bars) < 0:
        raise ValueError("Invalid drum timing")
    steps = max(1, round(numerator * 16 / denominator))
    kicks, backbeats, stride, top, pocket = _DRUMS[style]
    snare = 37 if style in ("bossa", "reggae") else 39 if style in ("house", "synthwave") else 38
    if denominator == 8 and numerator % 3 == 0:
        # Dotted-quarter pulses in compound time.
        kicks, backbeats = (0,), (6,)
        cycle, pocket = 12, "straight"
    elif style == "odd_meter" and (numerator, denominator) == (7, 8):
        cycle, kicks, backbeats, pocket = 14, (0, 4, 8), (2, 6, 12), "odd_7_8"
    elif style == "odd_meter" and (numerator, denominator) == (5, 4):
        cycle, kicks, backbeats, pocket = 20, (0, 6, 12), (4, 10, 16), "odd_5_4"
    else:
        cycle = 12 if style == "waltz" else 16

    rng = random.Random(seed)
    first_fill = rng.randrange(len(_FILLS))
    result = []
    for bar in range(bars):
        base = start_tick + bar * bar_ticks
        hits = []
        fill = fill_every_bars and (bar + 1) % fill_every_bars == 0
        fill_start = max(0, steps - 4) if fill else steps
        strength = (0.42 + 0.58 * intensity) * (1 + 0.04 * math.sin(bar * math.pi / 2))

        def strike(step, pitch, level):
            tick = min(bar_ticks - 1, round(step * bar_ticks / steps))
            hits.append(_note(pitch, tick, ppq // 8, level * strength + rng.randrange(-4, 5)))

        if bar and fill_every_bars and bar % fill_every_bars == 0:
            strike(0, 49, 127)
        for step in range(fill_start):
            cell = step % cycle
            if cell in kicks:
                strike(step, 36, 112 if step == 0 else 99)
            if cell in backbeats:
                strike(step, snare, 81 if style in ("jazz", "bossa") else 109)
            if step % stride == 0:
                open_hat = (style in ("house", "techno") and step % 4 == 2) or (
                    top == 42 and step == steps - 2 and bar % 2
                )
                if style == "jazz" and cell in (4, 12):
                    strike(step, 44, 69)
                if style != "jazz" or cell % 8 != 2:
                    strike(step, 46 if open_hat else top, (83, 46, 69, 52)[step % 4])
            if step == min(3, fill_start - 1) or (step % 8 == 7 and rng.random() < 0.45 * intensity):
                strike(step, 38, rng.randint(24, 39))
            if style == "trap" and step % 8 == 6:
                # Three attacks in the space of a single eighth.
                strike(step + 2 / 3, 42, 54)
                strike(step + 4 / 3, 42, 67)

        if fill:
            phrase = (bar + 1) // fill_every_bars - 1
            pattern = _FILLS[(first_fill + phrase) % len(_FILLS)]
            for j, step in enumerate(range(fill_start, steps)):
                strike(step, pattern[j], 84 + 11 * j)
            if phrase % 2:
                strike(steps - 0.5, 38, 112)

        for hit in apply_groove(hits, pocket, ppq=ppq, seed=seed + bar):
            # The crash marks a shared phrase boundary even for loose pockets.
            hit["start_tick"] = base if hit["pitch"] == 49 else base + min(bar_ticks - 1, hit["start_tick"])
            hit["length_ticks"] = min(hit["length_ticks"], base + bar_ticks - hit["start_tick"])
            result.append(hit)
    return list(_playable(result))


def _pitches(chord):
    return chord.get("pitches") or chord.get("midi_notes") or []


def _root(chord):
    if "root_pc" in chord:
        return chord["root_pc"]
    if "root_midi" in chord:
        return chord["root_midi"] % 12
    if "bass_pitch" in chord:
        return chord["bass_pitch"] % 12
    return _pitches(chord)[0] % 12


def _bass_register(note):
    """Fold by octaves so that even extreme requests preserve pitch class."""
    if note < 28:
        return 28 + (note - 28) % 12
    if note > 55:
        return 55 - (55 - note) % 12
    return note


# (Sixteenth position, scale/chord function) and gate ratio for each repeating bar.
_BASS = {
    "walking_jazz": (((0, "root"), (4, "third"), (8, "fifth"), (12, "third")), 0.96),
    "sub_808": (((0, "root"), (7, "root"), (10, "octave")), 0.97),
    "acid_303": (
        (
            (0, "root"),
            (2, "octave"),
            (3, "root"),
            (6, "fifth"),
            (7, "root"),
            (9, "octave"),
            (10, "step"),
            (12, "root"),
            (15, "fifth"),
        ),
        0.68,
    ),
    "funk_slap": (((0, "root"), (3, "octave"), (6, "fifth"), (7, "step"), (10, "root"), (14, "octave")), 0.52),
    "rock_picked": (tuple((i, "fifth" if i == 14 else "root") for i in range(0, 16, 2)), 0.84),
    "metal_gallop": (tuple((i, "root") for i in range(16) if i % 4 != 1), 0.67),
    "pulse": (tuple((i, "root") for i in range(0, 16, 4)), 0.76),
    "pedal_drone": (((0, "root"),), 1.0),
    "orchestral_arco": (((0, "root"), (8, "fifth")), 0.98),
    "reggae_dub": (((0, "root"), (6, "third"), (8, "fifth"), (11, "root")), 0.64),
    "boom_bap": (((0, "root"), (3, "root"), (10, "fifth"), (14, "step")), 0.79),
    "dnb_reese": (((0, "root"), (6, "step"), (10, "root"), (13, "octave")), 0.94),
}
BASS_STYLES = tuple(_BASS)


def generate_bass(
    chords: list[dict],
    *,
    style: str = "pulse",
    root: str = "C",
    scale: str = "minor",
    ppq: int = 480,
    seed: int = 0,
    groove: str = "straight",
    octave: int = 2,
) -> list[dict]:
    """Follow the voiced bass, except for walking lines which resolve to harmonic roots."""
    if style not in _BASS or ppq <= 0:
        raise ValueError("Invalid bass style or PPQ")
    pattern, gate = _BASS[style]
    rng = random.Random(seed)
    key = harmony.scale_pitches(root, scale, 28, 55)
    center = (octave + 1) * 12
    walking = style == "walking_jazz"
    result = []
    for index, chord in enumerate(chords):
        pc = _root(chord)
        bass_pc = pc if walking else chord.get("bass_pitch", pc) % 12
        bass = _bass_register(center + bass_pc)
        intervals = sorted({(p - pc) % 12 for p in _pitches(chord)} - {0})

        def tone(ideal):
            offset = min(intervals, key=lambda i: abs(i - ideal)) if intervals else ideal
            value = _bass_register(center + pc + offset)
            if not intervals:
                return min(key, key=lambda p: abs(p - value))
            return value

        tones = dict(
            root=bass,
            third=tone(4),
            fifth=tone(7),
            octave=_bass_register(bass + 12),
            step=min(key, key=lambda p: abs(p - (bass + 2))),
        )
        start, duration = chord["start_tick"], chord["length_ticks"]
        events = []
        for bar in range(0, 1 if style == "pedal_drone" else duration, 4 * ppq):
            for step, role in pattern:
                offset = bar + round(step * ppq / 4)
                if offset < duration:
                    events.append((offset, tones[role]))
        if walking and len(events) > 1:
            target = _bass_register(center + _root(chords[(index + 1) % len(chords)]))
            approaches = [p for p in (target - 1, target + 1) if 28 <= p <= 55]
            # Favour the chromatic (out-of-key) side, then the shorter approach.
            pitch = min(approaches, key=lambda p: (p in key, abs(p - events[-2][1])))
            events[-1] = events[-1][0], pitch

        # A bass pitch can share a MIDI number with a drum. Apply the metric
        # accents separately so the snare delay never leaks into the bass.
        timing = [
            dict(start_tick=start + offset, velocity=(98 if offset % ppq == 0 else 81) + rng.randint(-6, 6))
            for offset, _ in events
        ]
        shifted = apply_groove(timing, groove, ppq=ppq, seed=seed + index)
        for i, ((_, pitch), hit) in enumerate(zip(events, shifted)):
            tick = min(start + duration - 1, max(start, hit["start_tick"]))
            end = min(start + duration, shifted[i + 1]["start_tick"]) if i + 1 < len(events) else start + duration
            result.append(_note(pitch, tick, round((end - tick) * gate), hit["velocity"]))
    return result


MOTIF_VARIATIONS = (
    "antecedent_consequent",
    "original",
    "sequence",
    "inversion",
    "displacement",
    "fragment",
    "climax",
)
_MOTIF_GATE = {"lyrical": 0.88, "staccato": 0.42, "rhythmic": 0.60, "legato": 1.0}
MOTIF_STYLES = tuple(_MOTIF_GATE)


def generate_motif(
    chords: list[dict],
    *,
    root: str = "C",
    scale: str = "minor",
    bars: int = 8,
    ppq: int = 480,
    seed: int = 0,
    density: float = 0.55,
    octave: int = 5,
    style: str = "lyrical",
    variation: str = "antecedent_consequent",
) -> list[dict]:
    """Develop a seed rhythm and scale-degree contour over repeating four-beat bars."""
    if variation not in MOTIF_VARIATIONS or ppq <= 0 or not 0 <= density <= 1:
        raise ValueError("Invalid motif variation, PPQ or density")
    if not chords or density == 0:
        return []
    rng = random.Random(seed)
    pitches = harmony.scale_pitches(root, scale, 0, 127)
    center = min(108, max(18, (octave + 1) * 12))
    anchor = min(range(len(pitches)), key=lambda i: abs(pitches[i] - center))
    starts = [c["start_tick"] for c in chords]
    origin = starts[0]
    period = starts[-1] + chords[-1]["length_ticks"] - origin
    if period <= 0:
        raise ValueError("Expected positive chord lengths")
    pools = []
    for chord in chords:
        pcs = {p % 12 for p in _pitches(chord)} or {_root(chord)}
        pools.append([p for p in pitches if p % 12 in pcs] or pitches)
    # One rhythmic cell and one interval contour are reused by every phrase.
    rhythm = sorted([0, *rng.sample(range(1, 8), max(0, round(density * 8) - 1))])
    contour = [0]
    for _ in range(7):
        contour.append(max(-3, min(4, contour[-1] + rng.choice((-2, -1, 1, 2)))))
    forms = ("original", "sequence", "inversion", "fragment", "displacement", "sequence", "climax", "fragment")
    gate = _MOTIF_GATE.get(style, 0.78)
    result = []
    last = pitches[anchor]
    for bar in range(bars):
        form = forms[bar % 8] if variation == "antecedent_consequent" else variation
        answer = bar // 4 % 2
        shift = (0, 2, 1, -1)[bar % 4] + answer
        cells = rhythm[:]
        if form == "sequence":
            shift += 2
        elif form == "displacement":
            cells = [c + 1 for c in rhythm if c < 7]
        elif form == "fragment":
            cells = rhythm[: max(1, (len(rhythm) + 1) // 2)]
        elif form == "climax":
            cells = sorted(set(rhythm + [2, 4, 6]))
            shift += 4
        if bar % 4 == 3:
            # The question breathes early. The answer settles on a longer cadence.
            cells = [c for c in cells if c < 5]
            if answer:
                cells = sorted(set(cells + [4]))
        for j, cell in enumerate(cells):
            at = bar * 4 * ppq + round(cell * ppq / 2)
            tick = origin + at
            phase = origin + at % period
            idx = bisect_right(starts, phase) - 1
            left = starts[idx] + chords[idx]["length_ticks"] - phase
            if left <= 0:
                continue
            direction = -1 if form == "inversion" else 1
            degree = anchor + shift + direction * contour[j]
            target = pitches[min(len(pitches) - 1, max(0, degree))]
            strong = cell % 2 == 0 or phase == starts[idx]
            cadence = bar % 8 == 7 and cell == 4
            if strong:
                pool = pools[idx]
                if cadence:
                    pool = [p for p in pool if p % 12 == _root(chords[idx])] or pool
                pitch = min(pool, key=lambda p: (max(0, abs(p - last) - 7), abs(p - target), abs(p - last)))
            else:
                # A weak beat connects by one scale step, including across an inversion.
                delta = 1 if target > last or (target == last and direction > 0) else -1
                pitch = pitches[min(len(pitches) - 1, max(0, pitches.index(last) + delta))]
            following = cells[j + 1] if j + 1 < len(cells) else (7 if bar % 4 == 3 else 8)
            space = round(following * ppq / 2) - round(cell * ppq / 2)
            duration = min(left, round(min(space, ppq * (1.5 if cadence else 1)) * gate))
            level = (92 if strong else 75) + (9 if form == "climax" else 0) + rng.randint(-5, 5)
            result.append(_note(pitch, tick, duration, level))
            last = pitch
    return result


def arpeggiate(
    chords: list[dict],
    *,
    pattern: str = "up",
    rate_ticks: int = 120,
    octaves: int = 1,
    gate: float = 0.85,
    velocity: int = 86,
    seed: int = 0,
) -> list[dict]:
    """Cycle sorted pitches, reflecting without duplicating endpoints on a bounce."""
    if pattern not in ("up", "down", "updown", "downup", "random", "chordal"):
        raise ValueError("Unknown arpeggio pattern")
    if rate_ticks <= 0 or octaves < 1 or not 0 < gate <= 1:
        raise ValueError("Expected positive rate, octaves and gate up to 1")
    rng = random.Random(seed)
    result = []
    for chord in chords:
        path = sorted({p + 12 * i for p in _pitches(chord) for i in range(octaves) if p + 12 * i <= 127})
        if not path:
            continue
        if pattern.startswith("down"):
            path.reverse()
        if pattern in ("updown", "downup"):
            path += path[-2:0:-1]
        start = chord["start_tick"]
        end = start + chord["length_ticks"]
        for i, tick in enumerate(range(start, end, rate_ticks)):
            if pattern == "chordal":
                playing = path
            else:
                playing = [rng.choice(path) if pattern == "random" else path[i % len(path)]]
            result.extend(_note(p, tick, min(end - tick, round(rate_ticks * gate)), velocity) for p in playing)
    return result


def strum_offsets(pitches, spread_ticks, pattern, index, rng):
    """Return delays in input order so clip edits keep each note's ID and metadata."""
    if pattern not in ("down", "up", "down_up", "up_down", "random") or spread_ticks < 0:
        raise ValueError("Invalid strum pattern or spread")
    strokes = pattern.split("_")
    up = strokes[index % len(strokes)] == "up"
    if pattern == "random":
        up = rng.choice((True, False))
    order = sorted(range(len(pitches)), key=pitches.__getitem__, reverse=up)
    offsets = [0] * len(order)
    for position, i in enumerate(order):
        offsets[i] = position * spread_ticks
    return offsets


def strum_chords(
    chords: list[dict], *, spread_ticks: int = 18, pattern: str = "down_up", velocity: int = 82, seed: int = 0
) -> list[dict]:
    """Delay each successive string by spread_ticks and retain the shared release."""
    rng = random.Random(seed)
    result = []
    for index, chord in enumerate(chords):
        pitches = _pitches(chord)
        offsets = strum_offsets(pitches, spread_ticks, pattern, index, rng)
        for delay, pitch in sorted(zip(offsets, pitches)):
            delay = min(chord["length_ticks"] - 1, delay)
            result.append(
                _note(
                    pitch, chord["start_tick"] + delay, chord["length_ticks"] - delay, velocity + rng.randint(-3, 3)
                )
            )
    return result


def cc_expression_ramp(
    start_tick: int,
    end_tick: int,
    *,
    cc: int = 11,
    start_val: int = 64,
    end_val: int = 112,
    steps: int = 16,
    curve: str = "arch",
) -> list[dict]:
    """Sample a controller envelope including its endpoints. An arch returns to start_val."""
    if curve not in ("linear", "exp", "arch", "swell", "fade"):
        raise ValueError("Unknown CC curve")
    if not 0 <= start_tick < end_tick or steps < 2 or not all(0 <= v <= 127 for v in (cc, start_val, end_val)):
        raise ValueError("Invalid controller, value, step count or tick range")
    result = []
    count = min(steps, end_tick - start_tick + 1)
    # Normalize an arch even when the midpoint falls between samples.
    peak = math.sin(math.pi * ((count - 1) // 2) / (count - 1))
    for i in range(count):
        t = i / (count - 1)
        if curve == "exp":
            fraction = (math.exp(3 * t) - 1) / (math.exp(3) - 1)
        elif curve == "arch":
            fraction = math.sin(math.pi * t) / peak if peak else 0
        elif curve == "swell":
            fraction = t * t * (3 - 2 * t)
        elif curve == "fade":
            fraction = 1 - (1 - t) ** 2
        else:
            fraction = t
        result.append(
            dict(
                tick=start_tick + round((end_tick - start_tick) * t),
                cc=cc,
                value=round(start_val + (end_val - start_val) * fraction),
            )
        )
    return result
