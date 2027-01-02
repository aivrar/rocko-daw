"""Session blueprints, isolated offline renders and atomic take selection."""
from __future__ import annotations

from contextlib import closing, suppress
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time
import uuid

import audio_meter
import automation
import backends
import composer
import db
import fx
import genres
import main
import music_theory as theory
import sample_prep as sp


class ProducerError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


BAR = 4 * automation.PPQ
SECTIONS = ("Intro", "Build", "Groove", "Breakdown", "Peak", "Outro")
GROUPS = ("Drums", "Bass", "Music", "FX")
RETURNS = (("Room Verb", "reverb"), ("Dub Delay", "delay"))
# Track order also determines the arrangement masks below.
PARTS = (
    ("Kick", "Drums", "#f87171", .78, ("eq3", "compressor"), (1, 2, 4, 5)),
    ("Tops", "Drums", "#fbbf24", .49, ("highpass", "eq3"), (0, 1, 2, 4, 5)),
    ("Bass", "Bass", "#a78bfa", .64, ("saturator", "compressor"), (2, 4)),
    ("Motif", "Music", "#38bdf8", .49, ("highpass", "eq3"), (1, 2, 3, 4)),
    ("Texture", "Music", "#2dd4bf", .43, ("highpass", "saturator"), (0, 2, 3, 4, 5)),
    ("Lift", "FX", "#f472b6", .40, ("highpass",), (1, 3)),
    ("Accent", "FX", "#fb923c", .50, ("eq3",), (2, 4)),
)
PART_ROLES = {"Kick": "kick", "Tops": "hats", "Bass": "bass", "Motif": "synth",
              "Texture": "pad", "Lift": "riser", "Accent": "impact"}
PRESET_ROLES = {"industrial_perc": "perc", "sub_rumble": "rumble", "vinyl_foley_air": "fx",
                "phrygian_stab": "chord", "tape_stop_downer": "fx", "metallic_bell_hit": "fx",
                "techno_kick_4x4":"kick", "minimal_hats":"hats", "acid_ostinato":"synth",
                "dark_drone":"pad", "noise_riser":"riser", "sub_impact":"impact", "trap_808_sub":"bass",
                "breakbeat_kit":"perc", "house_clap_shaker":"hats", "reese_bass":"bass", "fm_pluck_arp":"synth",
                "deep_sub_pulse":"bass", "shimmer_pad":"pad", "reverse_cymbal_swell":"riser"}
FOREGROUND_ROLES = frozenset({"synth", "lead", "arp", "chord", "chords", "pad", "motif", "melodic"})
LOW_ROLES = frozenset({"bass", "rumble", "sub"})


def _template(bpm, root, scale, progression, *presets):
    tracks = []
    for (name, group, color, gain, rack, _), preset in zip(PARTS, presets, strict=True):
        sends = []
        if name in ("Tops", "Motif", "Texture", "Accent"):
            sends.append({"bus_id": "reverb", "level": .13, "pre_fader": False})
        if name in ("Motif", "Lift"):
            sends.append({"bus_id": "delay", "level": .23, "pre_fader": False})
        track = {"id": name.lower(), "name": f"{name} - {preset.replace('_', ' ').title()}",
                 "color": color, "gain": gain, "preset": preset, "role": PRESET_ROLES.get(preset, PART_ROLES[name]),
                 "output_bus_id": group,
                 "sends": sends, "fx_chain": [{"type": effect} for effect in rack]}
        if name == "Bass":
            track["sidechain_source_track_id"] = "kick"
        tracks.append(track)
    return {"bpm": bpm, "root": root, "scale": scale, "progression": progression,
            "buses": [{"id": g, "name": f"BUS: {g}"} for g in GROUPS],
            "aux_returns": [{"id": effect, "name": f"AUX: {name}", "fx_chain": [{"type": effect}]}
                            for name, effect in RETURNS], "tracks": tracks, "sections": SECTIONS}


STYLE_TEMPLATES = {
    "dark_minimal_techno": _template(132, "F", "phrygian", "techno_i_bVII_bVI_V",
        "techno_kick_4x4", "minimal_hats", "sub_rumble", "acid_ostinato", "dark_drone",
        "noise_riser", "sub_impact"),
    "dub_techno": _template(124, "D", "minor", "techno_i_bVII_bVI_V",
        "techno_kick_4x4", "minimal_hats", "deep_sub_pulse", "phrygian_stab", "vinyl_foley_air",
        "reverse_cymbal_swell", "metallic_bell_hit"),
    "house": _template(126, "A", "minor", "cinematic_i_VI_III_VII",
        "techno_kick_4x4", "house_clap_shaker", "deep_sub_pulse", "fm_pluck_arp", "shimmer_pad",
        "noise_riser", "tape_stop_downer"),
    "synthwave": _template(104, "E", "minor", "cinematic_i_VI_III_VII",
        "techno_kick_4x4", "house_clap_shaker", "reese_bass", "fm_pluck_arp", "shimmer_pad",
        "reverse_cymbal_swell", "tape_stop_downer"),
    "ambient": _template(80, "C", "major", "ambient_I_iii_vi_IV",
        "sub_impact", "vinyl_foley_air", "deep_sub_pulse", "fm_pluck_arp", "shimmer_pad",
        "reverse_cymbal_swell", "metallic_bell_hit"),
    "cinematic": _template(96, "D", "minor", "cinematic_i_VI_III_VII",
        "sub_impact", "industrial_perc", "reese_bass", "fm_pluck_arp", "dark_drone",
        "noise_riser", "metallic_bell_hit"),
    "trap_808": _template(144, "F#", "minor", "techno_i_bVII_bVI_V",
        "breakbeat_kit", "minimal_hats", "trap_808_sub", "fm_pluck_arp", "dark_drone",
        "reverse_cymbal_swell", "sub_impact"),
}
for _name, _spec in STYLE_TEMPLATES.items():
    _spec["style"] = _name

# Prompts are matched as whole words once "_", "-" and "&" are normalised, so
# "metallic" is not metal, "warehouse" is not house and "Rocko" is not rock.
_STYLE_WORDS = (*((name.replace("_", " "), name) for name in STYLE_TEMPLATES),
                ("trap", "trap_808"), ("techno", "dark_minimal_techno"))
_UNSUPPORTED_GENRE_RE = composer.UNSUPPORTED_GENRE_RE


def _prompt_words(prompt):
    return composer.prompt_words(prompt)


def _prompt_style(prompt):
    """Return the supported genre/style a prompt names, or None when it names none."""
    return genres.match_genre_from_prompt(prompt)


def _refuse_unsupported_genre(prompt):
    unsupported = composer.check_unsupported_genre(prompt)
    if unsupported is not None:
        raise ProducerError("producer.unsupported_style", composer.unsupported_genre_message(unsupported))


def _is_minor_scale(scale: str) -> bool:
    ivs = theory.SCALES[scale]
    return 3 in ivs and 4 not in ivs


def _use_midi_composer(args: dict, style: str) -> bool:
    engine = args.get("engine")
    compose_mode = args.get("compose_mode")
    if engine == "midi_composer" or compose_mode == "midi":
        return True
    if engine == "synth_kit" or compose_mode in ("synth", "synth_kit"):
        if style not in STYLE_TEMPLATES:
            raise ProducerError(
                "producer.unsupported_style",
                f"Style {style!r} requires engine='midi_composer' (synth_kit only covers {', '.join(STYLE_TEMPLATES)})",
            )
        return False
    return style not in STYLE_TEMPLATES


def _parse_synth_meter(args: dict) -> tuple[int, int]:
    try:
        return composer._parse_meter(args.get("meter"), str(args.get("prompt") or ""), (4, 4))
    except composer.ComposerError as exc:
        raise ProducerError("producer.bad_field", str(exc)) from None


def _bar_ticks(meter: tuple[int, int]) -> int:
    num, den = meter
    return num * ((4 * automation.PPQ) // den)


def _integer(args, key, default, low, high):
    value = args.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise ProducerError("producer.bad_field", f"{key} must be an integer in {low}..{high}")
    return value


def _settings(args, proj, *, takes=False):
    prompt = args.get("prompt", "")
    if not isinstance(prompt, str) or len(prompt) > 1000:
        raise ProducerError("producer.bad_field", "prompt must be at most 1000 characters")
    try:
        explicit_style = composer.resolve_explicit_genre(args)
    except composer.ComposerError as exc:
        raise ProducerError(exc.code, str(exc)) from None
    # Takes may go to ACE-Step, which is not limited to the native templates. _takes
    # applies the same refusal once it knows the synth kit will render them.
    if explicit_style is None and not takes:
        _refuse_unsupported_genre(prompt)
    style = explicit_style if explicit_style is not None else (_prompt_style(prompt) or "dark_minimal_techno")
    if not isinstance(style, str) or (style not in STYLE_TEMPLATES and style not in genres.GENRE_PACKS):
        raise ProducerError("producer.bad_field", "Unknown producer style")
    use_midi = (not takes) and _use_midi_composer(args, style)
    if use_midi:
        pack = genres.GENRE_PACKS[style]
        default_root, default_scale, default_bpm = pack["default_root"], pack["default_scale"], pack["default_bpm"]
    else:
        spec = STYLE_TEMPLATES.get(style) or genres.GENRE_PACKS[style]
        default_root = spec.get("root", spec.get("default_root"))
        default_scale = spec.get("scale", spec.get("default_scale"))
        default_bpm = spec.get("bpm", spec.get("default_bpm"))
    root, scale = args.get("root", default_root), args.get("scale", default_scale)
    if not isinstance(root, str) or root not in theory.ROOT_TO_PC or not isinstance(scale, str) or scale not in theory.SCALES:
        raise ProducerError("producer.bad_field", "Unknown root or scale")
    # Preserve the timeline tempo for projects with existing material unless explicitly overridden.
    tempo = proj["bpm"] if takes or proj.get("clips") else default_bpm
    if takes:
        bars = _integer(args, "bars", 4, 2, 16)
    elif use_midi:
        bars = _integer(args, "bars", 32, 4, 256)
    else:
        bars = _integer(args, "bars", 32, 16, 128)
    return {"style": style, "bpm": _integer(args, "bpm", tempo, 20, 320), "root": root, "scale": scale,
            "bars": bars, "use_midi": use_midi}


def _interpret_brief(prompt, style, root, scale):
    words = set(re.findall(r"[a-z]+", prompt.lower()))
    sparse = words & {"minimal", "hypnotic", "sparse", "strip", "clean", "warehouse", "berlin", "driving"} or "less chaos" in prompt.lower()
    rich = words & {"rich", "lush", "melodic", "layered", "orchestral", "dense", "euphoric"}
    dark = words & {"dark", "darker", "brooding", "industrial", "warehouse", "sub", "deep", "hypnotic", "ominous"}
    bright = words & {"bright", "euphoric", "uplifting", "sunny", "shimmer"}
    driving = words & {"driving", "drive", "intense", "relentless", "pounding", "club", "hypnotic"}
    defaults_minimal = style in {"dark_minimal_techno", "hypnotic_techno", "industrial_techno"}
    density = "minimal" if sparse else "dense" if rich else "minimal" if defaults_minimal else "balanced"
    darkness = .9 if dark else .18 if bright else .8 if defaults_minimal else .5
    drive = .92 if driving else .78 if defaults_minimal and not bright else .55
    mode = "pedal" if density == "minimal" or dark else "progressive" if density == "dense" else "modal"
    return {"density": density, "darkness": darkness, "drive": drive, "harmonic_mode": mode,
            "max_foreground_melodies": {"minimal": 1, "balanced": 2, "dense": 3}[density],
            "kick_entry_bar": 5 if drive >= .75 else 1, "root": root, "scale": scale,
            "avoid": ["competing_melodies", "euphoric_chords", "midrange_mud"] if mode == "pedal" else ["midrange_mud"]}


def _brief(args, style, root, scale):
    brief = _interpret_brief(args.get("prompt", ""), style, root, scale)
    limit = _integer(args, "max_foreground_melodies", brief["max_foreground_melodies"], 1, 3)
    brief["max_foreground_melodies"] = min(limit, brief["max_foreground_melodies"])
    return brief


def _provenance(prompt, brief, revisions=()):
    history = [dict(entry,prompt=str(entry.get("prompt", ""))[:80]) for entry in list(revisions)[-12:]]
    return {"generator": "rocko_native", "brief": prompt,
            "voice_budget": brief["max_foreground_melodies"],
            "decisions": [f"{brief['density']} density", f"{brief['harmonic_mode']} harmony",
                          "Kick-locked low end", "Boundary-only transitions"], "revisions": history}


def _part(id_, name, preset, role, gain, mask, rack, template):
    part = deepcopy(template)
    part.update(id=id_, name=f"{name} - {preset.replace('_', ' ').title()}", preset=preset, role=role,
                gain=gain, section_mask=list(mask), fx_chain=fx.normalize(rack))
    return part


def _is_berlin_minimal(style, brief):
    """The Berlin parts, pacing and dark filter moves belong to one style, not to every sparse brief."""
    return style == "dark_minimal_techno" and brief["density"] == "minimal"


def _session_parts(spec, brief):
    tracks = spec["tracks"]
    for item, part in zip(tracks, PARTS):
        item["section_mask"] = list(part[-1])
        if item["role"] == "kick":
            item["section_mask"] = sorted({0,*item["section_mask"]})
        rack = {"highpass": {"frequency": 150}, "eq3": {"mid_gain": -1.5},
                "compressor": {"threshold": -15, "ratio": 2.5}, "saturator": {"wet": .2}}
        item["fx_chain"] = fx.normalize([dict(e, params=rack[e["type"]]) for e in item["fx_chain"]])
    if _is_berlin_minimal(spec["style"], brief):
        kick, tops, bass, motif, texture, lift, accent = tracks
        tracks = [
            _part("kick", "Kick", "techno_kick_4x4", "kick", 1.45, (0,1,2,4,5),
                  [{"type":"eq3", "params":{"mid_gain":-2}}, {"type":"saturator", "params":{"wet":.18}},
                   {"type":"compressor", "params":{"threshold":-14,"ratio":3.5,"attack":.004,"release":.09}}], kick),
            _part("tops", "Tops", "minimal_hats", "hats", .88, (0,1,2,4,5),
                  [{"type":"highpass", "params":{"frequency":420}}], tops),
            _part("bass", "Bass", "sub_rumble", "rumble", 1.25, (0,1,2,4,5),
                  [{"type":"saturator", "params":{"wet":.22}}, {"type":"compressor", "params":{"threshold":-22,"ratio":5.5,"attack":.003,"release":.12}}], bass),
            _part("motif", "Motif", "acid_ostinato", "synth", 1.05, (1,2,3,4,5),
                  [{"type":"highpass", "params":{"frequency":200}}, {"type":"eq3", "params":{"mid_gain":-1.5,"mid_freq":320}}], motif),
            _part("texture", "Texture", "dark_drone", "fx", .68, (0,2,3,4,5),
                  [{"type":"highpass", "params":{"frequency":65}}, {"type":"lowpass", "params":{"frequency":1200, "q":0.85}},
                   {"type":"compressor", "params":{"threshold":-22,"ratio":4,"attack":.005,"release":.16}},
                   {"type":"eq3", "params":{"mid_gain":-3.5,"mid_freq":260}}], {**texture, "sidechain_source_track_id": "kick"}),
            _part("lift", "Lift", "noise_riser", "riser", .68, (1,3), [{"type":"highpass", "params":{"frequency":320}}], lift),
            _part("accent", "Accent", "sub_impact", "impact", .88, (2,4), [{"type":"highpass", "params":{"frequency":130}}], accent),
            _part("perc", "Perc", "industrial_perc", "perc", .85, (2,4), [{"type":"highpass", "params":{"frequency":260}}], tops),
        ]
        for item in tracks:
            item["sends"] = [dict(send, level=round(send["level"] * .65, 3)) for send in item["sends"]]
    elif brief["density"] == "dense":
        tracks[0]["section_mask"] = [0,1,2,4,5]
        tracks[1] = _part("tops", "Tops", "house_clap_shaker", "hats", .52, (0,1,2,4,5), tracks[1]["fx_chain"], tracks[1])
        tracks[2] = _part("bass", "Bass", "deep_sub_pulse", "bass", .62, (0,1,2,4,5), tracks[2]["fx_chain"], tracks[2])
        tracks[3] = _part("motif", "Motif", "fm_pluck_arp", "synth", .53, (0,1,2,3,4,5), tracks[3]["fx_chain"], tracks[3])
        tracks[4] = _part("texture", "Texture", "shimmer_pad", "pad", .45, (0,1,2,3,4,5), tracks[4]["fx_chain"], tracks[4])
        tracks.append(_part("chords", "Chords", "phrygian_stab", "chord", .38, (2,3,4),
                            [{"type":"highpass", "params":{"frequency":170}}, {"type":"eq3"}], tracks[3]))
    foreground = [item for item in tracks if item["role"] in FOREGROUND_ROLES]
    if spec["style"] == "ambient":
        foreground.sort(key=lambda item: item["role"] != "pad")  # A one-voice ambient brief keeps its pad.
    excluded = {item["id"] for item in foreground[brief["max_foreground_melodies"]:]}
    return [item for item in tracks if item["id"] not in excluded]


def _build_midi_session_plan(proj: dict, settings: dict, args: dict) -> dict:
    prompt = args.get("prompt", "")
    seed = args.get("seed", args.get("base_seed"))
    if seed is None:
        seed = int.from_bytes(hashlib.sha256(f"{settings['style']}:{prompt}".encode("utf-8")).digest()[:4], "big")
    try:
        comp = composer.plan_composition(
            settings["style"],
            root=settings["root"],
            scale=settings["scale"],
            bpm=args.get("bpm") if "bpm" in args else (proj["bpm"] if proj.get("clips") else None),
            bars=settings["bars"],
            meter=args.get("meter"),
            prompt=prompt,
            seed=seed,
            max_foreground_melodies=args.get("max_foreground_melodies"),
        )
    except composer.ComposerError as exc:
        raise ProducerError("producer.bad_field", str(exc)) from None

    note_counts: dict[str, int] = {}
    for n in comp["notes"]:
        cid = n["clip_id"]
        note_counts[cid] = note_counts.get(cid, 0) + 1
    compact_clips = [
        {
            "track_id": c["track_id"],
            "start_tick": c["start_tick"],
            "length_ticks": c["length_ticks"],
            "section": c["section"],
            "name": c["name"][:48],
            "note_count": note_counts.get(c["id"], 0),
        }
        for c in comp["clips"]
    ]
    chords = [{"tick": m["tick"], "name": m["name"], "kind": "chord"} for m in comp["chords"][:64]]
    markers = [{"tick": m["tick"], "name": m["name"], "kind": "section"} for m in comp["markers"]]
    tracks = proj.get("tracks", [])
    counts = [len(proj.get(key, [])) for key in ("clips", "audio_refs", "markers")]
    plan = {
        "style": comp["genre"],
        "genre": comp["genre"],
        "engine": "midi_composer",
        "bpm": comp["bpm"],
        "root": comp["root"],
        "scale": comp["scale"],
        "bars": comp["bars"],
        "meter": list(comp["meter"]),
        "master_profile": comp["master_profile"],
        "project_id": proj["id"],
        "revision": proj["revision"],
        "buses": [],
        "aux_returns": [],
        "tracks": comp["tracks"],
        "markers": markers,
        "chords": chords,
        "sections": [
            {"name": s["name"], "section_type": s["section_type"], "start_bar": s["start_bar"], "bars": s["bars"]}
            for s in comp["sections"]
        ],
        "musical_brief": comp["musical_brief"],
        "provenance": comp["provenance"],
        "clips": compact_clips,
        "automation": comp["automation"],
        "preserved_tracks": [],
        "summary": (
            f"{comp['summary']} Keep all {len(tracks)} tracks, {counts[0]} clips, "
            f"{counts[1]} sources and {counts[2]} markers."
        ),
    }
    remaining = 28500 - main._json_size(plan)
    for track in tracks:
        entry = {"id": track["id"], "name": str(track.get("name", ""))[:80]}
        remaining -= main._json_size(entry) + 2
        if remaining < 0 or len(plan["preserved_tracks"]) >= 1024:
            plan["summary"] += " Preserved track list truncated."
            break
        plan["preserved_tracks"].append(entry)
    return plan


def build_session_plan(app_dir: Path, proj: dict, args: dict) -> dict:
    plan = _settings(args, proj)
    if plan.pop("use_midi", False):
        return _build_midi_session_plan(proj, plan, args)
    spec = deepcopy(STYLE_TEMPLATES[plan["style"]])
    bars = plan["bars"]
    brief = _brief(args, plan["style"], plan["root"], plan["scale"])
    minimal = _is_berlin_minimal(plan["style"], brief)
    chord_args = {"root": plan["root"], "scale": plan["scale"], "preset": spec["progression"]}
    if brief["harmonic_mode"] == "pedal":
        chord_args["numerals"] = ["i" if _is_minor_scale(plan["scale"]) else "I"]
    elif brief["harmonic_mode"] == "progressive":
        chord_args["numerals"] = ["i", "VI", "III", "VII"] if _is_minor_scale(plan["scale"]) else ["I", "vi", "IV", "V"]
    chords = theory.generate_progression(chord_args)["chords"]
    parts = _session_parts(spec, brief)
    if minimal:
        # Tight Berlin minimal pacing: transitions every 8-16 bars (64 bars -> 8/8/16/8/16/8).
        intro_b = max(4, bars // 8)
        build_b = max(4, bars // 8)
        groove_b = max(8, bars // 4)
        break_b = max(4, bars // 8)
        outro_b = max(4, bars // 8)
        peak_start = intro_b + build_b + groove_b + break_b
        outro_start = bars - outro_b
        if peak_start < outro_start:
            boundaries = (0, intro_b, intro_b + build_b, intro_b + build_b + groove_b, peak_start, outro_start)
        else:
            boundaries = tuple(bars * part // 8 for part in (0, 1, 2, 4, 5, 7))
    else:
        boundaries = tuple(bars * part // 8 for part in (0,1,2,4,5,7))
    if len(set(boundaries)) != 6 or tuple(sorted(boundaries)) != boundaries:
        boundaries = tuple(bars * part // 8 for part in (0,1,2,4,5,7))
    eff_meter = _parse_synth_meter(args)
    bar_ticks = _bar_ticks(eff_meter)
    ticks = [bar * bar_ticks for bar in (*boundaries, bars)]
    planned_clips = []
    for item in parts:
        for section in item["section_mask"]:
            start, end = ticks[section:section + 2]
            if item["id"] == "kick" or minimal and item["id"] == "bass":
                start = max(start, (brief["kick_entry_bar"] - 1) * bar_ticks)
            if minimal and item["id"] == "perc" and section == 2 and (end - start) >= 12 * bar_ticks:
                # Enter perc halfway through Groove (e.g. bar 25) for an 8-bar kinetic lift.
                start += ((end - start) // (2 * bar_ticks)) * bar_ticks
            if item["id"] == "lift":
                start = max(start, end - bar_ticks)
            if item["id"] == "accent":
                end = min(end, start + bar_ticks)
            if end > start:
                planned_clips.append({"track_id": item["id"], "start_tick": start, "length_ticks": end-start,
                                      "section": section})
    lanes = []
    for key, param, values in (
        ("texture", "lowpass_hz", (950, 1400, 1950, 2600, 2400, 1300, 750) if minimal else (1800, 3600, 11500, 2200, 17000, 7600, 800)),
        ("motif", "lowpass_hz", (950, 1450, 2200, 1900, 3600, 2800, 950) if minimal else (1800, 4200, 9000, 3500, 15000, 8000, 1200)),
        ("motif", "gain_db", (-4, -1.5, 0, -2, 1.5, 0, -5) if minimal else (-10, -6, -2, -10, 0, -3, -12)),
        ("tops", "lowpass_hz", (7500, 9500, 12500, 6500, 14500, 10500, 5500) if minimal else (9000, 13000, 16000, 9000, 19000, 15000, 7000)),
        ("bass", "sidechain_depth", (.72,.72,.78,0,.82,.75,.75) if minimal else (.3,.3,.6,.2,.65,.4,.2)),
    ):
        if key in {item["id"] for item in parts}:
            lanes.append(automation.normalize_lane({"track_id":key, "param":param, "generated":True,
                "points":[{"tick":tick,"value":value,"curve":"step" if param == "sidechain_depth" else "linear"} for tick,value in zip(ticks,values)]}))
    tracks = proj.get("tracks", [])
    counts = [len(proj.get(key, [])) for key in ("clips", "audio_refs", "markers")]
    plan.update(
        project_id=proj["id"], revision=proj["revision"],
        meter=list(eff_meter), bar_ticks=bar_ticks,
        buses=spec["buses"], aux_returns=spec["aux_returns"], tracks=parts,
        markers=[{"tick": tick, "name": name, "kind": "section"} for tick, name in zip(ticks, spec["sections"])],
        chords=[{"tick": bar * bar_ticks, "name": chords[(sum(b <= bar for b in boundaries)-1) % len(chords)]["label"], "kind": "chord"}
                for bar in range(0, bars, 2)],
        musical_brief=brief, provenance=_provenance(args.get("prompt", ""), brief),
        clips=planned_clips, automation=lanes,
        preserved_tracks=[],
        summary=(f"Add {len(parts)} parts, 4 groups and 2 returns over {bars} bars at {plan['bpm']} BPM. "
                 f"Keep all {len(tracks)} tracks, {counts[0]} clips, {counts[1]} sources and {counts[2]} markers."),
    )
    remaining = 29800 - main._json_size(plan)
    for track in tracks:
        entry = {"id": track["id"], "name": str(track.get("name", ""))[:80]}
        remaining -= main._json_size(entry) + 2
        if remaining < 0 or len(plan["preserved_tracks"]) >= 1024:
            plan["summary"] += " Preserved track list truncated."
            break
        plan["preserved_tracks"].append(entry)
    return plan


def _id(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


class _Renders:
    """Run self-committing renderers on a private DB and unique output paths.

    Only selected records reach the live DB. A concurrent edit or replay can
    discard all provisional WAVs without unlinking another session's media.
    """
    def __init__(self, scratch, folder, settings, deadline):
        self.deadline = deadline
        self.con, self.folder, self.settings = scratch, folder, settings
        self.project = {"id": _id("batch"), "bpm": settings["bpm"]}
        scratch.row_factory = sqlite3.Row
        scratch.executescript(db.SCHEMA_SQL)
        scratch.execute("INSERT INTO daw_projects (id, name, bpm, revision, created_at_ns, updated_at_ns) "
                        "VALUES (?, 'Render', ?, 1, 0, 0)",
                        (self.project["id"], settings["bpm"]))
        self.files = set()

    def render(self, seed, *, preset=None, bars=1, variation=False, **options):
        bpm = self.settings["bpm"]
        if preset:
            render = sp.prepare_sample
            render_kwargs = {"deadline": self.deadline} if self.deadline is not None else {}
            options = {"root": self.settings["root"], "scale": self.settings["scale"],
                       "seamless_loop_ms": 40, "loop_crossfade_ms": 40, "fade_in_ms": 0, "fade_out_ms": 0, **options,
                       "synth_preset": preset, "target_bars": bars}
            if variation:
                # Brightness separates takes of deterministic oscillators. Detuning is varispeed
                # here, so it would also change the loop length and drift off the grid.
                options["lowpass_hz"] = 11500 + (seed * 997 % 8200)
        else:
            render = backends.ace_flash_render
            render_kwargs = {"created_files": self.files, "deadline": self.deadline}
        result = render(self.con, self.project, dict(options, seed=seed, bpm=bpm), self.folder, **render_kwargs)
        row = self.con.execute("SELECT record_json FROM daw_records WHERE section='audio_refs' AND id=?",
                               (result["audio_ref_id"],)).fetchone()
        ref = json.loads(row[0])
        path = sp._checked_data_file(self.folder, ref["relative_path"])
        ref.update(id=_id("aref"), seed=seed)
        if preset:
            self.files.add(path)
            ref.update(root=options["root"], scale=options["scale"])
        return ref


def _take_budget(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ProducerError("producer.timeout", "Take generation and scoring exceeded 480 seconds")
    return remaining


def _produce(folder, con, proj, args, builder):
    deadline = time.monotonic() + 480 if builder is _takes else None
    folder = folder.resolve()
    pid = proj["id"]
    args = {"project_id": pid, "action": "generate_takes" if builder is _takes else "commit", **args}
    with db.read_tx(con):
        rev, _, replay = main._check_action(con, args, "producer_session")
        if replay is not None:
            return replay
        if proj["revision"] != rev or args["project_id"] != pid:
            raise ProducerError("daw.revision_conflict", "Project changed before render")
    settings = _settings(args, proj, takes=builder is _takes)
    backends._assert_no_symlinks(folder / "data", folder / "data" / "outputs" / "samples", "samples")
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as scratch:
        batch = _Renders(scratch, folder, settings, deadline)
        keep = set()
        try:
            records, receipt = builder(batch, proj, args)
            published = False

            def publish(con, _):
                nonlocal published
                if builder is _session:
                    con.execute("UPDATE daw_projects SET bpm=? WHERE id=?", (settings["bpm"], pid))
                for section, rows in records.items():
                    for row in rows:
                        if section == "tracks":
                            main._validate_track_record(row)
                        if section == "meta":
                            main._put_record(con, pid, section, row)
                            continue
                        con.execute("INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                                    (pid, section, row["id"], main._record_json(row)))
                if builder is _session:
                    main._sync_timeline_bpm(con, pid, int(settings["bpm"]))
                    main._validate_meta_readback_size(con, pid)
                main._validate_integrity(con, pid)
                if deadline is not None:
                    _take_budget(deadline)
                published = True
                return receipt

            result = main._project_action(con, args, "producer_session", publish)
            # A racing duplicate request returns the other batch's receipt.
            if published:
                keep = {folder / ref["relative_path"] for ref in records["audio_refs"]}
                for ref in records["audio_refs"]:
                    main._warm_preview_cache(folder, folder / ref["relative_path"], ref["sha256"],
                                             deadline=deadline)
            return result
        finally:
            for path in batch.files - keep:
                with suppress(OSError):
                    path.unlink(missing_ok=True)


def _track(tid, name, color, order, kind="audio", gain=.85):
    return dict(id=tid, name=name, kind=kind, voice="audio", color=color, order=order,
                gain=gain, pan=0, mute=False, solo=False)


def _clip(track_id, ref, start, length):
    return dict(id=_id("clip"), kind="audio", track_id=track_id, audio_ref_id=ref["id"],
                relative_path=ref["relative_path"], name=ref["name"], start_tick=start,
                length_ticks=length, gain_db=0, fade_in_ticks=2, fade_out_ticks=5)


def _session(batch, proj, args):
    plan = build_session_plan(batch.folder, proj, args)
    eff_meter = tuple(plan.get("meter") or (4, 4))
    bar_ticks = int(plan.get("bar_ticks") or BAR)
    groups = plan["buses"] + plan["aux_returns"]
    ids = {item["id"]: _id("t") for item in groups + plan["tracks"]}
    tracks, clips, refs, lanes = [], [], [], []
    bus_tracks = []
    order = len(proj["tracks"])
    markers = [automation.validate_marker_record(m, marker_id=_id("mark"))
               for m in plan["markers"] + plan["chords"]]
    brief = plan["musical_brief"]
    provenance = plan["provenance"]
    seed = int.from_bytes(hashlib.sha256(args.get("prompt", "").encode()).digest()[:4], "big")
    for i, item in enumerate(plan["tracks"]):
        key = item["id"]
        tid = ids[key]
        track = _track(tid, item["name"], item["color"], order + len(tracks), gain=item["gain"])
        track.update(output_bus_id=ids[item["output_bus_id"]],
                     sends=[dict(s, bus_id=ids[s["bus_id"]]) for s in item["sends"]],
                     fx_chain=item["fx_chain"], preset=item["preset"], role=item["role"],
                     provenance=provenance)
        if "sidechain_source_track_id" in item:
            track["sidechain_source_track_id"] = ids[item["sidechain_source_track_id"]]
        bars = (4 if key in ("motif", "texture") and brief["density"] == "minimal" and plan["bars"] >= 32
                else 2 if key in ("motif", "texture", "chords", "tops", "perc") and brief["density"] != "balanced"
                else 2 if key in ("motif", "texture") else 1)
        render_bars = bars if bar_ticks == BAR else (bars * bar_ticks / BAR)
        tracks.append(track)
        ref = None
        for placement in (p for p in plan["clips"] if p["track_id"] == key):
            start, length, section = placement["start_tick"], placement["length_ticks"], placement["section"]
            if ref is None:
                # Every part renders in the project key. Moving the whole scale to each
                # chord root would put notes outside it.
                options = {"root": plan["root"], "scale": plan["scale"], "prompt": args.get("prompt", ""), "darkness": brief["darkness"]}
                if brief["density"] != "balanced":
                    options.update(seamless_loop_ms=40, loop_crossfade_ms=40, fade_in_ms=0, fade_out_ms=0)
                    if item["role"] in FOREGROUND_ROLES | {"fx"}:
                        options["lowpass_hz"] = round(12000 - 7000 * brief["darkness"])
                else:
                    # Retain the historical balanced-session edge envelopes. New
                    # brief-driven minimal/dense stems use continuous loop wraps.
                    options.update(seamless_loop_ms=0, loop_crossfade_ms=0, fade_in_ms=1, fade_out_ms=3)
                ref = batch.render((seed + i) % 2**32, preset=item["preset"], role=item["role"], bars=render_bars, **options)
                ref["provenance"] = provenance
                refs.append(ref)
            clip = _clip(tid, ref, start, length)
            sec_gains = (-1.0, 0.0, 1.0, -1.0, 2.0, -1.5) if brief["density"] == "minimal" else (-3, -1, 0, -3, 0, -4)
            clip.update(loop_enabled=length > bars * bar_ticks, loop_length_ticks=bars * bar_ticks,
                        gain_db=sec_gains[section])
            if brief["density"] == "minimal" and key not in ("lift", "accent"):
                clip.update(fade_in_ticks=0, fade_out_ticks=0)
            clips.append(clip)
    for item in groups:
        key = item["id"]
        aux = key not in GROUPS
        track = _track(ids[key], item["name"], "#64748b" if not aux else "#0d9488",
                       order + len(tracks) + len(bus_tracks), "aux" if aux else "bus", 1)
        if aux:
            params = {"wet": 1}
            if key == "delay":
                params["delay_time"] = min(1, 45 / plan["bpm"])
            track["fx_chain"] = fx.normalize([{"type": key, "params": params}])
        bus_tracks.append(track)
    tracks.extend(bus_tracks)
    for lane in plan["automation"]:
        lanes.append(automation.normalize_lane({
            "track_id": ids[lane["track_id"]], "param": lane["param"], "generated": True,
            "points": lane["points"],
        }))
    meta = {"id":"producer", "style":plan["style"], "meter":list(eff_meter), "musical_brief":brief, "provenance":provenance}
    meta_rows = [meta]
    existing_tl = next((r for r in proj.get("meta", []) if r.get("id") == "timeline"), None)
    if eff_meter != (4, 4) or isinstance(existing_tl, dict):
        tl = deepcopy(existing_tl) if isinstance(existing_tl, dict) else {"id": "timeline"}
        tl["id"] = "timeline"
        tl["bpm"] = int(plan["bpm"])
        old_tempos = [p for p in (tl.get("tempo_map") or []) if isinstance(p, dict)]
        origin_t = next((p for p in old_tempos if p.get("tick") == 0), {"tick": 0, "curve": "step"})
        tl["tempo_map"] = [dict(origin_t, bpm=int(plan["bpm"])), *(p for p in old_tempos if p.get("tick") != 0)]
        old_meters = [p for p in (tl.get("meter_map") or []) if isinstance(p, dict)]
        if eff_meter != (4, 4) or old_meters:
            tl["meter_map"] = [
                {"tick": 0, "numerator": int(eff_meter[0]), "denominator": int(eff_meter[1])},
                *(p for p in old_meters if p.get("tick", 0) != 0),
            ]
        meta_rows.append(tl)
    return (dict(tracks=tracks, clips=clips, audio_refs=refs, automation=lanes, markers=markers, meta=meta_rows),
            dict(style=plan["style"], meter=list(eff_meter), bar_ticks=bar_ticks,
                 buses_created=len(plan["buses"]), aux_returns_created=len(plan["aux_returns"]),
                 tracks_created=len(plan["tracks"]), clips_created=len(clips),
                 markers_created=len(markers), summary=plan["summary"], musical_brief=brief, provenance=provenance))


def commit_session_plan(app_dir: Path, con: sqlite3.Connection, proj: dict, args: dict) -> dict:
    settings = _settings(args, proj)
    if settings.get("use_midi"):
        try:
            return composer.commit_composition(
                app_dir, con, proj, {"project_id": proj["id"], "action": "commit", **args}
            )
        except composer.ComposerError as exc:
            code = exc.code if exc.code in ("daw.bad_field", "composer.unsupported_style") else "producer.bad_field"
            raise ProducerError(code, str(exc)) from None
    return _produce(app_dir, con, proj, args, _session)


def _stored_meta(proj):
    return next((record for record in proj.get("meta", []) if record.get("id") == "producer"), {})


def _track_role(track, ref=None):
    ref = ref or {}
    for role in (track.get("role"), ref.get("role"), (ref.get("analysis") or {}).get("predicted_role")):
        if isinstance(role,str) and role and role not in ("other", "unknown", "stem", "unclassified"):
            return role
    words = set(re.findall(r"[a-z]+", str(track.get("name", "")).lower()))
    for candidate in ("kick", "rumble", "bass", "sub", "drums", "hats", "perc", "vocals", "guitar",
                      "piano", "strings", "brass", "woodwinds", "pad", "chord", "arp", "lead", "motif", "synth"):
        if candidate in words:
            return candidate
    return "synth" if track.get("kind") == "midi" else "unclassified"


def _active_clips(proj):
    tracks = {t["id"]: t for t in proj.get("tracks", [])}
    refs = {r["id"]: r for r in proj.get("audio_refs", [])}
    project_end = max(
        ((int(c.get("start_tick") or 0) + int(c.get("length_ticks") or 0))
         for c in proj.get("clips", []) if (c.get("length_ticks") or 0) > 0),
        default=0,
    )
    frozen_ids: set[str] = set()
    for track in proj.get("tracks", []):
        if (track.get("frozen") and track.get("frozen_audio_ref_id")
                and not track.get("mute") and not track.get("muted") and track.get("gain", 1) != 0):
            fref = refs.get(track["frozen_audio_ref_id"])
            frozen_ids.add(track["id"])
            dur_s = float((fref or {}).get("duration_s") or 0.0)
            bpm = max(20, int(proj.get("bpm") or 128))
            ticks = int(round(dur_s * (bpm / 60.0) * automation.PPQ)) if dur_s > 0 else project_end
            if ticks > 0:
                virtual = {
                    "id": f"frozen:{track['id']}",
                    "track_id": track["id"],
                    "audio_ref_id": track["frozen_audio_ref_id"],
                    "start_tick": 0,
                    "length_ticks": ticks,
                    "_frozen_print": True,
                }
                yield virtual, track, _track_role(track, fref)
    for clip in proj.get("clips", []):
        track = tracks.get(clip.get("track_id"))
        if (not track or track["id"] in frozen_ids or track.get("mute") or track.get("muted")
                or track.get("gain", 1) == 0 or clip.get("muted") or not (clip.get("length_ticks") or 0) > 0):
            continue
        if clip.get("start_tick") is None:
            clip["start_tick"] = 0
        yield clip, track, _track_role(track, refs.get(clip.get("audio_ref_id")))


def _current_brief(proj, args):
    meta = _stored_meta(proj)
    old = meta.get("musical_brief", {})
    style = args.get("style", meta.get("style", "dark_minimal_techno"))
    root = args.get("root", old.get("root", "F"))
    scale = args.get("scale", old.get("scale", "phrygian"))
    if (style not in STYLE_TEMPLATES and style not in genres.GENRE_PACKS) or root not in theory.ROOT_TO_PC or scale not in theory.SCALES:
        raise ProducerError("producer.bad_field", "Unknown style, root or scale")
    if not isinstance(args.get("prompt", ""), str) or len(args.get("prompt", "")) > 1000:
        raise ProducerError("producer.bad_field", "prompt must be at most 1000 characters")
    if not args.get("prompt") and old:
        brief = dict(old)
        brief["max_foreground_melodies"] = min(brief["max_foreground_melodies"], _integer(args, "max_foreground_melodies", 3, 1, 3))
    else:
        brief = _brief(args, style, root, scale)
    return style, brief


def _has_compressor(track):
    return any(fx.is_compressor(effect.get("type")) and effect.get("enabled", True) for effect in track.get("fx_chain", []))


_NON_MELODIC_BYPASS_PRESETS = frozenset({
    "techno_kick_4x4", "sub_rumble", "minimal_hats", "industrial_perc", "dark_drone",
    "noise_riser", "sub_impact", "breakbeat_kit", "house_clap_shaker", "vinyl_foley_air",
    "metallic_bell_hit", "reverse_cymbal_swell", "tape_stop_downer",
})
_NON_MELODIC_KEY_PRESETS = _NON_MELODIC_BYPASS_PRESETS - {"dark_drone"}
_PITCH_TAG_RE = re.compile(r"^pitch:([+-]?\d+(?:\.\d+)?)st$")


def _is_pitched_bypass(track, role, ref):
    if role not in ("fx", "other", "unclassified"):
        return False
    if track.get("preset") in _NON_MELODIC_BYPASS_PRESETS or (ref or {}).get("synth_preset") in _NON_MELODIC_BYPASS_PRESETS:
        return False
    if float(track.get("gain", 1.0)) <= 0.35:
        return False
    analysis = (ref or {}).get("analysis") or {}
    pred = str(analysis.get("predicted_role") or "")
    key_conf = analysis.get("key_confidence")
    return pred in ("synth", "pad", "chords", "lead", "arp", "full_mix") and (key_conf is not None and float(key_conf) >= 0.55)


def _is_foreground_clip(track, role, ref):
    return (role in FOREGROUND_ROLES) or _is_pitched_bypass(track, role, ref) or (role == "drone" and float(track.get("gain", 1.0)) > 0.55)


def _is_dark_drone_track(track, proj, refs):
    if track.get("preset") == "dark_drone":
        return True
    for clip in proj.get("clips", []):
        if clip.get("track_id") == track["id"]:
            ref = refs.get(clip.get("audio_ref_id"))
            if ref and ref.get("synth_preset") == "dark_drone":
                return True
    return False


def _audition_metrics(proj, brief):
    bars = max(((int(c.get("start_tick") or 0) + c["length_ticks"] + BAR - 1) // BAR
                for c in proj.get("clips", []) if (c.get("length_ticks") or 0) > 0),default=0)
    totals, foreground, low = [0]*bars, [0]*bars, [0]*bars
    events = {}
    active_tracks, kicks, low_tracks = set(), set(), {}
    refs = {r["id"]: r for r in proj.get("audio_refs", [])}
    tracks_by_id = {t["id"]: t for t in proj.get("tracks", [])}
    active = list(_active_clips(proj))
    for _,track,role in active:
        if role == "kick":
            kicks.add(track["id"])
    clashes = [False]*bars
    for clip, track, role in active:
        active_tracks.add(track["id"])
        if role == "kick":
            kicks.add(track["id"])
        elif role in LOW_ROLES:
            low_tracks[track["id"]] = track
        ref = refs.get(clip.get("audio_ref_id"))
        is_fg = _is_foreground_clip(track, role, ref)
        unkeyed = role in LOW_ROLES and (track.get("sidechain_source_track_id") not in kicks or not _has_compressor(track))
        counts = (1, int(is_fg), int(role in LOW_ROLES), int(role == "kick"), int(unkeyed))
        for tick, sign in ((clip["start_tick"],1), (clip["start_tick"]+clip["length_ticks"],-1)):
            event = events.setdefault(tick,[0,0,0,0,0])
            for i, count in enumerate(counts):
                event[i] += sign * count
    state = [0,0,0,0,0]
    previous = 0
    for tick, delta in sorted(events.items()):
        if tick > previous:
            for bar in range(previous // BAR, (tick-1)//BAR+1):
                totals[bar] = max(totals[bar],state[0])
                foreground[bar] = max(foreground[bar],state[1])
                low[bar] = max(low[bar],state[2])
                clashes[bar] = clashes[bar] or (state[3] > 0 and state[4] > 0)
        state = [a+b for a,b in zip(state,delta)]
        previous = tick
    limit = brief["max_foreground_melodies"]
    violations = sum(count > limit for count in foreground)
    missing = [tid for tid,track in low_tracks.items() if kicks and (track.get("sidechain_source_track_id") not in kicks or not _has_compressor(track))]
    competition = sum(count > 1 or clash for count,clash in zip(low,clashes))
    recommendations = []
    if violations:
        recommendations.append("Subtract overlapping foreground clips with revise.")
    if missing:
        recommendations.append("Key low-end compressors from the kick.")
    if competition:
        recommendations.append("Reduce simultaneous bass and rumble layers.")

    # Systemic v1.5.2 audio-quality guardrails: varispeed, bleed-boost, unanalyzed external refs,
    # key/MIDI-scale clashes (including tonal dark_drone), BPM drift, harsh Q/stacked EQ across buses/aux, looped risers.
    proj_bpm = float(proj.get("bpm") or brief.get("bpm") or 128)
    target_root = brief.get("root")
    target_scale = brief.get("scale")
    target_pc = theory.ROOT_TO_PC.get(target_root) if isinstance(target_root, str) else None
    target_ivs = theory.SCALES.get(target_scale) if isinstance(target_scale, str) else None
    target_pcs = {(target_pc + iv) % 12 for iv in target_ivs} if (target_pc is not None and target_ivs) else set()
    target_is_minor = (3 in target_ivs) if target_ivs else False
    notes_by_clip: dict[str, list[dict]] = {}
    for note in proj.get("notes", []):
        cid = note.get("clip_id")
        if cid:
            notes_by_clip.setdefault(cid, []).append(note)

    seen_recs: set[str] = set()
    def add_rec(msg: str) -> None:
        if msg not in seen_recs and len(recommendations) < 24:
            seen_recs.add(msg)
            recommendations.append(msg)

    for clip, track, role in active:
        tname = str(track.get("name") or track["id"])[:48]
        ref = refs.get(clip.get("audio_ref_id"))
        if ref is not None:
            dsp = ref.get("dsp_applied") or []
            is_synth_ref = (ref.get("synth_preset") in sp.SYNTH_PRESETS) and not ref.get("source_audio_ref_id")
            if role not in ("riser", "impact"):
                pitch_tag = None
                for tag in dsp:
                    if tag == "warning:varispeed_tempo_shifted":
                        pitch_tag = pitch_tag or tag
                    else:
                        m = _PITCH_TAG_RE.match(str(tag))
                        if m and abs(float(m.group(1))) >= 0.25:
                            pitch_tag = str(tag)
                if pitch_tag is not None:
                    add_rec(f"Varispeed pitch shift on '{tname}' ({pitch_tag}) drifts off {int(round(proj_bpm))} BPM; regenerate in-key instead.")
            analysis = ref.get("analysis") or {}
            total_gain_db = float(clip.get("gain_db") or 0.0) + 20.0 * math.log10(max(1e-3, float(track.get("gain", 1.0))))
            if not is_synth_ref:
                if not all(k in analysis for k in ("rms_dbfs", "key_confidence", "bpm_confidence")):
                    add_rec(f"Unanalyzed external audio on '{tname}': run media_analyze(save_to_ref=True) so key, tempo, and bleed checks can verify it.")
                if total_gain_db > 16.0:
                    add_rec(f"Excessive gain staging on '{tname}' (+{round(total_gain_db, 1)} dB): normalize cleanly or check for weak bleed source.")
                rms_val = analysis.get("rms_dbfs")
                if ("warning:bleed_gain_capped" in dsp
                        or float(ref.get("bleed_gain_db") or 0.0) >= 14.0
                        or (isinstance(rms_val, (int, float)) and float(rms_val) < -32.0 and total_gain_db > 6.0)):
                    add_rec(f"Weak/bleed source on '{tname}': avoid heavy boost on low-level separation scraps; replace with clean synth or MIDI.")
            pred_role = str(analysis.get("predicted_role") or "")
            is_tonal_preset = ref.get("synth_preset") == "dark_drone" or track.get("preset") == "dark_drone"
            if (target_pcs and (role in FOREGROUND_ROLES | {"drone", "bass"} or is_tonal_preset or _is_pitched_bypass(track, role, ref))
                    and track.get("preset") not in _NON_MELODIC_KEY_PRESETS
                    and ref.get("synth_preset") not in _NON_MELODIC_KEY_PRESETS):
                # Check explicit Synth Kit root/scale metadata first if present.
                ref_root_meta = ref.get("root")
                ref_scale_meta = ref.get("scale")
                if ref_root_meta in theory.ROOT_TO_PC and ref_scale_meta in theory.SCALES:
                    rm_pc = theory.ROOT_TO_PC[ref_root_meta]
                    rm_ivs = theory.SCALES[ref_scale_meta]
                    rm_pcs = {(rm_pc + iv) % 12 for iv in rm_ivs}
                    if len(rm_pcs & target_pcs) < 6 or ((rm_pc == target_pc) and ((3 in rm_ivs) != target_is_minor)):
                        add_rec(f"Key clash on '{tname}': synth stem in {ref_root_meta} {ref_scale_meta} clashes with {target_root} {target_scale}.")
                kr = analysis.get("key_root")
                km = analysis.get("key_mode")
                kc = analysis.get("key_confidence")
                if kr in theory.ROOT_TO_PC and km in theory.SCALES and kc is not None and float(kc) >= 0.55:
                    ref_pc = theory.ROOT_TO_PC[kr]
                    ref_ivs = theory.SCALES[km]
                    ref_pcs = {(ref_pc + iv) % 12 for iv in ref_ivs}
                    tonic_third_clash = (ref_pc == target_pc) and ((3 in ref_ivs) != target_is_minor)
                    if len(ref_pcs & target_pcs) < 6 or tonic_third_clash:
                        add_rec(f"Key clash on '{tname}': detected {kr} {km} clashes with {target_root} {target_scale}.")
            bpm_est = analysis.get("bpm_estimate")
            bpm_conf = analysis.get("bpm_confidence")
            if (not is_synth_ref
                    and isinstance(bpm_est, (int, float)) and float(bpm_est) > 0
                    and bpm_conf is not None and float(bpm_conf) >= 0.30
                    and (role not in ("pad", "drone", "fx", "riser", "impact") or _is_pitched_bypass(track, role, ref))
                    and pred_role not in ("pad", "fx")):
                be = float(bpm_est)
                rel_err = min(abs(be - cand) / cand for cand in (proj_bpm, proj_bpm * 2.0, proj_bpm * 0.5))
                if rel_err > 0.04:
                    add_rec(f"Tempo mismatch on '{tname}': detected {round(be, 1)} BPM vs project {int(round(proj_bpm))} BPM.")
        if (target_pcs and clip.get("kind") == "midi" and track.get("channel") != 9
                and str(track.get("voice") or "").lower() != "drums"
                and role not in ("kick", "hats", "perc", "drums", "riser", "impact")):
            cnotes = notes_by_clip.get(clip["id"], [])
            if cnotes:
                bad = [n for n in cnotes if (int(n.get("pitch", 0)) % 12) not in target_pcs]
                bad_pcs = {int(n.get("pitch", 0)) % 12 for n in bad}
                if bad and (len(bad) / len(cnotes) > 0.05 or len(bad_pcs) >= 2):
                    add_rec(f"Out-of-scale MIDI notes on '{tname}' for {target_root} {target_scale} ({len(bad)}/{len(cnotes)} outside scale).")
        if role == "riser" and clip.get("loop_enabled"):
            loop_len = max(BAR, int(clip.get("loop_length_ticks") or BAR))
            if int(clip.get("length_ticks") or 0) > loop_len:
                add_rec(f"Looped riser on '{tname}': disable loop on risers so sweeps do not repeat back-to-back.")

    # Scan active clip tracks AND active bus/aux tracks; sum stacked mid-EQ boosts so split +3.5/+3.5 boosts cannot bypass.
    inspected_ids = set(active_tracks) | {
        t["id"] for t in proj.get("tracks", [])
        if t.get("kind") in ("bus", "aux") and not t.get("mute") and not t.get("muted") and float(t.get("gain", 1.0)) > 0
    }
    for tid in sorted(inspected_ids):
        track = tracks_by_id.get(tid)
        if not track:
            continue
        tname = str(track.get("name") or tid)[:48]
        harsh = False
        mid_boost_sum = 0.0
        for effect in track.get("fx_chain", []):
            if not effect.get("enabled", True):
                continue
            params = effect.get("params") or {}
            if effect.get("type") == "lowpass" and float(params.get("q", 0.707)) > 1.8:
                harsh = True
            elif effect.get("type") == "eq3" and 700.0 <= float(params.get("mid_freq", 1000.0)) <= 4500.0:
                mg = float(params.get("mid_gain", 0.0))
                if mg > 0.0:
                    mid_boost_sum += mg
        if mid_boost_sum > 3.5:
            harsh = True
        for lane in proj.get("automation", []):
            if lane.get("track_id") == tid and lane.get("enabled", True) and lane.get("param") == "lowpass_q":
                if any(float(pt.get("value", 0.707)) > 1.8 for pt in lane.get("points", [])):
                    harsh = True
        if harsh:
            add_rec(f"Harsh resonance or mid-EQ boost on '{tname}': keep lowpass Q <= 1.8 and total eq3 mid_gain <= +3.5 dB.")

    return {"total_bars":bars, "total_active_tracks":len(active_tracks), "max_simultaneous_clips":max(totals,default=0),
            "max_foreground_concurrency":max(foreground,default=0), "max_foreground_melodies":limit,
            "bars_exceeding_voice_budget":violations, "percent_bars_exceeding_voice_budget":round(100*violations/max(1,bars),3),
            "low_end_competition_bars":competition, "missing_sidechain_compressors":len(missing),
            "simultaneous_clips_per_bar":totals[:256], "foreground_concurrency_per_bar":foreground[:256],
            "bar_metrics_truncated":bars>256, "recommendations":recommendations}


def audition_session(app_dir, proj, args):
    _, brief = _current_brief(proj, args)
    metrics = _audition_metrics(proj, brief)
    if args.get("render_preview") and metrics["total_bars"]:
        import arrangement_render
        import audio_analysis

        bar_seconds = 240/proj["bpm"]
        bars = metrics["total_bars"]
        start_bar = min(max(0, bars-4), max(0, bars//2-2))
        label = _id("audition")
        try:
            rendered = arrangement_render.render_arrangement(app_dir, proj, {"format":"wav", "sample_rate":44100,
                "start_seconds":start_bar*bar_seconds, "end_seconds":min(bars,start_bar+4)*bar_seconds,
                "output_name":label})
            path = sp._checked_data_file(app_dir, rendered["relative_path"])
            try:
                analysis = audio_analysis.analyze_audio_file(path, read_only=True)
                metrics.update(integrated_lufs=analysis["integrated_lufs"], true_peak_dbtp=analysis["true_peak_dbtp"],
                               sub_energy_ratio=analysis["band_energies"]["sub"], low_mid_energy_ratio=analysis["band_energies"]["low_mid"],
                               preview_start_bar=start_bar+1)
                if metrics["low_mid_energy_ratio"] > .35:
                    metrics["recommendations"].append("Reduce energy between 145 and 400 Hz on music layers.")
            finally:
                path.unlink(missing_ok=True)
        except (arrangement_render.ArrangementRenderError, audio_analysis.AudioAnalysisError, sp.SamplePrepError, OSError) as exc:
            metrics["recommendations"].append(f"Preview unavailable: {str(exc)[:160]}")
    return {"project_id":proj["id"], "revision":proj["revision"], "action":"audition", "musical_brief":brief,
            "audition_metrics":metrics}


def _set_effect(track, kind, params):
    rack = deepcopy(track.get("fx_chain", []))
    effect = next((e for e in rack if e.get("type") == kind), None)
    if effect is None:
        if len(rack) >= fx.MAX_CHAIN:
            name = str(track.get("name") or track.get("id"))[:80]
            raise ProducerError("fx.chain_full", f"'{name}' already has {fx.MAX_CHAIN} inserts; remove one before adding a {kind}")
        effect = {"type":kind, "params":{}}
        rack.append(effect)
    effect.setdefault("params", {}).update(params)
    effect.pop("enabled", None)
    track["fx_chain"] = fx.normalize(rack)


def _fit_clip(coverage, clip, limit):
    """Reserve exact intersecting intervals within each bar of a voice budget."""
    start = clip["start_tick"]
    end = start + clip["length_ticks"]
    spans = [(bar,max(start,bar*BAR),min(end,(bar+1)*BAR))
             for bar in range(start//BAR,(end-1)//BAR+1)]
    for bar,left,right in spans:
        events = []
        for old_left,old_right in coverage[bar]:
            if old_left < right and old_right > left:
                events.extend(((max(left,old_left),1),(min(right,old_right),-1)))
        concurrent = 0
        for _,delta in sorted(events):
            concurrent += delta
            if concurrent >= limit:
                return False
    for bar,left,right in spans:
        coverage[bar].append((left,right))
    return True


def _clamp_filter(track, kind, target_freq):
    existing = next((e for e in track.get("fx_chain", []) if e.get("type") == kind and e.get("enabled", True)), None)
    cur = float((existing.get("params") or {}).get("frequency")) if (existing and (existing.get("params") or {}).get("frequency") is not None) else None
    if cur is not None:
        freq = min(cur, target_freq) if kind == "lowpass" else max(cur, target_freq)
    else:
        freq = target_freq
    _set_effect(track, kind, {"frequency": freq})


def revise_session(con, proj, args):
    style, brief = _current_brief(proj, args)
    pid = proj["id"]

    def revise(con, a):
        if proj["revision"] != a["expected_revision"]:
            raise ProducerError("daw.revision_conflict", "Project changed before revision")
        before = _audition_metrics(proj, brief)
        refs = {r["id"]: r for r in proj.get("audio_refs", [])}
        active = list(_active_clips(proj))
        foreground = [(c,t) for c,t,r in active if _is_foreground_clip(t, r, refs.get(c.get("audio_ref_id")))]
        durations = {}
        for clip,track in foreground:
            durations[track["id"]] = durations.get(track["id"],0)+clip["length_ticks"]
        foreground.sort(key=lambda ct: (0 if ct[1].get("preset") in ("acid_ostinato","phrygian_stab") or "motif" in ct[1].get("name", "").lower() else 1,
                                       -durations[ct[1]["id"]], ct[1]["id"], ct[0]["start_tick"], ct[0]["id"]))
        coverage = [[] for _ in range(before["total_bars"])]
        muted = 0
        for clip,track in foreground:
            if not _fit_clip(coverage,clip,brief["max_foreground_melodies"]):
                if clip.get("_frozen_print"):
                    track["mute"] = True
                    main._put_record(con,pid,"tracks",track)
                else:
                    clip["muted"] = True
                    main._put_record(con,pid,"clips",clip)
                muted += 1
        changes = [f"Muted {muted} competing foreground clips"]
        if brief["density"] == "minimal":
            low_coverage = [[] for _ in range(before["total_bars"])]
            lows = [(c,t,r) for c,t,r in active if r in LOW_ROLES]
            lows.sort(key=lambda ctr:(ctr[1].get("preset") not in ("sub_rumble","deep_sub_pulse"),
                                      ctr[2]!="rumble",not bool(ctr[1].get("sidechain_source_track_id")),
                                      -ctr[0]["length_ticks"],ctr[0]["id"]))
            low_muted = 0
            for clip,_,_ in lows:
                if not _fit_clip(low_coverage,clip,1):
                    clip["muted"] = True
                    main._put_record(con,pid,"clips",clip)
                    low_muted += 1
            groove = [(c["start_tick"],c["start_tick"]+c["length_ticks"]) for c,_,r in active if r == "kick"]
            mix_muted = 0
            for clip,_,role in active:
                if role in ("full_mix","unclassified") and any(start < clip["start_tick"]+clip["length_ticks"] and end > clip["start_tick"] for start,end in groove):
                    clip["muted"] = True
                    main._put_record(con,pid,"clips",clip)
                    mix_muted += 1
            muted += low_muted + mix_muted
            if low_muted or mix_muted:
                changes.append(f"Muted {low_muted} redundant low-end and {mix_muted} overlapping unclassified clips")
        kick = next((t for _,t,r in active if r == "kick"),None)
        roles = {t["id"]:r for _,t,r in active}
        for track in proj["tracks"]:
            role = roles.get(track["id"])
            if role in LOW_ROLES and kick:
                track["sidechain_source_track_id"] = kick["id"]
                _set_effect(track,"compressor",{"threshold":-23,"ratio":5,"attack":.003,"release":.13})
                lane = next((item for item in proj.get("automation",[]) if item["track_id"]==track["id"] and item["param"]=="sidechain_depth"),None)
                if lane is None:
                    lane = automation.normalize_lane({"track_id":track["id"],"param":"sidechain_depth","generated":True,"points":[{"tick":0,"value":.76,"curve":"step"}]})
                else:
                    lane["enabled"] = True
                    for point in lane["points"]:
                        point["value"] = max(.65,point["value"])
                main._put_record(con,pid,"automation",automation.normalize_lane(lane))
                track["gain"] = min(1.35,max(.85,track.get("gain",1.15)))
            elif role == "kick" and brief["drive"] >= .75:
                track["gain"] = min(1.55,max(1.15,track.get("gain",1.35)))
            elif brief["darkness"] >= .78 and role in FOREGROUND_ROLES | {"fx","perc","hats","drone"}:
                if _is_dark_drone_track(track, proj, refs) or role == "drone":
                    _clamp_filter(track, "highpass", 65)
                    _clamp_filter(track, "lowpass", 1400)
                    track["gain"] = min(.88, track.get("gain", .68))
                else:
                    _clamp_filter(track, "highpass", 260 if role in {"pad","fx"} else 200)
                    if role in FOREGROUND_ROLES | {"fx"}:
                        _clamp_filter(track, "lowpass", 2400 if role != "pad" else 1600)
                        if role in {"pad","fx"}:
                            track["gain"] = min(.30,track.get("gain",.30))
            else:
                continue
            main._validate_track_record(track)
            main._put_record(con,pid,"tracks",track)
        if kick:
            changes.append("Tightened kick and keyed low-end compression")
        if brief["darkness"] >= .78:
            for lane in proj.get("automation",[]):
                tid = lane["track_id"]
                trec = next((t for t in proj["tracks"] if t["id"] == tid), None)
                is_drone = bool(trec and (_is_dark_drone_track(trec, proj, refs) or roles.get(tid) == "drone"))
                if roles.get(tid) not in FOREGROUND_ROLES | {"fx","drone"} or lane["param"] not in {"lowpass_hz","highpass_hz"}:
                    continue
                for point in lane["points"]:
                    if lane["param"] == "lowpass_hz":
                        point["value"] = min(1400 if is_drone else 2600, point["value"])
                    else:
                        point["value"] = max(65 if is_drone else 200, point["value"])
                main._put_record(con,pid,"automation",automation.normalize_lane(lane))
            changes.append("Darkened music filters and removed low-mid competition")
        main._validate_integrity(con,pid)
        previous = _stored_meta(proj).get("provenance",{}).get("revisions",[])
        entry = {"prompt":a.get("prompt", "")[:80],"revision":proj["revision"]+1,"clips_muted":muted}
        provenance = _provenance(a.get("prompt", ""),brief,[*previous,entry])
        main._put_record(con,pid,"meta",{"id":"producer","style":style,"musical_brief":brief,"provenance":provenance})
        return {"musical_brief":brief,"provenance":provenance,"audition_metrics":_audition_metrics(proj,brief),
                "changes":changes,"clips_muted":muted,"clips_removed":0}

    return main._project_action(con,args,"producer_session",revise)


SUMMARY_FIELDS = ("bpm_estimate", "key_root", "key_mode", "predicted_role", "integrated_lufs", "true_peak_dbtp")
ANALYSIS_SAVE_FIELDS = SUMMARY_FIELDS + ("rms_dbfs", "key_confidence", "bpm_confidence")
METRICS = SUMMARY_FIELDS + ("score", "scoring_mode", "peak_dbfs", "rms_dbfs", "duration_s",
                            "bpm_confidence", "key_confidence", "loop_seam_score", "suggested_bars",
                            "downbeat_offset_s", "sample_rate", "brightness", "zero_crossing_density",
                            "band_energies", "notes", "clap_score")


def analyze(app_dir, ref, prompt="", target_bpm=None, target_key=None, *, read_only=False, deadline=None, context=None):
    rel = str(ref.get("relative_path") or "")
    if rel.replace("\\", "/").startswith("data/renders/"):
        path = main._render_read_path(app_dir, rel)
    else:
        path = sp._checked_data_file(app_dir, ref.get("relative_path"))
    try:
        import audio_analysis
    except ImportError:
        levels = audio_meter.analyze_wav(app_dir, {"wav_path": ref["relative_path"]})
        # Penalize clipping, inaudible material and flattened transients. Only use
        # known source metadata for tempo/key when musical analysis is absent.
        penalty = (abs(levels["integrated_lufs"] + 16) * 2
                   + abs(levels["peak_dbfs"] + 3) + abs(levels["rms_dbfs"] + 19)
                   + (40 if levels["true_peak_dbtp"] >= 0 else 0))
        levels.update(score=round(max(0, 100 - penalty), 3), scoring_mode="meter_fallback",
                      bpm_estimate=ref.get("bpm") or 0, key_root=ref.get("root") or "",
                      key_mode=ref.get("scale") or "", predicted_role=ref.get("role") or "unknown")
    else:
        try:
            levels = audio_analysis.analyze_audio_file(path, prompt=prompt, target_bpm=target_bpm,
                                                       target_key=target_key, app_dir=app_dir,
                                                       read_only=read_only, deadline=deadline, context=context)
            if "score" not in levels or "scoring_mode" not in levels:
                levels.update(audio_analysis.score_candidate(levels, target_bpm, target_key, context=context))
        except audio_analysis.AudioAnalysisError as exc:
            raise ProducerError(exc.code, str(exc)) from exc
    return {k: levels[k] for k in METRICS if k in levels and levels[k] is not None}


def _takes(batch, proj, args):
    deadline = batch.deadline
    settings = batch.settings
    count = _integer(args, "num_takes", 3, 2, 4)
    duration = _integer(args, "duration_seconds", 16, 8, 120)
    start = _integer(args, "start_tick", 0, 0, automation.MAX_TIMELINE_TICK)
    prompt = args.get("prompt", "").strip() or settings["style"].replace("_", " ")
    base = _integer(args, "base_seed", int.from_bytes(hashlib.sha256(prompt.encode()).digest()[:4], "big"),
                    0, 2**32 - 1)
    engine = args.get("engine", "auto")
    if engine == "auto":
        engine = "ace_step" if backends.detect_ace_step(batch.folder)["ready"] else "synth_kit"
    if engine not in ("ace_step", "synth_kit"):
        raise ProducerError("producer.bad_field", "Unknown engine")
    if engine == "synth_kit" and not args.keys() & {"style", "genre", "preset"}:
        _refuse_unsupported_genre(prompt)
    if engine == "synth_kit" and settings["style"] not in STYLE_TEMPLATES and "preset" not in args:
        raise ProducerError(
            "producer.unsupported_style",
            f"Style {settings['style']!r} is not in synth_kit templates ({', '.join(STYLE_TEMPLATES)}); "
            "use plan/commit with engine='midi_composer' or generate_takes with engine='ace_step'.",
        )
    parts = STYLE_TEMPLATES.get(settings["style"], STYLE_TEMPLATES["dark_minimal_techno"])["tracks"]
    tokens = prompt.lower().replace("_", " ").split()
    matching = next((t for t in parts if t["id"] in tokens or t["role"] in tokens), None)
    suggested = (matching or parts[3])["preset"]
    preset = args.get("preset", suggested)
    if engine == "synth_kit" and (not isinstance(preset, str) or preset not in sp.SYNTH_PRESETS):
        raise ProducerError("producer.bad_field", "Unknown synth preset")
    tracks = []
    tid = args.get("target_track_id")
    if tid is None:
        tid = _id("t")
        tracks.append(_track(tid, "AI Takes", "#a78bfa", len(proj["tracks"])))
    else:
        target = next((t for t in proj["tracks"] if t["id"] == tid), None)
        if not target or target.get("kind") != "audio" or target.get("frozen"):
            raise ProducerError("producer.bad_target", "Choose an existing unfrozen audio track")
    _, brief = _current_brief(proj, args)
    if args.get("target_track_id"):
        ref_ids = {c.get("audio_ref_id") for c in proj.get("clips",[]) if c.get("track_id") == tid}
        target_ref = next((r for r in proj.get("audio_refs",[]) if r["id"] in ref_ids),None)
        role = _track_role(target,target_ref)
    elif engine == "synth_kit":
        role = PRESET_ROLES.get(preset)
    else:
        role = matching["role"] if matching else None
    if engine == "synth_kit" and (role is None or role == "unclassified" or not args.get("target_track_id")):
        role = PRESET_ROLES.get(preset, role)
    if tracks and role:
        tracks[0]["role"] = role
    eff_meter = _parse_synth_meter(args)
    bar_ticks = _bar_ticks(eff_meter)
    take_ticks = settings["bars"] * bar_ticks if engine == "synth_kit" else round(duration * settings["bpm"] * automation.PPQ / 60)
    render_take_bars = settings["bars"] if bar_ticks == BAR else (settings["bars"] * bar_ticks / BAR)
    context = {"role":role,"density":brief["density"],"avoid_sub_mud":True,
               "existing_roles":sorted({r for c,t,r in _active_clips(proj) if t["id"] != tid
                   and c["start_tick"] < start + take_ticks and c["start_tick"]+c["length_ticks"] > start})}
    group = _id("takes")
    ranked, errors = [], []
    # C1 scores major and minor. Match the mode's third for modal targets.
    mode = "minor" if _is_minor_scale(settings["scale"]) else "major"
    target_key = f"{settings['root']} {mode}"
    for i in range(count):
        remaining = _take_budget(deadline)
        if engine == "ace_step" and remaining < 10:
            raise ProducerError("producer.timeout", "Insufficient time for another ACE-Step take")
        seed = (base + i) % 2**32
        try:
            if engine == "synth_kit":
                ref = batch.render(seed, preset=preset, bars=render_take_bars, variation=True)
            else:
                timeout = min(480 // count, int(remaining))
                ref = batch.render(seed, prompt=prompt, duration_seconds=duration, timeout_seconds=timeout)
            _take_budget(deadline)
            # Unknown ACE-Step full-track intents have no requested instrument role.
            scoring_options = {"context":context} if role or _stored_meta(proj) else {}
            metrics = analyze(batch.folder, ref, prompt, settings["bpm"], target_key, deadline=deadline, **scoring_options)
            _take_budget(deadline)
            ref.update(take_group_id=group, analysis=metrics)
            candidate = {k: metrics[k] for k in (*SUMMARY_FIELDS[:-1], "score", "scoring_mode")}
            candidate.update(seed=seed, audio_ref_id=ref["id"], relative_path=ref["relative_path"])
            ranked.append((candidate, ref))
        except (backends.BackendError, sp.SamplePrepError, audio_meter.AudioMeterError, ProducerError, OSError) as exc:
            _take_budget(deadline)
            errors.append(f"Seed {seed}: {str(exc)[:160]}")
    if not ranked:
        raise ProducerError("producer.render_failed", errors[0])
    ranked.sort(key=lambda pair: -pair[0]["score"])
    for rank, (candidate, ref) in enumerate(ranked, 1):
        candidate["rank"] = ref["rank"] = rank
    best = ranked[0][1]
    length = max(1, round(best["duration_s"] * proj["bpm"] * automation.PPQ / 60))
    clip = _clip(tid, best, start, length)
    clip.update(take_group_id=group, name="AI Take", loop_enabled=False)
    clips = [clip]
    seen_hashes = {best.get("sha256")} if best.get("sha256") else set()
    alt_clip_ids = []
    for _, ref in ranked[1:]:
        digest = ref.get("sha256")
        if digest and digest in seen_hashes:
            continue
        if digest:
            seen_hashes.add(digest)
        alt_clip = _clip(tid, ref, start, length)
        alt_clip.update(
            take_group_id=group,
            name=f"AI Take {ref['rank']}",
            loop_enabled=False,
            muted=True,
        )
        clips.append(alt_clip)
        alt_clip_ids.append(alt_clip["id"])
    receipt = dict(take_group_id=group, track_id=tid, active_clip_id=clip["id"], engine_used=engine,
                   candidates=[c for c, _ in ranked], alt_clip_ids=alt_clip_ids)
    if errors:
        receipt["errors"] = errors
    return dict(tracks=tracks, clips=clips, audio_refs=[r for _, r in ranked]), receipt


def generate_and_rank_takes(app_dir: Path, con: sqlite3.Connection, proj: dict, args: dict) -> dict:
    return _produce(app_dir, con, proj, args, _takes)


def promote_take(con: sqlite3.Connection, proj: dict, args: dict) -> dict:
    args = {"project_id": proj["id"], "action": "promote_take", **args}

    def promote(con, a):
        if proj["id"] != a["project_id"] or proj["revision"] != a["expected_revision"]:
            raise ProducerError("daw.revision_conflict", "Project changed before promotion")
        ref = next((r for r in proj["audio_refs"] if r["id"] == a.get("audio_ref_id")), None)
        if not ref or not ref.get("take_group_id"):
            raise ProducerError("producer.bad_take", "Choose an existing take audio_ref_id")
        group = ref["take_group_id"]
        matches = [c for c in proj["clips"] if c.get("take_group_id") == group
                   and ("active_clip_id" not in a or c["id"] == a["active_clip_id"])
                   and ("track_id" not in a or c["track_id"] == a["track_id"])]
        if "active_clip_id" not in a and len(matches) > 1:
            active_matches = [c for c in matches if not c.get("muted")]
            if len(active_matches) == 1:
                matches = active_matches
        if not (a.get("active_clip_id") or a.get("track_id")) or len(matches) != 1:
            raise ProducerError("producer.bad_take", "Identify one active clip in the same take group")
        prev_clip = matches[0]
        prev_ref_id = prev_clip.get("audio_ref_id")
        prev_rel_path = prev_clip.get("relative_path")
        clip = dict(prev_clip, audio_ref_id=ref["id"], relative_path=ref["relative_path"])
        main._put_record(con, proj["id"], "clips", clip)

        # Swap the muted alt take clip that held the newly promoted take so it now holds
        # the displaced active take (A/B -> B/A) with zero duplication or recording loss.
        swapped_alt_id = None
        if prev_ref_id and prev_ref_id != ref["id"]:
            alt_match = next(
                (
                    c for c in proj["clips"]
                    if c["id"] != clip["id"]
                    and c.get("take_group_id") == group
                    and c.get("track_id") == clip["track_id"]
                    and c.get("muted")
                    and c.get("audio_ref_id") == ref["id"]
                ),
                None,
            )
            if alt_match is not None:
                prev_ref = next((r for r in proj["audio_refs"] if r["id"] == prev_ref_id), None)
                if prev_ref and prev_ref.get("rank") is not None:
                    alt_name = f"AI Take {prev_ref['rank']}"
                elif prev_ref and prev_ref.get("name"):
                    alt_name = str(prev_ref["name"])
                else:
                    alt_name = str(prev_clip.get("name") or alt_match.get("name") or "AI Take")
                swapped_alt = dict(
                    alt_match,
                    audio_ref_id=prev_ref_id,
                    relative_path=prev_rel_path or (prev_ref.get("relative_path") if prev_ref else alt_match.get("relative_path")),
                    name=alt_name,
                )
                main._put_record(con, proj["id"], "clips", swapped_alt)
                swapped_alt_id = swapped_alt["id"]

        out = dict(active_clip_id=clip["id"], track_id=clip["track_id"],
                   audio_ref_id=ref["id"], take_group_id=group)
        if swapped_alt_id is not None:
            out["swapped_alt_clip_id"] = swapped_alt_id
        return out

    return main._project_action(con, args, "producer_session", promote)


def producer_status(app_dir: Path) -> dict:
    detect = getattr(backends, "detect_all", backends.backend_status)
    status = detect(app_dir)
    engines = [{"name": "synth_kit", "ready": True}, {"name": "midi_composer", "ready": True}]
    items = status.get("backends", status) if isinstance(status, dict) else status
    if isinstance(items, dict):
        items = [dict(entry, backend=key) for key, entry in items.items()]
    for item in items:
        engines.append({"name": item["backend"], "ready": bool(item["ready"])})
    try:
        import separation
    except ImportError:
        separators = ["instant_dsp"]
    else:
        separators = [entry["mode"] for entry in separation.detect_separators(app_dir) if entry["ready"]]
    return dict(
        engines=engines,
        separators=separators,
        styles=list(STYLE_TEMPLATES),
        genres=list(genres.GENRE_PACKS),
        genre_catalog=genres.list_genres(),
    )
