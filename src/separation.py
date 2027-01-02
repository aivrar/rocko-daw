"""Tiered stem separation. Only a complete neural split enters the project transaction."""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time
import uuid

import backends
import db
import instrument_packs
import sample_prep
import worker


class SeparationError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


QUALITY_MODES = ("auto", "instant_dsp", "studio_htdemucs", "studio_htdemucs_6s",
                 "studio_htdemucs_ft", "premium_roformer")
# Production needs isolated drums and bass, which the two-stem RoFormer cannot give.
_AUTO_ORDER = ("studio_htdemucs", "premium_roformer", "instant_dsp")
_ENGINES = {
    "studio_htdemucs": ("demucs", "HTDemucs", ("vocals", "drums", "bass", "other")),
    "studio_htdemucs_6s": ("demucs", "HTDemucs 6-Stem", ("vocals", "drums", "bass", "guitar", "piano", "other")),
    "studio_htdemucs_ft": ("demucs", "HTDemucs Fine-Tuned", ("vocals", "drums", "bass", "other")),
    "premium_roformer": ("audio-separator", "BS-RoFormer", ("vocals", "instrumental")),
}
_COLORS = {"vocals": "#a78bfa", "drums": "#f59e0b", "bass": "#f43f5e",
           "guitar": "#fb923c", "piano": "#c084fc",
           "other": "#22d3ee", "instrumental": "#22d3ee"}
_ROFORMER = "model_bs_roformer_ep_317_sdr_12.9755.ckpt"
_SHARED_STATE = Path("/var/lib/agent-rocko")
_CHECKPOINTS = {
    "htdemucs": ("955717e8",),
    "htdemucs_6s": ("5c90dfd2",),
    "htdemucs_ft": ("f7e0c4bc", "d12395a8", "92cfc3b6", "04573f0d"),
}


def _environments(app_dir):
    runtime = app_dir / "data/runtime"
    for folder in ("", "venv", ".venv", "demucs", "audio-separator", "audio_separator", "separation"):
        base = runtime / folder
        yield base
        if folder and folder not in ("venv", ".venv"):
            yield base / "venv"
            yield base / ".venv"
    yield from backends._selected_ml_environments(app_dir, _SHARED_STATE)


def _find_cli(app_dir, executable):
    for base in _environments(app_dir):
        for folder, suffix in (("Scripts", ".exe"), ("bin", ""), ("Scripts", "")):
            candidate = base / folder / (executable + suffix)
            if candidate.is_file() and not backends.is_c_drive_path(candidate):
                return str(candidate)
    found = shutil.which(executable)
    return found if found and not backends.is_c_drive_path(found) else None


def detect_separators(app_dir: Path) -> list[dict]:
    """Inspect CLI availability without importing engines, downloading or running them."""
    result = [{
        "mode": "instant_dsp", "name": "Instant DSP", "ready": True,
        "stems": ["sub_kick", "drums_perc", "harmonic_synth"],
        "details": "Built-in 3-band/transient DSP splitter (Sub & Kick, Drums & Perc, Harmonic)",
    }]
    app = Path(app_dir).resolve()
    paths = {exe: _find_cli(app, exe) for exe in dict.fromkeys(engine[0] for engine in _ENGINES.values())}
    for mode, (exe, name, stems) in _ENGINES.items():
        path = paths[exe]
        result.append({"mode": mode, "name": name, "ready": bool(path), "stems": list(stems),
                       "details": path or f"Install {exe} in data/runtime/venv or on PATH off C:."})
    return result


def _record(con, pid, section, record_id):
    row = con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section=? AND id=?",
                      (pid, section, record_id)).fetchone()
    if row is None:
        raise SeparationError("sample.not_found", f"Missing {section} record {record_id!r}")
    return json.loads(row[0])


def _source(app, con, proj, args):
    ref_id = str(args.get("audio_ref_id") or "").strip()
    relative = str(args.get("relative_path") or "").strip()
    if bool(ref_id) == bool(relative):
        raise SeparationError("sample.bad_field", "Provide exactly one of audio_ref_id or relative_path")
    bpm = args.get("bpm", proj["bpm"])
    start = args.get("start_tick", 0)
    mute = args.get("mute_source_clip_id")
    if type(bpm) is not int or not 20 <= bpm <= 320:
        raise SeparationError("sample.bad_field", "bpm must be an integer 20..320")
    if type(start) is not int or not 0 <= start <= 48_000_000:
        raise SeparationError("sample.bad_field", "Invalid start_tick")
    if mute is not None and (not isinstance(mute, str) or not mute.strip()):
        raise SeparationError("sample.bad_field", "mute_source_clip_id must be a clip ID")
    if not isinstance(args.get("place_on_tracks", True), bool):
        raise SeparationError("sample.bad_field", "place_on_tracks must be boolean")
    if ref_id:
        ref = _record(con, proj["id"], "audio_refs", ref_id)
        relative = ref.get("relative_path")
    path = sample_prep._checked_data_file(app, relative)
    name = str(ref.get("name") or ref_id) if ref_id else path.stem
    return path, name[:40], ref_id, bpm


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise SeparationError("separation.timeout", "Stem separation exceeded 240 seconds")
    return remaining


def _demucs_packs(app):
    roots = [_SHARED_STATE / "models/daw"]
    try:
        roots.insert(0, instrument_packs.pack_storage_root(app))
    except (OSError, instrument_packs.PackError):
        pass
    for root in dict.fromkeys(roots):
        try:
            pack = instrument_packs.checked_path(root / "ai-demucs-6s")
            if pack.is_dir():
                yield pack.absolute()
        except (OSError, instrument_packs.PackError):
            continue


def _torch_home(app: Path, env: dict[str, str], model: str | None = None) -> Path:
    """Choose a portable Torch cache, preferring one that already holds HTDemucs."""
    local = app / "data/runtime/.tmp/torch"
    # runtime_tmp_env replaces TORCH_HOME, so read the caller's setting directly.
    models = os.getenv("AR_MODEL_ROOT", "").strip()
    candidates = [os.getenv("TORCH_HOME", "").strip(), models and Path(models) / "torch",
                  _SHARED_STATE / "models/torch", local, env.get("TORCH_HOME")]
    usable = []
    for raw in filter(None, candidates):
        path = Path(raw)
        try:
            if (path.is_absolute() and ".." not in path.parts and not path.is_symlink()
                    and not backends.is_c_drive_path(path) and path.is_dir()):
                usable.append(path)
        except OSError:
            continue
    # The fine-tuned model is a bag of four checkpoints. Prefer the fullest cache.
    signatures = _CHECKPOINTS[model] if model else sum(_CHECKPOINTS.values(), ())
    best, count = None, 0
    packed = [root for pack in _demucs_packs(app) for root in (pack / "torch", pack)]
    for path in dict.fromkeys(usable + packed):
        checkpoints = path / "hub/checkpoints"
        if backends.is_c_drive_path(checkpoints) or not checkpoints.is_dir():
            continue
        found = sum(any(f.is_file() and not f.is_symlink() for f in checkpoints.glob(f"{sig}-*.th"))
                    for sig in signatures)
        if found > count:
            best, count = path, found
    if best:
        return best
    if usable:
        return usable[0]
    backends._assert_no_symlinks(app, local, "torch cache")
    local.mkdir(parents=True, exist_ok=True)
    return local


def _packed_hf_home(app: Path, model: str, work: Path) -> Path | None:
    """Expose the pack installer's flat repositories to Demucs' hf_hub_download."""
    if model == "htdemucs":
        return None
    repo = "HTDemucs-" + model.removeprefix("htdemucs_")
    for pack in _demucs_packs(app):
        folder = pack / repo
        files = [folder / f"{model}.yaml", *(folder / f"{sig}.safetensors" for sig in _CHECKPOINTS[model])]
        try:
            if not all(instrument_packs.checked_path(f).is_file() for f in files):
                continue
        except (OSError, instrument_packs.PackError):
            continue
        # A job-local snapshot keeps the managed pack immutable, even on Windows.
        home = work / "hf"
        cache = home / "hub" / f"models--adefossez--{repo}"
        revision = hashlib.sha256(files[0].read_bytes()).hexdigest()[:40]
        snapshot = cache / "snapshots" / revision
        snapshot.mkdir(parents=True)
        (cache / "refs").mkdir()
        (cache / "refs/main").write_text(revision, encoding="ascii")
        for f in files:
            try:
                (snapshot / f.name).hardlink_to(f)
            except OSError:  # Pack storage and the app may be on different volumes.
                shutil.copyfile(f, snapshot / f.name)
        return home
    return None


def _hf_home_for_demucs(app: Path, env: dict[str, str], model: str = "htdemucs") -> Path | None:
    """Prefer a portable Hugging Face root that already holds cached HTDemucs weights."""
    models = os.getenv("AR_MODEL_ROOT", "").strip()
    candidates = [os.getenv("HF_HOME", "").strip(), models and Path(models),
                  _SHARED_STATE / "models", *_demucs_packs(app), env.get("HF_HOME")]
    repo = "models--adefossez--" + model.replace("htdemucs", "HTDemucs").replace("_", "-")
    for raw in filter(None, candidates):
        path = Path(raw)
        try:
            if (path.is_absolute() and ".." not in path.parts and not path.is_symlink()
                    and not backends.is_c_drive_path(path) and path.is_dir()):
                if not backends.is_c_drive_path(path / "hub" / repo) and (path / "hub" / repo).is_dir():
                    return path
        except OSError:
            continue
    return None


def _demucs_gpu_roles() -> dict:
    """Resolve worker GPU roles for Demucs without spawning nvidia-smi on CPU-only hosts."""
    try:
        if (
            getattr(worker.assign_gpu_roles, "__module__", "") != "worker"
            or getattr(worker.discover_gpus, "__module__", "") != "worker"
        ):
            return worker.assign_gpu_roles()
        smi = shutil.which("nvidia-smi")
        if not smi or not Path(smi).is_file():
            return worker.assign_gpu_roles([])
        return worker.assign_gpu_roles()
    except Exception:
        return worker.assign_gpu_roles([])


def _run_cli(app, mode, cli, source, work, env, deadline, *, auto):
    out = work / "output"
    out.mkdir()
    gpu_lease_ctx = nullcontext()
    # Reserve time for the next engine and DSP in automatic mode.
    engine_deadline = min(deadline, time.monotonic() + 100) if auto else deadline
    if _ENGINES[mode][0] == "demucs":
        model = mode.removeprefix("studio_")
        # XDG_CACHE_HOME is already portable (backends.runtime_tmp_env).
        env["TORCH_HOME"] = str(_torch_home(app, env, model))
        hf_root = _packed_hf_home(app, model, work)
        if hf_root:
            env["HF_HUB_OFFLINE"] = "1"
        else:
            hf_root = _hf_home_for_demucs(app, env, model)
        if hf_root is not None:
            env["HF_HOME"] = str(hf_root)
            env["HF_HUB_CACHE"] = str(hf_root / "hub")
            env["HUGGINGFACE_HUB_CACHE"] = str(hf_root / "hub")
        # Pin Demucs to aux_12g (e.g. RTX 3060) via worker GPU UUID roles so it never
        # collides with ACE-Step/Omni on primary_24g (e.g. RTX 3090), falling back cleanly on single-GPU/CPU.
        devices = _demucs_gpu_roles()
        aux_uuid = (devices.get("roles") or {}).get("aux_12g")
        if aux_uuid:
            env.update(devices["cuda_env"]["aux_12g"])
            gpu_lease_ctx = worker.gpu_lease(
                app,
                "aux_12g",
                owner="demucs",
                timeout_s=max(1.0, _remaining(engine_deadline)),
                device_uuid=aux_uuid,
            )
        # Demucs picks CUDA itself when its own Torch build supports it, else the CPU.
        # Forcing "-d cuda" would crash CPU-only installs.
        cmd = [cli, "-n", model, "-o", str(out), "--int24", str(source)]
    else:
        models = app / "data/runtime/audio-separator/models"
        backends._assert_no_symlinks(app, models, "separator models")
        models.mkdir(parents=True, exist_ok=True)
        env["AUDIO_SEPARATOR_MODEL_DIR"] = str(models)
        cmd = [cli, str(source), "--model_filename", _ROFORMER, "--model_file_dir", str(models),
               "--output_dir", str(out), "--output_format", "WAV"]

    def invoke(command):
        return subprocess.run(command, cwd=work, env=env, timeout=_remaining(engine_deadline),
                              capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)

    try:
        with gpu_lease_ctx:
            proc = invoke(cmd)
            if proc.returncode and "--int24" in cmd:
                reason = (proc.stderr or proc.stdout or "").lower()
                if "--int24" in reason and re.search(r"unrecognized|unknown|no such option|unsupported|unexpected", reason):
                    proc = invoke([arg for arg in cmd if arg != "--int24"])
    except subprocess.TimeoutExpired as exc:
        code = "separation.engine_failed" if auto else "separation.timeout"
        raise SeparationError(code, f"{mode} timed out") from exc
    except worker.WorkerError as exc:
        raise SeparationError("separation.engine_failed", f"{mode} GPU lease failed: {exc}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise SeparationError("separation.engine_failed", f"{mode} could not run: {exc}") from exc
    _remaining(deadline)
    if proc.returncode:
        reason = (proc.stderr or proc.stdout or "").strip()[-500:]
        raise SeparationError("separation.engine_failed", f"{mode} exited {proc.returncode}: {reason}")

    expected = _ENGINES[mode][2]
    files = {}
    for wav in out.rglob("*"):
        if wav.suffix.lower() != ".wav" or not wav.is_file():
            continue
        backends._assert_no_symlinks(out, wav, "separator output")
        # audio-separator uses <source>_(Vocals)_<model>.wav, Demucs uses vocals.wav.
        labels = re.findall(r"\((vocals|instrumental)\)", wav.stem.lower())
        stem = labels[-1] if labels else wav.stem.lower()
        if stem in expected:
            if stem in files:
                raise SeparationError("separation.engine_failed", f"Duplicate {stem} output")
            files[stem] = wav
    if files.keys() != set(expected):
        raise SeparationError("separation.engine_failed", f"{mode} did not produce {', '.join(expected)} WAVs")
    return files


def _stage(mode, files, work, name, ref_id, bpm, deadline):
    staged = []
    for stem in _ENGINES[mode][2]:
        _remaining(deadline)
        wav = work / f"{stem}.wav"
        try:
            info, peaks = sample_prep.convert_import(files[stem], wav, sample_prep.MAX_SAMPLE_BYTES,
                                                     deadline=deadline)
        except sample_prep.SamplePrepError as exc:
            _remaining(deadline)
            raise SeparationError("separation.engine_failed", f"Invalid {stem} WAV: {exc}") from exc
        frames = info.pop("frames")
        if len(peaks) < 128:
            peaks = [peaks[i * len(peaks) // 128] for i in range(128)]
        ref = {
            **info, "id": f"aref-stem-{uuid.uuid4().hex[:10]}", "name": f"{name} · {stem.title()}",
            "relative_path": f"data/samples/{info['sha256']}.wav", "role": stem, "bpm": bpm,
            "bars": round(frames / info["sample_rate"] * bpm / 240, 4),
            "peaks": peaks, "dsp_applied": [f"stem_split:{stem}"],
        }
        if ref_id:
            ref["source_audio_ref_id"] = ref_id
        staged.append((stem, wav, ref))
    return staged


def _publish(app, wav, ref, rollback):
    final = app / ref["relative_path"]
    backends._assert_no_symlinks(app, final, "stem WAV")
    final.parent.mkdir(parents=True, exist_ok=True)
    if final.exists():
        with final.open("rb") as existing:
            if hashlib.file_digest(existing, "sha256").hexdigest() != ref["sha256"]:
                raise SeparationError("separation.hash_mismatch", "Existing stem WAV has changed")
    else:
        # Publish while holding the project write lock. Never unlink reused content on rollback.
        wav.replace(final)
        rollback.callback(final.unlink, missing_ok=True)


def _register(app, con, pid, name, args, staged, deadline):
    def insert(section, record):
        con.execute("INSERT INTO daw_records(project_id,section,id,record_json) VALUES(?,?,?,?)",
                    (pid, section, record["id"], json.dumps(record, separators=(",", ":"))))

    stems = []
    with db.tx(con) as rollback:
        row = con.execute("SELECT revision FROM daw_projects WHERE id=?", (pid,)).fetchone()
        if row is None:
            raise SeparationError("sample.not_found", "Project not found")
        revision = row[0] + 1
        placement = {}
        mute = args.get("mute_source_clip_id")
        if mute is not None:
            try:
                clip = _record(con, pid, "clips", mute)
            except SeparationError as exc:
                raise SeparationError("separation.source_mismatch", "Source clip no longer exists") from exc
            ref_id = staged[0][2].get("source_audio_ref_id")
            if ref_id and clip.get("audio_ref_id") != ref_id:
                raise SeparationError("separation.source_mismatch", "Source clip changed during separation")
            placement = {k: clip[k] for k in (
                "start_tick", "length_ticks", "offset_ticks", "loop_enabled", "loop_length_ticks",
                "reverse", "gain_db", "fade_in_ticks", "fade_out_ticks",
            ) if k in clip}
            clip["muted"] = True
            con.execute("UPDATE daw_records SET record_json=? WHERE project_id=? AND section='clips' AND id=?",
                        (json.dumps(clip, separators=(",", ":")), pid, mute))
        if "start_tick" in args:
            placement["start_tick"] = args["start_tick"]
        tracks = {row[0] for row in con.execute(
            "SELECT id FROM daw_records WHERE project_id=? AND section='tracks'", (pid,))}
        for stem, wav, ref in staged:
            _remaining(deadline)
            _publish(app, wav, ref, rollback)
            insert("audio_refs", ref)
            item = {"stem": stem, "audio_ref_id": ref["id"],
                    **{k: ref[k] for k in ("relative_path", "sha256", "duration_s", "bars")}}
            if args.get("place_on_tracks", True):
                track_id = f"t-stem-{stem}"
                if track_id not in tracks:
                    insert("tracks", {
                        "id": track_id, "name": stem.title(), "kind": "audio", "role": stem,
                        "voice": "drums" if stem == "drums" else "synth", "color": _COLORS[stem],
                        "order": len(tracks), "gain": 1.0, "pan": 0.0, "mute": False, "solo": False,
                    })
                    tracks.add(track_id)
                clip_id = f"clip-stem-{uuid.uuid4().hex[:10]}"
                insert("clips", {
                    "id": clip_id, "track_id": track_id, "kind": "audio", "name": ref["name"],
                    "audio_ref_id": ref["id"], "start_tick": 0, "loop_enabled": False,
                    "length_ticks": max(120, round(ref["bars"] * 4 * sample_prep.PPQ)),
                    "gain_db": 0.0, "fade_in_ticks": 0, "fade_out_ticks": 0, **placement,
                })
                item.update(track_id=track_id, clip_id=clip_id)
            stems.append(item)
        now = time.time_ns()
        con.execute("UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?", (revision, now, pid))
        db.bump(con, "stem_split", now)
        _remaining(deadline)
    return {"project_id": pid, "revision": revision, "source_name": name, "stems": stems}


def separate_audio(app_dir: Path, con: sqlite3.Connection, proj: dict, args: dict, *,
                   deadline: float | None = None) -> dict:
    limit = time.monotonic() + 240
    deadline = min(deadline, limit) if deadline is not None else limit
    requested = str(args.get("quality_mode") or "auto").strip().lower()
    if requested not in QUALITY_MODES:
        raise SeparationError("separation.bad_mode", f"Choose one of {', '.join(QUALITY_MODES)}")
    app = Path(app_dir).resolve()
    try:
        backends.assert_off_c_drive(app, "app_dir")
        modes = _AUTO_ORDER if requested == "auto" else (requested,)
        for mode in modes:
            _remaining(deadline)
            if mode == "instant_dsp":
                result = sample_prep.split_audio_to_stems(con, proj, args, app_dir, deadline=deadline)
                return {**result, "separator_used": mode}
            exe = _ENGINES[mode][0]
            cli = _find_cli(app, exe)
            if not cli:
                if requested == "auto":
                    continue
                raise SeparationError("separation.engine_unavailable",
                                      f"Install {exe} in data/runtime/venv or on PATH off C:, or select instant_dsp.")
            source, name, ref_id, bpm = _source(app, con, proj, args)
            env, temp = backends.runtime_tmp_env(app)
            env.update(PYTHONDONTWRITEBYTECODE="1", TRANSFORMERS_CACHE=env["HF_HUB_CACHE"])
            work = temp / f"split-{uuid.uuid4().hex}"
            work.mkdir()
            try:
                try:
                    files = _run_cli(app, mode, cli, source, work, env, deadline, auto=requested == "auto")
                    staged = _stage(mode, files, work, name, ref_id, bpm, deadline)
                except SeparationError as exc:
                    if requested == "auto" and exc.code == "separation.engine_failed":
                        continue
                    raise
                _remaining(deadline)
                result = _register(app, con, proj["id"], name, args, staged, deadline)
                return {**result, "separator_used": mode}
            finally:
                shutil.rmtree(work, ignore_errors=True)
    except (backends.BackendError, sample_prep.SamplePrepError) as exc:
        raise SeparationError(exc.code, str(exc)) from exc
