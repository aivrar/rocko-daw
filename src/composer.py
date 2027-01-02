"""Universal MIDI-First Multi-Section Composer for Rocko DAW (Wave 3 / v1.8.0).

Builds complete, deterministic, multi-section editable MIDI arrangements across all
19 declarative Genre Packs using harmony.py, groove.py, TimeMap, Wave 2 instruments,
Wave 2 pro FX chains, and the Master Bus (t-master).
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import random
import re
import sqlite3
from typing import Any
import uuid

import automation
import fx
import genres
import groove
import harmony
import master
import music_theory as theory
from timemap import PPQ, TimeMap

_BPM_PROMPT_RE = re.compile(r"\b(\d{2,3})\s*bpm\b", re.IGNORECASE)

UNSUPPORTED_GENRE_RE = re.compile(
    r"\b(?:blues|reggae|country|bossa|rnb|r and b|folk|polka|kazoo|flamenco|"
    r"bluegrass|salsa|cumbia|gospel|opera|mariachi|zydeco|skiffle|baroque|medieval|"
    r"afrobeat|reggaeton|disco|drill|k pop|kpop|trance|ska|"
    r"gamelan|grime|shoegaze|amapiano|samba|bachata|bhangra|fado|klezmer|"
    r"gregorian|calypso|merengue|tango)\b"
)
# Specific unsupported genre names whose words overlap a broader supported catalog keyword
# (e.g. "k pop" contains "pop", "drill" is aliased under trap_808 without a dedicated drill pack).
_UNSUPPORTED_OVERRIDES_RE = re.compile(r"\b(?:k pop|kpop|drill)\b")


def resolve_explicit_genre(args: dict[str, Any]) -> str | None:
    """Return normalized explicit style/genre, or raise daw.bad_field if both are provided and conflict."""
    raw_style = args.get("style")
    raw_genre = args.get("genre")
    norm_style = raw_style.strip().lower() if isinstance(raw_style, str) else raw_style
    norm_genre = raw_genre.strip().lower() if isinstance(raw_genre, str) else raw_genre
    if norm_style is not None and norm_genre is not None and norm_style != norm_genre:
        raise ComposerError(
            "daw.bad_field",
            f"Conflicting style ({raw_style!r}) and genre ({raw_genre!r}); provide matching values or only one.",
        )
    return norm_genre if norm_genre is not None else norm_style


def prompt_words(prompt: str) -> str:
    return " ".join(re.sub(r"[_\-]", " ", str(prompt or "").lower()).replace("&", " and ").split())


def check_unsupported_genre(prompt: str) -> str | None:
    """Return the matched unsupported genre token when prompt asks for an unsupported genre."""
    words = prompt_words(prompt)
    if not words:
        return None
    override = _UNSUPPORTED_OVERRIDES_RE.search(words)
    if override is not None:
        stripped = _UNSUPPORTED_OVERRIDES_RE.sub(" ", words)
        if genres.match_genre_from_prompt(stripped) is None:
            return override.group(0)
    if genres.match_genre_from_prompt(prompt) is None:
        match = UNSUPPORTED_GENRE_RE.search(words)
        if match is not None:
            return match.group(0)
    return None


def unsupported_genre_message(matched: str = "") -> str:
    prefix = f"Requested genre {matched!r} in prompt" if matched else "Requested genre in prompt"
    return (
        f"{prefix} is not yet covered by native templates "
        f"({', '.join(genres.GENRE_PACKS)}); specify an explicit style or compose with MIDI/instruments."
    )

_SECTION_VARIATIONS: dict[str, tuple[str, ...]] = {
    "intro": ("fragment", "original", "displacement"),
    "verse": ("antecedent_consequent", "original", "sequence"),
    "pre_chorus": ("sequence", "displacement", "inversion"),
    "chorus": ("climax", "antecedent_consequent", "sequence"),
    "bridge": ("inversion", "displacement", "fragment"),
    "solo": ("antecedent_consequent", "climax", "sequence"),
    "breakdown": ("fragment", "inversion", "displacement"),
    "drop": ("climax", "sequence", "antecedent_consequent"),
    "climax": ("climax", "antecedent_consequent", "sequence"),
    "outro": ("fragment", "inversion", "original"),
}

_ARP_CYCLE = ("up", "updown", "down", "downup", "random")


class ComposerError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _derive_seed(*parts: Any) -> int:
    payload = ":".join(str(p) for p in parts).encode("utf-8")
    return int.from_bytes(hashlib.sha256(payload).digest()[:4], "big")


def _parse_meter(meter: Any, prompt: str, default_meter: tuple[int, int]) -> tuple[int, int]:
    if meter is None:
        inferred = genres.infer_meter_from_prompt(prompt)
        raw = inferred if inferred is not None else default_meter
    elif isinstance(meter, str):
        m = re.fullmatch(r"\s*(\d{1,2})\s*/\s*(\d{1,2})\s*", meter)
        if not m:
            raise ComposerError("composer.bad_field", f"Invalid meter string {meter!r}")
        raw = (int(m.group(1)), int(m.group(2)))
    elif isinstance(meter, (tuple, list)) and len(meter) == 2:
        raw = (meter[0], meter[1])
    else:
        raise ComposerError("composer.bad_field", "meter must be a (numerator, denominator) tuple or 'N/D' string")
    num, den = raw
    if (
        type(num) is not int
        or type(den) is not int
        or not (1 <= num <= 255)
        or den <= 0
        or (den & (den - 1)) != 0
        or (4 * PPQ) % den != 0
    ):
        raise ComposerError("composer.bad_field", f"Unsupported time signature {raw!r}")
    return (num, den)


def _prompt_mood(prompt: str, pack: dict[str, Any]) -> dict[str, Any]:
    words = set(re.findall(r"[a-z]+", str(prompt or "").lower()))
    minimal = bool(words & {"minimal", "sparse", "strip", "stripped", "clean", "intimate"}) or "less chaos" in str(prompt or "").lower()
    dense = bool(words & {"dense", "lush", "rich", "layered", "epic", "massive", "full"})
    dark = bool(words & {"dark", "darker", "brooding", "ominous", "industrial", "haunted", "heavy"})
    bright = bool(words & {"bright", "uplifting", "sunny", "euphoric", "happy", "warm"})
    energetic = bool(words & {"energetic", "driving", "intense", "fast", "aggressive", "relentless", "pounding"})
    relaxed = bool(words & {"chill", "relaxed", "slow", "gentle", "soft", "dreamy", "mellow"})

    default_minimal = pack["id"] in {"dark_minimal_techno", "dub_techno", "ambient"}
    density = "minimal" if minimal else "dense" if dense else ("minimal" if default_minimal else "balanced")
    darkness = 0.88 if dark else 0.22 if bright else (0.78 if pack["default_scale"] in {"phrygian", "locrian"} else 0.48)
    drive = 0.92 if energetic else 0.42 if relaxed else (0.82 if pack["family"] in {"electronic", "band"} else 0.56)
    return {
        "density": density,
        "darkness": darkness,
        "drive": drive,
        "energetic": energetic,
        "relaxed": relaxed,
        "minimal": minimal,
        "dark": dark,
    }


def _resolve_bpm(bpm: int | None, prompt: str, pack: dict[str, Any], mood: dict[str, Any]) -> int:
    if bpm is not None:
        if type(bpm) is not int or not (20 <= bpm <= 320):
            raise ComposerError("composer.bad_field", "bpm must be an integer in 20..320")
        return bpm
    m = _BPM_PROMPT_RE.search(str(prompt or ""))
    if m:
        parsed = int(m.group(1))
        if 20 <= parsed <= 320:
            return parsed
    lo, hi = pack["bpm_range"]
    base = int(pack["default_bpm"])
    if mood["energetic"]:
        base = min(hi, base + max(2, (hi - lo) // 3))
    elif mood["relaxed"]:
        base = max(lo, base - max(2, (hi - lo) // 3))
    return max(20, min(320, base))


def _allocate_sections(form: list[tuple[str, str, int, float, list[str]]], total_bars: int) -> list[dict[str, Any]]:
    """Allocate total_bars across the genre's form sections (always >= 2 sections when bars >= 4)."""
    chosen = list(form)
    min_bars = 2 if total_bars >= 4 else 1
    while len(chosen) > 2 and len(chosen) * min_bars > total_bars:
        # Preserve intro/peak/climax/chorus/verse contrast when compacting short forms.
        drop_idx = next(
            (i for i in range(len(chosen) - 1, -1, -1) if chosen[i][1] in ("outro", "pre_chorus", "bridge", "breakdown")),
            len(chosen) - 1,
        )
        chosen.pop(drop_idx)
    if len(chosen) * min_bars > total_bars:
        chosen = chosen[: max(1, total_bars // min_bars)]

    weights = [max(1, int(sec[2])) for sec in chosen]
    weight_sum = sum(weights)
    alloc = [max(min_bars, int(round(total_bars * w / weight_sum))) for w in weights]

    # Reconcile rounding to match total_bars exactly.
    while sum(alloc) > total_bars:
        idx = max(range(len(alloc)), key=lambda i: (alloc[i] > min_bars, alloc[i], -weights[i]))
        if alloc[idx] <= min_bars:
            break
        alloc[idx] -= 1
    while sum(alloc) < total_bars:
        idx = max(range(len(alloc)), key=lambda i: (weights[i], -alloc[i]))
        alloc[idx] += 1

    out: list[dict[str, Any]] = []
    cur_bar = 0
    for idx, ((sec_name, sec_type, _w, energy, roles), sec_bars) in enumerate(zip(chosen, alloc)):
        out.append({
            "index": idx,
            "name": sec_name,
            "section_type": sec_type,
            "start_bar": cur_bar,
            "bars": sec_bars,
            "energy": round(float(energy), 3),
            "active_roles": list(roles),
        })
        cur_bar += sec_bars
    return out


def _effective_groove(pack: dict[str, Any], meter: tuple[int, int]) -> str:
    num, den = meter
    if (num, den) == (3, 4):
        return "waltz_3_4"
    if (num, den) == (5, 4):
        return "odd_5_4"
    if (num, den) == (7, 8):
        return "odd_7_8"
    g = pack["groove_style"]
    return g if g in groove.GROOVE_TEMPLATES else "straight"


def _effective_drum_style(pack: dict[str, Any], meter: tuple[int, int]) -> str:
    num, den = meter
    base = pack["drum_style"]
    if (num, den) in ((5, 4), (7, 8)) or (den == 4 and num not in (3, 4)):
        return "odd_meter"
    if (num, den) == (3, 4) and base not in ("jazz", "waltz"):
        return "waltz"
    return base if base in groove.DRUM_STYLES else "straight"


def _effective_voicing(pack: dict[str, Any], sec_type: str, sec_idx: int, seed: int) -> str:
    base = pack["voicing_style"]
    if base == "jazz_rootless_a":
        return "jazz_rootless_b" if (sec_idx + seed) % 2 == 1 else "jazz_rootless_a"
    if base == "jazz_rootless_b":
        return "jazz_rootless_a" if (sec_idx + seed) % 2 == 1 else "jazz_rootless_b"
    if base == "guitar_open":
        return "power" if sec_type in ("chorus", "solo", "climax") else ("guitar_barre" if sec_idx % 2 == 1 else "guitar_open")
    if base == "orchestral_divisi":
        return "satb" if sec_type in ("intro", "verse", "bridge", "breakdown") else "orchestral_divisi"
    return base if base in harmony.VOICING_STYLES else "open"


def _section_numerals(
    pack: dict[str, Any],
    root: str,
    scale: str,
    sec_type: str,
    sec_bars: int,
    sec_idx: int,
    seed: int,
) -> list[str]:
    progs = pack["progressions"]
    base = list(progs.get(sec_type) or progs.get("verse") or next(iter(progs.values())))
    rng = random.Random(_derive_seed(seed, pack["id"], "harmony", sec_idx, sec_type))

    # Deterministic per-seed subtle progression variation while keeping genre authenticity.
    if seed != 0 and len(base) >= 3:
        mode = rng.randrange(4)
        if mode == 1 and sec_type in ("verse", "chorus", "drop", "solo", "climax"):
            alt_prog = list(progs.get("bridge") or progs.get("chorus") or base)
            base[-1] = alt_prog[-1]
        elif mode == 2 and len(base) >= 4:
            base[1], base[2] = base[2], base[1]
        elif mode == 3 and len(base) >= 4:
            shift = rng.randrange(1, len(base))
            base = base[shift:] + base[:shift]

    # Expand across sec_bars (1 chord per bar, adding turnaround lift on final bar if multi-bar).
    numerals = [base[bar % len(base)] for bar in range(sec_bars)]
    if sec_bars >= 4 and sec_type in ("pre_chorus", "bridge", "breakdown") and pack["family"] != "experimental":
        scale_ivs = harmony.SCALES[scale]
        is_minor = 3 in scale_ivs and 4 not in scale_ivs
        if pack["id"] == "metal":
            turnaround = "V5"
        elif pack["id"] in ("jazz", "orchestral", "boom_bap", "lofi_hiphop"):
            turnaround = "V7"
        else:
            turnaround = "V" if is_minor else "V7"
        try:
            harmony.parse_chord_symbol(turnaround, root, scale)
            numerals[-1] = turnaround
        except theory.MusicTheoryError:
            pass
    return numerals


def _clamp_notes(notes: list[dict[str, Any]], max_ticks: int, *, low_pitch: int = 21, high_pitch: int = 108) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for n in notes:
        start = int(n.get("start_tick", 0))
        if start < 0 or start >= max_ticks:
            continue
        length = int(n.get("length_ticks", PPQ // 4))
        length = max(1, min(length, max_ticks - start))
        pitch = max(low_pitch, min(high_pitch, int(n.get("pitch", 60))))
        vel = max(1, min(127, int(n.get("velocity", 84))))
        cleaned.append({
            "pitch": pitch,
            "start_tick": start,
            "length_ticks": length,
            "velocity": vel,
        })
    cleaned.sort(key=lambda x: (x["start_tick"], x["pitch"]))
    return cleaned


def _apply_energy_velocity(notes: list[dict[str, Any]], energy: float, mood: dict[str, Any]) -> list[dict[str, Any]]:
    scale = 0.72 + 0.34 * energy
    if mood["dark"]:
        scale *= 0.94
    if mood["energetic"]:
        scale *= 1.05
    return [
        dict(n, velocity=max(1, min(127, int(round(n["velocity"] * scale)))))
        for n in notes
    ]


def _enforce_drum_avoid_rules(
    notes: list[dict[str, Any]],
    avoid_rules: list[str],
    bar_ticks: int,
    beat_ticks: int,
    numerator: int,
) -> list[dict[str, Any]]:
    if not notes:
        return notes
    if "four_on_the_floor_kick" in avoid_rules and numerator == 4:
        # Remove any beat 2 / beat 4 kick drum (pitch 35/36) so 4-on-the-floor never occurs.
        filtered = []
        for n in notes:
            if n["pitch"] in (35, 36):
                pos_in_bar = n["start_tick"] % bar_ticks
                beat_idx = round(pos_in_bar / max(1, beat_ticks))
                near_beat = abs(pos_in_bar - beat_idx * beat_ticks) <= beat_ticks // 5
                if near_beat and beat_idx in (1, 3):
                    continue
            filtered.append(n)
        return filtered
    return notes


def _generate_drum_clip(
    pack: dict[str, Any],
    sec: dict[str, Any],
    meter: tuple[int, int],
    bar_ticks: int,
    beat_ticks: int,
    sec_seed: int,
    mood: dict[str, Any],
) -> list[dict[str, Any]]:
    num, den = meter
    sec_bars = sec["bars"]
    sec_len = sec_bars * bar_ticks
    sec_type = sec["section_type"]
    drum_style = _effective_drum_style(pack, meter)
    intensity = min(1.0, max(0.25, sec["energy"] * (1.06 if mood["energetic"] else 0.90 if mood["relaxed"] else 1.0)))
    fill_every = 2 if (sec_bars >= 4 and sec_type in ("pre_chorus", "climax", "drop", "solo")) else min(4, max(2, sec_bars))
    hits = groove.generate_drums(
        sec_bars,
        style=drum_style,
        numerator=num,
        denominator=den,
        ppq=PPQ,
        seed=sec_seed,
        fill_every_bars=fill_every,
        intensity=intensity,
        start_tick=0,
    )
    rng = random.Random(_derive_seed(sec_seed, "drum_var", sec["index"]))
    # Section entrance crash on high-energy sections (never on quiet intros/outros/ambient).
    if sec_type in ("chorus", "drop", "climax", "solo") and sec["energy"] >= 0.78:
        hits.append({
            "pitch": 49,
            "start_tick": 0,
            "length_ticks": max(60, beat_ticks // 2),
            "velocity": max(70, min(122, int(round(108 * sec["energy"])))),
        })
    # Seed-dependent ghost percussion / syncopated accent so seeds & sections vary organically.
    if sec_bars >= 2 and pack["id"] not in ("ambient", "orchestral"):
        accent_pitch = 51 if pack["id"] in ("jazz", "metal") else 46 if pack["family"] == "electronic" else 39
        step_ticks = max(60, beat_ticks // 2)
        for bar in range(sec_bars):
            if rng.random() < (0.35 + 0.35 * sec["energy"]):
                slot = rng.randrange(1, max(2, bar_ticks // step_ticks))
                tick = bar * bar_ticks + slot * step_ticks
                if tick < sec_len:
                    hits.append({
                        "pitch": accent_pitch,
                        "start_tick": tick,
                        "length_ticks": max(45, step_ticks // 2),
                        "velocity": rng.randint(48, 86),
                    })
    hits = _enforce_drum_avoid_rules(hits, pack["avoid_rules"], bar_ticks, beat_ticks, num)
    return _clamp_notes(hits, sec_len, low_pitch=27, high_pitch=87)


def _generate_bass_clip(
    pack: dict[str, Any],
    track_def: dict[str, Any],
    sec: dict[str, Any],
    chords: list[dict[str, Any]],
    root: str,
    scale: str,
    eff_groove: str,
    bar_ticks: int,
    beat_ticks: int,
    sec_seed: int,
    mood: dict[str, Any],
) -> list[dict[str, Any]]:
    sec_len = sec["bars"] * bar_ticks
    role = track_def["role"]
    bass_style = "sub_808" if role == "sub" else pack["bass_style"]
    if bass_style not in groove.BASS_STYLES:
        bass_style = "pulse"
    if sec["section_type"] in ("intro", "breakdown", "outro") and bass_style in ("metal_gallop", "acid_303", "funk_slap"):
        bass_style = "pedal_drone" if pack["family"] == "electronic" else "pulse"
    octave = int(track_def.get("octave") or (1 if role == "sub" else 2))
    notes = groove.generate_bass(
        chords,
        style=bass_style,
        root=root,
        scale=scale,
        ppq=PPQ,
        seed=sec_seed,
        groove=eff_groove,
        octave=octave,
    )
    # Deterministic per-seed pickup / passing note at phrase turnarounds.
    rng = random.Random(_derive_seed(sec_seed, "bass_var", sec["index"]))
    if len(chords) >= 2 and role != "sub":
        scale_lo = harmony.scale_pitches(root, scale, 28, 55)
        for idx in range(len(chords) - 1):
            if rng.random() < (0.40 if sec["energy"] >= 0.65 else 0.25):
                ch = chords[idx]
                nxt = chords[idx + 1]
                pickup_len = max(60, beat_ticks // 2)
                pickup_tick = ch["start_tick"] + ch["length_ticks"] - pickup_len
                if pickup_tick > ch["start_tick"] and pickup_tick < sec_len:
                    target = 36 + nxt["root_pc"]
                    cands = [p for p in scale_lo if 1 <= abs(p - target) <= 3]
                    if cands:
                        pick_p = rng.choice(cands)
                        notes.append({
                            "pitch": pick_p,
                            "start_tick": pickup_tick,
                            "length_ticks": max(40, int(pickup_len * 0.85)),
                            "velocity": rng.randint(68, 92),
                        })
    notes = _apply_energy_velocity(notes, sec["energy"], mood)
    return _clamp_notes(notes, sec_len, low_pitch=24, high_pitch=60)


def _generate_guitar_clip(
    pack: dict[str, Any],
    track_def: dict[str, Any],
    sec: dict[str, Any],
    chords: list[dict[str, Any]],
    eff_groove: str,
    bar_ticks: int,
    beat_ticks: int,
    sec_seed: int,
    mood: dict[str, Any],
) -> list[dict[str, Any]]:
    sec_len = sec["bars"] * bar_ticks
    rng = random.Random(_derive_seed(sec_seed, "guitar", sec["index"]))
    is_metal = pack["id"] == "metal"
    slices: list[dict[str, Any]] = []
    for c_idx, ch in enumerate(chords):
        start = ch["start_tick"]
        dur = ch["length_ticks"]
        pitches = list(ch["pitches"])
        if is_metal:
            # High-gain gallop / palm-muted chug rhythm.
            step = max(120, beat_ticks // 2)
            pos = 0
            beat_i = 0
            while pos < dur:
                hit_len = min(step, dur - pos)
                accent = (beat_i % 2 == 0) or rng.random() < 0.35
                hit_pitches = pitches if accent else pitches[:2]
                slices.append({
                    "pitches": hit_pitches,
                    "start_tick": start + pos,
                    "length_ticks": max(45, int(hit_len * (0.82 if accent else 0.52))),
                })
                if sec["energy"] >= 0.85 and beat_i % 2 == 1 and pos + step // 2 < dur:
                    slices.append({
                        "pitches": pitches[:1],
                        "start_tick": start + pos + step // 2,
                        "length_ticks": max(35, step // 3),
                    })
                pos += step
                beat_i += 1
        else:
            # Rock / indie strumming pattern (varied by section energy and seed).
            if sec["section_type"] in ("intro", "outro"):
                offsets = (0, dur // 2) if dur >= beat_ticks * 2 else (0,)
            elif sec["energy"] >= 0.85:
                offsets = tuple(range(0, dur, max(120, beat_ticks // 2)))
            else:
                # Driving rock groove: 1, 2&, 3, 4&.
                step = max(120, beat_ticks // 2)
                n_steps = max(1, dur // step)
                offsets = tuple(
                    s * step for s in range(n_steps)
                    if s == 0 or s % 2 == 0 or (s % 4 == 3 and rng.random() < 0.75) or rng.random() < 0.25
                )
            for j, off in enumerate(offsets):
                nxt_off = offsets[j + 1] if j + 1 < len(offsets) else dur
                seg = max(60, nxt_off - off)
                slices.append({
                    "pitches": pitches,
                    "start_tick": start + off,
                    "length_ticks": max(45, int(seg * 0.88)),
                })

    pat = track_def.get("strum_pattern") or ("down" if is_metal else "down_up")
    if sec["section_type"] == "chorus" and not is_metal and (sec_seed % 2 == 1):
        pat = "up_down"
    spread = 8 if is_metal else 18
    vel = int(round(78 + 24 * sec["energy"]))
    notes = groove.strum_chords(slices, spread_ticks=spread, pattern=pat, velocity=vel, seed=sec_seed)
    notes = groove.apply_groove(notes, eff_groove, amount=0.65, ppq=PPQ, seed=sec_seed)
    notes = _apply_energy_velocity(notes, sec["energy"], mood)
    return _clamp_notes(notes, sec_len, low_pitch=36, high_pitch=88)


def _generate_comping_clip(
    pack: dict[str, Any],
    track_def: dict[str, Any],
    sec: dict[str, Any],
    chords: list[dict[str, Any]],
    eff_groove: str,
    bar_ticks: int,
    beat_ticks: int,
    sec_seed: int,
    mood: dict[str, Any],
) -> list[dict[str, Any]]:
    """Generate idiomatic comping for piano, Rhodes, clavinet, organ, or dub chords."""
    sec_len = sec["bars"] * bar_ticks
    rng = random.Random(_derive_seed(sec_seed, "comp", track_def["id"], sec["index"]))
    gid = pack["id"]
    role = track_def["role"]
    notes: list[dict[str, Any]] = []
    base_vel = int(round(68 + 26 * sec["energy"]))

    for idx, ch in enumerate(chords):
        start = ch["start_tick"]
        dur = ch["length_ticks"]
        pitches = list(ch["pitches"])
        if not pitches:
            continue

        if gid == "dub_techno" and role == "chord":
            # Iconic hypnotic offbeat dub stabs (let tape delay carry the space).
            step = max(120, beat_ticks // 2)
            stab_slots = [1, 4] if idx % 2 == 0 else [2, 5]
            if rng.random() < 0.45:
                stab_slots.append(6)
            for s in stab_slots:
                t = start + s * step
                if t < start + dur:
                    for p in pitches:
                        notes.append({
                            "pitch": p,
                            "start_tick": t,
                            "length_ticks": max(60, int(step * 0.55)),
                            "velocity": base_vel + rng.randint(-8, 8),
                        })
        elif gid == "jazz":
            # Syncopated jazz comping (Charleston + offbeat anticipations).
            hits = [(0, int(beat_ticks * 1.2))]
            if dur >= beat_ticks * 3:
                off = int(beat_ticks * (1.5 if (idx + sec_seed) % 2 == 0 else 2.5))
                if off < dur:
                    hits.append((off, max(90, int(beat_ticks * 0.75))))
            if sec["energy"] >= 0.70 and rng.random() < 0.55 and dur >= beat_ticks * 4:
                off2 = int(beat_ticks * 3.5)
                if off2 < dur:
                    hits.append((off2, max(80, beat_ticks // 2)))
            for off, length in hits:
                for p in pitches:
                    notes.append({
                        "pitch": p,
                        "start_tick": start + off,
                        "length_ticks": min(length, dur - off),
                        "velocity": base_vel + rng.randint(-9, 7),
                    })
        elif gid in ("funk_soul", "house") and role in ("piano", "chord"):
            # Tight syncopated 16th funk clav / house stab pocket.
            sixteenth = max(60, beat_ticks // 4)
            n_sixteenths = max(1, dur // sixteenth)
            pattern = (0, 3, 6, 10, 12, 14) if gid == "funk_soul" else (0, 6, 10, 14)
            for s in pattern:
                if s < n_sixteenths and (s == 0 or rng.random() < (0.55 + 0.35 * sec["energy"])):
                    t = start + s * sixteenth
                    gate = 0.65 if gid == "funk_soul" else 1.4
                    for p in pitches:
                        notes.append({
                            "pitch": p,
                            "start_tick": t,
                            "length_ticks": min(dur - s * sixteenth, max(45, int(sixteenth * gate))),
                            "velocity": base_vel + (8 if s in (0, 6) else -6) + rng.randint(-5, 5),
                        })
        elif gid in ("boom_bap", "lofi_hiphop"):
            # Warm Rhodes chords with gentle rolled attack and occasional late-bar turnaround hit.
            for k, p in enumerate(pitches):
                delay = k * 14
                notes.append({
                    "pitch": p,
                    "start_tick": start + delay,
                    "length_ticks": max(120, int((dur - delay) * 0.90)),
                    "velocity": base_vel + rng.randint(-7, 5),
                })
            if sec["energy"] >= 0.68 and dur >= beat_ticks * 3 and rng.random() < 0.50:
                t_hit = start + int(beat_ticks * 2.5)
                if t_hit < start + dur:
                    for p in pitches[-3:]:
                        notes.append({
                            "pitch": p,
                            "start_tick": t_hit,
                            "length_ticks": max(90, int(beat_ticks * 0.8)),
                            "velocity": max(40, base_vel - 14 + rng.randint(-4, 4)),
                        })
        else:
            # Pop / DnB / Trap / Experimental rhythmic chord voicing.
            step = beat_ticks if sec["energy"] >= 0.80 else beat_ticks * 2
            pos = 0
            while pos < dur:
                seg = min(step, dur - pos)
                for k, p in enumerate(pitches):
                    delay = k * 8 if role == "piano" else 0
                    if pos + delay < dur:
                        notes.append({
                            "pitch": p,
                            "start_tick": start + pos + delay,
                            "length_ticks": max(60, int((seg - delay) * 0.88)),
                            "velocity": base_vel + (6 if pos == 0 else -6) + rng.randint(-5, 5),
                        })
                pos += step

    notes = groove.apply_groove(notes, eff_groove, amount=0.75, ppq=PPQ, seed=sec_seed)
    notes = _apply_energy_velocity(notes, sec["energy"], mood)
    return _clamp_notes(notes, sec_len, low_pitch=36, high_pitch=96)


def _generate_divisi_or_pad_clip(
    pack: dict[str, Any],
    track_def: dict[str, Any],
    sec: dict[str, Any],
    chords: list[dict[str, Any]],
    eff_groove: str,
    bar_ticks: int,
    beat_ticks: int,
    sec_seed: int,
    mood: dict[str, Any],
) -> list[dict[str, Any]]:
    """Generate strings divisi, brass section / stabs, or sustained pads."""
    sec_len = sec["bars"] * bar_ticks
    role = track_def["role"]
    gid = pack["id"]
    rng = random.Random(_derive_seed(sec_seed, "divisi", track_def["id"], sec["index"]))
    notes: list[dict[str, Any]] = []
    base_vel = int(round(60 + 30 * sec["energy"]))

    # Punchy horn stabs for funk/soul & boom-bap.
    if role == "brass" and gid in ("funk_soul", "boom_bap"):
        step = max(120, beat_ticks // 2)
        for idx, ch in enumerate(chords):
            start = ch["start_tick"]
            dur = ch["length_ticks"]
            top_pitches = ch["pitches"][-3:] if len(ch["pitches"]) >= 3 else list(ch["pitches"])
            stab_beats = (0, 3, 6) if (idx + sec_seed) % 2 == 0 else (2, 5, 7)
            for s in stab_beats:
                t = start + s * step
                if t < start + dur and rng.random() < (0.55 + 0.35 * sec["energy"]):
                    for p in top_pitches:
                        notes.append({
                            "pitch": p,
                            "start_tick": t,
                            "length_ticks": max(60, int(step * 0.65)),
                            "velocity": min(118, base_vel + 10 + rng.randint(-6, 6)),
                        })
        notes = groove.apply_groove(notes, eff_groove, amount=0.75, ppq=PPQ, seed=sec_seed)
        return _clamp_notes(notes, sec_len, low_pitch=45, high_pitch=92)

    # Sustained orchestral / cinematic / ambient divisi layers.
    for idx, ch in enumerate(chords):
        start = ch["start_tick"]
        dur = ch["length_ticks"]
        pitches = sorted(ch["pitches"])
        if not pitches:
            continue
        if role == "strings" and len(pitches) >= 3:
            # Inner divisi voices (viola / mid strings) avoiding bass mud.
            chosen = pitches[1:-1] if len(pitches) >= 4 else pitches[1:]
        elif role == "brass":
            # Warm horn voicings on root + 5th/3rd in mid-low register.
            chosen = [p - 12 if p > 72 else p for p in pitches[:3]]
            if sec["section_type"] in ("intro", "verse") and idx % 2 == 1:
                continue  # Brass breathes on alternate bars outside climaxes.
        else:
            # Pad: full smooth voice-led chord.
            chosen = pitches

        for p in sorted(set(chosen)):
            # Slight legato overlap feel within the bar without overflowing clip.
            notes.append({
                "pitch": p,
                "start_tick": start,
                "length_ticks": max(120, int(dur * 0.96)),
                "velocity": base_vel + rng.randint(-5, 5),
            })

    notes = _apply_energy_velocity(notes, sec["energy"], mood)
    return _clamp_notes(notes, sec_len, low_pitch=36, high_pitch=96)


def _generate_arp_clip(
    pack: dict[str, Any],
    track_def: dict[str, Any],
    sec: dict[str, Any],
    chords: list[dict[str, Any]],
    eff_groove: str,
    bar_ticks: int,
    beat_ticks: int,
    sec_seed: int,
    mood: dict[str, Any],
) -> list[dict[str, Any]]:
    sec_len = sec["bars"] * bar_ticks
    base_pat = track_def.get("arp_pattern") or "up"
    base_idx = _ARP_CYCLE.index(base_pat) if base_pat in _ARP_CYCLE else 0
    # Shift arpeggio contour across sections and seeds so sections evolve!
    pat = _ARP_CYCLE[(base_idx + sec["index"] + (sec_seed % 3)) % len(_ARP_CYCLE)]
    if pack["id"] == "cinematic":
        # Spiccato string ostinato keeps tight 8th/16th propulsion.
        rate = max(120, beat_ticks // (4 if sec["energy"] >= 0.80 else 2))
        octaves = 1
        gate = 0.58
    elif pack["id"] == "orchestral":
        # Harp flowing arpeggios.
        rate = max(120, beat_ticks // (3 if bar_ticks % 3 == 0 else 2))
        octaves = 2 if sec["energy"] >= 0.70 else 1
        gate = 0.92
    else:
        rate = max(120, beat_ticks // (4 if sec["energy"] >= 0.72 else 2))
        octaves = 2 if sec["section_type"] in ("drop", "climax", "chorus") else 1
        gate = 0.78
    vel = int(round(68 + 26 * sec["energy"]))
    notes = groove.arpeggiate(
        chords,
        pattern=pat,
        rate_ticks=rate,
        octaves=octaves,
        gate=gate,
        velocity=vel,
        seed=sec_seed,
    )
    notes = groove.apply_groove(notes, eff_groove, amount=0.65, ppq=PPQ, seed=sec_seed)
    notes = _apply_energy_velocity(notes, sec["energy"], mood)
    return _clamp_notes(notes, sec_len, low_pitch=36, high_pitch=100)


def _generate_lead_clip(
    pack: dict[str, Any],
    track_def: dict[str, Any],
    sec: dict[str, Any],
    chords: list[dict[str, Any]],
    root: str,
    scale: str,
    eff_groove: str,
    bar_ticks: int,
    sec_seed: int,
    mood: dict[str, Any],
) -> list[dict[str, Any]]:
    sec_len = sec["bars"] * bar_ticks
    sec_type = sec["section_type"]
    role = track_def["role"]
    variations = _SECTION_VARIATIONS.get(sec_type, ("antecedent_consequent", "sequence", "original"))
    variation = variations[(sec["index"] + sec_seed) % len(variations)]

    base_density = 0.42 if mood["minimal"] else 0.56
    if sec_type in ("solo", "climax", "chorus", "drop"):
        density = min(0.84, base_density + 0.16)
    elif sec_type in ("intro", "outro", "breakdown"):
        density = max(0.24, base_density - 0.18)
    else:
        density = base_density
    if pack["id"] == "ambient":
        density = min(0.32, density)
    if role == "woodwinds":
        density = max(0.25, density - 0.14)

    octave = int(track_def.get("octave") or 5)
    if sec_type in ("climax", "solo") and octave < 5:
        octave += 1
    motif_bars = max(1, math.ceil(sec_len / float(4 * PPQ)))

    notes = groove.generate_motif(
        chords,
        root=root,
        scale=scale,
        bars=motif_bars,
        ppq=PPQ,
        seed=sec_seed,
        density=density,
        octave=octave,
        style=pack["melody_style"],
        variation=variation,
    )
    # Woodwinds converse in alternating answer phrases so flute & violin breathe.
    if role == "woodwinds" and sec["bars"] >= 4:
        notes = [n for n in notes if (n["start_tick"] // bar_ticks) % 2 == 1]

    notes = groove.apply_groove(notes, eff_groove, amount=0.70, ppq=PPQ, seed=sec_seed)
    notes = _apply_energy_velocity(notes, sec["energy"], mood)
    return _clamp_notes(notes, sec_len, low_pitch=48, high_pitch=103)


def _generate_timpani_clip(
    chords: list[dict[str, Any]],
    root: str,
    sec: dict[str, Any],
    bar_ticks: int,
    beat_ticks: int,
    sec_seed: int,
) -> list[dict[str, Any]]:
    """Orchestral pitched timpani (tonic/dominant accents & cadence rolls, NEVER 4x4 kick)."""
    sec_len = sec["bars"] * bar_ticks
    root_pc = theory.ROOT_TO_PC[root]
    tonic = 36 + root_pc
    dominant = 36 + ((root_pc + 7) % 12)
    if dominant > 50:
        dominant -= 12
    rng = random.Random(_derive_seed(sec_seed, "timpani", sec["index"]))
    notes: list[dict[str, Any]] = []
    for idx, ch in enumerate(chords):
        start = ch["start_tick"]
        dur = ch["length_ticks"]
        pitch = tonic if (idx % 2 == 0 or ch["root_pc"] == root_pc) else dominant
        # Downbeat orchestral accent.
        if idx == 0 or sec["energy"] >= 0.72 or rng.random() < 0.55:
            notes.append({
                "pitch": pitch,
                "start_tick": start,
                "length_ticks": max(120, beat_ticks),
                "velocity": max(58, min(118, int(round(76 + 34 * sec["energy"])))),
            })
        # Crescendo roll leading into the next phrase on the final bar of high-energy sections.
        if idx == len(chords) - 1 and sec["energy"] >= 0.65:
            step = max(60, beat_ticks // 4)
            roll_start = max(start + beat_ticks, start + dur - beat_ticks * 2)
            pos = roll_start
            k = 0
            while pos < start + dur:
                frac = (pos - roll_start) / float(max(1, start + dur - roll_start))
                notes.append({
                    "pitch": dominant if k % 2 == 0 else tonic,
                    "start_tick": pos,
                    "length_ticks": max(45, step - 10),
                    "velocity": max(42, min(114, int(round(48 + 60 * frac)))),
                })
                pos += step
                k += 1
    return _clamp_notes(notes, sec_len, low_pitch=36, high_pitch=55)


def _clip_cc_events(
    track_def: dict[str, Any],
    sec: dict[str, Any],
    chords: list[dict[str, Any]],
    sec_len: int,
) -> list[dict[str, Any]]:
    role = track_def["role"]
    if role == "drums" or sec_len < 240:
        return []
    sec_type = sec["section_type"]
    energy = sec["energy"]
    events: list[dict[str, Any]] = []

    if role in ("strings", "pad", "brass", "lead", "woodwinds", "synth", "guitar", "piano", "chord", "arp"):
        if sec_type in ("intro", "pre_chorus"):
            curve = "swell"
            lo, hi = max(48, int(58 + 20 * energy)), min(122, int(88 + 30 * energy))
        elif sec_type in ("outro", "breakdown"):
            curve = "fade"
            lo, hi = min(112, int(74 + 26 * energy)), max(44, int(50 + 18 * energy))
        else:
            curve = "arch"
            lo, hi = max(56, int(68 + 20 * energy)), min(125, int(92 + 30 * energy))
        events.extend(groove.cc_expression_ramp(0, sec_len - 1, cc=11, start_val=lo, end_val=hi, steps=12, curve=curve))

    if role in ("strings", "pad", "brass", "lead", "woodwinds"):
        mod_hi = min(96, int(36 + 44 * energy))
        events.extend(groove.cc_expression_ramp(0, sec_len - 1, cc=1, start_val=12, end_val=mod_hi, steps=8, curve="arch"))

    if role in ("piano", "arp") and track_def.get("voice") in ("piano", "arp"):
        # Clean sustain pedal re-pedaling at chord boundaries.
        for ch in chords:
            st = ch["start_tick"]
            end = min(sec_len - 1, st + ch["length_ticks"] - 24)
            if end > st:
                events.append({"tick": st, "cc": 64, "value": 127})
                events.append({"tick": end, "cc": 64, "value": 0})

    events.sort(key=lambda e: (e["tick"], e["cc"]))
    return events


def plan_composition(
    genre_id: str,
    *,
    root: str | None = None,
    scale: str | None = None,
    bpm: int | None = None,
    bars: int = 32,
    meter: tuple[int, int] | str | None = None,
    prompt: str = "",
    seed: int = 0,
    max_foreground_melodies: int | None = None,
) -> dict[str, Any]:
    """Plan a complete, deterministic, multi-section MIDI composition for any of the 19 genres."""
    try:
        pack = genres.get_genre(genre_id)
    except KeyError as exc:
        raise ComposerError("composer.unknown_genre", str(exc)) from None

    if not isinstance(prompt, str) or len(prompt) > 1000:
        raise ComposerError("composer.bad_field", "prompt must be a string up to 1000 characters")
    if type(bars) is not int or not (4 <= bars <= 256):
        raise ComposerError("composer.bad_field", "bars must be an integer in 4..256")
    if type(seed) is not int or not (0 <= seed <= 2**32 - 1):
        raise ComposerError("composer.bad_field", "seed must be an integer in 0..4294967295")
    if max_foreground_melodies is not None and (
        type(max_foreground_melodies) is not int or not (1 <= max_foreground_melodies <= 3)
    ):
        raise ComposerError("composer.bad_field", "max_foreground_melodies must be an integer in 1..3")

    eff_meter = _parse_meter(meter, prompt, tuple(pack["default_meter"]))
    num, den = eff_meter
    beat_ticks = (4 * PPQ) // den
    bar_ticks = num * beat_ticks
    quarter_beats_per_bar = 4.0 * num / float(den)

    mood = _prompt_mood(prompt, pack)
    eff_bpm = _resolve_bpm(bpm, prompt, pack, mood)

    eff_root = pack["default_root"] if root is None else str(root).strip()
    if eff_root not in theory.ROOT_TO_PC:
        raise ComposerError("composer.bad_field", f"Unknown root {eff_root!r}")

    eff_scale = pack["default_scale"] if scale is None else str(scale).strip().lower()
    if eff_scale not in harmony.SCALES:
        raise ComposerError("composer.bad_field", f"Unknown scale {eff_scale!r}")

    # Validate timeline with TimeMap.
    tempo_map = [{"tick": 0, "bpm": eff_bpm, "curve": "step"}]
    meter_map = [{"tick": 0, "numerator": num, "denominator": den}]
    tm = TimeMap(bpm=eff_bpm, tempo_map=tempo_map, meter_map=meter_map)
    total_ticks = bars * bar_ticks
    duration_s = round(tm.tick_to_seconds(total_ticks), 3)

    eff_groove = _effective_groove(pack, eff_meter)
    sections = _allocate_sections(pack["form"], bars)

    # Determine voice budget for foreground melodic tracks when constrained.
    fg_roles = frozenset({"lead", "synth", "arp", "chord", "piano", "guitar", "strings", "brass", "woodwinds", "pad"})
    default_fg_cap = 1 if mood["minimal"] else (3 if pack["family"] in ("acoustic", "cinematic", "band") else 2)
    fg_limit = max_foreground_melodies if max_foreground_melodies is not None else default_fg_cap

    # Assign channels cleanly (channel 9 for GM drums, unique channels 0..8, 10..15 for melodic).
    melodic_channels = [c for c in range(16) if c != 9]
    mel_ch_idx = 0
    tracks: list[dict[str, Any]] = []
    ensemble_by_id: dict[str, dict[str, Any]] = {}
    for order, tdef in enumerate(pack["ensemble"]):
        tid = f"t-comp-{tdef['id']}"
        is_drum = tdef["role"] == "drums" or tdef.get("channel") == 9
        chan = 9 if is_drum else melodic_channels[mel_ch_idx % len(melodic_channels)]
        if not is_drum:
            mel_ch_idx += 1
        tr: dict[str, Any] = {
            "id": tid,
            "name": tdef["name"],
            "kind": "midi",
            "role": tdef["role"],
            "voice": tdef["voice"],
            "channel": chan,
            "color": tdef["color"],
            "order": order,
            "gain": tdef["gain"],
            "pan": tdef["pan"],
            "mute": False,
            "solo": False,
            "instrument": deepcopy(tdef["instrument"]),
            "fx_chain": fx.normalize(deepcopy(tdef["fx_chain"])),
        }
        if "program" in tdef:
            tr["program"] = int(tdef["program"])
        tracks.append(tr)
        ensemble_by_id[tid] = tdef

    # Add Master Bus track with the genre's mastering profile.
    master_track = {
        "id": master.MASTER_ID,
        "name": "Master",
        "kind": "master",
        "role": "master",
        "gain": 1.0,
        "pan": 0.0,
        "mute": False,
        "solo": False,
        "master_profile": pack["master_profile"],
        "fx_chain": master.profile_chain(pack["master_profile"], master.DEFAULT_CEILING_DBTP),
    }
    tracks.append(master_track)

    clips: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    markers: list[dict[str, Any]] = []
    chord_markers: list[dict[str, Any]] = []
    sec_energy_points: list[tuple[int, float]] = []

    for sec in sections:
        sec_idx = sec["index"]
        sec_start = sec["start_bar"] * bar_ticks
        sec_len = sec["bars"] * bar_ticks
        sec["start_tick"] = sec_start
        sec["length_ticks"] = sec_len
        sec_energy_points.append((sec_start, sec["energy"]))

        markers.append({
            "id": f"mark-sec-{sec_idx}",
            "tick": sec_start,
            "name": sec["name"],
            "kind": "section",
        })

        numerals = _section_numerals(pack, eff_root, eff_scale, sec["section_type"], sec["bars"], sec_idx, seed)
        sec_voicing = _effective_voicing(pack, sec["section_type"], sec_idx, seed)
        voiced = harmony.voice_progression(
            eff_root,
            eff_scale,
            numerals,
            voicing=sec_voicing,
            octave=4 if sec["section_type"] not in ("climax", "chorus") else 4,
            beats_per_chord=quarter_beats_per_bar,
            ppq=PPQ,
            velocity=int(round(72 + 24 * sec["energy"])),
            start_tick=0,
        )
        sec_chords = voiced["chords"]
        sec["progression"] = [c["numeral"] for c in sec_chords]
        sec["chord_symbols"] = [c["symbol"] for c in sec_chords]
        sec["voicing"] = sec_voicing

        for c_idx, ch in enumerate(sec_chords):
            abs_tick = sec_start + ch["start_tick"]
            if abs_tick < sec_start + sec_len:
                chord_markers.append({
                    "id": f"mark-ch-{sec_idx}-{c_idx}",
                    "tick": abs_tick,
                    "name": ch["symbol"],
                    "kind": "chord",
                })

        active_roles = set(sec["active_roles"])
        # Respect explicit max_foreground_melodies only when explicitly requested or minimal mode.
        active_tracks = [tr for tr in tracks if tr["kind"] == "midi" and tr["role"] in active_roles]
        if max_foreground_melodies is not None or mood["minimal"]:
            kept: list[dict[str, Any]] = []
            fg_seen = 0
            for tr in active_tracks:
                if tr["role"] in fg_roles:
                    if fg_seen >= fg_limit:
                        continue
                    fg_seen += 1
                kept.append(tr)
            active_tracks = kept

        for tr in active_tracks:
            tdef = ensemble_by_id[tr["id"]]
            role = tr["role"]
            t_seed = _derive_seed(seed, pack["id"], sec_idx, tdef["id"])
            clip_id = f"clip-comp-{tdef['id']}-s{sec_idx}"

            if role == "drums":
                clip_notes = _generate_drum_clip(pack, sec, eff_meter, bar_ticks, beat_ticks, t_seed, mood)
            elif role in ("bass", "sub"):
                clip_notes = _generate_bass_clip(
                    pack, tdef, sec, sec_chords, eff_root, eff_scale, eff_groove, bar_ticks, beat_ticks, t_seed, mood
                )
            elif role == "guitar":
                clip_notes = _generate_guitar_clip(
                    pack, tdef, sec, sec_chords, eff_groove, bar_ticks, beat_ticks, t_seed, mood
                )
            elif role in ("piano", "chord"):
                clip_notes = _generate_comping_clip(
                    pack, tdef, sec, sec_chords, eff_groove, bar_ticks, beat_ticks, t_seed, mood
                )
            elif role in ("strings", "brass", "pad"):
                clip_notes = _generate_divisi_or_pad_clip(
                    pack, tdef, sec, sec_chords, eff_groove, bar_ticks, beat_ticks, t_seed, mood
                )
            elif role == "arp":
                clip_notes = _generate_arp_clip(
                    pack, tdef, sec, sec_chords, eff_groove, bar_ticks, beat_ticks, t_seed, mood
                )
            elif role == "perc":
                clip_notes = _generate_timpani_clip(sec_chords, eff_root, sec, bar_ticks, beat_ticks, t_seed)
            else:
                clip_notes = _generate_lead_clip(
                    pack, tdef, sec, sec_chords, eff_root, eff_scale, eff_groove, bar_ticks, t_seed, mood
                )

            if not clip_notes:
                continue

            cc_events = _clip_cc_events(tdef, sec, sec_chords, sec_len)
            clip_rec: dict[str, Any] = {
                "id": clip_id,
                "track_id": tr["id"],
                "kind": "midi",
                "name": f"{tr['name']} · {sec['name']}",
                "start_tick": sec_start,
                "length_ticks": sec_len,
                "loop_enabled": False,
                "gain_db": round(-2.5 + 3.0 * sec["energy"], 2),
                "section": sec_idx,
                "section_name": sec["name"],
            }
            if cc_events:
                clip_rec["cc_events"] = cc_events
            clips.append(clip_rec)

            for n_idx, note in enumerate(clip_notes):
                notes.append({
                    "id": f"n-{clip_id}-{n_idx}",
                    "clip_id": clip_id,
                    **note,
                })

    # Build macro section automation lanes (always validated & audition-safe, Q untouched <= 1.8).
    sec_energy_points.append((total_ticks, max(0.25, sections[-1]["energy"] * 0.75)))
    automation_lanes: list[dict[str, Any]] = []
    for tr in tracks:
        if tr["kind"] != "midi":
            continue
        role = tr["role"]
        if role in ("pad", "strings", "synth", "arp", "chord"):
            lp_base = 1600.0 if mood["dark"] else 2800.0
            lp_span = 5200.0 if mood["dark"] else 11000.0
            lp_pts = [
                {
                    "tick": tick,
                    "value": round(max(400.0, min(18000.0, lp_base + lp_span * energy)), 1),
                    "curve": "linear",
                }
                for tick, energy in sec_energy_points
            ]
            automation_lanes.append(automation.normalize_lane({
                "track_id": tr["id"],
                "param": "lowpass_hz",
                "generated": True,
                "points": lp_pts,
            }))
        if role in ("lead", "brass", "guitar", "piano", "strings", "pad"):
            gain_pts = [
                {
                    "tick": tick,
                    "value": round(max(-8.0, min(2.0, -4.5 + 5.5 * energy)), 2),
                    "curve": "linear",
                }
                for tick, energy in sec_energy_points
            ]
            automation_lanes.append(automation.normalize_lane({
                "track_id": tr["id"],
                "param": "gain_db",
                "generated": True,
                "points": gain_pts,
            }))

    musical_brief = {
        "genre": pack["id"],
        "style": pack["id"],
        "family": pack["family"],
        "bpm": eff_bpm,
        "root": eff_root,
        "scale": eff_scale,
        "meter": [num, den],
        "bars": bars,
        "density": mood["density"],
        "darkness": mood["darkness"],
        "drive": mood["drive"],
        "harmonic_mode": "pedal" if mood["minimal"] else "progressive",
        "max_foreground_melodies": fg_limit,
        "kick_entry_bar": 1,
        "avoid": list(pack["avoid_rules"]),
    }

    provenance = {
        "generator": "rocko_midi_composer",
        "genre": pack["id"],
        "brief": prompt,
        "seed": seed,
        "meter": [num, den],
        "master_profile": pack["master_profile"],
        "target_lufs": pack["target_lufs"],
        "voice_budget": fg_limit,
        "note_count": len(notes),
        "decisions": [
            f"{pack['name']} ({pack['family']})",
            f"{eff_root} {eff_scale} in {num}/{den} at {eff_bpm} BPM",
            f"{len(sections)} distinct sections with per-section MIDI clips",
            f"Master profile: {pack['master_profile']} (target {pack['target_lufs']} LUFS)",
        ],
        "revisions": [],
    }

    meta = [
        {"id": "timeline", "tempo_map": tempo_map, "meter_map": meter_map},
        {
            "id": "producer",
            "style": pack["id"],
            "genre": pack["id"],
            "engine": "midi_composer",
            "meter": [num, den],
            "seed": seed,
            "musical_brief": musical_brief,
            "provenance": provenance,
        },
    ]

    summary = (
        f"Compose {pack['name']} ({num}/{den}, {eff_bpm} BPM, {eff_root} {eff_scale}) "
        f"across {bars} bars / {len(sections)} sections: {len(tracks) - 1} MIDI tracks + Master Bus "
        f"({pack['master_profile']}), {len(clips)} per-section clips, {len(notes)} notes."
    )

    return {
        "genre": pack["id"],
        "style": pack["id"],
        "name": pack["name"],
        "family": pack["family"],
        "engine": "midi_composer",
        "bpm": eff_bpm,
        "root": eff_root,
        "scale": eff_scale,
        "meter": (num, den),
        "bars": bars,
        "bar_ticks": bar_ticks,
        "total_ticks": total_ticks,
        "duration_s": duration_s,
        "seed": seed,
        "master_profile": pack["master_profile"],
        "target_lufs": pack["target_lufs"],
        "meta": meta,
        "sections": sections,
        "tracks": tracks,
        "clips": clips,
        "notes": notes,
        "markers": markers,
        "chords": chord_markers,
        "automation": automation_lanes,
        "musical_brief": musical_brief,
        "provenance": provenance,
        "summary": summary,
    }


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def _read_existing_timeline(con: sqlite3.Connection, pid: str) -> dict[str, Any] | None:
    row = con.execute(
        "SELECT record_json FROM daw_records WHERE project_id=? AND section='meta' AND id='timeline'",
        (pid,),
    ).fetchone()
    if row is None:
        return None
    try:
        doc = json.loads(row[0])
        return doc if isinstance(doc, dict) else None
    except ValueError:
        return None


def commit_composition(app_dir: Path, con: sqlite3.Connection, project: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """Atomically commit a multi-section MIDI composition into SQLite (revision-checked & idempotent)."""
    import db
    import main

    pid = str(args.get("project_id") or (project or {}).get("id") or "").strip()
    if not pid:
        raise ComposerError("daw.bad_field", "project_id is required")

    action_args = {"project_id": pid, **args}
    tool_name = str(action_args.pop("_tool_name", None) or "producer_session")
    with db.read_tx(con):
        _, _, replay = main._check_action(con, action_args, tool_name)
        if replay is not None:
            return replay
        existing_tl_pre = _read_existing_timeline(con, pid)

    prompt = str(args.get("prompt") or "")
    explicit_genre = resolve_explicit_genre(args)
    if explicit_genre is None:
        unsupported = check_unsupported_genre(prompt)
        if unsupported is not None:
            raise ComposerError("composer.unsupported_style", unsupported_genre_message(unsupported))
    genre_id = explicit_genre or genres.match_genre_from_prompt(prompt) or "dark_minimal_techno"
    if not isinstance(genre_id, str) or genre_id.strip().lower() not in genres.GENRE_PACKS:
        raise ComposerError("composer.unknown_genre", f"Unknown genre {genre_id!r}")
    genre_id = genre_id.strip().lower()

    seed = args.get("seed", args.get("base_seed"))
    if seed is None:
        seed = int.from_bytes(hashlib.sha256(f"{genre_id}:{prompt}".encode("utf-8")).digest()[:4], "big")
    if type(seed) is not int or not (0 <= seed <= 2**32 - 1):
        raise ComposerError("composer.bad_field", "seed must be an integer in 0..4294967295")

    bars = args.get("bars", 32)
    explicit_bpm = args.get("bpm") is not None
    explicit_meter = args.get("meter") is not None
    bpm = args.get("bpm")
    if bpm is None:
        ex_tmap = (existing_tl_pre or {}).get("tempo_map")
        if isinstance(ex_tmap, list) and ex_tmap and isinstance(ex_tmap[0], dict) and ex_tmap[0].get("bpm") is not None:
            try:
                bpm = max(20, min(320, int(round(float(ex_tmap[0]["bpm"])))))
            except (TypeError, ValueError):
                bpm = None
        if bpm is None and project and project.get("clips"):
            bpm = int(project["bpm"])

    meter_arg = args.get("meter")
    if meter_arg is None and genres.infer_meter_from_prompt(prompt) is None:
        ex_mmap = (existing_tl_pre or {}).get("meter_map")
        if isinstance(ex_mmap, list) and ex_mmap and isinstance(ex_mmap[0], dict):
            num0 = ex_mmap[0].get("numerator")
            den0 = ex_mmap[0].get("denominator")
            if type(num0) is int and type(den0) is int:
                meter_arg = (num0, den0)

    comp = plan_composition(
        genre_id,
        root=args.get("root"),
        scale=args.get("scale"),
        bpm=bpm,
        bars=bars,
        meter=meter_arg,
        prompt=prompt,
        seed=seed,
        max_foreground_melodies=args.get("max_foreground_melodies"),
    )

    def apply(con_tx: sqlite3.Connection, _a: dict[str, Any]) -> dict[str, Any]:
        existing_tracks = main._tracks_by_id(con_tx, pid)
        existing_tl = _read_existing_timeline(con_tx, pid)
        base_order = len(existing_tracks)

        track_id_map: dict[str, str] = {}
        created_midi_tracks = 0
        for tr in comp["tracks"]:
            if tr["id"] == master.MASTER_ID:
                existing_master = existing_tracks.get(master.MASTER_ID)
                if existing_master and existing_master.get("fx_chain"):
                    # Preserve user's existing t-master FX rack intact!
                    track_id_map[tr["id"]] = master.MASTER_ID
                    continue
                if existing_master:
                    rec = dict(existing_master, fx_chain=tr["fx_chain"], master_profile=tr["master_profile"])
                else:
                    rec = dict(tr)
                main._validate_track_record(rec)
                main._put_record(con_tx, pid, "tracks", rec)
                track_id_map[tr["id"]] = master.MASTER_ID
                continue

            live_tid = _new_id("t")
            track_id_map[tr["id"]] = live_tid
            rec = dict(tr, id=live_tid, order=base_order + created_midi_tracks, provenance=comp["provenance"])
            main._validate_track_record(rec)
            main._put_record(con_tx, pid, "tracks", rec)
            created_midi_tracks += 1

        clip_id_map: dict[str, str] = {}
        for clip in comp["clips"]:
            live_cid = _new_id("clip")
            clip_id_map[clip["id"]] = live_cid
            rec = {
                k: v for k, v in clip.items()
                if k not in ("section", "section_name")
            }
            rec["id"] = live_cid
            rec["track_id"] = track_id_map[clip["track_id"]]
            valid_clip = automation.validate_clip_record(rec)
            main._put_record(con_tx, pid, "clips", valid_clip)

        notes_created = 0
        for note in comp["notes"]:
            live_nid = _new_id("n")
            rec = {
                "id": live_nid,
                "clip_id": clip_id_map[note["clip_id"]],
                "pitch": int(note["pitch"]),
                "start_tick": int(note["start_tick"]),
                "length_ticks": int(note["length_ticks"]),
                "velocity": int(note["velocity"]),
            }
            con_tx.execute(
                "INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                (pid, "notes", live_nid, json.dumps(rec, separators=(",", ":"))),
            )
            notes_created += 1

        markers_created = 0
        for marker in comp["markers"] + comp["chords"]:
            live_mid = _new_id("mark")
            valid_m = automation.validate_marker_record(marker, marker_id=live_mid)
            main._put_record(con_tx, pid, "markers", valid_m)
            markers_created += 1

        lanes_created = 0
        for lane in comp["automation"]:
            live_tid = track_id_map[lane["track_id"]]
            valid_lane = automation.normalize_lane({
                "track_id": live_tid,
                "param": lane["param"],
                "generated": True,
                "points": lane["points"],
            })
            main._put_record(con_tx, pid, "automation", valid_lane)
            lanes_created += 1

        preserved_user_tempo = False
        for meta_rec in comp["meta"]:
            if meta_rec.get("id") == "timeline" and existing_tl is not None:
                merged_tl = deepcopy(existing_tl)
                ex_tempo = merged_tl.get("tempo_map")
                ex_meter = merged_tl.get("meter_map")
                has_user_tempo = isinstance(ex_tempo, list) and len(ex_tempo) > 0
                has_multi_tempo = isinstance(ex_tempo, list) and len(ex_tempo) > 1
                has_user_meter = isinstance(ex_meter, list) and len(ex_meter) > 0
                has_multi_meter = isinstance(ex_meter, list) and len(ex_meter) > 1

                if explicit_bpm:
                    if has_multi_tempo:
                        updated_tempo = deepcopy(ex_tempo)
                        if isinstance(updated_tempo[0], dict) and int(updated_tempo[0].get("tick", 0)) == 0:
                            updated_tempo[0]["bpm"] = int(comp["bpm"])
                        else:
                            updated_tempo.insert(0, {"tick": 0, "bpm": int(comp["bpm"]), "curve": "step"})
                        merged_tl["tempo_map"] = updated_tempo
                    else:
                        merged_tl["tempo_map"] = deepcopy(meta_rec["tempo_map"])
                elif has_user_tempo:
                    preserved_user_tempo = True
                else:
                    merged_tl["tempo_map"] = deepcopy(meta_rec["tempo_map"])

                if explicit_meter:
                    if has_multi_meter:
                        updated_meter = deepcopy(ex_meter)
                        if isinstance(updated_meter[0], dict) and int(updated_meter[0].get("tick", 0)) == 0:
                            updated_meter[0]["numerator"] = int(comp["meter"][0])
                            updated_meter[0]["denominator"] = int(comp["meter"][1])
                        else:
                            updated_meter.insert(
                                0,
                                {"tick": 0, "numerator": int(comp["meter"][0]), "denominator": int(comp["meter"][1])},
                            )
                        merged_tl["meter_map"] = updated_meter
                    else:
                        merged_tl["meter_map"] = deepcopy(meta_rec["meter_map"])
                elif not has_user_meter:
                    merged_tl["meter_map"] = deepcopy(meta_rec["meter_map"])

                main._put_record(con_tx, pid, "meta", merged_tl)
            else:
                main._put_record(con_tx, pid, "meta", meta_rec)

        if explicit_bpm or not preserved_user_tempo:
            con_tx.execute("UPDATE daw_projects SET bpm=? WHERE id=?", (int(comp["bpm"]), pid))
        main._validate_integrity(con_tx, pid)

        return {
            "style": comp["genre"],
            "genre": comp["genre"],
            "engine": "midi_composer",
            "bpm": comp["bpm"],
            "root": comp["root"],
            "scale": comp["scale"],
            "meter": list(comp["meter"]),
            "bars": comp["bars"],
            "seed": comp["seed"],
            "master_profile": comp["master_profile"],
            "buses_created": 0,
            "aux_returns_created": 0,
            "tracks_created": created_midi_tracks,
            "clips_created": len(clip_id_map),
            "notes_created": notes_created,
            "markers_created": markers_created,
            "automation_lanes_created": lanes_created,
            "sections": [
                {
                    "name": s["name"],
                    "section_type": s["section_type"],
                    "start_bar": s["start_bar"],
                    "bars": s["bars"],
                }
                for s in comp["sections"]
            ],
            "summary": comp["summary"],
            "musical_brief": comp["musical_brief"],
            "provenance": comp["provenance"],
        }

    return main._project_action(con, action_args, tool_name, apply)
