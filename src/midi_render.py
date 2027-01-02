"""Offline MIDI-to-WAV renderer: optional FluidSynth + SoundFont, plus built-in pure-Python stereo synth."""
from __future__ import annotations

from array import array
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import uuid
import wave

import backends
import midi_io
from timemap import TimeMap

SAMPLE_RATE = 44100
# Stereo float buffers use at most ~202 MiB. Bound synthesis work separately
# so coincident long gates cannot turn a short file into hours of CPU time.
MAX_BUILTIN_SECONDS = 600.0
MAX_BUILTIN_EVENTS = 50_000
MAX_BUILTIN_VOICE_SECONDS = 7200.0
_RELEASE_SECONDS = {"pad": 0.35, "bass": 0.09, "pluck": 0.14, "lead": 0.16}
VALID_ENGINES = frozenset({"fluidsynth", "builtin", "auto"})


class RenderError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _is_symlink_or_junction(path: Path) -> bool:
    junction_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    if junction_tag and getattr(info, "st_reparse_tag", 0) == junction_tag:
        return True
    return False


def _prepare_renders_dir(app_dir: Path) -> Path:
    app_root = app_dir.resolve()
    data_dir = app_dir / "data"
    if _is_symlink_or_junction(data_dir):
        raise RenderError("render.symlink_forbidden", "data directory must not be a symlink")
    renders_dir = data_dir / "renders"
    if _is_symlink_or_junction(renders_dir):
        raise RenderError("render.symlink_forbidden", "renders directory must not be a symlink")
    renders_dir.mkdir(parents=True, exist_ok=True)
    if _is_symlink_or_junction(renders_dir):
        raise RenderError("render.symlink_forbidden", "renders directory must not be a symlink")
    try:
        renders_dir.resolve().relative_to(app_root)
    except ValueError:
        raise RenderError("render.unsafe_path", "renders directory escapes app directory") from None
    return renders_dir


def _checked_render_target(renders_dir: Path, filename: str) -> Path:
    if not filename or "/" in filename or "\\" in filename or ".." in filename or "\x00" in filename:
        raise RenderError("render.unsafe_path", f"Invalid render target filename: {filename!r}")
    target = renders_dir / filename
    if _is_symlink_or_junction(target):
        raise RenderError("render.symlink_forbidden", f"Render target {filename!r} must not be a symlink")
    return target


def _is_safe_local_sf(root: Path, cand: Path) -> bool:
    if cand.is_symlink() or not cand.is_file():
        return False
    try:
        resolved = cand.resolve()
        resolved.relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    if resolved.drive.upper() == "C:":
        return False
    parts = resolved.parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1].lower() == "mnt" and parts[2].lower() == "c":
        return False
    return True


def _find_soundfont(app_dir: Path) -> Path | None:
    env_sf = os.environ.get("ROCKO_DAW_SOUNDFONT", "").strip()
    if env_sf and Path(env_sf).is_file():
        return Path(env_sf)

    # Prefer app-managed SoundFonts installed via backend_install(backend="fluidsynth")
    runtime_sf_dir = app_dir / "data" / "runtime" / "soundfonts"
    if runtime_sf_dir.is_dir() and not runtime_sf_dir.is_symlink():
        receipt = runtime_sf_dir / "install.json"
        if receipt.is_file() and not receipt.is_symlink():
            try:
                doc = json.loads(receipt.read_text(encoding="utf-8"))
                sf_name = doc.get("soundfont_file") if isinstance(doc, dict) else None
                if isinstance(sf_name, str) and sf_name and "/" not in sf_name and "\\" not in sf_name and ".." not in sf_name:
                    preferred = runtime_sf_dir / sf_name
                    if _is_safe_local_sf(runtime_sf_dir, preferred):
                        return preferred
            except (OSError, ValueError):
                pass
        for ext in ("*.sf2", "*.sf3"):
            for hit in sorted(runtime_sf_dir.glob(ext)):
                if _is_safe_local_sf(runtime_sf_dir, hit):
                    return hit

    local_sf_dir = app_dir / "data" / "soundfonts"
    if local_sf_dir.is_dir() and not local_sf_dir.is_symlink():
        for ext in ("*.sf2", "*.sf3"):
            for hit in sorted(local_sf_dir.glob(ext)):
                if _is_safe_local_sf(local_sf_dir, hit):
                    return hit

    for root in (Path("/usr/share/sounds/sf2"), Path("/usr/share/soundfonts")):
        if root.is_dir():
            for ext in ("*.sf2", "*.sf3"):
                hits = sorted(root.glob(ext))
                if hits:
                    return hits[0]
    return None


def _track_role(track: dict) -> str:
    voice = str(track.get("voice") or "").strip().lower()
    name = str(track.get("name") or "").strip().lower()
    text = f"{voice} {name}"
    if track.get("channel") == 9 or any(
        tok in text for tok in ("drum", "kick", "snare", "clap", "hat", "hihat", "perc", "cymbal", "tom", "kit")
    ):
        return "drums"
    if any(tok in text for tok in ("bass", "sub", "808")):
        return "bass"
    if any(tok in text for tok in ("pad", "chord", "string", "atmo", "synth pad", "warm")):
        return "pad"
    if any(tok in text for tok in ("arp", "pluck", "bell", "keys", "piano", "mallet")):
        return "pluck"
    return "lead"


def _add_drum_hit(
    left: array,
    right: array,
    start_idx: int,
    pitch: int,
    amp: float,
    pan_l: float,
    pan_r: float,
) -> None:
    total = len(left)
    # Deterministic LCG noise for crisp snares/hats without mutating global RNG.
    seed = (start_idx * 1103515245 + pitch * 12345) & 0x7FFFFFFF

    # Support both General MIDI drum notes (35/36 kick, 38-40 snare) and
    # Rocko DAW piano-roll drum octave (C3=48/49 kick, D3=50/E3=52 snare).
    mod = pitch % 12
    is_kick = pitch in (35, 36) or (pitch >= 48 and mod in (0, 1))
    is_snare = pitch in (38, 39, 40) or (pitch >= 48 and mod in (2, 4))
    if is_kick:  # Kick drum: pitch-swept sub punch
        n = min(int(0.28 * SAMPLE_RATE), total - start_idx)
        phase = 0.0
        for i in range(n):
            t = i / SAMPLE_RATE
            freq = 44.0 + 96.0 * math.exp(-t * 32.0)
            phase += 2.0 * math.pi * freq / SAMPLE_RATE
            env = math.exp(-t * 12.0) * (1.0 if i > 40 else i / 40.0)
            click = 0.25 * math.exp(-t * 220.0)
            s = amp * 1.15 * (math.sin(phase) * env + click)
            idx = start_idx + i
            left[idx] += s * pan_l
            right[idx] += s * pan_r
    elif is_snare:  # Snare / Clap: body + crisp noise snap
        n = min(int(0.22 * SAMPLE_RATE), total - start_idx)
        for i in range(n):
            t = i / SAMPLE_RATE
            seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
            noise = (seed / 0x3FFFFFFF) - 1.0
            body = math.sin(2.0 * math.pi * 185.0 * t) * math.exp(-t * 28.0)
            snap = noise * math.exp(-t * 19.0)
            s = amp * 0.78 * (0.45 * body + 0.65 * snap)
            idx = start_idx + i
            left[idx] += s * pan_l
            right[idx] += s * pan_r
    else:  # Closed/Open Hi-Hat / Cymbal / Perc
        decay = 14.0 if pitch in (46, 49, 51) else 52.0
        dur = 0.26 if pitch in (46, 49, 51) else 0.075
        n = min(int(dur * SAMPLE_RATE), total - start_idx)
        prev = 0.0
        for i in range(n):
            t = i / SAMPLE_RATE
            seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
            raw = (seed / 0x3FFFFFFF) - 1.0
            # Simple 1st-order high-pass filter for crisp metallic shimmer.
            hp = raw - 0.85 * prev
            prev = raw
            s = amp * 0.42 * hp * math.exp(-t * decay)
            idx = start_idx + i
            left[idx] += s * pan_l
            right[idx] += s * pan_r


def _add_melodic_note(
    left: array,
    right: array,
    start_idx: int,
    dur_samples: int,
    pitch: int,
    amp: float,
    role: str,
    pan_l: float,
    pan_r: float,
) -> None:
    total = len(left)
    freq = 440.0 * (2.0 ** ((pitch - 69) / 12.0))
    w1 = 2.0 * math.pi * freq / SAMPLE_RATE
    release = int(_RELEASE_SECONDS.get(role, 0.16) * SAMPLE_RATE)

    if role == "pad":
        attack = int(0.14 * SAMPLE_RATE)
        w_det = w1 * 1.0045
        gain = amp * 0.34
    elif role == "bass":
        attack = int(0.008 * SAMPLE_RATE)
        w_det = w1 * 0.5
        gain = amp * 0.52
    elif role == "pluck":
        attack = int(0.004 * SAMPLE_RATE)
        w_det = w1 * 2.0
        gain = amp * 0.36
    else:  # lead
        attack = int(0.012 * SAMPLE_RATE)
        w_det = w1 * 1.003
        gain = amp * 0.38

    n = min(dur_samples + release, total - start_idx)
    if n <= 0:
        return

    for i in range(n):
        if i < attack:
            env = i / attack
        elif i < dur_samples:
            if role == "pluck":
                env = 0.25 + 0.75 * math.exp(-(i - attack) / (0.14 * SAMPLE_RATE))
            elif role == "bass":
                env = 0.65 + 0.35 * math.exp(-(i - attack) / (0.18 * SAMPLE_RATE))
            else:
                env = 1.0
        else:
            env = max(0.0, 1.0 - (i - dur_samples) / max(1, release))
            if role == "pluck":
                env *= 0.25 + 0.75 * math.exp(-max(0, dur_samples - attack) / (0.14 * SAMPLE_RATE))

        p1 = w1 * i
        if role == "bass":
            val = 0.65 * math.sin(p1) + 0.25 * math.sin(2.0 * p1) + 0.10 * math.sin(3.0 * p1)
            sl = sr = val
        elif role == "pad":
            p2 = w_det * i
            sl = 0.65 * math.sin(p1) + 0.35 * math.sin(p2)
            sr = 0.35 * math.sin(p1) + 0.65 * math.sin(p2 + 0.4)
        elif role == "pluck":
            val = 0.72 * math.sin(p1) + 0.22 * math.sin(w_det * i) + 0.08 * math.sin(3.0 * p1)
            sl = sr = val
        else:
            p2 = w_det * i
            val = 0.58 * math.sin(p1) + 0.24 * math.sin(2.0 * p1) + 0.18 * math.sin(p2)
            sl = sr = val

        g = gain * env
        idx = start_idx + i
        left[idx] += g * sl * pan_l
        right[idx] += g * sr * pan_r


def _audible_midi_tracks(project: dict) -> list[dict]:
    tracks = [t for t in project.get("tracks", []) if isinstance(t, dict)]
    any_solo = any(t.get("solo") for t in tracks)
    return [
        t for t in tracks
        if t.get("id") and t.get("kind", "midi") in ("midi", "sampler")
        and not (t.get("mute") or t.get("muted"))
        and (not any_solo or t.get("solo"))
    ]


def render_builtin(app_dir: Path, project: dict) -> dict:
    """Zero-dependency pure-Python polyphonic stereo 44.1 kHz WAV renderer."""
    pid = str(project["id"])
    rev = int(project.get("revision") or 1)
    try:
        clock = TimeMap.from_project(project)
    except ValueError as exc:
        raise RenderError("render.bad_field", f"Invalid tempo or meter map: {exc}") from exc

    tracks = {t["id"]: t for t in _audible_midi_tracks(project)}
    clips = {
        c["id"]: c
        for c in project.get("clips", [])
        if isinstance(c, dict) and c.get("id") and c.get("track_id") in tracks
        and not (c.get("mute") or c.get("muted"))
    }
    ordered_tids = sorted(tracks, key=lambda tid: (int(tracks[tid].get("order", 0)), tid))
    voices = {}
    for idx, tid in enumerate(ordered_tids):
        role = _track_role(tracks[tid])
        if role in ("drums", "bass"):
            pan = 0.0
        else:
            pan = (-0.28 if idx % 2 == 0 else 0.28)
        angle = (pan + 1.0) * math.pi * 0.25
        tr = tracks[tid]
        volume = tr.get("gain")
        if volume is None:
            volume = tr.get("volume", 0.85)
        voices[tid] = (role, max(0.0, min(1.5, float(volume))), math.cos(angle), math.sin(angle))

    events: list[tuple[int, int, int, float, str, float, float]] = []
    max_end_sec = 1.0
    notes_by_clip: dict[str, list[dict]] = {}
    for note in project.get("notes", []):
        cid = note.get("clip_id")
        if cid not in clips or note.get("mute") or note.get("muted"):
            continue
        notes_by_clip.setdefault(cid, []).append(note)

    # Inspect the first omitted gate, even if it starts entirely beyond the
    # duration limit. Merge lazily so caps keep the earliest notes across tracks.
    streams = (stream for cid, notes in notes_by_clip.items()
               for stream in midi_io.clip_note_streams(clips[cid], notes, clock=clock))
    warnings = []
    voice_seconds = 0.0
    for note, start_tick, len_ticks in heapq.merge(*streams, key=lambda gate: gate[1]):
        start_s = clock.tick_to_seconds(start_tick)
        if start_s >= MAX_BUILTIN_SECONDS:
            max_end_sec = max(max_end_sec, start_s + 0.6)
            break
        if len(events) >= MAX_BUILTIN_EVENTS:
            warnings.append(f"Built-in MIDI render truncated at the {MAX_BUILTIN_EVENTS} note event limit.")
            break
        end_s = clock.tick_to_seconds(start_tick + len_ticks)
        dur_s = end_s - start_s
        role, vol, pan_l, pan_r = voices[clips[note["clip_id"]]["track_id"]]
        # Budget a full kick decay for drums, and the actual release per melodic voice.
        duration = 0.28 if role == "drums" else dur_s + _RELEASE_SECONDS[role]
        voice_seconds += min(duration, MAX_BUILTIN_SECONDS - start_s)
        if voice_seconds > MAX_BUILTIN_VOICE_SECONDS:
            warnings.append(f"Built-in MIDI render truncated at {MAX_BUILTIN_VOICE_SECONDS:g} summed voice seconds.")
            break
        max_end_sec = max(max_end_sec, end_s + 0.6)
        pitch = max(0, min(127, int(note.get("pitch", 60))))
        vel = max(1, min(127, int(note.get("velocity", 90))))
        events.append((int(start_s * SAMPLE_RATE), max(1, int(dur_s * SAMPLE_RATE)),
                       pitch, (vel / 127.0) * vol, role, pan_l, pan_r))

    if max_end_sec > MAX_BUILTIN_SECONDS:
        warnings.append(f"Built-in MIDI render truncated at {MAX_BUILTIN_SECONDS:g} seconds including release tail.")
    duration_s = min(MAX_BUILTIN_SECONDS, max(1.0, max_end_sec))
    total_samples = int(duration_s * SAMPLE_RATE)
    left = array("f", [0.0]) * total_samples
    right = array("f", [0.0]) * total_samples

    for start_idx, dur_samples, pitch, amp, role, pan_l, pan_r in events:
        if start_idx >= total_samples:
            continue
        if role == "drums":
            _add_drum_hit(left, right, start_idx, pitch, amp, pan_l, pan_r)
        else:
            _add_melodic_note(left, right, start_idx, dur_samples, pitch, amp, role, pan_l, pan_r)

    # Master soft-clip + gentle normalization to ~-1.5 dBFS peak
    peak = 1e-6
    for i in range(total_samples):
        lv = math.tanh(left[i])
        rv = math.tanh(right[i])
        left[i] = lv
        right[i] = rv
        a = abs(lv)
        if a > peak:
            peak = a
        b = abs(rv)
        if b > peak:
            peak = b
    scale = (0.84 / peak) if peak > 0.05 else 1.0

    renders_dir = _prepare_renders_dir(app_dir)
    wav_path = _checked_render_target(renders_dir, f"{pid}-r{rev}.wav")
    token = f"{os.getpid()}.{uuid.uuid4().hex[:8]}"
    tmp_wav = renders_dir / f".{pid}-r{rev}.{token}.wav"
    try:
        with wave.open(str(tmp_wav), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.setnframes(total_samples)
            for start in range(0, total_samples, 65536):
                pcm = array("h")
                for i in range(start, min(start + 65536, total_samples)):
                    pcm.append(max(-32767, min(32767, int(left[i] * scale * 32767.0))))
                    pcm.append(max(-32767, min(32767, int(right[i] * scale * 32767.0))))
                wf.writeframesraw(pcm)
        with tmp_wav.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        size = tmp_wav.stat().st_size
        if _is_symlink_or_junction(wav_path):
            raise RenderError("render.symlink_forbidden", f"Render target {wav_path.name!r} must not be a symlink")
        os.replace(tmp_wav, wav_path)
    finally:
        tmp_wav.unlink(missing_ok=True)

    return {
        "relative_path": wav_path.relative_to(app_dir).as_posix(),
        "sha256": digest,
        "bytes": size,
        "engine": "builtin",
        "duration_s": round(duration_s, 3),
        "truncated": bool(warnings),
        "warnings": warnings,
    }


def _find_fluidsynth() -> str | None:
    return shutil.which("fluidsynth")


def _valid_instrument(path: Path, rate: int, depths: tuple[int, ...]) -> bool:
    if _is_symlink_or_junction(path) or not path.is_file():
        return False
    try:
        with wave.open(str(path), "rb") as wav:
            channels, width, sr, frames = wav.getparams()[:4]
            if channels != 2 or sr != rate or width * 8 not in depths or frames <= 0:
                return False
            wav.setpos(frames - 1)
            return len(wav.readframes(1)) == 2 * width
    except (OSError, EOFError, wave.Error, ValueError, OverflowError):
        return False


def render_track_wav(app_dir: Path, project: dict, track_id: str, *,
                     sample_rate: int = 48000, bit_depth: int = 24) -> Path | None:
    """Cache the isolated, pre-mixer FluidSynth output for one audible MIDI track."""
    track = next((t for t in _audible_midi_tracks(project) if t["id"] == track_id), None)
    fs = _find_fluidsynth()
    if not track or not fs:
        return None
    sf = _find_soundfont(app_dir)
    if sf is None:
        return None
    if (type(sample_rate) is not int or not 8000 <= sample_rate <= 192000
            or type(bit_depth) is not int or bit_depth not in (16, 24)):
        raise RenderError("render.bad_field", "Invalid instrument sample rate or bit depth")
    smf = midi_io.build({**project, "tracks": [track]})
    if not midi_io.parse(smf):  # Includes trims, mutes and loop expansion.
        return None
    settings = [str(Path(sf).resolve()), sample_rate, bit_depth, track.get("bank_msb"),
                track.get("bank_lsb"), midi_io.gm_program(track)]
    digest = hashlib.sha256(smf + json.dumps(settings).encode()).hexdigest()
    cache = app_dir / "data" / "cache" / "instruments"
    backends.assert_off_c_drive(cache, "instrument cache")
    if any(_is_symlink_or_junction(p) for p in (cache, *cache.absolute().parents)):
        raise RenderError("render.symlink_forbidden", "Instrument cache must not traverse links")
    cache.mkdir(parents=True, exist_ok=True)
    target = _checked_render_target(cache, f"fs-{digest[:16]}.wav")
    depths = (24, 16) if bit_depth == 24 else (16,)
    if _valid_instrument(target, sample_rate, depths):
        return target

    env = backends.runtime_tmp_env(app_dir)[0]
    bank = ["-o", "synth.midi-bank-select=mma"] if track.get("bank_lsb") else []
    with tempfile.TemporaryDirectory(dir=cache) as stage:
        mid, wav = Path(stage) / "track.mid", Path(stage) / "track.wav"
        mid.write_bytes(smf)
        formats = (["-O", "s24"], []) if bit_depth == 24 else ([],)
        for fmt in formats:
            wav.unlink(missing_ok=True)
            cmd = [fs, "-ni", "-r", str(sample_rate), *fmt, *bank,
                   "-T", "wav", "-F", str(wav), str(sf), str(mid)]
            try:
                proc = subprocess.run(cmd, env=env, capture_output=True, text=True,
                                      errors="replace", timeout=120, check=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise RenderError("fluidsynth.failed", str(exc)) from exc
            if _is_symlink_or_junction(wav):
                raise RenderError("render.symlink_forbidden", "Linked FluidSynth output")
            if proc.returncode == 0 and _valid_instrument(wav, sample_rate, depths):
                _checked_render_target(cache, target.name)
                os.replace(wav, target)
                return target
        detail = (proc.stderr or proc.stdout or "Invalid or truncated PCM output").strip()
        raise RenderError("fluidsynth.failed", f"FluidSynth failed ({proc.returncode}) {detail[:240]}")


def render(
    app_dir: Path,
    project_id: str,
    revision: int,
    midi_bytes: bytes | None,
    *,
    engine: str = "fluidsynth",
    project: dict | None = None,
) -> dict:
    mode = str(engine or "fluidsynth").strip().lower()
    if mode not in VALID_ENGINES:
        raise RenderError("render.bad_engine", f"engine must be one of {sorted(VALID_ENGINES)}")

    if mode == "builtin":
        if project is None:
            raise RenderError("render.project_required", "project dict is required for builtin render")
        return render_builtin(app_dir, project)

    fs = _find_fluidsynth()
    sf = _find_soundfont(app_dir) if fs else None

    if mode == "auto" and (not fs or sf is None):
        if project is None:
            raise RenderError("render.project_required", "project dict is required for builtin fallback")
        return render_builtin(app_dir, project)

    if not fs:
        raise RenderError(
            "fluidsynth.absent",
            "FluidSynth CLI is not installed. Pass engine='auto' or engine='builtin' for built-in stereo synth, or install optional fluidsynth + a .sf2 SoundFont.",
        )
    if sf is None:
        raise RenderError(
            "fluidsynth.soundfont_missing",
            "No .sf2/.sf3 SoundFont found under data/runtime/soundfonts/, data/soundfonts/, or /usr/share/sounds/sf2/. Run backend_install(backend='fluidsynth', accept_license=True) or pass engine='auto'/'builtin'.",
        )
    renders_dir = _prepare_renders_dir(app_dir)
    wav_path = _checked_render_target(renders_dir, f"{project_id}-r{revision}.wav")
    token = f"{os.getpid()}.{uuid.uuid4().hex[:8]}"
    tmp_mid = renders_dir / f".{project_id}-r{revision}.{token}.mid"
    tmp_wav = renders_dir / f".{project_id}-r{revision}.{token}.wav"
    try:
        if project is not None and (midi_bytes is None or any(
            t.get("mute") or t.get("muted") or t.get("solo") for t in project.get("tracks", [])
        )):
            try:
                midi_bytes = midi_io.build({**project, "tracks": _audible_midi_tracks(project)})
            except ValueError as exc:
                raise RenderError("daw.too_large", str(exc)) from exc
        if midi_bytes is None:
            raise RenderError("render.project_required", "MIDI bytes or a project are required")
        tmp_mid.write_bytes(midi_bytes)
        # FluidSynth's default GS mode honours Bank Select MSB but drops the LSB.
        uses_lsb = any(type(t.get("bank_lsb")) is int and t["bank_lsb"] > 0
                       for t in (project or {}).get("tracks", []) if isinstance(t, dict))
        bank_mode = ["-o", "synth.midi-bank-select=mma"] if uses_lsb else []
        proc = subprocess.run(
            [fs, "-ni", *bank_mode, "-F", str(tmp_wav), "-r", "44100", str(sf), str(tmp_mid)],
            env=backends.runtime_tmp_env(app_dir)[0],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0 or not tmp_wav.is_file() or _is_symlink_or_junction(tmp_wav):
            raise RenderError(
                "fluidsynth.failed",
                f"FluidSynth failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()[:240]}",
            )
        raw = tmp_wav.read_bytes()
        if _is_symlink_or_junction(wav_path):
            raise RenderError("render.symlink_forbidden", f"Render target {wav_path.name!r} must not be a symlink")
        os.replace(tmp_wav, wav_path)
    finally:
        tmp_mid.unlink(missing_ok=True)
        tmp_wav.unlink(missing_ok=True)
    return {
        "relative_path": wav_path.relative_to(app_dir).as_posix(),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
        "engine": "fluidsynth",
        "truncated": False,
        "warnings": [],
    }
