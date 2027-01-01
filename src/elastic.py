"""Offline pitch, time, sample-rate and transient processing for project PCM."""
from __future__ import annotations

from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import uuid
import wave

import backends
import db
import sample_prep as sp
from timemap import TimeMap

try:
    import numpy as _np
except ImportError:  # pragma: no cover
    _np = None


class ElasticError(RuntimeError):
    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra


def _number(value, label, low, high):
    if type(value) not in (int, float) or not low <= value <= high:
        raise ElasticError("elastic.bad_field", f"{label} must be in {low}..{high}")
    return float(value)


def _kernel(phase, cutoff):
    taps = []
    for k in range(-15, 17):
        x = math.pi * (k - phase)
        a = x / 16
        window = 0.35875 + 0.48829 * math.cos(a) + 0.14128 * math.cos(2*a) + 0.01168 * math.cos(3*a)
        taps.append(window * (math.sin(cutoff * x) / x if x else cutoff))
    total = sum(taps)
    return tuple(t / total for t in taps)


def resample_sinc(samples: list[float], ratio: float, src_sr: int | None = None) -> list[float]:
    """32-tap Blackman-Harris polyphase SRC. The ratio is input frames per output frame."""
    if type(ratio) not in (int, float) or not math.isfinite(ratio) or ratio <= 0:
        raise ElasticError("elastic.bad_field", "Resampling requires a positive finite ratio")
    if not len(samples) or ratio == 1:
        return list(samples)
    if len(samples) / ratio >= sp.MAX_SAMPLE_FRAMES + 0.5:
        raise ElasticError("sample.too_long", "Resampled output exceeds the sample frame limit")
    count = max(1, round(len(samples) / ratio))
    cutoff = min(1.0, 1.0 / ratio) * 0.92
    # Use the exact, small phase bank for audio clocks (147/160, etc.).
    # For arbitrary transpositions bound the bank without accumulating drift.
    fraction = Fraction(ratio).limit_denominator(16384)
    phases = fraction.denominator if float(fraction) == ratio else 16384
    if _np is None or count < 256:
        data = [samples[0]] * 15 + list(samples) + [samples[-1]] * 17
        bank = {}
        out = []
        for i in range(count):
            start, phase = divmod(round(i * ratio * phases), phases)
            if phase not in bank:
                bank[phase] = _kernel(phase / phases, cutoff)
            out.append(math.sumprod(data[start:start + 32], bank[phase]))
        return out

    np = _np
    data = np.pad(np.asarray(samples, dtype=np.float64), (15, 17), mode="edge")
    windows = np.lib.stride_tricks.sliding_window_view(data, 32)
    x = np.arange(-15, 17) - np.arange(phases)[:, None] / phases
    a = math.pi * x / 16
    bank = np.sinc(x * cutoff) * (0.35875 + 0.48829 * np.cos(a)
                                 + 0.14128 * np.cos(2*a) + 0.01168 * np.cos(3*a))
    bank /= bank.sum(axis=1, keepdims=True)
    out = np.empty(count, dtype=np.float64)
    for lo in range(0, count, 8192):
        hi = min(count, lo + 8192)
        indices = np.rint(np.arange(lo, hi) * ratio * phases).astype(np.int64)
        starts, phase = np.divmod(indices, phases)
        out[lo:hi] = np.einsum("ij,ij->i", windows[starts], bank[phase])
    return out.tolist()


def has_rubberband() -> str | None:
    for name in ("rubberband-r3", "rubberband"):
        found = shutil.which(name)
        if found:
            return found
        path = Path("/usr/bin") / name
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def _safe_path(path: Path) -> None:
    try:
        backends.assert_off_c_drive(path, "elastic audio")
    except backends.BackendError as exc:
        raise ElasticError("elastic.c_drive_forbidden", str(exc)) from exc
    if ".." in path.parts or any(sp._is_symlink_or_junction(p) for p in (path, *path.absolute().parents)):
        raise ElasticError("elastic.symlink_forbidden", "Audio paths must not traverse links or '..'")


def _read(path):
    _safe_path(path)
    try:
        return sp.read_wav_stereo_float(path)
    except sp.SamplePrepError as exc:
        raise ElasticError(exc.code, str(exc)) from exc


def _warp_points(markers, sr, frames, stretch):
    if markers is not None and not isinstance(markers, list):
        raise ElasticError("elastic.bad_field", "markers must be a list")
    points = []
    for marker in markers or []:
        if not isinstance(marker, dict):
            raise ElasticError("elastic.bad_field", "Each marker requires src_s and dst_s")
        src = round(sr * _number(marker.get("src_s"), "src_s", 0, frames / sr))
        dst = round(sr * _number(marker.get("dst_s"), "dst_s", 0, sp.MAX_SAMPLE_FRAMES / sr))
        if points and (src <= points[-1][0] or dst <= points[-1][1]):
            raise ElasticError("elastic.bad_field", "Warp markers must increase in both coordinates")
        points.append((src, dst))
    if len(points) < 2:
        return [], stretch
    if points[-1][0] == frames and stretch == 1.0:
        stretch = points[-1][1] / frames
    end_src, end_dst = points[-1]
    total = round(frames * stretch)
    if end_dst > total or (end_src == frames) != (end_dst == total):
        raise ElasticError("elastic.bad_field", "Last warp marker conflicts with the stretched duration")
    return points, stretch


def _varispeed(samples, points, stretch, speed):
    if not points:
        return resample_sinc(samples, speed / stretch)
    # Apply piecewise time maps even without Rubber Band. Pitch changes scale
    # the destination timeline as well because this path couples time and pitch.
    result = []
    start = 0
    for src, dst in [*points, (len(samples), round(len(samples) * stretch))]:
        count = round(dst / speed) - len(result)
        if count > 0:
            if src > start:
                result.extend(resample_sinc(samples[start:src], (src - start) / count))
            else:
                result.extend([0.0] * count)
        start = src
    return result


def _rubberband(exe, app_dir, src, work, stretch, pitch, mode, formants, points):
    out = work / "processed.wav"
    cmd = [exe, "--fine"]
    if mode == "r3_percussive":
        cmd.extend(["--crisp", "5"])
    if formants or mode == "r3_formant":
        cmd.append("-F")
    cmd.extend(["-t", str(stretch), "-p", str(pitch)])
    if points:
        mapping = work / "timemap.txt"
        mapping.write_text("".join(f"{s} {d}\n" for s, d in points), encoding="ascii")
        cmd.extend(["--timemap", str(mapping)])
    try:
        proc = subprocess.run([*cmd, str(src.resolve()), str(out)], capture_output=True,
                              text=True, errors="replace", check=False, timeout=240,
                              env=backends.runtime_tmp_env(app_dir)[0])
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise ElasticError("elastic.rubberband_failed", str(exc)) from exc
    if proc.returncode or not out.is_file():
        detail = (proc.stderr or proc.stdout or "No WAV produced").strip()[:240]
        raise ElasticError("elastic.rubberband_failed", f"Rubber Band failed ({proc.returncode}) {detail}")
    return _read(out)


def render_warped_wav(app_dir: Path, src_path: Path, *, time_ratio: float = 1.0,
                      pitch_semitones: float = 0.0, fine_cents: float = 0.0,
                      mode: str = "r3_finer", formant_preserve: bool = False,
                      markers: list[dict] | None = None, target_sr: int | None = None) -> tuple[Path, dict]:
    """Atomically publish stereo PCM24, keyed by input bytes and all processing settings."""
    _safe_path(src_path)
    cache = app_dir / "data" / "cache" / "warped"
    _safe_path(cache)
    if mode not in ("r3_finer", "r3_percussive", "r3_formant", "varispeed"):
        raise ElasticError("elastic.bad_field", "Unsupported warp mode")
    if type(formant_preserve) is not bool:
        raise ElasticError("elastic.bad_field", "formant_preserve must be boolean")
    stretch = _number(time_ratio, "time_ratio", 1/64, 64)
    pitch = _number(pitch_semitones, "pitch_semitones", -96, 96) + _number(fine_cents, "fine_cents", -1200, 1200) / 100
    try:
        with wave.open(str(src_path), "rb") as wav:
            channels, width, sr, frames = wav.getparams()[:4]
            if (channels not in (1, 2) or width not in (1, 2, 3, 4) or not 8000 <= sr <= 192000
                    or not 0 < frames <= sp.MAX_SAMPLE_FRAMES):
                raise ElasticError("elastic.bad_wav", "Unsupported WAV format or length")
        with src_path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256")
    except (wave.Error, EOFError, OSError) as exc:
        raise ElasticError("elastic.bad_wav", str(exc)) from exc
    rate = sr if target_sr is None else target_sr
    if type(rate) is not int or not 8000 <= rate <= 192000:
        raise ElasticError("elastic.bad_field", "target_sr must be an integer in 8000..192000")
    points, stretch = _warp_points(markers, sr, frames, stretch)
    exe = None if mode == "varispeed" else has_rubberband()
    speed = 1.0 if exe else 2 ** (pitch / 12)
    if frames * stretch / speed * max(1, rate / sr) > sp.MAX_SAMPLE_FRAMES:
        raise ElasticError("sample.too_long", "Warped audio exceeds the sample frame limit")
    settings = [1, exe, mode, stretch, pitch, formant_preserve, points, rate]
    digest.update(json.dumps(settings, separators=(",", ":")).encode())
    path = cache / f"warp-{digest.hexdigest()[:16]}.wav"
    _safe_path(path)
    info = dict(engine="rubberband" if exe else "sinc_fallback", mode=mode,
                tempo_preserved=bool(exe or not pitch), time_ratio=stretch,
                pitch_semitones=pitch, sample_rate=rate, bit_depth=24)
    if path.is_file():
        try:
            cached = backends.inspect_wav_file(path)
            if (cached["sample_width"], cached["channels"], cached["sample_rate"]) == (3, 2, rate):
                return path, {**info, **cached, "frames": cached["nframes"], "cached": True}
        except (backends.BackendError, OSError, EOFError):
            pass
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as stage:
        work = Path(stage)
        if exe:
            # The CLI retains the input PCM width for WAV-to-WAV processing.
            # Promote narrow input before processing so its result has 24-bit precision.
            if width < 3:
                promoted = work / "source.wav"
                sp.write_wav_stereo_pcm24(promoted, *_read(src_path))
                src_path = promoted
            left, right, actual_sr = _rubberband(exe, app_dir, src_path, work, stretch, pitch,
                                                 mode, formant_preserve, points)
        else:
            left, right, actual_sr = _read(src_path)
            left = _varispeed(left, points, stretch, speed)
            right = _varispeed(right, points, stretch, speed)
        if rate != actual_sr:
            left = resample_sinc(left, actual_sr / rate)
            right = resample_sinc(right, actual_sr / rate)
        staged = work / "stereo.wav"
        wav_info = sp.write_wav_stereo_pcm24(staged, left, right, rate)
        _safe_path(path)
        os.replace(staged, path)
    return path, {**info, **wav_info, "nframes": wav_info["frames"], "cached": False}


def _onsets(left, right, sr, sensitivity, gap):
    """Half-wave flux in two bands (broadband and first difference), at 5 ms hops."""
    sensitivity = _number(sensitivity, "sensitivity", 0, 1)
    gap = _number(gap, "min_gap_s", 0, 3600)
    hop = max(1, round(sr * 0.005))
    count = (len(left) + hop - 1) // hop
    powers = [0.0] * count
    treble = [0.0] * count
    for signal in (left, right):
        if _np is not None:
            data = _np.asarray(signal, dtype=_np.float64)
            diff = _np.diff(data, prepend=0.0)
            starts = _np.arange(0, len(data), hop)
            powers = _np.add(powers, _np.add.reduceat(data * data, starts))
            treble = _np.add(treble, _np.add.reduceat(diff * diff, starts))
        else:
            prev = 0.0
            for i in range(count):
                samples = signal[i*hop:(i+1)*hop]
                powers[i] += math.sumprod(samples, samples)
                total = 0.0
                for sample in samples:
                    total += (sample - prev) ** 2
                    prev = sample
                treble[i] += total
    flux = []
    prev_lo = prev_hi = 0.0
    for a, b in zip(powers, treble):
        lo, hi = math.sqrt(a / hop), math.sqrt(b / hop)
        flux.append(max(0.0, hi - prev_hi) + 0.2 * max(0.0, lo - prev_lo))
        prev_lo, prev_hi = lo, hi
    # Local peak picking relative to the preceding 100 ms rejects sustained tones.
    floor = max(1e-6, max(flux) * (0.01 + 0.24 * (1 - sensitivity) ** 2))
    result = []
    for i, value in enumerate(flux):
        if value < floor or value < max(flux[max(0, i-2):i+3]):
            continue
        history = flux[max(0, i-20):i]
        threshold = (5 - 3 * sensitivity) * sum(history) / max(1, len(history))
        if value <= threshold:
            continue
        first, end = i * hop, min(len(left), (i+1) * hop)
        # Refine an isolated click to the sample instead of reporting the hop boundary.
        peak = max(max(map(abs, left[first:end])), max(map(abs, right[first:end])))
        while first < end and max(abs(left[first]), abs(right[first])) < peak * 0.1:
            first += 1
        time_s = first / sr
        if not result or first - round(result[-1] * sr) >= gap * sr:
            result.append(time_s)
    return result


def detect_transients(src_path: Path, *, sensitivity: float = 0.5, min_gap_s: float = 0.06) -> list[float]:
    """Return transient positions in seconds, including onsets at frame zero."""
    return _onsets(*_read(src_path), sensitivity, min_gap_s)


def _record(con, pid, section, key):
    if not isinstance(key, str) or not key.strip():
        raise ElasticError("daw.bad_field", f"Expected a {section} id")
    row = con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section=? AND id=?",
                      (pid, section, key)).fetchone()
    if not row:
        raise ElasticError("daw.not_found", f"Missing {section} record {key!r}")
    return json.loads(row[0])


def _stage_ref(app_dir, work, name, left, right, sr, ref, action):
    """A cache can be evicted. Publish project references under outputs instead."""
    rid = "aref-" + uuid.uuid4().hex
    staged = work / f"{rid}.wav"
    info = sp.write_wav_stereo_pcm24(staged, left, right, sr)
    final = work.parent / f"elastic-{info['sha256'][:24]}.wav"
    record = dict(id=rid, name=name[:80], relative_path=final.relative_to(app_dir).as_posix(),
                  role=ref.get("role", "other"), peaks=sp.compute_waveform_peaks(left, right),
                  bit_depth=24, dsp_applied=[action], **info)
    if ref.get("id"):
        record["source_audio_ref_id"] = ref["id"]
    return staged, final, record


def _slice_sampler(app_dir, work, audio, onsets, ref, args, track):
    left, right, sr = audio
    limit = args.get("max_slices", 16)
    note = args.get("start_note", 36)
    if type(limit) is not int or not 1 <= limit <= 128 or type(note) is not int or not 0 <= note <= 127:
        raise ElasticError("elastic.bad_field", "Expected max_slices in 1..128 and start_note in 0..127")
    if not onsets:
        raise ElasticError("elastic.no_transients", "No onsets found for slicing")
    if track is None:
        track = dict(id="t-" + uuid.uuid4().hex, kind="sampler", voice="drums",
                     name=str(args.get("name") or "Slices")[:80], gain=1.0, pan=0.0, drum_pads=[])
    if track.get("kind") != "sampler":
        raise ElasticError("elastic.bad_field", "Slice destination must be a sampler track")
    pads = {p["note"]: p for p in track.get("drum_pads", [])}
    files, ids = [], []
    boundaries = [round(t * sr) for t in onsets] + [len(left)]
    for i in range(min(limit, 128 - note, len(onsets))):
        start, stop = boundaries[i:i+2]
        name = f"Slice {i+1}"
        staged = _stage_ref(app_dir, work, name, left[start:stop], right[start:stop], sr, ref, "slice")
        files.append(staged)
        rid = staged[2]["id"]
        ids.append(rid)
        pads[note+i] = dict(name=name, note=note+i, audio_ref_id=rid, gain=1.0, pan=0.0)
    track["drum_pads"] = [pads[n] for n in sorted(pads)]
    return files, track, dict(track_id=track["id"], audio_ref_ids=ids, slice_count=len(ids))


def _elastic_action(app_dir, con, project, args):
    # Import lazily because the app entrypoint also imports the DSP modules.
    import main
    from automation import validate_clip_record

    pid = project.get("id")
    action = args.get("action")
    if args.get("project_id", pid) != pid or not pid:
        raise ElasticError("daw.bad_field", "Invalid project_id")
    args = {**args, "project_id": pid}
    if action not in ("warp", "pitch_shift", "time_stretch", "detect_transients", "slice_to_sampler", "align_downbeat"):
        raise ElasticError("elastic.bad_field", "Unknown audio_elastic action")
    read_only = action == "detect_transients"
    with db.read_tx(con):
        if read_only and not ({"request_id", "expected_revision"} & args.keys()):
            _, rev = main._proj(con, pid)
        else:
            rev, _, replay = main._check_action(con, args, "audio_elastic")
            if replay is not None:
                return replay
        clip = _record(con, pid, "clips", args["clip_id"]) if args.get("clip_id") else {}
        if clip and args.get("audio_ref_id") and args["audio_ref_id"] != clip.get("audio_ref_id"):
            raise ElasticError("elastic.bad_field", "The audio reference does not belong to this clip")
        rid = args.get("audio_ref_id") or clip.get("audio_ref_id")
        if rid and args.get("relative_path"):
            raise ElasticError("elastic.bad_field", "Choose an audio reference or relative_path")
        ref = _record(con, pid, "audio_refs", rid) if rid else {}
        relative = ref.get("relative_path") or args.get("relative_path") or clip.get("relative_path")
        src = sp._checked_data_file(app_dir, relative)
        track_id = args.get("place_on_track_id") or args.get("track_id")
        track = _record(con, pid, "tracks", track_id) if track_id else None
        timeline = con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section='meta' "
                               "AND id='timeline'", (pid,)).fetchone()
    result = dict(project_id=pid, action=action, revision=rev)
    if action in ("detect_transients", "slice_to_sampler", "align_downbeat"):
        audio = _read(src)
        onsets = _onsets(*audio, args.get("sensitivity", 0.5), args.get("min_gap_s", 0.06))
        if read_only:
            return dict(result, transients_s=onsets[:1500], transient_count=len(onsets),
                        truncated=len(onsets) > 1500)

    dest = app_dir / "data" / "outputs" / "samples" / hashlib.sha256(pid.encode()).hexdigest()[:16]
    _safe_path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest) as tmp:
        work = Path(tmp)
        records = []
        if action == "slice_to_sampler":
            files, track, details = _slice_sampler(app_dir, work, audio, onsets, ref, args, track)
            records.append(("tracks", track))
            result.update(details)
        else:
            if action == "align_downbeat":
                left, right, sr = audio
                downbeat = args.get("downbeat_s", onsets[0] if onsets else None)
                if downbeat is None:
                    raise ElasticError("elastic.no_transients", "No downbeat detected")
                frame = round(sr * _number(downbeat, "downbeat_s", 0, (len(left)-1) / sr))
                left, right = left[frame:], right[frame:]
                result["downbeat_s"] = frame / sr
            else:
                options = {k: args[k] for k in ("pitch_semitones", "fine_cents", "time_ratio",
                           "mode", "formant_preserve", "markers", "target_sr") if k in args}
                if "sample_rate" in args:
                    options.setdefault("target_sr", args["sample_rate"])
                warped, details = render_warped_wav(app_dir, src, **options)
                left, right, sr = _read(warped)
                result.update(details)
            name = str(args.get("name") or f"{ref.get('name', src.stem)} {action}")
            files = [_stage_ref(app_dir, work, name, left, right, sr, ref, action)]
            new_ref = files[0][2]
            result.update(audio_ref_id=new_ref["id"], relative_path=new_ref["relative_path"],
                          duration_s=new_ref["duration_s"], sample_rate=sr, bit_depth=24)
            if clip or track:
                if clip and not (clip.get("kind") == "audio" or clip.get("audio_ref_id") or clip.get("relative_path")):
                    raise ElasticError("elastic.bad_field", "Expected an audio clip")
                tm = TimeMap.from_project({**project, "meta": [json.loads(timeline[0])]} if timeline else project)
                start = args.get("target_tick", args.get("start_tick", clip.get("start_tick", 0)))
                if type(start) is not int or start < 0:
                    raise ElasticError("elastic.bad_field", "Clip start must be a nonnegative tick")
                duration_ticks = round(tm.seconds_to_tick(tm.tick_to_seconds(start) + len(left)/sr) - start)
                if not clip:
                    clip = dict(id="clip-" + uuid.uuid4().hex, track_id=track_id, name=name[:80])
                clip.update(kind="audio", audio_ref_id=new_ref["id"], relative_path=new_ref["relative_path"],
                            start_tick=start)
                # A tempo-preserving pitch change must keep trims and loop repetitions.
                if (action != "pitch_shift" or not result.get("tempo_preserved")
                        or not clip.get("length_ticks")):
                    clip.update(length_ticks=max(1, duration_ticks), offset_ticks=0)
                    if clip.get("loop_enabled"):
                        clip["loop_length_ticks"] = clip["length_ticks"]
                records.append(("clips", validate_clip_record(clip)))
                result.update(clip_id=clip["id"], track_id=clip["track_id"])
        # Only acquire the writer lock after processing. Recheck for races and
        # revert new files together with SQLite changes on any publication error.
        with db.tx(con) as rollback:
            rev, digest, replay = main._check_action(con, args, "audio_elastic")
            if replay is not None:
                return replay
            for staged, final, record in files:
                sp._publish_output(app_dir, staged, final, rollback)
                main._put_record(con, pid, "audio_refs", record)
            for section, record in records:
                main._put_record(con, pid, section, record)
            result["revision"] = rev + 1
            now = time.time_ns()
            con.execute("UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?", (rev + 1, now, pid))
            db.bump(con, "audio_elastic", now)
            return main._remember(con, pid, args["request_id"].strip(), "audio_elastic", digest, result)


def elastic_action(app_dir: Path, con, project: dict, args: dict) -> dict:
    """Read onsets or publish a warp, pitch shift, stretch, aligned take or sampler slices.

    A source may be an audio_ref_id, data-relative path, or clip_id. Supplying
    clip_id replaces that clip's reference. Other renders create a new take.
    """
    try:
        return _elastic_action(app_dir, con, project, args)
    except (backends.BackendError, sp.SamplePrepError) as exc:
        raise ElasticError(exc.code, str(exc), **getattr(exc, "extra", {})) from exc
    except (ValueError, TypeError, OSError) as exc:
        raise ElasticError("elastic.failed", str(exc)) from exc
