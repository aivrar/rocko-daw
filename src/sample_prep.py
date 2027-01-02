"""Sample bank conditioning, seamless loop wrapping, and deterministic techno loop synth.

Zero required external dependencies (pure Python stdlib); automatically uses NumPy
when installed for faster vector DSP. Never reads or writes C: drive paths.
"""
from __future__ import annotations

from array import array
import hashlib
import json
import math
from pathlib import Path
import random
import re
import sqlite3
import stat
import tempfile
import time
from typing import Any
import uuid
import wave

import audio_meter
import backends
import db
import music_theory as mt

try:
    import numpy as _np  # type: ignore
except ImportError:  # pragma: no cover
    _np = None

SAMPLE_ROLES = frozenset({
    "kick", "rumble", "hats", "perc", "bass", "synth",
    "pad", "chord", "riser", "impact", "fx", "other",
})

SYNTH_PRESETS = frozenset({
    "techno_kick_4x4",
    "sub_rumble",
    "minimal_hats",
    "industrial_perc",
    "phrygian_stab",
    "acid_ostinato",
    "dark_drone",
    "noise_riser",
    "sub_impact",
    "trap_808_sub",
    "breakbeat_kit",
    "house_clap_shaker",
    "reese_bass",
    "fm_pluck_arp",
    "deep_sub_pulse",
    "shimmer_pad",
    "vinyl_foley_air",
    "metallic_bell_hit",
    "reverse_cymbal_swell",
    "tape_stop_downer",
})

# Hits that play once. Wrapping their loud end onto their quiet start would add a blip.
ONE_SHOT_PRESETS = frozenset({
    "noise_riser", "sub_impact", "metallic_bell_hit", "reverse_cymbal_swell", "tape_stop_downer",
})
ONE_SHOT_ROLES = frozenset({"riser", "impact"})

MAX_SAMPLE_BYTES = 96 * 1024 * 1024
MAX_SAMPLE_FRAMES = 18_000_000  # 375 seconds at 48 kHz
DEFAULT_SAMPLE_RATE = 44_100
PPQ = 480


class SamplePrepError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _is_symlink_or_junction(path: Path) -> bool:
    jtag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    if jtag and getattr(info, "st_reparse_tag", 0) == jtag:
        return True
    return False


def _check_output(app_dir: Path, path: Path) -> None:
    data = app_dir / "data"
    if not path.is_relative_to(data) or ".." in path.parts:
        raise SamplePrepError("sample.unsafe_path", "Output must stay inside data/")
    current = app_dir
    for part in path.relative_to(app_dir).parts:
        current /= part
        if _is_symlink_or_junction(current):
            raise SamplePrepError("sample.symlink_forbidden", f"Refusing linked output component: {part}")
    if not path.resolve().is_relative_to(app_dir.resolve() / "data") or backends.is_c_drive_path(path):
        raise SamplePrepError("sample.unsafe_path", "Output must resolve inside non-system data/")


def _remove_output(app_dir: Path, path: Path) -> None:
    try:
        _check_output(app_dir, path)
        path.unlink(missing_ok=True)
    except (OSError, SamplePrepError):
        # Never follow a redirected path during rollback.
        pass


def _publish_output(app_dir, staged, final, rollback):
    """Validate both names under the writer lock and undo only new publications."""
    _check_output(app_dir, staged)
    _check_output(app_dir, final)
    if final.exists():
        staged.unlink()
    else:
        staged.replace(final)
        rollback.callback(_remove_output, app_dir, final)


def _check_split_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise SamplePrepError("separation.timeout", "Stem separation exceeded 240 seconds")


def _checked_data_file(app_dir: Path, relative_path: str) -> Path:
    if not isinstance(relative_path, str) or not relative_path.strip():
        raise SamplePrepError("sample.bad_path", "relative_path is required")
    rel = relative_path.strip().replace("\\", "/")
    if rel.startswith("/") or ":" in rel or ".." in rel.split("/") or "\x00" in rel:
        raise SamplePrepError("sample.unsafe_path", "relative_path must stay inside app data/")
    app_root = app_dir.resolve()
    data_dir = app_dir / "data"
    if _is_symlink_or_junction(data_dir):
        raise SamplePrepError("sample.symlink_forbidden", "data directory must not be a symlink")
    candidate = (app_dir / rel)
    # Check each path component for symlinks/junctions
    cur = app_dir
    for part in Path(rel).parts:
        cur = cur / part
        if _is_symlink_or_junction(cur):
            raise SamplePrepError("sample.symlink_forbidden", f"Refusing symlink component: {part}")
    resolved = candidate.resolve()
    try:
        resolved.relative_to((app_root / "data").resolve())
    except ValueError:
        raise SamplePrepError("sample.unsafe_path", "Sample path must resolve inside data/") from None
    if not resolved.is_file():
        raise SamplePrepError("sample.not_found", f"Sample file not found: {rel}")
    if resolved.stat().st_size > MAX_SAMPLE_BYTES:
        raise SamplePrepError("sample.too_large", f"Sample exceeds {MAX_SAMPLE_BYTES} byte limit")
    return resolved


def read_wav_stereo_float(path: Path) -> tuple[list[float], list[float], int]:
    """Read integer PCM or IEEE float WAV into stereo floats, retaining float overs."""
    try:
        with audio_meter.open_wav(path) as wf:
            ch, sw, sr, nframes = wf.channels, wf.width, wf.rate, wf.frames
            if ch not in (1, 2):
                raise SamplePrepError("sample.bad_wav", f"Unsupported channel count {ch}; expected mono or stereo")
            if not (8000 <= sr <= 192000):
                raise SamplePrepError("sample.bad_wav", f"Unsupported sample rate {sr}")
            if nframes <= 0 or nframes > MAX_SAMPLE_FRAMES:
                raise SamplePrepError("sample.bad_wav", f"WAV frame count {nframes} out of bounds")
            raw = wf.readframes(nframes)
            if wf.is_float:
                left, right = audio_meter.decode_float_stereo(raw, sw, ch)
                return left, right, sr
    except SamplePrepError:
        raise
    except Exception as exc:
        raise SamplePrepError("sample.bad_wav", f"Failed to read WAV: {exc}") from None

    return _decode_pcm(raw, nframes, ch, sw, sr)


def _decode_pcm(raw: bytes, nframes: int, ch: int, sw: int, sr: int):
    expected_bytes = nframes * ch * sw
    if len(raw) < expected_bytes:
        raise SamplePrepError("sample.bad_wav", "WAV PCM payload is truncated")

    if _np is not None and sw in (2, 4):
        if sw == 2:
            arr = _np.frombuffer(raw[:expected_bytes], dtype="<i2").astype(_np.float64) / 32768.0
        else:
            arr = _np.frombuffer(raw[:expected_bytes], dtype="<i4").astype(_np.float64) / 2147483648.0
        if ch == 1:
            left = arr.tolist()
            right = list(left)
        else:
            arr = arr.reshape(-1, 2)
            left = arr[:, 0].tolist()
            right = arr[:, 1].tolist()
        return left, right, sr

    left: list[float] = []
    right: list[float] = []
    if sw == 2:
        ints = array("h")
        ints.frombytes(raw[:expected_bytes])
        if ch == 1:
            left = [s / 32768.0 for s in ints]
            right = list(left)
        else:
            left = [ints[i] / 32768.0 for i in range(0, len(ints), 2)]
            right = [ints[i + 1] / 32768.0 for i in range(0, len(ints), 2)]
    elif sw == 1:
        if ch == 1:
            left = [(b - 128) / 128.0 for b in raw[:expected_bytes]]
            right = list(left)
        else:
            left = [(raw[i] - 128) / 128.0 for i in range(0, expected_bytes, 2)]
            right = [(raw[i + 1] - 128) / 128.0 for i in range(0, expected_bytes, 2)]
    elif sw == 3:
        scale = 1.0 / 8388608.0
        step = 3 * ch
        for off in range(0, expected_bytes, step):
            v0 = int.from_bytes(raw[off : off + 3], "little", signed=True) * scale
            if ch == 1:
                left.append(v0)
                right.append(v0)
            else:
                v1 = int.from_bytes(raw[off + 3 : off + 6], "little", signed=True) * scale
                left.append(v0)
                right.append(v1)
    else:  # sw == 4
        ints = array("i")
        ints.frombytes(raw[:expected_bytes])
        scale = 1.0 / 2147483648.0
        if ch == 1:
            left = [s * scale for s in ints]
            right = list(left)
        else:
            left = [ints[i] * scale for i in range(0, len(ints), 2)]
            right = [ints[i + 1] * scale for i in range(0, len(ints), 2)]
    return left, right, sr


def _stereo_pcm16(left, right, n: int) -> bytes:
    if _np is not None:
        buf = _np.empty((n, 2), dtype=_np.float64)
        buf[:, 0] = _np.clip(_np.asarray(left[:n], dtype=_np.float64), -1.0, 1.0)
        buf[:, 1] = _np.clip(_np.asarray(right[:n], dtype=_np.float64), -1.0, 1.0)
        pcm = _np.rint(buf * 32767.0).astype("<i2").tobytes()
    else:
        pcm_arr = array("h")
        for i in range(n):
            lval = max(-1.0, min(1.0, left[i]))
            rval = max(-1.0, min(1.0, right[i]))
            pcm_arr.append(int(round(lval * 32767.0)))
            pcm_arr.append(int(round(rval * 32767.0)))
        pcm = pcm_arr.tobytes()
    return pcm


def _stereo_pcm24(left, right, n: int) -> bytes:
    if _np is not None:
        buf = _np.column_stack((left[:n], right[:n]))
        pcm = _np.clip(_np.rint(buf * 8388608.0), -8388608, 8388607).astype("<i4")
        return pcm.view(_np.uint8).reshape(-1, 4)[:, :3].tobytes()
    out = bytearray()
    for i in range(n):
        for x in (left[i], right[i]):
            value = max(-8388608, min(8388607, round(x * 8388608.0)))
            out.extend(value.to_bytes(3, "little", signed=True))
    return bytes(out)


def convert_import(source: Path, target: Path, max_bytes: int, *, deadline=None) -> tuple[dict, list[int]]:
    """Normalize a full song one waveform bin at a time, independently of the DSP frame limit."""
    if backends.is_c_drive_path(target):
        raise SamplePrepError("sample.unsafe_path", "Sample output requires a non-system drive")
    try:
        with audio_meter.open_wav(source) as wf:
            ch, sw, sr, frames = wf.channels, wf.width, wf.rate, wf.frames
            if ch not in (1, 2) or not 8000 <= sr <= 192000 or frames <= 0:
                raise SamplePrepError("sample.bad_wav", "Unsupported WAV format or empty audio")
            width = 3 if sw >= 3 else 2
            if frames * 2 * width + 44 > max_bytes:
                raise SamplePrepError("daw.too_large", "Converted stereo WAV exceeds the import limit")
            peaks = []
            bins = min(frames, 128)
            with wave.open(str(target), "wb") as out:
                out.setparams((2, width, sr, frames, "NONE", "not compressed"))
                for i in range(bins):
                    _check_split_deadline(deadline)
                    n = (i + 1) * frames // bins - i * frames // bins
                    raw = wf.readframes(n)
                    if (ch, sw) == (2, 2):
                        # Browser uploads already have the desired format. Preserve PCM exactly.
                        if len(raw) != n * 4:
                            raise SamplePrepError("sample.bad_wav", "WAV PCM payload is truncated")
                        if _np is not None:
                            samples = _np.frombuffer(raw, dtype="<i2")
                            peak = max(-int(samples.min()), int(samples.max()))
                        else:
                            peak = max(map(abs, memoryview(raw).cast("h")))
                        peaks.append(round(peak * 100 / 32768))
                        out.writeframesraw(raw)
                    else:
                        if wf.is_float:
                            left, right = audio_meter.decode_float_stereo(raw, sw, ch)
                        else:
                            left, right, _ = _decode_pcm(raw, n, ch, sw, sr)
                        peaks.extend(compute_waveform_peaks(left, right, 1))
                        encode = _stereo_pcm24 if width == 3 else _stereo_pcm16
                        out.writeframesraw(encode(left, right, n))
    except (wave.Error, EOFError) as exc:
        raise SamplePrepError("sample.bad_wav", f"Failed to read WAV: {exc}") from None
    with target.open("rb") as fh:
        digest = hashlib.file_digest(fh, "sha256").hexdigest()
    return {
        "sha256": digest, "bytes": target.stat().st_size, "sample_rate": sr, "channels": 2,
        "sample_width": width, "frames": frames, "duration_s": round(frames / float(sr), 4),
    }, peaks


def write_wav_stereo_pcm16(path: Path, left: list[float], right: list[float], sr: int) -> dict[str, Any]:
    """Atomically write stereo 16-bit PCM WAV and return technical metadata."""
    return _write_stereo(path, left, right, sr, 2)


def write_wav_stereo_pcm24(path: Path, left: list[float], right: list[float], sr: int) -> dict[str, Any]:
    """Atomically write packed signed little-endian stereo PCM24."""
    return _write_stereo(path, left, right, sr, 3)


def _write_stereo(path, left, right, sr, width):
    if backends.is_c_drive_path(path):
        raise SamplePrepError("sample.unsafe_path", "Sample output requires a non-system drive")
    n = min(len(left), len(right))
    if n <= 0:
        raise SamplePrepError("sample.empty", "Processed sample has zero frames")

    encode = _stereo_pcm24 if width == 3 else _stereo_pcm16
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as tf:
            tmp = Path(tf.name)
        with wave.open(str(tmp), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(width)
            wf.setframerate(sr)
            for start in range(0, n, 65536):
                stop = min(n, start + 65536)
                wf.writeframesraw(encode(left[start:stop], right[start:stop], stop - start))
        with tmp.open("rb") as stream:
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
        size = tmp.stat().st_size
        tmp.replace(path)
        tmp = None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)

    return {
        "sha256": sha,
        "bytes": size,
        "sample_rate": sr,
        "channels": 2,
        "sample_width": width,
        "frames": n,
        "duration_s": round(n / float(sr), 4),
    }


def _biquad_coeffs(kind: str, cutoff_hz: float, q: float, sr: int) -> tuple[float, float, float, float, float]:
    fc = max(15.0, min(sr * 0.45, float(cutoff_hz)))
    qv = max(0.35, min(24.0, float(q)))
    w0 = 2.0 * math.pi * fc / float(sr)
    cos_w0 = math.cos(w0)
    alpha = math.sin(w0) / (2.0 * qv)
    if kind == "lowpass":
        b0 = (1.0 - cos_w0) * 0.5
        b1 = 1.0 - cos_w0
        b2 = (1.0 - cos_w0) * 0.5
    else:  # highpass
        b0 = (1.0 + cos_w0) * 0.5
        b1 = -(1.0 + cos_w0)
        b2 = (1.0 + cos_w0) * 0.5
    a0 = 1.0 + alpha
    a1 = -2.0 * cos_w0
    a2 = 1.0 - alpha
    return b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0


def _apply_biquad(samples: list[float], kind: str, cutoff_hz: float, q: float, sr: int) -> list[float]:
    b0, b1, b2, a1, a2 = _biquad_coeffs(kind, cutoff_hz, q, sr)
    z1 = 0.0
    z2 = 0.0
    out = [0.0] * len(samples)
    for i, x in enumerate(samples):
        y = b0 * x + z1
        z1 = b1 * x - a1 * y + z2
        z2 = b2 * x - a2 * y
        out[i] = y
    return out


def _resample_linear(samples: list[float], ratio: float, src_sr: int = 44100) -> list[float]:
    """Compatibility entry point for band-limited speed-ratio conversion."""
    import elastic
    try:
        return elastic.resample_sinc(samples, ratio, src_sr)
    except elastic.ElasticError as exc:
        raise SamplePrepError(exc.code, str(exc)) from exc


def _apply_seamless_loop_wrap(
    left: list[float],
    right: list[float],
    fade_frames: int,
    *,
    extra_tail_l: list[float] | None = None,
    extra_tail_r: list[float] | None = None,
) -> tuple[list[float], list[float]]:
    """True click-free loop wrap preserving exact bar length.

    When extra tail material beyond the target loop boundary is available (synthesized
    overflow or pre-trim audio), performs textbook overlap-add of the extra tail onto the
    loop head (exact continuous phase & derivative across n-1 -> 0).
    When no extra tail is available, applies symmetric micro-edge cosine smoothing around
    the midpoint of (sample[n-1], sample[0]) so the wrap jump is eliminated cleanly.
    """
    n = len(left)
    if fade_frames <= 1 or n < 8:
        return left, right
    xf = min(fade_frames, n // 4)
    if xf <= 1:
        return left, right

    out_l = list(left)
    out_r = list(right)

    if extra_tail_l and extra_tail_r:
        ov = min(xf, len(extra_tail_l), len(extra_tail_r))
        if ov >= 2:
            # A periodic loop's tail repeats its head, and plain equal-power weights would
            # lift such matching audio by 3 dB. Normalize by how alike the two really are.
            cross = energy = 0.0
            for head, tail in ((left, extra_tail_l), (right, extra_tail_r)):
                for i in range(ov):
                    cross += head[i] * tail[i]
                    energy += 0.5 * (head[i] * head[i] + tail[i] * tail[i])
            alike = max(0.0, min(1.0, cross / energy)) if energy > 1e-12 else 0.0
            for i in range(ov):
                t = i / float(ov)
                # At i=0, 100% extra_tail[0] (exact continuation of sample[n-1]!),
                # transitioning smoothly to 100% head[ov] by i=ov.
                w_head = math.sin(0.5 * math.pi * t)
                w_tail = math.cos(0.5 * math.pi * t)
                norm = 1.0 / math.sqrt(1.0 + 2.0 * alike * w_head * w_tail)
                w_head *= norm
                w_tail *= norm
                out_l[i] = left[i] * w_head + extra_tail_l[i] * w_tail
                out_r[i] = right[i] * w_head + extra_tail_r[i] * w_tail
            return out_l, out_r

    # Equal-length fallback without extra tail: smoothly match both endpoints to their average
    # using a half-window raised-cosine blend so out[n-1] -> out[0] has near-zero discontinuity.
    half = max(2, xf // 2)
    mid_l = 0.5 * (left[0] + left[n - 1])
    mid_r = 0.5 * (right[0] + right[n - 1])
    for i in range(half):
        # Smooth ramp from 0 at boundary to 1 at interior edge
        w = 0.5 * (1.0 - math.cos(math.pi * (i / float(half))))
        out_l[i] = mid_l * (1.0 - w) + left[i] * w
        out_r[i] = mid_r * (1.0 - w) + right[i] * w
        j = n - 1 - i
        out_l[j] = mid_l * (1.0 - w) + left[j] * w
        out_r[j] = mid_r * (1.0 - w) + right[j] * w
    return out_l, out_r


def trim_silence_tail(
    left: list[float], right: list[float], sr: int, *, floor_db: float = -60.0, hold_ms: float = 5.0,
) -> tuple[list[float], list[float]]:
    """Drop trailing frames below floor_db, keeping hold_ms after the last audible one."""
    floor = 10.0 ** (floor_db / 20.0)
    end = min(len(left), len(right))
    while end and abs(left[end - 1]) < floor and abs(right[end - 1]) < floor:
        end -= 1
    if not end:
        return left, right  # All silent. There is no musical tail to keep.
    end = min(len(left), len(right), end + int(round(hold_ms * sr / 1000.0)))
    return left[:end], right[:end]


def _bar_frames(bars: float, bpm: float, sr: int) -> int:
    return max(64, int(round(bars * 4.0 * (60.0 / bpm) * sr)))


def _fade_out_start(left: list[float], right: list[float], sr: int, bpm: float) -> int:
    """Return the frame where a song-ending fade or silent tail begins, else the length.

    Each sixteenth is compared with the median level of the same step in the other bars,
    so rests that belong to the groove are not mistaken for an ending. The clip must end
    in near silence lasting a beat and 0.6 s, which leaves ordinary dropouts alone.
    """
    n = min(len(left), len(right))
    step = 15.0 / bpm * sr
    count = int(n / step)
    if count < 48:  # Three bars are needed to know what each step normally sounds like.
        return n
    edges = [int(round(i * step)) for i in range(count)] + [n]
    levels = []
    for a, b in zip(edges, edges[1:]):
        picks = range(a, b, max(1, (b - a) // 512))
        power = sum(left[i] * left[i] + right[i] * right[i] for i in picks) / (2.0 * len(picks))
        levels.append(10.0 * math.log10(power + 1e-12))
    usual = []
    for pos in range(16):
        same_step = sorted(levels[pos::16])
        usual.append(same_step[len(same_step) // 2])
    rest = max(usual) - 50.0
    start = count
    for i in range(count - 1, max(-1, count - 65), -1):
        if usual[i % 16] < rest:
            continue  # Always silent on this step, so it says nothing about a fade.
        # Require near silence at the very end, then follow the fade back to its onset.
        if levels[i] > usual[i % 16] - (24.0 if start == count else 3.0):
            break
        start = i
    return edges[start] if n - edges[start] >= max(4 * step, 0.6 * sr) else n


def extract_clean_loop_window(
    left: list[float], right: list[float], sr: int, bpm: float, *,
    target_bars: float | None = None, overlap_frames: int = 0, clean_frames: int | None = None,
) -> tuple[list[float], list[float], list[float], list[float]]:
    """Cut a loop on a strong bar line, before any song-ending fade or silence.

    Returns (left, right, tail_left, tail_right). The tail continues the audio beyond the
    loop end, ready for the seam crossfade. With target_bars the window has exactly that
    many bars: missing ones repeat the same phrase position instead of padding silence.
    Without target_bars, audio that has no fade keeps its own length.
    """
    n = min(len(left), len(right))
    clean = _fade_out_start(left, right, sr, bpm) if clean_frames is None else min(n, clean_frames)
    bar = 240.0 / bpm * sr
    bars = int((clean + 1) / bar)
    if target_bars is not None:
        want = _bar_frames(target_bars, bpm, sr)
    elif clean == n or not bars:
        want = n
    else:
        phrase = 4 if bars >= 4 else 2 if bars >= 2 else 1
        want = _bar_frames(bars // phrase * phrase, bpm, sr)
    need = want + overlap_frames
    # Loops shorter than a bar repeat by beats. Anything much shorter is a single hit.
    unit = bar if bars else bar / 4.0
    units = int((clean + 1) / unit)
    if clean >= want or not units or (not bars and clean < 0.75 * want):
        end = min(clean, need)
        return left[:min(want, end)], right[:min(want, end)], left[want:end], right[want:end]

    # Audio taken whole bars earlier stays on the grid, so it can take over at the clean
    # end of a short take. After a fade, start from the last bar line to be safe.
    join = clean if clean == n else min(clean, int(round(units * unit)))
    span = next(k for k in (8, 4, 2, 1) if k <= units) * unit
    source = max(0, join - int(round(span)))
    fade = int(0.01 * sr)
    segment = _apply_seamless_loop_wrap(left[source:join], right[source:join], fade,
                                        extra_tail_l=left[join:join + fade], extra_tail_r=right[join:join + fade])
    middle = (join - source) // 2
    filled = []
    for samples, seg in zip((left, right), segment):
        out = samples[:source + middle] + seg[middle:]
        cycle = 0
        while len(out) < need:
            # Place every repeat from the exact span so long fills never drift.
            cycle += 1
            end = min(need, join + int(round(cycle * span)))
            out.extend(seg[:end - len(out)])
            out.extend(out[-1:] * (end - len(out)))
        filled.append(out)
    out_l, out_r = filled
    return out_l[:want], out_r[:want], out_l[want:], out_r[want:]


def _polyblep(phase: float, dt: float) -> float:
    """2nd-order PolyBLEP residual for clean band-limited analog saw/pulse oscillators."""
    if dt <= 0.0:
        return 0.0
    if phase < dt:
        t = phase / dt
        return t + t - t * t - 1.0
    if phase > 1.0 - dt:
        t = (phase - 1.0) / dt
        return t * t + t + t + 1.0
    return 0.0


def _check_synth_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise SamplePrepError("producer.timeout", "Synth Kit render deadline reached")


def _lift_octave(freq: float, min_hz: float) -> float:
    while 0.0 < freq < min_hz:
        freq *= 2.0
    return freq


def _synth_techno_loop(
    preset: str,
    *,
    bpm: int,
    bars: float,
    root: str,
    scale: str,
    seed: int,
    sr: int,
    deadline: float | None = None,
) -> tuple[list[float], list[float], str]:
    """Deterministic Berlin dark hypnotic minimal techno loop/stem synthesizer.

    Uses band-limited PolyBLEP oscillators, per-note TPT SVF filter envelopes,
    true reverb-kick sub rumble (zero continuous sine hum), warm minor-9th dub
    techno chords with darkening ping-pong tape delay, and balanced mix headroom.
    """
    def frame_indices(count):
        # Keep the normal render loop fast, checking the batch clock once per block.
        if deadline is None:
            yield from range(count)
            return
        for start in range(0, count, 65536):
            _check_synth_deadline(deadline)
            yield from range(start, min(start + 65536, count))

    if preset not in SYNTH_PRESETS:
        raise SamplePrepError("sample.bad_preset", f"Unsupported synth_preset {preset!r}")
    beat_sec = 60.0 / float(bpm)
    total_beats = bars * 4.0
    n = max(64, min(MAX_SAMPLE_FRAMES, int(round(total_beats * beat_sec * sr))))
    left = [0.0] * n
    right = [0.0] * n
    rng = random.Random(seed)

    root_pc = mt.ROOT_TO_PC.get(root, 5)  # Default F
    scale_ivs = mt.SCALES.get(scale, mt.SCALES["phrygian"])
    # These two presets require six degrees. For a five-note scale the
    # sixth is the next octave's root. Keep the shared scale catalog intact.
    if preset in ("phrygian_stab", "dark_drone") and len(scale_ivs) == 5:
        scale_ivs = (*scale_ivs, scale_ivs[0] + 12)
    base_hz = 440.0 * (2.0 ** (((2 * 12 + root_pc) - 69) / 12.0))  # Low octave ~35-65 Hz
    mid_hz = base_hz * 4.0  # Mid synth octave

    role_map = {
        "techno_kick_4x4": "kick",
        "sub_rumble": "rumble",
        "minimal_hats": "hats",
        "industrial_perc": "perc",
        "phrygian_stab": "chord",
        "acid_ostinato": "synth",
        "dark_drone": "pad",
        "noise_riser": "riser",
        "sub_impact": "impact",
        "trap_808_sub": "bass",
        "breakbeat_kit": "perc",
        "house_clap_shaker": "hats",
        "reese_bass": "bass",
        "fm_pluck_arp": "synth",
        "deep_sub_pulse": "bass",
        "shimmer_pad": "pad",
        "vinyl_foley_air": "fx",
        "metallic_bell_hit": "fx",
        "reverse_cymbal_swell": "riser",
        "tape_stop_downer": "fx",
    }

    if preset == "techno_kick_4x4":
        # Tight analog-modeled 909/Berlin club kick: crisp transient, punchy sub, clean release
        num_beats = int(math.ceil(total_beats))
        f_base = _lift_octave(base_hz, 42.0)
        for b in range(num_beats):
            start = int(round(b * beat_sec * sr))
            hit_len = min(n - start, int(round(beat_sec * 0.62 * sr)))
            phase = 0.0
            for i in frame_indices(hit_len):
                t = i / float(sr)
                freq = f_base + 140.0 * math.exp(-t * 44.0) + 45.0 * math.exp(-t * 140.0)
                phase += 2.0 * math.pi * freq / sr
                # Short crisp beater transient (first 4ms)
                click = (rng.uniform(-1.0, 1.0) * math.exp(-t * 420.0) + math.sin(2.0 * math.pi * 1650.0 * t) * math.exp(-t * 320.0)) * 0.22
                amp = math.exp(-t * 9.0) * min(1.0, t / 0.0012)
                # Subtle asymmetric tape warmth
                drive = (math.sin(phase) * 1.45 + click) * amp
                sig = math.tanh(drive + 0.08 * drive * drive) * 0.90
                left[start + i] += sig
                right[start + i] += sig
        left = _apply_biquad(left, "highpass", 28.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 28.0, 0.707, sr)

    elif preset == "sub_rumble":
        # True Berlin reverb-kick sub rumble: diffused off-beat low reflections, strictly ducked
        # under beat 1 so it NEVER creates a continuous electrical hum!
        step_sec = beat_sec / 4.0
        f_sub = _lift_octave(base_hz, 40.0)
        num_beats = int(math.ceil(total_beats))
        # Generate rhythmic diffused sub-tail bursts on off-beat 16ths (steps 1, 2, 3 of each beat)
        tap_offsets = ((0.30, 0.42), (0.48, 0.78), (0.68, 0.64), (0.84, 0.36))
        for b in range(num_beats):
            for frac, gain in tap_offsets:
                start = int(round((b + frac) * beat_sec * sr))
                if start >= n:
                    continue
                tlen = min(n - start, int(round(step_sec * 1.5 * sr)))
                ph = rng.uniform(0.0, 2.0 * math.pi)
                for i in frame_indices(tlen):
                    t = i / float(sr)
                    env = math.sin(math.pi * (i / float(max(1, tlen - 1)))) ** 1.4
                    ph += 2.0 * math.pi * (f_sub + 14.0 * math.exp(-t * 20.0)) / sr
                    noise = rng.uniform(-1.0, 1.0) * 0.55
                    val = (math.sin(ph) * 0.45 + noise) * env * gain
                    left[start + i] += val * 0.52
                    right[start + i] += (val + rng.uniform(-0.18, 0.18) * env * gain) * 0.52
        # Band-limit tightly to 38..108 Hz and apply hard beat-1 sidechain duck
        left = _apply_biquad(left, "lowpass", 108.0, 0.85, sr)
        right = _apply_biquad(right, "lowpass", 108.0, 0.85, sr)
        left = _apply_biquad(left, "highpass", 38.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 38.0, 0.707, sr)
        for i in frame_indices(n):
            bp = ((i / float(sr)) / beat_sec) % 1.0
            duck = 0.0 if bp < 0.18 else min(1.0, ((bp - 0.18) / 0.24) ** 1.5)
            if bp > 0.92:
                duck *= max(0.0, (1.0 - bp) / 0.08)
            left[i] *= duck * 0.55
            right[i] *= duck * 0.55

    elif preset == "minimal_hats":
        # Crisp 909 metallic hi-hats with 56% groove swing & subtle stereo micro-panning
        step_sec = beat_sec / 4.0
        num_steps = int(math.ceil(total_beats * 4.0))
        metal_freqs = (2960.0, 4180.0, 5430.0, 6790.0, 8210.0, 10440.0)
        for s in range(num_steps):
            swing = (step_sec * 0.12) if (s % 2 == 1) else 0.0
            start = int(round(s * step_sec * sr + swing * sr))
            if start >= n:
                continue
            sub = s % 4
            is_open = sub == 2
            # Groove velocity contour: crisp off-beat open hat, light syncopated ghost 16ths
            vel = 0.85 if is_open else (0.36 if sub == 3 else (0.24 if sub == 1 else 0.12))
            vel *= rng.uniform(0.90, 1.08)
            dur = step_sec * (0.72 if is_open else 0.22)
            hlen = min(n - start, max(32, int(round(dur * sr))))
            decay = 19.0 if is_open else 68.0
            pan_l = 0.78 if (s % 2 == 0) else 0.58
            pan_r = 0.58 if (s % 2 == 0) else 0.78
            for i in frame_indices(hlen):
                t = i / float(sr)
                # 909-style metallic square cluster + crisp noise
                m_sum = 0.0
                for mf in metal_freqs:
                    m_sum += 1.0 if ((mf * t) % 1.0) < 0.5 else -1.0
                metal = m_sum / 6.0
                atk = min(1.0, t / 0.0008)
                sig = (rng.uniform(-1.0, 1.0) * 0.65 + metal * 0.35) * math.exp(-t * decay) * atk * vel
                left[start + i] += sig * pan_l
                right[start + i] += sig * pan_r
        left = _apply_biquad(left, "highpass", 5800.0, 0.75, sr)
        right = _apply_biquad(right, "highpass", 5800.0, 0.75, sr)
        left = _apply_biquad(left, "lowpass", 15500.0, 0.707, sr)
        right = _apply_biquad(right, "lowpass", 15500.0, 0.707, sr)

    elif preset == "industrial_perc":
        # Dark Berlin minimal percussion: woody knock, damped ghost clap-rim, NO sine beeps!
        step_sec = beat_sec / 4.0
        num_steps = int(math.ceil(total_beats * 4.0))
        # Sparse hypnotic syncopated pattern per 2 bars (32 16th steps): rim/wood + ghost shaker/clap
        hits = {3: "wood", 6: "rim", 11: "wood", 14: "clap", 19: "rim", 22: "wood", 27: "rim", 30: "clap"}
        for s in range(num_steps):
            kind = hits.get(s % 32)
            if not kind:
                continue
            swing = (step_sec * 0.10) if (s % 2 == 1) else 0.0
            start = int(round(s * step_sec * sr + swing * sr))
            if start >= n:
                continue
            pan_l = 0.35 + 0.45 * ((s % 3) / 2.0)
            pan_r = 1.0 - pan_l
            if kind == "wood":
                hlen = min(n - start, int(round(0.085 * sr)))
                ph = 0.0
                f0 = 185.0 + (s % 2) * 35.0
                for i in frame_indices(hlen):
                    t = i / float(sr)
                    f = f0 * (0.55 + 0.85 * math.exp(-t * 55.0))
                    ph += 2.0 * math.pi * f / sr
                    env = math.exp(-t * 36.0) * min(1.0, t / 0.0008)
                    sig = (math.sin(ph) * 0.72 + rng.uniform(-1.0, 1.0) * math.exp(-t * 140.0) * 0.35) * env * 0.70
                    left[start + i] += sig * pan_l
                    right[start + i] += sig * pan_r
            elif kind == "rim":
                hlen = min(n - start, int(round(0.045 * sr)))
                for i in frame_indices(hlen):
                    t = i / float(sr)
                    env = math.exp(-t * 75.0) * min(1.0, t / 0.0005)
                    click = math.sin(2.0 * math.pi * 1120.0 * t) * 0.45 + rng.uniform(-1.0, 1.0) * 0.55
                    sig = math.tanh(click * 1.4) * env * 0.58
                    left[start + i] += sig * pan_l
                    right[start + i] += sig * pan_r
            else:  # damped dark ghost clap
                hlen = min(n - start, int(round(0.11 * sr)))
                for i in frame_indices(hlen):
                    t = i / float(sr)
                    # Triple micro-burst transient + short room wash
                    burst = 1.0 if (t < 0.004 or (0.010 <= t < 0.014) or (0.020 <= t < 0.025)) else 0.45
                    env = math.exp(-t * 28.0) * burst
                    sig = rng.uniform(-1.0, 1.0) * env * 0.50
                    left[start + i] += sig * (pan_l * 0.9)
                    right[start + i] += sig * (pan_r * 0.9)
        left = _apply_biquad(left, "highpass", 260.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 260.0, 0.707, sr)
        left = _apply_biquad(left, "lowpass", 4600.0, 0.8, sr)
        right = _apply_biquad(right, "lowpass", 4600.0, 0.8, sr)

    elif preset == "phrygian_stab":
        # Authentic Berlin dub-techno chord stab strictly honoring requested scale,
        # evolving across 4-bar dark dub cadences with smooth SVF pluck + darkening stereo tape echoes.
        step_sec = beat_sec / 4.0
        stab_steps = (3, 19, 35, 51)
        is_major_3rd = (4 in scale_ivs and 3 not in scale_ivs)
        is_phrygian = (1 in scale_ivs and 3 in scale_ivs)
        if is_major_3rd:
            seventh = scale_ivs[6] if len(scale_ivs) > 6 else 11
            chord_a = (0, 4, 7, seventh, 14)
            chord_b = (scale_ivs[5], 12, 16, 19)
        elif is_phrygian:
            # Strictly inside Phrygian (0,1,3,5,7,8,10): dark i m7(add11) alternating with brooding bII maj7
            chord_a = (0, 3, 7, 10, 17)
            chord_b = (1, 5, 8, 12, 15)
        else:
            chord_a = (0, 3, 7, 10, 14)
            chord_b = (scale_ivs[5], 12, 15, 19)
        ratios_a = [2.0 ** (st / 12.0) for st in chord_a]
        ratios_b = [2.0 ** (st / 12.0) for st in chord_b]
        num_steps = int(math.ceil(total_beats * 4.0))
        for s in range(num_steps):
            step_in_cycle = s % 64
            if step_in_cycle not in stab_steps:
                continue
            chord_ratios = ratios_b if step_in_cycle == 51 else ratios_a
            # Primary plucked stab + 5 progressively darker dotted-eighth stereo tape echoes
            for echo_idx in range(6):
                estart = int(round((s + echo_idx * 3) * step_sec * sr))
                if estart >= n:
                    break
                elen = min(n - estart, int(round(beat_sec * 0.95 * sr)))
                egain = 0.50 * (0.62 ** echo_idx)
                pan_l = 0.78 if (echo_idx % 2 == 0) else 0.34
                pan_r = 0.34 if (echo_idx % 2 == 0) else 0.78
                peak_fc = max(300.0, 2000.0 * (0.72 ** echo_idx))
                base_fc = max(175.0, 300.0 * (0.85 ** echo_idx))
                phases_l = [rng.uniform(0.0, 1.0) for _ in chord_ratios]
                phases_r = [rng.uniform(0.0, 1.0) for _ in chord_ratios]
                ic1l = ic2l = ic1r = ic2r = 0.0
                for i in frame_indices(elen):
                    t = i / float(sr)
                    amp_env = math.exp(-t * 5.2) * min(1.0, t / 0.004)
                    rel_f = min(elen // 2, max(1, int(round(0.006 * sr))))
                    if i >= elen - rel_f:
                        amp_env *= max(0.0, (elen - 1 - i) / float(rel_f))
                    flt_env = math.exp(-t * 14.0)
                    fc = base_fc + (peak_fc - base_fc) * flt_env
                    g = math.tan(math.pi * min(sr * 0.42, fc) / float(sr))
                    k = 1.0 / 1.35
                    a1 = 1.0 / (1.0 + g * (g + k))
                    a2 = g * a1
                    a3 = g * a2
                    xl = 0.0
                    xr = 0.0
                    for idx_c, r in enumerate(chord_ratios):
                        fl = mid_hz * r * (1.0 - 0.0025 * (idx_c - 2))
                        fr = mid_hz * r * (1.0 + 0.0028 * (idx_c - 2))
                        dtl = fl / sr
                        dtr = fr / sr
                        phases_l[idx_c] = (phases_l[idx_c] + dtl) % 1.0
                        phases_r[idx_c] = (phases_r[idx_c] + dtr) % 1.0
                        sawl = 2.0 * phases_l[idx_c] - 1.0 - _polyblep(phases_l[idx_c], dtl)
                        sawr = 2.0 * phases_r[idx_c] - 1.0 - _polyblep(phases_r[idx_c], dtr)
                        xl += sawl * 0.22
                        xr += sawr * 0.22
                    v3l = xl - ic2l
                    v1l = a1 * ic1l + a2 * v3l
                    v2l = ic2l + a2 * ic1l + a3 * v3l
                    ic1l = 2.0 * v1l - ic1l
                    ic2l = 2.0 * v2l - ic2l
                    v3r = xr - ic2r
                    v1r = a1 * ic1r + a2 * v3r
                    v2r = ic2r + a2 * ic1r + a3 * v3r
                    ic1r = 2.0 * v1r - ic1r
                    ic2r = 2.0 * v2r - ic2r
                    left[estart + i] += math.tanh(v2l * 1.35) * amp_env * egain * pan_l
                    right[estart + i] += math.tanh(v2r * 1.35) * amp_env * egain * pan_r
        left = _apply_biquad(left, "highpass", 210.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 210.0, 0.707, sr)

    elif preset == "acid_ostinato":
        # Evolving 4-bar hypnotic minimal techno modular sequence locked strictly to scale_ivs:
        # sparse groove with ~55% rests, dark root/bII/bIII/bVI tension across 64 steps, smooth Q <= 1.55.
        step_sec = beat_sec / 4.0
        num_steps = int(math.ceil(total_beats * 4.0))
        pattern = (
            # Bar 1: dark pedal + bII tension + fifth
            0, None, None, 0, None, None, 1, None, None, 0, None, None, 0, None, 4, None,
            # Bar 2: call-and-response with bIII + fourth
            0, None, None, 2, None, None, 1, None, None, 0, None, 3, None, None, 0, None,
            # Bar 3: deeper hypnotic turn through bVI -> fifth -> bIII -> bII
            0, None, 0, None, None, None, 5, None, None, 4, None, None, 2, None, 1, None,
            # Bar 4: brooding resolution with subtle turnaround lift
            0, None, None, 1, None, None, 0, None, None, 4, None, None, 1, None, 0, None,
        )
        accents = (
            1, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 1, 0, 0, 0,
            1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0,
            1, 0, 0, 0, 0, 0, 1, 0, 0, 1, 0, 0, 0, 0, 1, 0,
            1, 0, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0, 1, 0, 1, 0,
        )
        ph_l = 0.0
        ph_r = 0.0
        ic1l = ic2l = ic1r = ic2r = 0.0
        cur_freq = base_hz * 2.0
        cycle_steps = max(16, min(64, num_steps))
        for s in range(num_steps):
            idx = s % 64
            deg = pattern[idx]
            if deg is None:
                continue
            accent = accents[idx]
            start = int(round(s * step_sec * sr))
            hlen = min(n - start, int(round(step_sec * (1.25 if accent else 0.82) * sr)))
            semi = scale_ivs[deg % len(scale_ivs)]
            oct_mult = 2.0 if idx in (46, 62) else 1.0
            target_freq = base_hz * 2.0 * oct_mult * (2.0 ** (semi / 12.0))
            phrase_lfo = 0.82 + 0.36 * (0.5 - 0.5 * math.cos(2.0 * math.pi * (s % cycle_steps) / float(cycle_steps)))
            peak_fc = (1520.0 if accent else 640.0) * phrase_lfo
            base_fc = 165.0
            q_val = 1.55 if accent else 1.15
            k = 1.0 / q_val
            a1 = a2 = a3 = 0.0
            rel_frames = min(hlen // 2, max(1, int(round(0.010 * sr))))
            for i in frame_indices(hlen):
                t = i / float(sr)
                if (i & 7) == 0:
                    cur_freq += (target_freq - cur_freq) * 0.062
                    f_env = math.exp(-t * (15.0 if accent else 22.0))
                    fc = base_fc + (peak_fc - base_fc) * f_env
                    g = math.tan(math.pi * min(sr * 0.42, fc) / float(sr))
                    a1 = 1.0 / (1.0 + g * (g + k))
                    a2 = g * a1
                    a3 = g * a2
                dtl = cur_freq / sr
                dtr = (cur_freq * 1.003) / sr
                ph_l = (ph_l + dtl) % 1.0
                ph_r = (ph_r + dtr) % 1.0
                sawl = 2.0 * ph_l - 1.0 - _polyblep(ph_l, dtl)
                sawr = 2.0 * ph_r - 1.0 - _polyblep(ph_r, dtr)
                sub = math.sin(2.0 * math.pi * ph_l) * 0.35
                xl = sawl * 0.65 + sub
                xr = sawr * 0.65 + sub
                v3l = xl - ic2l
                v1l = a1 * ic1l + a2 * v3l
                v2l = ic2l + a2 * ic1l + a3 * v3l
                ic1l = 2.0 * v1l - ic1l
                ic2l = 2.0 * v2l - ic2l
                v3r = xr - ic2r
                v1r = a1 * ic1r + a2 * v3r
                v2r = ic2r + a2 * ic1r + a3 * v3r
                ic1r = 2.0 * v1r - ic1r
                ic2r = 2.0 * v2r - ic2r
                if i < hlen - rel_frames:
                    rel = 1.0
                else:
                    rel = 0.5 - 0.5 * math.cos(math.pi * max(0.0, (hlen - 1 - i) / float(rel_frames)))
                amp = math.exp(-t * (10.5 if accent else 18.0)) * min(1.0, t / 0.002) * rel * (0.58 if accent else 0.38)
                left[start + i] += math.tanh(v2l * 1.35) * amp
                right[start + i] += math.tanh(v2r * 1.35) * amp
        left = _apply_biquad(left, "highpass", 130.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 130.0, 0.707, sr)

    elif preset == "dark_drone":
        # Brooding, evolving analog sub-harmonic low-drone + dark modal overtones strictly locked to scale_ivs:
        # mono-coherent root (F2) + fifth (C3) below 150 Hz (zero mono phase cancellation!),
        # stereo upper octave + slow breathing bII/bIII/bVI modal shimmer + cavern air, smooth SVF (Q=1.15).
        f0 = base_hz * 2.0  # Brooding low-octave chest fundamental (~87.3 Hz for F2, clear of 44 Hz kick sub)
        f_fifth = f0 * 1.500
        f_oct = f0 * 2.000
        deg1_ratio = 2.0 ** (scale_ivs[1] / 12.0)
        deg2_ratio = 2.0 ** (scale_ivs[2] / 12.0)
        deg5_ratio = 2.0 ** (scale_ivs[5] / 12.0)
        f_m1 = f_oct * deg1_ratio
        f_m2 = f_oct * deg2_ratio
        f_m5 = f_oct * deg5_ratio
        dur_s = max(1.0, total_beats * beat_sec)
        ph_a0 = ph_b0 = ph_a5 = ph_b5 = ph_oct_l = ph_oct_r = 0.0
        ic1l = ic2l = ic1r = ic2r = 0.0
        p_l = p_r = p_lp_l = p_lp_r = 0.0
        k = 1.0 / 1.15
        dt_a0 = (f0 * 0.9991) / sr
        dt_b0 = (f0 * 1.0009) / sr
        dt_a5 = (f_fifth * 0.9993) / sr
        dt_b5 = (f_fifth * 1.0007) / sr
        dt_oct_l = (f_oct * 0.9985) / sr
        dt_oct_r = (f_oct * 1.0015) / sr
        a1 = a2 = a3 = 0.0
        breath = sw_a = sw_b = sw_c = 0.5
        for i in frame_indices(n):
            t = i / float(sr)
            if (i & 31) == 0:
                cycle = 2.0 * math.pi * t / dur_s
                breath = 0.62 + 0.38 * math.sin(cycle - 0.5 * math.pi)
                sw_a = 0.5 + 0.5 * math.sin(cycle)
                sw_b = 0.5 + 0.5 * math.sin(cycle + 2.094395)
                sw_c = 0.5 + 0.5 * math.sin(cycle + 4.18879)
                fc = 260.0 + 640.0 * (0.5 - 0.5 * math.cos(cycle))
                g = math.tan(math.pi * min(sr * 0.42, fc) / float(sr))
                a1 = 1.0 / (1.0 + g * (g + k))
                a2 = g * a1
                a3 = g * a2
            ph_a0 = (ph_a0 + dt_a0) % 1.0
            ph_b0 = (ph_b0 + dt_b0) % 1.0
            ph_a5 = (ph_a5 + dt_a5) % 1.0
            ph_b5 = (ph_b5 + dt_b5) % 1.0
            ph_oct_l = (ph_oct_l + dt_oct_l) % 1.0
            ph_oct_r = (ph_oct_r + dt_oct_r) % 1.0
            saw_a0 = 2.0 * ph_a0 - 1.0 - _polyblep(ph_a0, dt_a0)
            saw_b0 = 2.0 * ph_b0 - 1.0 - _polyblep(ph_b0, dt_b0)
            saw_a5 = 2.0 * ph_a5 - 1.0 - _polyblep(ph_a5, dt_a5)
            saw_b5 = 2.0 * ph_b5 - 1.0 - _polyblep(ph_b5, dt_b5)
            # Mono-coherent low-end & octave core (identical L/R below ~185 Hz -> near-0 dB mono loss!)
            low_mono = (saw_a0 + saw_b0) * 0.16 + (saw_a5 + saw_b5) * 0.085
            tri_oct_mono = ((1.0 - 4.0 * abs(ph_oct_l - 0.5)) + (1.0 - 4.0 * abs(ph_oct_r - 0.5))) * 0.075
            modal_l = (
                math.sin(2.0 * math.pi * (f_m1 * 0.999) * t) * 0.085 * sw_a
                + math.sin(2.0 * math.pi * (f_m2 * 1.0012) * t) * 0.095 * sw_b
                + math.sin(2.0 * math.pi * (f_m5 * 0.9988) * t) * 0.080 * sw_c
            )
            modal_r = (
                math.sin(2.0 * math.pi * (f_m1 * 1.001) * t) * 0.085 * sw_b
                + math.sin(2.0 * math.pi * (f_m2 * 0.9988) * t) * 0.095 * sw_c
                + math.sin(2.0 * math.pi * (f_m5 * 1.0012) * t) * 0.080 * sw_a
            )
            p_l = p_l * 0.94 + rng.uniform(-1.0, 1.0) * 0.06
            p_r = p_r * 0.94 + rng.uniform(-1.0, 1.0) * 0.06
            # High-pass stereo cavern air above ~250 Hz so <150 Hz stays rock-solid mono!
            p_lp_l = p_lp_l * 0.965 + p_l * 0.035
            p_lp_r = p_lp_r * 0.965 + p_r * 0.035
            air_l = p_l - p_lp_l
            air_r = p_r - p_lp_r
            xl = (low_mono + tri_oct_mono + modal_l) * breath + air_l * 0.28 * breath
            xr = (low_mono + tri_oct_mono + modal_r) * breath + air_r * 0.28 * breath
            v3l = xl - ic2l
            v1l = a1 * ic1l + a2 * v3l
            v2l = ic2l + a2 * ic1l + a3 * v3l
            ic1l = 2.0 * v1l - ic1l
            ic2l = 2.0 * v2l - ic2l
            v3r = xr - ic2r
            v1r = a1 * ic1r + a2 * v3r
            v2r = ic2r + a2 * ic1r + a3 * v3r
            ic1r = 2.0 * v1r - ic1r
            ic2r = 2.0 * v2r - ic2r
            left[i] = math.tanh(v2l * 1.25) * 0.62
            right[i] = math.tanh(v2r * 1.25) * 0.62
        left = _apply_biquad(left, "highpass", 65.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 65.0, 0.707, sr)
        left = _apply_biquad(left, "lowpass", 1450.0, 0.75, sr)
        right = _apply_biquad(right, "lowpass", 1450.0, 0.75, sr)

    elif preset == "noise_riser":
        # Audible, smooth dark warehouse noise sweep peaking into the drop downbeat
        z1_l = z2_l = z1_r = z2_r = 0.0
        b0, b1, b2, a1, a2 = _biquad_coeffs("lowpass", 300.0, 1.8, sr)
        for i in frame_indices(n):
            frac = i / float(max(1, n - 1))
            if i % 128 == 0:
                cutoff = 300.0 * ((7200.0 / 300.0) ** (frac ** 1.35))
                b0, b1, b2, a1, a2 = _biquad_coeffs("lowpass", cutoff, 1.8 + 1.2 * frac, sr)
            # Smooth exponential swell with clean 15ms tail taper at the very end
            tail_fade = 1.0 if i < n - int(0.015 * sr) else max(0.0, (n - 1 - i) / max(1.0, 0.015 * sr))
            amp = (0.04 + 0.86 * (frac ** 2.1)) * tail_fade
            xl = rng.uniform(-1.0, 1.0) * amp
            xr = rng.uniform(-1.0, 1.0) * amp
            yl = b0 * xl + z1_l
            z1_l = b1 * xl - a1 * yl + z2_l
            z2_l = b2 * xl - a2 * yl
            yr = b0 * xr + z1_r
            z1_r = b1 * xr - a1 * yr + z2_r
            z2_r = b2 * xr - a2 * yr
            left[i] = max(-0.92, min(0.92, yl * 0.72))
            right[i] = max(-0.92, min(0.92, yr * 0.72))
        left = _apply_biquad(left, "highpass", 220.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 220.0, 0.707, sr)

    elif preset == "sub_impact":
        # Clean punchy warehouse drop boom + wide dark airy tail
        f_base = _lift_octave(base_hz, 36.0)
        phase = 0.0
        for i in frame_indices(n):
            t = i / float(sr)
            freq = f_base + 95.0 * math.exp(-t * 4.5)
            phase += 2.0 * math.pi * freq / sr
            sub = math.sin(phase) * math.exp(-t * 1.9) * min(1.0, t / 0.002) * 0.80
            air_l = rng.uniform(-1.0, 1.0) * math.exp(-t * 2.2) * 0.34
            air_r = rng.uniform(-1.0, 1.0) * math.exp(-t * 2.2) * 0.34
            left[i] = math.tanh(sub + air_l) * 0.84
            right[i] = math.tanh(sub + air_r) * 0.84
        left = _apply_biquad(left, "lowpass", 2200.0, 0.8, sr)
        right = _apply_biquad(right, "lowpass", 2200.0, 0.8, sr)

    elif preset == "trap_808_sub":
        # Deep gliding 808 sub bass with punchy attack & subtle warm harmonic saturation
        step_sec = beat_sec / 4.0
        hits = ((0, 0, 1.8), (6, 0, 1.2), (10, 3, 1.4), (14, 1, 0.9), (16, 0, 1.8), (22, 4, 1.5), (26, 2, 1.2))
        num_cycles = max(1, int(math.ceil(total_beats / 8.0)))
        for cyc in range(num_cycles):
            for st_idx, deg, dur_b in hits:
                start = int(round((cyc * 32 + st_idx) * step_sec * sr))
                if start >= n:
                    continue
                hlen = min(n - start, int(round(dur_b * beat_sec * sr)))
                semi = scale_ivs[deg % len(scale_ivs)]
                f_tgt = _lift_octave(base_hz * (2.0 ** (semi / 12.0)), 36.0)
                ph = math.tau * ((start * f_tgt / sr) % 1.0)
                for i in frame_indices(hlen):
                    t = i / float(sr)
                    f = f_tgt + 78.0 * math.exp(-t * 48.0)
                    ph += 2.0 * math.pi * f / sr
                    env = math.exp(-t * 1.9) * min(1.0, t / 0.002)
                    sig = math.tanh((math.sin(ph) * 1.35 + math.sin(2.0 * ph) * 0.18) * env) * 0.82
                    left[start + i] += sig
                    right[start + i] += sig
        left = _apply_biquad(left, "lowpass", 180.0, 0.8, sr)
        right = _apply_biquad(right, "lowpass", 180.0, 0.8, sr)
        left = _apply_biquad(left, "highpass", 28.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 28.0, 0.707, sr)

    elif preset == "breakbeat_kit":
        # Syncopated crisp breakbeat kick + snappy snare + shuffled ghost hats
        f_base = _lift_octave(base_hz, 42.0)
        step_sec = beat_sec / 4.0
        num_steps = int(math.ceil(total_beats * 4.0))
        kick_steps = {0, 10}
        snare_steps = {4, 12}
        ghost_steps = {7, 9, 15}
        for s in range(num_steps):
            sub = s % 16
            swing = (step_sec * 0.09) if (s % 2 == 1) else 0.0
            start = int(round(s * step_sec * sr + swing * sr))
            if start >= n:
                continue
            if sub in kick_steps:
                hlen = min(n - start, int(round(0.24 * sr)))
                ph = 0.0
                for i in frame_indices(hlen):
                    t = i / float(sr)
                    ph += 2.0 * math.pi * (f_base + 115.0 * math.exp(-t * 42.0)) / sr
                    sig = math.tanh(math.sin(ph) * 1.3) * math.exp(-t * 13.0) * 0.82
                    left[start + i] += sig
                    right[start + i] += sig
            if sub in snare_steps or sub in ghost_steps:
                is_ghost = sub in ghost_steps
                vel = 0.34 if is_ghost else 0.78
                hlen = min(n - start, int(round((0.08 if is_ghost else 0.16) * sr)))
                for i in frame_indices(hlen):
                    t = i / float(sr)
                    body = math.sin(2.0 * math.pi * (195.0 - 40.0 * t) * t) * math.exp(-t * 28.0) * 0.48
                    snap = rng.uniform(-1.0, 1.0) * math.exp(-t * (45.0 if is_ghost else 22.0)) * 0.62
                    sig = (body + snap) * vel
                    left[start + i] += sig * 0.96
                    right[start + i] += sig * 1.02
            if s % 2 == 0 or sub in (3, 11):
                hlen = min(n - start, int(round(0.04 * sr)))
                for i in frame_indices(hlen):
                    t = i / float(sr)
                    hat = rng.uniform(-1.0, 1.0) * math.exp(-t * 85.0) * 0.24
                    left[start + i] += hat * 0.85
                    right[start + i] += hat * 1.05
        left = _apply_biquad(left, "highpass", 35.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 35.0, 0.707, sr)

    elif preset == "house_clap_shaker":
        # Crisp 909 clap on beats 2 & 4 + rolling swung 16th-note stereo shaker
        step_sec = beat_sec / 4.0
        num_steps = int(math.ceil(total_beats * 4.0))
        for s in range(num_steps):
            sub = s % 16
            swing = (step_sec * 0.14) if (s % 2 == 1) else 0.0
            start = int(round(s * step_sec * sr + swing * sr))
            if start >= n:
                continue
            # Rolling shaker every 16th with organic accent pattern
            sh_vel = 0.52 if (sub % 4 == 2) else (0.28 if (sub % 2 == 1) else 0.16)
            sh_len = min(n - start, int(round(0.055 * sr)))
            p_l = 0.82 if (s % 2 == 0) else 0.56
            p_r = 0.56 if (s % 2 == 0) else 0.82
            for i in frame_indices(sh_len):
                t = i / float(sr)
                env = min(1.0, t / 0.008) * math.exp(-t * 58.0)
                sig = rng.uniform(-1.0, 1.0) * env * sh_vel
                left[start + i] += sig * p_l
                right[start + i] += sig * p_r
            if sub in (4, 12):
                cl_len = min(n - start, int(round(0.18 * sr)))
                for i in frame_indices(cl_len):
                    t = i / float(sr)
                    burst = 1.0 if (t < 0.005 or (0.011 <= t < 0.016) or (0.022 <= t < 0.028)) else 0.52
                    env = math.exp(-t * 20.0) * burst
                    sig = rng.uniform(-1.0, 1.0) * env * 0.68
                    left[start + i] += sig * 0.95
                    right[start + i] += sig * 1.02
        left = _apply_biquad(left, "highpass", 1100.0, 0.75, sr)
        right = _apply_biquad(right, "highpass", 1100.0, 0.75, sr)

    elif preset == "reese_bass":
        # Dark detuned stereo Reese bass with slow phase movement & warm analog lowpass
        f0 = _lift_octave(base_hz, 41.0)
        # Detune the octave layer so beating never cancels the tuned fundamental.
        saw_hz = 2 * f0
        ph_l1 = ph_l2 = ph_r1 = ph_r2 = 0.0
        dur_s = max(1.0, total_beats * beat_sec)
        for i in frame_indices(n):
            t = i / float(sr)
            lfo = 0.5 + 0.5 * math.sin(2.0 * math.pi * t / (dur_s * 0.5))
            det = 0.006 + 0.004 * lfo
            d1 = (saw_hz * (1.0 - det)) / sr
            d2 = (saw_hz * (1.0 + det)) / sr
            d3 = (saw_hz * (1.0 - det * 0.85)) / sr
            d4 = (saw_hz * (1.0 + det * 1.15)) / sr
            ph_l1 = (ph_l1 + d1) % 1.0
            ph_l2 = (ph_l2 + d2) % 1.0
            ph_r1 = (ph_r1 + d3) % 1.0
            ph_r2 = (ph_r2 + d4) % 1.0
            s_l = (2.0 * ph_l1 - 1.0 - _polyblep(ph_l1, d1)) + (2.0 * ph_l2 - 1.0 - _polyblep(ph_l2, d2))
            s_r = (2.0 * ph_r1 - 1.0 - _polyblep(ph_r1, d3)) + (2.0 * ph_r2 - 1.0 - _polyblep(ph_r2, d4))
            sub = math.sin(2.0 * math.pi * f0 * t) * 0.80
            left[i] = math.tanh((s_l * 0.42 + sub) * 1.15) * 0.65
            right[i] = math.tanh((s_r * 0.42 + sub) * 1.15) * 0.65
        left = _apply_biquad(left, "lowpass", 420.0, 1.35, sr)
        right = _apply_biquad(right, "lowpass", 440.0, 1.35, sr)
        left = _apply_biquad(left, "highpass", 34.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 34.0, 0.707, sr)

    elif preset == "fm_pluck_arp":
        # Clean glassy 2-operator FM mallet/pluck rhythmic pulse in key (minimal & spacious!)
        step_sec = beat_sec / 4.0
        num_steps = int(math.ceil(total_beats * 4.0))
        pattern = (0, None, 4, None, None, 2, None, 0, None, 4, None, None, 5, None, 2, None)
        for s in range(num_steps):
            deg = pattern[s % len(pattern)]
            if deg is None:
                continue
            start = int(round(s * step_sec * sr))
            hlen = min(n - start, int(round(step_sec * 1.6 * sr)))
            semi = scale_ivs[deg % len(scale_ivs)]
            fc = mid_hz * (2.0 ** (semi / 12.0))
            fm = fc * 2.0
            pan_l = 0.75 if (s % 4 < 2) else 0.42
            pan_r = 1.15 - pan_l
            for i in frame_indices(hlen):
                t = i / float(sr)
                mod_idx = 2.6 * math.exp(-t * 22.0)
                amp = math.exp(-t * 9.5) * min(1.0, t / 0.002) * 0.54
                sig = math.sin(2.0 * math.pi * fc * t + mod_idx * math.sin(2.0 * math.pi * fm * t)) * amp
                left[start + i] += sig * pan_l
                right[start + i] += sig * pan_r
        left = _apply_biquad(left, "highpass", 180.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 180.0, 0.707, sr)

    elif preset == "deep_sub_pulse":
        # Tight offbeat club sub bass pulse (clears kick transient completely!)
        f0 = _lift_octave(base_hz, 39.0)
        ph = 0.0
        for i in frame_indices(n):
            t = i / float(sr)
            bp = (t / beat_sec) % 1.0
            env = 0.0 if bp < 0.25 else math.sin(math.pi * min(1.0, (bp - 0.25) / 0.70)) ** 1.3
            ph += 2.0 * math.pi * f0 / sr
            sig = math.tanh((math.sin(ph) * 0.85 + math.sin(2.0 * ph) * 0.16) * env * 1.2) * 0.64
            left[i] = sig
            right[i] = sig
        left = _apply_biquad(left, "lowpass", 150.0, 0.707, sr)
        right = _apply_biquad(right, "lowpass", 150.0, 0.707, sr)

    elif preset == "shimmer_pad":
        # Wide lush 9th atmospheric shimmer pad honoring scale quality (HP > 240 Hz, ZERO low hum!)
        chord_semis = (0, 4, 7, 11, 14) if (4 in scale_ivs and 3 not in scale_ivs) else (0, 3, 7, 10, 14)
        chord_ratios = tuple(2.0 ** (st / 12.0) for st in chord_semis)
        dur_s = max(1.0, total_beats * beat_sec)
        for i in frame_indices(n):
            t = i / float(sr)
            swell = 0.55 + 0.45 * math.sin(2.0 * math.pi * t / dur_s - 0.5 * math.pi)
            vl = vr = 0.0
            for idx_c, r in enumerate(chord_ratios):
                f = mid_hz * r
                vl += math.sin(2.0 * math.pi * f * (1.0 - 0.002 * (idx_c - 2)) * t) * 0.16
                vr += math.sin(2.0 * math.pi * f * (1.0 + 0.0022 * (idx_c - 2)) * t) * 0.16
            left[i] = vl * swell * 0.72
            right[i] = vr * (1.12 - 0.45 * swell) * 0.72
        left = _apply_biquad(left, "highpass", 250.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 250.0, 0.707, sr)
        left = _apply_biquad(left, "lowpass", 3600.0, 0.8, sr)
        right = _apply_biquad(right, "lowpass", 3600.0, 0.8, sr)

    elif preset == "vinyl_foley_air":
        # Warm analog vinyl hiss + subtle stochastic crackle & dark studio air
        p_l = p_r = 0.0
        for i in frame_indices(n):
            p_l = p_l * 0.86 + rng.uniform(-1.0, 1.0) * 0.14
            p_r = p_r * 0.86 + rng.uniform(-1.0, 1.0) * 0.14
            pop = rng.uniform(0.35, 0.75) * (1.0 if rng.random() < 0.5 else -1.0) if rng.random() < 0.00055 else 0.0
            left[i] = p_l * 0.34 + pop * 0.65
            right[i] = p_r * 0.34 + (pop * 0.45 if rng.random() < 0.5 else 0.0)
        left = _apply_biquad(left, "highpass", 420.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 420.0, 0.707, sr)
        left = _apply_biquad(left, "lowpass", 7500.0, 0.707, sr)
        right = _apply_biquad(right, "lowpass", 7500.0, 0.707, sr)

    elif preset == "metallic_bell_hit":
        # Dark cavernous FM metallic bell/gong accent with long stereo shimmer decay
        partials = ((1.0, 0.55, 1.2), (2.756, 0.32, 1.8), (5.404, 0.18, 2.9), (8.93, 0.10, 4.2))
        f0 = mid_hz * 1.0
        for i in frame_indices(n):
            t = i / float(sr)
            atk = min(1.0, t / 0.003)
            vl = vr = 0.0
            for ratio, amp, dec in partials:
                vl += math.sin(2.0 * math.pi * f0 * ratio * t) * math.exp(-t * dec) * amp
                vr += math.sin(2.0 * math.pi * f0 * ratio * 1.003 * t) * math.exp(-t * dec) * amp
            left[i] = math.tanh(vl * atk * 1.1) * 0.72
            right[i] = math.tanh(vr * atk * 1.1) * 0.72
        left = _apply_biquad(left, "highpass", 220.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 220.0, 0.707, sr)

    elif preset == "reverse_cymbal_swell":
        # Smooth metallic reverse crash cymbal sweeping tightly into the final beat
        metal_freqs = (3120.0, 4490.0, 5810.0, 7340.0, 9120.0)
        for i in frame_indices(n):
            frac = i / float(max(1, n - 1))
            t = i / float(sr)
            tail_fade = 1.0 if i < n - int(0.012 * sr) else max(0.0, (n - 1 - i) / max(1.0, 0.012 * sr))
            env = (frac ** 2.6) * tail_fade * 0.72
            m = sum(1.0 if ((mf * t) % 1.0) < 0.5 else -1.0 for mf in metal_freqs) / len(metal_freqs)
            left[i] = (rng.uniform(-1.0, 1.0) * 0.7 + m * 0.3) * env
            right[i] = (rng.uniform(-1.0, 1.0) * 0.7 + m * 0.3) * env
        left = _apply_biquad(left, "highpass", 2600.0, 0.75, sr)
        right = _apply_biquad(right, "highpass", 2600.0, 0.75, sr)

    elif preset == "tape_stop_downer":
        # Classic analog reel-to-reel pitch-drop tape stop effect
        ph1 = ph2 = 0.0
        f_start = mid_hz * 1.5
        for i in frame_indices(n):
            frac = i / float(max(1, n - 1))
            speed = max(0.02, (1.0 - frac) ** 2.2)
            f1 = f_start * speed
            f2 = f_start * 1.5 * speed
            ph1 = (ph1 + f1 / sr) % 1.0
            ph2 = (ph2 + f2 / sr) % 1.0
            env = min(1.0, i / max(1.0, 0.01 * sr)) * (1.0 - frac ** 3.0) * 0.65
            s1 = 2.0 * ph1 - 1.0 - _polyblep(ph1, f1 / sr)
            s2 = 2.0 * ph2 - 1.0 - _polyblep(ph2, f2 / sr)
            left[i] = (s1 * 0.6 + s2 * 0.4) * env
            right[i] = (s1 * 0.55 + s2 * 0.45) * env
        left = _apply_biquad(left, "lowpass", 2800.0, 0.9, sr)
        right = _apply_biquad(right, "lowpass", 2800.0, 0.9, sr)

    return left, right, role_map[preset]


def compute_waveform_peaks(left: list[float], right: list[float], num_bins: int = 128) -> list[int]:
    """Compute a compact quantized [0..100] peak envelope for instant DAW clip waveforms."""
    n = min(len(left), len(right))
    if n <= 0 or num_bins <= 0:
        return []
    bins = min(num_bins, n)
    if _np is not None:
        arr_l = _np.abs(_np.asarray(left[:n], dtype=_np.float64))
        arr_r = _np.abs(_np.asarray(right[:n], dtype=_np.float64))
        mono_pk = _np.maximum(arr_l, arr_r)
        edges = _np.linspace(0, n, bins + 1, dtype=_np.int64)
        out = []
        for i in range(bins):
            seg = mono_pk[edges[i] : max(edges[i] + 1, edges[i + 1])]
            pk = float(seg.max()) if seg.size else 0.0
            out.append(max(0, min(100, int(round(pk * 100.0)))))
        return out
    step = n / float(bins)
    out = []
    for i in range(bins):
        s0 = int(i * step)
        s1 = max(s0 + 1, min(n, int((i + 1) * step)))
        pk = 0.0
        for j in range(s0, s1):
            v = abs(left[j])
            vr = abs(right[j])
            if vr > v:
                v = vr
            if v > pk:
                pk = v
        out.append(max(0, min(100, int(round(pk * 100.0)))))
    return out


def compute_wav_peaks(path: Path, num_bins: int = 128) -> list[int]:
    """Read a WAV and compute its compact [0..100] peak envelope."""
    left, right, _ = read_wav_stereo_float(path)
    return compute_waveform_peaks(left, right, num_bins=num_bins)


def prepare_sample(
    con: sqlite3.Connection,
    project: dict[str, Any],
    args: dict[str, Any],
    app_dir: Path,
    *,
    deadline: float | None = None,
    preserve_tempo: bool = False,
) -> dict[str, Any]:
    """Condition an existing project sample/WAV or synthesize a BPM-locked loop stem."""
    import elastic

    pid = str(project["id"])
    proj_bpm = int(project["bpm"])
    preserve_tempo = args.get("preserve_tempo", preserve_tempo)
    if type(preserve_tempo) is not bool:
        raise SamplePrepError("sample.bad_field", "preserve_tempo must be boolean")
    bit_depth = args.get("bit_depth")
    if bit_depth is not None and (type(bit_depth) is not int or bit_depth not in (16, 24)):
        raise SamplePrepError("sample.bad_field", "bit_depth must be 16 or 24")

    bpm = args.get("bpm", proj_bpm)
    if isinstance(bpm, bool) or not isinstance(bpm, int) or not (20 <= bpm <= 320):
        raise SamplePrepError("sample.bad_field", "bpm must be an integer 20..320")

    source_aref_id = str(args.get("audio_ref_id") or "").strip() or None
    source_rel = str(args.get("relative_path") or "").strip() or None
    synth_preset = str(args.get("synth_preset") or "").strip() or None

    provided_sources = sum(1 for s in (source_aref_id, source_rel, synth_preset) if s)
    if provided_sources != 1:
        raise SamplePrepError(
            "sample.bad_field",
            "Provide exactly one of audio_ref_id, relative_path, or synth_preset",
        )

    role = str(args.get("role") or "").strip().lower() or None
    if role is not None and role not in SAMPLE_ROLES:
        raise SamplePrepError("sample.bad_field", f"role must be one of {sorted(SAMPLE_ROLES)}")

    place_track_id = str(args.get("place_on_track_id") or "").strip() or None
    if place_track_id is not None:
        has_tr = con.execute(
            "SELECT 1 FROM daw_records WHERE project_id=? AND section='tracks' AND id=?",
            (pid, place_track_id),
        ).fetchone()
        if not has_tr:
            raise SamplePrepError("sample.dangling_track", f"Track {place_track_id!r} not found")

    raw_bars = args.get("target_bars")
    target_bars: float | None = None
    if raw_bars is not None:
        if isinstance(raw_bars, bool) or not isinstance(raw_bars, (int, float)) or not (0.25 <= float(raw_bars) <= 64.0):
            raise SamplePrepError("sample.bad_field", "target_bars must be between 0.25 and 64")
        target_bars = float(raw_bars)

    loop_explicit = ("seamless_loop_ms" in args) or ("loop_crossfade_ms" in args)
    loop_ms = args.get("seamless_loop_ms", args.get("loop_crossfade_ms", 0.0))
    if isinstance(loop_ms, bool) or not isinstance(loop_ms, (int, float)) or not (0.0 <= float(loop_ms) <= 500.0):
        raise SamplePrepError("sample.bad_field", "seamless_loop_ms must be between 0 and 500")
    loop_ms_f = float(loop_ms)
    if (not loop_explicit and place_track_id is not None and synth_preset is not None
            and synth_preset not in ONE_SHOT_PRESETS and role not in ONE_SHOT_ROLES):
        loop_ms_f = 40.0

    edge_ms = {}
    for fname in ("fade_in_ms", "fade_out_ms"):
        fval = args.get(fname, 0.0)
        if isinstance(fval, bool) or not isinstance(fval, (int, float)) or not (0.0 <= float(fval) <= 5000.0):
            raise SamplePrepError("sample.bad_field", f"{fname} must be between 0 and 5000")
        edge_ms[fname] = float(fval)
    # Unset follows the loop: true trims always, false keeps the source tail.
    trim_silence = args.get("trim_silence")
    if trim_silence is not None and not isinstance(trim_silence, bool):
        raise SamplePrepError("sample.bad_field", "trim_silence must be boolean")
    if synth_preset in ONE_SHOT_PRESETS or (role in ONE_SHOT_ROLES and any(edge_ms.values())):
        loop_ms_f = 0.0  # A one-shot has no seam to wrap. Its edge fades apply instead.

    dsp_applied: list[str] = []
    inherited_warnings: list[str] = []
    prior_bleed_gain_db = 0.0
    extra_tail_l: list[float] | None = None
    extra_tail_r: list[float] | None = None

    if synth_preset is not None:
        bars_to_synth = target_bars if target_bars is not None else 2.0
        root = str(args.get("root") or "F").strip()
        if root not in mt.ROOT_TO_PC:
            raise SamplePrepError("sample.bad_field", f"root must be one of {sorted(mt.ROOT_TO_PC)}")
        scale = str(args.get("scale") or "phrygian").strip().lower()
        if scale not in mt.SCALES:
            raise SamplePrepError("sample.bad_field", f"scale must be one of {sorted(mt.SCALES)}")
        seed = args.get("seed", 0)
        if isinstance(seed, bool) or not isinstance(seed, int) or not (0 <= seed <= 2**32 - 1):
            raise SamplePrepError("sample.bad_field", "seed must be an integer 0..4294967295")
        sr = args.get("sample_rate", DEFAULT_SAMPLE_RATE)
        if isinstance(sr, bool) or not isinstance(sr, int) or sr not in (44100, 48000):
            raise SamplePrepError("sample.bad_field", "sample_rate must be 44100 or 48000")
        req_frames = int(round(bars_to_synth * 4.0 * (60.0 / bpm) * sr))
        if req_frames > MAX_SAMPLE_FRAMES:
            raise SamplePrepError("sample.too_long", f"Requested {bars_to_synth} bars at {bpm} BPM exceeds {MAX_SAMPLE_FRAMES} frame limit")
        # Synthesize slightly beyond the bar boundary when seamless loop wrap is enabled so overlap-add has true tail continuity!
        extra_bars = (loop_ms_f / 1000.0) / (4.0 * 60.0 / bpm) if loop_ms_f > 0 else 0.0
        synth_bars = bars_to_synth + extra_bars if (req_frames + int(round((loop_ms_f / 1000.0) * sr)) <= MAX_SAMPLE_FRAMES) else bars_to_synth
        left, right, inferred_role = _synth_techno_loop(
            synth_preset, bpm=bpm, bars=synth_bars, root=root, scale=scale, seed=seed, sr=sr, deadline=deadline
        )
        _check_synth_deadline(deadline)
        if len(left) > req_frames:
            extra_tail_l = left[req_frames:]
            extra_tail_r = right[req_frames:]
            left = left[:req_frames]
            right = right[:req_frames]
        role = role or inferred_role
        dsp_applied.append(f"synth:{synth_preset}")
        default_name = f"{synth_preset}_{bpm}bpm_{bars_to_synth:g}bar"
    else:
        if source_aref_id is not None:
            row = con.execute(
                "SELECT record_json FROM daw_records WHERE project_id=? AND section='audio_refs' AND id=?",
                (pid, source_aref_id),
            ).fetchone()
            if row is None:
                raise SamplePrepError("sample.not_found", f"audio_ref {source_aref_id!r} not found")
            aref = json.loads(row[0])
            source_rel = str(aref.get("relative_path") or "").strip()
            if role is None and isinstance(aref.get("role"), str) and aref["role"] in SAMPLE_ROLES:
                role = aref["role"]
            prior_bleed_gain_db = float(aref.get("bleed_gain_db") or 0.0)
            for tag in aref.get("dsp_applied") or []:
                s_tag = str(tag)
                if s_tag in ("warning:varispeed_tempo_shifted", "warning:bleed_gain_capped"):
                    if s_tag not in inherited_warnings:
                        inherited_warnings.append(s_tag)
                elif s_tag.startswith("pitch:") and s_tag.endswith("st"):
                    try:
                        if abs(float(s_tag[6:-2])) >= 0.25 and "warning:varispeed_tempo_shifted" not in inherited_warnings:
                            inherited_warnings.append("warning:varispeed_tempo_shifted")
                    except ValueError:
                        pass
        src_path = _checked_data_file(app_dir, source_rel or "")
        left, right, sr = read_wav_stereo_float(src_path)
        if bit_depth is None:
            with audio_meter.open_wav(src_path) as source:
                bit_depth = 24 if source.width >= 3 else 16
        req_sr = args.get("sample_rate")
        if req_sr is not None:
            if isinstance(req_sr, bool) or not isinstance(req_sr, int) or req_sr not in (44100, 48000):
                raise SamplePrepError("sample.bad_field", "sample_rate must be 44100 or 48000")
            if req_sr != sr:
                ratio = float(sr) / float(req_sr)
                left = _resample_linear(left, ratio, src_sr=sr)
                right = _resample_linear(right, ratio, src_sr=sr)
                sr = req_sr
                dsp_applied.append(f"resample:{sr}hz")
        default_name = f"{src_path.stem}_prep"
        role = role or "other"

    # 1. Optional trim_start_s / trim_end_s
    trim_start = args.get("trim_start_s")
    trim_end = args.get("trim_end_s")
    if trim_start is not None or trim_end is not None:
        s0 = 0
        s1 = len(left)
        if trim_start is not None:
            if isinstance(trim_start, bool) or not isinstance(trim_start, (int, float)) or float(trim_start) < 0:
                raise SamplePrepError("sample.bad_field", "trim_start_s must be >= 0")
            s0 = min(len(left) - 1, int(round(float(trim_start) * sr)))
        if trim_end is not None:
            if isinstance(trim_end, bool) or not isinstance(trim_end, (int, float)) or float(trim_end) <= 0:
                raise SamplePrepError("sample.bad_field", "trim_end_s must be > 0")
            s1 = min(len(left), int(round(float(trim_end) * sr)))
        if s1 <= s0:
            raise SamplePrepError("sample.bad_field", "trim_end_s must be greater than trim_start_s")
        left = left[s0:s1]
        right = right[s0:s1]
        dsp_applied.append("trim")

    # 2. Optional pitch shift (semitones)
    pitch_st = args.get("pitch_semitones", 0.0)
    if isinstance(pitch_st, bool) or not isinstance(pitch_st, (int, float)) or not (-24.0 <= float(pitch_st) <= 24.0):
        raise SamplePrepError("sample.bad_field", "pitch_semitones must be between -24 and 24")
    elastic_applied = False
    if preserve_tempo and abs(pitch_st) >= 0.05 and elastic.has_rubberband():
        # Stage exactly the trimmed/resampled audio including any true overlap tail.
        n_main = len(left)
        try:
            _, tmp_dir = backends.runtime_tmp_env(app_dir)
            with tempfile.TemporaryDirectory(dir=tmp_dir) as work:
                staged = Path(work) / "source.wav"
                write_wav_stereo_pcm24(staged, left + extra_tail_l if extra_tail_l else left,
                                       right + extra_tail_r if extra_tail_r else right, sr)
                warped, info = elastic.render_warped_wav(app_dir, staged, pitch_semitones=pitch_st)
                comb_l, comb_r, sr = read_wav_stereo_float(warped)
        except (elastic.ElasticError, backends.BackendError) as exc:
            raise SamplePrepError(exc.code, str(exc)) from exc
        if info["tempo_preserved"]:
            left, extra_tail_l = comb_l[:n_main], comb_l[n_main:] or None
            right, extra_tail_r = comb_r[:n_main], comb_r[n_main:] or None
            dsp_applied.append(f"pitch_elastic:{pitch_st:+.2f}st")
            elastic_applied = True
    if not elastic_applied and abs(float(pitch_st)) > 1e-4:
        ratio = 2.0 ** (float(pitch_st) / 12.0)
        if extra_tail_l and extra_tail_r:
            n_main_res = max(1, int(round(len(left) / ratio)))
            comb_l = _resample_linear(left + extra_tail_l, ratio, src_sr=sr)
            comb_r = _resample_linear(right + extra_tail_r, ratio, src_sr=sr)
            left, extra_tail_l = comb_l[:n_main_res], comb_l[n_main_res:]
            right, extra_tail_r = comb_r[:n_main_res], comb_r[n_main_res:]
        else:
            left = _resample_linear(left, ratio, src_sr=sr)
            right = _resample_linear(right, ratio, src_sr=sr)
        dsp_applied.append(f"pitch:{float(pitch_st):+.2f}st")
        if abs(pitch_st) >= 0.05:
            dsp_applied.append("warning:varispeed_tempo_shifted")

    # Cut song-ending fades and silence, which would otherwise dip on every loop pass
    if synth_preset is None and trim_silence is not False and (trim_silence or loop_ms_f > 0.0):
        before = len(left)
        if trim_silence:
            left, right = trim_silence_tail(left, right, sr)
        clean = len(left)
        if loop_ms_f > 0.0:
            clean = _fade_out_start(left, right, sr, bpm)
            left, right, extra_tail_l, extra_tail_r = extract_clean_loop_window(
                left, right, sr, bpm, target_bars=target_bars, clean_frames=clean,
                overlap_frames=int(round(loop_ms_f / 1000.0 * sr)))
        if clean < before:
            dsp_applied.append("trim_silence")

    # 3. Optional reverse
    reverse = args.get("reverse", False)
    if not isinstance(reverse, bool):
        raise SamplePrepError("sample.bad_field", "reverse must be boolean")
    if reverse:
        left.reverse()
        right.reverse()
        extra_tail_l = extra_tail_r = None  # Audio after the end no longer follows the loop.
        dsp_applied.append("reverse")

    # 4. Exact bar alignment (reject exceeding MAX_SAMPLE_FRAMES; preserve tail overflow for seamless loop wrap!)
    if target_bars is not None:
        exact_frames = _bar_frames(target_bars, bpm, sr)
        if exact_frames > MAX_SAMPLE_FRAMES:
            raise SamplePrepError("sample.too_long", f"Requested {target_bars} bars at {bpm} BPM exceeds {MAX_SAMPLE_FRAMES} frame limit")
        if len(left) > exact_frames:
            if extra_tail_l is None:
                extra_tail_l = left[exact_frames:]
                extra_tail_r = right[exact_frames:]
            left = left[:exact_frames]
            right = right[:exact_frames]
        elif len(left) < exact_frames:
            pad = exact_frames - len(left)
            left.extend([0.0] * pad)
            right.extend([0.0] * pad)
        dsp_applied.append(f"bars:{target_bars:g}@{bpm}bpm")

    # 5. Optional highpass / lowpass conditioning filters (continuous across main + overflow tail!)
    hp_hz = args.get("highpass_hz")
    if hp_hz is not None:
        if isinstance(hp_hz, bool) or not isinstance(hp_hz, (int, float)) or not (20.0 <= float(hp_hz) <= 12000.0):
            raise SamplePrepError("sample.bad_field", "highpass_hz must be between 20 and 12000")
        n_main = len(left)
        if extra_tail_l and extra_tail_r:
            comb_l = _apply_biquad(left + extra_tail_l, "highpass", float(hp_hz), 0.707, sr)
            comb_r = _apply_biquad(right + extra_tail_r, "highpass", float(hp_hz), 0.707, sr)
            left, extra_tail_l = comb_l[:n_main], comb_l[n_main:]
            right, extra_tail_r = comb_r[:n_main], comb_r[n_main:]
        else:
            left = _apply_biquad(left, "highpass", float(hp_hz), 0.707, sr)
            right = _apply_biquad(right, "highpass", float(hp_hz), 0.707, sr)
        dsp_applied.append(f"hpf:{float(hp_hz):.0f}hz")

    lp_hz = args.get("lowpass_hz")
    if lp_hz is not None:
        if isinstance(lp_hz, bool) or not isinstance(lp_hz, (int, float)) or not (20.0 <= float(lp_hz) <= 20000.0):
            raise SamplePrepError("sample.bad_field", "lowpass_hz must be between 20 and 20000")
        n_main = len(left)
        if extra_tail_l and extra_tail_r:
            comb_l = _apply_biquad(left + extra_tail_l, "lowpass", float(lp_hz), 0.707, sr)
            comb_r = _apply_biquad(right + extra_tail_r, "lowpass", float(lp_hz), 0.707, sr)
            left, extra_tail_l = comb_l[:n_main], comb_l[n_main:]
            right, extra_tail_r = comb_r[:n_main], comb_r[n_main:]
        else:
            left = _apply_biquad(left, "lowpass", float(lp_hz), 0.707, sr)
            right = _apply_biquad(right, "lowpass", float(lp_hz), 0.707, sr)
        dsp_applied.append(f"lpf:{float(lp_hz):.0f}hz")

    # 6. Optional seamless loop crossfade wrap
    if loop_ms_f > 0.0:
        xf_frames = int(round((loop_ms_f / 1000.0) * sr))
        left, right = _apply_seamless_loop_wrap(
            left, right, xf_frames, extra_tail_l=extra_tail_l, extra_tail_r=extra_tail_r
        )
        dsp_applied.append(f"loop_xfade:{loop_ms_f:.1f}ms")

    # 7. Optional fade_in_ms / fade_out_ms. Fading a wrapped loop would cut a hole in its seam.
    if loop_ms_f > 0.0 and any(edge_ms.values()):
        dsp_applied.append("edge_fades:skipped_for_loop")
        edge_ms = {}
    for fname, fval in edge_ms.items():
        is_in = fname == "fade_in_ms"
        if fval > 0.0:
            ff = min(len(left), int(round((fval / 1000.0) * sr)))
            if ff > 1:
                for i in range(ff):
                    w = i / float(ff - 1)
                    if is_in:
                        left[i] *= w
                        right[i] *= w
                    else:
                        idx = len(left) - ff + i
                        left[idx] *= (1.0 - w)
                        right[idx] *= (1.0 - w)
                dsp_applied.append(f"{fname}:{fval:.1f}")

    # 8. Optional peak normalization (dBFS) with cumulative bleed-gain protection across re-prep passes
    norm_db = args.get("normalize_peak_db")
    new_bleed_gain_db = prior_bleed_gain_db
    if norm_db is not None:
        if isinstance(norm_db, bool) or not isinstance(norm_db, (int, float)) or not (-24.0 <= float(norm_db) <= 0.0):
            raise SamplePrepError("sample.bad_field", "normalize_peak_db must be between -24 and 0")
        peak = max((max(abs(left[i]), abs(right[i])) for i in range(len(left))), default=0.0)
        if peak > 1e-6:
            target_lin = 10.0 ** (float(norm_db) / 20.0)
            gain = target_lin / peak
            if synth_preset is None and len(left) > 0:
                rms_lin = math.sqrt((math.sumprod(left, left) + math.sumprod(right, right)) / (2.0 * len(left)))
                rms_dbfs = 20.0 * math.log10(max(1e-9, rms_lin))
                is_bleed_lineage = (rms_dbfs < -32.0) or (prior_bleed_gain_db > 0.0) or ("warning:bleed_gain_capped" in inherited_warnings)
                if is_bleed_lineage:
                    remaining_db = max(0.0, 14.0 - prior_bleed_gain_db)
                    max_bleed_gain = 10.0 ** (remaining_db / 20.0)
                    if gain > max_bleed_gain:
                        gain = max_bleed_gain
                        if "warning:bleed_gain_capped" not in dsp_applied:
                            dsp_applied.append("warning:bleed_gain_capped")
                    applied_db = 20.0 * math.log10(max(1e-9, gain))
                    new_bleed_gain_db = round(prior_bleed_gain_db + max(0.0, applied_db), 2)
            left = [x * gain for x in left]
            right = [x * gain for x in right]
            dsp_applied.append(f"norm:{float(norm_db):.1f}dbfs")

    for wtag in inherited_warnings:
        if wtag not in dsp_applied:
            dsp_applied.append(wtag)
    if len(dsp_applied) > 16:
        warns = [t for t in dsp_applied if t.startswith("warning:")]
        others = [t for t in dsp_applied if not t.startswith("warning:")]
        dsp_applied = others[: max(0, 16 - len(warns))] + warns[:16]

    _check_synth_deadline(deadline)
    # Stage the WAV before acquiring the SQLite writer lock.
    raw_name = str(args.get("name") or default_name).strip()[:80]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("._-") or "sample"
    proj_key = hashlib.sha256(pid.encode("utf-8")).hexdigest()[:16]
    samples_dir = app_dir / "data" / "outputs" / "samples" / proj_key
    _check_output(app_dir, samples_dir)
    staged_path = samples_dir / f".stage-{slug}-{uuid.uuid4().hex}.wav"
    _check_output(app_dir, staged_path)
    writer = write_wav_stereo_pcm24 if bit_depth == 24 else write_wav_stereo_pcm16
    wav_info = writer(staged_path, left, right, sr)
    final_name = f"{slug}-{wav_info['sha256'][:12]}.wav"
    final_path = samples_dir / final_name
    rel_out = final_path.relative_to(app_dir).as_posix()

    actual_bars = round((wav_info["frames"] / float(sr)) / (4.0 * 60.0 / bpm), 4)
    peaks = compute_waveform_peaks(left, right, num_bins=128)
    aref_id = "aref-" + uuid.uuid4().hex[:10]
    aref_rec = {
        "id": aref_id,
        "name": raw_name,
        "role": role,
        "bpm": bpm,
        "bars": actual_bars,
        "relative_path": rel_out,
        "sha256": wav_info["sha256"],
        "bytes": wav_info["bytes"],
        "sample_rate": wav_info["sample_rate"],
        "channels": wav_info["channels"],
        "bit_depth": wav_info["sample_width"] * 8,
        "sample_width": wav_info["sample_width"],
        "duration_s": wav_info["duration_s"],
        "peaks": peaks,
        "dsp_applied": dsp_applied,
    }
    if source_aref_id:
        aref_rec["source_audio_ref_id"] = source_aref_id
    if synth_preset:
        aref_rec["synth_preset"] = synth_preset
        aref_rec["root"] = root
        aref_rec["scale"] = scale
    if new_bleed_gain_db > 0.0:
        aref_rec["bleed_gain_db"] = new_bleed_gain_db

    place_clip_id: str | None = None
    try:
        with db.tx(con) as rollback:
            row = con.execute("SELECT revision FROM daw_projects WHERE id=?", (pid,)).fetchone()
            if row is None:
                raise SamplePrepError("sample.not_found", f"Project {pid!r} not found")
            new_rev = int(row[0]) + 1
            now = time.time_ns()

            con.execute(
                "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                (pid, "audio_refs", aref_id, json.dumps(aref_rec, separators=(",", ":"))),
            )

            if place_track_id is not None:
                has_tr = con.execute(
                    "SELECT 1 FROM daw_records WHERE project_id=? AND section='tracks' AND id=?",
                    (pid, place_track_id),
                ).fetchone()
                if not has_tr:
                    raise SamplePrepError("sample.dangling_track", f"Track {place_track_id!r} not found")
                clip_len_ticks = max(120, int(round(actual_bars * 4 * PPQ)))
                place_clip_id = "clip-" + uuid.uuid4().hex[:10]
                clip_rec = {
                    "id": place_clip_id,
                    "track_id": place_track_id,
                    "kind": "audio",
                    "name": raw_name,
                    "audio_ref_id": aref_id,
                    "relative_path": rel_out,
                    "start_tick": 0,
                    "length_ticks": clip_len_ticks,
                    "loop_enabled": True,
                    "loop_length_ticks": clip_len_ticks,
                    "gain_db": 0.0,
                }
                con.execute(
                    "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                    (pid, "clips", place_clip_id, json.dumps(clip_rec, separators=(",", ":"))),
                )

            con.execute(
                "UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?",
                (new_rev, now, pid),
            )
            db.bump(con, "sample_prep", now)
            _publish_output(app_dir, staged_path, final_path, rollback)
    except BaseException:
        _remove_output(app_dir, staged_path)
        raise

    res = {
        "project_id": pid,
        "audio_ref_id": aref_id,
        "revision": new_rev,
        "name": raw_name,
        "role": role,
        "bpm": bpm,
        "bars": aref_rec["bars"],
        "relative_path": rel_out,
        "sha256": wav_info["sha256"],
        "bytes": wav_info["bytes"],
        "sample_rate": wav_info["sample_rate"],
        "channels": wav_info["channels"],
        "sample_width": wav_info["sample_width"],
        "bit_depth": wav_info["sample_width"] * 8,
        "duration_s": wav_info["duration_s"],
        "dsp_applied": dsp_applied,
    }
    if place_clip_id:
        res["clip_id"] = place_clip_id
        res["track_id"] = place_track_id
    return res


def _zero_phase_lowpass_145(samples: list[float], sr: int) -> list[float]:
    """Forward-backward 2nd-order Butterworth LP at 145 Hz (zero phase, pure stdlib fallback)."""
    try:
        from scipy.signal import butter, sosfiltfilt  # type: ignore
        if _np is not None:
            sos = butter(4, 145.0, btype="lowpass", fs=sr, output="sos")
            return sosfiltfilt(sos, _np.asarray(samples, dtype=_np.float64)).tolist()
    except Exception:
        pass
    fwd = _apply_biquad(samples, "lowpass", 145.0, 0.7071, sr)
    fwd.reverse()
    bwd = _apply_biquad(fwd, "lowpass", 145.0, 0.7071, sr)
    bwd.reverse()
    return bwd


def _split_midhi_perc_harm(mid_l: list[float], mid_r: list[float], sr: int, *, deadline=None) -> tuple[list[float], list[float], list[float], list[float]]:
    """Exact additive split of mid/high stereo audio into (perc_l, perc_r, harm_l, harm_r)."""
    n = len(mid_l)
    try:
        import librosa  # type: ignore
        if _np is not None and n >= 2048:
            out_pl = []
            out_pr = []
            for ch_arr, dst in ((mid_l, out_pl), (mid_r, out_pr)):
                vec = _np.asarray(ch_arr, dtype=_np.float32)
                stft = librosa.stft(vec, n_fft=2048, hop_length=512)
                _, mask_p = librosa.decompose.hpss(_np.abs(stft), margin=2.2, mask=True)
                p_sig = librosa.istft(stft * mask_p, hop_length=512, length=n).astype(_np.float64)
                dst.extend(p_sig.tolist())
            harm_l = [mid_l[i] - out_pl[i] for i in range(n)]
            harm_r = [mid_r[i] - out_pr[i] for i in range(n)]
            return out_pl, out_pr, harm_l, harm_r
    except Exception:
        pass
    # Pure-stdlib transient/percussive vs sustained/harmonic exact additive fallback
    # Fast vs slow RMS envelope ratio isolates sharp percussive transients while harm = mid - perc!
    a_fast = math.exp(-1.0 / max(1.0, 0.004 * sr))
    a_slow = math.exp(-1.0 / max(1.0, 0.060 * sr))
    ef = es = 0.0
    perc_l = [0.0] * n
    perc_r = [0.0] * n
    harm_l = [0.0] * n
    harm_r = [0.0] * n
    for i in range(n):
        if i % 65536 == 0:
            _check_split_deadline(deadline)
        e = 0.5 * (mid_l[i] * mid_l[i] + mid_r[i] * mid_r[i])
        ef = a_fast * ef + (1.0 - a_fast) * e
        es = a_slow * es + (1.0 - a_slow) * e
        ratio = ef / (ef + es + 1e-12)
        p_w = max(0.0, min(1.0, (ratio - 0.38) * 2.2))
        pl = mid_l[i] * p_w
        pr = mid_r[i] * p_w
        perc_l[i] = pl
        perc_r[i] = pr
        harm_l[i] = mid_l[i] - pl
        harm_r[i] = mid_r[i] - pr
    return perc_l, perc_r, harm_l, harm_r


def split_audio_to_stems(
    con: sqlite3.Connection,
    project: dict[str, Any],
    args: dict[str, Any],
    app_dir: Path,
    *,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Exact additive 3-stem separation (Sub/Kick + Drums/Perc + Harmonic/Synth) placed onto DAW tracks."""
    pid = str(project["id"])
    proj_bpm = int(project["bpm"])
    bpm = args.get("bpm", proj_bpm)
    if isinstance(bpm, bool) or not isinstance(bpm, int) or not (20 <= bpm <= 320):
        raise SamplePrepError("sample.bad_field", "bpm must be an integer 20..320")

    source_aref_id = str(args.get("audio_ref_id") or "").strip() or None
    source_rel = str(args.get("relative_path") or "").strip() or None
    if bool(source_aref_id) == bool(source_rel):
        raise SamplePrepError("sample.bad_field", "Provide exactly one of audio_ref_id or relative_path")

    src_name = "Audio"
    if source_aref_id:
        row = con.execute(
            "SELECT record_json FROM daw_records WHERE project_id=? AND section='audio_refs' AND id=?",
            (pid, source_aref_id),
        ).fetchone()
        if row is None:
            raise SamplePrepError("sample.not_found", f"audio_ref {source_aref_id!r} not found")
        aref = json.loads(row[0])
        source_rel = str(aref.get("relative_path") or "").strip()
        src_name = str(aref.get("name") or source_aref_id)[:40]
    src_path = _checked_data_file(app_dir, source_rel or "")
    if not source_aref_id:
        src_name = src_path.stem[:40]

    start_tick = args.get("start_tick", 0)
    if isinstance(start_tick, bool) or not isinstance(start_tick, int) or not (0 <= start_tick <= 48_000_000):
        raise SamplePrepError("sample.bad_field", "start_tick must be a non-negative integer")
    mute_id = args.get("mute_source_clip_id")
    if mute_id is not None and (not isinstance(mute_id, str) or not mute_id.strip()):
        raise SamplePrepError("sample.bad_field", "mute_source_clip_id must be a clip ID")
    place_on_tracks = args.get("place_on_tracks", True)
    if not isinstance(place_on_tracks, bool):
        raise SamplePrepError("sample.bad_field", "place_on_tracks must be boolean")

    _check_split_deadline(deadline)
    left, right, sr = read_wav_stereo_float(src_path)
    _check_split_deadline(deadline)
    sub_l = _zero_phase_lowpass_145(left, sr)
    _check_split_deadline(deadline)
    sub_r = _zero_phase_lowpass_145(right, sr)
    _check_split_deadline(deadline)
    mid_l = [left[i] - sub_l[i] for i in range(len(left))]
    mid_r = [right[i] - sub_r[i] for i in range(len(right))]
    del left, right
    _check_split_deadline(deadline)
    perc_l, perc_r, harm_l, harm_r = _split_midhi_perc_harm(mid_l, mid_r, sr, deadline=deadline)
    del mid_l, mid_r

    proj_key = hashlib.sha256(pid.encode("utf-8")).hexdigest()[:16]
    stems_dir = app_dir / "data" / "outputs" / "stems" / proj_key
    _check_output(app_dir, stems_dir)

    stem_specs = [
        ("sub_kick", "Sub & Kick (<=145Hz)", "kick", "#f43f5e", sub_l, sub_r),
        ("drums_perc", "Drums & Perc", "perc", "#f59e0b", perc_l, perc_r),
        ("harmonic_synth", "Harmonic & Synth", "synth", "#22d3ee", harm_l, harm_r),
    ]

    staged_files: list[tuple[Path, Path, dict[str, Any], str, str, str]] = []
    try:
        for slug_k, label, role, color, sl, srr in stem_specs:
            safe_base = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{src_name}_{slug_k}").strip("._-") or slug_k
            _check_split_deadline(deadline)
            staged = stems_dir / f".stage-{safe_base}-{uuid.uuid4().hex}.wav"
            _check_output(app_dir, staged)
            info = write_wav_stereo_pcm24(staged, sl, srr, sr)
            final_p = stems_dir / f"{safe_base}-{info['sha256'][:12]}.wav"
            rel_out = final_p.relative_to(app_dir).as_posix()
            actual_bars = round((info["frames"] / float(sr)) / (4.0 * 60.0 / bpm), 4)
            peaks = compute_waveform_peaks(sl, srr, num_bins=128)
            aref_id = f"aref-stem-{uuid.uuid4().hex[:10]}"
            aref_rec = {
                "id": aref_id,
                "name": f"{src_name} · {label}",
                "role": role,
                "bpm": bpm,
                "bars": actual_bars,
                "relative_path": rel_out,
                "sha256": info["sha256"],
                "bytes": info["bytes"],
                "sample_rate": info["sample_rate"],
                "channels": info["channels"],
                "sample_width": info["sample_width"],
                "duration_s": info["duration_s"],
                "peaks": peaks,
                "dsp_applied": [f"stem_split:{slug_k}"],
            }
            if source_aref_id:
                aref_rec["source_audio_ref_id"] = source_aref_id
            staged_files.append((staged, final_p, aref_rec, slug_k, label, color))

        _check_split_deadline(deadline)
        out_stems: list[dict[str, Any]] = []
        with db.tx(con) as rollback:
            row = con.execute("SELECT revision FROM daw_projects WHERE id=?", (pid,)).fetchone()
            if row is None:
                raise SamplePrepError("sample.not_found", f"Project {pid!r} not found")
            new_rev = int(row[0]) + 1
            now = time.time_ns()
            tr_count = con.execute(
                "SELECT COUNT(*) FROM daw_records WHERE project_id=? AND section='tracks'", (pid,)
            ).fetchone()[0]

            placement = {}
            if mute_id is not None:
                source = con.execute(
                    "SELECT record_json FROM daw_records WHERE project_id=? AND section='clips' AND id=?",
                    (pid, mute_id),
                ).fetchone()
                if source is None:
                    raise SamplePrepError("sample.source_mismatch", "Source clip no longer exists")
                clip = json.loads(source[0])
                if source_aref_id and clip.get("audio_ref_id") != source_aref_id:
                    raise SamplePrepError("sample.source_mismatch", "Source clip changed during separation")
                if "start_tick" not in args:
                    start_tick = clip.get("start_tick", 0)
                placement = {key: clip[key] for key in (
                    "length_ticks", "offset_ticks", "loop_enabled", "loop_length_ticks",
                    "reverse", "gain_db", "fade_in_ticks", "fade_out_ticks",
                    "fade_in_curve", "fade_out_curve",
                ) if key in clip}
                clip["muted"] = True
                con.execute(
                    "UPDATE daw_records SET record_json=? WHERE project_id=? AND section='clips' AND id=?",
                    (json.dumps(clip, separators=(",", ":")), pid, mute_id),
                )

            for idx_s, (staged, final_p, aref_rec, slug_k, label, color) in enumerate(staged_files):
                _check_split_deadline(deadline)
                con.execute(
                    "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                    (pid, "audio_refs", aref_rec["id"], json.dumps(aref_rec, separators=(",", ":"))),
                )
                track_id = None
                clip_id = None
                if place_on_tracks:
                    track_id = f"t-stem-{slug_k}"
                    has_tr = con.execute(
                        "SELECT 1 FROM daw_records WHERE project_id=? AND section='tracks' AND id=?",
                        (pid, track_id),
                    ).fetchone()
                    if not has_tr:
                        tr_rec = {
                            "id": track_id,
                            "name": label,
                            "kind": "audio",
                            "voice": "drums" if slug_k != "harmonic_synth" else "synth",
                            "role": aref_rec["role"],
                            "color": color,
                            "order": int(tr_count) + idx_s,
                            "gain": 1.0,
                            "pan": 0.0,
                            "mute": False,
                            "solo": False,
                        }
                        con.execute(
                            "INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                            (pid, "tracks", track_id, json.dumps(tr_rec, separators=(",", ":"))),
                        )
                    clip_id = f"clip-stem-{uuid.uuid4().hex[:10]}"
                    clip_len = max(120, int(round(aref_rec["bars"] * 4 * PPQ)))
                    clip_rec = {
                        "id": clip_id,
                        "track_id": track_id,
                        "kind": "audio",
                        "name": aref_rec["name"],
                        "audio_ref_id": aref_rec["id"],
                        "start_tick": start_tick,
                        "length_ticks": clip_len,
                        "loop_enabled": False,
                        "gain_db": 0.0,
                        "fade_in_ticks": 0,
                        "fade_out_ticks": 0,
                        **placement,
                    }
                    con.execute(
                        "INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                        (pid, "clips", clip_id, json.dumps(clip_rec, separators=(",", ":"))),
                    )
                _publish_output(app_dir, staged, final_p, rollback)
                out_stems.append({
                    "stem": slug_k,
                    "audio_ref_id": aref_rec["id"],
                    "relative_path": aref_rec["relative_path"],
                    "sha256": aref_rec["sha256"],
                    "duration_s": aref_rec["duration_s"],
                    "bars": aref_rec["bars"],
                    **({"track_id": track_id, "clip_id": clip_id} if place_on_tracks else {}),
                })

            con.execute(
                "UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?",
                (new_rev, now, pid),
            )
            db.bump(con, "stem_split", now)
            _check_split_deadline(deadline)
    except BaseException:
        for staged, *_ in staged_files:
            _remove_output(app_dir, staged)
        raise

    return {
        "project_id": pid,
        "revision": new_rev,
        "source_name": src_name,
        "stems": out_stems,
    }
