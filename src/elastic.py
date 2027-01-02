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
import sys
import tempfile
import time
import uuid
import wave

import audio_meter
import backends
import db
import instrument_packs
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
        with audio_meter.open_wav(src_path) as wav:
            channels, width, sr, frames = wav.channels, wav.width, wav.rate, wav.frames
            if (channels not in (1, 2) or not 8000 <= sr <= 192000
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


def _yin_pitch(frame, rate):
    """First reliable minimum of YIN's cumulative mean normalized difference."""
    low = max(2, int(rate / 1550))
    high = min(len(frame) // 2 - 1, int(rate / 50))
    if high <= low:
        return None
    width = len(frame) - high - 1
    base = frame[:width]
    energy = math.sumprod(base, base)
    shifted = energy
    curve, total = [1.0], 0.0
    for lag in range(1, high + 2):
        shifted += frame[width+lag-1]**2 - frame[lag-1]**2
        diff = max(0.0, energy + shifted - 2*math.sumprod(base, frame[lag:lag+width]))
        total += diff
        curve.append(diff*lag/total if total > 1e-12 else 1.0)
        if lag > low and curve[-2] < .16 and curve[-1] >= curve[-2]:
            a, b, c = curve[-3:]
            shift = .5*(a-c) / max(1e-12, a-2*b+c)
            hz = rate / (lag-1 + max(-.5, min(.5, shift)))
            return 69 + 12*math.log2(hz/440)
    return None


def _yin_notes(audio, min_length):
    """Monophonic contour at 10 ms hops with energy gating and re-attack detection."""
    left, right, sr = audio
    stride = max(1, sr // 8000)
    rate = sr / stride
    hop = round(rate * .01)
    half = round(rate * .024)
    # Box-filter before decimation. Keep the stronger channel for an
    # out-of-phase stereo recording that would cancel when summed.
    channel = left if math.sumprod(left, left) >= math.sumprod(right, right) else right
    data = [sum(channel[i:i+stride])/stride for i in range(0, len(channel), stride)]
    levels = []
    for i in range(0, len(data), hop):
        block = data[i:i+hop]
        levels.append(math.sqrt(math.sumprod(block, block)/len(block)))
    floor = max(.0001, max(levels, default=0)*.025)
    contour = []
    for i, level in enumerate(levels):
        center = i*hop + hop//2
        lo = max(0, min(center-half, len(data)-2*half))
        contour.append(_yin_pitch(data[lo:lo+2*half], rate) if level > floor else None)
    # Bridge individual unstable windows, but preserve actual rests.
    for i in range(1, len(contour)-1):
        prev, cur, nxt = contour[i-1:i+2]
        if (levels[i] > floor and prev is not None and nxt is not None and abs(prev-nxt) < .45
                and (cur is None or abs(cur-prev) > .7)):
            contour[i] = (prev+nxt)/2
    notes = []
    begin, key = 0, None
    for i, pitch in enumerate([*contour, None]):
        onset = (pitch is not None and i-begin >= 5 and
                 levels[i] > max(floor, 2.1*max(levels[i-2:i])))
        if key is not None and (pitch is None or abs(pitch-key) > .72 or onset):
            start, stop = begin*hop/rate, min(i*hop/rate, len(left)/sr)
            if stop - start >= min_length - 1e-6:
                velocity = min(127, max(1, round(158*math.sqrt(max(levels[begin:i])))))
                bends = [(k*hop/rate, round((contour[k]-key)*4096)) for k in range(begin, i)]
                notes.append((start, stop, key, velocity, bends))
            key = None
        if key is None and pitch is not None:
            begin, key = i, round(pitch)
    return notes


_BASIC_PITCH_RUNNER = """
import json, sys
from basic_pitch import FilenameSuffix, build_icassp_2022_model_path
from basic_pitch.inference import predict
_, midi, _ = predict(sys.argv[1], model_or_model_path=build_icassp_2022_model_path(FilenameSuffix.onnx))
rows = []
for part in midi.instruments:
    for note in part.notes:
        bends = [(float(b.time), int(b.pitch)) for b in part.pitch_bends if note.start <= b.time < note.end]
        rows.append((float(note.start), float(note.end), int(note.pitch), int(note.velocity), bends))
with open(sys.argv[2], "w", encoding="utf-8") as stream:
    json.dump(rows, stream)
"""


def _basic_pitch(app_dir, src):
    if not instrument_packs.list_packs(app_dir, category="elastic_midi", installed_only=True):
        return None
    folder = instrument_packs.pack_storage_root(app_dir) / "ai-basic-pitch"
    python = backends._venv_python(folder / "venv")
    script = next((folder / n for n in ("basic_pitch_worker.py", "worker.py") if (folder / n).is_file()), None)
    if not (python or script):
        return None
    cache = app_dir / "data/cache/transcription"
    _safe_path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as temp:
        work = Path(temp).absolute()
        output = work / "notes.json"
        cmd = [str(python or sys.executable), "-B", "-s"]
        if script:
            cmd.extend([str(script.absolute()), "--input", str(src), "--output", str(output)])
        else:
            cmd.extend(["-c", _BASIC_PITCH_RUNNER, str(src), str(output)])
        proc = subprocess.run(cmd, timeout=300, capture_output=True, cwd=work,
                              env=instrument_packs.worker_env(work), check=False)
        _safe_path(output)
        if proc.returncode or not output.is_file() or output.stat().st_size > 16*1024**2:
            return None
        raw = json.loads(output.read_text("utf-8"))
        if isinstance(raw, dict):
            raw = raw["notes"]
        notes = []
        for row in raw:
            if isinstance(row, dict):
                row = [row["start_s"], row["end_s"], row["pitch"], row.get("velocity", 90), row.get("bends", [])]
            start, stop, pitch, velocity, *extra = row
            if not (0 <= start < stop < 86400 and 0 <= pitch <= 127 and 0 < velocity <= 127):
                raise ValueError("Invalid Basic Pitch result")
            points = [(float(t), int(value)) for t, value in (extra[0] if extra else []) if start <= t < stop]
            notes.append((start, stop, round(pitch), max(1, round(velocity)), points))
        return notes


def _transcribe(app_dir, src, track, source_clip, project, args):
    from automation import validate_clip_record
    if track and track.get("kind", "midi") != "midi":
        raise ElasticError("elastic.bad_field", "Transcription destination must be a MIDI track")
    start = args.get("target_tick", args.get("start_tick", source_clip.get("start_tick", 0)))
    bends = args.get("include_pitch_bend", args.get("include_pitch_bends",
                     args.get("pitch_bend", args.get("pitch_bends", False))))
    if type(start) is not int or start < 0 or type(bends) is not bool:
        raise ElasticError("elastic.bad_field", "Expected a nonnegative start tick and boolean pitch bend flag")
    minimum = _number(args.get("min_note_s", .05), "min_note_s", .02, 10)
    engine = "basic_pitch"
    try:
        rows = _basic_pitch(app_dir, src)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, OverflowError):
        rows = None
    audio = _read(src)
    duration = len(audio[0])/audio[2]
    tm = TimeMap.from_project(project)
    origin = source_clip.get("start_tick", 0)
    offset = tm.tick_to_seconds(origin + (source_clip.get("offset_ticks") or 0)) - tm.tick_to_seconds(origin)
    duration -= offset
    if source_clip.get("length_ticks"):
        visible = tm.tick_to_seconds(origin + source_clip["length_ticks"]) - tm.tick_to_seconds(origin)
        duration = min(duration, visible)
    if duration <= 0:
        raise ElasticError("elastic.no_notes", "The clip window is outside the audio source")
    if not rows:
        left, right, rate = audio
        lo, hi = round(offset*rate), round((offset+duration)*rate)
        if lo or hi < len(left):
            audio = left[lo:hi], right[lo:hi], rate
        rows = _yin_notes(audio, minimum)
        engine = "yin"
    elif offset:
        rows = [(max(0, a-offset), b-offset, key, vel, [(t-offset, v) for t, v in bends if t >= offset])
                for a, b, key, vel, bends in rows if b > offset]
    t0 = tm.tick_to_seconds(start)

    def tick(seconds):
        return max(0, round(tm.seconds_to_tick(t0 + seconds)) - start)

    name = str(args.get("name") or f"{src.stem} MIDI")[:80]
    records = []
    if not track:
        track = dict(id="t-" + uuid.uuid4().hex, name=name, kind="midi", voice="piano", gain=1., pan=0.)
        records.append(("tracks", track))
    clip = dict(id="clip-" + uuid.uuid4().hex, name=name, track_id=track["id"], kind="midi",
                start_tick=start, length_ticks=max(1, tick(duration)))
    events, pitches = {}, []
    for begin, end, pitch, velocity, contour in sorted(rows, key=lambda row: row[0]):
        if begin >= duration or min(end, duration)-begin < minimum - 1e-6:
            continue
        if len(pitches) >= 20000:
            raise ElasticError("elastic.too_many_notes", "Transcription exceeds the MIDI export limit")
        lo = min(tick(begin), clip["length_ticks"]-1)
        hi = max(lo+1, tick(min(duration, end)))
        note = dict(id="note-" + uuid.uuid4().hex, clip_id=clip["id"], pitch=pitch,
                    start_tick=lo, length_ticks=hi-lo, velocity=velocity)
        records.append(("notes", note))
        pitches.append(pitch)
        if bends:
            last = None
            for seconds, value in contour:
                if seconds >= duration:
                    break
                value = max(-8192, min(8191, value))
                if last is None or abs(value-last) >= 48:
                    events[tick(seconds)] = last = value
            events[hi] = 0
    if not pitches:
        raise ElasticError("elastic.no_notes", "No stable pitched notes detected")
    if events:
        # Leave space in the bounded project record for clip metadata.
        stride = max(1, math.ceil(len(events)/800))
        clip["pitch_bend"] = [dict(tick=k, value=events[k]) for k in sorted(events)[::stride]]
        if clip["pitch_bend"][-1]["value"]:
            clip["pitch_bend"].append(dict(tick=max(events), value=0))
    records.append(("clips", validate_clip_record(clip)))
    return records, dict(track_id=track["id"], clip_id=clip["id"], note_count=len(pitches),
                         pitches=pitches[:128], pitch_bend_count=len(clip.get("pitch_bend", [])), engine=engine)


def _elastic_action(app_dir, con, project, args):
    # Import lazily because the app entrypoint also imports the DSP modules.
    import main
    from automation import validate_clip_record

    pid = project.get("id")
    action = args.get("action")
    if args.get("project_id", pid) != pid or not pid:
        raise ElasticError("daw.bad_field", "Invalid project_id")
    args = {**args, "project_id": pid}
    if action not in ("warp", "pitch_shift", "time_stretch", "detect_transients", "slice_to_sampler",
                      "align_downbeat", "audio_to_midi"):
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
        if action == "audio_to_midi":
            track_id = args.get("target_track_id") or track_id
        track = _record(con, pid, "tracks", track_id) if track_id else None
        timeline = con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section='meta' "
                               "AND id='timeline'", (pid,)).fetchone()
    result = dict(project_id=pid, action=action, revision=rev)
    if action == "audio_to_midi":
        timing = {**project, "meta": [json.loads(timeline[0])]} if timeline else project
        records, details = _transcribe(app_dir, src, track, clip, timing, args)

        def publish(conn, command):
            for section, record in records:
                main._put_record(conn, pid, section, record)
            return details

        return main._project_action(con, args, "audio_elastic", publish)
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
    """Read onsets or publish a warp, pitch shift, stretch, aligned take, MIDI transcription or slices.

    A source may be an audio_ref_id, data-relative path, or clip_id. Supplying
    clip_id replaces that clip's reference. Other renders create a new take.
    """
    try:
        return _elastic_action(app_dir, con, project, args)
    except (backends.BackendError, sp.SamplePrepError) as exc:
        raise ElasticError(exc.code, str(exc), **getattr(exc, "extra", {})) from exc
    except (ValueError, TypeError, OSError) as exc:
        raise ElasticError("elastic.failed", str(exc)) from exc
