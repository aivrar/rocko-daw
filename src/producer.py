"""Session blueprints, isolated offline renders and atomic take selection."""
from __future__ import annotations

from contextlib import closing, suppress
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import uuid

import audio_meter
import automation
import backends
import db
import fx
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
                "phrygian_stab": "chord", "tape_stop_downer": "fx", "metallic_bell_hit": "fx"}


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


def _integer(args, key, default, low, high):
    value = args.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise ProducerError("producer.bad_field", f"{key} must be an integer in {low}..{high}")
    return value


def _settings(args, proj, *, takes=False):
    prompt = args.get("prompt", "")
    if not isinstance(prompt, str) or len(prompt) > 1000:
        raise ProducerError("producer.bad_field", "prompt must be at most 1000 characters")
    words = prompt.lower().replace("_", " ").replace("-", " ")
    inferred = next((s for s in STYLE_TEMPLATES if s.replace("_", " ") in words), None)
    style = args.get("style", inferred or ("trap_808" if "trap" in words else "dark_minimal_techno"))
    if not isinstance(style, str) or style not in STYLE_TEMPLATES:
        raise ProducerError("producer.bad_field", "Unknown producer style")
    spec = STYLE_TEMPLATES[style]
    root, scale = args.get("root", spec["root"]), args.get("scale", spec["scale"])
    if not isinstance(root, str) or root not in theory.ROOT_TO_PC or not isinstance(scale, str) or scale not in theory.SCALES:
        raise ProducerError("producer.bad_field", "Unknown root or scale")
    # Preserve the timeline tempo for projects with existing material unless explicitly overridden.
    tempo = proj["bpm"] if takes or proj.get("clips") else spec["bpm"]
    bars = _integer(args, "bars", 4, 2, 16) if takes else _integer(args, "bars", 32, 16, 128)
    return {"style": style, "bpm": _integer(args, "bpm", tempo, 20, 320), "root": root, "scale": scale,
            "bars": bars}


def build_session_plan(app_dir: Path, proj: dict, args: dict) -> dict:
    plan = _settings(args, proj)
    spec = deepcopy(STYLE_TEMPLATES[plan["style"]])
    bars = plan["bars"]
    chords = theory.generate_progression({
        "root": plan["root"], "scale": plan["scale"], "preset": spec["progression"],
    })["chords"]
    tracks = proj.get("tracks", [])
    counts = [len(proj.get(key, [])) for key in ("clips", "audio_refs", "markers")]
    plan.update(
        project_id=proj["id"], revision=proj["revision"],
        buses=spec["buses"], aux_returns=spec["aux_returns"], tracks=spec["tracks"],
        markers=[{"tick": (bars * part // 8) * BAR, "name": name, "kind": "section"}
                 for part, name in zip((0, 1, 2, 4, 5, 7), spec["sections"])],
        chords=[{"tick": bar * BAR, "name": chords[i % len(chords)]["label"], "kind": "chord"}
                for i, bar in enumerate(range(0, bars, 2))],
        preserved_tracks=[],
        summary=(f"Add 7 parts, 4 groups and 2 returns over {bars} bars at {plan['bpm']} BPM. "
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
            options.update(synth_preset=preset, target_bars=bars, root=self.settings["root"],
                           scale=self.settings["scale"], seamless_loop_ms=6, fade_in_ms=1, fade_out_ms=3)
            if variation:
                # Gentle tuning and brightness differences even on deterministic oscillators.
                options.update(pitch_semitones=((seed % 7) - 3) * .018, lowpass_hz=11500 + (seed * 997 % 8200))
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
            ref.update(root=self.settings["root"], scale=self.settings["scale"])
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
                        con.execute("INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                                    (pid, section, row["id"], main._record_json(row)))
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
    groups = plan["buses"] + plan["aux_returns"]
    ids = {item["id"]: _id("t") for item in groups + plan["tracks"]}
    tracks, clips, refs, lanes = [], [], [], []
    order = len(proj["tracks"])
    for item in groups:
        key = item["id"]
        aux = key not in GROUPS
        track = _track(ids[key], item["name"], "#64748b" if not aux else "#0d9488",
                       order + len(tracks), "aux" if aux else "bus", 1)
        if aux:
            params = {"wet": 1}
            if key == "delay":
                params["delay_time"] = min(1, 45 / plan["bpm"])
            track["fx_chain"] = fx.normalize([{"type": key, "params": params}])
        tracks.append(track)
    markers = [automation.validate_marker_record(m, marker_id=_id("mark"))
               for m in plan["markers"] + plan["chords"]]
    ticks = [m["tick"] for m in plan["markers"]] + [plan["bars"] * BAR]
    seed = int.from_bytes(hashlib.sha256(args.get("prompt", "").encode()).digest()[:4], "big")
    for i, item in enumerate(plan["tracks"]):
        key = item["id"]
        tid = ids[key]
        track = _track(tid, item["name"], item["color"], order + len(tracks), gain=item["gain"])
        rack = {"highpass": {"frequency": 150}, "eq3": {"mid_gain": -1.5},
                "compressor": {"threshold": -15, "ratio": 2.5}, "saturator": {"wet": .2}}
        track.update(output_bus_id=ids[item["output_bus_id"]],
                     sends=[dict(s, bus_id=ids[s["bus_id"]]) for s in item["sends"]],
                     fx_chain=fx.normalize([dict(e, params=rack[e["type"]]) for e in item["fx_chain"]]))
        if "sidechain_source_track_id" in item:
            track["sidechain_source_track_id"] = ids[item["sidechain_source_track_id"]]
        bars = 2 if key in ("motif", "texture") else 1
        ref = batch.render((seed + i) % 2**32, preset=item["preset"], role=item["role"], bars=bars)
        track["role"] = ref["role"]
        tracks.append(track)
        refs.append(ref)
        for section in PARTS[i][-1]:
            start, end = ticks[section:section + 2]
            if key == "lift":
                start = end - BAR
            if key == "accent":
                end = start + BAR
            clip = _clip(tid, ref, start, end - start)
            clip.update(loop_enabled=end - start > bars * BAR, loop_length_ticks=bars * BAR,
                        gain_db=(-3, -1, 0, -3, 0, -4)[section])
            clips.append(clip)
    for key, param, values in (
        ("texture", "lowpass_hz", (600, 2000, 15000, 900, 17000, 4500, 400)),
        ("motif", "gain_db", (-10, -6, 0, -5, 0, -8, -24)),
        ("bass", "sidechain_depth", (.3, .3, .6, .2, .65, .4, .2)),
    ):
        lanes.append(automation.normalize_lane({
            "track_id": ids[key], "param": param, "generated": True,
            "points": [{"tick": tick, "value": value} for tick, value in zip(ticks, values)],
        }))
    return (dict(tracks=tracks, clips=clips, audio_refs=refs, automation=lanes, markers=markers),
            dict(style=plan["style"], buses_created=len(plan["buses"]), aux_returns_created=len(plan["aux_returns"]),
                 tracks_created=len(plan["tracks"]), clips_created=len(clips),
                 markers_created=len(markers), summary=plan["summary"]))


def commit_session_plan(app_dir: Path, con: sqlite3.Connection, proj: dict, args: dict) -> dict:
    return _produce(app_dir, con, proj, args, _session)


SUMMARY_FIELDS = ("bpm_estimate", "key_root", "key_mode", "predicted_role", "integrated_lufs", "true_peak_dbtp")
METRICS = SUMMARY_FIELDS + ("score", "scoring_mode", "peak_dbfs", "rms_dbfs", "duration_s",
                            "bpm_confidence", "key_confidence", "loop_seam_score", "suggested_bars",
                            "downbeat_offset_s", "sample_rate", "brightness", "zero_crossing_density",
                            "band_energies", "notes", "clap_score")


def analyze(app_dir, ref, prompt="", target_bpm=None, target_key=None, *, read_only=False, deadline=None):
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
                                                       read_only=read_only, deadline=deadline)
            if "score" not in levels or "scoring_mode" not in levels:
                levels.update(audio_analysis.score_candidate(levels, target_bpm, target_key))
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
    parts = STYLE_TEMPLATES[settings["style"]]["tracks"]
    tokens = prompt.lower().replace("_", " ").split()
    suggested = next((t["preset"] for t in parts if t["id"] in tokens or t["role"] in tokens), parts[3]["preset"])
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
    group = _id("takes")
    ranked, errors = [], []
    # C1 scores major and minor. Match the mode's third for modal targets.
    mode = "minor" if theory.SCALES[settings["scale"]][2] == 3 else "major"
    target_key = f"{settings['root']} {mode}"
    for i in range(count):
        remaining = _take_budget(deadline)
        if engine == "ace_step" and remaining < 10:
            raise ProducerError("producer.timeout", "Insufficient time for another ACE-Step take")
        seed = (base + i) % 2**32
        try:
            if engine == "synth_kit":
                ref = batch.render(seed, preset=preset, bars=settings["bars"], variation=True)
            else:
                timeout = min(480 // count, int(remaining))
                ref = batch.render(seed, prompt=prompt, duration_seconds=duration, timeout_seconds=timeout)
            _take_budget(deadline)
            metrics = analyze(batch.folder, ref, prompt, settings["bpm"], target_key, deadline=deadline)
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
    receipt = dict(take_group_id=group, track_id=tid, active_clip_id=clip["id"], engine_used=engine,
                   candidates=[c for c, _ in ranked])
    if errors:
        receipt["errors"] = errors
    return dict(tracks=tracks, clips=[clip], audio_refs=[r for _, r in ranked]), receipt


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
        if not (a.get("active_clip_id") or a.get("track_id")) or len(matches) != 1:
            raise ProducerError("producer.bad_take", "Identify one active clip in the same take group")
        clip = dict(matches[0], audio_ref_id=ref["id"], relative_path=ref["relative_path"])
        main._put_record(con, proj["id"], "clips", clip)
        return dict(active_clip_id=clip["id"], track_id=clip["track_id"],
                    audio_ref_id=ref["id"], take_group_id=group)

    return main._project_action(con, args, "producer_session", promote)


def producer_status(app_dir: Path) -> dict:
    detect = getattr(backends, "detect_all", backends.backend_status)
    status = detect(app_dir)
    engines = [{"name": "synth_kit", "ready": True}]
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
    return dict(engines=engines, separators=separators, styles=list(STYLE_TEMPLATES))
