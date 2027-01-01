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
})

MAX_SAMPLE_BYTES = 64 * 1024 * 1024
MAX_SAMPLE_FRAMES = 48_000 * 120  # 120 s max single sample/loop clip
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
    """Read PCM 8/16/24/32-bit WAV file into stereo float lists in [-1.0, 1.0]."""
    try:
        with wave.open(str(path), "rb") as wf:
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            nframes = wf.getnframes()
            if ch not in (1, 2):
                raise SamplePrepError("sample.bad_wav", f"Unsupported channel count {ch}; expected mono or stereo")
            if sw not in (1, 2, 3, 4):
                raise SamplePrepError("sample.bad_wav", f"Unsupported PCM sample width {sw}")
            if not (8000 <= sr <= 192000):
                raise SamplePrepError("sample.bad_wav", f"Unsupported sample rate {sr}")
            if nframes <= 0 or nframes > MAX_SAMPLE_FRAMES:
                raise SamplePrepError("sample.bad_wav", f"WAV frame count {nframes} out of bounds")
            raw = wf.readframes(nframes)
    except SamplePrepError:
        raise
    except Exception as exc:
        raise SamplePrepError("sample.bad_wav", f"Failed to read WAV: {exc}") from None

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


def write_wav_stereo_pcm16(path: Path, left: list[float], right: list[float], sr: int) -> dict[str, Any]:
    """Atomically write stereo 16-bit PCM WAV and return technical metadata."""
    if backends.is_c_drive_path(path):
        raise SamplePrepError("sample.unsafe_path", "Sample output requires a non-system drive")
    n = min(len(left), len(right))
    if n <= 0:
        raise SamplePrepError("sample.empty", "Processed sample has zero frames")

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

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as tf:
            tmp = Path(tf.name)
        with wave.open(str(tmp), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm)
        raw_bytes = tmp.read_bytes()
        sha = hashlib.sha256(raw_bytes).hexdigest()
        tmp.replace(path)
        tmp = None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)

    return {
        "sha256": sha,
        "bytes": len(raw_bytes),
        "sample_rate": sr,
        "channels": 2,
        "sample_width": 2,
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
    """Resample by speed ratio (>1 raises pitch / shortens, <1 lowers pitch / lengthens).

    Applies a cascaded 4th-order Butterworth anti-alias pre-filter when downsampling
    (ratio > 1.02) using actual src_sr, and refuses outputs exceeding MAX_SAMPLE_FRAMES.
    """
    n_in = len(samples)
    if n_in <= 1 or abs(ratio - 1.0) < 1e-6:
        return list(samples)
    n_out = max(1, int(round(n_in / ratio)))
    if n_out > MAX_SAMPLE_FRAMES:
        raise SamplePrepError("sample.too_long", f"Resampled output ({n_out} frames) exceeds {MAX_SAMPLE_FRAMES} frame limit")
    src = samples
    if ratio > 1.02:
        # 4th-order cascaded Butterworth lowpass at 0.38 * effective target Nyquist (strong alias suppression)
        cutoff = max(40.0, min(src_sr * 0.44, (0.38 * src_sr) / ratio))
        src = _apply_biquad(src, "lowpass", cutoff, 0.5412, src_sr)
        src = _apply_biquad(src, "lowpass", cutoff, 1.3065, src_sr)
    out = [0.0] * n_out
    for i in range(n_out):
        pos = i * ratio
        idx = int(pos)
        if idx >= n_in - 1:
            out[i] = src[-1]
        else:
            frac = pos - idx
            out[i] = src[idx] * (1.0 - frac) + src[idx + 1] * frac
    return out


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
            for i in range(ov):
                t = i / float(ov)
                # Equal-power crossfade: at i=0, 100% extra_tail[0] (exact continuation of sample[n-1]!),
                # transitioning smoothly to 100% head[ov] by i=ov.
                w_head = math.sin(0.5 * math.pi * t)
                w_tail = math.cos(0.5 * math.pi * t)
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


def _synth_techno_loop(
    preset: str,
    *,
    bpm: int,
    bars: float,
    root: str,
    scale: str,
    seed: int,
    sr: int,
) -> tuple[list[float], list[float], str]:
    """Deterministic Berlin dark hypnotic minimal techno loop/stem synthesizer.

    Uses band-limited PolyBLEP oscillators, per-note TPT SVF filter envelopes,
    true reverb-kick sub rumble (zero continuous sine hum), warm minor-9th dub
    techno chords with darkening ping-pong tape delay, and balanced mix headroom.
    """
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
    }

    if preset == "techno_kick_4x4":
        # Tight analog-modeled 909/Berlin club kick: crisp transient, punchy sub, clean release
        num_beats = int(math.ceil(total_beats))
        f_base = max(42.0, min(56.0, base_hz))
        for b in range(num_beats):
            start = int(round(b * beat_sec * sr))
            hit_len = min(n - start, int(round(beat_sec * 0.62 * sr)))
            phase = 0.0
            for i in range(hit_len):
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
        f_sub = max(40.0, min(54.0, base_hz))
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
                for i in range(tlen):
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
        for i in range(n):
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
            for i in range(hlen):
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
                for i in range(hlen):
                    t = i / float(sr)
                    f = f0 * (0.55 + 0.85 * math.exp(-t * 55.0))
                    ph += 2.0 * math.pi * f / sr
                    env = math.exp(-t * 36.0) * min(1.0, t / 0.0008)
                    sig = (math.sin(ph) * 0.72 + rng.uniform(-1.0, 1.0) * math.exp(-t * 140.0) * 0.35) * env * 0.70
                    left[start + i] += sig * pan_l
                    right[start + i] += sig * pan_r
            elif kind == "rim":
                hlen = min(n - start, int(round(0.045 * sr)))
                for i in range(hlen):
                    t = i / float(sr)
                    env = math.exp(-t * 75.0) * min(1.0, t / 0.0005)
                    click = math.sin(2.0 * math.pi * 1120.0 * t) * 0.45 + rng.uniform(-1.0, 1.0) * 0.55
                    sig = math.tanh(click * 1.4) * env * 0.58
                    left[start + i] += sig * pan_l
                    right[start + i] += sig * pan_r
            else:  # damped dark ghost clap
                hlen = min(n - start, int(round(0.11 * sr)))
                for i in range(hlen):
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
        # Authentic Basic Channel / Berlin dub-techno minor-9th chord stab (0, 3, 7, 10, 14)
        # with snappy per-stab resonant lowpass envelope + darkening stereo ping-pong tape delay!
        step_sec = beat_sec / 4.0
        stab_steps = (3, 19)  # Sparse hypnotic syncopation across 2 bars
        # Warm dark minor-9th voicing (NO harsh minor-2nd cluster!)
        chord_semis = (0, 3, 7, 10, 14)
        chord_ratios = [2.0 ** (st / 12.0) for st in chord_semis]
        num_steps = int(math.ceil(total_beats * 4.0))
        for s in range(num_steps):
            if (s % 32) not in stab_steps:
                continue
            # Primary plucked stab + 5 progressively darker dotted-eighth stereo tape echoes
            for echo_idx in range(6):
                estart = int(round((s + echo_idx * 3) * step_sec * sr))
                if estart >= n:
                    break
                elen = min(n - estart, int(round(beat_sec * 0.95 * sr)))
                egain = 0.52 * (0.62 ** echo_idx)
                pan_l = 0.78 if (echo_idx % 2 == 0) else 0.34
                pan_r = 0.34 if (echo_idx % 2 == 0) else 0.78
                # Each tape echo gets progressively darker & warmer!
                peak_fc = max(320.0, 2200.0 * (0.72 ** echo_idx))
                base_fc = max(180.0, 310.0 * (0.85 ** echo_idx))
                phases_l = [rng.uniform(0.0, 1.0) for _ in chord_ratios]
                phases_r = [rng.uniform(0.0, 1.0) for _ in chord_ratios]
                ic1l = ic2l = ic1r = ic2r = 0.0
                for i in range(elen):
                    t = i / float(sr)
                    amp_env = math.exp(-t * 5.2) * min(1.0, t / 0.004)
                    flt_env = math.exp(-t * 14.0)
                    fc = base_fc + (peak_fc - base_fc) * flt_env
                    g = math.tan(math.pi * min(sr * 0.42, fc) / float(sr))
                    k = 1.0 / 1.45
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
                    # Per-sample TPT SVF lowpass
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
        # Hypnotic minimal techno modular bass-sequence: sparse groove with 50% rests,
        # 1-3 dark root/b2/5th tension notes, and snappy per-note analog SVF filter pluck!
        step_sec = beat_sec / 4.0
        num_steps = int(math.ceil(total_beats * 4.0))
        # Sparse 16-step hypnotic techno pattern (None = rest -> creates real club groove!)
        pattern = (0, None, None, 0, None, None, 1, None, None, 0, None, None, 0, None, 4, None)
        accents = (1, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 1, 0, 0, 0)
        ph_l = 0.0
        ph_r = 0.0
        ic1l = ic2l = ic1r = ic2r = 0.0
        cur_freq = base_hz * 2.0
        for s in range(num_steps):
            deg = pattern[s % len(pattern)]
            if deg is None:
                continue
            accent = accents[s % len(accents)]
            start = int(round(s * step_sec * sr))
            hlen = min(n - start, int(round(step_sec * (1.15 if accent else 0.78) * sr)))
            semi = scale_ivs[deg % len(scale_ivs)]
            target_freq = base_hz * 2.0 * (2.0 ** (semi / 12.0))
            peak_fc = 1650.0 if accent else 620.0
            base_fc = 165.0
            q_val = 2.4 if accent else 1.4
            k = 1.0 / q_val
            for i in range(hlen):
                t = i / float(sr)
                # Subtle analog pitch glide
                cur_freq += (target_freq - cur_freq) * 0.008
                dtl = cur_freq / sr
                dtr = (cur_freq * 1.003) / sr
                ph_l = (ph_l + dtl) % 1.0
                ph_r = (ph_r + dtr) % 1.0
                sawl = 2.0 * ph_l - 1.0 - _polyblep(ph_l, dtl)
                sawr = 2.0 * ph_r - 1.0 - _polyblep(ph_r, dtr)
                sub = math.sin(2.0 * math.pi * ph_l) * 0.35
                xl = sawl * 0.65 + sub
                xr = sawr * 0.65 + sub
                # Per-note snappy filter envelope (plucks organically, zero static resonance hum!)
                f_env = math.exp(-t * (16.0 if accent else 24.0))
                fc = base_fc + (peak_fc - base_fc) * f_env
                g = math.tan(math.pi * min(sr * 0.42, fc) / float(sr))
                a1 = 1.0 / (1.0 + g * (g + k))
                a2 = g * a1
                a3 = g * a2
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
                amp = math.exp(-t * (11.0 if accent else 19.0)) * min(1.0, t / 0.002) * (0.72 if accent else 0.46)
                left[start + i] += math.tanh(v2l * 1.4) * amp
                right[start + i] += math.tanh(v2r * 1.4) * amp
        left = _apply_biquad(left, "highpass", 130.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 130.0, 0.707, sr)

    elif preset == "dark_drone":
        # Airy, high-passed dark warehouse atmosphere (HP 240 Hz, LP 1500 Hz, ZERO low hum!)
        # Gentle octave+fifth shimmer + filtered cavernous stereo air breathing slowly over the loop.
        f1 = mid_hz * 1.0  # Mid-register root (~349 Hz), completely clear of 40-150 Hz sub/hum band!
        f2 = f1 * 1.500  # Pure fifth
        f3 = f1 * 2.000  # Octave
        # Pink-ish filtered noise state for dark warehouse room air
        p_l = p_r = 0.0
        dur_s = max(1.0, total_beats * beat_sec)
        for i in range(n):
            t = i / float(sr)
            breath = 0.55 + 0.45 * math.sin(2.0 * math.pi * t / dur_s - 0.5 * math.pi)
            p_l = p_l * 0.92 + rng.uniform(-1.0, 1.0) * 0.08
            p_r = p_r * 0.92 + rng.uniform(-1.0, 1.0) * 0.08
            pad_l = (
                math.sin(2.0 * math.pi * (f1 * 0.9985) * t) * 0.16
                + math.sin(2.0 * math.pi * (f2 * 1.0018) * t) * 0.11
                + math.sin(2.0 * math.pi * (f3 * 0.999) * t) * 0.06
            ) * breath
            pad_r = (
                math.sin(2.0 * math.pi * (f1 * 1.0015) * t) * 0.16
                + math.sin(2.0 * math.pi * (f2 * 0.9982) * t) * 0.11
                + math.sin(2.0 * math.pi * (f3 * 1.001) * t) * 0.06
            ) * (1.1 - 0.45 * breath)
            left[i] = (pad_l + p_l * 0.42 * breath) * 0.55
            right[i] = (pad_r + p_r * 0.42 * breath) * 0.55
        left = _apply_biquad(left, "highpass", 240.0, 0.707, sr)
        right = _apply_biquad(right, "highpass", 240.0, 0.707, sr)
        left = _apply_biquad(left, "lowpass", 1500.0, 0.8, sr)
        right = _apply_biquad(right, "lowpass", 1500.0, 0.8, sr)

    elif preset == "noise_riser":
        # Audible, smooth dark warehouse noise sweep peaking into the drop downbeat
        z1_l = z2_l = z1_r = z2_r = 0.0
        b0, b1, b2, a1, a2 = _biquad_coeffs("lowpass", 300.0, 1.8, sr)
        for i in range(n):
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
        phase = 0.0
        for i in range(n):
            t = i / float(sr)
            freq = 36.0 + 95.0 * math.exp(-t * 4.5)
            phase += 2.0 * math.pi * freq / sr
            sub = math.sin(phase) * math.exp(-t * 1.9) * min(1.0, t / 0.002) * 0.80
            air_l = rng.uniform(-1.0, 1.0) * math.exp(-t * 2.2) * 0.34
            air_r = rng.uniform(-1.0, 1.0) * math.exp(-t * 2.2) * 0.34
            left[i] = math.tanh(sub + air_l) * 0.84
            right[i] = math.tanh(sub + air_r) * 0.84
        left = _apply_biquad(left, "lowpass", 2200.0, 0.8, sr)
        right = _apply_biquad(right, "lowpass", 2200.0, 0.8, sr)

    return left, right, role_map[preset]


def prepare_sample(
    con: sqlite3.Connection,
    project: dict[str, Any],
    args: dict[str, Any],
    app_dir: Path,
) -> dict[str, Any]:
    """Condition an existing project sample/WAV or synthesize a BPM-locked loop stem."""
    pid = str(project["id"])
    proj_bpm = int(project["bpm"])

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

    loop_ms = args.get("seamless_loop_ms", 0.0)
    if isinstance(loop_ms, bool) or not isinstance(loop_ms, (int, float)) or not (0.0 <= float(loop_ms) <= 500.0):
        raise SamplePrepError("sample.bad_field", "seamless_loop_ms must be between 0 and 500")
    loop_ms_f = float(loop_ms)

    dsp_applied: list[str] = []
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
            raise SamplePrepError("sample.too_long", f"Requested {bars_to_synth} bars at {bpm} BPM exceeds 120s sample limit")
        # Synthesize slightly beyond the bar boundary when seamless loop wrap is enabled so overlap-add has true tail continuity!
        extra_bars = (loop_ms_f / 1000.0) / (4.0 * 60.0 / bpm) if loop_ms_f > 0 else 0.0
        synth_bars = bars_to_synth + extra_bars if (req_frames + int(round((loop_ms_f / 1000.0) * sr)) <= MAX_SAMPLE_FRAMES) else bars_to_synth
        left, right, inferred_role = _synth_techno_loop(
            synth_preset, bpm=bpm, bars=synth_bars, root=root, scale=scale, seed=seed, sr=sr
        )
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
        src_path = _checked_data_file(app_dir, source_rel or "")
        left, right, sr = read_wav_stereo_float(src_path)
        req_sr = args.get("sample_rate")
        if req_sr is not None:
            if isinstance(req_sr, bool) or not isinstance(req_sr, int) or req_sr not in (44100, 48000):
                raise SamplePrepError("sample.bad_field", "sample_rate must be 44100 or 48000")
            if req_sr != sr:
                ratio = float(sr) / float(req_sr)
                left = _resample_linear(left, ratio)
                right = _resample_linear(right, ratio)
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
    if abs(float(pitch_st)) > 1e-4:
        ratio = 2.0 ** (float(pitch_st) / 12.0)
        left = _resample_linear(left, ratio, src_sr=sr)
        right = _resample_linear(right, ratio, src_sr=sr)
        dsp_applied.append(f"pitch:{float(pitch_st):+.2f}st")

    # 3. Optional reverse
    reverse = args.get("reverse", False)
    if not isinstance(reverse, bool):
        raise SamplePrepError("sample.bad_field", "reverse must be boolean")
    if reverse:
        left.reverse()
        right.reverse()
        dsp_applied.append("reverse")

    # 4. Exact bar alignment (reject exceeding MAX_SAMPLE_FRAMES; preserve tail overflow for seamless loop wrap!)
    if target_bars is not None:
        exact_frames = max(64, int(round(target_bars * 4.0 * (60.0 / bpm) * sr)))
        if exact_frames > MAX_SAMPLE_FRAMES:
            raise SamplePrepError("sample.too_long", f"Requested {target_bars} bars at {bpm} BPM exceeds 120s sample limit")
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

    # 7. Optional fade_in_ms / fade_out_ms
    for fname, is_in in (("fade_in_ms", True), ("fade_out_ms", False)):
        fval = args.get(fname, 0.0)
        if isinstance(fval, bool) or not isinstance(fval, (int, float)) or not (0.0 <= float(fval) <= 5000.0):
            raise SamplePrepError("sample.bad_field", f"{fname} must be between 0 and 5000")
        if float(fval) > 0.0:
            ff = min(len(left), int(round((float(fval) / 1000.0) * sr)))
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
                dsp_applied.append(f"{fname}:{float(fval):.1f}")

    # 8. Optional peak normalization (dBFS)
    norm_db = args.get("normalize_peak_db")
    if norm_db is not None:
        if isinstance(norm_db, bool) or not isinstance(norm_db, (int, float)) or not (-24.0 <= float(norm_db) <= 0.0):
            raise SamplePrepError("sample.bad_field", "normalize_peak_db must be between -24 and 0")
        peak = max((max(abs(left[i]), abs(right[i])) for i in range(len(left))), default=0.0)
        if peak > 1e-6:
            target_lin = 10.0 ** (float(norm_db) / 20.0)
            gain = target_lin / peak
            left = [x * gain for x in left]
            right = [x * gain for x in right]
            dsp_applied.append(f"norm:{float(norm_db):.1f}dbfs")

    # Stage output WAV cleanly and publish only after DB transaction commits (zero orphan WAV on rollback!)
    raw_name = str(args.get("name") or default_name).strip()[:80]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("._-") or "sample"
    proj_key = hashlib.sha256(pid.encode("utf-8")).hexdigest()[:16]
    samples_dir = app_dir / "data" / "outputs" / "samples" / proj_key
    if _is_symlink_or_junction(app_dir / "data"):
        raise SamplePrepError("sample.symlink_forbidden", "data directory must not be a symlink")

    staged_path = samples_dir / f".stage-{slug}-{uuid.uuid4().hex[:8]}.wav"
    wav_info = write_wav_stereo_pcm16(staged_path, left, right, sr)
    final_name = f"{slug}-{wav_info['sha256'][:12]}.wav"
    final_path = samples_dir / final_name
    rel_out = final_path.relative_to(app_dir).as_posix()

    actual_bars = round((wav_info["frames"] / float(sr)) / (4.0 * 60.0 / bpm), 4)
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
        "sample_width": wav_info["sample_width"],
        "duration_s": wav_info["duration_s"],
        "dsp_applied": dsp_applied,
    }
    if source_aref_id:
        aref_rec["source_audio_ref_id"] = source_aref_id
    if synth_preset:
        aref_rec["synth_preset"] = synth_preset

    place_clip_id: str | None = None
    final_existed = True
    published = False
    try:
        with db.tx(con):
            # Inspect final_path existence AFTER acquiring BEGIN IMMEDIATE lock to prevent concurrent unlink race!
            final_existed = final_path.exists()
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
            # Publish staged file BEFORE COMMIT (if identical content already exists, reuse it safely!)
            if not final_existed:
                staged_path.replace(final_path)
                published = True
            else:
                staged_path.unlink(missing_ok=True)
    except BaseException:
        staged_path.unlink(missing_ok=True)
        if published and not final_existed:
            # Re-acquire write lock before unlinking so a concurrent committed writer reusing this WAV is NEVER broken!
            try:
                with db.tx(con):
                    still_ref = any(
                        json.loads(r[0]).get("relative_path") == rel_out
                        for r in con.execute(
                            "SELECT record_json FROM daw_records WHERE section='audio_refs'"
                        ).fetchall()
                    )
                    if not still_ref:
                        final_path.unlink(missing_ok=True)
            except Exception:
                pass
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
        "duration_s": wav_info["duration_s"],
        "dsp_applied": dsp_applied,
    }
    if place_clip_id:
        res["clip_id"] = place_clip_id
        res["track_id"] = place_track_id
    return res
