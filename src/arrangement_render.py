"""Streaming chunked offline arrangement renderer for Rocko DAW.

Mixes loop-tiled audio clips + MIDI clips (respecting clip start_tick, mute,
and MIDI loops) + per-clip HP/LP filters & reverse + time-varying per-track
automation (modulation-safe Cytomic TPT SVF lowpass/highpass, beat-locked
sidechain ducking, stereo tempo-synced dub delay with full tail drain, 4-comb
warehouse reverb with full tail drain, gain, constant-power pan) directly to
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
"""
from __future__ import annotations

from array import array
import bisect
import hashlib
import json
import math
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import tempfile
import threading
import time
import uuid
import wave
from typing import Any

import automation as auto_mod
import backends
import sample_prep as sp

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
MAX_SAMPLE_CACHE_BYTES = 256 * 1024 * 1024  # 256 MiB float32 cache cap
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
    def __init__(self, sr: int, bpm: int) -> None:
        self.hp = _StereoTptSvf("highpass")
        self.lp = _StereoTptSvf("lowpass")
        self.delay = _StereoDubDelay(sr, bpm)
        self.reverb = _WarehouseReverb(sr)

    def has_tail(self) -> bool:
        return (
            self.delay.active
            or self.reverb.active
            or self.hp.has_energy()
            or self.lp.has_energy()
        )


def _write_dsp_checkpoint(
    path: Path,
    states: dict[str, _TrackDspState],
    ordered_tids: list[str],
    rendered_frames: int,
) -> None:
    """Persist exact per-track DSP states with frame-count stamp as JSON + float64 binary."""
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
            "hp": st.hp.serialize(),
            "lp": st.lp.serialize(),
            "delay": [st.delay.pos_l, st.delay.pos_r, st.delay.lp_l, st.delay.lp_r, st.delay.drain_frames],
            "reverb": [list(st.reverb.pos_l), list(st.reverb.pos_r), list(st.reverb.damp_l), list(st.reverb.damp_r), st.reverb.drain_frames],
            "lens": lens,
        })
    envelope = {"rendered_frames": int(rendered_frames), "tracks": tracks_meta}
    hdr = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
    tmp = path.with_suffix(".state.tmp")
    with tmp.open("wb") as fh:
        fh.write(struct.pack("<I", len(hdr)))
        fh.write(hdr)
        for b in blobs:
            fh.write(b)
    tmp.replace(path)


def _read_dsp_checkpoint(path: Path, states: dict[str, _TrackDspState], expected_frames: int) -> None:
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


def _to_compact_f32(samples: list[float]) -> Any:
    if _np is not None:
        return _np.asarray(samples, dtype=_np.float32)
    return array("f", samples)


def _load_sample_cache(
    app_dir: Path,
    audio_refs: dict[str, dict[str, Any]],
    needed_ids: set[str],
    target_sr: int,
) -> tuple[dict[str, tuple[Any, Any]], int]:
    """Load and resample only audio_refs overlapping the render window into float32 arrays."""
    cache: dict[str, tuple[Any, Any]] = {}
    total_bytes = 0
    for aid in sorted(needed_ids):
        rec = audio_refs.get(aid)
        if not rec:
            continue
        rel = str(rec.get("relative_path") or "").strip()
        if not rel:
            continue
        try:
            path = sp._checked_data_file(app_dir, rel)
            left, right, src_sr = sp.read_wav_stereo_float(path)
        except sp.SamplePrepError as exc:
            raise ArrangementRenderError(exc.code, str(exc)) from None
        if src_sr != target_sr:
            ratio = float(src_sr) / float(target_sr)
            try:
                left = sp._resample_linear(left, ratio, src_sr=src_sr)
                right = sp._resample_linear(right, ratio, src_sr=src_sr)
            except sp.SamplePrepError as exc:
                raise ArrangementRenderError(exc.code, str(exc)) from None
        buf_bytes = len(left) * 8  # stereo float32 = 8 bytes/frame
        if total_bytes + buf_bytes > MAX_SAMPLE_CACHE_BYTES:
            raise ArrangementRenderError(
                "render.cache_limit",
                f"Window-scoped sample cache exceeds {MAX_SAMPLE_CACHE_BYTES // (1024 * 1024)} MiB budget",
            )
        total_bytes += buf_bytes
        cache[aid] = (_to_compact_f32(left), _to_compact_f32(right))
    return cache, total_bytes


def _get_processed_clip_buf(
    raw_cache: dict[str, tuple[Any, Any]],
    proc_cache: dict[tuple[Any, ...], tuple[Any, Any]],
    cache_bytes_ref: list[int],
    aid: str,
    sr: int,
    reverse: bool,
    hp_hz: float | None,
    lp_hz: float | None,
) -> tuple[Any, Any] | None:
    """Return cached float32 stereo buffer applying clip reverse + per-clip HP/LP filters."""
    if aid not in raw_cache:
        return None
    hp_key = round(float(hp_hz), 1) if (hp_hz is not None and float(hp_hz) > 20.5) else None
    lp_key = round(float(lp_hz), 1) if (lp_hz is not None and float(lp_hz) < 19950.0) else None
    key = (aid, sr, bool(reverse), hp_key, lp_key)
    hit = proc_cache.get(key)
    if hit is not None:
        return hit

    base_l, base_r = raw_cache[aid]
    if not reverse and hp_key is None and lp_key is None:
        proc_cache[key] = (base_l, base_r)
        return base_l, base_r

    extra_bytes = len(base_l) * 8
    if cache_bytes_ref[0] + extra_bytes > MAX_SAMPLE_CACHE_BYTES:
        raise ArrangementRenderError(
            "render.cache_limit",
            f"Processed sample cache exceeds {MAX_SAMPLE_CACHE_BYTES // (1024 * 1024)} MiB budget",
        )
    cache_bytes_ref[0] += extra_bytes

    if _np is not None:
        work_l = _np.array(base_l, dtype=_np.float64, copy=True)
        work_r = _np.array(base_r, dtype=_np.float64, copy=True)
        if reverse:
            work_l = work_l[::-1].copy()
            work_r = work_r[::-1].copy()
    else:
        work_l = list(base_l)
        work_r = list(base_r)
        if reverse:
            work_l.reverse()
            work_r.reverse()

    if hp_key is not None:
        flt_hp = _StereoTptSvf("highpass")
        flt_hp.process_subblock(work_l, work_r, 0, len(work_l), hp_key, 0.707, sr)
    if lp_key is not None:
        flt_lp = _StereoTptSvf("lowpass")
        flt_lp.process_subblock(work_l, work_r, 0, len(work_l), lp_key, 0.707, sr)

    res = (
        work_l.astype(_np.float32) if _np is not None else array("f", work_l),
        work_r.astype(_np.float32) if _np is not None else array("f", work_r),
    )
    proc_cache[key] = res
    return res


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
    return auto_mod.evaluate_lane_fast(entry[0], entry[1], entry[2], tick, param)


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
    if c["end"] <= abs_f0 or c["start"] >= abs_f1:
        return False
    ov0 = max(abs_f0, c["start"])
    ov1 = min(abs_f1, c["end"])
    n = ov1 - ov0
    if n <= 0:
        return False

    bl, br = c["buf_l"], c["buf_r"]
    blen = c["buf_len"]
    loop_period_f = c["loop_period_f"]
    c_start = c["start"]
    c_len = c["len"]
    c_off_f = c["offset_f"]
    c_loop = c["loop"]
    c_fi = c["fade_in"]
    c_fo = c["fade_out"]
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
        valid = (src_idx >= 0) & (src_idx < blen)
        if not _np.any(valid):
            return False
        env = _np.full(n, c_gain, dtype=_np.float64)
        if c_fi > 0:
            fi_mask = rel < c_fi
            if _np.any(fi_mask):
                env[fi_mask] *= rel[fi_mask] / float(c_fi)
        if c_fo > 0:
            rem = (c_len - 1.0) - rel
            fo_mask = rem < c_fo
            if _np.any(fo_mask):
                env[fo_mask] *= _np.maximum(0.0, rem[fo_mask] / float(c_fo))
        if _np.all(valid):
            tr_l[dst0:dst1] += bl[src_idx].astype(_np.float64) * env
            tr_r[dst0:dst1] += br[src_idx].astype(_np.float64) * env
        else:
            v_idx = src_idx[valid]
            v_env = env[valid]
            tr_l[dst0:dst1][valid] += bl[v_idx].astype(_np.float64) * v_env
            tr_r[dst0:dst1][valid] += br[v_idx].astype(_np.float64) * v_env
        return True

    # Pure-stdlib path
    for af in range(ov0, ov1):
        rel_f = af - c_start
        if c_loop:
            src_idx = int((rel_f + c_off_f) % loop_period_f)
        else:
            src_idx = int(rel_f + c_off_f)
        if src_idx < 0 or src_idx >= blen:
            continue
        env = c_gain
        if c_fi > 0 and rel_f < c_fi:
            env *= rel_f / float(c_fi)
        if c_fo > 0 and (c_len - 1 - rel_f) < c_fo:
            env *= max(0.0, (c_len - 1 - rel_f) / float(c_fo))
        li = af - abs_f0
        tr_l[li] += bl[src_idx] * env
        tr_r[li] += br[src_idx] * env
    return True


def _mix_midi_chunk(
    track: dict[str, Any],
    midi_clips: list[dict[str, Any]],
    left: Any,
    right: Any,
    chunk_start_frame: int,
    chunk_frames: int,
    sr: int,
    ticks_per_sec: float,
) -> bool:
    """Mix built-in synth voices for active unmuted MIDI clips (with clip offset & loop support)."""
    if not midi_clips:
        return False
    chunk_start_s = chunk_start_frame / float(sr)
    chunk_end_s = (chunk_start_frame + chunk_frames) / float(sr)
    chunk_start_tick = chunk_start_s * ticks_per_sec
    chunk_end_tick = chunk_end_s * ticks_per_sec
    voice = str(track.get("voice") or "synth")
    mixed_any = False
    is_np = _np is not None and isinstance(left, _np.ndarray)

    for mc in midi_clips:
        c_start = mc["start_tick"]
        c_end = mc["end_tick"]
        if c_end <= chunk_start_tick - 0.1 * ticks_per_sec or c_start >= chunk_end_tick:
            continue
        loop_on = mc["loop_enabled"]
        loop_ticks = mc["loop_ticks"]
        if loop_on and loop_ticks > 0:
            k0 = max(0, int(math.floor((chunk_start_tick - c_start) / loop_ticks)) - 1)
            k1 = max(k0, int(math.floor((min(chunk_end_tick, c_end) - c_start) / loop_ticks)))
        else:
            k0, k1 = 0, 0

        for k in range(k0, k1 + 1):
            iter_origin = c_start + k * loop_ticks
            if iter_origin >= c_end:
                break
            for n in mc["notes"]:
                abs_start_tick = iter_origin + n["start_tick"]
                if abs_start_tick >= c_end:
                    continue
                avail_ticks = min(n["length_ticks"], max(1, c_end - abs_start_tick)) if mc["has_len"] else n["length_ticks"]
                t0 = abs_start_tick / ticks_per_sec
                dur = max(0.05, avail_ticks / ticks_per_sec)
                t1 = t0 + dur + 0.08
                if t1 <= chunk_start_s or t0 >= chunk_end_s:
                    continue
                mixed_any = True
                midi = n["pitch"]
                vel = n["vel_amp"]
                freq = n["freq"]
                i0 = max(0, int(round((t0 - chunk_start_s) * sr)))
                i1 = min(chunk_frames, int(round((t1 - chunk_start_s) * sr)))
                if i1 <= i0:
                    continue
                if is_np:
                    lt = (chunk_start_frame + _np.arange(i0, i1, dtype=_np.float64)) / float(sr) - t0
                    valid = lt >= 0.0
                    lt = _np.maximum(0.0, lt)
                    env = _np.minimum(1.0, lt / 0.005) * _np.exp(-lt / max(0.06, dur * 0.7))
                    if voice == "drums":
                        mod = midi % 12
                        if mod in (0, 1):
                            f = 44.0 + 115.0 * _np.exp(-lt * 36.0)
                            sig = _np.sin(2.0 * math.pi * f * lt) * _np.exp(-lt * 9.0) * vel * 1.4
                        else:
                            sig = _np.sin(2.0 * math.pi * (4200.0 + mod * 210.0) * lt) * _np.exp(-lt * 35.0) * vel * 0.6
                    elif voice == "bass":
                        ph = _np.mod(freq * 0.5 * lt, 1.0)
                        sig = (0.65 * _np.sin(2.0 * math.pi * ph) + 0.35 * (2.0 * ph - 1.0)) * env * vel
                    else:
                        ph = _np.mod(freq * lt, 1.0)
                        sig = (0.6 * _np.sin(2.0 * math.pi * ph) + 0.4 * (2.0 * ph - 1.0)) * env * vel
                    sig = _np.where(valid, sig, 0.0)
                    left[i0:i1] += sig
                    right[i0:i1] += sig
                else:
                    for i in range(i0, i1):
                        local_t = (chunk_start_frame + i) / float(sr) - t0
                        if local_t < 0.0:
                            continue
                        env = min(1.0, local_t / 0.005) * math.exp(-max(0.0, local_t) / max(0.06, dur * 0.7))
                        if voice == "drums":
                            mod = midi % 12
                            if mod in (0, 1):
                                f = 44.0 + 115.0 * math.exp(-local_t * 36.0)
                                sig = math.sin(2.0 * math.pi * f * local_t) * math.exp(-local_t * 9.0) * vel * 1.4
                            else:
                                sig = math.sin(2.0 * math.pi * (4200.0 + mod * 210.0) * local_t) * math.exp(-local_t * 35.0) * vel * 0.6
                        elif voice == "bass":
                            ph = (freq * 0.5 * local_t) % 1.0
                            sig = (0.65 * math.sin(2.0 * math.pi * ph) + 0.35 * (2.0 * ph - 1.0)) * env * vel
                        else:
                            ph = (freq * local_t) % 1.0
                            sig = (0.6 * math.sin(2.0 * math.pi * ph) + 0.4 * (2.0 * ph - 1.0)) * env * vel
                        left[i] += sig
                        right[i] += sig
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


def _write_wav_header(fh: Any, data_bytes: int, sr: int) -> None:
    riff_size = 36 + data_bytes
    byte_rate = sr * 4
    fh.seek(0)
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
            4,  # Block align
            16,  # Bits per sample
            b"data",
            data_bytes,
        )
    )


def _encode_pcm_file_to_flac(ffmpeg_bin: str, pcm_path: Path, out_tmp: Path, sr: int) -> None:
    proc = subprocess.Popen(
        [
            ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "s16le", "-ar", str(sr), "-ac", "2", "-i", str(pcm_path),
            "-c:a", "flac", "-compression_level", "5", "-f", "flac", str(out_tmp),
        ],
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


def render_arrangement(
    app_dir: Path,
    project: dict[str, Any],
    args: dict[str, Any],
) -> dict[str, Any]:
    """Stream-render a project's audio loops, MIDI tracks, and automation to WAV or FLAC.

    Supports both single-shot rendering (default) and bounded-time resumable multi-step
    jobs (`max_wall_seconds` + `job_id` + `cancel`) with exact DSP state checkpoints.
    """
    t_wall_start = time.monotonic()
    pid = str(project["id"])
    rev = int(project["revision"])
    bpm = int(project["bpm"])
    renders_dir = _prepare_renders_dir(app_dir)
    jobs_dir = _prepare_jobs_dir(renders_dir)

    # Handle explicit job cancellation
    if args.get("cancel"):
        jid = _validate_job_id(args.get("job_id"))
        _cleanup_job_files(jobs_dir, jid)
        return {
            "project_id": pid,
            "revision": rev,
            "job_id": jid,
            "done": False,
            "cancelled": True,
        }

    resume_job_id = str(args.get("job_id") or "").strip() or None
    job_meta: dict[str, Any] | None = None
    if resume_job_id is not None:
        resume_job_id = _validate_job_id(resume_job_id)
        meta_path = jobs_dir / f"{resume_job_id}.meta.json"
        if not meta_path.is_file():
            raise ArrangementRenderError("render.job_not_found", f"Render job {resume_job_id!r} not found")
        job_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if job_meta.get("project_id") != pid or int(job_meta.get("revision", -1)) != rev:
            raise ArrangementRenderError(
                "render.revision_changed",
                "Project changed since render job started; restart render",
            )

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
        master_gain_raw = args.get("master_gain", 0.92)
        if isinstance(master_gain_raw, bool) or not isinstance(master_gain_raw, (int, float)) or not (0.05 <= float(master_gain_raw) <= 2.0):
            raise ArrangementRenderError("render.bad_field", "master_gain must be between 0.05 and 2.0")
        master_gain_f = float(master_gain_raw)
        start_sec = 0.0
        end_sec = 0.0
        target_name = ""

    ffmpeg_bin = shutil.which("ffmpeg") if fmt == "flac" else None
    if fmt == "flac" and not ffmpeg_bin:
        raise ArrangementRenderError("render.missing_ffmpeg", "FLAC export requires ffmpeg on PATH (use format='wav' instead)")

    tracks = list(project.get("tracks") or [])
    clips = list(project.get("clips") or [])
    notes = list(project.get("notes") or [])
    audio_refs = {str(r["id"]): r for r in (project.get("audio_refs") or []) if isinstance(r, dict) and r.get("id")}
    automation_records = list(project.get("automation") or [])

    any_solo = any(bool(t.get("solo")) for t in tracks)
    active_tracks = [
        t for t in tracks
        if not t.get("mute") and (not any_solo or t.get("solo"))
    ]
    active_track_ids = {str(t["id"]) for t in active_tracks}
    ticks_per_sec = (bpm / 60.0) * PPQ

    # Index active unmuted clips & MIDI clips with exact placement + loop metadata
    active_clips_by_id: dict[str, dict[str, Any]] = {}
    audio_clips_by_track: dict[str, list[dict[str, Any]]] = {}
    notes_by_clip: dict[str, list[dict[str, Any]]] = {}
    max_tick = 0

    for c in clips:
        if not isinstance(c, dict) or not c.get("id"):
            continue
        tid = str(c.get("track_id") or "")
        if tid not in active_track_ids or c.get("muted"):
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
        if not isinstance(n, dict):
            continue
        cid = str(n.get("clip_id") or "")
        clip = active_clips_by_id.get(cid)
        if clip is None:
            continue
        rel_start = max(0, int(n.get("start_tick") or 0))
        n_len = max(1, int(n.get("length_ticks") or 120))
        midi = max(0, min(127, int(n.get("pitch", 60))))
        vel_amp = max(0.0, min(1.0, float(n.get("velocity", 90)) / 127.0)) * 0.28
        freq = 440.0 * (2.0 ** ((midi - 69) / 12.0))
        notes_by_clip.setdefault(cid, []).append({
            "start_tick": rel_start,
            "length_ticks": n_len,
            "pitch": midi,
            "vel_amp": vel_amp,
            "freq": freq,
        })

    midi_clips_by_track: dict[str, list[dict[str, Any]]] = {}
    for cid, c_notes in notes_by_clip.items():
        clip = active_clips_by_id[cid]
        tid = str(clip["track_id"])
        c_start = max(0, int(clip.get("start_tick") or 0))
        c_len = int(clip.get("length_ticks") or 0)
        max_note_end = max((n["start_tick"] + n["length_ticks"] for n in c_notes), default=0)
        has_len = c_len > 0
        c_end = (c_start + c_len) if has_len else (c_start + max_note_end)
        if c_end > max_tick:
            max_tick = c_end
        loop_on = bool(clip.get("loop_enabled", False))
        raw_loop = clip.get("loop_length_ticks")
        if raw_loop and int(raw_loop) > 0:
            loop_ticks = int(raw_loop)
        else:
            loop_ticks = max(PPQ * 4, int(math.ceil(max_note_end / float(PPQ * 4))) * (PPQ * 4)) if max_note_end > 0 else PPQ * 4
        midi_clips_by_track.setdefault(tid, []).append({
            "start_tick": c_start,
            "end_tick": c_end,
            "has_len": has_len,
            "loop_enabled": loop_on,
            "loop_ticks": loop_ticks,
            "notes": c_notes,
        })

    if max_tick <= 0:
        raise ArrangementRenderError("render.empty_project", "Project has no active audio clips or MIDI notes to render")

    project_duration_s = max_tick / ticks_per_sec
    if job_meta is None:
        start_s = args.get("start_seconds", 0.0)
        end_s = args.get("end_seconds", project_duration_s)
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
        target_name = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in raw_label).strip("._-") or f"{pid}-r{rev}-mix"
    else:
        render_duration_s = end_sec - start_sec

    total_frames = max(1, int(round(render_duration_s * sr)))
    if fmt == "wav" and (44 + total_frames * 4) > MAX_RIFF_WAV_BYTES:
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
        preroll_s = max(PREROLL_SECONDS, min(12.0, (60.0 / max(20, bpm)) * 0.75 * 5.0))
        raw_pre = max(0, start_frame_abs - int(round(preroll_s * sr)))
        preroll_start_abs = (raw_pre // SUBBLOCK_FRAMES) * SUBBLOCK_FRAMES
    else:
        preroll_start_abs = 0

    # Determine ONLY audio_refs overlapping [preroll_start_abs, end_frame_abs)
    needed_arefs: set[str] = set()
    for t_clips in audio_clips_by_track.values():
        for c in t_clips:
            c_start_f = int(round((int(c.get("start_tick") or 0) / ticks_per_sec) * sr))
            c_len_f = max(1, int(round((int(c.get("length_ticks") or 0) / ticks_per_sec) * sr)))
            if c_start_f + c_len_f <= preroll_start_abs or c_start_f >= end_frame_abs:
                continue
            needed_arefs.add(str(c["audio_ref_id"]))

    sample_cache, raw_cache_bytes = _load_sample_cache(app_dir, audio_refs, needed_arefs, sr)
    cache_bytes_ref = [raw_cache_bytes]
    proc_cache: dict[tuple[Any, ...], tuple[Any, Any]] = {}
    lanes_by_track = _precompute_lanes(automation_records)

    # Compile overlapping audio clips with per-clip reverse + HP/LP filters + rational loop period
    compiled_clips: dict[str, list[dict[str, Any]]] = {}
    for tid, t_clips in audio_clips_by_track.items():
        cc_list = []
        for c in t_clips:
            c_start_f = int(round((int(c.get("start_tick") or 0) / ticks_per_sec) * sr))
            c_len_f = max(1, int(round((int(c.get("length_ticks") or 0) / ticks_per_sec) * sr)))
            if c_start_f + c_len_f <= preroll_start_abs or c_start_f >= end_frame_abs:
                continue
            aid = str(c["audio_ref_id"])
            buf_pair = _get_processed_clip_buf(
                sample_cache,
                proc_cache,
                cache_bytes_ref,
                aid,
                sr,
                bool(c.get("reverse", False)),
                c.get("hp_hz"),
                c.get("lp_hz"),
            )
            if buf_pair is None:
                continue
            buf_l, buf_r = buf_pair
            buf_len = len(buf_l)
            if buf_len == 0:
                continue
            loop_enabled = bool(c.get("loop_enabled", False))
            raw_loop_ticks = c.get("loop_length_ticks")
            if raw_loop_ticks and int(raw_loop_ticks) > 0:
                loop_period_f = max(1.0, (int(raw_loop_ticks) / ticks_per_sec) * sr)
            else:
                loop_period_f = float(buf_len)
            offset_f = (int(c.get("offset_ticks") or 0) / ticks_per_sec) * sr
            fade_in_f = int(round((int(c.get("fade_in_ticks") or 0) / ticks_per_sec) * sr))
            fade_out_f = int(round((int(c.get("fade_out_ticks") or 0) / ticks_per_sec) * sr))
            gain_lin = 10.0 ** (float(c.get("gain_db") or 0.0) / 20.0)
            cc_list.append({
                "start": c_start_f,
                "end": c_start_f + c_len_f,
                "len": c_len_f,
                "loop": loop_enabled,
                "loop_period_f": loop_period_f,
                "offset_f": offset_f,
                "fade_in": fade_in_f,
                "fade_out": fade_out_f,
                "gain": gain_lin,
                "buf_l": buf_l,
                "buf_r": buf_r,
                "buf_len": buf_len,
            })
        compiled_clips[tid] = cc_list

    # Build track metadata + continuous DSP state
    track_meta: dict[str, dict[str, Any]] = {}
    dsp_states: dict[str, _TrackDspState] = {}
    ordered_tids: list[str] = []
    for t in active_tracks:
        tid = str(t["id"])
        ordered_tids.append(tid)
        static_lp = 20000.0
        static_q = 0.707
        for fx_item in (t.get("fx_chain") or []):
            if isinstance(fx_item, dict) and fx_item.get("type") == "lowpass":
                p = fx_item.get("params") or {}
                static_lp = float(p.get("frequency", 20000.0))
                static_q = float(p.get("q", 0.707))
        track_meta[tid] = {
            "track": t,
            "base_gain": float(t.get("gain", 0.8)),
            "base_pan": max(-1.0, min(1.0, float(t.get("pan", 0.0)))),
            "static_lp": static_lp,
            "static_q": static_q,
        }
        dsp_states[tid] = _TrackDspState(sr, bpm)

    chunk_frames_cap = max(SUBBLOCK_FRAMES, int(round(CHUNK_SECONDS * sr)) // SUBBLOCK_FRAMES * SUBBLOCK_FRAMES)
    beat_frames = (60.0 / float(bpm)) * sr

    # Helper to process one timeline-aligned chunk [abs_f0, abs_f1)
    def _process_chunk(abs_f0: int, cf: int) -> tuple[Any, Any]:
        abs_f1 = abs_f0 + cf
        if _np is not None:
            mix_l: Any = _np.zeros(cf, dtype=_np.float64)
            mix_r: Any = _np.zeros(cf, dtype=_np.float64)
        else:
            mix_l = [0.0] * cf
            mix_r = [0.0] * cf

        for t in active_tracks:
            tid = str(t["id"])
            t_clips = compiled_clips.get(tid) or []
            t_midi = midi_clips_by_track.get(tid) or []
            t_lanes = lanes_by_track.get(tid) or {}
            meta = track_meta[tid]
            state = dsp_states[tid]

            if _np is not None:
                tr_l: Any = _np.zeros(cf, dtype=_np.float64)
                tr_r: Any = _np.zeros(cf, dtype=_np.float64)
            else:
                tr_l = [0.0] * cf
                tr_r = [0.0] * cf
            has_signal = False

            for c in t_clips:
                if _mix_audio_clip_into(c, tr_l, tr_r, abs_f0, abs_f1):
                    has_signal = True

            if t_midi and _mix_midi_chunk(t, t_midi, tr_l, tr_r, abs_f0, cf, sr, ticks_per_sec):
                has_signal = True

            if not has_signal and not state.has_tail():
                continue

            # Timeline-aligned subblocks (coalesced up to 1536 frames when all track params are steady!)
            sb0 = 0
            while sb0 < cf:
                abs_sb0 = abs_f0 + sb0
                next_align = ((abs_sb0 // SUBBLOCK_FRAMES) + 1) * SUBBLOCK_FRAMES
                sb1 = min(cf, next_align - abs_f0)
                mid_tick = ((abs_f0 + (sb0 + sb1) * 0.5) / float(sr)) * ticks_per_sec

                hp_hz = _eval_track_param(t_lanes, "highpass_hz", mid_tick, 20.0)
                lp_hz = _eval_track_param(t_lanes, "lowpass_hz", mid_tick, meta["static_lp"])
                lp_q = _eval_track_param(t_lanes, "lowpass_q", mid_tick, meta["static_q"])
                gain_db = _eval_track_param(t_lanes, "gain_db", mid_tick, 0.0)
                pan = _eval_track_param(t_lanes, "pan", mid_tick, meta["base_pan"])
                sc_depth = _eval_track_param(t_lanes, "sidechain_depth", mid_tick, 0.0)
                del_wet = _eval_track_param(t_lanes, "delay_wet", mid_tick, 0.0)
                rev_wet = _eval_track_param(t_lanes, "reverb_wet", mid_tick, 0.0)

                # Coalesce steady subblocks ONLY when ZERO automation breakpoints occur inside the span!
                if _np is not None and _scipy_lfilter is not None and (sb1 - sb0) == SUBBLOCK_FRAMES:
                    max_span = min(cf - sb0, 1536, state.delay.delay_l, state.delay.delay_r, len(state.reverb.combs_l[0]))
                    hp_settled = (hp_hz <= 22.0 and not state.hp.has_energy()) or (state.hp.initialized and abs(state.hp.cur_fc - hp_hz) <= 0.01 * max(1.0, hp_hz))
                    lp_settled = (lp_hz >= 19500.0 and lp_q <= 1.0 and not state.lp.has_energy()) or (state.lp.initialized and abs(state.lp.cur_fc - lp_hz) <= 0.01 * max(1.0, lp_hz) and abs(state.lp.cur_q - lp_q) <= 0.02)
                    if hp_settled and lp_settled and max_span >= SUBBLOCK_FRAMES * 2:
                        cand_end = sb0 + (max_span // SUBBLOCK_FRAMES) * SUBBLOCK_FRAMES
                        if not t_lanes:
                            sb1 = cand_end
                        else:
                            span_start_tick = ((abs_f0 + sb0) / float(sr)) * ticks_per_sec
                            span_end_tick = ((abs_f0 + cand_end) / float(sr)) * ticks_per_sec
                            has_mid_bp = False
                            for ticks_arr, _vals_arr, _curves_arr in t_lanes.values():
                                idx_bp = bisect.bisect_right(ticks_arr, span_start_tick)
                                if idx_bp < len(ticks_arr) and ticks_arr[idx_bp] <= span_end_tick:
                                    has_mid_bp = True
                                    break
                            if not has_mid_bp:
                                end_tick = ((abs_f0 + cand_end - SUBBLOCK_FRAMES * 0.5) / float(sr)) * ticks_per_sec
                                if (
                                    abs(_eval_track_param(t_lanes, "highpass_hz", end_tick, 20.0) - hp_hz) <= 0.5
                                    and abs(_eval_track_param(t_lanes, "lowpass_hz", end_tick, meta["static_lp"]) - lp_hz) <= max(1.0, lp_hz * 0.005)
                                    and abs(_eval_track_param(t_lanes, "lowpass_q", end_tick, meta["static_q"]) - lp_q) <= 0.02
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

                lin_gain = meta["base_gain"] * (10.0 ** (gain_db / 20.0))
                ang = (max(-1.0, min(1.0, pan)) + 1.0) * 0.25 * math.pi
                gl = lin_gain * math.cos(ang) * 1.41421356
                gr = lin_gain * math.sin(ang) * 1.41421356

                if _np is not None:
                    if sc_depth > 1e-4:
                        af_vec = _np.arange(abs_f0 + sb0, abs_f0 + sb1, dtype=_np.float64)
                        sc = _sidechain_envelope_np(af_vec, beat_frames, sc_depth)
                        mix_l[sb0:sb1] += tr_l[sb0:sb1] * (gl * sc)
                        mix_r[sb0:sb1] += tr_r[sb0:sb1] * (gr * sc)
                    else:
                        mix_l[sb0:sb1] += tr_l[sb0:sb1] * gl
                        mix_r[sb0:sb1] += tr_r[sb0:sb1] * gr
                else:
                    if sc_depth > 1e-4:
                        for i in range(sb0, sb1):
                            bphase = ((abs_f0 + i) / beat_frames) % 1.0
                            sc = _sidechain_envelope_scalar(bphase, sc_depth)
                            mix_l[i] += tr_l[i] * gl * sc
                            mix_r[i] += tr_r[i] * gr * sc
                    else:
                        for i in range(sb0, sb1):
                            mix_l[i] += tr_l[i] * gl
                            mix_r[i] += tr_r[i] * gr
                sb0 = sb1

        return mix_l, mix_r

    def _encode_pcm(mix_l: Any, mix_r: Any, slice_start: int, slice_end: int) -> tuple[bytes, float, float, int, int]:
        n = slice_end - slice_start
        if _np is not None:
            raw = _np.empty((n, 2), dtype=_np.float64)
            raw[:, 0] = mix_l[slice_start:slice_end] * master_gain_f
            raw[:, 1] = mix_r[slice_start:slice_end] * master_gain_f
            pre_over = int(_np.sum(_np.abs(raw) > 1.0))
            limited = _np.tanh(raw * 1.04) * 0.966
            c_peak = float(_np.max(_np.abs(limited))) if n > 0 else 0.0
            c_sq = float(_np.sum(limited * limited))
            pcm_i16 = _np.rint(limited * 32767.0).astype("<i2")
            clipped = int(_np.sum(_np.abs(pcm_i16) >= 32767))
            return pcm_i16.tobytes(), c_peak, c_sq, clipped, pre_over
        pcm_arr = array("h")
        c_peak = 0.0
        c_sq = 0.0
        clipped = 0
        pre_over = 0
        for i in range(slice_start, slice_end):
            rl = mix_l[i] * master_gain_f
            rr = mix_r[i] * master_gain_f
            if abs(rl) > 1.0:
                pre_over += 1
            if abs(rr) > 1.0:
                pre_over += 1
            sl = math.tanh(rl * 1.04) * 0.966
            sr_v = math.tanh(rr * 1.04) * 0.966
            al, ar = abs(sl), abs(sr_v)
            if al > c_peak:
                c_peak = al
            if ar > c_peak:
                c_peak = ar
            c_sq += sl * sl + sr_v * sr_v
            il = int(round(sl * 32767.0))
            ir = int(round(sr_v * 32767.0))
            if abs(il) >= 32767:
                clipped += 1
            if abs(ir) >= 32767:
                clipped += 1
            pcm_arr.append(il)
            pcm_arr.append(ir)
        return pcm_arr.tobytes(), c_peak, c_sq, clipped, pre_over

    # --- Resumable multi-step job mode vs single-shot streaming mode ---
    is_job_mode = (max_wall_s is not None) or (job_meta is not None)
    if is_job_mode:
        jid = resume_job_id or ("rjob-" + uuid.uuid4().hex[:12])
        meta_path = jobs_dir / f"{jid}.meta.json"
        part_path = jobs_dir / (f"{jid}.wav.part" if fmt == "wav" else f"{jid}.pcm.part")
        prev_state_name: str | None = None

        if job_meta is None:
            rendered = 0
            peak_abs = 0.0
            sum_sq = 0.0
            clipped_samples = 0
            pre_overload_samples = 0
            chunks_written = 0
            # Run silent DSP pre-roll once at job creation when start_frame_abs > 0
            cur_pre = preroll_start_abs
            while cur_pre < start_frame_abs:
                step = min(chunk_frames_cap, start_frame_abs - cur_pre)
                _process_chunk(cur_pre, step)
                cur_pre += step
            with part_path.open("wb") as fh:
                if fmt == "wav":
                    _write_wav_header(fh, 0, sr)
        else:
            rendered = int(job_meta["rendered_frames"])
            peak_abs = float(job_meta["peak_abs"])
            sum_sq = float(job_meta["sum_sq"])
            clipped_samples = int(job_meta["clipped_samples"])
            pre_overload_samples = int(job_meta["pre_limiter_overload_samples"])
            chunks_written = int(job_meta["chunks_written"])
            prev_state_name = str(job_meta.get("state_file") or f"{jid}.state.bin")
            prev_state_path = jobs_dir / prev_state_name
            if not prev_state_path.is_file():
                raise ArrangementRenderError("render.corrupt_job", "Checkpoint DSP state file missing; restart render")
            _read_dsp_checkpoint(prev_state_path, dsp_states, rendered)

        header_bytes = 44 if fmt == "wav" else 0
        expected_offset = header_bytes + rendered * 4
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
                cf = min(chunk_frames_cap, total_frames - rendered)
                abs_f0 = start_frame_abs + rendered
                mix_l, mix_r = _process_chunk(abs_f0, cf)
                pcm_bytes, c_peak, c_sq, c_clip, c_over = _encode_pcm(mix_l, mix_r, 0, cf)
                fh.write(pcm_bytes)
                if c_peak > peak_abs:
                    peak_abs = c_peak
                sum_sq += c_sq
                clipped_samples += c_clip
                pre_overload_samples += c_over
                rendered += cf
                chunks_written += 1
                if max_wall_s is not None and rendered < total_frames and (time.monotonic() - t_wall_start) >= max_wall_s:
                    break
            fh.flush()

        if rendered < total_frames:
            # Write immutable generation-stamped DSP state file BEFORE publishing meta.json!
            # Interruption before meta.json replace leaves previous (meta, state_file) pair 100% intact!
            new_state_name = f"{jid}.state-{rendered}.bin"
            new_state_path = jobs_dir / new_state_name
            _write_dsp_checkpoint(new_state_path, dsp_states, ordered_tids, rendered)
            saved_meta = {
                "job_id": jid,
                "project_id": pid,
                "revision": rev,
                "format": fmt,
                "sample_rate": sr,
                "start_seconds": start_sec,
                "end_seconds": end_sec,
                "master_gain": master_gain_f,
                "target_name": target_name,
                "total_frames": total_frames,
                "rendered_frames": rendered,
                "state_file": new_state_name,
                "peak_abs": peak_abs,
                "sum_sq": sum_sq,
                "clipped_samples": clipped_samples,
                "pre_limiter_overload_samples": pre_overload_samples,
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
            return {
                "project_id": pid,
                "revision": rev,
                "job_id": jid,
                "done": False,
                "cancelled": False,
                "format": fmt,
                "sample_rate": sr,
                "progress_pct": round((rendered / float(total_frames)) * 100.0, 2),
                "rendered_seconds": round(rendered / float(sr), 3),
                "total_seconds": round(total_frames / float(sr), 3),
                "chunks_streamed": chunks_written,
                "backend_accel": _backend_accel_label(),
            }

        # Verify exact staging byte length before finalization!
        expected_final_size = header_bytes + total_frames * 4
        if part_path.stat().st_size != expected_final_size:
            raise ArrangementRenderError("render.corrupt_job", "Finalized staging size mismatch; restart render")

        # Finalize job cleanly
        tmp_final: Path | None = None
        try:
            if fmt == "wav":
                data_bytes = total_frames * 4
                with part_path.open("r+b") as fh:
                    _write_wav_header(fh, data_bytes, sr)
                sha256_hex, total_bytes = _sha256_file_streaming(part_path)
                part_path.replace(target_path)
            else:
                assert ffmpeg_bin is not None
                with tempfile.NamedTemporaryFile(dir=renders_dir, suffix=".flac.tmp", delete=False) as tf:
                    tmp_final = Path(tf.name)
                _encode_pcm_file_to_flac(ffmpeg_bin, part_path, tmp_final, sr)
                sha256_hex, total_bytes = _sha256_file_streaming(tmp_final)
                tmp_final.replace(target_path)
                tmp_final = None
        finally:
            if tmp_final is not None:
                tmp_final.unlink(missing_ok=True)
            _cleanup_job_files(jobs_dir, jid)

        rms = math.sqrt(sum_sq / float(max(1, total_frames * 2)))
        return {
            "project_id": pid,
            "revision": rev,
            "job_id": jid,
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
            "channels": 2,
            "sample_width": 2,
            "start_seconds": round(start_sec, 3),
            "end_seconds": round(end_sec, 3),
            "duration_s": round(total_frames / float(sr), 4),
            "chunks_streamed": chunks_written,
            "active_tracks": len(active_tracks),
            "peak_dbfs": round(20.0 * math.log10(max(1e-7, peak_abs)), 2),
            "rms_dbfs": round(20.0 * math.log10(max(1e-7, rms)), 2),
            "clipped_samples": clipped_samples,
            "pre_limiter_overload_samples": pre_overload_samples,
            "backend_accel": _backend_accel_label(),
        }

    # --- Single-shot direct streaming render (WAV or piped FLAC) ---
    peak_abs = 0.0
    sum_sq = 0.0
    clipped_samples = 0
    pre_overload_samples = 0
    chunks_written = 0

    tmp_path: Path | None = None
    wav_writer: wave.Wave_write | None = None
    ff_proc: subprocess.Popen | None = None
    ff_stderr_buf: bytearray | None = None
    ff_stderr_thr: threading.Thread | None = None
    stdin_closed = False

    try:
        with tempfile.NamedTemporaryFile(dir=renders_dir, suffix=f".{fmt}.tmp", delete=False) as tf:
            tmp_path = Path(tf.name)

        if fmt == "wav":
            wav_writer = wave.open(str(tmp_path), "wb")
            wav_writer.setnchannels(2)
            wav_writer.setsampwidth(2)
            wav_writer.setframerate(sr)
        else:
            assert ffmpeg_bin is not None
            ff_proc = subprocess.Popen(
                [
                    ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "s16le", "-ar", str(sr), "-ac", "2", "-i", "pipe:0",
                    "-c:a", "flac", "-compression_level", "5", "-f", "flac", str(tmp_path),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            ff_stderr_buf, ff_stderr_thr = _start_stderr_drain(ff_proc.stderr)

        # Silent-output DSP pre-roll on timeline-aligned subblocks when start_frame_abs > 0
        cur_pre = preroll_start_abs
        while cur_pre < start_frame_abs:
            step = min(chunk_frames_cap, start_frame_abs - cur_pre)
            _process_chunk(cur_pre, step)
            cur_pre += step

        rendered = 0
        while rendered < total_frames:
            cf = min(chunk_frames_cap, total_frames - rendered)
            abs_f0 = start_frame_abs + rendered
            mix_l, mix_r = _process_chunk(abs_f0, cf)
            pcm_bytes, c_peak, c_sq, c_clip, c_over = _encode_pcm(mix_l, mix_r, 0, cf)
            if c_peak > peak_abs:
                peak_abs = c_peak
            sum_sq += c_sq
            clipped_samples += c_clip
            pre_overload_samples += c_over

            if wav_writer is not None:
                wav_writer.writeframes(pcm_bytes)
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

            rendered += cf
            chunks_written += 1

        if wav_writer is not None:
            wav_writer.close()
            wav_writer = None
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
        if wav_writer is not None:
            try:
                wav_writer.close()
            except Exception:
                pass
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

    rms = math.sqrt(sum_sq / float(max(1, total_frames * 2)))
    return {
        "project_id": pid,
        "revision": rev,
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
        "channels": 2,
        "sample_width": 2,
        "start_seconds": round(start_sec, 3),
        "end_seconds": round(end_sec, 3),
        "duration_s": round(total_frames / float(sr), 4),
        "chunks_streamed": chunks_written,
        "active_tracks": len(active_tracks),
        "peak_dbfs": round(20.0 * math.log10(max(1e-7, peak_abs)), 2),
        "rms_dbfs": round(20.0 * math.log10(max(1e-7, rms)), 2),
        "clipped_samples": clipped_samples,
        "pre_limiter_overload_samples": pre_overload_samples,
        "backend_accel": _backend_accel_label(),
    }
