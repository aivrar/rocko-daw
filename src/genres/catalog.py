"""19 declarative universal Genre Packs for Rocko DAW (Wave 3 / v1.8.0)."""
from __future__ import annotations

from copy import deepcopy
import re
from typing import Any

if __package__:
    import fx
else:
    import fx


def _eq(*bands: tuple[str, float, float, float, str]) -> dict[str, Any]:
    return {
        "type": "eq_pro",
        "params": {
            "bands": [
                {"type": t, "freq": f, "gain": g, "q": q, "mode": m}
                for t, f, g, q, m in bands
            ]
        },
    }


def _fx(kind: str, **params: Any) -> dict[str, Any]:
    return {"type": kind, "params": params}


def _va(patch_id: str, **params: Any) -> dict[str, Any]:
    inst: dict[str, Any] = {"engine": "native_va", "patch_id": patch_id}
    if params:
        inst["params"] = params
    return inst


def _gm(program: int, **params: Any) -> dict[str, Any]:
    p = {"program": int(program), **params}
    return {"engine": "fluidsynth", "params": p}


def _track(
    tid: str,
    role: str,
    name: str,
    color: str,
    gain: float,
    pan: float,
    instrument: dict[str, Any],
    voice: str,
    fx_chain: list[dict[str, Any]],
    *,
    channel: int | None = None,
    program: int | None = None,
    octave: int | None = None,
    arp_pattern: str | None = None,
    strum_pattern: str | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "id": tid,
        "role": role,
        "name": name,
        "color": color,
        "gain": float(gain),
        "pan": float(pan),
        "instrument": instrument,
        "voice": voice,
        "fx_chain": fx.normalize(fx_chain),
    }
    if channel is not None:
        rec["channel"] = int(channel)
    if program is not None:
        rec["program"] = int(program)
    elif instrument.get("engine") == "fluidsynth" and "program" in (instrument.get("params") or {}):
        rec["program"] = int(instrument["params"]["program"])
    if octave is not None:
        rec["octave"] = int(octave)
    if arp_pattern is not None:
        rec["arp_pattern"] = arp_pattern
    if strum_pattern is not None:
        rec["strum_pattern"] = strum_pattern
    return rec


def _pack(
    genre_id: str,
    name: str,
    family: str,
    keywords: tuple[str, ...],
    bpm_range: tuple[int, int],
    default_bpm: int,
    default_meter: tuple[int, int],
    default_root: str,
    default_scale: str,
    voicing_style: str,
    groove_style: str,
    drum_style: str,
    bass_style: str,
    melody_style: str,
    progressions: dict[str, tuple[str, ...]],
    form: tuple[tuple[str, str, int, float, tuple[str, ...]], ...],
    ensemble: tuple[dict[str, Any], ...],
    master_profile: str,
    target_lufs: float,
    avoid_rules: tuple[str, ...],
) -> dict[str, Any]:
    return {
        "id": genre_id,
        "name": name,
        "family": family,
        "keywords": list(keywords),
        "bpm_range": list(bpm_range),
        "default_bpm": int(default_bpm),
        "default_meter": tuple(default_meter),
        "default_root": default_root,
        "default_scale": default_scale,
        "voicing_style": voicing_style,
        "groove_style": groove_style,
        "drum_style": drum_style,
        "bass_style": bass_style,
        "melody_style": melody_style,
        "progressions": {k: list(v) for k, v in progressions.items()},
        "form": [
            (sec_name, sec_type, int(weight), float(energy), list(roles))
            for sec_name, sec_type, weight, energy, roles in form
        ],
        "ensemble": list(ensemble),
        "master_profile": master_profile,
        "target_lufs": float(target_lufs),
        "avoid_rules": list(avoid_rules),
    }


_PACK_LIST: tuple[dict[str, Any], ...] = (
    # 1. Dark Minimal Techno
    _pack(
        "dark_minimal_techno",
        "Dark Minimal Techno",
        "electronic",
        ("dark minimal techno", "minimal techno", "berlin techno", "acid techno",
         "industrial techno", "hypnotic techno", "techno"),
        (128, 136), 132, (4, 4), "F", "phrygian",
        "close", "straight", "techno", "pedal_drone", "staccato",
        {
            "intro": ("i", "i"),
            "verse": ("i", "i", "bII", "i"),
            "breakdown": ("i", "bVII", "bVI", "bII"),
            "drop": ("i", "bII", "i", "bVII"),
            "climax": ("i", "bII", "bVI", "bVII"),
            "outro": ("i", "bVII"),
        },
        (
            ("Tunnel Intro", "intro", 1, 0.42, ("drums", "pad")),
            ("Hypnotic Groove", "verse", 2, 0.72, ("drums", "bass", "synth")),
            ("Warehouse Breakdown", "breakdown", 1, 0.38, ("synth", "pad")),
            ("Main Drop", "drop", 2, 0.92, ("drums", "bass", "synth", "pad")),
            ("Peak Drive", "climax", 1, 0.98, ("drums", "bass", "synth", "pad")),
            ("Dark Outro", "outro", 1, 0.45, ("drums", "bass", "pad")),
        ),
        (
            _track("drums", "drums", "Drums - Techno Kit", "#f87171", 0.95, 0.0, _gm(24), "drums",
                   [_eq(("highpass", 28, 0, 0.707, "stereo"), ("peak", 60, 1.5, 1.0, "stereo"),
                        ("peak", 320, -2.0, 1.1, "stereo")),
                    _fx("comp_pro", mode="vca", threshold=-14, ratio=3.0, attack=0.008, release=0.09, makeup_db=1.5),
                    _fx("saturator_os", mode="tape", drive=2.0, tone=14000, wet=0.22)],
                   channel=9),
            _track("bass", "bass", "Sub Rumble Bass", "#a78bfa", 0.82, 0.0, _va("analog_sub"), "bass",
                   [_eq(("highpass", 30, 0, 0.707, "stereo"), ("lowpass", 240, 0, 0.707, "stereo")),
                    _fx("saturator_os", mode="tape", drive=2.2, tone=4000, wet=0.25),
                    _fx("comp_pro", mode="vca", threshold=-18, ratio=4.0, attack=0.004, release=0.11)],
                   octave=2),
            _track("synth", "synth", "Berlin Acid Motif", "#38bdf8", 0.68, 0.06, _va("berlin_acid"), "synth",
                   [_eq(("highpass", 180, 0, 0.707, "stereo"), ("peak", 1800, 1.2, 0.9, "stereo")),
                    _fx("delay_pro", mode="tape", sync_div="1/8d", feedback=0.38, hpf_hz=260, lpf_hz=4800, wet=0.22),
                    _fx("saturator_os", mode="tube", drive=2.4, tone=9000, wet=0.20)],
                   octave=4),
            _track("pad", "pad", "Obsidian Warehouse Air", "#2dd4bf", 0.44, -0.06, _va("obsidian_pad"), "pad",
                   [_eq(("highpass", 220, 0, 0.707, "stereo"), ("lowpass", 2800, 0, 0.707, "stereo")),
                    _fx("reverb_pro", mode="hall", decay=3.6, predelay_ms=28, lowcut_hz=240, wet=0.36),
                    _fx("ms_imager", width=1.25, mono_below_hz=180)],
                   octave=3),
        ),
        "club_techno", -8.5,
        ("euphoric_pop_chords", "competing_foreground_melodies", "midrange_mud", "busy_snare_fills"),
    ),

    # 2. Melodic Techno
    _pack(
        "melodic_techno",
        "Melodic Techno",
        "electronic",
        ("melodic techno", "afterlife techno", "progressive techno"),
        (120, 128), 124, (4, 4), "A", "minor",
        "open", "straight", "techno", "pulse", "lyrical",
        {
            "intro": ("i", "VI"),
            "verse": ("i", "VI", "III", "VII"),
            "pre_chorus": ("iv7", "VI", "III", "V7"),
            "breakdown": ("VI", "VII", "i", "III"),
            "drop": ("i", "VII", "VI", "V"),
            "climax": ("i", "VI", "iv", "V"),
            "outro": ("i", "VI"),
        },
        (
            ("Atmospheric Intro", "intro", 1, 0.40, ("drums", "arp", "pad")),
            ("Progressive Verse", "verse", 2, 0.70, ("drums", "bass", "arp", "pad")),
            ("Emotional Breakdown", "breakdown", 1, 0.42, ("arp", "pad", "lead")),
            ("Melodic Drop", "drop", 2, 0.92, ("drums", "bass", "arp", "pad", "lead")),
            ("Euphoric Climax", "climax", 1, 0.98, ("drums", "bass", "arp", "pad", "lead")),
            ("Fade Outro", "outro", 1, 0.44, ("drums", "bass", "pad")),
        ),
        (
            _track("drums", "drums", "Drums - Progressive Kit", "#f87171", 0.92, 0.0, _gm(24), "drums",
                   [_eq(("highpass", 28, 0, 0.707, "stereo"), ("peak", 62, 1.2, 1.0, "stereo")),
                    _fx("comp_pro", mode="vca", threshold=-15, ratio=2.8, attack=0.01, release=0.10, makeup_db=1.2)],
                   channel=9),
            _track("bass", "bass", "Rolling Reese Bass", "#a78bfa", 0.78, 0.0, _va("reese_dark"), "bass",
                   [_eq(("highpass", 32, 0, 0.707, "stereo"), ("lowpass", 650, 0, 0.707, "stereo")),
                    _fx("comp_pro", mode="vca", threshold=-18, ratio=3.5, attack=0.005, release=0.12)],
                   octave=2),
            _track("arp", "arp", "Glass Pluck Arp", "#38bdf8", 0.62, -0.22, _va("glass_pluck"), "arp",
                   [_eq(("highpass", 240, 0, 0.707, "stereo"), ("highshelf", 8000, 1.0, 0.707, "stereo")),
                    _fx("delay_pro", mode="ping_pong", sync_div="1/8d", feedback=0.40, hpf_hz=300, wet=0.28),
                    _fx("reverb_pro", mode="hall", decay=2.8, lowcut_hz=260, wet=0.24)],
                   octave=4, arp_pattern="updown"),
            _track("pad", "pad", "Lush Emotional Pad", "#818cf8", 0.50, 0.0, _va("obsidian_pad"), "pad",
                   [_eq(("highpass", 180, 0, 0.707, "stereo"), ("peak", 350, -1.8, 0.9, "stereo")),
                    _fx("reverb_pro", mode="shimmer", decay=4.2, lowcut_hz=220, wet=0.35),
                    _fx("ms_imager", width=1.3, mono_below_hz=180)],
                   octave=3),
            _track("lead", "lead", "Supersaw Theme", "#f472b6", 0.60, 0.16, _va("supersaw_lead"), "synth",
                   [_eq(("highpass", 260, 0, 0.707, "stereo"), ("peak", 2400, 1.0, 0.9, "stereo")),
                    _fx("delay_pro", mode="stereo", sync_div="1/4", feedback=0.32, wet=0.24),
                    _fx("reverb_pro", mode="hall", decay=3.2, lowcut_hz=300, wet=0.28)],
                   octave=5),
        ),
        "club_techno", -9.0,
        ("harsh_digital_clipping", "static_1chord_loop", "muddy_low_mids"),
    ),

    # 3. Dub Techno
    _pack(
        "dub_techno",
        "Dub Techno",
        "electronic",
        ("dub techno", "deep dub techno", "chord techno"),
        (116, 126), 122, (4, 4), "D", "minor",
        "drop2", "mpc_16th", "techno", "pedal_drone", "lyrical",
        {
            "intro": ("im7", "im7"),
            "verse": ("im7", "im7", "bVIImaj7", "im7"),
            "breakdown": ("ivm7", "bVImaj7", "im7", "bVII7"),
            "drop": ("im7", "bVIImaj7", "ivm7", "im7"),
            "outro": ("im7", "ivm7"),
        },
        (
            ("Tape Intro", "intro", 1, 0.42, ("drums", "chord", "pad")),
            ("Deep Dub Lock", "verse", 2, 0.72, ("drums", "bass", "chord", "pad")),
            ("Echo Breakdown", "breakdown", 1, 0.40, ("chord", "pad")),
            ("Hypnotic Dub Drop", "drop", 2, 0.86, ("drums", "bass", "chord", "pad")),
            ("Dub Fade", "outro", 2, 0.45, ("drums", "bass", "chord", "pad")),
        ),
        (
            _track("drums", "drums", "Drums - Deep Kit", "#f87171", 0.88, 0.0, _gm(24), "drums",
                   [_eq(("highpass", 28, 0, 0.707, "stereo"), ("lowshelf", 65, 1.5, 0.8, "stereo")),
                    _fx("comp_pro", mode="opto", threshold=-16, ratio=2.4, attack=0.015, release=0.14)],
                   channel=9),
            _track("bass", "bass", "Deep Sub Pulse", "#a78bfa", 0.84, 0.0, _va("analog_sub"), "bass",
                   [_eq(("highpass", 30, 0, 0.707, "stereo"), ("lowpass", 280, 0, 0.707, "stereo")),
                    _fx("saturator_os", mode="tape", drive=1.8, tone=5000, wet=0.20)],
                   octave=2),
            _track("chord", "chord", "Tape Dub Chords", "#38bdf8", 0.66, -0.14, _va("dub_chord"), "pad",
                   [_eq(("highpass", 200, 0, 0.707, "stereo"), ("lowpass", 4200, 0, 0.707, "stereo")),
                    _fx("delay_pro", mode="tape", sync_div="1/8d", feedback=0.58, hpf_hz=220, lpf_hz=3800, wow=0.35, drive=0.35, wet=0.45),
                    _fx("reverb_pro", mode="hall", decay=4.0, predelay_ms=25, lowcut_hz=220, wet=0.34)],
                   octave=4),
            _track("pad", "pad", "Vinyl Space Pad", "#2dd4bf", 0.44, 0.14, _va("obsidian_pad"), "pad",
                   [_eq(("highpass", 240, 0, 0.707, "stereo"), ("lowpass", 3600, 0, 0.707, "stereo")),
                    _fx("reverb_pro", mode="hall", decay=4.5, lowcut_hz=240, wet=0.42),
                    _fx("ms_imager", width=1.35, mono_below_hz=200)],
                   octave=4),
        ),
        "club_techno", -10.0,
        ("dry_clinical_chords", "overcompressed_transients", "busy_lead_shredding"),
    ),

    # 4. House
    _pack(
        "house",
        "House",
        "electronic",
        ("deep house", "tech house", "classic house", "chicago house", "house"),
        (120, 130), 125, (4, 4), "A", "dorian",
        "jazz_rootless_a", "mpc_16th", "house", "funk_slap", "rhythmic",
        {
            "intro": ("i9", "IV9"),
            "verse": ("i9", "IV9", "bVII7", "i9"),
            "pre_chorus": ("ii7", "V7", "i9", "IV9"),
            "chorus": ("i9", "bVII7", "IV9", "i9"),
            "breakdown": ("IVmaj7", "iii7", "ii7", "V7"),
            "drop": ("i9", "IV9", "bVII7", "IV9"),
            "outro": ("i9", "IV9"),
        },
        (
            ("Club Intro", "intro", 1, 0.50, ("drums", "bass", "piano")),
            ("Groove Verse", "verse", 2, 0.76, ("drums", "bass", "piano", "chord")),
            ("Soulful Breakdown", "breakdown", 1, 0.48, ("piano", "chord", "lead")),
            ("Peak House Drop", "drop", 2, 0.94, ("drums", "bass", "piano", "chord", "lead")),
            ("Chorus Lift", "chorus", 1, 0.92, ("drums", "bass", "piano", "lead")),
            ("DJ Outro", "outro", 1, 0.52, ("drums", "bass", "piano")),
        ),
        (
            _track("drums", "drums", "Drums - 909 House Kit", "#f87171", 0.92, 0.0, _gm(24), "drums",
                   [_eq(("highpass", 30, 0, 0.707, "stereo"), ("peak", 65, 1.5, 1.0, "stereo")),
                    _fx("comp_pro", mode="vca", threshold=-14, ratio=2.8, attack=0.012, release=0.09, makeup_db=1.2),
                    _fx("transient_shaper", attack_db=2.0, sustain_db=-1.0, mix=0.6)],
                   channel=9),
            _track("bass", "bass", "Funky House Bass", "#a78bfa", 0.80, 0.0, _va("analog_sub"), "bass",
                   [_eq(("highpass", 32, 0, 0.707, "stereo"), ("peak", 90, 1.5, 0.9, "stereo")),
                    _fx("saturator_os", mode="tube", drive=2.0, tone=6000, wet=0.22),
                    _fx("comp_pro", mode="vca", threshold=-16, ratio=3.5, attack=0.008, release=0.10)],
                   octave=2),
            _track("piano", "piano", "House 9th Rhodes", "#fbbf24", 0.64, -0.20, _va("fm_epiano"), "piano",
                   [_eq(("highpass", 180, 0, 0.707, "stereo"), ("peak", 400, -1.5, 0.9, "stereo")),
                    _fx("comp_pro", mode="opto", threshold=-18, ratio=2.2, attack=0.015, release=0.18),
                    _fx("reverb_pro", mode="room", decay=1.4, lowcut_hz=240, wet=0.20)],
                   octave=4),
            _track("chord", "chord", "Drawbar Organ Stabs", "#34d399", 0.52, 0.24, _va("organ_drawbar"), "pad",
                   [_eq(("highpass", 240, 0, 0.707, "stereo"), ("lowpass", 6500, 0, 0.707, "stereo")),
                    _fx("mod_fx", mode="chorus", rate=1.2, depth=0.4, wet=0.35),
                    _fx("delay_pro", mode="stereo", sync_div="1/8d", feedback=0.28, wet=0.20)],
                   octave=4),
            _track("lead", "lead", "Warm House Synth", "#38bdf8", 0.56, 0.08, _va("warm_polysynth"), "synth",
                   [_eq(("highpass", 250, 0, 0.707, "stereo"), ("highshelf", 7000, 1.0, 0.707, "stereo")),
                    _fx("delay_pro", mode="ping_pong", sync_div="1/8", feedback=0.25, wet=0.20),
                    _fx("reverb_pro", mode="plate", decay=1.8, lowcut_hz=280, wet=0.22)],
                   octave=5),
        ),
        "club_techno", -9.5,
        ("stiff_unswung_hats", "sub_bass_mud", "harsh_metallic_leads"),
    ),

    # 5. Drum & Bass
    _pack(
        "dnb",
        "Drum & Bass",
        "electronic",
        ("liquid drum and bass", "drum and bass", "drum n bass", "d and b", "liquid dnb",
         "neurofunk", "jungle", "dnb", "liquid"),
        (168, 178), 174, (4, 4), "F", "minor",
        "open", "dnb_break", "dnb", "dnb_reese", "lyrical",
        {
            "intro": ("i7", "bVImaj7"),
            "verse": ("i7", "bVImaj7", "bIIImaj7", "bVII7"),
            "breakdown": ("iv7", "bVImaj7", "bIIImaj7", "V7"),
            "drop": ("i7", "bVII7", "bVImaj7", "iv7"),
            "climax": ("i7", "bVImaj7", "iv7", "V7"),
            "outro": ("i7", "bVImaj7"),
        },
        (
            ("Liquid Intro", "intro", 1, 0.45, ("pad", "piano")),
            ("Rolling Verse", "verse", 2, 0.80, ("drums", "bass", "piano", "pad")),
            ("Atmospheric Breakdown", "breakdown", 1, 0.42, ("piano", "pad")),
            ("Roller Drop", "drop", 2, 0.96, ("drums", "bass", "piano", "pad")),
            ("Double-Time Peak", "climax", 1, 0.98, ("drums", "bass", "piano", "pad")),
            ("Liquid Outro", "outro", 1, 0.48, ("drums", "pad")),
        ),
        (
            _track("drums", "drums", "Drums - Breakbeat Kit", "#f87171", 0.95, 0.0, _gm(24), "drums",
                   [_eq(("highpass", 32, 0, 0.707, "stereo"), ("peak", 200, 1.5, 1.1, "stereo")),
                    _fx("comp_pro", mode="fet", threshold=-14, ratio=3.5, attack=0.005, release=0.07, makeup_db=1.5),
                    _fx("transient_shaper", attack_db=2.5, sustain_db=-1.5, mix=0.7)],
                   channel=9),
            _track("bass", "bass", "Dark Reese Bass", "#a78bfa", 0.84, 0.0, _va("reese_dark"), "bass",
                   [_eq(("highpass", 30, 0, 0.707, "stereo"), ("lowpass", 900, 0, 0.707, "stereo")),
                    _fx("saturator_os", mode="tube", drive=2.6, tone=6000, wet=0.28),
                    _fx("comp_pro", mode="vca", threshold=-16, ratio=4.0, attack=0.004, release=0.09)],
                   octave=2),
            _track("piano", "piano", "Liquid Rhodes", "#38bdf8", 0.58, -0.18, _va("fm_epiano"), "piano",
                   [_eq(("highpass", 220, 0, 0.707, "stereo"), ("highshelf", 8500, 1.0, 0.707, "stereo")),
                    _fx("delay_pro", mode="ping_pong", sync_div="1/8d", feedback=0.35, wet=0.24),
                    _fx("reverb_pro", mode="hall", decay=3.0, lowcut_hz=260, wet=0.28)],
                   octave=4),
            _track("pad", "pad", "Liquid Shimmer Strings", "#818cf8", 0.48, 0.16, _va("shimmer_strings"), "strings",
                   [_eq(("highpass", 240, 0, 0.707, "stereo"), ("peak", 380, -1.8, 0.9, "stereo")),
                    _fx("reverb_pro", mode="shimmer", decay=3.8, lowcut_hz=280, wet=0.34),
                    _fx("ms_imager", width=1.3, mono_below_hz=200)],
                   octave=4),
        ),
        "club_techno", -8.0,
        ("four_on_the_floor_kick", "slow_sluggish_snare", "muddy_sub_reese_overlap"),
    ),

    # 6. Dubstep
    _pack(
        "dubstep",
        "Dubstep",
        "electronic",
        ("deep dubstep", "dubstep", "dub step", "riddim", "brostep"),
        (138, 145), 140, (4, 4), "E", "phrygian",
        "power", "straight", "dubstep", "dnb_reese", "rhythmic",
        {
            "intro": ("i", "bII"),
            "verse": ("i", "bII", "i", "bVII"),
            "breakdown": ("i", "bVI", "bII", "V"),
            "drop": ("i", "i", "bII", "bVII"),
            "climax": ("i", "bII", "bVI", "V"),
            "outro": ("i", "bII"),
        },
        (
            ("Dark Intro", "intro", 1, 0.42, ("pad", "synth")),
            ("Halftime Build", "verse", 1, 0.72, ("drums", "sub", "pad")),
            ("Heavy Drop 1", "drop", 2, 0.96, ("drums", "bass", "sub", "synth")),
            ("Sub Breakdown", "breakdown", 1, 0.40, ("sub", "pad", "synth")),
            ("Heavy Drop 2", "climax", 2, 1.00, ("drums", "bass", "sub", "synth", "pad")),
            ("Decay Outro", "outro", 1, 0.42, ("drums", "sub", "pad")),
        ),
        (
            _track("drums", "drums", "Drums - Halftime Kit", "#f87171", 0.96, 0.0, _gm(24), "drums",
                   [_eq(("highpass", 28, 0, 0.707, "stereo"), ("peak", 180, 1.8, 1.0, "stereo")),
                    _fx("comp_pro", mode="fet", threshold=-13, ratio=4.0, attack=0.005, release=0.08, makeup_db=2.0),
                    _fx("transient_shaper", attack_db=3.0, sustain_db=-1.0, mix=0.7)],
                   channel=9),
            _track("sub", "sub", "Deep Sub 808", "#7c3aed", 0.84, 0.0, _va("sub_808_glide"), "bass",
                   [_eq(("highpass", 26, 0, 0.707, "stereo"), ("lowpass", 150, 0, 0.707, "stereo")),
                    _fx("comp_pro", mode="vca", threshold=-16, ratio=3.5, attack=0.005, release=0.10)],
                   octave=1),
            _track("bass", "bass", "Wobble Growl Bass", "#a78bfa", 0.76, 0.0, _va("reese_dark"), "bass",
                   [_eq(("highpass", 120, 0, 0.707, "stereo"), ("peak", 900, 1.8, 1.0, "stereo")),
                    _fx("saturator_os", mode="fuzz", drive=4.0, tone=8000, wet=0.35),
                    _fx("comp_pro", mode="fet", threshold=-16, ratio=4.0, attack=0.004, release=0.09)],
                   octave=2),
            _track("synth", "synth", "Acid Counter Motif", "#38bdf8", 0.56, 0.18, _va("acid_303"), "synth",
                   [_eq(("highpass", 260, 0, 0.707, "stereo"), ("peak", 2200, 1.0, 0.9, "stereo")),
                    _fx("delay_pro", mode="ping_pong", sync_div="1/8t", feedback=0.38, wet=0.25),
                    _fx("saturator_os", mode="tube", drive=2.2, tone=10000, wet=0.20)],
                   octave=4),
            _track("pad", "pad", "Dark Atmospheric Pad", "#2dd4bf", 0.42, -0.15, _va("obsidian_pad"), "pad",
                   [_eq(("highpass", 240, 0, 0.707, "stereo"), ("lowpass", 3600, 0, 0.707, "stereo")),
                    _fx("reverb_pro", mode="hall", decay=3.6, lowcut_hz=260, wet=0.34)],
                   octave=3),
        ),
        "hiphop_trap", -8.0,
        ("four_on_the_floor_kick", "backbeat_snare_on_2_and_4", "weak_sub_layer"),
    ),

    # 7. Trap / 808
    _pack(
        "trap_808",
        "Trap / 808",
        "hiphop",
        ("trap 808", "dark trap", "trap beat", "drill", "trap"),
        (130, 156), 142, (4, 4), "F#", "minor",
        "close", "trap_triplet", "trap", "sub_808", "rhythmic",
        {
            "intro": ("i", "VI"),
            "verse": ("i", "VI", "iv", "V"),
            "chorus": ("i", "bVII", "VI", "V"),
            "bridge": ("iv", "VI", "bVII", "V"),
            "drop": ("i", "i", "VI", "V"),
            "outro": ("i", "VI"),
        },
        (
            ("Dark Bell Intro", "intro", 1, 0.42, ("lead", "pad")),
            ("Verse 1", "verse", 2, 0.76, ("drums", "bass", "piano", "lead")),
            ("Hook Chorus", "chorus", 2, 0.94, ("drums", "bass", "piano", "lead", "pad")),
            ("Bridge Strip", "bridge", 1, 0.50, ("piano", "pad", "lead")),
            ("Final Drop", "drop", 1, 0.96, ("drums", "bass", "piano", "lead", "pad")),
            ("Outro", "outro", 1, 0.40, ("piano", "pad")),
        ),
        (
            _track("drums", "drums", "Drums - TR-808 Kit", "#f87171", 0.92, 0.0, _gm(25), "drums",
                   [_eq(("highpass", 35, 0, 0.707, "stereo"), ("highshelf", 9500, 1.2, 0.707, "stereo")),
                    _fx("comp_pro", mode="fet", threshold=-15, ratio=3.2, attack=0.005, release=0.08, makeup_db=1.2),
                    _fx("transient_shaper", attack_db=2.2, sustain_db=-1.0, mix=0.65)],
                   channel=9),
            _track("bass", "bass", "Gliding 808 Sub", "#a78bfa", 0.88, 0.0, _va("sub_808_glide"), "bass",
                   [_eq(("highpass", 26, 0, 0.707, "stereo"), ("lowshelf", 52, 1.8, 0.8, "stereo"),
                        ("lowpass", 420, 0, 0.707, "stereo")),
                    _fx("saturator_os", mode="tape", drive=2.6, tone=4000, wet=0.30),
                    _fx("comp_pro", mode="vca", threshold=-15, ratio=3.5, attack=0.006, release=0.11)],
                   octave=2),
            _track("piano", "piano", "Dark Lo-Fi Keys", "#fbbf24", 0.56, -0.18, _va("lo_fi_keys"), "piano",
                   [_eq(("highpass", 220, 0, 0.707, "stereo"), ("lowpass", 4500, 0, 0.707, "stereo")),
                    _fx("reverb_pro", mode="hall", decay=2.4, lowcut_hz=260, wet=0.28)],
                   octave=4),
            _track("lead", "lead", "Haunted FM Bell", "#38bdf8", 0.58, 0.16, _va("fm_bell"), "arp",
                   [_eq(("highpass", 320, 0, 0.707, "stereo"), ("peak", 3200, 1.0, 0.9, "stereo")),
                    _fx("delay_pro", mode="ping_pong", sync_div="1/8d", feedback=0.35, wet=0.26),
                    _fx("reverb_pro", mode="hall", decay=2.8, lowcut_hz=320, wet=0.28)],
                   octave=5),
            _track("pad", "pad", "Shadow Pad", "#6366f1", 0.40, 0.0, _va("obsidian_pad"), "pad",
                   [_eq(("highpass", 240, 0, 0.707, "stereo"), ("lowpass", 2800, 0, 0.707, "stereo")),
                    _fx("reverb_pro", mode="hall", decay=3.4, lowcut_hz=280, wet=0.32),
                    _fx("ms_imager", width=1.25, mono_below_hz=220)],
                   octave=3),
        ),
        "hiphop_trap", -9.0,
        ("four_on_the_floor_kick", "clashing_kick_and_808_phase", "overly_bright_major_chords"),
    ),

    # 8. Boom Bap
    _pack(
        "boom_bap",
        "Boom Bap",
        "hiphop",
        ("boom bap hip hop", "boom bap", "boombap", "90s hip hop", "golden era hip hop",
         "east coast hip hop", "hip hop"),
        (82, 98), 90, (4, 4), "D", "dorian",
        "jazz_rootless_a", "mpc_16th", "boom_bap", "boom_bap", "lyrical",
        {
            "intro": ("i7", "IV7"),
            "verse": ("i7", "IV7", "i7", "bVII7"),
            "chorus": ("ii7", "V7", "i7", "IV7"),
            "bridge": ("bIIImaj7", "IV7", "ii7", "V7"),
            "outro": ("i7", "IV7"),
        },
        (
            ("Crate Intro", "intro", 1, 0.48, ("piano", "bass")),
            ("Verse 1", "verse", 2, 0.78, ("drums", "bass", "piano")),
            ("Chorus Hook", "chorus", 2, 0.90, ("drums", "bass", "piano", "brass")),
            ("Bridge Flip", "bridge", 1, 0.62, ("drums", "bass", "piano")),
            ("Verse 2", "verse", 1, 0.84, ("drums", "bass", "piano", "brass")),
            ("Vinyl Outro", "outro", 1, 0.46, ("drums", "piano")),
        ),
        (
            _track("drums", "drums", "Drums - Dusty MPC Kit", "#f87171", 0.92, 0.0, _gm(0), "drums",
                   [_eq(("highpass", 32, 0, 0.707, "stereo"), ("peak", 85, 1.5, 1.0, "stereo"),
                        ("lowpass", 13000, 0, 0.707, "stereo")),
                    _fx("comp_pro", mode="fet", threshold=-15, ratio=3.5, attack=0.012, release=0.11, makeup_db=1.5),
                    _fx("saturator_os", mode="tape", drive=2.4, tone=11000, wet=0.28)],
                   channel=9),
            _track("bass", "bass", "Upright & Sub Bass", "#a78bfa", 0.82, 0.0, _gm(32), "bass",
                   [_eq(("highpass", 34, 0, 0.707, "stereo"), ("lowpass", 700, 0, 0.707, "stereo")),
                    _fx("comp_pro", mode="opto", threshold=-16, ratio=3.0, attack=0.015, release=0.14),
                    _fx("saturator_os", mode="tape", drive=1.8, tone=5000, wet=0.20)],
                   octave=2),
            _track("piano", "piano", "Dusty Jazz Rhodes", "#fbbf24", 0.68, -0.14, _va("fm_epiano"), "piano",
                   [_eq(("highpass", 170, 0, 0.707, "stereo"), ("lowpass", 5200, 0, 0.707, "stereo")),
                    _fx("saturator_os", mode="tape", drive=2.0, tone=8000, wet=0.25),
                    _fx("reverb_pro", mode="room", decay=1.2, lowcut_hz=220, wet=0.18)],
                   octave=4),
            _track("brass", "brass", "Muted Horn Stabs", "#fb923c", 0.54, 0.22, _va("brass_stab"), "synth",
                   [_eq(("highpass", 240, 0, 0.707, "stereo"), ("lowpass", 5800, 0, 0.707, "stereo")),
                    _fx("delay_pro", mode="tape", sync_div="1/8", feedback=0.25, wet=0.18),
                    _fx("reverb_pro", mode="room", decay=1.5, lowcut_hz=280, wet=0.22)],
                   octave=4),
        ),
        "hiphop_trap", -10.0,
        ("robotic_quantized_16ths", "four_on_the_floor_kick", "supersaw_edm_leads"),
    ),

    # 9. Lo-Fi Hip Hop
    _pack(
        "lofi_hiphop",
        "Lo-Fi Hip Hop",
        "hiphop",
        ("lo fi hip hop", "lofi hip hop", "lo fi beats", "lofi beats", "lo fi",
         "lofi", "chillhop", "study beats"),
        (70, 86), 78, (4, 4), "F", "major",
        "jazz_rootless_b", "dilla_drunk", "lofi", "boom_bap", "lyrical",
        {
            "intro": ("Imaj9", "vi7"),
            "verse": ("ii9", "V7", "Imaj9", "vi7"),
            "chorus": ("IVmaj7", "iii7", "ii7", "Imaj9"),
            "bridge": ("vi7", "IVmaj7", "ii7", "V7"),
            "outro": ("ii7", "Imaj9"),
        },
        (
            ("Tape Warmup", "intro", 1, 0.38, ("piano", "guitar")),
            ("Study Groove A", "verse", 2, 0.66, ("drums", "bass", "piano")),
            ("Warm Hook B", "chorus", 2, 0.76, ("drums", "bass", "piano", "guitar")),
            ("Dreamy Bridge", "bridge", 1, 0.50, ("piano", "guitar", "bass")),
            ("Chill Reprise", "verse", 1, 0.68, ("drums", "bass", "piano", "guitar")),
            ("Tape Stop Outro", "outro", 1, 0.36, ("piano", "guitar")),
        ),
        (
            _track("drums", "drums", "Drums - Soft Brush Kit", "#f87171", 0.76, 0.0, _gm(40), "drums",
                   [_eq(("highpass", 42, 0, 0.707, "stereo"), ("lowpass", 7500, 0, 0.707, "stereo")),
                    _fx("comp_pro", mode="opto", threshold=-18, ratio=2.5, attack=0.018, release=0.16),
                    _fx("bitcrusher_pro", bits=12, downsample=2, jitter=0.08, wet=0.20)],
                   channel=9),
            _track("bass", "bass", "Warm Sub Bass", "#a78bfa", 0.74, 0.0, _va("analog_sub"), "bass",
                   [_eq(("highpass", 36, 0, 0.707, "stereo"), ("lowpass", 450, 0, 0.707, "stereo")),
                    _fx("saturator_os", mode="tape", drive=1.8, tone=4000, wet=0.24)],
                   octave=2),
            _track("piano", "piano", "Lo-Fi Maj9 Keys", "#fbbf24", 0.68, -0.14, _va("lo_fi_keys"), "piano",
                   [_eq(("highpass", 150, 0, 0.707, "stereo"), ("lowpass", 4200, 0, 0.707, "stereo")),
                    _fx("mod_fx", mode="chorus", rate=0.55, depth=0.35, wet=0.28),
                    _fx("reverb_pro", mode="room", decay=1.8, lowcut_hz=220, wet=0.24)],
                   octave=4),
            _track("guitar", "lead", "Clean Jazz Guitar", "#34d399", 0.56, 0.22, _gm(26), "piano",
                   [_eq(("highpass", 220, 0, 0.707, "stereo"), ("lowpass", 5200, 0, 0.707, "stereo")),
                    _fx("delay_pro", mode="tape", sync_div="1/8d", feedback=0.28, wow=0.3, wet=0.20),
                    _fx("reverb_pro", mode="room", decay=2.0, lowcut_hz=260, wet=0.26)],
                   octave=5),
        ),
        "streaming_balanced", -14.0,
        ("harsh_hi_hats_above_12khz", "four_on_the_floor_kick", "aggressive_limiting"),
    ),

    # 10. Synthwave
    _pack(
        "synthwave",
        "Synthwave",
        "electronic",
        ("synthwave", "synth wave", "retrowave", "outrun", "darksynth", "80s synth"),
        (96, 116), 106, (4, 4), "E", "minor",
        "open", "straight", "synthwave", "pulse", "lyrical",
        {
            "intro": ("i", "VI"),
            "verse": ("i", "VI", "III", "VII"),
            "pre_chorus": ("iv", "VI", "VII", "V"),
            "chorus": ("VI", "VII", "i", "III"),
            "bridge": ("iv", "i", "VI", "V"),
            "outro": ("i", "VI", "VII", "i"),
        },
        (
            ("Neon Intro", "intro", 1, 0.48, ("arp", "pad")),
            ("Night Drive Verse", "verse", 2, 0.74, ("drums", "bass", "arp", "pad")),
            ("Pre-Chorus Lift", "pre_chorus", 1, 0.84, ("drums", "bass", "arp", "pad")),
            ("Outrun Chorus", "chorus", 2, 0.94, ("drums", "bass", "arp", "pad", "lead")),
            ("Retro Bridge", "bridge", 1, 0.62, ("bass", "pad", "lead")),
            ("Sunset Outro", "outro", 1, 0.50, ("drums", "bass", "arp", "pad")),
        ),
        (
            _track("drums", "drums", "Drums - Gated 80s Kit", "#f87171", 0.90, 0.0, _gm(24), "drums",
                   [_eq(("highpass", 32, 0, 0.707, "stereo"), ("peak", 70, 1.5, 1.0, "stereo")),
                    _fx("comp_pro", mode="vca", threshold=-14, ratio=3.0, attack=0.01, release=0.09, makeup_db=1.2),
                    _fx("reverb_pro", mode="plate", decay=1.1, predelay_ms=15, lowcut_hz=200, wet=0.22)],
                   channel=9),
            _track("bass", "bass", "Pulsing 8th Analog Bass", "#a78bfa", 0.82, 0.0, _va("analog_sub"), "bass",
                   [_eq(("highpass", 32, 0, 0.707, "stereo"), ("peak", 110, 1.2, 0.9, "stereo")),
                    _fx("saturator_os", mode="tape", drive=2.2, tone=8000, wet=0.26),
                    _fx("comp_pro", mode="vca", threshold=-16, ratio=3.0, attack=0.008, release=0.10)],
                   octave=2),
            _track("pad", "pad", "Juno Warm Polysynth", "#f472b6", 0.56, 0.0, _va("warm_polysynth"), "pad",
                   [_eq(("highpass", 180, 0, 0.707, "stereo"), ("peak", 360, -1.5, 0.9, "stereo")),
                    _fx("mod_fx", mode="chorus", rate=0.7, depth=0.45, wet=0.40),
                    _fx("reverb_pro", mode="plate", decay=2.4, lowcut_hz=240, wet=0.28)],
                   octave=4),
            _track("arp", "arp", "16th Neon Arp", "#38bdf8", 0.54, -0.26, _va("glass_pluck"), "arp",
                   [_eq(("highpass", 260, 0, 0.707, "stereo"), ("highshelf", 7500, 1.0, 0.707, "stereo")),
                    _fx("delay_pro", mode="ping_pong", sync_div="1/8d", feedback=0.35, wet=0.26)],
                   octave=4, arp_pattern="up"),
            _track("lead", "lead", "Supersaw Anthem Lead", "#fbbf24", 0.62, 0.14, _va("supersaw_lead"), "synth",
                   [_eq(("highpass", 240, 0, 0.707, "stereo"), ("peak", 2500, 1.0, 0.9, "stereo")),
                    _fx("delay_pro", mode="stereo", sync_div="1/4", feedback=0.30, wet=0.22),
                    _fx("reverb_pro", mode="plate", decay=2.6, lowcut_hz=260, wet=0.26)],
                   octave=5),
        ),
        "streaming_balanced", -11.0,
        ("dry_unreverbed_snare", "atonal_clusters", "thin_bassline"),
    ),

    # 11. Rock
    _pack(
        "rock",
        "Rock",
        "band",
        ("indie rock", "alt rock", "classic rock", "hard rock", "punk rock", "punk", "rock"),
        (105, 140), 122, (4, 4), "E", "minor",
        "guitar_open", "straight", "rock", "rock_picked", "rhythmic",
        {
            "intro": ("i", "bVII", "bVI", "bVII"),
            "verse": ("i", "bVI", "bIII", "bVII"),
            "pre_chorus": ("iv", "bVI", "bVII", "V"),
            "chorus": ("bIII", "bVII", "i", "bVI"),
            "solo": ("i", "bVII", "bVI", "V"),
            "bridge": ("iv", "i", "bVI", "V"),
            "outro": ("i", "bVII", "i"),
        },
        (
            ("Riff Intro", "intro", 1, 0.68, ("drums", "bass", "guitar")),
            ("Verse", "verse", 2, 0.74, ("drums", "bass", "guitar")),
            ("Pre-Chorus", "pre_chorus", 1, 0.82, ("drums", "bass", "guitar")),
            ("Anthem Chorus", "chorus", 2, 0.94, ("drums", "bass", "guitar", "lead")),
            ("Guitar Solo", "solo", 1, 0.96, ("drums", "bass", "guitar", "lead")),
            ("Outro Ring", "outro", 1, 0.65, ("drums", "bass", "guitar")),
        ),
        (
            _track("drums", "drums", "Drums - Acoustic Rock Kit", "#f87171", 0.94, 0.0, _gm(16), "drums",
                   [_eq(("highpass", 35, 0, 0.707, "stereo"), ("peak", 80, 1.5, 1.0, "stereo"),
                        ("peak", 350, -1.8, 1.0, "stereo")),
                    _fx("comp_pro", mode="vca", threshold=-14, ratio=3.2, attack=0.012, release=0.10, makeup_db=1.5),
                    _fx("transient_shaper", attack_db=2.0, sustain_db=0.5, mix=0.6),
                    _fx("reverb_pro", mode="room", decay=1.1, lowcut_hz=180, wet=0.16)],
                   channel=9),
            _track("bass", "bass", "Picked Rock Bass", "#a78bfa", 0.80, 0.0, _gm(34), "bass",
                   [_fx("amp_cab", model="bass", gain=4.5, bass=6.0, mid=5.5, treble=5.0, presence=5.0, cab="bass_8x10", wet=0.85),
                    _eq(("highpass", 38, 0, 0.707, "stereo"), ("peak", 750, 1.2, 1.0, "stereo")),
                    _fx("comp_pro", mode="fet", threshold=-16, ratio=3.5, attack=0.008, release=0.10)],
                   octave=2),
            _track("guitar", "guitar", "Crunch Rhythm Guitar", "#fb923c", 0.72, -0.35, _gm(29), "synth",
                   [_fx("amp_cab", model="crunch", gain=6.2, bass=5.2, mid=6.0, treble=5.8, presence=5.5, cab="4x12", wet=0.95),
                    _eq(("highpass", 110, 0, 0.707, "stereo"), ("lowpass", 6500, 0, 0.707, "stereo")),
                    _fx("comp_pro", mode="vca", threshold=-16, ratio=2.5, attack=0.015, release=0.12)],
                   octave=3, strum_pattern="down_up"),
            _track("lead", "lead", "Lead Guitar", "#fbbf24", 0.68, 0.28, _gm(30), "synth",
                   [_fx("amp_cab", model="crunch", gain=7.2, bass=4.5, mid=6.8, treble=6.2, presence=6.0, cab="4x12", wet=0.95),
                    _eq(("highpass", 160, 0, 0.707, "stereo"), ("peak", 2600, 1.5, 0.9, "stereo")),
                    _fx("delay_pro", mode="stereo", sync_div="1/8d", feedback=0.26, wet=0.18),
                    _fx("reverb_pro", mode="room", decay=1.4, lowcut_hz=260, wet=0.18)],
                   octave=5),
        ),
        "rock_metal", -10.0,
        ("electronic_808_sub", "four_on_the_floor_house_kick", "edm_riser_sweeps"),
    ),

    # 12. Metal
    _pack(
        "metal",
        "Metal",
        "band",
        ("thrash metal", "heavy metal", "death metal", "progressive metal", "doom metal",
         "thrash", "metal"),
        (135, 195), 162, (4, 4), "E", "phrygian",
        "power", "straight", "metal", "metal_gallop", "staccato",
        {
            "intro": ("i5", "bII5"),
            "verse": ("i5", "bII5", "bVII5", "i5"),
            "pre_chorus": ("bVI5", "bVII5", "bII5", "V5"),
            "chorus": ("i5", "bVI5", "bVII5", "bII5"),
            "breakdown": ("i5", "bII5", "i5", "bII5"),
            "solo": ("i5", "bVII5", "bVI5", "V5"),
            "outro": ("i5", "bII5", "i5"),
        },
        (
            ("Chug Intro", "intro", 1, 0.78, ("drums", "bass", "guitar")),
            ("Gallop Verse", "verse", 2, 0.88, ("drums", "bass", "guitar")),
            ("Heavy Chorus", "chorus", 2, 0.96, ("drums", "bass", "guitar", "lead")),
            ("Brutal Breakdown", "breakdown", 1, 0.92, ("drums", "bass", "guitar")),
            ("Shred Solo", "solo", 1, 1.00, ("drums", "bass", "guitar", "lead")),
            ("Final Chug Outro", "outro", 1, 0.80, ("drums", "bass", "guitar")),
        ),
        (
            _track("drums", "drums", "Drums - Double-Kick Kit", "#f87171", 0.96, 0.0, _gm(16), "drums",
                   [_eq(("highpass", 34, 0, 0.707, "stereo"), ("peak", 65, 1.5, 1.1, "stereo"),
                        ("peak", 4000, 1.5, 1.0, "stereo")),
                    _fx("comp_pro", mode="fet", threshold=-13, ratio=4.0, attack=0.006, release=0.07, makeup_db=1.8),
                    _fx("transient_shaper", attack_db=3.0, sustain_db=-1.5, mix=0.7)],
                   channel=9),
            _track("bass", "bass", "Distorted Metal Bass", "#a78bfa", 0.80, 0.0, _gm(34), "bass",
                   [_fx("amp_cab", model="bass", gain=6.5, bass=6.0, mid=6.2, treble=5.8, presence=5.5, cab="bass_8x10", wet=0.90),
                    _eq(("highpass", 36, 0, 0.707, "stereo"), ("peak", 900, 1.5, 1.0, "stereo")),
                    _fx("comp_pro", mode="fet", threshold=-15, ratio=4.0, attack=0.005, release=0.08)],
                   octave=2),
            _track("guitar", "guitar", "High-Gain Rhythm Guitar", "#ef4444", 0.76, -0.50, _gm(30), "synth",
                   [_fx("amp_cab", model="high_gain", gain=8.4, bass=5.5, mid=5.2, treble=6.4, presence=6.2, cab="4x12", wet=1.0),
                    _eq(("highpass", 105, 0, 0.707, "stereo"), ("lowpass", 6200, 0, 0.707, "stereo"),
                        ("peak", 350, -2.0, 1.0, "stereo"))],
                   octave=3, strum_pattern="down"),
            _track("lead", "lead", "High-Gain Lead Guitar", "#fbbf24", 0.68, 0.40, _gm(30), "synth",
                   [_fx("amp_cab", model="high_gain", gain=8.0, bass=4.5, mid=6.8, treble=6.5, presence=6.5, cab="4x12", wet=1.0),
                    _eq(("highpass", 170, 0, 0.707, "stereo"), ("peak", 2800, 1.5, 0.9, "stereo")),
                    _fx("delay_pro", mode="stereo", sync_div="1/8", feedback=0.22, wet=0.16),
                    _fx("reverb_pro", mode="room", decay=1.2, lowcut_hz=300, wet=0.15)],
                   octave=5),
        ),
        "rock_metal", -8.5,
        ("major_pop_triads", "soft_brush_drums", "house_claps", "excessive_wet_reverb_on_rhythm_guitars"),
    ),

    # 13. Jazz
    _pack(
        "jazz",
        "Jazz",
        "acoustic",
        ("jazz trio", "jazz quartet", "modal jazz", "swing jazz", "smooth jazz",
         "hard bop", "bebop", "jazz", "swing"),
        (95, 160), 124, (4, 4), "Bb", "major",
        "jazz_rootless_a", "jazz_triplet", "jazz", "walking_jazz", "lyrical",
        {
            "intro": ("ii7", "V7", "Imaj7", "vi7"),
            "verse": ("Imaj7", "vi7", "ii7", "V7"),
            "chorus": ("ii7", "V7", "Imaj9", "IVmaj7"),
            "bridge": ("iii7", "vi7", "ii7", "V7"),
            "solo": ("ii9", "V7", "iii7", "vi7", "ii7", "V7", "Imaj9", "Imaj7"),
            "outro": ("ii7", "V7", "Imaj9"),
        },
        (
            ("Intro Turnaround", "intro", 1, 0.48, ("drums", "bass", "piano")),
            ("Head A", "verse", 2, 0.68, ("drums", "bass", "piano", "lead")),
            ("Bridge B", "bridge", 1, 0.72, ("drums", "bass", "piano", "lead")),
            ("Horn Solo", "solo", 2, 0.84, ("drums", "bass", "piano", "lead")),
            ("Head Out", "chorus", 1, 0.74, ("drums", "bass", "piano", "lead")),
            ("Tag Outro", "outro", 1, 0.44, ("drums", "bass", "piano")),
        ),
        (
            _track("drums", "drums", "Drums - Jazz Ride Kit", "#f59e0b", 0.78, 0.12, _gm(32), "drums",
                   [_eq(("highpass", 45, 0, 0.707, "stereo"), ("highshelf", 8500, 0.8, 0.707, "stereo")),
                    _fx("comp_pro", mode="opto", threshold=-18, ratio=1.8, attack=0.025, release=0.22),
                    _fx("reverb_pro", mode="room", decay=1.2, lowcut_hz=200, wet=0.18)],
                   channel=9),
            _track("bass", "bass", "Walking Upright Bass", "#a78bfa", 0.84, -0.08, _gm(32), "bass",
                   [_eq(("highpass", 36, 0, 0.707, "stereo"), ("peak", 120, 1.0, 0.8, "stereo"),
                        ("lowpass", 2400, 0, 0.707, "stereo")),
                    _fx("comp_pro", mode="opto", threshold=-18, ratio=2.2, attack=0.02, release=0.20)],
                   octave=2),
            _track("piano", "piano", "Rootless Comp Piano", "#38bdf8", 0.68, -0.26, _gm(0), "piano",
                   [_eq(("highpass", 140, 0, 0.707, "stereo"), ("peak", 380, -1.0, 0.9, "stereo")),
                    _fx("reverb_pro", mode="room", decay=1.4, lowcut_hz=220, wet=0.20)],
                   octave=4),
            _track("lead", "lead", "Tenor Sax Solo", "#fb923c", 0.74, 0.22, _gm(66), "synth",
                   [_eq(("highpass", 160, 0, 0.707, "stereo"), ("peak", 1800, 0.8, 0.8, "stereo")),
                    _fx("comp_pro", mode="opto", threshold=-16, ratio=2.0, attack=0.02, release=0.20),
                    _fx("reverb_pro", mode="room", decay=1.6, lowcut_hz=240, wet=0.22)],
                   octave=5),
        ),
        "jazz_acoustic", -16.0,
        ("four_on_the_floor_kick", "straight_robotic_eighths", "heavy_brickwall_limiting", "edm_sidechain_pumping"),
    ),

    # 14. Funk & Soul
    _pack(
        "funk_soul",
        "Funk & Soul",
        "band",
        ("funk and soul", "funk soul", "neo soul", "slap funk", "disco funk",
         "funky", "funk", "soul", "motown"),
        (98, 118), 108, (4, 4), "E", "dorian",
        "jazz_rootless_b", "funk_16th", "funk", "funk_slap", "rhythmic",
        {
            "intro": ("i7", "IV7"),
            "verse": ("i9", "IV9", "i9", "bVII7"),
            "chorus": ("IV9", "i9", "bVII7", "IV9"),
            "bridge": ("bIIImaj7", "IV9", "ii7", "V7"),
            "solo": ("i9", "IV7", "i7", "bVII7"),
            "outro": ("i9", "IV9"),
        },
        (
            ("Pocket Intro", "intro", 1, 0.56, ("drums", "bass", "piano")),
            ("Funk Verse", "verse", 2, 0.80, ("drums", "bass", "piano", "chord")),
            ("Soul Chorus", "chorus", 2, 0.92, ("drums", "bass", "piano", "chord", "brass")),
            ("Breakdown Bridge", "bridge", 1, 0.64, ("drums", "bass", "chord", "brass")),
            ("Vamp Solo", "solo", 1, 0.94, ("drums", "bass", "piano", "brass")),
            ("Outro Vamp", "outro", 1, 0.60, ("drums", "bass", "piano")),
        ),
        (
            _track("drums", "drums", "Drums - Tight Ghost Kit", "#f87171", 0.92, 0.0, _gm(0), "drums",
                   [_eq(("highpass", 35, 0, 0.707, "stereo"), ("peak", 75, 1.2, 1.0, "stereo")),
                    _fx("comp_pro", mode="fet", threshold=-15, ratio=3.0, attack=0.01, release=0.09, makeup_db=1.2),
                    _fx("transient_shaper", attack_db=2.2, sustain_db=-1.2, mix=0.65)],
                   channel=9),
            _track("bass", "bass", "Slap Electric Bass", "#a78bfa", 0.86, 0.0, _gm(36), "bass",
                   [_eq(("highpass", 36, 0, 0.707, "stereo"), ("peak", 90, 1.2, 0.9, "stereo"),
                        ("peak", 2200, 1.5, 1.0, "stereo")),
                    _fx("comp_pro", mode="fet", threshold=-16, ratio=4.0, attack=0.006, release=0.09, makeup_db=1.0),
                    _fx("saturator_os", mode="tube", drive=1.8, tone=9000, wet=0.20)],
                   octave=2),
            _track("piano", "piano", "Funky Clavinet", "#fbbf24", 0.68, -0.28, _va("funk_clav"), "piano",
                   [_eq(("highpass", 220, 0, 0.707, "stereo"), ("peak", 1800, 1.2, 0.9, "stereo")),
                    _fx("mod_fx", mode="phaser", rate=0.65, depth=0.45, stages=6, wet=0.32),
                    _fx("comp_pro", mode="vca", threshold=-16, ratio=2.8, attack=0.008, release=0.10)],
                   octave=4),
            _track("chord", "chord", "Warm Soul Rhodes", "#34d399", 0.56, 0.16, _va("fm_epiano"), "piano",
                   [_eq(("highpass", 180, 0, 0.707, "stereo"), ("peak", 400, -1.2, 0.9, "stereo")),
                    _fx("reverb_pro", mode="room", decay=1.3, lowcut_hz=240, wet=0.18)],
                   octave=4),
            _track("brass", "brass", "Punchy Brass Stabs", "#fb923c", 0.66, 0.30, _va("brass_stab"), "synth",
                   [_eq(("highpass", 220, 0, 0.707, "stereo"), ("peak", 2400, 1.0, 0.9, "stereo")),
                    _fx("comp_pro", mode="vca", threshold=-15, ratio=2.8, attack=0.01, release=0.10),
                    _fx("reverb_pro", mode="room", decay=1.4, lowcut_hz=260, wet=0.20)],
                   octave=4),
        ),
        "streaming_balanced", -11.5,
        ("four_on_the_floor_techno_kick", "overly_reverberant_drums", "static_whole_note_bass"),
    ),

    # 15. Orchestral (NO 4-on-the-floor kick or house claps!)
    _pack(
        "orchestral",
        "Orchestral",
        "acoustic",
        ("orchestral waltz", "orchestral score", "orchestral", "orchestra",
         "symphonic", "symphony", "classical", "waltz", "chamber"),
        (64, 126), 88, (4, 4), "D", "minor",
        "orchestral_divisi", "straight", "orchestral_perc", "orchestral_arco", "legato",
        {
            "intro": ("i", "VI", "iv", "V"),
            "verse": ("i", "iv", "VII", "III"),
            "chorus": ("VI", "III", "iv", "V"),
            "bridge": ("iv", "i", "iiø", "V7"),
            "climax": ("i", "VI", "iv", "V7"),
            "outro": ("iv", "V", "i"),
        },
        (
            ("Overture Intro", "intro", 1, 0.42, ("bass", "strings", "arp")),
            ("Theme Exposition", "verse", 2, 0.64, ("bass", "strings", "lead", "woodwinds", "arp")),
            ("Development Bridge", "bridge", 1, 0.72, ("bass", "strings", "brass", "woodwinds")),
            ("Symphonic Climax", "climax", 2, 0.95, ("bass", "strings", "lead", "brass", "woodwinds", "perc", "arp")),
            ("Lyrical Reprise", "chorus", 1, 0.76, ("bass", "strings", "lead", "brass")),
            ("Coda Outro", "outro", 1, 0.38, ("bass", "strings", "arp")),
        ),
        (
            _track("bass", "bass", "Celli & Contrabass", "#7c3aed", 0.80, 0.24, _gm(42), "strings",
                   [_eq(("highpass", 32, 0, 0.707, "stereo"), ("peak", 180, 0.8, 0.8, "stereo")),
                    _fx("reverb_pro", mode="hall", decay=2.8, predelay_ms=26, lowcut_hz=120, wet=0.28)],
                   octave=2),
            _track("strings", "strings", "Violas Divisi", "#6366f1", 0.68, 0.08, _gm(41), "strings",
                   [_eq(("highpass", 120, 0, 0.707, "stereo"), ("peak", 420, -1.0, 0.9, "stereo")),
                    _fx("reverb_pro", mode="hall", decay=2.9, predelay_ms=28, lowcut_hz=180, wet=0.30)],
                   octave=3),
            _track("lead", "lead", "First Violins", "#38bdf8", 0.72, -0.34, _gm(40), "strings",
                   [_eq(("highpass", 190, 0, 0.707, "stereo"), ("highshelf", 7500, 0.8, 0.707, "stereo")),
                    _fx("reverb_pro", mode="hall", decay=3.0, predelay_ms=30, lowcut_hz=220, wet=0.32)],
                   octave=5),
            _track("brass", "brass", "French Horns", "#f59e0b", 0.62, 0.32, _gm(60), "pad",
                   [_eq(("highpass", 120, 0, 0.707, "stereo"), ("lowpass", 5200, 0, 0.707, "stereo")),
                    _fx("reverb_pro", mode="hall", decay=3.2, predelay_ms=32, lowcut_hz=180, wet=0.34)],
                   octave=3),
            _track("woodwinds", "woodwinds", "Concert Flute", "#34d399", 0.56, -0.14, _gm(73), "piano",
                   [_eq(("highpass", 260, 0, 0.707, "stereo"), ("highshelf", 8000, 0.8, 0.707, "stereo")),
                    _fx("reverb_pro", mode="hall", decay=2.8, predelay_ms=26, lowcut_hz=260, wet=0.30)],
                   octave=5),
            _track("arp", "arp", "Orchestral Harp", "#f472b6", 0.52, -0.44, _gm(46), "arp",
                   [_eq(("highpass", 180, 0, 0.707, "stereo"), ("highshelf", 6500, 0.8, 0.707, "stereo")),
                    _fx("reverb_pro", mode="hall", decay=3.1, predelay_ms=24, lowcut_hz=220, wet=0.32)],
                   octave=4, arp_pattern="updown"),
            _track("perc", "perc", "Concert Timpani", "#ef4444", 0.68, 0.0, _gm(47), "bass",
                   [_eq(("highpass", 36, 0, 0.707, "stereo"), ("lowpass", 1800, 0, 0.707, "stereo")),
                    _fx("comp_pro", mode="opto", threshold=-18, ratio=1.8, attack=0.02, release=0.25),
                    _fx("reverb_pro", mode="hall", decay=2.6, predelay_ms=22, lowcut_hz=100, wet=0.26)],
                   octave=2),
        ),
        "orchestral_wide", -18.0,
        ("four_on_the_floor_kick", "house_claps", "electronic_hihats", "brickwall_club_limiting", "acid_303_synth"),
    ),

    # 16. Pop
    _pack(
        "pop",
        "Pop",
        "band",
        ("synth pop", "indie pop", "dance pop", "pop song", "pop"),
        (100, 128), 118, (4, 4), "C", "major",
        "open", "straight", "pop", "pulse", "lyrical",
        {
            "intro": ("I", "V"),
            "verse": ("I", "V", "vi", "IV"),
            "pre_chorus": ("ii7", "IV", "vi", "V"),
            "chorus": ("IV", "I", "V", "vi"),
            "bridge": ("vi", "IV", "I", "V"),
            "outro": ("I", "IV", "I"),
        },
        (
            ("Hook Intro", "intro", 1, 0.50, ("piano", "pad")),
            ("Verse", "verse", 2, 0.72, ("drums", "bass", "piano", "lead")),
            ("Pre-Chorus", "pre_chorus", 1, 0.82, ("drums", "bass", "piano", "pad")),
            ("Chorus Hook", "chorus", 2, 0.96, ("drums", "bass", "piano", "pad", "lead")),
            ("Bridge", "bridge", 1, 0.66, ("bass", "piano", "pad", "lead")),
            ("Outro", "outro", 1, 0.52, ("drums", "piano", "pad")),
        ),
        (
            _track("drums", "drums", "Drums - Tight Pop Kit", "#f87171", 0.92, 0.0, _gm(0), "drums",
                   [_eq(("highpass", 32, 0, 0.707, "stereo"), ("peak", 68, 1.4, 1.0, "stereo")),
                    _fx("comp_pro", mode="vca", threshold=-14, ratio=3.0, attack=0.01, release=0.09, makeup_db=1.2),
                    _fx("transient_shaper", attack_db=2.0, sustain_db=-0.8, mix=0.6)],
                   channel=9),
            _track("bass", "bass", "Warm Pop Bass", "#a78bfa", 0.82, 0.0, _va("analog_sub"), "bass",
                   [_eq(("highpass", 32, 0, 0.707, "stereo"), ("lowpass", 650, 0, 0.707, "stereo")),
                    _fx("comp_pro", mode="vca", threshold=-16, ratio=3.2, attack=0.008, release=0.10)],
                   octave=2),
            _track("piano", "piano", "Pop Electric Piano", "#fbbf24", 0.66, -0.20, _va("fm_epiano"), "piano",
                   [_eq(("highpass", 160, 0, 0.707, "stereo"), ("peak", 360, -1.2, 0.9, "stereo")),
                    _fx("reverb_pro", mode="plate", decay=1.8, lowcut_hz=220, wet=0.20)],
                   octave=4),
            _track("pad", "pad", "Warm Pop Synth Pad", "#818cf8", 0.48, 0.0, _va("warm_polysynth"), "pad",
                   [_eq(("highpass", 200, 0, 0.707, "stereo"), ("peak", 380, -1.5, 0.9, "stereo")),
                    _fx("reverb_pro", mode="hall", decay=2.6, lowcut_hz=240, wet=0.26),
                    _fx("ms_imager", width=1.22, mono_below_hz=180)],
                   octave=4),
            _track("lead", "lead", "Vocal-Range Hook Lead", "#f472b6", 0.64, 0.12, _va("supersaw_lead"), "synth",
                   [_eq(("highpass", 240, 0, 0.707, "stereo"), ("peak", 2800, 1.0, 0.9, "stereo")),
                    _fx("delay_pro", mode="stereo", sync_div="1/8", feedback=0.24, wet=0.18),
                    _fx("reverb_pro", mode="plate", decay=2.0, lowcut_hz=280, wet=0.22)],
                   octave=5),
        ),
        "streaming_balanced", -10.5,
        ("atonal_dissonance", "muddy_vocal_midrange", "unstructured_meandering_melody"),
    ),

    # 17. Ambient
    _pack(
        "ambient",
        "Ambient",
        "cinematic",
        ("ambient electronic", "dark ambient", "space ambient", "drone ambient", "ambient"),
        (60, 90), 74, (4, 4), "C", "lydian",
        "drop2", "straight", "orchestral_perc", "pedal_drone", "legato",
        {
            "intro": ("Imaj7", "Imaj7"),
            "verse": ("Imaj7", "II", "Imaj7", "vi7"),
            "breakdown": ("IVmaj7", "iii7", "II", "Imaj7"),
            "climax": ("Imaj9", "II", "vi7", "IVmaj7"),
            "outro": ("IVmaj7", "Imaj7"),
        },
        (
            ("Horizon Opening", "intro", 1, 0.30, ("bass", "pad")),
            ("Lydian Drift", "verse", 2, 0.48, ("bass", "pad", "strings", "lead")),
            ("Suspended Space", "breakdown", 2, 0.36, ("pad", "strings", "lead")),
            ("Luminous Bloom", "climax", 2, 0.64, ("bass", "pad", "strings", "lead")),
            ("Dissolve", "outro", 1, 0.28, ("bass", "pad")),
        ),
        (
            _track("bass", "bass", "Deep Pedal Sub", "#7c3aed", 0.68, 0.0, _va("analog_sub"), "bass",
                   [_eq(("highpass", 24, 0, 0.707, "stereo"), ("lowpass", 220, 0, 0.707, "stereo")),
                    _fx("reverb_pro", mode="hall", decay=4.0, lowcut_hz=140, wet=0.20)],
                   octave=2),
            _track("pad", "pad", "Evolving Obsidian Pad", "#6366f1", 0.60, -0.10, _va("obsidian_pad"), "pad",
                   [_eq(("highpass", 150, 0, 0.707, "stereo"), ("lowpass", 5200, 0, 0.707, "stereo")),
                    _fx("reverb_pro", mode="shimmer", decay=6.5, predelay_ms=35, lowcut_hz=200, wet=0.48),
                    _fx("ms_imager", width=1.4, mono_below_hz=180)],
                   octave=3),
            _track("strings", "strings", "Shimmer Air Strings", "#38bdf8", 0.50, 0.14, _va("shimmer_strings"), "strings",
                   [_eq(("highpass", 200, 0, 0.707, "stereo"), ("highshelf", 8000, 1.0, 0.707, "stereo")),
                    _fx("reverb_pro", mode="shimmer", decay=6.0, predelay_ms=40, lowcut_hz=240, wet=0.50),
                    _fx("ms_imager", width=1.35, mono_below_hz=200)],
                   octave=4),
            _track("lead", "lead", "Crystalline Bell Motif", "#2dd4bf", 0.52, -0.22, _va("fm_bell"), "arp",
                   [_eq(("highpass", 320, 0, 0.707, "stereo"), ("peak", 3200, 0.8, 0.8, "stereo")),
                    _fx("delay_pro", mode="ping_pong", sync_div="1/4d", feedback=0.46, wet=0.38),
                    _fx("reverb_pro", mode="shimmer", decay=5.5, lowcut_hz=300, wet=0.45)],
                   octave=5),
        ),
        "orchestral_wide", -18.0,
        ("four_on_the_floor_kick", "aggressive_snare_backbeat", "harsh_compression"),
    ),

    # 18. Cinematic
    _pack(
        "cinematic",
        "Cinematic",
        "cinematic",
        ("hybrid orchestral", "film score", "epic score", "trailer music", "soundtrack", "cinematic"),
        (72, 116), 94, (4, 4), "D", "minor",
        "orchestral_divisi", "straight", "orchestral_perc", "orchestral_arco", "legato",
        {
            "intro": ("i", "VI"),
            "verse": ("i", "VI", "III", "VII"),
            "pre_chorus": ("iv", "VI", "VII", "V"),
            "climax": ("i", "VI", "III", "V"),
            "breakdown": ("VI", "iv", "i", "V"),
            "outro": ("iv", "i"),
        },
        (
            ("Tension Opening", "intro", 1, 0.42, ("arp", "strings")),
            ("Ostinato Pulse", "verse", 2, 0.70, ("drums", "bass", "arp", "strings")),
            ("Trailer Build", "pre_chorus", 1, 0.84, ("drums", "bass", "arp", "strings", "brass")),
            ("Epic Climax", "climax", 2, 1.00, ("drums", "bass", "arp", "strings", "brass")),
            ("Reflective Break", "breakdown", 1, 0.46, ("strings", "arp")),
            ("Final Impact Outro", "outro", 1, 0.50, ("bass", "strings", "brass")),
        ),
        (
            _track("drums", "drums", "Taiko & Epic Percussion", "#ef4444", 0.90, 0.0, _gm(48), "drums",
                   [_eq(("highpass", 28, 0, 0.707, "stereo"), ("lowshelf", 65, 1.8, 0.8, "stereo")),
                    _fx("comp_pro", mode="vca", threshold=-14, ratio=2.8, attack=0.015, release=0.14, makeup_db=1.2),
                    _fx("reverb_pro", mode="hall", decay=3.2, predelay_ms=26, lowcut_hz=120, wet=0.30)],
                   channel=9),
            _track("bass", "bass", "Hybrid Sub & Low Brass", "#7c3aed", 0.80, 0.0, _va("reese_dark"), "bass",
                   [_eq(("highpass", 28, 0, 0.707, "stereo"), ("lowpass", 420, 0, 0.707, "stereo")),
                    _fx("comp_pro", mode="vca", threshold=-16, ratio=3.0, attack=0.01, release=0.14)],
                   octave=2),
            _track("arp", "arp", "Spiccato Cello Ostinato", "#f59e0b", 0.68, -0.18, _va("dark_cello_va"), "strings",
                   [_eq(("highpass", 110, 0, 0.707, "stereo"), ("peak", 1200, 1.0, 0.9, "stereo")),
                    _fx("comp_pro", mode="vca", threshold=-16, ratio=2.2, attack=0.012, release=0.12),
                    _fx("reverb_pro", mode="hall", decay=2.4, lowcut_hz=160, wet=0.24)],
                   octave=3, arp_pattern="up"),
            _track("strings", "strings", "Epic Legato Strings", "#38bdf8", 0.66, 0.14, _va("shimmer_strings"), "strings",
                   [_eq(("highpass", 160, 0, 0.707, "stereo"), ("highshelf", 8000, 1.0, 0.707, "stereo")),
                    _fx("reverb_pro", mode="hall", decay=3.6, predelay_ms=30, lowcut_hz=200, wet=0.36),
                    _fx("ms_imager", width=1.35, mono_below_hz=180)],
                   octave=4),
            _track("brass", "brass", "Braaam Brass Section", "#fb923c", 0.72, 0.0, _va("brass_stab"), "pad",
                   [_eq(("highpass", 80, 0, 0.707, "stereo"), ("peak", 900, 1.2, 0.9, "stereo")),
                    _fx("saturator_os", mode="tube", drive=2.2, tone=7000, wet=0.24),
                    _fx("reverb_pro", mode="hall", decay=3.5, predelay_ms=32, lowcut_hz=140, wet=0.34)],
                   octave=3),
        ),
        "orchestral_wide", -14.0,
        ("four_on_the_floor_house_kick", "club_hi_hat_chatter", "thin_low_end"),
    ),

    # 19. Experimental (odd meter 5/4 default, 7/8 supported via prompt/meter!)
    _pack(
        "experimental",
        "Experimental",
        "experimental",
        ("experimental", "avant garde", "idm", "glitch", "polyrhythm", "odd meter", "math rock"),
        (90, 145), 112, (5, 4), "F#", "lydian_dominant",
        "drop2", "odd_5_4", "odd_meter", "acid_303", "staccato",
        {
            "intro": ("I7#11", "II7"),
            "verse": ("I7#11", "II7", "bVII7", "I7#11"),
            "breakdown": ("IVmaj7", "bVIaug", "II7", "I7#11"),
            "climax": ("I7#11", "bVII7", "II7", "bVIaug"),
            "outro": ("II7", "I7#11"),
        },
        (
            ("Polyrhythm Opening", "intro", 1, 0.45, ("drums", "lead", "pad")),
            ("Odd-Meter Groove", "verse", 2, 0.76, ("drums", "bass", "chord", "lead")),
            ("Harmonic Drift", "breakdown", 1, 0.48, ("chord", "lead", "pad")),
            ("Euclidean Climax", "climax", 2, 0.92, ("drums", "bass", "chord", "lead", "pad")),
            ("Deconstruct Outro", "outro", 2, 0.44, ("drums", "lead", "pad")),
        ),
        (
            _track("drums", "drums", "Drums - Euclidean Kit", "#f87171", 0.88, 0.0, _gm(24), "drums",
                   [_eq(("highpass", 32, 0, 0.707, "stereo"), ("peak", 2500, 1.0, 1.0, "stereo")),
                    _fx("bitcrusher_pro", bits=10, downsample=2, jitter=0.15, wet=0.22),
                    _fx("comp_pro", mode="fet", threshold=-15, ratio=3.0, attack=0.008, release=0.09)],
                   channel=9),
            _track("bass", "bass", "Acid Poly Bass", "#a78bfa", 0.78, 0.0, _va("acid_303"), "bass",
                   [_eq(("highpass", 32, 0, 0.707, "stereo"), ("lowpass", 1400, 0, 0.707, "stereo")),
                    _fx("saturator_os", mode="triode", drive=2.6, tone=8000, wet=0.26),
                    _fx("comp_pro", mode="vca", threshold=-16, ratio=3.2, attack=0.006, release=0.10)],
                   octave=2),
            _track("chord", "chord", "Quartal Glass Plucks", "#38bdf8", 0.60, -0.26, _va("glass_pluck"), "arp",
                   [_eq(("highpass", 220, 0, 0.707, "stereo"), ("highshelf", 7000, 1.0, 0.707, "stereo")),
                    _fx("mod_fx", mode="flanger", rate=0.45, depth=0.40, feedback=0.35, wet=0.30),
                    _fx("reverb_pro", mode="plate", decay=2.4, lowcut_hz=260, wet=0.26)],
                   octave=4),
            _track("lead", "lead", "FM Bell Geometry", "#2dd4bf", 0.64, 0.24, _va("fm_bell"), "arp",
                   [_eq(("highpass", 280, 0, 0.707, "stereo"), ("peak", 3000, 1.0, 0.9, "stereo")),
                    _fx("delay_pro", mode="ping_pong", sync_div="1/8t", feedback=0.42, wet=0.32),
                    _fx("reverb_pro", mode="shimmer", decay=3.6, lowcut_hz=300, wet=0.30)],
                   octave=5),
            _track("pad", "pad", "Spectral Drone Pad", "#818cf8", 0.44, 0.0, _va("obsidian_pad"), "pad",
                   [_eq(("highpass", 200, 0, 0.707, "stereo"), ("lowpass", 4200, 0, 0.707, "stereo")),
                    _fx("reverb_pro", mode="shimmer", decay=4.8, lowcut_hz=240, wet=0.40),
                    _fx("ms_imager", width=1.35, mono_below_hz=200)],
                   octave=3),
        ),
        "streaming_balanced", -12.0,
        ("predictable_4x4_loop", "generic_pop_cadence", "static_dynamics"),
    ),
)


GENRE_PACKS: dict[str, dict[str, Any]] = {pack["id"]: pack for pack in _PACK_LIST}


def _normalize_prompt(prompt: str) -> str:
    text = str(prompt or "").lower().replace("&", " and ")
    text = re.sub(r"[_\-]", " ", text)
    return " ".join(text.split())


def _compile_keyword_table() -> tuple[tuple[str, re.Pattern[str], int, int], ...]:
    rows: list[tuple[str, re.Pattern[str], int, int]] = []
    seen: set[tuple[str, str]] = set()
    for order_idx, pack in enumerate(_PACK_LIST):
        gid = pack["id"]
        phrases = [gid.replace("_", " "), *pack["keywords"]]
        for phrase in phrases:
            norm = _normalize_prompt(phrase)
            if not norm or (gid, norm) in seen:
                continue
            seen.add((gid, norm))
            word_count = len(norm.split())
            pat = re.compile(rf"\b{re.escape(norm)}\b")
            rows.append((gid, pat, word_count, order_idx))
    # Sort longest multi-word phrases first; tie-break by character length then catalog order.
    rows.sort(key=lambda r: (-r[2], -len(r[1].pattern), r[3]))
    return tuple(rows)


_KEYWORD_TABLE = _compile_keyword_table()
_METER_RE = re.compile(r"\b(\d{1,2})\s*/\s*(2|4|8|16)\b")


def get_genre(genre_id: str) -> dict[str, Any]:
    """Return a deep copy of a genre pack by ID, or raise KeyError."""
    if not isinstance(genre_id, str):
        raise KeyError(f"Unknown genre {genre_id!r}")
    key = genre_id.strip().lower()
    if key not in GENRE_PACKS:
        raise KeyError(f"Unknown genre {genre_id!r}")
    return deepcopy(GENRE_PACKS[key])


def match_genre_from_prompt(prompt: str) -> str | None:
    """Match a free-text prompt to one of the 19 genre IDs using whole-word specificity ranking.

    Multi-word genre phrases (e.g. 'dub techno', 'drum and bass', 'boom bap') outrank
    single-word secondary qualifiers (e.g. 'jazz-tinged deep dub techno' -> 'dub_techno').
    Equal-specificity ties pick the earliest match in the prompt ('synthwave with a rock edge' -> 'synthwave').
    Lookalike substrings ('metallic', 'warehouse', 'popping', 'Rocko') never match.
    """
    words = _normalize_prompt(prompt)
    if not words:
        return None
    best_score: tuple[int, int, int, int] | None = None
    best_gid: str | None = None
    for gid, pat, word_count, order_idx in _KEYWORD_TABLE:
        m = pat.search(words)
        if not m:
            continue
        # Rank: more words wins; then earliest start position in prompt; then longer phrase; then catalog order.
        score = (-word_count, m.start(), -(m.end() - m.start()), order_idx)
        if best_score is None or score < best_score:
            best_score = score
            best_gid = gid
    return best_gid


def infer_meter_from_prompt(prompt: str) -> tuple[int, int] | None:
    """Infer an explicit time signature (e.g. '3/4', '7/8', '5/4', '6/8', 'waltz') from prompt."""
    text = str(prompt or "")
    m = _METER_RE.search(text)
    if m:
        num, den = int(m.group(1)), int(m.group(2))
        if 1 <= num <= 15 and den in (2, 4, 8, 16):
            return (num, den)
    norm = _normalize_prompt(text)
    if re.search(r"\bwaltz\b", norm):
        return (3, 4)
    if re.search(r"\b(?:compound|jig)\b", norm):
        return (6, 8)
    return None


def list_genres() -> list[dict[str, Any]]:
    """Return compact metadata summaries for all 19 Genre Packs."""
    return [
        {
            "id": p["id"],
            "name": p["name"],
            "family": p["family"],
            "bpm_range": list(p["bpm_range"]),
            "default_bpm": p["default_bpm"],
            "default_meter": list(p["default_meter"]),
            "default_root": p["default_root"],
            "default_scale": p["default_scale"],
            "master_profile": p["master_profile"],
            "target_lufs": p["target_lufs"],
        }
        for p in _PACK_LIST
    ]
