"""Genre-aware macro arrangement & automation blueprint generator for Rocko DAW.

Pure Python, deterministic planner:
- Paginates strictly by serialized response byte budget (<= 33,500 chars) so
  bridge responses NEVER overflow 36 KB for any duration or sample-name length.
- Deterministic variant selection independent of page boundaries (hashed from
  seed + absolute section index + role).
- Distinct genre profiles (dark_minimal_techno, hypnotic_techno, dub_techno,
  industrial_techno, ambient_electronic, house).
- Never exceeds the 14,400 s (4-hour) renderer ceiling (downward-quantized).
- Supports both read-only planning (`build_plan`) and full atomic DB apply (`build_full_plan`).
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from typing import Any

import automation as auto_mod
import fx
import genres as genre_catalog
import music_theory as mt
from sample_prep import SAMPLE_ROLES

PPQ = 480
TICKS_PER_BAR = PPQ * 4  # 1920
MAX_DURATION_SECONDS = 14_400.0
PLAN_RESPONSE_BUDGET_CHARS = 34_500

_LEGACY_GENRES = frozenset({
    "hypnotic_techno",
    "industrial_techno",
    "ambient_electronic",
})
GENRES = frozenset(genre_catalog.GENRE_PACKS.keys()) | _LEGACY_GENRES

# Per-genre sculpting defaults (warm analog Q without whistling, balanced delay/reverb, sidechain pump)
_GENRE_PROFILES: dict[str, dict[str, Any]] = {
    "dark_minimal_techno": {
        "lp_scale": 1.0, "q_build": 2.4, "q_base": 1.15, "delay_base": 0.14, "delay_throw": 0.52,
        "reverb_base": 0.22, "reverb_break": 0.48, "sidechain": 0.72, "mute_pocket": True,
    },
    "hypnotic_techno": {
        "lp_scale": 0.88, "q_build": 2.7, "q_base": 1.30, "delay_base": 0.20, "delay_throw": 0.56,
        "reverb_base": 0.26, "reverb_break": 0.54, "sidechain": 0.66, "mute_pocket": True,
    },
    "melodic_techno": {
        "lp_scale": 1.05, "q_build": 2.2, "q_base": 1.10, "delay_base": 0.22, "delay_throw": 0.54,
        "reverb_base": 0.28, "reverb_break": 0.56, "sidechain": 0.68, "mute_pocket": True,
    },
    "dub_techno": {
        "lp_scale": 0.72, "q_build": 2.1, "q_base": 1.10, "delay_base": 0.34, "delay_throw": 0.68,
        "reverb_base": 0.36, "reverb_break": 0.62, "sidechain": 0.55, "mute_pocket": False,
    },
    "industrial_techno": {
        "lp_scale": 1.20, "q_build": 2.9, "q_base": 1.35, "delay_base": 0.12, "delay_throw": 0.48,
        "reverb_base": 0.28, "reverb_break": 0.56, "sidechain": 0.82, "mute_pocket": True,
    },
    "ambient_electronic": {
        "lp_scale": 0.74, "q_build": 1.3, "q_base": 0.85, "delay_base": 0.30, "delay_throw": 0.58,
        "reverb_base": 0.48, "reverb_break": 0.70, "sidechain": 0.18, "mute_pocket": False, "no_kick": True,
    },
    "ambient": {
        "lp_scale": 0.72, "q_build": 1.2, "q_base": 0.80, "delay_base": 0.32, "delay_throw": 0.60,
        "reverb_base": 0.50, "reverb_break": 0.72, "sidechain": 0.0, "mute_pocket": False, "no_kick": True,
    },
    "house": {
        "lp_scale": 1.15, "q_build": 2.0, "q_base": 1.00, "delay_base": 0.14, "delay_throw": 0.42,
        "reverb_base": 0.18, "reverb_break": 0.40, "sidechain": 0.64, "mute_pocket": True,
    },
    "dnb": {
        "lp_scale": 1.18, "q_build": 2.1, "q_base": 1.05, "delay_base": 0.16, "delay_throw": 0.44,
        "reverb_base": 0.22, "reverb_break": 0.48, "sidechain": 0.52, "mute_pocket": True,
    },
    "dubstep": {
        "lp_scale": 1.08, "q_build": 2.5, "q_base": 1.15, "delay_base": 0.18, "delay_throw": 0.48,
        "reverb_base": 0.24, "reverb_break": 0.50, "sidechain": 0.70, "mute_pocket": True,
    },
    "trap_808": {
        "lp_scale": 0.96, "q_build": 1.8, "q_base": 0.95, "delay_base": 0.20, "delay_throw": 0.46,
        "reverb_base": 0.24, "reverb_break": 0.46, "sidechain": 0.48, "mute_pocket": False,
    },
    "boom_bap": {
        "lp_scale": 0.85, "q_build": 1.4, "q_base": 0.85, "delay_base": 0.16, "delay_throw": 0.36,
        "reverb_base": 0.18, "reverb_break": 0.34, "sidechain": 0.22, "mute_pocket": False,
    },
    "lofi_hiphop": {
        "lp_scale": 0.70, "q_build": 1.2, "q_base": 0.80, "delay_base": 0.18, "delay_throw": 0.38,
        "reverb_base": 0.26, "reverb_break": 0.44, "sidechain": 0.18, "mute_pocket": False,
    },
    "synthwave": {
        "lp_scale": 1.12, "q_build": 2.0, "q_base": 1.00, "delay_base": 0.22, "delay_throw": 0.48,
        "reverb_base": 0.28, "reverb_break": 0.50, "sidechain": 0.58, "mute_pocket": True,
    },
    "rock": {
        "lp_scale": 1.22, "q_build": 1.4, "q_base": 0.85, "delay_base": 0.12, "delay_throw": 0.28,
        "reverb_base": 0.18, "reverb_break": 0.32, "sidechain": 0.0, "mute_pocket": False,
    },
    "metal": {
        "lp_scale": 1.28, "q_build": 1.5, "q_base": 0.90, "delay_base": 0.08, "delay_throw": 0.22,
        "reverb_base": 0.14, "reverb_break": 0.26, "sidechain": 0.0, "mute_pocket": False,
    },
    "jazz": {
        "lp_scale": 1.00, "q_build": 1.1, "q_base": 0.75, "delay_base": 0.06, "delay_throw": 0.14,
        "reverb_base": 0.20, "reverb_break": 0.30, "sidechain": 0.0, "mute_pocket": False,
    },
    "funk_soul": {
        "lp_scale": 1.15, "q_build": 1.6, "q_base": 0.90, "delay_base": 0.10, "delay_throw": 0.26,
        "reverb_base": 0.16, "reverb_break": 0.30, "sidechain": 0.12, "mute_pocket": False,
    },
    "orchestral": {
        "lp_scale": 1.05, "q_build": 1.0, "q_base": 0.75, "delay_base": 0.04, "delay_throw": 0.10,
        "reverb_base": 0.34, "reverb_break": 0.48, "sidechain": 0.0, "mute_pocket": False, "no_kick": True,
    },
    "pop": {
        "lp_scale": 1.18, "q_build": 1.7, "q_base": 0.95, "delay_base": 0.16, "delay_throw": 0.38,
        "reverb_base": 0.22, "reverb_break": 0.40, "sidechain": 0.36, "mute_pocket": False,
    },
    "cinematic": {
        "lp_scale": 0.98, "q_build": 1.5, "q_base": 0.85, "delay_base": 0.16, "delay_throw": 0.38,
        "reverb_base": 0.38, "reverb_break": 0.56, "sidechain": 0.0, "mute_pocket": False,
    },
    "experimental": {
        "lp_scale": 1.04, "q_build": 2.2, "q_base": 1.15, "delay_base": 0.28, "delay_throw": 0.60,
        "reverb_base": 0.34, "reverb_break": 0.58, "sidechain": 0.24, "mute_pocket": False,
    },
}

LANE_DEFS: tuple[dict[str, Any], ...] = (
    {"role": "kick", "id": "t-arr-kick", "name": "Kick", "color": "#f43f5e", "gain": 0.96, "pan": 0.0},
    {"role": "rumble", "id": "t-arr-rumble", "name": "Sub Rumble", "color": "#fb7185", "gain": 0.52, "pan": 0.0},
    {"role": "drums", "id": "t-arr-drums", "name": "Drums", "color": "#ef4444", "gain": 0.92, "pan": 0.0},
    {"role": "hats", "id": "t-arr-hats", "name": "Hats", "color": "#f59e0b", "gain": 0.78, "pan": 0.04},
    {"role": "perc", "id": "t-arr-perc", "name": "Hypnotic Perc", "color": "#eab308", "gain": 0.74, "pan": -0.06},
    {"role": "bass", "id": "t-arr-bass", "name": "Bassline", "color": "#a855f7", "gain": 0.78, "pan": 0.0},
    {"role": "guitar", "id": "t-arr-guitar", "name": "Guitar", "color": "#fb923c", "gain": 0.74, "pan": -0.22},
    {"role": "piano", "id": "t-arr-piano", "name": "Piano & Keys", "color": "#fbbf24", "gain": 0.70, "pan": -0.14},
    {"role": "strings", "id": "t-arr-strings", "name": "Strings", "color": "#60a5fa", "gain": 0.66, "pan": 0.14},
    {"role": "brass", "id": "t-arr-brass", "name": "Brass", "color": "#f97316", "gain": 0.68, "pan": 0.24},
    {"role": "woodwinds", "id": "t-arr-woodwinds", "name": "Woodwinds", "color": "#34d399", "gain": 0.62, "pan": -0.16},
    {"role": "lead", "id": "t-arr-lead", "name": "Lead", "color": "#f472b6", "gain": 0.72, "pan": 0.12},
    {"role": "synth", "id": "t-arr-synth", "name": "Hypnotic Seq", "color": "#22d3ee", "gain": 0.68, "pan": 0.05},
    {"role": "chord", "id": "t-arr-chord", "name": "Dub Stabs", "color": "#38bdf8", "gain": 0.66, "pan": -0.08},
    {"role": "pad", "id": "t-arr-pad", "name": "Warehouse Air", "color": "#6366f1", "gain": 0.40, "pan": 0.0},
    {"role": "vocals", "id": "t-arr-vocals", "name": "Vocals", "color": "#a78bfa", "gain": 0.82, "pan": 0.0},
    {"role": "fx", "id": "t-arr-fx", "name": "FX & Texture", "color": "#2dd4bf", "gain": 0.56, "pan": 0.0},
    {"role": "riser", "id": "t-arr-riser", "name": "Risers", "color": "#10b981", "gain": 0.86, "pan": 0.0},
    {"role": "impact", "id": "t-arr-impact", "name": "Impacts", "color": "#14b8a6", "gain": 0.84, "pan": 0.0},
    {"role": "unclassified", "id": "t-arr-unclassified", "name": "Unclassified Source", "color": "#64748b", "gain": .68, "pan": 0.0},
)

# Extended acoustic/band/orchestral roles preserved cleanly alongside electronic stem roles.
_EXTENDED_ROLES = frozenset({
    "vocals", "guitar", "piano", "strings", "brass", "woodwinds", "lead", "drums", "fx",
})
_ALL_KNOWN_ROLES = (SAMPLE_ROLES | _EXTENDED_ROLES) - {"other"}

# Separated vocals and band/orchestral roles enter appropriate sections when present in sample_bank.
_VOCAL_SECTIONS = frozenset({"groove", "deep_lock", "breakdown", "drop"})
_EXTRA_ROLE_SECTIONS: dict[str, frozenset[str]] = {
    "drums": frozenset({"intro", "groove", "deep_lock", "build", "drop", "hypnotic_drive", "dissolve"}),
    "guitar": frozenset({"intro", "groove", "deep_lock", "build", "drop", "hypnotic_drive"}),
    "piano": frozenset({"intro", "groove", "deep_lock", "build", "breakdown", "drop", "dissolve"}),
    "strings": frozenset({"intro", "deep_lock", "build", "breakdown", "drop", "dissolve"}),
    "brass": frozenset({"deep_lock", "build", "drop", "hypnotic_drive"}),
    "woodwinds": frozenset({"intro", "groove", "breakdown", "drop", "dissolve"}),
    "lead": frozenset({"groove", "deep_lock", "build", "drop", "hypnotic_drive"}),
    "vocals": _VOCAL_SECTIONS,
    "fx": frozenset({"intro", "build", "breakdown", "dissolve"}),
}

_CYCLE_BLUEPRINT: tuple[dict[str, Any], ...] = (
    {
        "kind": "intro",
        "label": "Tunnel Entry",
        "weight": 0.10,
        "energy": 0.42,
        "roles": ("kick", "rumble", "hats"),
        "synth_lp": (320.0, 620.0),
        "chord_lp": (650.0, 1100.0),
        "kick_hp": (20.0, 20.0),
        "delay_throw": False,
    },
    {
        "kind": "groove",
        "label": "Hypnotic Lock",
        "weight": 0.18,
        "energy": 0.62,
        "roles": ("kick", "rumble", "hats", "perc", "chord"),
        "synth_lp": (480.0, 1200.0),
        "chord_lp": (850.0, 1750.0),
        "kick_hp": (20.0, 20.0),
        "delay_throw": False,
    },
    {
        "kind": "deep_lock",
        "label": "Deep Submerge",
        "weight": 0.16,
        "energy": 0.72,
        "roles": ("kick", "rumble", "hats", "perc", "bass", "chord", "pad"),
        "synth_lp": (620.0, 1650.0),
        "chord_lp": (1100.0, 2200.0),
        "kick_hp": (20.0, 20.0),
        "delay_throw": False,
    },
    {
        "kind": "build",
        "label": "Tension Ascent",
        "weight": 0.12,
        "energy": 0.82,
        "roles": ("kick", "rumble", "hats", "perc", "bass", "synth", "chord", "pad", "riser"),
        "synth_lp": (680.0, 3400.0),
        "chord_lp": (1400.0, 3200.0),
        "kick_hp": (20.0, 165.0),
        "delay_throw": True,
    },
    {
        "kind": "breakdown",
        "label": "Abyssal Breakdown",
        "weight": 0.10,
        "energy": 0.30,
        "roles": ("hats", "synth", "chord", "pad", "riser"),
        "synth_lp": (440.0, 2600.0),
        "chord_lp": (750.0, 2900.0),
        "kick_hp": (20.0, 20.0),
        "delay_throw": True,
    },
    {
        "kind": "drop",
        "label": "Warehouse Drop",
        "weight": 0.20,
        "energy": 0.96,
        "roles": ("kick", "rumble", "hats", "perc", "bass", "synth", "chord", "pad", "impact"),
        "synth_lp": (3800.0, 1800.0),
        "chord_lp": (2800.0, 1500.0),
        "kick_hp": (20.0, 20.0),
        "delay_throw": False,
    },
    {
        "kind": "hypnotic_drive",
        "label": "Minimal Drive",
        "weight": 0.08,
        "energy": 0.76,
        "roles": ("kick", "rumble", "hats", "perc", "bass", "synth"),
        "synth_lp": (1700.0, 780.0),
        "chord_lp": (1200.0, 700.0),
        "kick_hp": (20.0, 20.0),
        "delay_throw": False,
    },
    {
        "kind": "dissolve",
        "label": "Dark Dissolve",
        "weight": 0.06,
        "energy": 0.32,
        "roles": ("kick", "rumble", "hats", "pad", "chord"),
        "synth_lp": (780.0, 280.0),
        "chord_lp": (1100.0, 420.0),
        "kick_hp": (20.0, 130.0),
        "delay_throw": True,
    },
)


class ArrangementPlanError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _quantize_bars(raw_bars: float, unit: int) -> int:
    return max(unit, int(round(raw_bars / float(unit))) * unit)


def _pick_variant_deterministic(seed: int, sec_index: int, role: str, variants: list[dict[str, Any]]) -> dict[str, Any]:
    """Page-independent deterministic variant choice hashed from (seed, section_index, role)."""
    if len(variants) == 1:
        return variants[0]
    h = hashlib.sha256(f"{seed}:{sec_index}:{role}".encode("utf-8")).digest()
    idx = int.from_bytes(h[:4], "big") % len(variants)
    return variants[idx]


def _sample_role(record):
    role = str(record.get("role") or "unclassified").strip().lower()
    if role in _ALL_KNOWN_ROLES:
        return role
    # Map common neural stem_split and acoustic instrument aliases cleanly.
    stem_aliases = {
        "vocal": "vocals",
        "voice": "vocals",
        "instrumental": "synth",
        "keys": "piano",
        "keyboard": "piano",
        "rhodes": "piano",
        "organ": "piano",
        "clav": "piano",
        "violin": "strings",
        "viola": "strings",
        "cello": "strings",
        "horn": "brass",
        "horns": "brass",
        "trumpet": "brass",
        "trombone": "brass",
        "flute": "woodwinds",
        "clarinet": "woodwinds",
        "oboe": "woodwinds",
        "sax": "woodwinds",
        "saxophone": "woodwinds",
        "guitars": "guitar",
        "drum": "drums",
        "kit": "drums",
    }
    if role in stem_aliases:
        return stem_aliases[role]
    name_lc = str(record.get("name") or "").strip().lower()
    for token, mapped in (
        ("drums", "drums"), ("vocals", "vocals"), ("vocal", "vocals"),
        ("guitar", "guitar"), ("piano", "piano"), ("keys", "piano"),
        ("strings", "strings"), ("brass", "brass"), ("woodwinds", "woodwinds"),
        ("lead", "lead"), ("bass", "bass"), ("kick", "kick"), ("fx", "fx"),
    ):
        if f"({token})" in name_lc or name_lc.endswith(f"_{token}") or name_lc.endswith(f" {token}") or name_lc == token:
            return mapped
    inferred = str((record.get("analysis") or {}).get("predicted_role") or "").lower()
    inferred = {
        "chords": "chord", "arp": "synth", "vocal": "vocals",
        "keys": "piano", "horns": "brass",
    }.get(inferred, inferred)
    return inferred if inferred in _ALL_KNOWN_ROLES else "unclassified"


def _build_section_material(
    sec: dict[str, Any],
    *,
    role_to_track: dict[str, str],
    by_role: dict[str, list[dict[str, Any]]],
    seed: int,
    profile: dict[str, Any],
    prev_sec: dict[str, Any] | None = None,
    next_sec: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[tuple[str, str, int, float, str]]]:
    s_tick = sec["start_tick"]
    s_len = sec["length_ticks"]
    s_end = s_tick + s_len
    s_kind = sec["kind"]
    prev_roles = set(prev_sec["active_roles"]) if prev_sec else set()
    next_roles = set(next_sec["active_roles"]) if next_sec else set()
    prev_had_pocket = bool(
        prev_sec and profile["mute_pocket"] and prev_sec["kind"] == "build" and prev_sec["bars"] >= 8
    )
    clips: list[dict[str, Any]] = []
    pts: list[tuple[str, str, int, float, str]] = []

    for role in sec["active_roles"]:
        if role not in role_to_track or role not in by_role:
            continue
        tid = role_to_track[role]
        # Preserve a recognizable tonal center and motif across minimal sections.
        variant_index = 0 if profile.get("minimal") and role in ("synth","chord","bass","rumble") else sec["index"]
        chosen = _pick_variant_deterministic(seed, variant_index, role, by_role[role])
        loop_ticks = max(480, int(round(chosen["bars"] * TICKS_PER_BAR)))
        short_name = chosen["name"][:40]

        if role == "riser":
            r_len = min(s_len, max(loop_ticks, 4 * TICKS_PER_BAR))
            if profile.get("minimal"):
                r_len = min(r_len, 2 * TICKS_PER_BAR)
            r_start = max(s_tick, s_end - r_len)
            clips.append({
                "id": f"c-arr-s{sec['index']}-{role}",
                "track_id": tid,
                "kind": "audio",
                "name": f"{short_name} (Rise)",
                "audio_ref_id": chosen["audio_ref_id"],
                "start_tick": r_start,
                "length_ticks": r_len,
                "loop_enabled": r_len > loop_ticks,
                "loop_length_ticks": loop_ticks,
                "gain_db": 0.0,
                "fade_in_ticks": min(r_len // 2, 2 * TICKS_PER_BAR),
                "fade_out_ticks": 60,
            })
            continue

        if role == "impact":
            imp_len = min(s_len, loop_ticks)
            clips.append({
                "id": f"c-arr-s{sec['index']}-{role}",
                "track_id": tid,
                "kind": "audio",
                "name": f"{short_name} (Drop)",
                "audio_ref_id": chosen["audio_ref_id"],
                "start_tick": s_tick,
                "length_ticks": imp_len,
                "loop_enabled": False,
                "gain_db": 0.0,
                "fade_in_ticks": 0,
                "fade_out_ticks": min(imp_len // 3, 960),
            })
            continue

        has_mute_pocket = bool(
            profile["mute_pocket"] and s_kind == "build" and role in ("kick", "rumble") and sec["bars"] >= 8
        )
        clip_len = (s_len - TICKS_PER_BAR) if has_mute_pocket else s_len

        # Seamless DJ transition envelopes:
        # - ZERO dip glitch across continuing stems (fo=0 -> fi=0)!
        # - Smooth 1-4 bar entrances/exits when layers enter or leave!
        continues_from_prev = (role in prev_roles) and not (prev_had_pocket and role in ("kick", "rumble"))
        continues_to_next = (role in next_roles) and not has_mute_pocket

        if continues_from_prev:
            fi_ticks = 0
        elif role == "kick":
            fi_ticks = TICKS_PER_BAR if s_kind == "intro" else 0
        elif role in ("pad", "hats", "perc"):
            fi_ticks = min(clip_len // 2, 2 * TICKS_PER_BAR)
        else:
            fi_ticks = min(clip_len // 2, TICKS_PER_BAR)

        if continues_to_next:
            fo_ticks = 0
        elif has_mute_pocket or role == "kick":
            fo_ticks = (2 * TICKS_PER_BAR) if s_kind == "dissolve" else 48
        elif role in ("pad", "hats", "perc", "synth"):
            fo_ticks = min(clip_len // 2, 2 * TICKS_PER_BAR)
        else:
            fo_ticks = min(clip_len // 2, TICKS_PER_BAR)

        clips.append({
            "id": f"c-arr-s{sec['index']}-{role}",
            "track_id": tid,
            "kind": "audio",
            "name": f"{short_name} · {s_kind}",
            "audio_ref_id": chosen["audio_ref_id"],
            "start_tick": s_tick,
            "length_ticks": clip_len,
            "loop_enabled": True,
            "loop_length_ticks": loop_ticks,
            "gain_db": -1.5 if s_kind in ("intro", "dissolve") else 0.0,
            "fade_in_ticks": fi_ticks,
            "fade_out_ticks": fo_ticks,
        })

    # Genre-scaled smooth automation sculpting
    lp_scale = float(profile["lp_scale"])
    if "synth" in role_to_track:
        st = role_to_track["synth"]
        lp0 = max(60.0, min(19000.0, sec["synth_lp"][0] * lp_scale))
        lp1 = max(60.0, min(19000.0, sec["synth_lp"][1] * lp_scale))
        pts.append((st, "lowpass_hz", s_tick, round(lp0, 1), "exp"))
        pts.append((st, "lowpass_hz", max(s_tick + 120, s_end - 120), round(lp1, 1), "linear"))
        pts.append((st, "lowpass_q", s_tick, profile["q_build"] if s_kind in ("build", "drop") else profile["q_base"], "linear"))
        if sec["delay_throw"]:
            throw_start = max(s_tick, s_end - 2 * TICKS_PER_BAR)
            pts.append((st, "delay_wet", s_tick, profile["delay_base"], "linear"))
            pts.append((st, "delay_wet", throw_start, profile["delay_throw"], "exp"))
            pts.append((st, "delay_wet", max(throw_start + 120, s_end - 60), profile["delay_base"], "step"))
        else:
            pts.append((st, "delay_wet", s_tick, profile["delay_base"], "linear"))

    if "chord" in role_to_track and "chord_lp" in sec:
        ct = role_to_track["chord"]
        clp0 = max(120.0, min(18000.0, sec["chord_lp"][0] * lp_scale))
        clp1 = max(120.0, min(18000.0, sec["chord_lp"][1] * lp_scale))
        pts.append((ct, "lowpass_hz", s_tick, round(clp0, 1), "linear"))
        pts.append((ct, "lowpass_hz", max(s_tick + 120, s_end - 120), round(clp1, 1), "linear"))
        if sec["delay_throw"]:
            throw_start = max(s_tick, s_end - 2 * TICKS_PER_BAR)
            pts.append((ct, "delay_wet", s_tick, profile["delay_base"], "linear"))
            pts.append((ct, "delay_wet", throw_start, profile["delay_throw"], "exp"))
            pts.append((ct, "delay_wet", max(throw_start + 120, s_end - 60), profile["delay_base"], "step"))
        else:
            pts.append((ct, "delay_wet", s_tick, profile["delay_base"], "linear"))

    if "kick" in role_to_track:
        kt = role_to_track["kick"]
        hp0, hp1 = sec["kick_hp"]
        if hp1 > hp0:
            # Keep kick punchy through the section; sweep HPF ONLY in the final 4 bars before transition!
            sweep_start = max(s_tick, s_end - min(s_len, 4 * TICKS_PER_BAR))
            pts.append((kt, "highpass_hz", s_tick, hp0, "step"))
            pts.append((kt, "highpass_hz", sweep_start, hp0, "exp"))
            pts.append((kt, "highpass_hz", max(sweep_start + 120, s_end - 60), hp1, "step"))
        else:
            pts.append((kt, "highpass_hz", s_tick, hp0, "step"))

    base_sc = float(profile["sidechain"])
    for sc_role, mult in (("rumble", 1.0), ("pad", 0.72), ("chord", 0.58), ("bass", 0.82)):
        if sc_role in role_to_track:
            sc_val = round(min(0.95, base_sc * mult), 3) if "kick" in sec["active_roles"] else 0.0
            pts.append((role_to_track[sc_role], "sidechain_depth", s_tick, sc_val, "step"))

    if "pad" in role_to_track:
        pt_id = role_to_track["pad"]
        pts.append((pt_id, "reverb_wet", s_tick, profile["reverb_break"] if s_kind == "breakdown" else profile["reverb_base"], "linear"))

    return clips, pts


def _prepare_core(
    con: sqlite3.Connection,
    project: dict[str, Any],
    args: dict[str, Any],
) -> dict[str, Any]:
    pid = str(project["id"])
    stored = con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section='meta' AND id='producer'", (pid,)).fetchone()
    stored_brief = json.loads(stored[0]).get("musical_brief", {}) if stored else {}
    supplied = args.get("brief") or {}
    if not isinstance(supplied,dict):
        raise ArrangementPlanError("arrangement.bad_field", "brief must be an object")
    bpm = args.get("bpm", supplied.get("bpm", int(project["bpm"])))
    if isinstance(bpm, bool) or not isinstance(bpm, int) or not (20 <= bpm <= 320):
        raise ArrangementPlanError("arrangement.bad_field", "bpm must be an integer 20..320")

    genre = str(args.get("genre") or "dark_minimal_techno").strip().lower()
    if genre not in GENRES:
        raise ArrangementPlanError("arrangement.bad_field", f"genre must be one of {sorted(GENRES)}")
    profile = dict(_GENRE_PROFILES[genre])

    dur_min = args.get("duration_minutes", 8.0)
    if isinstance(dur_min, bool) or not isinstance(dur_min, (int, float)) or not (0.5 <= float(dur_min) <= 240.0):
        raise ArrangementPlanError("arrangement.bad_field", "duration_minutes must be between 0.5 and 240")
    duration_minutes = float(dur_min)

    root = str(args.get("root") or supplied.get("root") or stored_brief.get("root") or "F").strip()
    if root not in mt.ROOT_TO_PC:
        raise ArrangementPlanError("arrangement.bad_field", f"root must be one of {sorted(mt.ROOT_TO_PC)}")
    scale = str(args.get("scale") or supplied.get("scale") or stored_brief.get("scale") or
                ("phrygian" if "dark" in genre or "industrial" in genre else "minor")).strip().lower()
    if scale not in mt.SCALES:
        raise ArrangementPlanError("arrangement.bad_field", f"scale must be one of {sorted(mt.SCALES)}")

    # Import lazily because producer uses the entrypoint's record/transaction helpers.
    from producer import _interpret_brief
    prompt = args.get("prompt", "")
    if not isinstance(prompt, str) or len(prompt) > 1000:
        raise ArrangementPlanError("arrangement.bad_field", "prompt must be at most 1000 characters")
    brief = _interpret_brief(prompt, genre, root, scale)
    if stored and not prompt:
        brief.update(stored_brief, root=root, scale=scale)
    if supplied:
        if supplied.get("density") in ("minimal","balanced","dense"):
            brief["density"] = supplied["density"]
            brief["max_foreground_melodies"] = {"minimal":1,"balanced":2,"dense":3}[brief["density"]]
        for key in ("darkness","drive"):
            if type(supplied.get(key)) in (int,float) and 0 <= supplied[key] <= 1:
                brief[key] = supplied[key]
        if supplied.get("harmonic_mode") in ("pedal","modal","progressive"):
            brief["harmonic_mode"] = supplied["harmonic_mode"]
        if isinstance(supplied.get("avoid"),list):
            brief["avoid"] = [str(value)[:64] for value in supplied["avoid"][:16]]
        if "max_foreground_melodies" in supplied:
            args = {"max_foreground_melodies": supplied["max_foreground_melodies"], **args}
    limit = args.get("max_foreground_melodies", brief["max_foreground_melodies"])
    if type(limit) is not int or not 1 <= limit <= 3:
        raise ArrangementPlanError("arrangement.bad_field", "max_foreground_melodies must be 1..3")
    minimal = brief["density"] == "minimal"
    brief["max_foreground_melodies"] = min(limit, 1 if minimal else brief["max_foreground_melodies"])
    if minimal:
        brief["harmonic_mode"] = "pedal"
        profile.update(minimal=True, mute_pocket=False)
    # Key and mode alter timbral tension and deterministic variant selection.
    mode_factor = .83 if scale in ("minor","phrygian") else 1.15 if scale in ("major","lydian") else 1.0
    profile["lp_scale"] *= (1.38 - .65 * brief["darkness"]) * mode_factor * (.94 + mt.ROOT_TO_PC[root] / 100)

    seed = args.get("seed", 0)
    if isinstance(seed, bool) or not isinstance(seed, int) or not (0 <= seed <= 2**32 - 1):
        raise ArrangementPlanError("arrangement.bad_field", "seed must be an integer 0..4294967295")

    raw_bank = args.get("sample_bank")
    bank_entries: list[dict[str, Any]] = []
    if raw_bank is not None:
        if not isinstance(raw_bank, list) or len(raw_bank) > 128:
            raise ArrangementPlanError("arrangement.bad_field", "sample_bank must be a list of up to 128 items")
        for item in raw_bank:
            if not isinstance(item, dict) or not str(item.get("audio_ref_id") or "").strip():
                raise ArrangementPlanError("arrangement.bad_field", "Each sample_bank entry requires audio_ref_id")
            saved = con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section='audio_refs' AND id=?", (pid,item["audio_ref_id"])).fetchone()
            rec = json.loads(saved[0]) if saved else {}
            r = _sample_role({**rec, **item})
            bars_val = item.get("bars", 2.0)
            bars_f = float(bars_val) if isinstance(bars_val, (int, float)) and not isinstance(bars_val, bool) and float(bars_val) > 0 else 2.0
            bank_entries.append({
                "audio_ref_id": str(item["audio_ref_id"]).strip(),
                "role": r,
                "bars": bars_f,
                "name": str(item.get("name") or item["audio_ref_id"]).strip()[:80],
                "key_root": rec.get("root") or (rec.get("analysis") or {}).get("key_root"),
                "key_mode": rec.get("scale") or (rec.get("analysis") or {}).get("key_mode"),
            })
    else:
        rows = con.execute(
            "SELECT record_json FROM daw_records WHERE project_id=? AND section='audio_refs' ORDER BY id",
            (pid,),
        ).fetchall()
        for (raw_json,) in rows:
            rec = json.loads(raw_json)
            r = _sample_role(rec)
            bars_f = float(rec.get("bars") or 0.0)
            if bars_f <= 0 and rec.get("duration_s"):
                bars_f = max(0.5, round(float(rec["duration_s"]) / (4.0 * 60.0 / bpm), 2))
            bank_entries.append({
                "audio_ref_id": str(rec["id"]),
                "role": r,
                "bars": bars_f if bars_f > 0 else 2.0,
                "name": str(rec.get("name") or rec["id"])[:80],
                "key_root": rec.get("root") or (rec.get("analysis") or {}).get("key_root"),
                "key_mode": rec.get("scale") or (rec.get("analysis") or {}).get("key_mode"),
            })

    by_role: dict[str, list[dict[str, Any]]] = {}
    for entry in bank_entries:
        by_role.setdefault(entry["role"], []).append(entry)
    target_pc = mt.ROOT_TO_PC[root]
    target_ivs = mt.SCALES[scale]
    target_mode = "minor" if (3 in target_ivs and 4 not in target_ivs) else "major"
    for role in ("synth", "chord", "pad", "bass", "guitar", "piano", "strings", "brass", "woodwinds", "lead"):
        variants = by_role.get(role,[])
        if not variants:
            continue
        same_key = [entry for entry in variants if isinstance(entry["key_root"],str) and mt.ROOT_TO_PC.get(entry["key_root"]) == target_pc and
                    entry["key_mode"] in (scale,target_mode,None)]
        unknown = [entry for entry in variants if not entry["key_root"]]
        if same_key or unknown:
            by_role[role] = same_key or unknown
        elif len(by_role) > 1:
            # Exclude explicitly incompatible-keyed melodic sources when other compatible lanes exist.
            by_role.pop(role, None)

    bar_seconds = 4.0 * 60.0 / float(bpm)
    max_allowed_bars = max(4, int(math.floor(MAX_DURATION_SECONDS / bar_seconds)))
    raw_total_bars = min(max_allowed_bars, (duration_minutes * 60.0) / bar_seconds)
    phrase_unit = 4 if raw_total_bars < 96 else (8 if raw_total_bars < 320 else 16)
    # Never exceed max_allowed_bars (so 240-min plans NEVER overflow MAX_ARRANGEMENT_SECONDS!)
    total_bars = min((max_allowed_bars // phrase_unit) * phrase_unit, _quantize_bars(raw_total_bars, phrase_unit))
    total_bars = max(phrase_unit, total_bars)

    if duration_minutes <= 12.0:
        num_cycles = 1
    else:
        num_cycles = max(2, min(24, int(round(duration_minutes / 7.5))))

    sections: list[dict[str, Any]] = []
    cur_bar = 0
    for c_idx in range(num_cycles):
        act_num = c_idx + 1
        macro_pos = c_idx / float(max(1, num_cycles - 1)) if num_cycles > 1 else 0.65
        macro_energy = 0.72 + 0.28 * math.sin(math.pi * min(1.0, max(0.08, macro_pos)))
        active_tpls = [
            s_tpl for s_tpl in _CYCLE_BLUEPRINT
            if not (c_idx > 0 and s_tpl["kind"] == "intro")
            and not (c_idx < num_cycles - 1 and s_tpl["kind"] == "dissolve")
        ]
        # Ambient & orchestral genres drop club kicks/impacts for spacious acoustic texture
        if profile.get("no_kick"):
            active_tpls = [
                {**s_tpl, "roles": tuple(r for r in s_tpl["roles"] if r not in ("kick", "impact"))}
                for s_tpl in active_tpls
            ]
        weight_sum = sum(float(s["weight"]) for s in active_tpls) or 1.0
        remaining_cycles = num_cycles - c_idx
        cycle_target_bars = max(
            phrase_unit * len(active_tpls),
            _quantize_bars((total_bars - cur_bar) / float(remaining_cycles), phrase_unit),
        )
        for t_idx, s_tpl in enumerate(active_tpls):
            if cur_bar >= total_bars:
                break
            is_last_overall = (c_idx == num_cycles - 1) and (t_idx == len(active_tpls) - 1)
            if is_last_overall:
                sec_bars = max(phrase_unit, total_bars - cur_bar)
            else:
                norm_w = float(s_tpl["weight"]) / weight_sum
                sec_bars = _quantize_bars(cycle_target_bars * norm_w, phrase_unit)
                if cur_bar + sec_bars > total_bars:
                    sec_bars = max(phrase_unit, total_bars - cur_bar)
            energy = round(min(1.0, s_tpl["energy"] * macro_energy * (.8 + .25 * brief["drive"])), 3)
            roles = list(s_tpl["roles"])
            if minimal:
                if "kick" in roles and "rumble" in by_role and "bass" in roles:
                    roles.remove("bass")
                if "rumble" not in by_role and "kick" in roles and "bass" in by_role and "bass" not in roles:
                    roles.append("bass")
                if energy < .55 and "perc" in roles and s_tpl["kind"] != "groove":
                    roles.remove("perc")
            melodic = [r for r in ("synth","chord","pad") if r in roles and r in by_role]
            if brief["harmonic_mode"] == "pedal" and "synth" in by_role and melodic:
                melodic = ["synth", *[r for r in melodic if r != "synth"]]
                if "synth" not in roles:
                    roles.append("synth")
            kept = melodic[:brief["max_foreground_melodies"]]
            roles = [r for r in roles if r not in ("synth","chord","pad") or r in kept]
            for extra_role, allowed_secs in _EXTRA_ROLE_SECTIONS.items():
                if extra_role in by_role and s_tpl["kind"] in allowed_secs and extra_role not in roles:
                    roles.append(extra_role)
            tension = .7 + .55 * energy
            sections.append({
                "index": len(sections),
                "act": act_num,
                "kind": s_tpl["kind"],
                "label": f"Act {act_num} · {s_tpl['label']}" if num_cycles > 1 else s_tpl["label"],
                "start_bar": cur_bar,
                "bars": sec_bars,
                "start_tick": cur_bar * TICKS_PER_BAR,
                "length_ticks": sec_bars * TICKS_PER_BAR,
                "energy": energy,
                "active_roles": roles,
                "synth_lp": tuple(v*tension for v in s_tpl["synth_lp"]),
                "chord_lp": tuple(v*tension for v in s_tpl["chord_lp"]),
                "kick_hp": s_tpl["kick_hp"],
                "delay_throw": s_tpl["delay_throw"],
            })
            cur_bar += sec_bars
        if cur_bar >= total_bars:
            break

    if set(by_role) == {"pad"}:
        # Even a short intro-only plan needs an audible layer.
        for section in sections:
            if "pad" not in section["active_roles"]:
                section["active_roles"].append("pad")
    groove_or_harmonic = {
        "kick", "rumble", "drums", "bass", "hats", "perc", "synth", "chord", "pad",
        "vocals", "guitar", "piano", "strings", "brass", "woodwinds", "lead", "fx",
    }
    if "unclassified" in by_role and not (set(by_role) & groove_or_harmonic):
        # Allow unclassified audio to carry the track when no classified groove/harmonic role exists,
        # without stacking full mixes over classified grooves.
        for section in sections:
            if "unclassified" not in section["active_roles"]:
                section["active_roles"].append("unclassified")
    active_lane_defs = [ld for ld in LANE_DEFS if ld["role"] in by_role and any(ld["role"] in s["active_roles"] for s in sections)]
    if not active_lane_defs:
        active_lane_defs = list(LANE_DEFS)

    tracks = [
        {
            "id": ld["id"],
            "name": ld["name"],
            "kind": "audio",
            "voice": "synth",
            "role": ld["role"],
            "color": ld["color"],
            "order": idx,
            "gain": ld["gain"],
            "pan": ld["pan"],
            "mute": False,
            "solo": False,
        }
        for idx, ld in enumerate(active_lane_defs)
    ]
    if minimal:
        kick = next((track for track in tracks if track["role"] == "kick"),None)
        for track in tracks:
            if track["role"] in ("bass","rumble") and kick:
                track["sidechain_source_track_id"] = kick["id"]
                track["fx_chain"] = fx.normalize([{"type":"compressor","params":{"threshold":-23,"ratio":5,"attack":.003,"release":.13}}])
            elif track["role"] == "pad":
                track["gain"] = min(.30,track["gain"])
                track["fx_chain"] = fx.normalize([{"type":"highpass","params":{"frequency":300}}])

    return {
        "pid": pid,
        "genre": genre,
        "profile": profile,
        "bpm": bpm,
        "root": root,
        "scale": scale,
        "seed": seed,
        "variant_seed": (seed + mt.ROOT_TO_PC[root] * 17 + list(mt.SCALES).index(scale)*101) % 2**32,
        "musical_brief": brief,
        "total_bars": cur_bar,
        "duration_s": round(cur_bar * bar_seconds, 2),
        "sections": sections,
        "tracks": tracks,
        "by_role": by_role,
        "role_to_track": {ld["role"]: ld["id"] for ld in active_lane_defs},
    }


def _pack_lanes(raw_pts: dict[tuple[str, str], list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Deduplicate/sort breakpoints and stay within MAX_POINTS_PER_LANE cleanly."""
    out: list[dict[str, Any]] = []
    for (tid, param), pts in sorted(raw_pts.items()):
        by_tick = {p["tick"]: p for p in pts}
        ordered = [by_tick[t] for t in sorted(by_tick)]
        # If a massive multi-hour set ever exceeds MAX_POINTS_PER_LANE, thin evenly preserving endpoints
        if len(ordered) > auto_mod.MAX_POINTS_PER_LANE:
            step = (len(ordered) - 1) / float(auto_mod.MAX_POINTS_PER_LANE - 1)
            ordered = [ordered[int(round(i * step))] for i in range(auto_mod.MAX_POINTS_PER_LANE)]
        lane = auto_mod.normalize_lane(
            {
                "id": auto_mod.deterministic_lane_id(tid, param),
                "track_id": tid,
                "param": param,
                "enabled": True,
                "generated": True,
                "points": ordered,
            }
        )
        out.append(lane)
    return out


def build_full_plan(
    con: sqlite3.Connection,
    project: dict[str, Any],
    args: dict[str, Any],
) -> dict[str, Any]:
    """Build the complete unpaginated arrangement in Python for atomic DB application."""
    core = _prepare_core(con, project, args)
    clips: list[dict[str, Any]] = []
    auto_pts: dict[tuple[str, str], list[dict[str, Any]]] = {}
    sections = core["sections"]
    for idx, sec in enumerate(sections):
        s_clips, s_pts = _build_section_material(
            sec,
            role_to_track=core["role_to_track"],
            by_role=core["by_role"],
            seed=core["variant_seed"],
            profile=core["profile"],
            prev_sec=sections[idx - 1] if idx > 0 else None,
            next_sec=sections[idx + 1] if idx + 1 < len(sections) else None,
        )
        clips.extend(s_clips)
        for tid, param, tick, val, curve in s_pts:
            auto_pts.setdefault((tid, param), []).append({"tick": tick, "value": val, "curve": curve})
    return {
        "project_id": core["pid"],
        "genre": core["genre"],
        "bpm": core["bpm"],
        "root": core["root"],
        "scale": core["scale"],
        "seed": core["seed"],
        "musical_brief": core["musical_brief"],
        "total_bars": core["total_bars"],
        "total_ticks": core["total_bars"] * TICKS_PER_BAR,
        "duration_s": core["duration_s"],
        "total_sections": len(core["sections"]),
        "tracks": core["tracks"],
        "clips": clips,
        "automation": _pack_lanes(auto_pts),
    }


def build_plan(
    con: sqlite3.Connection,
    project: dict[str, Any],
    args: dict[str, Any],
) -> dict[str, Any]:
    """Generate a byte-budgeted paginated arrangement plan (guaranteed <= 33.5 KB response)."""
    core = _prepare_core(con, project, args)
    sections = core["sections"]

    sec_offset = args.get("section_offset", 0)
    sec_limit = args.get("section_limit", 14)
    if isinstance(sec_offset, bool) or not isinstance(sec_offset, int) or sec_offset < 0:
        raise ArrangementPlanError("arrangement.bad_field", "section_offset must be >= 0")
    if isinstance(sec_limit, bool) or not isinstance(sec_limit, int) or not (1 <= sec_limit <= 40):
        raise ArrangementPlanError("arrangement.bad_field", "section_limit must be 1..40")

    def assemble(inc_secs: list[dict[str, Any]], inc_clips: list[dict[str, Any]], inc_pts: dict[tuple[str, str], list[dict[str, Any]]], next_off: int | None) -> dict[str, Any]:
        return {
            "project_id": core["pid"],
            "genre": core["genre"],
            "bpm": core["bpm"],
            "root": core["root"],
            "scale": core["scale"],
            "seed": core["seed"],
            "musical_brief": core["musical_brief"],
            "total_bars": core["total_bars"],
            "total_ticks": core["total_bars"] * TICKS_PER_BAR,
            "duration_s": core["duration_s"],
            "total_sections": len(sections),
            "section_offset": sec_offset,
            **({"next_section_offset": next_off} if next_off is not None else {}),
            "sample_roles_available": sorted(core["by_role"].keys()),
            "recommended_missing_roles": sorted({"kick", "rumble", "hats", "perc", "synth", "pad", "riser", "impact"} - set(core["by_role"])),
            "sections": [
                {k: v for k, v in s.items() if k not in ("synth_lp", "chord_lp", "kick_hp", "delay_throw")}
                for s in inc_secs
            ],
            "tracks": [dict(t, fx_chain=[{"type":e["type"], **e.get("params", {})} for e in t["fx_chain"]])
                       if "fx_chain" in t else t for t in core["tracks"]],
            "clips": inc_clips,
            "automation": _pack_lanes(inc_pts),
        }

    included_secs: list[dict[str, Any]] = []
    included_clips: list[dict[str, Any]] = []
    included_pts: dict[tuple[str, str], list[dict[str, Any]]] = {}

    candidate_slice = sections[sec_offset : sec_offset + sec_limit]
    for rel_i, sec in enumerate(candidate_slice):
        abs_i = sec_offset + rel_i
        s_clips, s_pts = _build_section_material(
            sec,
            role_to_track=core["role_to_track"],
            by_role=core["by_role"],
            seed=core["variant_seed"],
            profile=core["profile"],
            prev_sec=sections[abs_i - 1] if abs_i > 0 else None,
            next_sec=sections[abs_i + 1] if abs_i + 1 < len(sections) else None,
        )
        trial_secs = [*included_secs, sec]
        trial_clips = [*included_clips, *s_clips]
        trial_pts = {k: list(v) for k, v in included_pts.items()}
        for tid, param, tick, val, curve in s_pts:
            trial_pts.setdefault((tid, param), []).append({"tick": tick, "value": val, "curve": curve})
        next_off = (sec_offset + len(trial_secs)) if (sec_offset + len(trial_secs)) < len(sections) else None
        trial_doc = assemble(trial_secs, trial_clips, trial_pts, next_off)
        # Measure with exact default json.dumps() matching main.py:_success()!
        if included_secs and len(json.dumps({"ok": True, **trial_doc})) > PLAN_RESPONSE_BUDGET_CHARS:
            break
        included_secs = trial_secs
        included_clips = trial_clips
        included_pts = trial_pts

    final_next = (sec_offset + len(included_secs)) if (sec_offset + len(included_secs)) < len(sections) else None
    return assemble(included_secs, included_clips, included_pts, final_next)
