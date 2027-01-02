"""Streaming chunked offline arrangement renderer for Rocko DAW.

Mixes loop-tiled audio clips + MIDI clips (respecting clip start_tick, mute,
and MIDI loops) + per-clip HP/LP filters & reverse + time-varying per-track
automation (modulation-safe Cytomic TPT SVF lowpass/highpass, beat-locked
sidechain ducking, stereo tempo-synced dub delay with full tail drain, 4-comb
warehouse reverb with full tail drain, gain, constant-power pan) and ordered inserts to
disk in fixed 4-second stereo chunks.

Key guarantees:
- Supports 1 second up to 4 hours (14,400 s) with bounded streaming chunk
  memory plus window-scoped float32 sample cache.
- Supports both single-shot synchronous rendering AND durable resumable
  multi-step rendering (`max_wall_seconds`, `job_id`, `cancel`) with exact
  DSP state persistence across steps so multi-hour renders never time out.
- Audition windows (`start_seconds > 0`) run a 3.0 s silent-output DSP pre-roll
  on timeline-aligned subblocks so filter/delay/reverb continuity matches full
  continuous exports.
- Zero required external packages (pure Python stdlib passes CI); accelerates
  50–100x automatically when NumPy / SciPy and FFmpeg are present.
- MIDI tracks play through FluidSynth when it is installed and through
  band-limited oscillators otherwise, or through the instrument that they name.
- Every other track ends in the Master Bus (t-master) and its inserts. The master
  ends in a lookahead true-peak limiter, and 16-bit PCM is dithered.
- Inserts that look ahead are compensated. Each track is read early enough to
  reach the mix, its buses and its sidechain receivers on time.
"""
from __future__ import annotations

from array import array
import bisect
from collections import deque
from contextlib import contextmanager, nullcontext
from fractions import Fraction
from functools import lru_cache, partial
from graphlib import CycleError, TopologicalSorter
import hashlib
from itertools import accumulate
import json
import math
from pathlib import Path
import random
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave
from typing import Any

import audio_meter
import automation as auto_mod
import backends
import fx_dsp
import kernel
import master
import midi_io
import midi_render
import midi_tools
import sample_prep as sp

try:
    import timemap
except ImportError:  # pragma: no cover
    timemap = None

try:
    import elastic
except ImportError:  # pragma: no cover
    elastic = None

try:
    import numpy as _np  # type: ignore
except ImportError:  # pragma: no cover
    _np = None

try:
    from scipy.signal import lfilter as _scipy_lfilter  # type: ignore
except ImportError:  # pragma: no cover
    _scipy_lfilter = None

PPQ = 480
MAX_ARRANGEMENT_SECONDS = 14_400.0  # 4 hours
CHUNK_SECONDS = 4.0
SUBBLOCK_FRAMES = 256  # ~5.8 ms smooth automation update interval
PREROLL_SECONDS = 3.0  # Covers resonant SVF + dotted-eighth delay + warehouse reverb
MAX_RIFF_WAV_BYTES = 4_000_000_000  # Stay safely under 4 GiB RIFF WAV limit
MAX_SAMPLE_CACHE_BYTES = 32 * 1024 * 1024  # LRU budget across all stems and variants
_WINDOW_FRAMES = 65536
VALID_FORMATS = frozenset({"wav", "flac"})
_FFMPEG_STDERR_MAX = 8192
_DELAY_B_NP = _np.array([0.35], dtype=_np.float64) if _np is not None else None
_DELAY_A_NP = _np.array([1.0, -0.65], dtype=_np.float64) if _np is not None else None
_REV_B_NP = _np.array([0.55], dtype=_np.float64) if _np is not None else None
_REV_A_NP = _np.array([1.0, -0.45], dtype=_np.float64) if _np is not None else None


class ArrangementRenderError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _backend_accel_label() -> str:
    if _np is not None and _scipy_lfilter is not None:
        return "numpy+scipy"
    if _np is not None:
        return "numpy"
    return "stdlib"


class _Clock:
    """Map ticks to frames. One constant tempo keeps the original arithmetic, bit for bit."""

    def __init__(self, project: dict, sr: int) -> None:
        self.sr = sr
        self.bpm = int(project["bpm"])
        self.timeline = None
        self.tempo = None
        if timemap is not None:
            try:
                tempo = timemap.TimeMap.from_project(project)
            except ValueError as exc:
                raise ArrangementRenderError("render.bad_field", f"Invalid tempo or meter map: {exc}") from exc
            self.timeline = tempo
            bpms = {event["bpm"] for event in tempo.tempo_events()}
            self.bpm = tempo.bpm_at_tick(0)
            if len(bpms) > 1:
                self.tempo = tempo
        self.ticks_per_sec = (self.bpm / 60.0) * PPQ
        self.frames_per_tick = sr / self.ticks_per_sec

    def seconds(self, tick: float) -> float:
        return self.tempo.tick_to_seconds(tick) if self.tempo else tick / self.ticks_per_sec

    def frame(self, tick: float) -> int:
        return int(round(self.seconds(tick) * self.sr))

    def note_frame(self, tick: float) -> int:
        return self.frame(tick) if self.tempo else round(tick * self.frames_per_tick)

    def span(self, start_tick: float, ticks: float) -> float:
        """Frames from start_tick to start_tick + ticks, unrounded."""
        if self.tempo:
            return (self.seconds(start_tick + ticks) - self.seconds(start_tick)) * self.sr
        return (ticks / self.ticks_per_sec) * self.sr

    def frames(self, start_tick: float, ticks: float) -> int:
        """Whole frames from start_tick to start_tick + ticks."""
        if self.tempo:
            return self.frame(start_tick + ticks) - self.frame(start_tick)
        return int(round(self.span(start_tick, ticks)))

    def tick(self, frame: float) -> float:
        seconds = frame / float(self.sr)
        return self.tempo.seconds_to_tick(seconds) if self.tempo else seconds * self.ticks_per_sec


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


def _prepare_renders_dir(app_dir: Path) -> Path:
    app_root = app_dir.resolve()
    if backends.is_c_drive_path(app_root):
        raise ArrangementRenderError("render.unsafe_path", "Render outputs require a non-system drive")
    data_dir = app_dir / "data"
    if _is_symlink_or_junction(data_dir):
        raise ArrangementRenderError("render.symlink_forbidden", "data directory must not be a symlink")
    renders = data_dir / "renders"
    if _is_symlink_or_junction(renders):
        raise ArrangementRenderError("render.symlink_forbidden", "renders directory must not be a symlink")
    renders.mkdir(parents=True, exist_ok=True)
    if _is_symlink_or_junction(renders):
        raise ArrangementRenderError("render.symlink_forbidden", "renders directory must not be a symlink")
    try:
        renders.resolve().relative_to(app_root)
    except ValueError:
        raise ArrangementRenderError("render.unsafe_path", "renders directory escapes app directory") from None
    if backends.is_c_drive_path(renders):
        raise ArrangementRenderError("render.unsafe_path", "Render outputs require a non-system drive")
    return renders


def _prepare_jobs_dir(renders_dir: Path) -> Path:
    jobs = renders_dir / ".jobs"
    if _is_symlink_or_junction(jobs):
        raise ArrangementRenderError("render.symlink_forbidden", "render jobs directory must not be a symlink")
    jobs.mkdir(parents=True, exist_ok=True)
    return jobs


def _ring_read(buf: Any, pos: int, n: int) -> Any:
    """Read n contiguous samples from a circular numpy float64 buffer."""
    blen = len(buf)
    end = pos + n
    if end <= blen:
        return buf[pos:end].copy()
    first = blen - pos
    return _np.concatenate((buf[pos:], buf[: n - first]))


def _ring_write(buf: Any, pos: int, values: Any) -> int:
    """Write n contiguous samples into a circular numpy float64 buffer and return next pos."""
    blen = len(buf)
    n = len(values)
    end = pos + n
    if end <= blen:
        buf[pos:end] = values
        return 0 if end == blen else end
    first = blen - pos
    buf[pos:] = values[:first]
    rem = n - first
    buf[:rem] = values[first:]
    return rem


class _StereoTptSvf:
    """Modulation-safe Cytomic TPT State-Variable Filter (unconditionally passive).

    Energy-preserving capacitor states (ic1, ic2) guarantee bounded stability even
    under instantaneous stepped cutoff jumps and maximum Q=18 resonance.
    Supports exact SciPy lfilter block acceleration preserving TPT state identically.
    """

    def __init__(self, kind: str) -> None:
        self.kind = kind  # "lowpass" or "highpass"
        self.ic1_l = 0.0
        self.ic2_l = 0.0
        self.ic1_r = 0.0
        self.ic2_r = 0.0
        self.cur_fc = 0.0
        self.cur_q = 0.707
        self.initialized = False

    def has_energy(self) -> bool:
        return (
            abs(self.ic1_l) + abs(self.ic2_l) + abs(self.ic1_r) + abs(self.ic2_r)
        ) > 1e-6

    def _guard_state(self) -> None:
        for attr in ("ic1_l", "ic2_l", "ic1_r", "ic2_r"):
            val = getattr(self, attr)
            if not math.isfinite(val) or abs(val) > 1e4:
                self.ic1_l = self.ic2_l = self.ic1_r = self.ic2_r = 0.0
                return

    def serialize(self) -> list[float]:
        return [
            self.ic1_l,
            self.ic2_l,
            self.ic1_r,
            self.ic2_r,
            self.cur_fc,
            self.cur_q,
            1.0 if self.initialized else 0.0,
        ]

    def restore(self, data: list[float]) -> None:
        if len(data) >= 7:
            self.ic1_l = float(data[0])
            self.ic2_l = float(data[1])
            self.ic1_r = float(data[2])
            self.ic2_r = float(data[3])
            self.cur_fc = float(data[4])
            self.cur_q = float(data[5])
            self.initialized = bool(data[6] > 0.5)
            self._guard_state()

    def _smoothed_params(self, target_fc: float, target_q: float, sr: int) -> tuple[float, float]:
        fc_t = max(15.0, min(sr * 0.45, float(target_fc)))
        q_t = max(0.5, min(18.0, float(target_q)))
        if not self.initialized:
            self.cur_fc = fc_t
            self.cur_q = q_t
            self.initialized = True
            return fc_t, q_t
        # Smooth cutoff in log-frequency space & Q linearly (~12 ms settle at 256-frame subblocks)
        log_cur = math.log(max(15.0, self.cur_fc))
        log_tgt = math.log(fc_t)
        self.cur_fc = math.exp(log_cur + 0.50 * (log_tgt - log_cur))
        self.cur_q = self.cur_q + 0.50 * (q_t - self.cur_q)
        return self.cur_fc, self.cur_q

    def process_subblock(
        self,
        left: Any,
        right: Any,
        start: int,
        end: int,
        cutoff_hz: float,
        q: float,
        sr: int,
    ) -> None:
        n = end - start
        if n <= 0:
            return
        fc, qv = self._smoothed_params(cutoff_hz, q, sr)
        g = math.tan(math.pi * fc / float(sr))
        k = 1.0 / qv
        denom = 1.0 + g * (g + k)
        a1 = 1.0 / denom
        a2 = g * a1
        a3 = g * a2

        # Exact SciPy block path preserving identical TPT capacitor states (ic1, ic2)
        if _np is not None and _scipy_lfilter is not None and isinstance(left, _np.ndarray):
            A11 = 2.0 * a1 - 1.0
            A12 = -2.0 * a2
            A21 = 2.0 * a2
            A22 = 1.0 - 2.0 * a3
            d1 = 2.0 * (a3 - a1)
            d2 = 1.0 - 2.0 * k * a2
            if self.kind == "lowpass":
                c1 = a2
                c2 = 1.0 - a3
                b_arr = _np.array([a3, 2.0 * a3, a3], dtype=_np.float64)
            else:
                c1 = -(k * a1 + a2)
                c2 = -a1
                b_arr = _np.array([a1, -2.0 * a1, a1], dtype=_np.float64)
            m00 = c1
            m01 = c2
            m10 = c1 * A11 + c2 * A21
            m11 = c1 * A12 + c2 * A22
            det = m00 * m11 - m01 * m10
            if abs(det) > 1e-12:
                a_arr = _np.array([1.0, d1, d2], dtype=_np.float64)
                inv_det = 1.0 / det

                # Left channel
                y0_l = m00 * self.ic1_l + m01 * self.ic2_l
                y1_l = m10 * self.ic1_l + m11 * self.ic2_l
                zi_l = _np.array([y0_l, y1_l + d1 * y0_l], dtype=_np.float64)
                out_l, zf_l = _scipy_lfilter(b_arr, a_arr, left[start:end], zi=zi_l)
                left[start:end] = out_l
                yn0_l = float(zf_l[0])
                yn1_l = float(zf_l[1]) - d1 * yn0_l
                self.ic1_l = (m11 * yn0_l - m01 * yn1_l) * inv_det
                self.ic2_l = (-m10 * yn0_l + m00 * yn1_l) * inv_det

                # Right channel
                y0_r = m00 * self.ic1_r + m01 * self.ic2_r
                y1_r = m10 * self.ic1_r + m11 * self.ic2_r
                zi_r = _np.array([y0_r, y1_r + d1 * y0_r], dtype=_np.float64)
                out_r, zf_r = _scipy_lfilter(b_arr, a_arr, right[start:end], zi=zi_r)
                right[start:end] = out_r
                yn0_r = float(zf_r[0])
                yn1_r = float(zf_r[1]) - d1 * yn0_r
                self.ic1_r = (m11 * yn0_r - m01 * yn1_r) * inv_det
                self.ic2_r = (-m10 * yn0_r + m00 * yn1_r) * inv_det

                self._guard_state()
                return

        # Exact scalar Cytomic TPT SVF loop (zero-dependency fallback)
        ic1l, ic2l = self.ic1_l, self.ic2_l
        ic1r, ic2r = self.ic1_r, self.ic2_r
        is_lp = self.kind == "lowpass"
        for i in range(start, end):
            xl = float(left[i])
            v3l = xl - ic2l
            v1l = a1 * ic1l + a2 * v3l
            v2l = ic2l + a2 * ic1l + a3 * v3l
            ic1l = 2.0 * v1l - ic1l
            ic2l = 2.0 * v2l - ic2l
            left[i] = v2l if is_lp else (xl - k * v1l - v2l)

            xr = float(right[i])
            v3r = xr - ic2r
            v1r = a1 * ic1r + a2 * v3r
            v2r = ic2r + a2 * ic1r + a3 * v3r
            ic1r = 2.0 * v1r - ic1r
            ic2r = 2.0 * v2r - ic2r
            right[i] = v2r if is_lp else (xr - k * v1r - v2r)
        self.ic1_l, self.ic2_l = ic1l, ic2l
        self.ic1_r, self.ic2_r = ic1r, ic2r
        self._guard_state()


class _StereoDubDelay:
    """Tempo-synced ping-pong stereo dub delay with guaranteed cross-chunk tail drain."""

    def __init__(self, sr: int, bpm: int, feedback: float = 0.44) -> None:
        beat_frames = int(round((60.0 / max(20, bpm)) * sr))
        self.delay_l = max(64, int(round(beat_frames * 0.75)))  # Dotted eighth
        self.delay_r = max(64, int(round(beat_frames * 0.50)))  # Eighth note
        if _np is not None:
            self.buf_l: Any = _np.zeros(self.delay_l, dtype=_np.float64)
            self.buf_r: Any = _np.zeros(self.delay_r, dtype=_np.float64)
        else:
            self.buf_l = [0.0] * self.delay_l
            self.buf_r = [0.0] * self.delay_r
        self.pos_l = 0
        self.pos_r = 0
        self.feedback = feedback
        self.lp_l = 0.0
        self.lp_r = 0.0
        # 14 feedback bounces of longest delay covers < -100 dB decay even for single impulse
        self._tail_horizon = int(max(self.delay_l, self.delay_r) * 14)
        self.drain_frames = 0

    @property
    def active(self) -> bool:
        return self.drain_frames > 0

    def process_subblock(self, left: Any, right: Any, start: int, end: int, wet: float) -> None:
        n = end - start
        send = max(0.0, min(1.0, float(wet)))
        if send <= 1e-4 and self.drain_frames <= 0:
            return
        if n <= 0:
            return

        if _np is not None and isinstance(left, _np.ndarray):
            xl = left[start:end]
            xr = right[start:end]
            in_peak = float(_np.max(_np.abs(xl)) + _np.max(_np.abs(xr)))
            if send > 1e-4 and in_peak > 1e-7:
                self.drain_frames = self._tail_horizon

            if _scipy_lfilter is not None and n <= self.delay_l and n <= self.delay_r:
                dl = _ring_read(self.buf_l, self.pos_l, n)
                dr = _ring_read(self.buf_r, self.pos_r, n)
                lpl, _ = _scipy_lfilter(_DELAY_B_NP, _DELAY_A_NP, dl, zi=_np.array([0.65 * self.lp_l], dtype=_np.float64))
                lpr, _ = _scipy_lfilter(_DELAY_B_NP, _DELAY_A_NP, dr, zi=_np.array([0.65 * self.lp_r], dtype=_np.float64))
                self.lp_l = float(lpl[-1])
                self.lp_r = float(lpr[-1])
                fb = self.feedback
                self.pos_l = _ring_write(self.buf_l, self.pos_l, xl * send + lpr * fb)
                self.pos_r = _ring_write(self.buf_r, self.pos_r, xr * send + lpl * fb)
                left[start:end] = xl + lpl
                right[start:end] = xr + lpr
                peak_tail = float(_np.max(_np.abs(lpl)) + _np.max(_np.abs(lpr)))
                if peak_tail > 1e-5:
                    self.drain_frames = max(self.drain_frames, max(self.delay_l, self.delay_r) * 2)
                else:
                    self.drain_frames = max(0, self.drain_frames - n)
                return

        # Scalar fallback (pure stdlib or delay_len < subblock)
        bl, br = self.buf_l, self.buf_r
        nl, nr = self.delay_l, self.delay_r
        pl, pr = self.pos_l, self.pos_r
        fb = self.feedback
        lpl, lpr = self.lp_l, self.lp_r
        in_peak = 0.0
        peak_tail = 0.0
        for i in range(start, end):
            xl_v = float(left[i])
            xr_v = float(right[i])
            ia = abs(xl_v) + abs(xr_v)
            if ia > in_peak:
                in_peak = ia
            dl_v = float(bl[pl])
            dr_v = float(br[pr])
            lpl = lpl * 0.65 + dl_v * 0.35
            lpr = lpr * 0.65 + dr_v * 0.35
            bl[pl] = xl_v * send + lpr * fb
            br[pr] = xr_v * send + lpl * fb
            pl = (pl + 1) % nl
            pr = (pr + 1) % nr
            left[i] = xl_v + lpl
            right[i] = xr_v + lpr
            ta = abs(lpl) + abs(lpr)
            if ta > peak_tail:
                peak_tail = ta
        self.pos_l, self.pos_r = pl, pr
        self.lp_l, self.lp_r = lpl, lpr
        if send > 1e-4 and in_peak > 1e-7:
            self.drain_frames = self._tail_horizon
        elif peak_tail > 1e-5:
            self.drain_frames = max(self.drain_frames - n, max(nl, nr) * 2)
        else:
            self.drain_frames = max(0, self.drain_frames - n)


class _WarehouseReverb:
    """Compact 4-comb Schroeder stereo reverb with guaranteed cross-chunk tail drain."""

    def __init__(self, sr: int) -> None:
        scale = sr / 44100.0
        lens_l = (max(32, int(1559 * scale)), max(32, int(1877 * scale)), max(32, int(2143 * scale)), max(32, int(2477 * scale)))
        lens_r = (max(32, int(1607 * scale)), max(32, int(1913 * scale)), max(32, int(2179 * scale)), max(32, int(2521 * scale)))
        if _np is not None:
            self.combs_l: list[Any] = [_np.zeros(n, dtype=_np.float64) for n in lens_l]
            self.combs_r: list[Any] = [_np.zeros(n, dtype=_np.float64) for n in lens_r]
        else:
            self.combs_l = [[0.0] * n for n in lens_l]
            self.combs_r = [[0.0] * n for n in lens_r]
        self.pos_l = [0, 0, 0, 0]
        self.pos_r = [0, 0, 0, 0]
        self.gains = (0.76, 0.74, 0.72, 0.70)
        self.damp_l = [0.0, 0.0, 0.0, 0.0]
        self.damp_r = [0.0, 0.0, 0.0, 0.0]
        # 44 comb cycles at g=0.76 reaches < -100 dB (~2.5 s tail)
        self._tail_horizon = int(max(lens_r) * 44)
        self.drain_frames = 0

    @property
    def active(self) -> bool:
        return self.drain_frames > 0

    def process_subblock(self, left: Any, right: Any, start: int, end: int, wet: float) -> None:
        n = end - start
        send = max(0.0, min(1.0, float(wet)))
        if send <= 1e-4 and self.drain_frames <= 0:
            return
        if n <= 0:
            return
        dry = 1.0 - 0.30 * send
        gs = self.gains

        if _np is not None and isinstance(left, _np.ndarray):
            xl = left[start:end]
            xr = right[start:end]
            in_peak = float(_np.max(_np.abs(xl)) + _np.max(_np.abs(xr)))
            if send > 1e-4 and in_peak > 1e-7:
                self.drain_frames = self._tail_horizon

            if _scipy_lfilter is not None and n <= len(self.combs_l[0]):
                acc_l = _np.zeros(n, dtype=_np.float64)
                acc_r = _np.zeros(n, dtype=_np.float64)
                xl_send = xl * (0.28 * send)
                xr_send = xr * (0.28 * send)
                for k in range(4):
                    out_l = _ring_read(self.combs_l[k], self.pos_l[k], n)
                    dl_arr, _ = _scipy_lfilter(_REV_B_NP, _REV_A_NP, out_l, zi=_np.array([0.45 * self.damp_l[k]], dtype=_np.float64))
                    self.damp_l[k] = float(dl_arr[-1])
                    self.pos_l[k] = _ring_write(self.combs_l[k], self.pos_l[k], xl_send + dl_arr * gs[k])
                    acc_l += out_l

                    out_r = _ring_read(self.combs_r[k], self.pos_r[k], n)
                    dr_arr, _ = _scipy_lfilter(_REV_B_NP, _REV_A_NP, out_r, zi=_np.array([0.45 * self.damp_r[k]], dtype=_np.float64))
                    self.damp_r[k] = float(dr_arr[-1])
                    self.pos_r[k] = _ring_write(self.combs_r[k], self.pos_r[k], xr_send + dr_arr * gs[k])
                    acc_r += out_r
                left[start:end] = xl * dry + acc_l * 0.38
                right[start:end] = xr * dry + acc_r * 0.38
                peak_tail = float(_np.max(_np.abs(acc_l)) + _np.max(_np.abs(acc_r)))
                if peak_tail > 1e-5:
                    self.drain_frames = max(self.drain_frames - n, len(self.combs_r[-1]) * 4)
                else:
                    self.drain_frames = max(0, self.drain_frames - n)
                return

        # Scalar fallback
        cl, cr = self.combs_l, self.combs_r
        pl, pr = self.pos_l, self.pos_r
        dl, dr = self.damp_l, self.damp_r
        in_peak = 0.0
        peak_tail = 0.0
        for i in range(start, end):
            xl_v = float(left[i])
            xr_v = float(right[i])
            ia = abs(xl_v) + abs(xr_v)
            if ia > in_peak:
                in_peak = ia
            acc_l_v = 0.0
            acc_r_v = 0.0
            for k in range(4):
                buf_l = cl[k]
                idx_l = pl[k]
                out_l_v = float(buf_l[idx_l])
                dl[k] = dl[k] * 0.45 + out_l_v * 0.55
                buf_l[idx_l] = xl_v * (0.28 * send) + dl[k] * gs[k]
                pl[k] = (idx_l + 1) % len(buf_l)
                acc_l_v += out_l_v

                buf_r = cr[k]
                idx_r = pr[k]
                out_r_v = float(buf_r[idx_r])
                dr[k] = dr[k] * 0.45 + out_r_v * 0.55
                buf_r[idx_r] = xr_v * (0.28 * send) + dr[k] * gs[k]
                pr[k] = (idx_r + 1) % len(buf_r)
                acc_r_v += out_r_v
            left[i] = xl_v * dry + acc_l_v * 0.38
            right[i] = xr_v * dry + acc_r_v * 0.38
            ta = abs(acc_l_v) + abs(acc_r_v)
            if ta > peak_tail:
                peak_tail = ta
        if send > 1e-4 and in_peak > 1e-7:
            self.drain_frames = self._tail_horizon
        elif peak_tail > 1e-5:
            self.drain_frames = max(self.drain_frames - n, len(cr[-1]) * 4)
        else:
            self.drain_frames = max(0, self.drain_frames - n)


class _TrackDspState:
    def __init__(self, sr: int, bpm: int, track: dict, keyed: bool = False, frame: int = 0,
                 app_dir: Path | None = None) -> None:
        self.inserts = fx_dsp.TrackFxChain(track.get("fx_chain"), sr, keyed, bpm=bpm, frame=frame, app_dir=app_dir)
        self.hp = _StereoTptSvf("highpass")
        self.lp = _StereoTptSvf("lowpass")
        self.delay = _StereoDubDelay(sr, bpm)
        self.reverb = _WarehouseReverb(sr)

    def has_tail(self) -> bool:
        return (
            bool(self.inserts.slots)
            or self.delay.active
            or self.reverb.active
            or self.hp.has_energy()
            or self.lp.has_energy()
        )


def _write_dsp_checkpoint(
    path: Path,
    states: dict[str, _TrackDspState],
    ordered_tids: list[str],
    rendered_frames: int,
    master: dict | None = None,
) -> None:
    """Persist exact track and master DSP states with frame-count stamp as JSON + float64 binary."""
    tracks_meta: list[dict[str, Any]] = []
    blobs: list[bytes] = []
    for tid in ordered_tids:
        st = states[tid]
        arrs: list[Any] = [
            st.delay.buf_l,
            st.delay.buf_r,
            *st.reverb.combs_l,
            *st.reverb.combs_r,
        ]
        lens: list[int] = []
        for a in arrs:
            lens.append(len(a))
            if _np is not None and isinstance(a, _np.ndarray):
                blobs.append(a.astype("<f8", copy=False).tobytes())
            else:
                blobs.append(array("d", a).tobytes())
        tracks_meta.append({
            "tid": tid,
            "inserts": st.inserts.snapshot_state(),
            "hp": st.hp.serialize(),
            "lp": st.lp.serialize(),
            "delay": [st.delay.pos_l, st.delay.pos_r, st.delay.lp_l, st.delay.lp_r, st.delay.drain_frames],
            "reverb": [list(st.reverb.pos_l), list(st.reverb.pos_r), list(st.reverb.damp_l), list(st.reverb.damp_r), st.reverb.drain_frames],
            "lens": lens,
        })
    envelope = {"rendered_frames": int(rendered_frames), "tracks": tracks_meta, "master": master or {}}
    hdr = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
    tmp = path.with_suffix(".state.tmp")
    with tmp.open("wb") as fh:
        fh.write(struct.pack("<I", len(hdr)))
        fh.write(hdr)
        for b in blobs:
            fh.write(b)
    tmp.replace(path)


def _read_dsp_checkpoint(path: Path, states: dict[str, _TrackDspState], expected_frames: int) -> dict:
    """Restore the track states in place and return the saved master state."""
    raw = path.read_bytes()
    if len(raw) < 4:
        raise ArrangementRenderError("render.corrupt_job", "Checkpoint DSP state file is truncated")
    hdr_len = struct.unpack("<I", raw[:4])[0]
    envelope = json.loads(raw[4 : 4 + hdr_len].decode("utf-8"))
    if isinstance(envelope, dict):
        if int(envelope.get("rendered_frames", -1)) != int(expected_frames):
            raise ArrangementRenderError("render.corrupt_job", "Checkpoint DSP state frame mismatch; restart render")
        meta = envelope.get("tracks") or []
    else:
        meta = envelope
    off = 4 + hdr_len
    for item in meta:
        tid = item["tid"]
        st = states.get(tid)
        lens = item["lens"]
        total_floats = sum(int(x) for x in lens)
        if st is None:
            off += total_floats * 8
            continue
        try:
            st.inserts.restore_state(item.get("inserts", []))
        except fx_dsp.FxError as exc:
            raise ArrangementRenderError(exc.code, f"Track {tid!r}: {exc}") from exc
        except (KeyError, ValueError, TypeError) as exc:
            raise ArrangementRenderError("render.corrupt_job", "Invalid insert checkpoint, restart render") from exc
        st.hp.restore(item["hp"])
        st.lp.restore(item["lp"])
        d_m = item["delay"]
        st.delay.pos_l, st.delay.pos_r = int(d_m[0]), int(d_m[1])
        st.delay.lp_l, st.delay.lp_r = float(d_m[2]), float(d_m[3])
        st.delay.drain_frames = int(d_m[4])
        r_m = item["reverb"]
        st.reverb.pos_l = [int(x) for x in r_m[0]]
        st.reverb.pos_r = [int(x) for x in r_m[1]]
        st.reverb.damp_l = [float(x) for x in r_m[2]]
        st.reverb.damp_r = [float(x) for x in r_m[3]]
        st.reverb.drain_frames = int(r_m[4])
        targets = [st.delay.buf_l, st.delay.buf_r, *st.reverb.combs_l, *st.reverb.combs_r]
        for idx, n in enumerate(lens):
            nbytes = int(n) * 8
            chunk = raw[off : off + nbytes]
            off += nbytes
            if idx < len(targets) and len(targets[idx]) == int(n):
                if _np is not None and isinstance(targets[idx], _np.ndarray):
                    targets[idx][:] = _np.frombuffer(chunk, dtype="<f8")
                else:
                    vals = array("d")
                    vals.frombytes(chunk)
                    targets[idx][:] = list(vals)
    return envelope.get("master") or {} if isinstance(envelope, dict) else {}


def _to_compact_f32(samples: list[float]) -> Any:
    if _np is not None:
        return _np.asarray(samples, dtype=_np.float32)
    return array("f", samples)


def _source_path(app_dir: Path, relative_path: str) -> Path:
    """Enforce the sample data boundary without sample_prep's whole-file size cap."""
    rel = relative_path.strip().replace("\\", "/")
    if not rel.startswith("data/") or ":" in rel or ".." in rel.split("/") or "\0" in rel:
        raise ArrangementRenderError("sample.unsafe_path", "Audio source must stay inside app data/")
    path = app_dir
    for part in Path(rel).parts:
        path /= part
        if _is_symlink_or_junction(path):
            raise ArrangementRenderError("sample.symlink_forbidden", "Audio source must not traverse links")
    path = path.resolve()
    if not path.is_relative_to((app_dir / "data").resolve()) or backends.is_c_drive_path(path):
        raise ArrangementRenderError("sample.unsafe_path", "Audio source escapes app data/")
    if not path.is_file():
        raise ArrangementRenderError("sample.not_found", f"Sample file not found: {relative_path}")
    return path


def _decode_pcm(raw: bytes, width: int, channels: int) -> tuple[Any, Any]:
    scale = 1.0 / (1 << (8 * width - 1))
    if _np is not None and width != 3:
        values = _np.frombuffer(raw, dtype={1: "u1", 2: "<i2", 4: "<i4"}[width]).astype(_np.float64)
        if width == 1:
            values -= 128
        values *= scale
    elif width == 1:
        values = [(b - 128) * scale for b in raw]
    elif width == 3:
        values = [int.from_bytes(raw[i:i + 3], "little", signed=True) * scale
                  for i in range(0, len(raw), 3)]
    else:
        ints = array("h" if width == 2 else "i", raw)
        if sys.byteorder != "little":
            ints.byteswap()
        values = [sample * scale for sample in ints]
    return (values, values) if channels == 1 else (values[::2], values[1::2])


class _WavSource:
    """Seekable WAV source. Pages use absolute output coordinates, including in reverse.

    A speed other than 1 transposes by varispeed, like a sampler pad.
    """

    def __init__(self, path: Path, sr: int, reverse: bool, hp: float | None, lp: float | None, speed: float = 1.0):
        self.path, self.sr, self.reverse = path, sr, reverse
        self.hp, self.lp = hp, lp
        try:
            with audio_meter.open_wav(path) as wav:
                self.rate, self.channels = wav.rate, wav.channels
                self.width, self.frames, self.is_float = wav.width, wav.frames, wav.is_float
                if self.channels not in (1, 2) or not 8000 <= self.rate <= 192000:
                    raise ArrangementRenderError("sample.bad_wav", "Invalid WAV channels or rate")
        except (OSError, EOFError, wave.Error) as exc:
            raise ArrangementRenderError("sample.bad_wav", f"Failed to open WAV: {exc}") from exc
        # Input frames per output frame. A small denominator keeps the sinc phase bank small.
        self.step = (Fraction(self.rate, sr) if speed == 1
                     else Fraction(self.rate * speed / sr).limit_denominator(2048))
        self.ratio = self.rate / sr if speed == 1 else float(self.step)
        self.length = max(1, round(self.frames / self.ratio))

    def _raw_span(self, start, end):
        """Input frames needed for output frames start..end, as (first, end)."""
        if elastic is not None and self.ratio != 1:
            return (self._sinc_base(start) * self.step.numerator,
                    min(self.frames, int((end - 1) * self.ratio) + 18))
        return (max(0, int(start * self.ratio) - (256 if self.ratio > 1.02 else 0)),
                min(self.frames, int((end - 1) * self.ratio) + (1 if self.ratio == 1 else 2)))

    def _sinc_base(self, start):
        """Whole resampler cycles to skip, leaving at least the 15 input frames a kernel looks back.

        Starting on a cycle puts the first output exactly on an input frame, so every page
        yields the samples that converting the whole file would.
        """
        num, den = self.step.numerator, self.step.denominator
        return max(0, start // den - math.ceil(16 / num))

    def _convert(self, samples, raw_start, start, end):
        if elastic is not None and self.ratio != 1:
            samples = list(samples)
            if raw_start + len(samples) >= self.frames:
                samples += [samples[-1]] * (18 + 2 * math.ceil(self.ratio))
            first = self._sinc_base(start) * self.step.denominator
            samples = elastic.resample_sinc(samples, self.ratio)[start - first:end - first]
        elif self.ratio > 1.02:
            # Match sample_prep's fourth-order anti-alias filter, with source pre-roll.
            for q in (0.5412, 1.3065):
                samples = sp._apply_biquad(samples, "lowpass", 0.38 * self.sr, q, self.rate)
        if elastic is None and self.ratio != 1:
            out = []
            for i in range(start, end):
                pos = i * self.ratio
                whole = int(pos)
                j = whole - raw_start
                frac = pos - whole
                out.append(samples[j] * (1 - frac) + samples[min(j + 1, len(samples) - 1)] * frac)
            samples = out
        if self.reverse:
            samples = samples[::-1]
        return _to_compact_f32(samples)

    def window(self, page: int) -> tuple[Any, Any]:
        first = page * _WINDOW_FRAMES
        end = min(self.length, first + _WINDOW_FRAMES)
        # Warm up clip IIRs in playback order, independent of cache eviction or seek order.
        warm = min(first, self.sr // 2) if self.hp or self.lp else 0
        start = first - warm
        if self.reverse:
            start, end = self.length - end, self.length - start
        raw_start, raw_end = self._raw_span(start, end)
        count = raw_end - raw_start
        try:
            with audio_meter.open_wav(self.path) as wav:
                if (wav.channels, wav.width, wav.frames, wav.rate, wav.is_float) != (
                        self.channels, self.width, self.frames, self.rate, self.is_float):
                    raise wave.Error("WAV format changed during render")
                wav.setpos(raw_start)
                raw = wav.readframes(count)
                if wav.is_float:
                    left, right = audio_meter.decode_float_stereo(raw, self.width, self.channels)
                else:
                    left, right = _decode_pcm(raw, self.width, self.channels)
        except (OSError, EOFError, wave.Error) as exc:
            raise ArrangementRenderError("sample.bad_wav", f"Failed to read WAV: {exc}") from exc
        left = self._convert(left, raw_start, start, end)
        right = left if self.channels == 1 else self._convert(right, raw_start, start, end)
        if not (self.hp or self.lp):
            return left, right
        if _np is None:
            left, right = list(left), list(right)
        else:
            left, right = left.astype(_np.float64), right.astype(_np.float64)
        for kind, hz in (("highpass", self.hp), ("lowpass", self.lp)):
            if hz:
                _StereoTptSvf(kind).process_subblock(left, right, 0, len(left), hz, 0.707, self.sr)
        return _to_compact_f32(left[warm:]), _to_compact_f32(right[warm:])


def _precompute_lanes(
    automation_records: list[dict[str, Any]],
) -> dict[str, dict[str, tuple[list[int], list[float], list[str]]]]:
    """Map track_id -> param -> (ticks, values, curves) for O(log N) evaluation."""
    lanes: dict[str, dict[str, tuple[list[int], list[float], list[str]]]] = {}
    for rec in automation_records:
        if not isinstance(rec, dict) or rec.get("enabled") is False:
            continue
        tid = str(rec.get("track_id") or "")
        param = str(rec.get("param") or "")
        pts = rec.get("points") or []
        if not tid or param not in auto_mod.AUTOMATION_PARAMS or not pts:
            continue
        ticks = [int(p["tick"]) for p in pts]
        vals = [float(p["value"]) for p in pts]
        curves = [str(p.get("curve") or "linear") for p in pts]
        lanes.setdefault(tid, {})[param] = (ticks, vals, curves)
    return lanes


def _eval_track_param(
    track_lanes: dict[str, tuple[list[int], list[float], list[str]]],
    param: str,
    tick: float,
    static_default: float,
) -> float:
    entry = track_lanes.get(param)
    if entry is None:
        return static_default
    ticks, values, curves = entry
    i = bisect.bisect_right(ticks, tick) - 1
    if auto_mod.AUTOMATION_PARAMS[param][3] and 0 <= i < len(ticks) - 1 and curves[i] == "exp":
        # On frequency lanes "linear" already sweeps evenly in pitch. "exp" holds back and
        # then rushes to the target, as it does on other lanes and in the live engine.
        frac = (tick - ticks[i]) / (ticks[i + 1] - ticks[i])
        return values[i] + (values[i + 1] - values[i]) * math.expm1(3 * frac) / math.expm1(3)
    return auto_mod.evaluate_lane_fast(ticks, values, curves, tick, param)


def _sidechain_envelope_scalar(beat_phase: float, depth: float) -> float:
    if depth <= 1e-4:
        return 1.0
    if beat_phase < 0.015:
        duck = 1.0 - (beat_phase / 0.015) * depth
    elif beat_phase < 0.45:
        rec = (beat_phase - 0.015) / 0.435
        duck = (1.0 - depth) + depth * (1.0 - math.exp(-4.5 * rec)) / (1.0 - math.exp(-4.5))
    else:
        duck = 1.0
    return max(0.05, min(1.0, duck))


def _sidechain_envelope_np(abs_frames: Any, beat_frames: float, depth: float) -> Any:
    bp = _np.mod(abs_frames / beat_frames, 1.0)
    out = _np.ones_like(bp, dtype=_np.float64)
    atk = bp < 0.015
    rec = (~atk) & (bp < 0.45)
    out[atk] = 1.0 - (bp[atk] / 0.015) * depth
    if _np.any(rec):
        r = (bp[rec] - 0.015) / 0.435
        norm = 1.0 - math.exp(-4.5)
        out[rec] = (1.0 - depth) + depth * (1.0 - _np.exp(-4.5 * r)) / norm
    return _np.clip(out, 0.05, 1.0)


def _mix_audio_clip_into(
    c: dict[str, Any],
    tr_l: Any,
    tr_r: Any,
    abs_f0: int,
    abs_f1: int,
) -> bool:
    """Mix one overlapping audio clip using exact rational loop period (zero drift)."""
    ov0 = max(abs_f0, c["start"])
    ov1 = min(abs_f1, c["end"])
    if ov1 <= ov0:
        return False
    loop_frame = c.get("loop_frame")
    if loop_frame is None:
        return _mix_clip_span(c, tr_l, tr_r, abs_f0, ov0, ov1, c["loop"], c["loop_period_f"], c["offset_f"])
    # Under a changing tempo the repeats have different lengths. Place each one on its own tick.
    mixed = False
    k = c["loop_index"](ov0) - 1
    begin = loop_frame(k)
    while begin < ov1:
        k += 1
        end = loop_frame(k)
        lo, hi = max(ov0, begin), min(ov1, end)
        if lo < hi:
            mixed |= _mix_clip_span(c, tr_l, tr_r, abs_f0, lo, hi, True, max(1, end - begin), c["start"] - begin)
        begin = end
    return mixed


def _mix_clip_span(
    c: dict[str, Any], tr_l: Any, tr_r: Any, abs_f0: int, ov0: int, ov1: int,
    c_loop: bool, loop_period_f: float, c_off_f: float,
) -> bool:
    n = ov1 - ov0
    window = c["window"]
    blen = c["buf_len"]
    c_start = c["start"]
    c_len = c["len"]
    matrix = c.get("matrix")
    c_fi = c["fade_in"]
    c_fo = c["fade_out"]
    fi_power = c.get("fade_in_power", 1.0)
    fo_power = c.get("fade_out_power", 1.0)
    c_gain = c["gain"]
    dst0 = ov0 - abs_f0
    dst1 = dst0 + n

    if _np is not None and isinstance(tr_l, _np.ndarray):
        rel = _np.arange(ov0 - c_start, ov1 - c_start, dtype=_np.float64)
        if c_loop:
            src_f = _np.mod(rel + c_off_f, loop_period_f)
        else:
            src_f = rel + c_off_f
        src_idx = src_f.astype(_np.int64)
        if c_loop and loop_period_f - blen <= c["hold"]:
            _np.minimum(src_idx, blen - 1, out=src_idx)
        valid = (src_idx >= 0) & (src_idx < blen)
        if not _np.any(valid):
            return False
        env = _np.full(n, c_gain, dtype=_np.float64)
        if c_fi > 0:
            fi_mask = rel < c_fi
            if _np.any(fi_mask):
                env[fi_mask] *= (rel[fi_mask] / float(c_fi)) ** fi_power
        if c_fo > 0:
            rem = (c_len - 1.0) - rel
            fo_mask = rem < c_fo
            if _np.any(fo_mask):
                env[fo_mask] *= _np.maximum(0.0, rem[fo_mask] / float(c_fo)) ** fo_power
        for start, end, incoming in c.get("crossfades", ()):
            mask = (rel >= start) & (rel < end)
            angle = (rel[mask] - start) * (math.pi / 2 / max(1, end - start - 1))
            env[mask] *= _np.sin(angle) if incoming else _np.cos(angle)
        if matrix:
            ll, rl, lr, rr = matrix
            read = window

            def window(page):
                bl, br = (channel.astype(_np.float64) for channel in read(page))
                return bl * ll + br * rl, bl * lr + br * rr
        if blen <= _WINDOW_FRAMES and _np.all(valid):
            bl, br = window(0)
            tr_l[dst0:dst1] += bl[src_idx] * env
            tr_r[dst0:dst1] += br[src_idx] * env
        else:
            pages = src_idx // _WINDOW_FRAMES
            for page in _np.unique(pages[valid]):
                mask = valid & (pages == page)
                bl, br = window(int(page))
                idx = src_idx[mask] - page * _WINDOW_FRAMES
                tr_l[dst0:dst1][mask] += bl[idx] * env[mask]
                tr_r[dst0:dst1][mask] += br[idx] * env[mask]
        return True

    # Resolve the LRU only when crossing a page boundary.
    crossfades = c.get("crossfades", ())
    hold = c_loop and loop_period_f - blen <= c["hold"]
    base = limit = -1
    for af in range(ov0, ov1):
        rel_f = af - c_start
        if c_loop:
            src_idx = int((rel_f + c_off_f) % loop_period_f)
            if hold:
                src_idx = min(src_idx, blen - 1)
        else:
            src_idx = int(rel_f + c_off_f)
        if src_idx < 0 or src_idx >= blen:
            continue
        env = c_gain
        if c_fi > 0 and rel_f < c_fi:
            env *= (rel_f / float(c_fi)) ** fi_power
        if c_fo > 0 and (c_len - 1 - rel_f) < c_fo:
            env *= max(0.0, (c_len - 1 - rel_f) / float(c_fo)) ** fo_power
        for start, end, incoming in crossfades:
            if start <= rel_f < end:
                angle = (rel_f - start) * (math.pi / 2 / max(1, end - start - 1))
                env *= math.sin(angle) if incoming else math.cos(angle)
        li = af - abs_f0
        if not base <= src_idx < limit:
            page = src_idx // _WINDOW_FRAMES
            bl, br = window(page)
            base = page * _WINDOW_FRAMES
            limit = base + len(bl)
        sl, sr = bl[src_idx - base], br[src_idx - base]
        if matrix:
            sl, sr = sl * matrix[0] + sr * matrix[1], sl * matrix[2] + sr * matrix[3]
        tr_l[li] += sl * env
        tr_r[li] += sr * env
    return True


def _drum_sample(pitch: int, t: float, noise: float, previous: float, older: float) -> float:
    """Integrated kick pitch sweep and short FIR-shaped noise percussion."""
    if pitch in (35, 36):
        phase = math.tau * ((44 if pitch == 35 else 51) * t + 3.3 * (1 - math.exp(-46 * t)))
        return 1.5 * math.sin(phase) * math.exp(-11 * t) + 0.18 * noise * math.exp(-300 * t)
    band = noise - older
    if pitch in (38, 40):
        body = math.sin(math.tau * (185 if pitch == 38 else 225) * t)
        return 0.8 * body * math.exp(-24 * t) + 0.82 * band * math.exp(-16 * t)
    if pitch == 39:
        # Three closely spaced palm strikes followed by a diffuse noise tail.
        burst = math.exp(-170 * (t % 0.011)) if t < 0.033 else 0.0
        return band * (0.75 * burst + 0.48 * math.exp(-18 * t))
    decay = {42: 45, 44: 60, 46: 9}.get(pitch, 28)
    metal = math.sin(4011 * math.tau * t) * math.sin(6389 * math.tau * t)
    return (0.38 * (noise - 2 * previous + older) + 0.23 * metal) * math.exp(-decay * t)


# Oscillators are (frequency ratio, pulse width or 0 for a saw, level) and the sine is (ratio, level).
# A low-pass at freq * bright fades to one at freq * dark at the given rate per second, like a
# decaying filter envelope. The last number is the amplitude decay per second.
_VOICES = {
    "synth": (((1.0, 0.0, 0.40), (1.003, 0.5, 0.26)), (1.0, 0.10), 11.0, 4.5, 7.0, 0.0),
    "bass": (((0.5, 0.0, 0.34), (0.5, 0.5, 0.20)), (0.5, 0.42), 14.0, 3.5, 10.0, 0.0),
    "pad": (((0.996, 0.0, 0.26), (1.004, 0.0, 0.26), (1.0, 0.5, 0.14)), (1.0, 0.12), 4.0, 2.6, 0.8, 0.0),
    "arp": (((1.0, 0.25, 0.62), (2.0, 0.0, 0.10)), (1.0, 0.16), 14.0, 5.0, 18.0, 9.0),
    "piano": (((1.0, 0.35, 0.34), (1.0015, 0.0, 0.26)), (1.0, 0.24), 8.0, 2.0, 5.0, 1.6),
    "strings": (((0.9945, 0.0, 0.24), (1.0, 0.0, 0.24), (1.0055, 0.0, 0.24)), (1.0, 0.06), 6.5, 5.5, 1.5, 0.0),
}
_SLOW_ATTACK = {"pad": 0.13, "strings": 0.08}
_FILTER_WARMUP = 2048


def _polyblep_osc(start: int, count: int, step: float, width: float) -> Any:
    """Saw (width 0) or zero-mean pulse from an absolute sample age, so block boundaries are seamless."""
    if _np is None:
        out = []
        for n in range(start, start + count):
            p = n * step % 1.0
            value = 2.0 * p - 1.0 - sp._polyblep(p, step)
            if width:
                p = (p + 1.0 - width) % 1.0
                value -= 2.0 * p - 1.0 - sp._polyblep(p, step)
            out.append(value)
        return out

    def saw(p):
        out = 2.0 * p - 1.0
        rising = p < step
        falling = ~rising & (p > 1.0 - step)
        t = p[rising] / step
        out[rising] -= t + t - t * t - 1.0
        t = (p[falling] - 1.0) / step
        out[falling] -= t * t + t + t + 1.0
        return out

    p = _np.arange(start, start + count, dtype=_np.float64) * step % 1.0
    return saw(p) - saw((p + 1.0 - width) % 1.0) if width else saw(p)


def _lowpass(samples: Any, cutoff_hz: float, sr: int) -> Any:
    if _np is not None and _scipy_lfilter is not None:
        b0, b1, b2, a1, a2 = sp._biquad_coeffs("lowpass", cutoff_hz, 0.7071, sr)
        return _scipy_lfilter((b0, b1, b2), (1.0, a1, a2), samples)
    out = sp._apply_biquad(samples if _np is None else samples.tolist(), "lowpass", cutoff_hz, 0.7071, sr)
    return out if _np is None else _np.asarray(out)


def _voice_samples(voice: str, freq: float, start: int, end: int, sr: int) -> Any:
    """Return samples start..end of a note, counted from its onset and before its gain envelope."""
    oscillators, (sine_ratio, sine_level), bright, dark, rate, decay = _VOICES.get(voice, _VOICES["synth"])
    # The filters start from silence early enough that their state no longer depends on the block.
    first = max(0, start - _FILTER_WARMUP)
    mix = None
    for ratio, width, level in oscillators:
        part = _polyblep_osc(first, end - first, freq * ratio / sr, width)
        if _np is None:
            mix = [level * x for x in part] if mix is None else [m + level * x for m, x in zip(mix, part)]
        else:
            mix = level * part if mix is None else mix + level * part
    opened, closed = (_lowpass(mix, min(0.42 * sr, max(250.0, freq * k)), sr)[start - first:]
                      for k in (bright, dark))
    omega = math.tau * freq * sine_ratio / sr
    if _np is None:
        return [(lo + (hi - lo) * math.exp(-rate * n / sr) + sine_level * math.sin(omega * n))
                * math.exp(-decay * n / sr) for n, hi, lo in zip(range(start, end), opened, closed)]
    n = _np.arange(start, end, dtype=_np.float64)
    return ((closed + (opened - closed) * _np.exp(-rate * n / sr) + sine_level * _np.sin(omega * n))
            * _np.exp(-decay * n / sr))


def _add_note(samples: Any, left: Any, right: Any, at: int, age: int, length: int,
              attack: float, release: int, level: float) -> None:
    """Apply a linear attack and a smooth release, then add the note to both channels."""
    if _np is not None:
        n = _np.arange(age, age + len(samples), dtype=_np.float64)
        u = _np.minimum(1.0, (length - 1 - n) / release)
        samples = samples * _np.minimum(1.0, n / attack) * (u * u * (3 - 2 * u)) * level
        left[at:at + len(samples)] += samples
        right[at:at + len(samples)] += samples
        return
    for i, sample in enumerate(samples):
        u = min(1.0, (length - 1 - age - i) / release)
        sample = sample * min(1.0, (age + i) / attack) * (u * u * (3 - 2 * u)) * level
        left[at + i] += sample
        right[at + i] += sample


def _pad_matrix(pan: float, mono: bool) -> tuple[float, float, float, float] | None:
    """Equal-power pan with a unity center. A stereo hit folds like a track's panner."""
    if pan == 0:
        return None
    if not mono:
        return _pan_matrix(pan)
    angle = (pan + 1) * math.pi / 4
    return math.sqrt(2) * math.cos(angle), 0.0, 0.0, math.sqrt(2) * math.sin(angle)


def _note_onsets(mc: dict, note: dict, clock: _Clock, end: int):
    """Yield every frame before end where a note starts inside its clip."""
    clip_start = clock.note_frame(mc["start_tick"])
    end = min(end, clock.note_frame(mc["end_tick"]))
    tick = mc["start_tick"] - mc["offset_ticks"] + note["start_tick"]
    loop = mc["loop_ticks"] if mc["loop_enabled"] else 0
    if loop:
        tick += max(0, math.floor((mc["start_tick"] - tick) / loop)) * loop
    while (onset := clock.note_frame(tick)) < end:
        if onset >= clip_start:
            yield onset
        if not loop:
            break
        tick += loop


def _compile_pads(track: dict, midi_clips: list[dict], audio_refs: dict, clock: _Clock, end: int,
                  open_source: Any) -> None:
    """Attach gain, pan, tuning, sample and choke timing to every note that plays a pad."""
    records = {p["note"]: p for p in track.get("drum_pads", [])}
    pads, groups = {}, {}
    for mc in midi_clips:
        for note in mc["notes"]:
            record = records.get(note["pitch"])
            if record is None:
                continue
            pad = pads.get(note["pitch"])
            if pad is None:
                pan = _safe_level(record.get("pan"), -1, 1, 0.0)
                default_gain = midi_tools.pad_gain_from_db(_safe_level(record.get("gain_db"), -48, 24, 0))
                pad = pads[note["pitch"]] = {
                    "gain": _safe_level(record.get("gain"), 0, 4, default_gain), "matrix": _pad_matrix(pan, True),
                    "fade": max(1, round(0.005 * clock.sr)),
                }
                aid = record.get("audio_ref_id")
                if aid:
                    ref = audio_refs.get(aid, {})
                    if not ref.get("relative_path"):
                        raise ArrangementRenderError("sample.not_found", f"Missing pad audio reference {aid!r}")
                    speed = 2.0 ** (_safe_level(record.get("pitch_semitones"), -48, 48, 0.0) / 12.0)
                    source, window = open_source(ref["relative_path"], speed)
                    pad["sample"] = {
                        "window": window, "buf_len": source.length, "len": source.length,
                        "offset_f": 0, "loop": False, "loop_period_f": source.length, "fade_in": 0, "fade_out": 0,
                        "gain": pad["gain"] * _safe_level(ref.get("playback_gain"), 0, 1e6, 1),
                        "matrix": _pad_matrix(pan, source.channels == 1),
                    }
                if record.get("choke_group"):
                    pad["choke"] = groups.setdefault(str(record["choke_group"]), array("q"))
                if not aid and (record.get("velocity_layers") or record.get("layers")):
                    pad["silent_layer_only"] = True
            note["pad"] = pad
            if "choke" in pad:
                pad["choke"].extend(_note_onsets(mc, note, clock, end))
    for onsets in groups.values():
        onsets[:] = array("q", sorted(set(onsets)))


def _choke_frame(pad: dict[str, Any], onset: int) -> int | None:
    """Frame where the next hit of this pad's choke group has silenced it, or None."""
    onsets = pad.get("choke")
    i = bisect.bisect_right(onsets, onset) if onsets else 0
    return onsets[i] + pad["fade"] if onsets and i < len(onsets) else None


def _mix_midi_chunk(
    track: dict[str, Any],
    midi_clips: list[dict[str, Any]],
    left: Any,
    right: Any,
    chunk_start_frame: int,
    chunk_frames: int,
    sr: int,
    clock: _Clock,
) -> bool:
    """Derive oscillator age from the untrimmed note, even across job boundaries."""
    voice = str(track.get("voice") or "synth").lower()
    drums = track.get("kind") == "sampler" or voice == "drums" or track.get("channel") == 9
    chunk_end = chunk_start_frame + chunk_frames
    mixed_any = False
    for mc in midi_clips:
        clip_start = clock.note_frame(mc["start_tick"])
        clip_end = clock.note_frame(mc["end_tick"])
        start, end = max(chunk_start_frame, clip_start), min(chunk_end, clip_end)
        if end <= start:
            continue
        origin = mc["start_tick"] - mc["offset_ticks"]
        loop = mc["loop_ticks"] if mc["loop_enabled"] else 0
        for note in mc["notes"]:
            first_tick = origin + note["start_tick"]
            length = note["length_ticks"]
            pad = note.get("pad") or {}
            sample_pad = pad.get("sample")
            first = last = 0
            if loop:
                # Include previous iterations whose gates or releases overlap this block.
                reach = sample_pad["len"] if sample_pad else round(0.5 * sr)
                first = max(0, math.floor((clock.tick(start - reach) - (0 if drums else length) - first_tick) / loop))
                last = math.floor((clock.tick(end) - first_tick) / loop)
            for repeat in range(first, last + 1):
                tick = first_tick + repeat * loop
                onset = clock.note_frame(tick)
                off = clock.note_frame(tick + length)
                if onset >= end or (not drums and off <= clip_start):
                    continue
                choked = _choke_frame(pad, onset)
                if sample_pad:
                    if onset < clip_start:
                        continue
                    hit = dict(sample_pad, start=onset, end=onset + sample_pad["len"],
                               gain=sample_pad["gain"] * note["velocity"])
                    if choked is not None and choked < hit["end"]:
                        hit.update(end=choked, len=choked - onset, fade_out=pad["fade"])
                    if _mix_audio_clip_into(hit, left, right, chunk_start_frame, end):
                        mixed_any = True
                    continue
                if pad and pad.get("silent_layer_only"):
                    continue
                pitch = note["pitch"]
                if drums:
                    if pitch >= 48:  # Rocko piano roll octave
                        pitch = 36 + pitch % 12
                    duration = 0.48 if pitch in (35, 36, 46) else 0.3
                    stop = min(clip_end, onset + round(duration * sr))
                    release = round(0.008 * sr)
                    if choked is not None and choked < stop:
                        stop, release = choked, pad["fade"]
                else:
                    stop = min(clip_end, off + round(0.08 * sr))
                    # Fit a short fade inside a gate cut off at the clip boundary.
                    release = max(round(0.008 * sr), stop - off)
                lo, hi = max(start, onset), min(end, stop)
                if lo >= hi:
                    continue
                mixed_any = True
                if not drums:
                    attack = 0.005
                    if voice in _SLOW_ATTACK:
                        attack = min(_SLOW_ATTACK[voice], max(attack, clock.span(tick, length) / sr * 0.35))
                    _add_note(_voice_samples(voice, note["freq"], lo - onset, hi - onset, sr), left, right,
                              lo - chunk_start_frame, lo - onset, stop - onset, attack * sr, release, note["vel_amp"])
                    continue
                level = note["vel_amp"] * pad.get("gain", 1.0)
                gain_l, _, _, gain_r = pad.get("matrix") or (1.0, 0.0, 0.0, 1.0)
                rng = random.Random(pitch * 65537 + note["start_tick"])
                previous = older = 0.0
                for _ in range(lo - onset):
                    older, previous = previous, rng.random() * 2 - 1
                for frame in range(lo, hi):
                    noise = rng.random() * 2 - 1
                    sample = _drum_sample(pitch, (frame - onset) / sr, noise, previous, older)
                    older, previous = previous, noise
                    if frame >= stop - release:
                        u = (stop - 1 - frame) / release
                        sample *= u * u * (3 - 2 * u)
                    i = frame - chunk_start_frame
                    sample *= level
                    left[i] += sample * gain_l
                    right[i] += sample * gain_r
    return mixed_any


def _start_stderr_drain(pipe: Any) -> tuple[bytearray, threading.Thread]:
    buf = bytearray()

    def _reader() -> None:
        try:
            while True:
                chunk = pipe.read(1024)
                if not chunk:
                    break
                if len(buf) < _FFMPEG_STDERR_MAX:
                    buf.extend(chunk[: _FFMPEG_STDERR_MAX - len(buf)])
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    return buf, t


def _sha256_file_streaming(path: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    total = 0
    with path.open("rb") as rf:
        while True:
            blk = rf.read(1024 * 1024)
            if not blk:
                break
            hasher.update(blk)
            total += len(blk)
    return hasher.hexdigest(), total


def _wav_header_bytes(width: int) -> int:
    return 58 if width == 4 else 44


def _write_wav_header(fh: Any, data_bytes: int, sr: int, width: int = 2) -> None:
    """Write a stereo header for 16- or 24-bit PCM, or for 32-bit IEEE float when width is 4."""
    riff_size = 36 + data_bytes
    byte_rate = sr * 2 * width
    fh.seek(0)
    if width == 4:
        # Non-PCM formats carry an extension size and a fact chunk with the frame count.
        fh.write(struct.pack(
            "<4sI4s4sIHHIIHHH4sII4sI", b"RIFF", 50 + data_bytes, b"WAVE", b"fmt ", 18, 3, 2, sr, byte_rate, 8, 32, 0,
            b"fact", 4, data_bytes // 8, b"data", data_bytes,
        ))
        return
    fh.write(
        struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF",
            riff_size,
            b"WAVE",
            b"fmt ",
            16,
            1,  # PCM
            2,  # Stereo
            sr,
            byte_rate,
            2 * width,  # Block align
            8 * width,  # Bits per sample
            b"data",
            data_bytes,
        )
    )


def _flac_command(ffmpeg_bin: str, source: str, target: Path, sr: int, depth: int) -> list[str]:
    # FFmpeg stores 24-bit FLAC in s32 samples and needs the raw depth to keep the low byte meaningful.
    precision = ["-sample_fmt", "s32", "-bits_per_raw_sample", "24"] if depth == 24 else []
    return [
        ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
        "-f", f"s{depth}le", "-ar", str(sr), "-ac", "2", "-i", source,
        "-c:a", "flac", *precision, "-compression_level", "5", "-f", "flac", str(target),
    ]


def _encode_pcm_file_to_flac(app_dir: Path, ffmpeg_bin: str, pcm_path: Path, out_tmp: Path, sr: int,
                             depth: int = 16) -> None:
    proc = subprocess.Popen(
        _flac_command(ffmpeg_bin, str(pcm_path), out_tmp, sr, depth),
        env=backends.runtime_tmp_env(app_dir)[0],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    err_buf, err_thr = _start_stderr_drain(proc.stderr)
    try:
        rc = proc.wait(timeout=300)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        err_thr.join(timeout=2)
        raise ArrangementRenderError("render.ffmpeg_failed", "FFmpeg FLAC encode timed out") from None
    err_thr.join(timeout=2)
    if rc != 0:
        raise ArrangementRenderError(
            "render.ffmpeg_failed",
            f"FFmpeg FLAC encode failed: {err_buf.decode('utf-8', 'replace')[:300]}",
        )


def _cleanup_job_files(jobs_dir: Path, job_id: str) -> None:
    for suffix in (".meta.json", ".meta.tmp", ".state.bin", ".pcm.part", ".wav.part"):
        (jobs_dir / f"{job_id}{suffix}").unlink(missing_ok=True)
    for st_file in jobs_dir.glob(f"{job_id}.state-*"):
        st_file.unlink(missing_ok=True)


def _validate_job_id(raw: Any) -> str:
    jid = str(raw or "").strip()
    if not jid or len(jid) > 64 or not all(ch.isalnum() or ch in "_-" for ch in jid):
        raise ArrangementRenderError("render.bad_field", "Invalid job_id")
    return jid


def _bounded_arg(args: dict, key: str, default: float, maximum: float) -> float:
    value = args.get(key, default)
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ArrangementRenderError("render.bad_field", f"{key} must be a finite number")
    return max(0.0, min(maximum, float(value)))


def _level_arg(args: dict, key: str, low: float, high: float, default: float | None) -> float | None:
    """Read a decibel setting. A level outside the range is an error, never silently moved."""
    value = args.get(key)
    if value is None:
        return default
    if type(value) not in (int, float) or not low <= value <= high:
        raise ArrangementRenderError("render.bad_field", f"{key} must be between {low:g} and {high:g}")
    return float(value)


def _flag_arg(args: dict, key: str, default: bool) -> bool:
    value = args.get(key, default)
    if type(value) is not bool:
        raise ArrangementRenderError("render.bad_field", f"{key} must be true or false")
    return value


def _master_options(args: dict) -> dict[str, Any]:
    """Validate the settings of the master stage, in a form that a render job can store."""
    return {
        "true_peak_ceiling_dbtp": _level_arg(args, "true_peak_ceiling_dbtp", -24, 0, -1.0),
        "target_lufs": _level_arg(args, "target_lufs", -36, -4, None),
        "dither": _flag_arg(args, "dither", True),
        "bypass_master_limiter": _flag_arg(args, "bypass_master_limiter", False),
        "strict_midi_engine": _flag_arg(args, "strict_midi_engine", False),
    }


_MASTER_KNEE = 10 ** (-1.5 / 20)
_MASTER_WIDTH = 10 ** (-0.3 / 20) - _MASTER_KNEE


def _safe_level(value: Any, low: float, high: float, default: float) -> float:
    if type(value) not in (int, float) or (isinstance(value, float) and not math.isfinite(value)):
        return default
    return float(max(low, min(high, value)))


def _master_limit(x: float) -> float:
    """The live engine's memoryless soft clip. Renders use _TruePeakLimiter instead."""
    if not math.isfinite(x):
        return 0.0
    # Unity slope at the knee, asymptotic to the ceiling.
    excess = abs(x) - _MASTER_KNEE
    if excess <= 0:
        return x
    return math.copysign(_MASTER_KNEE + excess / math.sqrt(1 + (excess / _MASTER_WIDTH) ** 2), x)


def _sinc_taps(half: int, fraction: float, window: Any) -> tuple[float, ...]:
    """Interpolate at `fraction` of the way from tap half - 1 to tap half, normalized at DC."""
    taps = []
    for k in range(1 - half, half + 1):
        x = math.pi * (k - fraction)
        taps.append(window((k - fraction) / half) * math.sin(x) / x)
    total = sum(taps)
    return tuple(t / total for t in taps)


_TP_HALF = 16
# Meters differ in filter length, and near Nyquist a long filter can read lower than a short one
# as well as higher. Detect with a sharp 32-tap kernel and a common 16-tap Blackman kernel.
_TP_LONG = tuple(_sinc_taps(_TP_HALF, f, lambda u: 0.42 + 0.5 * math.cos(math.pi * u) + 0.08 * math.cos(math.tau * u))
                 for f in (0.25, 0.5, 0.75))
_TP_SHORT = tuple(_sinc_taps(8, f, lambda u: 0.42 + 0.5 * math.cos(math.pi * u) + 0.08 * math.cos(math.tau * u))
                  for f in (0.25, 0.5, 0.75))
_TP_MAX_RISE = max(sum(map(abs, taps)) for taps in _TP_LONG + _TP_SHORT)


def _true_peaks(samples: Any) -> Any:
    """4x oversampled peak from each frame to the next. Frame i needs 15 frames before and 16 after."""
    count = len(samples) - 2 * _TP_HALF + 1
    if _np is not None:
        peaks = abs(samples[_TP_HALF - 1:_TP_HALF - 1 + count])
        for source, bank in ((samples, _TP_LONG), (samples[8:-8], _TP_SHORT)):
            for taps in bank:
                _np.maximum(peaks, abs(_np.convolve(source, taps[::-1], "valid")), out=peaks)
        return peaks
    peaks = []
    dot = math.sumprod
    for i in range(count):
        span = samples[i:i + 32]
        inner = span[8:24]
        peaks.append(max(abs(span[15]), *(abs(dot(span, taps)) for taps in _TP_LONG),
                         *(abs(dot(inner, taps)) for taps in _TP_SHORT)))
    return peaks


def _sliding_max(values: Any, size: int) -> Any:
    """Maximum of every `size` consecutive values."""
    if _np is not None:
        width = 1
        while 2 * width <= size:
            values = _np.maximum(values[width:], values[:-width])
            width *= 2
        rest = size - width
        return _np.maximum(values[rest:], values[:-rest]) if rest else values
    out, window = [], deque()
    for i, value in enumerate(values):
        while window and values[window[-1]] <= value:
            window.pop()
        window.append(i)
        if window[0] <= i - size:
            window.popleft()
        if i >= size - 1:
            out.append(values[window[0]])
    return out


def _box_mean(values: Any, size: int) -> Any:
    """Mean of every `size` consecutive nonnegative values. A zero window gives exactly zero."""
    if _np is not None:
        total = _np.concatenate(([0.0], _np.cumsum(values)))
        return _np.maximum(0.0, total[size:] - total[:-size]) / size
    total = [0.0, *accumulate(values)]
    return [max(0.0, b - a) / size for a, b in zip(total, total[size:])]


def _zeros(n: int) -> Any:
    return _np.zeros(n) if _np is not None else [0.0] * n


def _join(*parts: Any) -> Any:
    return _np.concatenate(parts) if _np is not None else [x for part in parts for x in part]


def _stored(samples: Any) -> list[float]:
    return list(map(float, samples))


def _loaded(samples: list[float]) -> Any:
    return _np.array(samples, dtype=_np.float64) if _np is not None else list(samples)


class _GainEnvelope:
    """Turn the gain reduction that one channel needs at each frame into a smooth envelope.

    A sliding maximum holds every reduction from the lookahead until shortly after the peak, an
    exponential release recovers, and two moving averages make each step a 5 ms S-curve that has
    landed before the peak does.
    """

    HOLD_SECONDS = 0.01  # Half a cycle at 50 Hz, so the gain does not ripple along a bass note
    RELEASE_SECONDS = 0.025

    def __init__(self, sr: int) -> None:
        self.ramp = round(0.0025 * sr)
        self.span = 2 * self.ramp - 1 + 2 * _TP_HALF + round(self.HOLD_SECONDS * sr)
        self.decay = math.exp(-1.0 / (self.RELEASE_SECONDS * sr))
        self.release = 0.0
        self.needs = _zeros(self.span - 1)
        self.smooth = [_zeros(self.ramp - 1), _zeros(self.ramp - 1)]
        self.idle = True

    def snapshot(self) -> dict:
        return {"release": float(self.release), "needs": _stored(self.needs),
                "smooth": [_stored(x) for x in self.smooth], "idle": self.idle}

    def restore(self, state: dict) -> None:
        self.release, self.idle = state["release"], state["idle"]
        self.needs = _loaded(state["needs"])
        self.smooth = [_loaded(x) for x in state["smooth"]]

    def process(self, needs: Any, count: int) -> Any:
        """Return the envelope for the next count frames, or None while the gain stays at one."""
        if needs is None:
            if self.idle:
                return None
            needs = _zeros(count)
        needs = _join(self.needs, needs)
        self.needs = needs[count:]
        envelope = self._released(_sliding_max(needs, self.span))
        for i, previous in enumerate(self.smooth):
            envelope = _join(previous, envelope)
            self.smooth[i] = envelope[count:]
            envelope = _box_mean(envelope, self.ramp)
        self.idle = not (self.release or any(map(any, (self.needs, *self.smooth))))
        return envelope

    def _released(self, held: Any) -> Any:
        """Follow rises at once and decay between them. -120 dB counts as fully released."""
        value = self.release
        if _np is not None:
            powers = _release_powers(self.decay, len(held))[1:]
            out = _np.maximum(_np.maximum.accumulate(held / powers), value) * powers
            out = _np.maximum(out, held)
            out[out < 1e-6] = 0.0
            self.release = float(out[-1])
            return out
        out = []
        for target in held:
            value = max(target, value * self.decay)
            if value < 1e-6:
                value = 0.0
            out.append(value)
        self.release = value
        return out


class _TruePeakLimiter:
    """Streaming stereo lookahead brickwall limiter for 4x oversampled true peaks.

    A channel that stays below the ceiling passes through bit for bit, whatever the other one
    does. Channels that both exceed it share the larger reduction, which keeps the image still.

    Output is aligned with the input. Frames before `start` (a silent pre-roll) are not returned,
    and the stream ends at `end`. Blocks have a fixed size, so the result does not depend on how
    the caller divides the audio.
    """

    BLOCK = 4096
    LINK = 4.0  # How far the louder channel can raise the other's reduction, as a ratio

    def __init__(self, sr: int, ceiling_db: float, start: int, end: int) -> None:
        # The margin covers PCM rounding and dither.
        self.ceiling = 10.0 ** ((ceiling_db - 0.05) / 20.0)
        self.start, self.end = start, end
        self.envelopes = [_GainEnvelope(sr), _GainEnvelope(sr)]
        self.delay = 2 * (self.envelopes[0].ramp - 1) + 2 * _TP_HALF
        self.position = 0
        self.pending = [_zeros(0), _zeros(0)]
        self.history = [_zeros(self.delay), _zeros(self.delay)]

    def snapshot(self) -> dict:
        return {"position": self.position, "pending": [_stored(x) for x in self.pending],
                "history": [_stored(x) for x in self.history],
                "envelopes": [envelope.snapshot() for envelope in self.envelopes]}

    def restore(self, state: dict) -> None:
        self.position = state["position"]
        self.pending = [_loaded(x) for x in state["pending"]]
        self.history = [_loaded(x) for x in state["history"]]
        for envelope, saved in zip(self.envelopes, state["envelopes"], strict=True):
            envelope.restore(saved)

    def process(self, left: Any, right: Any, final: bool = False) -> tuple[Any, Any]:
        """Accept any number of frames and return the ones whose gain is settled."""
        self.pending = [_join(p, x) for p, x in zip(self.pending, (left, right))]
        out = []
        while len(self.pending[0]) >= self.BLOCK or (final and self.position - self.delay < self.end):
            block = [p[:self.BLOCK] for p in self.pending]
            self.pending = [p[self.BLOCK:] for p in self.pending]
            out.append(self._block([_join(b, _zeros(self.BLOCK - len(b))) for b in block]))
        if not out:
            return _zeros(0), _zeros(0)
        left, right = (_join(*channel) for channel in zip(*out))
        return left, right

    def _block(self, block: list) -> list:
        first = self.position - self.delay
        self.position += self.BLOCK
        joined = [_join(h, x) for h, x in zip(self.history, block)]
        self.history = [x[self.BLOCK:] for x in joined]
        lo, hi = (min(self.BLOCK, max(0, edge - first)) for edge in (self.start, self.end))
        needs = [self._needs(x[self.delay - 2 * _TP_HALF + 1:], first + self.delay - _TP_HALF) for x in joined]
        if needs[0] is not None and needs[1] is not None:
            needs = [self._linked(needs[0], needs[1]), self._linked(needs[1], needs[0])]
        out = []
        for samples, envelope, need in zip(joined, self.envelopes, needs):
            samples = samples[lo:hi]
            reduction = envelope.process(need, self.BLOCK)
            if reduction is not None:
                reduction = reduction[lo:hi]
                samples = (samples * (1.0 - reduction) if _np is not None
                           else [x * (1.0 - r) for x, r in zip(samples, reduction)])
            out.append(samples)
        return out

    def _linked(self, own: Any, other: Any) -> Any:
        if _np is not None:
            return _np.maximum(own, _np.minimum(other, self.LINK * own))
        return [max(a, min(b, self.LINK * a)) for a, b in zip(own, other)]

    def _needs(self, samples: Any, first: int) -> Any:
        """Gain reduction needed at frames first.., or None when nothing reaches the ceiling."""
        limit = self.ceiling
        loudest = float(abs(samples).max()) if _np is not None else max(map(abs, samples))
        if loudest * _TP_MAX_RISE <= limit:
            return None
        peaks = _true_peaks(samples)
        for edge, before in ((self.start, True), (self.end, False)):
            self._edge_peaks(samples, peaks, edge - first + _TP_HALF - 1, before)
        if _np is not None:
            return 1.0 - limit / _np.maximum(peaks, limit)
        return [1.0 - limit / max(p, limit) for p in peaks]

    @staticmethod
    def _edge_peaks(samples: Any, peaks: Any, edge: int, before: bool) -> None:
        """Raise the peaks beside a file edge to what a player or meter sees there.

        Nothing outside the file reaches it. It may assume silence or hold the edge sample.
        """
        n = len(samples)
        if not 0 < edge < n:
            return
        reach = 2 * _TP_HALF
        lo, hi = max(0, edge - reach), min(n, edge + reach)
        if hi - lo < reach:
            return
        for hold in (0.0, 1.0):
            span = samples[lo:hi].copy() if _np is not None else list(samples[lo:hi])
            outside = range(edge - lo) if before else range(edge - lo, hi - lo)
            fill = hold * samples[edge if before else edge - 1]
            for i in outside:
                span[i] = fill
            for i, peak in enumerate(_true_peaks(span), lo):
                frame = i + _TP_HALF - 1
                if frame >= edge - 1 if before else frame < edge:
                    peaks[i] = max(peaks[i], peak)


@lru_cache(maxsize=4)
def _release_powers(decay: float, count: int) -> Any:
    return decay ** _np.arange(count + 1, dtype=_np.float64)


class _Loudness:
    """BS.1770 gated programme loudness of a stereo stream, from 100 ms energies."""

    def __init__(self, sr: int) -> None:
        self.coeffs = audio_meter._k_coefficients(sr)
        self.hop = round(sr / 10)
        self.states = [[0.0] * 4, [0.0] * 4]
        self.partial = []
        self.hops = []
        self.peak = 0.0

    def snapshot(self) -> dict:
        return {"states": self.states, "partial": list(map(float, self.partial)), "hops": self.hops,
                "peak": self.peak}

    def restore(self, state: dict) -> None:
        self.states, self.partial, self.hops = state["states"], state["partial"], state["hops"]
        self.peak = state.get("peak", 0.0)

    def add(self, left: Any, right: Any) -> None:
        energy = None
        for ch, samples in enumerate((left, right)):
            peak = float(abs(samples).max()) if _np is not None else max(map(abs, samples))
            self.peak = max(self.peak, peak)
            weighted = self._weight(samples, self.states[ch])
            if _np is not None:
                square = weighted * weighted
                energy = square if energy is None else energy + square
            else:
                energy = [x * x for x in weighted] if energy is None else [e + x * x for e, x in zip(energy, weighted)]
        energy = [*self.partial, *energy] if _np is None else _np.concatenate((self.partial, energy))
        whole = len(energy) // self.hop * self.hop
        for i in range(0, whole, self.hop):
            self.hops.append(math.fsum(energy[i:i + self.hop]))
        self.partial = energy[whole:]

    def _weight(self, samples: Any, state: list[float]) -> Any:
        b0, b1, b2, a1, a2, r1, r2 = self.coeffs
        if _np is not None and _scipy_lfilter is not None:
            shelved, state[:2] = _scipy_lfilter((b0, b1, b2), (1.0, a1, a2), samples, zi=_np.array(state[:2]))
            out, state[2:] = _scipy_lfilter((1.0, -2.0, 1.0), (1.0, r1, r2), shelved, zi=_np.array(state[2:]))
            state[:] = map(float, state)
            return out
        s1, s2, h1, h2 = state
        out = []
        for x in samples:
            y = b0 * x + s1
            s1, s2 = b1 * x - a1 * y + s2, b2 * x - a2 * y
            z = y + h1
            h1, h2 = h2 - 2 * y - r1 * z, y - r2 * z
            out.append(z)
        state[:] = s1, s2, h1, h2
        return out if _np is None else _np.array(out)

    def integrated(self) -> float | None:
        """LUFS over overlapping 400 ms blocks, or None when everything is below the gate."""
        hops = self.hops
        blocks = [sum(hops[i:i + 4]) / (4 * self.hop) for i in range(len(hops) - 3)]
        if not blocks:
            frames = len(hops) * self.hop + len(self.partial)
            blocks = [(sum(hops) + math.fsum(self.partial)) / max(1, frames)]
        audible = [b for b in blocks if b > 10 ** ((-70 + 0.691) / 10)]
        if not audible:
            return None
        gate = sum(audible) / len(audible) * 0.1
        gated = [b for b in audible if b > gate]
        return -0.691 + 10 * math.log10(sum(gated) / len(gated))


class _OutputMeter(_Loudness):
    """Measure the exact PCM sent to WAV or FLAC, including rounding and dither."""

    def __init__(self, sr: int) -> None:
        super().__init__(sr)
        self.history = [[], []]

    def snapshot(self) -> dict:
        return dict(super().snapshot(), history=self.history)

    def restore(self, state: dict) -> None:
        super().restore(state)
        self.history = state["history"]

    def add_pcm(self, raw: bytes, width: int, final: bool) -> None:
        if not raw:
            return
        if width == 4:
            channels = audio_meter.decode_float_stereo(raw, width, 2)
        else:
            channels = _decode_pcm(raw, width, 2)
        if _np is not None:
            channels = tuple(_np.asarray(x, dtype=_np.float64) for x in channels)
        self.add(*channels)
        # Match audio_meter's 4x interpolation, holding only the file edges.
        # Carry the last 15 samples through chunk boundaries and checkpoints.
        for ch, samples in enumerate(channels):
            before = self.history[ch] or [samples[0]] * 7
            after = [samples[-1]] * 7 if final else []
            buf = _join(before, samples, after)
            self.history[ch] = _stored(buf[-15:])
            if len(buf) < 16:
                continue
            if _np is not None:
                for taps in audio_meter._PHASES:
                    self.peak = max(self.peak, float(abs(_np.convolve(buf, taps[::-1], "valid")).max()))
            else:
                for i in range(len(buf) - 15):
                    span = buf[i:i + 16]
                    for taps in audio_meter._PHASES:
                        self.peak = max(self.peak, abs(math.sumprod(span, taps)))

    def result(self) -> dict:
        level = self.integrated()
        return {
            "final_integrated_lufs": round(level, 2) if level is not None else -70.0,
            "final_true_peak_dbtp": round(20 * math.log10(max(audio_meter.SILENCE_LINEAR, self.peak)), 2),
        }


@lru_cache(maxsize=2)
def _dither_table(sr: int) -> tuple[array, array]:
    """Two channels of triangular noise of up to 1 LSB either way, repeating every 0.625 s.

    The noise depends only on the timeline frame, so resumed and sliced renders match whole ones.
    The period is 2.5 beats at 120 BPM, so shifting a part there by that much keeps its samples.
    """
    rng = random.Random(0x5250DF)
    size = round(0.625 * sr)
    return tuple(array("d", (rng.random() - rng.random() for _ in range(size))) for _ in range(2))


class _MasterStage:
    """Scale, limit, dither and encode the mix, and keep the level statistics of the result.

    `written` counts encoded frames. It trails the input while the limiter looks ahead.

    Dither keeps to the peak of each 5 ms block of a loud passage, so it never lifts the audio
    a step past the ceiling that a limiter gave it. Those blocks are counted from tick 0.
    """

    _STATE = ("gain", "written", "peak", "energy", "clipped", "overloads", "input_peak")

    def __init__(self, sr: int, depth: int, gain: float, start: int,
                 limiter: _TruePeakLimiter | None, dither: bool) -> None:
        self.width = depth // 8
        self.gain, self.start, self.limiter = gain, start, limiter
        self.noise = _dither_table(sr) if dither and depth == 16 else None
        self.block = sr // 200
        self.held = [_zeros(0), _zeros(0)]
        self.written = self.clipped = self.overloads = 0
        self.peak = self.energy = self.input_peak = 0.0

    def snapshot(self) -> dict:
        state = {name: getattr(self, name) for name in self._STATE}
        return dict(state, held=[_stored(x) for x in self.held], limiter=self.limiter and self.limiter.snapshot())

    def restore(self, state: dict) -> None:
        for name in self._STATE:
            setattr(self, name, state[name])
        self.held = [_loaded(x) for x in state["held"]]
        if self.limiter:
            self.limiter.restore(state["limiter"])

    def _scaled(self, left: Any, right: Any) -> tuple[Any, Any]:
        if _np is not None:
            return tuple(_np.nan_to_num(x * self.gain, nan=0.0, posinf=0.0, neginf=0.0) for x in (left, right))
        return tuple([y if math.isfinite(y := x * self.gain) else 0.0 for x in samples] for samples in (left, right))

    def preroll(self, left: Any, right: Any) -> None:
        """Settle the limiter on audio before the render starts."""
        if self.limiter:
            self.limiter.process(*self._scaled(left, right))

    def process(self, left: Any, right: Any, final: bool) -> bytes:
        channels = self._scaled(left, right)
        for samples in channels:
            if _np is not None:
                level = abs(samples)
                self.input_peak = max(self.input_peak, float(level.max()))
                self.overloads += int((level > 1.0).sum())
            else:
                self.input_peak = max(self.input_peak, max(map(abs, samples)))
                self.overloads += sum(abs(x) > 1.0 for x in samples)
        if self.limiter:
            channels = self.limiter.process(*channels, final=final)
        if self.noise:
            # Wait for the rest of a dither block, so that its peak does not depend on chunk sizes.
            channels = [_join(h, x) for h, x in zip(self.held, channels)]
            ready = len(channels[0])
            if not final:
                ready = max(0, ready - (self.start + self.written + ready) % self.block)
            self.held = [x[ready:] for x in channels]
            channels = [x[:ready] for x in channels]
        if not len(channels[0]):
            return b""
        frame = self.start + self.written
        self.written += len(channels[0])
        return self._encode_np(channels, frame) if _np is not None else self._encode(channels, frame)

    def _encode_np(self, channels: Any, frame: int) -> bytes:
        out = _np.column_stack(channels)
        if self.width < 4:
            _np.clip(out, -1.0, 1.0, out=out)
        level = abs(out)
        self.peak = max(self.peak, float(level.max()))
        self.energy += float((out * out).sum())
        if self.width == 4:
            self.clipped += int((level > 1.0).sum())
            return out.astype("<f4").tobytes()
        top = (1 << (8 * self.width - 1)) - 1
        scaled = out * top
        limit = top
        if self.noise:
            index = _np.arange(frame, frame + len(out)) % len(self.noise[0])
            noise = _np.column_stack([_np.asarray(table)[index] for table in self.noise])
            mono = abs(out[:, 0] - out[:, 1]) < 1e-9
            noise[mono, 1] = noise[mono, 0]
            steps = out * 32768.0
            noise[abs(steps - _np.rint(steps)) < 1e-6] = 0.0
            scaled += noise
            block = _np.arange(frame, frame + len(out)) // self.block
            crest = _np.rint(_np.maximum.reduceat(level, _np.flatnonzero(_np.diff(block, prepend=-1))) * top)
            limit = _np.where(crest < 256, top, crest)[block - block[0]]
        pcm = _np.clip(_np.rint(scaled), -limit, limit).astype("<i2" if self.width == 2 else "<i4")
        self.clipped += int((abs(pcm.astype(_np.int64)) >= top).sum())
        if self.width == 3:
            pcm = pcm.view(_np.uint8).reshape(-1, 4)[:, :3]
        return pcm.tobytes()

    def _encode(self, channels: Any, frame: int) -> bytes:
        out = [x for pair in zip(*channels) for x in pair]
        if self.width < 4:
            out = [max(-1.0, min(1.0, x)) for x in out]
        self.peak = max(self.peak, max(map(abs, out)))
        self.energy += math.fsum(x * x for x in out)
        if self.width == 4:
            self.clipped += sum(abs(x) > 1.0 for x in out)
            packed = array("f", out)
        else:
            top = (1 << (8 * self.width - 1)) - 1
            packed = array("h" if self.width == 2 else "i")
            limits, block_end = (top, top), 0
            for i in range(0, len(out), 2):
                if self.noise and i >= block_end:
                    block_end = i + 2 * (self.block - (frame + i // 2) % self.block)
                    crests = (round(max(map(abs, out[j:block_end:2])) * top) for j in (i, i + 1))
                    limits = [top if crest < 256 else crest for crest in crests]
                left, right = out[i], out[i + 1]
                noise_l = noise_r = 0.0
                if self.noise:
                    index = (frame + i // 2) % len(self.noise[0])
                    noise_l = self.noise[0][index]
                    noise_r = noise_l if abs(left - right) < 1e-9 else self.noise[1][index]
                for x, noise, limit in zip((left, right), (noise_l, noise_r), limits):
                    # Samples already on the 16-bit grid have no rounding error to hide.
                    if noise and abs(x * 32768.0 - round(x * 32768.0)) < 1e-6:
                        noise = 0.0
                    value = max(-limit, min(limit, round(x * top + noise)))
                    self.clipped += abs(value) >= top
                    packed.append(value)
        if sys.byteorder != "little":
            packed.byteswap()
        raw = packed.tobytes()
        if self.width == 3:
            # Discard each int32 sign-extension byte without per-sample allocations.
            compact = bytearray(len(raw) // 4 * 3)
            for offset in range(3):
                compact[offset::3] = raw[offset::4]
            raw = bytes(compact)
        return raw


@contextmanager
def _job_lock(jobs_dir: Path, jid: str):
    lock = jobs_dir / f"{jid}.lock"
    try:
        # Exclusive creation is atomic across host processes, including on Windows.
        handle = lock.open("xb")
    except FileExistsError:
        raise ArrangementRenderError("render.job_busy", "Render job is already in use") from None
    try:
        with handle:
            yield
    finally:
        lock.unlink(missing_ok=True)


def _frozen(track: dict) -> bool:
    return bool(track.get("frozen") and track.get("frozen_audio_ref_id"))


class _Routing:
    """Compile audio and detector dependencies once, independent of record order.

    A capture is heard alone, straight from its own fader. With through_buses it continues
    along its main output through each parent bus, which then carries nothing else. Sends
    leave that path, because their returns are captured as tracks of their own.

    The Master Bus is not part of these routes, where None stands for the mix. add_master()
    puts it behind them.
    """

    def __init__(self, tracks, capture=None, through_buses=False):
        mains = {"master", *(str(t["id"]).lower() for t in tracks if master.is_master(t))}
        by_id = {str(t["id"]): t for t in tracks if not master.is_master(t)}
        if capture is not None and capture not in by_id:
            raise ArrangementRenderError("render.bad_field", f"Track {capture!r} cannot be printed on its own")
        buses = {k for k, t in by_id.items() if t.get("kind") in ("bus", "aux")}
        self.routes = {k: [] for k in by_id}
        self.keys = {}
        inputs = {k: [] for k in by_id}
        for tid, t in by_id.items():
            dest = str(t.get("output_bus_id") or "")
            if dest and dest not in buses and dest.lower() not in mains:
                raise ArrangementRenderError("render.bad_field", f"Unknown output bus {dest!r}")
            self.routes[tid].append((dest if dest in buses else None, 1.0, False))
            sends = t.get("sends") or []
            if not isinstance(sends, list):
                raise ArrangementRenderError("render.bad_field", f"Invalid sends on {tid!r}")
            for send in sends:
                if not isinstance(send, dict) or not isinstance(send.get("bus_id"), str) or send["bus_id"] not in buses:
                    raise ArrangementRenderError("render.bad_field", f"Invalid send on {tid!r}")
                level = _safe_level(send.get("level"), 0, 1.5, 1.0)
                self.routes[tid].append((send["bus_id"], level, bool(send.get("pre_fader"))))
            for dest, _, _ in self.routes[tid]:
                if dest is not None:
                    inputs[dest].append(tid)
            key = str(t.get("sidechain_source_track_id") or "")
            if key:
                if key not in by_id:
                    raise ArrangementRenderError("render.bad_field", f"Unknown sidechain source {key!r}")
                self.keys[tid] = key

        deps = {k: list(v) for k, v in inputs.items()}
        for tid, key in self.keys.items():
            deps[tid].append(key)
        try:
            order = list(TopologicalSorter(deps).static_order())
        except CycleError as exc:
            raise ArrangementRenderError("render.routing_cycle", "Routing cycle: " + " -> ".join(exc.args[1])) from None

        enabled = {k for k, t in by_id.items() if not (t.get("mute") or t.get("muted"))}
        frozen = {k for k, t in by_id.items() if _frozen(t)}
        if capture is not None:
            enabled.add(capture)
            selected = {capture}
        else:
            selected = {k for k, t in by_id.items() if t.get("solo")} or enabled.copy()
        audible = selected & enabled
        if capture is None:
            # A soloed source still needs its downstream groups and returns.
            for tid in order:
                if tid in audible:
                    audible.update(d for d, _, _ in self.routes[tid] if d in enabled)

        # Explicitly selected buses and detector sources need all of their inputs.
        # A downstream return in solo mode must receive only the soloed feeds.
        full_inputs = set(selected)
        active = audible.copy()
        for tid in reversed(order):
            if tid not in active or tid in frozen:
                continue
            if tid in full_inputs:
                for source in inputs[tid]:
                    if source in enabled:
                        full_inputs.add(source)
                        active.add(source)
            key = self.keys.get(tid)
            if key in enabled:
                active.add(key)
                full_inputs.add(key)
        for tid in active:
            if tid == capture:
                self.routes[tid] = [(None, 1.0, False)]
                continue
            outputs = []
            for dest, level, pre in self.routes[tid]:
                if dest is None:
                    if capture is None and tid in audible:
                        outputs.append((None, level, pre))
                elif dest in active and dest not in frozen and level and (tid in audible or dest in full_inputs):
                    outputs.append((dest, level, pre))
            self.routes[tid] = outputs
        if capture is not None and through_buses:
            self._follow_main_output(by_id, buses, capture, active)
        self.tracks = [by_id[k] for k in order if k in active]
        self.key_sources = {key for k, key in self.keys.items() if k in active and k not in frozen}

    def add_master(self, track):
        """Send the finished mix through the Master Bus."""
        tid = str(track["id"])
        for routes in self.routes.values():
            routes[:] = [(tid if dest is None else dest, level, pre) for dest, level, pre in routes]
        self.routes[tid] = [(None, 1.0, False)]
        self.tracks.append(track)

    def _follow_main_output(self, by_id, buses, capture, active):
        """Let only the capture feed its parent buses.

        The shares of a mix add up to the whole only if these buses are linear, unkeyed and
        without clips. The caller checks that.
        """
        tid = capture
        while tid is not None:
            active.add(tid)
            bus = str(by_id[tid].get("output_bus_id") or "")
            bus = bus if bus in buses else None
            self.routes[tid] = [(bus, 1.0, False)]
            tid = bus


class _EdgeDelay:
    """Hold back one connection between two tracks, because its receiver needs the audio later than others."""

    def __init__(self, frames: int) -> None:
        self.history = _stereo_buffer(frames)

    def active(self) -> bool:
        if _np is not None:
            return any(x.any() for x in self.history)
        return any(map(any, self.history))

    def process(self, left: Any, right: Any) -> tuple[Any, Any]:
        joined = [_join(h, x) for h, x in zip(self.history, (left, right))]
        self.history = [x[len(left):] for x in joined]
        return joined[0][:len(left)], joined[1][:len(left)]

    def snapshot(self) -> list:
        return [_stored(x) for x in self.history]

    def restore(self, state: list) -> None:
        if [len(x) for x in state] != [len(x) for x in self.history]:
            raise ValueError("Delay line length mismatch")
        self.history = [_loaded(x) for x in state]


class _Timing:
    """Work out how far ahead of the mix each track has to run so that all inserts line up.

    `read[t]` is the lead of a track's clips and bus input, and `play[t]` that of its output after
    the inserts. play is a whole number of subblocks, which keeps automation on its usual grid.
    `delays` holds what remains for receivers that need the same output later: the routes of a
    track by position, and the sidechain input of a track under "key".
    """

    def __init__(self, routing: _Routing, chains: dict, frozen) -> None:
        self.read, self.play, self.delays = {}, {}, {}
        receivers: dict[str, list[str]] = {}
        for tid, source in routing.keys.items():
            if tid in chains and tid not in frozen:
                receivers.setdefault(source, []).append(tid)
        for track in reversed(routing.tracks):
            tid = str(track["id"])
            needs = {(tid, i): 0 if dest is None else self.read[dest]
                     for i, (dest, _, _) in enumerate(routing.routes[tid])}
            needs.update({("key", other): self.read[other] - chains[other].key_latency
                          for other in receivers.get(tid, ())})
            lead = math.ceil(max(needs.values(), default=0) / SUBBLOCK_FRAMES) * SUBBLOCK_FRAMES
            self.play[tid], self.read[tid] = lead, lead + chains[tid].latency
            self.delays.update({edge: lead - need for edge, need in needs.items() if need < lead})
        self.longest = max(self.read.values(), default=0)


def _stereo_buffer(size):
    if _np is not None:
        return _np.zeros(size), _np.zeros(size)
    return [0.0] * size, [0.0] * size


def _pan_matrix(pan: float) -> tuple[float, float, float, float]:
    """Return the left>left, right>left, left>right and right>right gains of a StereoPannerNode.

    The center is exactly unity. Panning folds the far channel into the near one with a
    constant-power cosine and sine pair.
    """
    pan = max(-1.0, min(1.0, pan))
    if pan == 0:
        return 1.0, 0.0, 0.0, 1.0
    angle = (pan + 1 if pan < 0 else pan) * math.pi / 2
    if pan < 0:
        return 1.0, math.cos(angle), 0.0, math.sin(angle)
    return math.cos(angle), 0.0, math.sin(angle), 1.0


def _accumulate(dest, left, right, start, end, gain, matrix=(1.0, 0.0, 0.0, 1.0)):
    dl, dr = dest
    ll, rl, lr, rr = (gain * m for m in matrix)
    if _np is not None:
        xl, xr = left[start:end], right[start:end]
        dl[start:end] += xl * ll + xr * rl if rl else xl * ll
        dr[start:end] += xl * lr + xr * rr if lr else xr * rr
    else:
        for i in range(start, end):
            xl, xr = left[i], right[i]
            dl[i] += xl * ll + xr * rl if rl else xl * ll
            dr[i] += xl * lr + xr * rr if lr else xr * rr


def render_arrangement(
    app_dir: Path,
    project: dict[str, Any],
    args: dict[str, Any],
) -> dict[str, Any]:
    """Stream-render a project's audio loops, MIDI tracks, and automation to WAV or FLAC.

    Supports both single-shot rendering (default) and bounded-time resumable multi-step
    jobs (`max_wall_seconds` + `job_id` + `cancel`) with exact DSP state checkpoints.

    Master options in args: `true_peak_ceiling_dbtp` (-1.0), `target_lufs` (off, needs one to
    three measurement passes), `dither` (on, 16-bit only) and `bypass_master_limiter`. `bit_depth` 32 writes a float
    WAV. `strict_midi_engine` refuses to replace FluidSynth with the built-in oscillators.
    """
    renders_dir = _prepare_renders_dir(app_dir)
    jobs_dir = _prepare_jobs_dir(renders_dir)
    resume = bool(args.get("cancel") or str(args.get("job_id") or "").strip())
    jid = None
    if resume:
        jid = _validate_job_id(args.get("job_id"))
    elif args.get("max_wall_seconds") is not None:
        jid = "rjob-" + uuid.uuid4().hex[:12]

    with _job_lock(jobs_dir, jid) if jid else nullcontext():
        job_meta = None
        if resume:
            meta_path = jobs_dir / f"{jid}.meta.json"
            if meta_path.is_file() and not _is_symlink_or_junction(meta_path):
                job_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            pid = str(project["id"])
            rev = int(project["revision"])
            if not isinstance(job_meta, dict) or job_meta.get("project_id") != pid:
                raise ArrangementRenderError("render.job_not_found", f"Render job {jid!r} not found")
            if args.get("cancel"):
                _cleanup_job_files(jobs_dir, jid)
                return {"project_id": pid, "revision": rev, "job_id": jid, "done": False, "cancelled": True}
            if int(job_meta.get("revision", -1)) != rev:
                raise ArrangementRenderError(
                    "render.revision_changed", "Project changed since render job started; restart render",
                )
        return _render(app_dir, project, args, jobs_dir, jid, job_meta)


def render_track(app_dir: Path, project: dict, track_id: str, args: dict, *, pre_fader: bool,
                 through_buses: bool = False) -> dict:
    """Single-shot isolated track tap for freeze, bounce and stem files.

    The tap skips the master limiter. Its "pre_fader_peak" is the peak before integer
    formats clip at full scale. through_buses prints the track's share of the mix.
    """
    jobs = _prepare_jobs_dir(_prepare_renders_dir(app_dir))
    return _render(app_dir, project, args, jobs, None, None, capture=track_id, pre_fader=pre_fader,
                   through_buses=through_buses)


_SAMPLER_CONTROLS = frozenset({
    "velocity_layers", "round_robin", "chromatic", "filter_hz", "filter_q", "drive", "play_mode",
    "attack_s", "hold_s", "decay_s", "sustain", "release_s", "start_s", "end_s",
})


def _named_engine(track: dict) -> str | None:
    """Use the instrument host for advanced sampler pads, even on unassigned racks."""
    instrument = track.get("instrument")
    if isinstance(instrument, dict):
        instrument = instrument.get("engine")
    if isinstance(instrument, str) and instrument:
        return instrument
    if track.get("kind") == "sampler":
        pads = track.get("drum_pads", track.get("pads", []))
        if isinstance(pads, dict):
            pads = pads.values()
        if any(not _SAMPLER_CONTROLS.isdisjoint(p) for p in pads):
            return "sampler"
    return None


def _named_instrument_wav(app_dir: Path, project: dict, track: dict, sr: int, strict: bool) -> Path | None:
    """Play one track through instruments.py, or return None when its engine is not available."""
    try:
        import instruments
        play = instruments.render_instrument_track
    except (ImportError, AttributeError):
        if strict:
            raise ArrangementRenderError("engine.required", "Instrument engines are not installed") from None
        return None
    try:
        return play(app_dir, project, track, project["clips"], project["notes"], sample_rate=sr, strict=strict)
    except (backends.BackendError, midi_render.RenderError) as exc:
        code = "engine.required" if strict else getattr(exc, "code", "engine.failed")
        raise ArrangementRenderError(code, f"Track {track['id']!r}: {exc}") from exc


def _instrument_wav(app_dir: Path, project: dict, track: dict, clips: list[dict], notes: list[dict],
                    sr: int, strict: bool, warnings: list[dict]) -> str | None:
    """Play one track through its instrument. Return the app-relative path, or None for the oscillators."""
    # Routing already settled which tracks sound, so mute and solo no longer apply.
    isolated = dict(project, tracks=[dict(track, mute=False, muted=False, solo=False)], clips=clips, notes=notes)
    play = getattr(midi_render, "render_track_wav", None)
    path, problem = None, "FluidSynth or its SoundFont is not installed"
    engine, midi = _named_engine(track), track.get("kind", "midi") == "midi"
    if engine:
        if engine == "sampler" and not track.get("instrument"):
            isolated["tracks"][0]["instrument"] = {"engine": engine}
        path = _named_instrument_wav(app_dir, isolated, isolated["tracks"][0], sr, strict)
        if path is None and notes:
            warnings.append({"track_id": str(track["id"]), "type": engine, "code": "engine.fallback",
                             "message": f"{engine} is not available. A built-in voice replaces it"})
    if path is None and play is not None and midi:
        try:
            path = play(app_dir, isolated, track["id"], sample_rate=sr, bit_depth=24)
        except (midi_render.RenderError, backends.BackendError, OSError, ValueError) as exc:
            problem = str(exc)
    if path is not None:
        path, root = Path(path).resolve(), app_dir.resolve()
        if not path.is_relative_to(root):
            raise ArrangementRenderError("render.unsafe_path", "Instrument audio escapes the app directory")
        return path.relative_to(root).as_posix()
    if strict and midi and midi_io.parse(midi_io.build(isolated)):
        raise ArrangementRenderError("engine.required", f"Track {track['id']!r} requires FluidSynth: {problem}")
    return None


def _warped_wav(app_dir: Path, path: Path, warp: dict, bpm: float, sr: int) -> Path:
    """Resolve a clip's non-destructive stretch and pitch settings to a cached WAV."""
    if elastic is None:
        raise ArrangementRenderError("warp.unavailable", "This clip is warped, but time-stretching is not installed")
    options = {key: warp[key] for key in ("time_ratio", "pitch_semitones", "fine_cents", "mode",
                                          "formant_preserve", "markers") if warp.get(key) is not None}
    source_bpm = _safe_level(warp.get("source_bpm"), 20, 320, 0.0)
    if "time_ratio" not in options and source_bpm:
        options["time_ratio"] = source_bpm / bpm
    try:
        return Path(elastic.render_warped_wav(app_dir, path, **options, target_sr=sr)[0])
    except (elastic.ElasticError, backends.BackendError, sp.SamplePrepError) as exc:
        raise ArrangementRenderError(exc.code, f"Clip warp failed: {exc}") from exc
    except (TypeError, ValueError, OSError) as exc:
        raise ArrangementRenderError("warp.failed", f"Clip warp failed: {exc}") from exc


def _render(app_dir: Path, project: dict, args: dict, jobs_dir: Path, jid: str | None,
            job_meta: dict | None, *, capture: str | None = None, pre_fader: bool = False,
            through_buses: bool = False) -> dict:
    t_wall_start = time.monotonic()
    pid = str(project["id"])
    rev = int(project["revision"])
    renders_dir = jobs_dir.parent
    max_wall_raw = args.get("max_wall_seconds")
    max_wall_s: float | None = None
    if max_wall_raw is not None:
        if isinstance(max_wall_raw, bool) or not isinstance(max_wall_raw, (int, float)) or not (0.2 <= float(max_wall_raw) <= 540.0):
            raise ArrangementRenderError("render.bad_field", "max_wall_seconds must be between 0.2 and 540")
        max_wall_s = float(max_wall_raw)

    if job_meta is not None:
        fmt = str(job_meta["format"])
        sr = int(job_meta["sample_rate"])
        start_sec = float(job_meta["start_seconds"])
        end_sec = float(job_meta["end_seconds"])
        master_gain_f = float(job_meta["master_gain"])
        target_name = str(job_meta["target_name"])
    else:
        fmt = str(args.get("format") or "wav").strip().lower()
        if fmt not in VALID_FORMATS:
            raise ArrangementRenderError("render.bad_field", f"format must be one of {sorted(VALID_FORMATS)}")
        sr_raw = args.get("sample_rate", 44100)
        if isinstance(sr_raw, bool) or not isinstance(sr_raw, int) or sr_raw not in (44100, 48000):
            raise ArrangementRenderError("render.bad_field", "sample_rate must be 44100 or 48000")
        sr = sr_raw
        master_gain_f = _bounded_arg(args, "master_gain", 0.92, 1.5)
        start_sec = 0.0
        end_sec = 0.0
        target_name = ""

    if job_meta is not None and "options" not in job_meta:
        raise ArrangementRenderError("render.corrupt_job", "Render job comes from an older version; restart render")
    options = job_meta["options"] if job_meta is not None else _master_options(args)
    depth = (job_meta if job_meta is not None else args).get("bit_depth", 16)
    if type(depth) is not int or depth not in (16, 24, 32) or (depth == 32 and fmt != "wav"):
        raise ArrangementRenderError("render.bad_field", "bit_depth must be 16, 24 or 32 (32-bit float requires WAV)")
    width = depth // 8
    frame_bytes = width * 2
    ffmpeg_bin = shutil.which("ffmpeg") if fmt == "flac" else None
    if fmt == "flac" and not ffmpeg_bin:
        raise ArrangementRenderError("render.missing_ffmpeg", "FLAC export requires ffmpeg on PATH (use format='wav' instead)")

    tracks = list(project.get("tracks") or [])
    clips = list(project.get("clips") or [])
    notes = list(project.get("notes") or [])
    audio_refs = {str(r["id"]): r for r in (project.get("audio_refs") or []) if isinstance(r, dict) and r.get("id")}
    automation_records = list(project.get("automation") or [])

    routing = _Routing(tracks, capture, through_buses)
    source_tracks = len(routing.tracks)
    # Prints for freezing, bouncing and stems are taken before the Master Bus.
    master_bus = master.find(tracks) if capture is None else None
    master_tid = None
    if master_bus is not None:
        master_tid = str(master_bus["id"])
        routing.add_master(master_bus)
        if job_meta is None and args.get("true_peak_ceiling_dbtp") is None:
            # The last limiter of the Master Bus also sets the final ceiling.
            requested = master.ceiling(master_bus)
            if requested is not None:
                options["true_peak_ceiling_dbtp"] = requested
    active_tracks = routing.tracks
    frozen = {str(t["id"]): t for t in active_tracks if _frozen(t) and str(t["id"]) != master_tid}
    active_track_ids = {str(t["id"]) for t in active_tracks}
    clock = _Clock(project, sr)
    bpm = clock.bpm
    slowest_bpm = min(event["bpm"] for event in clock.tempo.tempo_events()) if clock.tempo else bpm

    # Index active unmuted clips & MIDI clips with exact placement + loop metadata
    active_clips_by_id: dict[str, dict[str, Any]] = {}
    audio_clips_by_track: dict[str, list[dict[str, Any]]] = {}
    notes_by_clip: dict[str, list[dict[str, Any]]] = {}
    note_ends: dict[str, int] = {}
    max_tick = 0

    for c in clips:
        if not isinstance(c, dict) or not c.get("id"):
            continue
        tid = str(c.get("track_id") or "")
        if tid not in active_track_ids or tid in frozen or c.get("mute") or c.get("muted"):
            continue
        cid = str(c["id"])
        active_clips_by_id[cid] = c
        c_start = int(c.get("start_tick") or 0)
        c_len = int(c.get("length_ticks") or 0)
        if c_start + c_len > max_tick:
            max_tick = c_start + c_len
        aid = c.get("audio_ref_id")
        if aid and str(aid) in audio_refs:
            audio_clips_by_track.setdefault(tid, []).append(c)

    for n in notes:
        if not isinstance(n, dict) or n.get("mute") or n.get("muted"):
            continue
        cid = str(n.get("clip_id") or "")
        clip = active_clips_by_id.get(cid)
        if clip is None:
            continue
        rel_start = max(0, int(n.get("start_tick") or 0))
        n_len = max(1, int(n.get("length_ticks") or 120))
        # Skips must not shorten an inferred clip or change the spacing of loop repeats.
        note_ends[cid] = max(note_ends.get(cid, 0), rel_start + n_len)
        if not midi_io.note_triggers(n):
            continue
        midi = max(0, min(127, int(n.get("pitch", 60))))
        velocity = max(0.0, min(1.0, float(n.get("velocity", 90)) / 127.0))
        freq = 440.0 * (2.0 ** ((midi - 69) / 12.0))
        notes_by_clip.setdefault(cid, []).append({
            "start_tick": rel_start,
            "length_ticks": n_len,
            "pitch": midi,
            "velocity": velocity,
            "vel_amp": velocity * 0.28,
            "freq": freq,
        })

    midi_clips_by_track: dict[str, list[dict[str, Any]]] = {}
    for cid, max_note_end in note_ends.items():
        clip = active_clips_by_id[cid]
        tid = str(clip["track_id"])
        c_start = max(0, int(clip.get("start_tick") or 0))
        c_len = int(clip.get("length_ticks") or 0)
        offset = max(0, int(clip.get("offset_ticks") or 0))
        c_end = c_start + (c_len if c_len > 0 else max(0, max_note_end - offset))
        if c_end > max_tick:
            max_tick = c_end
        if cid not in notes_by_clip:
            continue
        loop_on = bool(clip.get("loop_enabled", False))
        raw_loop = clip.get("loop_length_ticks")
        if raw_loop and int(raw_loop) > 0:
            loop_ticks = int(raw_loop)
        else:
            loop_ticks = midi_io.inferred_loop_ticks(c_start, max_note_end, clock.timeline)
        midi_clips_by_track.setdefault(tid, []).append({
            "start_tick": c_start,
            "end_tick": c_end,
            "offset_ticks": offset,
            "loop_enabled": loop_on,
            "loop_ticks": loop_ticks,
            "notes": notes_by_clip[cid],
        })

    for tid, track in frozen.items():
        aid = str(track["frozen_audio_ref_id"])
        ref = audio_refs.get(aid)
        if not ref or not ref.get("relative_path"):
            raise ArrangementRenderError("sample.not_found", f"Missing frozen audio reference {aid!r}")
        length = int(ref.get("length_ticks") or 0)
        if not length:
            source = _WavSource(_source_path(app_dir, ref["relative_path"]), sr, False, None, None)
            length = max(1, round(clock.tick(source.length)))
        audio_clips_by_track[tid] = [{"audio_ref_id": aid, "length_ticks": length}]
        max_tick = max(max_tick, length)

    if max_tick <= 0 and not (capture and args.get("end_seconds")):
        raise ArrangementRenderError("render.empty_project", "Project has no active audio clips or MIDI notes to render")

    project_duration_s = clock.seconds(max_tick)
    if job_meta is None:
        start_s = args.get("start_seconds", 0.0)
        tail = _bounded_arg(args, "tail_seconds", 0.0, 12.0)
        end_s = args.get("end_seconds", project_duration_s + tail)
        if isinstance(start_s, bool) or not isinstance(start_s, (int, float)) or float(start_s) < 0.0:
            raise ArrangementRenderError("render.bad_field", "start_seconds must be >= 0")
        if isinstance(end_s, bool) or not isinstance(end_s, (int, float)) or float(end_s) <= 0.0:
            raise ArrangementRenderError("render.bad_field", "end_seconds must be > 0")
        start_sec = float(start_s)
        end_sec = float(end_s)
        if end_sec <= start_sec:
            raise ArrangementRenderError("render.bad_field", "end_seconds must be greater than start_seconds")
        render_duration_s = end_sec - start_sec
        # Validate ceiling BEFORE any clamping!
        if render_duration_s > MAX_ARRANGEMENT_SECONDS + 1e-6:
            raise ArrangementRenderError(
                "render.too_long",
                f"Render span ({render_duration_s:.2f}s) exceeds {MAX_ARRANGEMENT_SECONDS:.0f}s (4 hours)",
            )
        full_project_frames = max(1, int(round(project_duration_s * sr)))
        req_start_f = int(round(start_sec * sr))
        req_total_f = max(1, int(round(render_duration_s * sr)))
        req_end_f = req_start_f + req_total_f
        is_slice = (req_start_f != 0) or (req_end_f != full_project_frames)
        if args.get("output_name"):
            raw_label = str(args["output_name"]).strip()[:80]
        else:
            gain_tag = "" if abs(master_gain_f - 0.92) < 1e-4 else f"-g{int(round(master_gain_f * 100))}"
            if is_slice:
                raw_label = f"{pid}-r{rev}-slice-f{req_start_f}-f{req_end_f}-{sr}hz{gain_tag}"
            else:
                raw_label = f"{pid}-r{rev}-arrangement-{sr}hz{gain_tag}"
            # Renders of one revision with different settings must not replace each other.
            raw_label += {16: "", 24: "-24bit", 32: "-32float"}[depth]
            if options["target_lufs"] is not None:
                raw_label += f"{options['target_lufs']:g}lufs"
            if options["bypass_master_limiter"]:
                raw_label += "-unlimited"
            elif options["true_peak_ceiling_dbtp"] != -1:
                raw_label += f"-tp{options['true_peak_ceiling_dbtp']:g}"
            if depth == 16 and not options["dither"]:
                raw_label += "-undithered"
        target_name = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in raw_label).strip("._-") or f"{pid}-r{rev}-mix"
    else:
        render_duration_s = end_sec - start_sec

    total_frames = max(1, int(round(render_duration_s * sr)))
    header_bytes = _wav_header_bytes(width) if fmt == "wav" else 0
    if fmt == "wav" and header_bytes + total_frames * frame_bytes > MAX_RIFF_WAV_BYTES:
        raise ArrangementRenderError(
            "render.wav_limit",
            "Output exceeds 4 GiB RIFF WAV limit; use format='flac' for >5.5-hour renders",
        )

    target_path = renders_dir / f"{target_name}.{fmt}"
    if _is_symlink_or_junction(target_path):
        raise ArrangementRenderError("render.symlink_forbidden", "Render target must not be a symlink")

    start_frame_abs = int(round(start_sec * sr))
    end_frame_abs = start_frame_abs + total_frames
    # BPM-aware pre-roll (covers dotted-eighth dub delay + reverb tails even at 20 BPM!)
    if start_frame_abs > 0:
        preroll_s = max(PREROLL_SECONDS, min(12.0, (60.0 / max(20, slowest_bpm)) * 0.75 * 5.0))
        raw_pre = max(0, start_frame_abs - int(round(preroll_s * sr)))
        preroll_start_abs = (raw_pre // SUBBLOCK_FRAMES) * SUBBLOCK_FRAMES
    else:
        preroll_start_abs = 0

    def _dsp_state(track: dict, frame: int) -> _TrackDspState:
        tid = str(track["id"])
        # A frozen print already contains its inserts and ducking.
        return _TrackDspState(sr, bpm, {} if tid in frozen else track, tid in routing.keys and tid not in frozen,
                              frame, app_dir)

    chains = {str(t["id"]): _dsp_state(t, 0).inserts for t in active_tracks}
    timing = _Timing(routing, chains, frozen)
    warnings = [dict(warning, track_id=tid) for tid, chain in chains.items() for warning in chain.warnings]
    if job_meta is not None:
        warnings = job_meta.get("warnings", warnings)
    del chains
    if preroll_start_abs == 0:
        # Tracks that are read early still have to start with the first frame of the song.
        preroll_start_abs = -math.ceil(timing.longest / SUBBLOCK_FRAMES) * SUBBLOCK_FRAMES
    read_end_abs = end_frame_abs + timing.longest

    # One shared LRU for all decoded variants. Compiled clips retain no PCM.
    sources: dict[tuple, _WavSource] = {}
    pages = max(1, MAX_SAMPLE_CACHE_BYTES // (8 * _WINDOW_FRAMES))
    read_window = lru_cache(maxsize=pages)(_WavSource.window)

    def open_source(path: Path, reverse: bool = False, hp: float | None = None, lp: float | None = None,
                    speed: float = 1.0) -> tuple[_WavSource, Any]:
        key = (path, reverse, hp, lp, speed)
        if key not in sources:
            sources[key] = _WavSource(path, sr, reverse, hp, lp, speed)
        return sources[key], partial(read_window, sources[key])

    # A job keeps the instrument it started with, even if FluidSynth is installed or removed meanwhile.
    instruments = job_meta["instruments"] if job_meta is not None else {}
    if job_meta is None:
        for track in active_tracks:
            tid = str(track["id"])
            kind = track.get("kind", "midi")
            if tid not in midi_clips_by_track or kind != "midi" and not (kind == "sampler" and _named_engine(track)):
                continue
            own_clips = [c for c in active_clips_by_id.values() if str(c["track_id"]) == tid]
            own_ids = {str(c["id"]) for c in own_clips}
            own_notes = [n for n in notes if isinstance(n, dict) and str(n.get("clip_id") or "") in own_ids]
            rel = _instrument_wav(app_dir, project, track, own_clips, own_notes, sr, options["strict_midi_engine"],
                                  warnings)
            if rel is not None:
                instruments[tid] = rel
            elif kind == "sampler" and _named_engine(track):
                # Check if all sounding notes belong to configured pads (e.g. velocity outside layers):
                # keep silent instead of falling through to synthetic drum hits.
                pad_notes = {p.get("note") for p in (track.get("drum_pads") or track.get("pads") or []) if isinstance(p, dict)}
                has_chromatic = any(p.get("chromatic") for p in (track.get("drum_pads") or track.get("pads") or []) if isinstance(p, dict))
                if has_chromatic or (own_notes and all(n.get("pitch") in pad_notes for n in own_notes)):
                    instruments[tid] = ""

    # Pad hits share the seekable WAV cache with clips, but never crossfade
    # with one another. Each hit is a one-shot independent of the MIDI gate.
    for track in active_tracks:
        if track.get("kind") == "sampler" and str(track["id"]) not in instruments:
            _compile_pads(track, midi_clips_by_track.get(str(track["id"]), []), audio_refs, clock, read_end_abs,
                          lambda rel, speed: open_source(_source_path(app_dir, rel), speed=speed))

    lanes_by_track = _precompute_lanes(automation_records)
    for tid in frozen:
        # All pre-fader processing was printed. Pan remains a live fader control.
        lanes = lanes_by_track.get(tid, {})
        lanes_by_track[tid] = {"pan": lanes["pan"]} if "pan" in lanes else {}

    # Compile overlapping audio clips with per-clip reverse + HP/LP filters + rational loop period
    compiled_clips: dict[str, list[dict[str, Any]]] = {}
    for tid, t_clips in audio_clips_by_track.items():
        cc_list = []
        for c in t_clips:
            start_tick = int(c.get("start_tick") or 0)
            length_ticks = int(c.get("length_ticks") or 0)
            c_start_f = clock.frame(start_tick)
            c_len_f = max(1, clock.frames(start_tick, length_ticks))
            if c_start_f + c_len_f <= preroll_start_abs or c_start_f >= read_end_abs:
                continue
            aid = str(c["audio_ref_id"])
            rel = str(audio_refs[aid].get("relative_path") or "").strip()
            if not rel:
                continue
            reverse = bool(c.get("reverse"))
            hp = float(c.get("hp_hz") or 0)
            lp = float(c["lp_hz"]) if c.get("lp_hz") is not None else 20000.0
            hp = round(hp, 1) if hp > 20.5 else None
            lp = round(lp, 1) if lp < 19950.0 else None
            path = _source_path(app_dir, rel)
            warp = c.get("warp")
            if isinstance(warp, dict) and warp.get("enabled"):
                tempo = clock.tempo.bpm_at_tick(start_tick) if clock.tempo else bpm
                path = _warped_wav(app_dir, path, warp, tempo, sr)
            source, window = open_source(path, reverse, hp, lp)
            buf_len = source.length
            loop_enabled = bool(c.get("loop_enabled", False))
            loop_ticks = int(c.get("loop_length_ticks") or 0)
            offset_ticks = int(c.get("offset_ticks") or 0)
            # The source starts where the clip would start without its left trim.
            origin = start_tick - offset_ticks
            if loop_ticks > 0:
                loop_period_f = max(1.0, clock.span(origin, loop_ticks))
            else:
                loop_period_f = float(buf_len)
            offset_f = clock.span(origin, offset_ticks)
            # The editor and live playback also limit each fade to half the clip.
            fade_in, fade_out = (int(c.get(name) or 0) for name in ("fade_in_ticks", "fade_out_ticks"))
            fade_in_f = min(c_len_f // 2, clock.frames(start_tick, fade_in))
            fade_out_f = min(c_len_f // 2, clock.frames(start_tick + length_ticks - fade_out, fade_out))
            gain_lin = 10.0 ** (_safe_level(c.get("gain_db"), -60, 24, 0.0) / 20.0)
            cc_list.append({
                "start": c_start_f,
                "end": c_start_f + c_len_f,
                "len": c_len_f,
                "loop": loop_enabled,
                "loop_period_f": loop_period_f,
                # A bar is rarely a whole number of samples or ticks. Hold the last sample
                # over that rounding gap instead of dropping to silence on every repeat.
                "hold": max(2e-4, 0.5 / clock.ticks_per_sec) * sr,
                "offset_f": offset_f,
                "fade_in": fade_in_f,
                "fade_out": fade_out_f,
                "fade_in_power": 2.0 ** (-2.0 * _safe_level(c.get("fade_in_curve"), -1, 1, 0)),
                "fade_out_power": 2.0 ** (-2.0 * _safe_level(c.get("fade_out_curve"), -1, 1, 0)),
                "gain": gain_lin * _safe_level(audio_refs[aid].get("playback_gain"), 0, 1e6, 1),
                "window": window,
                "buf_len": buf_len,
            })
            if clock.tempo and loop_enabled and loop_ticks > 0:
                cc_list[-1].update(
                    loop_frame=lambda k, t=origin, step=loop_ticks: clock.frame(t + k * step),
                    loop_index=lambda frame, t=origin, step=loop_ticks: math.floor((clock.tick(frame) - t) / step))
        # Overlapping edges always crossfade at equal power. An explicit edge fade there
        # would stack on top of it or dip by 3 dB, so the crossfade replaces that fade.
        cc_list.sort(key=lambda clip: (clip["start"], -clip["end"]))
        for i, earlier in enumerate(cc_list):
            for j in range(i + 1, len(cc_list)):
                later = cc_list[j]
                if later["start"] >= earlier["end"]:
                    break
                overlap = min(earlier["end"], later["end"]) - later["start"]
                # A contained take fades back into the underlying clip at its end.
                contained = later["end"] < earlier["end"]
                span = overlap // 2 if contained else overlap
                offset = later["start"] - earlier["start"]
                earlier.setdefault("crossfades", []).append((offset, offset + span, False))
                later.setdefault("crossfades", []).append((0, span, True))
                later["fade_in"] = 0
                if contained:
                    earlier["crossfades"].append((offset + span, offset + overlap, True))
                    later["crossfades"].append((span, overlap, False))
                    later["fade_out"] = 0
                else:
                    earlier["fade_out"] = 0
        compiled_clips[tid] = cc_list

    for tid, rel in instruments.items():
        if not rel:
            midi_clips_by_track.pop(tid, None)
            continue
        # The print starts at tick 0 and holds every note of the track, before its inserts and fader.
        source, window = open_source(app_dir / rel)
        compiled_clips.setdefault(tid, []).append({
            "start": 0, "end": source.length, "len": source.length, "loop": False, "loop_period_f": source.length,
            "offset_f": 0, "fade_in": 0, "fade_out": 0, "gain": 1.0, "window": window, "buf_len": source.length,
        })
        del midi_clips_by_track[tid]

    # Build track metadata + continuous DSP state
    track_meta: dict[str, dict[str, Any]] = {}
    dsp_states: dict[str, _TrackDspState] = {}
    ordered_tids: list[str] = []
    for t in active_tracks:
        tid = str(t["id"])
        ordered_tids.append(tid)
        track_meta[tid] = {
            "track": t,
            "base_gain": _safe_level(t.get("gain"), 0, 4,
                                     1.0 if tid == master_tid or t.get("kind") in ("bus", "aux") else 0.8),
            "base_pan": _safe_level(t.get("pan"), -1, 1, 0.0),
        }

    edge_delays: dict[tuple, _EdgeDelay] = {}

    def _reset_dsp() -> None:
        for t in active_tracks:
            tid = str(t["id"])
            dsp_states[tid] = _dsp_state(t, preroll_start_abs + timing.read[tid])
        edge_delays.update({edge: _EdgeDelay(frames) for edge, frames in timing.delays.items()})

    chunk_frames_cap = max(SUBBLOCK_FRAMES, int(round(CHUNK_SECONDS * sr)) // SUBBLOCK_FRAMES * SUBBLOCK_FRAMES)
    beat_frames = (60.0 / float(bpm)) * sr

    # With a Master Bus the master gain comes before its inserts, as it does in live playback.
    input_gain = master_gain_f if master_tid is not None else 1.0
    stage_gain = 1.0 if master_tid is not None else master_gain_f

    # Helper to process one timeline-aligned chunk [mix_f0, mix_f0 + cf)
    def _process_chunk(mix_f0: int, cf: int) -> tuple[Any, Any]:
        mix = _stereo_buffer(cf)
        pending = {}
        detectors = {}
        for t in active_tracks:
            tid = str(t["id"])
            t_clips = compiled_clips.get(tid) or []
            t_midi = midi_clips_by_track.get(tid) or []
            t_lanes = lanes_by_track.get(tid) or {}
            meta = track_meta[tid]
            state = dsp_states[tid]
            # Clips and inputs are read at read_f0. The inserts then bring the audio to abs_f0.
            read_f0, abs_f0 = mix_f0 + timing.read[tid], mix_f0 + timing.play[tid]

            has_signal = tid in pending
            tr_l, tr_r = pending.pop(tid) if has_signal else _stereo_buffer(cf)
            if tid == master_tid and has_signal and input_gain != 1.0:
                tr_l, tr_r = (x * input_gain if _np is not None else [v * input_gain for v in x] for x in (tr_l, tr_r))
            for c in t_clips:
                if _mix_audio_clip_into(c, tr_l, tr_r, read_f0, read_f0 + cf):
                    has_signal = True

            if t_midi and _mix_midi_chunk(t, t_midi, tr_l, tr_r, read_f0, cf, sr, clock):
                has_signal = True

            held = [edge_delays.get((tid, i)) for i in range(len(routing.routes[tid]))]
            if not has_signal and not state.has_tail() and not any(line and line.active() for line in held):
                continue

            # Feed silent chunks too, preserving echoes, release and LFO phase.
            key = detectors.get(routing.keys.get(tid))
            if ("key", tid) in edge_delays:
                key = edge_delays["key", tid].process(*(key or _stereo_buffer(cf)))
            try:
                state.inserts.process_block(tr_l, tr_r, key)
            except fx_dsp.FxError as exc:
                raise ArrangementRenderError(exc.code, f"Track {tid!r}: {exc}") from exc
            destinations = []
            late = []
            for (dest, level, pre), line in zip(routing.routes[tid], held):
                if dest is not None and dest not in pending:
                    pending[dest] = _stereo_buffer(cf)
                target = mix if dest is None else pending[dest]
                if line:
                    late.append((line, target, _stereo_buffer(cf)))
                    target = late[-1][2]
                destinations.append((target, level, pre or (tid == capture and pre_fader)))
            detector = None
            if tid in routing.key_sources:
                detector = detectors[tid] = _stereo_buffer(cf)
            # Timeline-aligned subblocks (coalesced up to 1536 frames when all track params are steady!)
            sb0 = 0
            while sb0 < cf:
                abs_sb0 = abs_f0 + sb0
                next_align = ((abs_sb0 // SUBBLOCK_FRAMES) + 1) * SUBBLOCK_FRAMES
                sb1 = min(cf, next_align - abs_f0)
                mid_tick = clock.tick(abs_f0 + (sb0 + sb1) * 0.5)

                hp_hz = _eval_track_param(t_lanes, "highpass_hz", mid_tick, 20.0)
                lp_hz = _eval_track_param(t_lanes, "lowpass_hz", mid_tick, 20000.0)
                lp_q = _eval_track_param(t_lanes, "lowpass_q", mid_tick, 0.707)
                gain_db = _eval_track_param(t_lanes, "gain_db", mid_tick, 0.0)
                pan = _eval_track_param(t_lanes, "pan", mid_tick, meta["base_pan"])
                sc_depth = _eval_track_param(t_lanes, "sidechain_depth", mid_tick, 0.0)
                del_wet = _eval_track_param(t_lanes, "delay_wet", mid_tick, 0.0)
                rev_wet = _eval_track_param(t_lanes, "reverb_wet", mid_tick, 0.0)

                # Coalesce steady subblocks ONLY when ZERO automation breakpoints occur inside the span!
                # Ducking under a changing tempo also needs its beat position every subblock.
                steady = clock.tempo is None or sc_depth <= 1e-4
                if _np is not None and _scipy_lfilter is not None and steady and (sb1 - sb0) == SUBBLOCK_FRAMES:
                    max_span = min(cf - sb0, 1536, state.delay.delay_l, state.delay.delay_r, len(state.reverb.combs_l[0]))
                    hp_settled = (hp_hz <= 22.0 and not state.hp.has_energy()) or (state.hp.initialized and abs(state.hp.cur_fc - hp_hz) <= 0.01 * max(1.0, hp_hz))
                    lp_settled = (lp_hz >= 19500.0 and lp_q <= 1.0 and not state.lp.has_energy()) or (state.lp.initialized and abs(state.lp.cur_fc - lp_hz) <= 0.01 * max(1.0, lp_hz) and abs(state.lp.cur_q - lp_q) <= 0.02)
                    if hp_settled and lp_settled and max_span >= SUBBLOCK_FRAMES * 2:
                        cand_end = sb0 + (max_span // SUBBLOCK_FRAMES) * SUBBLOCK_FRAMES
                        if not t_lanes:
                            sb1 = cand_end
                        else:
                            span_start_tick = clock.tick(abs_f0 + sb0)
                            span_end_tick = clock.tick(abs_f0 + cand_end)
                            has_mid_bp = False
                            for ticks_arr, _vals_arr, _curves_arr in t_lanes.values():
                                idx_bp = bisect.bisect_right(ticks_arr, span_start_tick)
                                if idx_bp < len(ticks_arr) and ticks_arr[idx_bp] <= span_end_tick:
                                    has_mid_bp = True
                                    break
                            if not has_mid_bp:
                                end_tick = clock.tick(abs_f0 + cand_end - SUBBLOCK_FRAMES * 0.5)
                                if (
                                    abs(_eval_track_param(t_lanes, "highpass_hz", end_tick, 20.0) - hp_hz) <= 0.5
                                    and abs(_eval_track_param(t_lanes, "lowpass_hz", end_tick, 20000.0) - lp_hz) <= max(1.0, lp_hz * 0.005)
                                    and abs(_eval_track_param(t_lanes, "lowpass_q", end_tick, 0.707) - lp_q) <= 0.02
                                    and abs(_eval_track_param(t_lanes, "gain_db", end_tick, 0.0) - gain_db) <= 0.02
                                    and abs(_eval_track_param(t_lanes, "pan", end_tick, meta["base_pan"]) - pan) <= 0.005
                                    and abs(_eval_track_param(t_lanes, "sidechain_depth", end_tick, 0.0) - sc_depth) <= 0.005
                                    and abs(_eval_track_param(t_lanes, "delay_wet", end_tick, 0.0) - del_wet) <= 0.005
                                    and abs(_eval_track_param(t_lanes, "reverb_wet", end_tick, 0.0) - rev_wet) <= 0.005
                                ):
                                    sb1 = cand_end

                if hp_hz > 22.0 or state.hp.has_energy():
                    state.hp.process_subblock(tr_l, tr_r, sb0, sb1, hp_hz, 0.707, sr)
                if lp_hz < 19500.0 or lp_q > 1.0 or state.lp.has_energy():
                    state.lp.process_subblock(tr_l, tr_r, sb0, sb1, lp_hz, lp_q, sr)
                if del_wet > 1e-4 or state.delay.active:
                    state.delay.process_subblock(tr_l, tr_r, sb0, sb1, del_wet)
                if rev_wet > 1e-4 or state.reverb.active:
                    state.reverb.process_subblock(tr_l, tr_r, sb0, sb1, rev_wet)

                trim = 10.0 ** (gain_db / 20.0)
                if sc_depth > 1e-4:
                    # Beat position is (frame + beat_shift) / beat_len, exact at both ends of the subblock.
                    beat_shift, beat_len = 0.0, beat_frames
                    if clock.tempo:
                        t0, t1 = clock.tick(abs_sb0), clock.tick(abs_f0 + sb1)
                        beat_len = PPQ * (sb1 - sb0) / (t1 - t0)
                        beat_shift = t0 / PPQ * beat_len - abs_sb0
                    if _np is not None:
                        frames = _np.arange(abs_sb0, abs_f0 + sb1, dtype=_np.float64)
                        sc = _sidechain_envelope_np(frames + beat_shift, beat_len, sc_depth)
                        tr_l[sb0:sb1] *= sc
                        tr_r[sb0:sb1] *= sc
                    else:
                        for i in range(sb0, sb1):
                            sc = _sidechain_envelope_scalar(((abs_f0 + i + beat_shift) / beat_len) % 1.0, sc_depth)
                            tr_l[i] *= sc
                            tr_r[i] *= sc
                if detector is not None:
                    for heard, samples in zip(detector, (tr_l, tr_r)):
                        heard[sb0:sb1] = (trim * samples[sb0:sb1] if _np is not None
                                          else [trim * x for x in samples[sb0:sb1]])
                lin_gain = meta["base_gain"] * trim
                matrix = _pan_matrix(pan)
                for dest, level, pre in destinations:
                    if pre:
                        _accumulate(dest, tr_l, tr_r, sb0, sb1, trim * level)
                    else:
                        _accumulate(dest, tr_l, tr_r, sb0, sb1, lin_gain * level, matrix)
                sb0 = sb1
            for line, target, output in late:
                _accumulate(target, *line.process(*output), 0, cf, 1.0)

        return mix

    def _new_limiter() -> _TruePeakLimiter | None:
        if capture is not None or options["bypass_master_limiter"]:
            return None
        return _TruePeakLimiter(sr, options["true_peak_ceiling_dbtp"], start_frame_abs - preroll_start_abs,
                                end_frame_abs - preroll_start_abs)

    stage = _MasterStage(sr, depth, stage_gain, start_frame_abs, _new_limiter(), options["dither"])
    target_lufs = options["target_lufs"] if capture is None else None
    loudness = _Loudness(sr) if target_lufs is not None else None
    output_meter = _OutputMeter(sr) if capture is None else None
    limit_pass = 0
    refinement_db = 0.0
    rendered = 0
    chunks_written = 0

    def _rewind() -> None:
        """Reset every processor and run the silent pre-roll on timeline-aligned subblocks."""
        _reset_dsp()
        position = preroll_start_abs
        while position < start_frame_abs:
            step = min(chunk_frames_cap, start_frame_abs - position)
            left, right = _process_chunk(position, step)
            if loudness is None or limit_pass:
                stage.preroll(left, right)
            position += step

    def _advance() -> bytes:
        """Render the next chunk of the current pass and return its finished PCM."""
        nonlocal rendered, chunks_written, loudness, limit_pass, refinement_db
        cf = min(chunk_frames_cap, total_frames - rendered)
        left, right = _process_chunk(start_frame_abs + rendered, cf)
        rendered += cf
        if loudness is None:
            chunks_written += 1
            pcm = stage.process(left, right, rendered == total_frames)
            if output_meter is not None:
                output_meter.add_pcm(pcm, width, rendered == total_frames)
            return pcm
        left, right = stage._scaled(left, right)
        if limit_pass:
            left, right = stage.limiter.process(left, right, final=rendered == total_frames)
        if len(left):
            loudness.add(left, right)
        if rendered == total_frames:
            measured = loudness.integrated()
            if limit_pass:
                # Recheck substantial losses once. Apply both corrections *before*
                # fresh limiting, with a shared 6 dB budget for unreachable targets.
                error = target_lufs - measured if measured is not None else 0.0
                next_db = max(-6.0, min(6.0, refinement_db + error))
                if abs(error) > 0.75 and next_db != refinement_db:
                    stage.gain *= 10.0 ** ((next_db - refinement_db) / 20.0)
                    refinement_db = next_db
                    limit_pass = 2 if limit_pass == 1 and abs(next_db) < 6 else 0
                else:
                    limit_pass = 0
                stage.limiter = _new_limiter()
            elif measured is not None:
                gain = 10.0 ** ((target_lufs - measured) / 20.0)
                stage.gain *= gain
                # A slice can inherit reduction from pre-roll outside its measured window.
                if stage.limiter is not None and (
                        start_frame_abs > 0 or loudness.peak * gain * _TP_MAX_RISE > stage.limiter.ceiling):
                    limit_pass = 1
            loudness = _Loudness(sr) if limit_pass else None
            rendered = 0
            _rewind()
        return b""

    def _finished(sha256_hex: str, total_bytes: int) -> dict[str, Any]:
        rms = math.sqrt(stage.energy / float(max(1, total_frames * 2)))
        levels = output_meter.result() if output_meter is not None else {}
        if target_lufs is not None and abs(levels["final_integrated_lufs"] - target_lufs) > 0.75:
            warnings.append({"code": "render.lufs_target_missed",
                             "message": f"Measured {levels['final_integrated_lufs']} LUFS at a target of {target_lufs:g} LUFS."})
        return {
            "project_id": pid,
            "revision": rev,
            **({"job_id": jid} if jid is not None else {}),
            "done": True,
            "cancelled": False,
            "progress_pct": 100.0,
            "rendered_seconds": round(total_frames / float(sr), 3),
            "total_seconds": round(total_frames / float(sr), 3),
            "format": fmt,
            "relative_path": target_path.relative_to(app_dir).as_posix(),
            "sha256": sha256_hex,
            "bytes": total_bytes,
            "sample_rate": sr,
            "bit_depth": depth,
            "channels": 2,
            "sample_width": width,
            "start_seconds": round(start_sec, 3),
            "end_seconds": round(end_sec, 3),
            "duration_s": round(total_frames / float(sr), 4),
            "chunks_streamed": chunks_written,
            "active_tracks": source_tracks,
            "peak_dbfs": round(20.0 * math.log10(max(1e-7, stage.peak)), 2),
            "rms_dbfs": round(20.0 * math.log10(max(1e-7, rms)), 2),
            "clipped_samples": stage.clipped,
            "pre_limiter_overload_samples": stage.overloads,
            **levels,
            **({"pre_fader_peak": stage.input_peak} if capture is not None else {}),
            **({"lufs_gain_db": round(20.0 * math.log10(stage.gain / stage_gain), 2) if stage.gain else 0.0}
               if target_lufs is not None else {}),
            **({"warnings": warnings[:24]} if warnings else {}),
            "backend_accel": _backend_accel_label(),
            "dsp_kernel": kernel.status()["backend"],
        }

    # --- Resumable multi-step job mode vs single-shot streaming mode ---
    if jid is not None:
        meta_path = jobs_dir / f"{jid}.meta.json"
        part_path = jobs_dir / (f"{jid}.wav.part" if fmt == "wav" else f"{jid}.pcm.part")
        prev_state_name: str | None = None

        if job_meta is None:
            _rewind()
            with part_path.open("wb") as fh:
                if fmt == "wav":
                    _write_wav_header(fh, 0, sr, width)
        else:
            rendered = int(job_meta["rendered_frames"])
            chunks_written = int(job_meta["chunks_written"])
            prev_state_name = str(job_meta["state_file"])
            prev_state_path = jobs_dir / prev_state_name
            if not prev_state_path.is_file():
                raise ArrangementRenderError("render.corrupt_job", "Checkpoint DSP state file missing; restart render")
            _reset_dsp()
            master_state = _read_dsp_checkpoint(prev_state_path, dsp_states, rendered)
            try:
                stage.restore(master_state["stage"])
                limit_pass = master_state["limit_pass"]
                refinement_db = master_state["refinement_db"]
                output_meter.restore(master_state["output_meter"])
                for line, saved in zip(edge_delays.values(), master_state["delays"], strict=True):
                    line.restore(saved)
                if master_state["loudness"] is None:
                    loudness = None
                else:
                    loudness.restore(master_state["loudness"])
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                raise ArrangementRenderError("render.corrupt_job", "Invalid master checkpoint; restart render") from exc

        expected_offset = header_bytes + stage.written * frame_bytes
        if not part_path.is_file() or part_path.stat().st_size < expected_offset:
            raise ArrangementRenderError(
                "render.corrupt_job",
                "Staging audio file is missing or shorter than checkpoint; restart render",
            )

        with part_path.open("r+b") as fh:
            # Reconcile any uncommitted tail left by an interrupted prior step!
            fh.truncate(expected_offset)
            fh.seek(expected_offset)
            while rendered < total_frames:
                fh.write(_advance())
                if max_wall_s is not None and rendered < total_frames and (time.monotonic() - t_wall_start) >= max_wall_s:
                    break
            fh.flush()

        if rendered < total_frames:
            # Write immutable generation-stamped DSP state file BEFORE publishing meta.json!
            # Interruption before meta.json replace leaves previous (meta, state_file) pair 100% intact!
            phase = f"limit-{limit_pass}-" if limit_pass else "measure-" if loudness else ""
            new_state_name = f"{jid}.state-{phase}{rendered}.bin"
            new_state_path = jobs_dir / new_state_name
            _write_dsp_checkpoint(new_state_path, dsp_states, ordered_tids, rendered, {
                "stage": stage.snapshot(), "loudness": loudness and loudness.snapshot(),
                "limit_pass": limit_pass, "refinement_db": refinement_db, "output_meter": output_meter.snapshot(),
                "delays": [line.snapshot() for line in edge_delays.values()],
            })
            saved_meta = {
                "job_id": jid,
                "project_id": pid,
                "revision": rev,
                "format": fmt,
                "sample_rate": sr,
                "bit_depth": depth,
                "start_seconds": start_sec,
                "end_seconds": end_sec,
                "master_gain": master_gain_f,
                "options": options,
                "instruments": instruments,
                "warnings": warnings,
                "target_name": target_name,
                "total_frames": total_frames,
                "rendered_frames": rendered,
                "state_file": new_state_name,
                "chunks_written": chunks_written,
            }
            tmp_m = meta_path.with_suffix(".meta.tmp")
            tmp_m.write_text(json.dumps(saved_meta, separators=(",", ":")), encoding="utf-8")
            tmp_m.replace(meta_path)
            # Clean superseded state files ONLY AFTER new meta.json is atomically committed!
            if prev_state_name and prev_state_name != new_state_name:
                (jobs_dir / prev_state_name).unlink(missing_ok=True)
            for stale in jobs_dir.glob(f"{jid}.state-*"):
                if stale.name != new_state_name:
                    stale.unlink(missing_ok=True)
            done = rendered / float(total_frames)
            if target_lufs is not None:
                passes = 4 if stage.limiter else 2
                completed = passes - 1 if loudness is None else limit_pass
                done = (completed + done) / passes
            return {
                "project_id": pid,
                "revision": rev,
                "job_id": jid,
                "done": False,
                "cancelled": False,
                "format": fmt,
                "sample_rate": sr,
                "bit_depth": depth,
                "progress_pct": round(done * 100.0, 2),
                "rendered_seconds": round((0 if loudness else rendered) / float(sr), 3),
                "total_seconds": round(total_frames / float(sr), 3),
                "chunks_streamed": chunks_written,
                "backend_accel": _backend_accel_label(),
            }

        # Verify exact staging byte length before finalization!
        expected_final_size = header_bytes + total_frames * frame_bytes
        if part_path.stat().st_size != expected_final_size:
            raise ArrangementRenderError("render.corrupt_job", "Finalized staging size mismatch; restart render")

        # Finalize job cleanly
        tmp_final: Path | None = None
        try:
            if fmt == "wav":
                with part_path.open("r+b") as fh:
                    _write_wav_header(fh, total_frames * frame_bytes, sr, width)
                sha256_hex, total_bytes = _sha256_file_streaming(part_path)
                part_path.replace(target_path)
            else:
                assert ffmpeg_bin is not None
                with tempfile.NamedTemporaryFile(dir=renders_dir, suffix=".flac.tmp", delete=False) as tf:
                    tmp_final = Path(tf.name)
                _encode_pcm_file_to_flac(app_dir, ffmpeg_bin, part_path, tmp_final, sr, depth)
                sha256_hex, total_bytes = _sha256_file_streaming(tmp_final)
                tmp_final.replace(target_path)
                tmp_final = None
        finally:
            if tmp_final is not None:
                tmp_final.unlink(missing_ok=True)
            _cleanup_job_files(jobs_dir, jid)
        return _finished(sha256_hex, total_bytes)

    # --- Single-shot direct streaming render (WAV or piped FLAC) ---
    tmp_path: Path | None = None
    wav_file: Any = None
    ff_proc: subprocess.Popen | None = None
    ff_stderr_buf: bytearray | None = None
    ff_stderr_thr: threading.Thread | None = None
    stdin_closed = False

    try:
        with tempfile.NamedTemporaryFile(dir=renders_dir, suffix=f".{fmt}.tmp", delete=False) as tf:
            tmp_path = Path(tf.name)

        if fmt == "wav":
            wav_file = tmp_path.open("wb")
            _write_wav_header(wav_file, total_frames * frame_bytes, sr, width)
        else:
            assert ffmpeg_bin is not None
            ff_proc = subprocess.Popen(
                _flac_command(ffmpeg_bin, "pipe:0", tmp_path, sr, depth),
                env=backends.runtime_tmp_env(app_dir)[0],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            ff_stderr_buf, ff_stderr_thr = _start_stderr_drain(ff_proc.stderr)

        _rewind()
        while rendered < total_frames:
            pcm_bytes = _advance()
            if wav_file is not None:
                wav_file.write(pcm_bytes)
            elif ff_proc is not None and ff_proc.stdin is not None:
                try:
                    ff_proc.stdin.write(pcm_bytes)
                except (BrokenPipeError, OSError):
                    try:
                        ff_proc.stdin.close()
                    except Exception:
                        pass
                    stdin_closed = True
                    try:
                        ff_proc.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        ff_proc.kill()
                        ff_proc.wait(timeout=5)
                    if ff_stderr_thr is not None:
                        ff_stderr_thr.join(timeout=2)
                    msg = (ff_stderr_buf or b"").decode("utf-8", "replace")[:300]
                    raise ArrangementRenderError("render.ffmpeg_failed", f"FFmpeg FLAC encode failed: {msg}") from None

        if wav_file is not None:
            wav_file.close()
            wav_file = None
        if ff_proc is not None:
            if ff_proc.stdin is not None and not stdin_closed:
                try:
                    ff_proc.stdin.close()
                except OSError:
                    pass
                stdin_closed = True
            try:
                rc = ff_proc.wait(timeout=120)
            except subprocess.TimeoutExpired:
                ff_proc.kill()
                ff_proc.wait(timeout=5)
                if ff_stderr_thr is not None:
                    ff_stderr_thr.join(timeout=2)
                raise ArrangementRenderError("render.ffmpeg_failed", "FFmpeg FLAC encode timed out") from None
            if ff_stderr_thr is not None:
                ff_stderr_thr.join(timeout=2)
            if rc != 0:
                msg = (ff_stderr_buf or b"").decode("utf-8", "replace")[:300]
                raise ArrangementRenderError("render.ffmpeg_failed", f"FFmpeg FLAC encode failed: {msg}")
            ff_proc = None

        assert tmp_path is not None
        sha256_hex, total_bytes = _sha256_file_streaming(tmp_path)
        tmp_path.replace(target_path)
        tmp_path = None
    finally:
        if wav_file is not None:
            wav_file.close()
        if ff_proc is not None:
            try:
                if ff_proc.stdin is not None and not stdin_closed:
                    ff_proc.stdin.close()
            except Exception:
                pass
            try:
                ff_proc.kill()
                ff_proc.wait(timeout=5)
            except Exception:
                pass
        if ff_stderr_thr is not None:
            ff_stderr_thr.join(timeout=1)
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return _finished(sha256_hex, total_bytes)
