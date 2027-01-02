"""The Master Bus: one track that every other track ends in.

Its record has the ID t-master and holds an ordinary fx_chain. arrangement_render sends the summed
mix through that chain, and then through its own 4x true-peak limiter and TPDF dither. Stems,
freezes and bounces are taken before the Master Bus.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import struct
import time
import wave

import audio_meter
import backends
import db
import fx

try:
    import numpy as _np  # type: ignore
except ImportError:  # pragma: no cover
    _np = None

MASTER_ID = "t-master"
DEFAULT_CEILING_DBTP = -1.0
ACTIONS = ("get_chain", "set_chain", "auto_master", "match_reference")

# Five tonal-balance bands (Hz) and neutral commercial master target curve (dB rel. overall RMS).
REFERENCE_BANDS: tuple[tuple[str, float, float, str, float, float], ...] = (
    # (name, lo_hz, hi_hz, eq_type, eq_freq_hz, eq_q)
    ("sub_bass", 20.0, 120.0, "lowshelf", 80.0, 0.75),
    ("low_mid", 120.0, 450.0, "peak", 250.0, 1.0),
    ("mid", 450.0, 2200.0, "peak", 1000.0, 0.9),
    ("presence", 2200.0, 6500.0, "peak", 3800.0, 0.9),
    ("air", 6500.0, 18000.0, "highshelf", 10000.0, 0.707),
)
NEUTRAL_BANDS_DB: dict[str, float] = {
    "sub_bass": -4.5,
    "low_mid": -6.5,
    "mid": -6.5,
    "presence": -9.5,
    "air": -11.5,
}
NEUTRAL_STEREO_WIDTH = 0.65
_FFT_SIZE = 4096
_MAX_ANALYSIS_WINDOWS = 24
_MIN_BAND_DB = -60.0


class MasterError(backends.BackendError):
    """A Master Bus request that cannot be carried out."""


def _bands(*bands):
    return [dict(zip(("type", "freq", "gain", "q", "mode"), band)) for band in bands]


# The settings of each processor, in signal order. Every profile ends in the true-peak limiter.
PROFILES = {
    "club_techno": {
        "eq_pro": {"bands": _bands(("highpass", 28, 0, .707, "stereo"), ("lowshelf", 62, 1.5, .8, "stereo"),
                                   ("peak", 280, -1.5, 1, "mid"), ("highshelf", 9500, 1.5, .707, "side"))},
        "comp_pro": dict(mode="vca", threshold=-16, ratio=2, knee=6, attack=.03, release=.12, sc_hpf_hz=110,
                         rms_mix=.5, makeup_db=1.5),
        "ms_imager": dict(width=1.1, mono_below_hz=130),
        "saturator_os": dict(mode="tape", drive=1.6, tone=18000, wet=.25),
        "limiter_tp": dict(lookahead_ms=5, release_ms=50),
    },
    "streaming_balanced": {
        "eq_pro": {"bands": _bands(("highpass", 25, 0, .707, "stereo"), ("peak", 250, -.8, .9, "stereo"),
                                   ("highshelf", 11000, 1, .707, "stereo"))},
        "comp_pro": dict(mode="vca", threshold=-18, ratio=1.6, knee=10, attack=.03, release=.2, sc_hpf_hz=90,
                         rms_mix=.7, makeup_db=1),
        "ms_imager": dict(width=1.05, mono_below_hz=130),
        "limiter_tp": dict(lookahead_ms=5, release_ms=80),
    },
    "jazz_acoustic": {
        "eq_pro": {"bands": _bands(("highpass", 25, 0, .707, "stereo"), ("lowshelf", 110, .5, .707, "stereo"),
                                   ("highshelf", 10000, .8, .707, "stereo"))},
        "comp_pro": dict(mode="opto", threshold=-16, ratio=1.4, knee=12, attack=.03, release=.25, sc_hpf_hz=80,
                         rms_mix=1, makeup_db=.5),
        "ms_imager": dict(width=1, mono_below_hz=130),
        "limiter_tp": dict(lookahead_ms=6, release_ms=150),
    },
    "rock_metal": {
        "eq_pro": {"bands": _bands(("highpass", 32, 0, .707, "stereo"), ("peak", 90, 1, 1, "stereo"),
                                   ("peak", 350, -1.5, .9, "stereo"), ("peak", 3200, 1, .8, "mid"),
                                   ("highshelf", 9000, 1.2, .707, "stereo"))},
        "comp_pro": dict(mode="vca", threshold=-16, ratio=2.2, knee=4, attack=.02, release=.1, sc_hpf_hz=100,
                         rms_mix=.4, makeup_db=1.5),
        "ms_imager": dict(width=1.1, mono_below_hz=130),
        "saturator_os": dict(mode="tube", drive=1.5, tone=17000, wet=.2),
        "limiter_tp": dict(lookahead_ms=4, release_ms=50),
    },
    "orchestral_wide": {
        "eq_pro": {"bands": _bands(("highpass", 20, 0, .707, "stereo"), ("highshelf", 9000, 1, .707, "side"))},
        "comp_pro": dict(mode="opto", threshold=-14, ratio=1.3, knee=12, attack=.05, release=.4, sc_hpf_hz=60,
                         rms_mix=1, makeup_db=.3),
        "ms_imager": dict(width=1.2, mono_below_hz=130),
        "limiter_tp": dict(lookahead_ms=8, release_ms=200),
    },
    "hiphop_trap": {
        "eq_pro": {"bands": _bands(("highpass", 24, 0, .707, "stereo"), ("lowshelf", 55, 2, .8, "stereo"),
                                   ("peak", 300, -1.5, 1, "mid"), ("highshelf", 10000, 1.5, .707, "stereo"))},
        "comp_pro": dict(mode="fet", threshold=-14, ratio=2, knee=6, attack=.03, release=.1, sc_hpf_hz=120,
                         rms_mix=.3, makeup_db=1),
        "ms_imager": dict(width=1.08, mono_below_hz=130),
        "saturator_os": dict(mode="tape", drive=1.8, tone=18000, wet=.3),
        "limiter_tp": dict(lookahead_ms=5, release_ms=60),
    },
}


def is_master(track: dict) -> bool:
    """Whether a track record is the Master Bus. Older editors store it as a plain bus."""
    return track.get("id") == MASTER_ID or track.get("kind") == "master"


def find(tracks) -> dict | None:
    found = [t for t in tracks or () if isinstance(t, dict) and is_master(t)]
    return next((t for t in found if t.get("id") == MASTER_ID), found[0] if found else None)


def ceiling(track: dict | None) -> float | None:
    """The ceiling in dBTP that the last active limiter of a Master Bus asks for."""
    for effect in reversed((track or {}).get("fx_chain") or []):
        if isinstance(effect, dict) and effect.get("type") == "limiter_tp" and effect.get("enabled", True) is not False:
            value = (effect.get("params") or {}).get("ceiling_dbtp", DEFAULT_CEILING_DBTP)
            return float(value) if type(value) in (int, float) and -24 <= value <= 0 else None
    return None


def _finite_range(value, name: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MasterError("daw.bad_field", f"{name} must be between {low} and {high}")
    fval = float(value)
    if not math.isfinite(fval) or not (low <= fval <= high):
        raise MasterError("daw.bad_field", f"{name} must be between {low} and {high}")
    return fval


def profile_chain(profile: str, ceiling_dbtp: float = DEFAULT_CEILING_DBTP) -> list[dict]:
    """Return the normalized rack of a mastering profile."""
    if profile not in PROFILES:
        raise MasterError("daw.bad_field", f"profile must be one of {', '.join(PROFILES)}")
    limit = _finite_range(ceiling_dbtp, "ceiling_dbtp", -24, 0)
    settings = deepcopy(PROFILES[profile])
    settings["limiter_tp"]["ceiling_dbtp"] = limit
    return fx.normalize([{"type": kind, "params": params} for kind, params in settings.items()])


def _decode_pcm_lr(raw: bytes, channels: int, sample_width: int) -> tuple[list[float], list[float]]:
    frame_bytes = channels * sample_width
    nframes = len(raw) // frame_bytes
    if nframes <= 0:
        return [], []
    usable = nframes * frame_bytes
    scale = 1.0 / float(1 << (8 * sample_width - 1))

    if _np is not None and sample_width in (2, 4):
        dtype = "<i2" if sample_width == 2 else "<i4"
        arr = _np.frombuffer(raw[:usable], dtype=dtype).astype(_np.float64) * scale
        if channels == 1:
            left = arr.tolist()
            return left, list(left)
        mat = arr.reshape(nframes, channels)
        return mat[:, 0].tolist(), mat[:, 1].tolist()

    if sample_width == 1:
        samples = [(b - 128) * scale for b in raw[:usable]]
    elif sample_width == 3:
        samples = [
            int.from_bytes(raw[i : i + 3], "little", signed=True) * scale
            for i in range(0, usable, 3)
        ]
    else:
        fmt = "h" if sample_width == 2 else "i"
        samples = [s * scale for s in struct.unpack(f"<{usable // sample_width}{fmt}", raw[:usable])]

    if channels == 1:
        return samples, list(samples)
    return samples[0::channels], samples[1::channels]


def _hann_window(n: int) -> list[float]:
    if n <= 1:
        return [1.0] * max(0, n)
    return [0.5 - 0.5 * math.cos(math.tau * i / (n - 1)) for i in range(n)]


def _rfft_power_stdlib(samples: list[float], n: int) -> list[float]:
    """Iterative radix-2 Cooley-Tukey FFT returning one-sided |X[k]|^2 for k=0..n//2."""
    x = [complex(samples[i], 0.0) if i < len(samples) else 0j for i in range(n)]
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            x[i], x[j] = x[j], x[i]
    length = 2
    while length <= n:
        half = length >> 1
        angle = -math.tau / length
        w_step = complex(math.cos(angle), math.sin(angle))
        for start in range(0, n, length):
            w = 1.0 + 0.0j
            for k in range(half):
                u = x[start + k]
                v = x[start + k + half] * w
                x[start + k] = u + v
                x[start + k + half] = u - v
                w *= w_step
        length <<= 1
    half_n = n // 2 + 1
    return [x[k].real * x[k].real + x[k].imag * x[k].imag for k in range(half_n)]


def _accumulate_window_spectrum(
    left: list[float],
    right: list[float],
    sample_rate: int,
    band_powers: dict[str, float],
    bin_ranges: list[tuple[str, int, int]],
) -> tuple[float, float, float]:
    """Accumulate one Hann-windowed FFT frame into band_powers; return (total_p, e_m, e_s)."""
    seg_len = min(len(left), len(right), _FFT_SIZE)
    if seg_len <= 0:
        return 0.0, 0.0, 0.0

    if _np is not None:
        arr_l = _np.asarray(left[:seg_len], dtype=_np.float64)
        arr_r = _np.asarray(right[:seg_len], dtype=_np.float64)
        mid = 0.5 * (arr_l + arr_r)
        side = 0.5 * (arr_l - arr_r)
        e_m = float(_np.dot(mid, mid))
        e_s = float(_np.dot(side, side))
        win = _np.hanning(seg_len) if seg_len > 1 else _np.ones(seg_len, dtype=_np.float64)
        wl = arr_l * win
        wr = arr_r * win
        if seg_len < _FFT_SIZE:
            wl = _np.pad(wl, (0, _FFT_SIZE - seg_len))
            wr = _np.pad(wr, (0, _FFT_SIZE - seg_len))
        sl = _np.fft.rfft(wl)
        sr_spec = _np.fft.rfft(wr)
        mag2 = 0.5 * (
            (sl.real * sl.real + sl.imag * sl.imag)
            + (sr_spec.real * sr_spec.real + sr_spec.imag * sr_spec.imag)
        )
        # One-sided Parseval weighting: interior bins count twice (positive + negative freq).
        mag2[1:-1] *= 2.0
        total_p = float(_np.sum(mag2))
        for name, lo_bin, hi_bin in bin_ranges:
            if hi_bin > lo_bin:
                band_powers[name] += float(_np.sum(mag2[lo_bin:hi_bin]))
        return total_p, e_m, e_s

    e_m = 0.0
    e_s = 0.0
    for a, b in zip(left[:seg_len], right[:seg_len]):
        m = 0.5 * (a + b)
        s = 0.5 * (a - b)
        e_m += m * m
        e_s += s * s
    win = _hann_window(seg_len)
    wl = [left[i] * win[i] for i in range(seg_len)]
    wr = [right[i] * win[i] for i in range(seg_len)]
    pl = _rfft_power_stdlib(wl, _FFT_SIZE)
    pr = _rfft_power_stdlib(wr, _FFT_SIZE)
    half_n = _FFT_SIZE // 2
    weighted = [
        (0.5 * (pl[k] + pr[k])) * (1.0 if k in (0, half_n) else 2.0)
        for k in range(half_n + 1)
    ]
    total_p = sum(weighted)
    for name, lo_bin, hi_bin in bin_ranges:
        if hi_bin > lo_bin:
            band_powers[name] += sum(weighted[lo_bin:hi_bin])
    return total_p, e_m, e_s


def _compute_bin_ranges(sample_rate: int) -> list[tuple[str, int, int]]:
    nyquist = sample_rate * 0.5
    half_n = _FFT_SIZE // 2
    bin_hz = sample_rate / float(_FFT_SIZE)
    ranges: list[tuple[str, int, int]] = []
    for idx, (name, lo_hz, hi_hz, *_rest) in enumerate(REFERENCE_BANDS):
        eff_hi = min(hi_hz, nyquist)
        if lo_hz >= nyquist:
            ranges.append((name, half_n + 1, half_n + 1))
            continue
        lo_bin = max(1, int(math.ceil(lo_hz / bin_hz)))
        if idx == len(REFERENCE_BANDS) - 1:
            hi_bin = min(half_n + 1, int(math.floor(eff_hi / bin_hz)) + 1)
        else:
            hi_bin = min(half_n + 1, int(math.ceil(eff_hi / bin_hz)))
        ranges.append((name, lo_bin, max(lo_bin, hi_bin)))
    return ranges


def analyze_reference_profile(app_dir: Path, wav_path: Path | str) -> dict:
    """Measure 5-band tonal balance, loudness, true peak, correlation, and stereo width."""
    root = Path(app_dir)
    raw_path = str(wav_path) if isinstance(wav_path, Path) else wav_path
    try:
        target, display_path = audio_meter.resolve_meter_wav_path(root, raw_path)
        meter = audio_meter.analyze_wav(root, {"wav_path": raw_path})
    except audio_meter.AudioMeterError as exc:
        code = "daw.not_found" if exc.code == "audio_meter.not_found" else exc.code
        raise MasterError(code, str(exc)) from None

    sample_rate = int(meter["sample_rate"])
    channels = int(meter["channels"])
    band_powers = {name: 0.0 for name, *_ in REFERENCE_BANDS}
    bin_ranges = _compute_bin_ranges(sample_rate)
    total_power = 0.0
    total_em = 0.0
    total_es = 0.0

    try:
        if target.suffix.lower() == ".wav":
            with audio_meter.open_wav(target) as wf:
                nframes, sw, ch = wf.frames, wf.width, wf.channels
                if nframes <= _FFT_SIZE:
                    starts = [0]
                else:
                    span = nframes - _FFT_SIZE
                    win_count = min(_MAX_ANALYSIS_WINDOWS, max(1, nframes // _FFT_SIZE))
                    if win_count == 1:
                        starts = [0]
                    else:
                        starts = [int(round(span * i / float(win_count - 1))) for i in range(win_count)]
                for pos in starts:
                    wf.setpos(pos)
                    raw = wf.readframes(_FFT_SIZE)
                    if wf.is_float:
                        left, right = audio_meter.decode_float_stereo(raw, sw, ch)
                    else:
                        left, right = _decode_pcm_lr(raw, ch, sw)
                    tp, em, es = _accumulate_window_spectrum(left, right, sample_rate, band_powers, bin_ranges)
                    total_power += tp
                    total_em += em
                    total_es += es
        else:
            with audio_meter._pcm_reader(root, target) as (wf, _nframes):
                sw = int(wf.getsampwidth())
                ch = int(wf.getnchannels())
                chunk_idx = 0
                analyzed = 0
                while analyzed < 64:
                    raw = wf.readframes(_FFT_SIZE)
                    if not raw:
                        break
                    # Analyze first 16 chunks densely, then stride every 4th chunk to stay fast & bounded.
                    if chunk_idx < 16 or chunk_idx % 4 == 0:
                        left, right = _decode_pcm_lr(raw, ch, sw)
                        tp, em, es = _accumulate_window_spectrum(left, right, sample_rate, band_powers, bin_ranges)
                        total_power += tp
                        total_em += em
                        total_es += es
                        analyzed += 1
                    chunk_idx += 1
    except audio_meter.AudioMeterError as exc:
        raise MasterError(exc.code, str(exc)) from None
    except (wave.Error, struct.error, OSError, ValueError) as exc:
        raise MasterError("audio_meter.invalid_wav", f"Failed to analyze reference audio: {exc}") from None

    is_silent = total_power <= 1e-12 or float(meter["peak_linear"]) <= audio_meter.SILENCE_LINEAR
    if is_silent:
        bands_db = {name: _MIN_BAND_DB for name, *_ in REFERENCE_BANDS}
        stereo_width = 0.0
    else:
        bands_db = {}
        for name, *_ in REFERENCE_BANDS:
            ratio = max(1e-12, band_powers[name] / total_power)
            bands_db[name] = round(max(_MIN_BAND_DB, min(0.0, 10.0 * math.log10(ratio))), 2)
        if channels == 1:
            stereo_width = 0.0
        else:
            ms_total = max(1e-12, total_em + total_es)
            stereo_width = round(min(2.0, max(0.0, math.sqrt(2.0 * total_es / ms_total))), 4)

    return {
        "path": display_path,
        "sample_rate": sample_rate,
        "channels": channels,
        "duration_s": float(meter["duration_s"]),
        "integrated_lufs": float(meter["integrated_lufs"]),
        "true_peak_dbtp": float(meter["true_peak_dbtp"]),
        "rms_dbfs": float(meter["rms_dbfs"]),
        "stereo_correlation": float(meter["stereo_correlation"]),
        "stereo_width": stereo_width,
        "is_silent": is_silent,
        "bands": bands_db,
        "band_ranges_hz": {name: [int(lo), int(hi)] for name, lo, hi, *_ in REFERENCE_BANDS},
    }


def _extract_bands(profile: dict, label: str) -> dict[str, float]:
    if not isinstance(profile, dict):
        raise MasterError("daw.bad_field", f"{label} must be an object")
    src = profile.get("bands") if isinstance(profile.get("bands"), dict) else profile
    out: dict[str, float] = {}
    for name, *_ in REFERENCE_BANDS:
        val = src.get(name)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise MasterError("daw.bad_field", f"{label} missing numeric band {name!r}")
        out[name] = float(val)
    return out


def compute_eq_deltas(
    reference_profile: dict,
    mix_profile: dict | None = None,
    *,
    max_band_db: float = 4.0,
) -> dict[str, float]:
    """Compute bounded per-band EQ deltas (dB) to nudge mix_profile toward reference_profile."""
    limit = _finite_range(max_band_db, "max_band_db", 0.5, 6.0)
    ref_bands = _extract_bands(reference_profile, "reference_profile")
    if reference_profile.get("is_silent"):
        return {name: 0.0 for name, *_ in REFERENCE_BANDS}
    mix_bands = _extract_bands(mix_profile, "mix_profile") if mix_profile is not None else NEUTRAL_BANDS_DB
    deltas: dict[str, float] = {}
    for name, *_ in REFERENCE_BANDS:
        raw_delta = ref_bands[name] - mix_bands[name]
        clamped = max(-limit, min(limit, raw_delta))
        deltas[name] = round(clamped, 2)
    return deltas


def build_matched_chain(
    reference_profile: dict,
    mix_profile: dict | None = None,
    *,
    base_profile: str = "streaming_balanced",
    ceiling_dbtp: float = DEFAULT_CEILING_DBTP,
    max_band_db: float = 4.0,
) -> list[dict]:
    """Build a normalized Master Bus chain matched gently to reference_profile."""
    if base_profile not in PROFILES:
        raise MasterError("daw.bad_field", f"profile must be one of {', '.join(PROFILES)}")
    ceil_val = _finite_range(ceiling_dbtp, "ceiling_dbtp", -24, 0)
    deltas = compute_eq_deltas(reference_profile, mix_profile, max_band_db=max_band_db)

    eq_bands = [
        {"type": "highpass", "freq": 25.0, "gain": 0.0, "q": 0.707, "mode": "stereo"},
    ]
    for name, _lo, _hi, eq_type, eq_freq, eq_q in REFERENCE_BANDS:
        eq_bands.append({
            "type": eq_type,
            "freq": eq_freq,
            "gain": deltas[name],
            "q": eq_q,
            "mode": "stereo",
        })

    settings = deepcopy(PROFILES[base_profile])
    settings["eq_pro"] = {"bands": eq_bands}

    base_width = float(settings["ms_imager"].get("width", 1.0))
    ref_width = float(reference_profile.get("stereo_width", NEUTRAL_STEREO_WIDTH))
    mix_width = float((mix_profile or {}).get("stereo_width", NEUTRAL_STEREO_WIDTH))
    ref_corr = float(reference_profile.get("stereo_correlation", 0.55))
    if reference_profile.get("is_silent"):
        target_width = base_width
    elif ref_corr < 0.0:
        # Never chase an out-of-phase reference; keep width phase-safe.
        target_width = min(base_width, 0.95)
    else:
        delta_w = max(-0.25, min(0.25, (ref_width - mix_width) * 0.55))
        target_width = round(max(0.75, min(1.35, base_width + delta_w)), 3)
    settings["ms_imager"] = {
        **settings["ms_imager"],
        "width": target_width,
        "mono_below_hz": 130,
    }
    settings["limiter_tp"]["ceiling_dbtp"] = ceil_val
    return fx.normalize([{"type": kind, "params": params} for kind, params in settings.items()])


def _project(con, pid):
    row = con.execute("SELECT revision FROM daw_projects WHERE id=?", (pid,)).fetchone() if isinstance(pid, str) else None
    if row is None:
        raise MasterError("daw.not_found", f"Missing project {pid!r}")
    return int(row[0])


def _tracks(con, pid):
    rows = con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section='tracks' ORDER BY id", (pid,))
    return [json.loads(raw) for (raw,) in rows]


def _audio_ref_path(con, pid: str, ref_id: str) -> str:
    row = con.execute(
        "SELECT record_json FROM daw_records WHERE project_id=? AND section='audio_refs' AND id=?",
        (pid, ref_id),
    ).fetchone()
    if row is None:
        raise MasterError("daw.not_found", f"Audio reference {ref_id!r} not found")
    rec = json.loads(row[0])
    rel = rec.get("relative_path")
    if not isinstance(rel, str) or not rel.strip():
        raise MasterError("daw.bad_field", f"Audio reference {ref_id!r} has no relative_path")
    return rel.strip()


def _summary(pid, revision, track, action):
    return {"project_id": pid, "revision": revision, "action": action, "track_id": (track or {}).get("id", MASTER_ID),
            "chain": (track or {}).get("fx_chain") or [], "exists": track is not None}


def _merge_matched_chain(existing_chain: list[dict], matched_chain: list[dict], ceiling_dbtp: float) -> list[dict]:
    """Merge bounded reference-match EQ, stereo width, and true-peak limiter into an existing rack
    without wiping unrelated user inserts (e.g. VST3, highpass, delay) or overflowing MAX_CHAIN."""
    if not existing_chain:
        return matched_chain
    chain = [deepcopy(item) for item in existing_chain if isinstance(item, dict)]

    def _upsert_before_limiter(insert_type: str, params: dict) -> None:
        for item in chain:
            if item.get("type") == insert_type and item.get("enabled", True):
                if insert_type == "eq_pro":
                    # Merge matched peaking/shelf bands into existing eq_pro without evicting user HPF/LPF.
                    cur_bands = [deepcopy(b) for b in (item.get("params") or {}).get("bands", []) if isinstance(b, dict)]
                    for nb in params.get("bands", []):
                        if nb.get("type") == "highpass":
                            continue
                        freq = float(nb.get("freq", 1000.0))
                        idx = next(
                            (i for i, b in enumerate(cur_bands)
                             if b.get("type") == nb.get("type") and abs(float(b.get("freq", 0.0)) - freq) <= max(40.0, freq * 0.25)),
                            None,
                        )
                        if idx is not None:
                            cur_bands[idx] = {**cur_bands[idx], "gain": nb["gain"], "q": nb.get("q", cur_bands[idx].get("q", 1.0))}
                        elif len(cur_bands) < 8:
                            cur_bands.append(deepcopy(nb))
                    item["params"] = {**(item.get("params") or {}), "bands": cur_bands}
                else:
                    item["params"] = {**(item.get("params") or {}), **params}
                return
        if len(chain) >= fx.MAX_CHAIN:
            return
        lim_idx = next((i for i, it in enumerate(chain) if it.get("type") in ("limiter_tp", "limiter")), len(chain))
        chain.insert(lim_idx, {"type": insert_type, "enabled": True, "params": deepcopy(params)})

    for item in matched_chain:
        kind = item.get("type")
        if kind in ("eq_pro", "ms_imager"):
            _upsert_before_limiter(kind, item.get("params") or {})

    lim_indices = [i for i, it in enumerate(chain) if it.get("type") == "limiter_tp"]
    if lim_indices:
        last_lim = chain[lim_indices[-1]]
        last_lim["enabled"] = True
        last_lim["params"] = {**(last_lim.get("params") or {}), "ceiling_dbtp": float(ceiling_dbtp), "oversample": 4}
    elif len(chain) < fx.MAX_CHAIN:
        chain.append({"type": "limiter_tp", "enabled": True, "params": {"ceiling_dbtp": float(ceiling_dbtp), "oversample": 4, "lookahead_ms": 5.0}})

    return fx.normalize(chain)


def _persist_track(con, pid, chain, profile=None, reference_match=None):
    # An existing record keeps its name, level and kind. Only the rack changes.
    track = find(_tracks(con, pid)) or {"id": MASTER_ID, "name": "Master", "kind": "master", "gain": 1.0, "pan": 0.0}
    track = dict(track, fx_chain=chain)
    if profile:
        track["master_profile"] = profile
    else:
        track.pop("master_profile", None)
    if reference_match is not None:
        track["reference_match"] = reference_match
    else:
        track.pop("reference_match", None)
    raw = json.dumps(track, separators=(",", ":"))
    if len(json.dumps({"ok": True, "records": [raw]}).encode()) >= 35000:
        raise MasterError("daw.response_too_large", "Record exceeds the project readback limit")
    con.execute("INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,'tracks',?,?)",
                (pid, track["id"], raw))
    return track


def _apply(con, pid, args):
    """Write the new chain and return the saved record."""
    if args["action"] == "auto_master":
        profile = args.get("profile", "streaming_balanced")
        chain = profile_chain(profile, args.get("ceiling_dbtp", DEFAULT_CEILING_DBTP))
    else:
        profile = None
        try:
            chain = fx.normalize(args.get("chain"))
        except ValueError as exc:
            raise MasterError("daw.bad_field", str(exc)) from exc
    return _persist_track(con, pid, chain, profile=profile)


def _match_reference_action(app_dir: Path, con, pid: str, args: dict, request: str, expected: int, digest: str) -> dict:
    base_profile = args.get("profile", "streaming_balanced")
    if base_profile not in PROFILES:
        raise MasterError("daw.bad_field", f"profile must be one of {', '.join(PROFILES)}")
    ceil_val = _finite_range(args.get("ceiling_dbtp", DEFAULT_CEILING_DBTP), "ceiling_dbtp", -24, 0)
    max_band_db = _finite_range(args.get("max_band_db", 4.0), "max_band_db", 0.5, 6.0)

    raw_ref_path = args.get("reference_wav_path")
    raw_ref_id = args.get("reference_audio_ref_id")
    if raw_ref_path is not None and not isinstance(raw_ref_path, (str, Path)):
        raise MasterError("daw.bad_field", "reference_wav_path must be a string")
    if raw_ref_id is not None and not isinstance(raw_ref_id, str):
        raise MasterError("daw.bad_field", "reference_audio_ref_id must be a string")
    ref_path_str = str(raw_ref_path).strip() if raw_ref_path is not None else ""
    ref_id_str = (raw_ref_id or "").strip()
    if bool(ref_path_str) == bool(ref_id_str):
        raise MasterError(
            "daw.bad_field",
            "Provide exactly one of reference_wav_path or reference_audio_ref_id",
        )

    raw_mix_path = args.get("mix_wav_path")
    raw_mix_id = args.get("mix_audio_ref_id")
    if raw_mix_path is not None and not isinstance(raw_mix_path, (str, Path)):
        raise MasterError("daw.bad_field", "mix_wav_path must be a string")
    if raw_mix_id is not None and not isinstance(raw_mix_id, str):
        raise MasterError("daw.bad_field", "mix_audio_ref_id must be a string")
    mix_path_str = str(raw_mix_path).strip() if raw_mix_path is not None else ""
    mix_id_str = (raw_mix_id or "").strip()
    if mix_path_str and mix_id_str:
        raise MasterError("daw.bad_field", "Provide at most one of mix_wav_path or mix_audio_ref_id")

    with db.read_tx(con):
        revision = _project(con, pid)
        seen = con.execute(
            "SELECT tool, args_sha256, response_json FROM daw_requests WHERE project_id=? AND request_id=?",
            (pid, request),
        ).fetchone()
        if seen is not None:
            if seen[0] != "master_action" or seen[1] != digest:
                raise MasterError("daw.request_conflict", "request_id already used with a different or unverifiable command")
            return json.loads(seen[2])
        if revision != expected:
            raise MasterError("daw.revision_conflict", "Revision conflict", current_revision=revision)
        if ref_id_str:
            ref_path_str = _audio_ref_path(con, pid, ref_id_str)
        if mix_id_str:
            mix_path_str = _audio_ref_path(con, pid, mix_id_str)

    # Analyze outside the SQLite write lock.
    reference_profile = analyze_reference_profile(app_dir, ref_path_str)
    mix_profile = analyze_reference_profile(app_dir, mix_path_str) if mix_path_str else None
    eq_deltas_db = compute_eq_deltas(reference_profile, mix_profile, max_band_db=max_band_db)
    chain = build_matched_chain(
        reference_profile,
        mix_profile,
        base_profile=base_profile,
        ceiling_dbtp=ceil_val,
        max_band_db=max_band_db,
    )
    ref_lufs = float(reference_profile["integrated_lufs"])
    target_lufs = -14.0 if reference_profile.get("is_silent") else round(max(-24.0, min(-6.0, ref_lufs)), 2)

    with db.tx(con):
        revision = _project(con, pid)
        seen = con.execute(
            "SELECT tool, args_sha256, response_json FROM daw_requests WHERE project_id=? AND request_id=?",
            (pid, request),
        ).fetchone()
        if seen is not None:
            if seen[0] != "master_action" or seen[1] != digest:
                raise MasterError("daw.request_conflict", "request_id already used with a different or unverifiable command")
            return json.loads(seen[2])
        if revision != expected:
            raise MasterError("daw.revision_conflict", "Revision conflict", current_revision=revision)
        ref_meta = {
            "path": reference_profile["path"],
            "eq_deltas_db": eq_deltas_db,
            "target_lufs": target_lufs,
        }
        existing_master = find(_tracks(con, pid))
        existing_chain = (existing_master or {}).get("fx_chain") or []
        final_chain = _merge_matched_chain(existing_chain, chain, ceil_val)
        track = _persist_track(con, pid, final_chain, profile=base_profile, reference_match=ref_meta)
        now = time.time_ns()
        con.execute("UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?", (revision + 1, now, pid))
        db.bump(con, "master_action", now)
        result = {
            **_summary(pid, revision + 1, track, "match_reference"),
            "profile": base_profile,
            "ceiling_dbtp": ceiling(track),
            "target_lufs": target_lufs,
            "eq_deltas_db": eq_deltas_db,
            "reference_profile": reference_profile,
        }
        if mix_profile is not None:
            result["mix_profile"] = mix_profile
        con.execute(
            "INSERT INTO daw_requests (project_id, request_id, tool, args_sha256, response_json, created_at_ns) "
            "VALUES (?,?,?,?,?,?)",
            (pid, request, "master_action", digest, json.dumps(result, separators=(",", ":")), now),
        )
        db.prune_requests(con, pid)
    return result


def master_action(app_dir: Path, con, project: dict, args: dict) -> dict:
    """Read the Master Bus rack, replace it, set up a mastering profile, or match a reference.

    set_chain, auto_master and match_reference need a request_id and the expected_revision.
    Repeating a request_id with the same arguments returns the first answer without changing anything.
    """
    action, pid = args.get("action"), args.get("project_id", (project or {}).get("id"))
    if action not in ACTIONS:
        raise MasterError("daw.bad_field", f"action must be one of {', '.join(ACTIONS)}")
    if project and project.get("id") != pid:
        raise MasterError("daw.bad_field", "Invalid project_id")
    if action == "get_chain":
        with db.read_tx(con):
            revision = _project(con, pid)
            track = find(_tracks(con, pid))
        limit = ceiling(track)
        return {**_summary(pid, revision, track, action),
                "ceiling_dbtp": DEFAULT_CEILING_DBTP if limit is None else limit,
                "profile": (track or {}).get("master_profile"), "profiles": list(PROFILES)}

    request, expected = args.get("request_id"), args.get("expected_revision")
    if (not isinstance(request, str) or not request.strip() or len(request) > 128
            or type(expected) is not int or expected < 1):
        raise MasterError("daw.bad_field", "request_id and a positive expected_revision are required")
    request = request.strip()
    canonical = {k: (str(v) if isinstance(v, Path) else v) for k, v in args.items()}
    canonical["project_id"] = pid
    digest = hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if action == "match_reference":
        return _match_reference_action(app_dir, con, pid, args, request, expected, digest)

    with db.tx(con):
        revision = _project(con, pid)
        seen = con.execute("SELECT tool, args_sha256, response_json FROM daw_requests WHERE project_id=? AND request_id=?",
                           (pid, request)).fetchone()
        if seen is not None:
            if seen[0] != "master_action" or seen[1] != digest:
                raise MasterError("daw.request_conflict", "request_id already used with a different or unverifiable command")
            return json.loads(seen[2])
        if revision != expected:
            raise MasterError("daw.revision_conflict", "Revision conflict", current_revision=revision)
        track = _apply(con, pid, args)
        now = time.time_ns()
        con.execute("UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?", (revision + 1, now, pid))
        db.bump(con, "master_action", now)
        result = _summary(pid, revision + 1, track, action)
        if "master_profile" in track:
            result.update(profile=track["master_profile"], ceiling_dbtp=ceiling(track))
        con.execute("INSERT INTO daw_requests (project_id, request_id, tool, args_sha256, response_json, created_at_ns) "
                    "VALUES (?,?,?,?,?,?)",
                    (pid, request, "master_action", digest, json.dumps(result, separators=(",", ":")), now))
        db.prune_requests(con, pid)
    return result
