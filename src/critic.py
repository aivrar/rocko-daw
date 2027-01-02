"""Full-program listening, optional offline model inference and planted-fault controls."""
from __future__ import annotations

from functools import lru_cache
import json
import math
import operator
from pathlib import Path
import re
import statistics
import sys
import tempfile
import wave

import audio_analysis
import audio_meter
import backends
import genres
import music_theory
import sample_prep
import worker

try:
    import numpy as _np
except ImportError:
    _np = None


class CriticError(backends.BackendError):
    pass


FAULT_CLASSES = (
    "clipping_true_peak", "out_of_key_clash", "phase_inversion_mono_loss", "muddy_lowmid_buildup",
    "harsh_resonant_spike", "dead_silence_dropout", "monotonous_static_loop", "boundary_click_dc_offset",
)
_BANDS = ("sub", "bass", "low_mid", "mid", "presence", "air")
_EDGES = (20, 80, 160, 450, 2500, 7000, 18000)
_QUIET = 10 ** (-58 / 20)
_AXES = ("technical", "tonal_balance", "tuning_harmony", "stereo_mono", "dynamics_form")
LOUDNESS_TARGET_TOLERANCE_LU = 8.0
_OMNI_WINDOW_SECONDS = 25.0
_OMNI_MAX_WINDOWS = 3
_OMNI_MAX_SCORE_DELTA = 8.0
_OMNI_DEFECT_CONF_THRESHOLD = 0.75
_KEY_CLASH_THRESHOLD_DEFAULT = 0.72
_CHROMATIC_GENRE_THRESHOLDS: dict[str, float] = {
    "experimental": 0.45,
    "jazz": 0.52,
    "funk_soul": 0.52,
    "blues": 0.52,
    "cinematic": 0.58,
    "orchestral": 0.58,
    "metal": 0.58,
}
_CHROMATIC_PROMPT_TOKENS: tuple[tuple[re.Pattern[str], float], ...] = (
    (re.compile(r"\b(?:experimental|avant\s+garde|polyrhythm|atonal)\b", re.I), 0.45),
    (re.compile(r"\b(?:jazz|bebop|hard\s+bop|swing|funk|funky|soul|blues)\b", re.I), 0.52),
    (re.compile(r"\b(?:cinematic|orchestral|symphon\w*|classical|metal|thrash)\b", re.I), 0.58),
)


def _key_clash_threshold(genre: str | None, prompt: str = "") -> float:
    """Return minimum in-key tonal ratio for a 4s window before flagging out_of_key_clash."""
    if isinstance(genre, str) and genre.strip():
        g = genre.strip().lower().replace("-", "_").replace(" ", "_")
        if g in _CHROMATIC_GENRE_THRESHOLDS:
            return _CHROMATIC_GENRE_THRESHOLDS[g]
        for pat, thresh in _CHROMATIC_PROMPT_TOKENS:
            if pat.search(genre):
                return thresh
    if isinstance(prompt, str) and prompt.strip():
        for pat, thresh in _CHROMATIC_PROMPT_TOKENS:
            if pat.search(prompt):
                return thresh
    return _KEY_CLASH_THRESHOLD_DEFAULT
_MODEL_CACHE: dict[tuple[str, str], object] = {}
_OMNI_CAPTION_CUE_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("severe_clipping", re.compile(r"\b(?:severe|heavy|audible)\s+(?:clipping|distortion|overdrive)\b", re.I), "high"),
    ("harsh_resonance", re.compile(r"\b(?:harsh|piercing)\s+(?:resonance|sibilance|highs|frequency|spike)\b", re.I), "high"),
    ("out_of_tune", re.compile(r"\b(?:out\s+of\s+(?:tune|key)|dissonant\s+clash|wrong\s+notes?)\b", re.I), "high"),
    ("phase_issues", re.compile(r"\b(?:phase\s+cancellation|phase\s+inversion|hollow\s+mono)\b", re.I), "high"),
    ("silence_dropout", re.compile(r"\b(?:abrupt\s+silence|audio\s+dropout|dead\s+silence|cuts?\s+out)\b", re.I), "high"),
)


def _select_omni_windows(
    duration_s: float,
    *,
    window_s: float = _OMNI_WINDOW_SECONDS,
    max_windows: int = _OMNI_MAX_WINDOWS,
) -> list[tuple[float, float]]:
    """Choose up to 3 representative 25s windows (start, middle, end) for audio > 30s."""
    if not isinstance(duration_s, (int, float)) or not math.isfinite(duration_s) or duration_s <= 0:
        return []
    total = float(duration_s)
    if total <= 30.0:
        return [(0.0, round(total, 4))]
    w = min(float(window_s), total)
    raw_starts = [0.0]
    if max_windows >= 3:
        raw_starts.append(max(0.0, min(total - w, (total - w) * 0.5)))
    if max_windows >= 2:
        raw_starts.append(max(0.0, total - w))
    windows: list[tuple[float, float]] = []
    for st in sorted(raw_starts):
        if windows and abs(st - windows[-1][0]) < 0.5:
            continue
        windows.append((round(st, 4), round(min(total, st + w), 4)))
        if len(windows) >= max_windows:
            break
    return windows


def _extract_json_object(text: str) -> dict | None:
    cleaned = str(text or "").strip()
    if not cleaned:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.S | re.I)
    candidates = [fenced.group(1)] if fenced else []
    if cleaned.startswith("{"):
        candidates.append(cleaned)
    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(cleaned[first_brace : last_brace + 1])
    for cand in candidates:
        try:
            doc = json.loads(cand)
        except ValueError:
            continue
        if isinstance(doc, dict):
            return doc
    return None


def _normalize_omni_defect(item: object, default_conf: float) -> dict | None:
    if isinstance(item, str):
        text = item.strip()
        if not text:
            return None
        code = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:48] or "mix_defect"
        return {
            "code": code,
            "detail": text[:200],
            "confidence": round(max(0.0, min(1.0, float(default_conf))), 3),
            "severity": "medium",
        }
    if not isinstance(item, dict):
        return None
    raw_code = str(item.get("code") or item.get("type") or item.get("label") or item.get("detail") or "").strip()
    detail = str(item.get("detail") or item.get("description") or item.get("reason") or raw_code).strip()
    if not raw_code and not detail:
        return None
    code = re.sub(r"[^a-z0-9]+", "_", (raw_code or detail).lower()).strip("_")[:48] or "mix_defect"
    raw_conf = item.get("confidence", default_conf)
    try:
        conf = float(raw_conf)
        if not math.isfinite(conf):
            conf = default_conf
    except (TypeError, ValueError):
        conf = default_conf
    conf = max(0.0, min(1.0, conf))
    sev = str(item.get("severity") or "medium").strip().lower()
    if sev not in ("high", "medium", "low"):
        sev = "medium"
    return {
        "code": code,
        "detail": (detail or code)[:200],
        "confidence": round(conf, 3),
        "severity": sev,
    }


def _parse_omni_response(response: dict | str) -> dict | None:
    """Normalize structured JSON or plain-text Omni Critic output."""
    if isinstance(response, str):
        response = {"raw_text": response}
    if not isinstance(response, dict):
        return None

    windows_s = response.get("windows_s")
    parsed_json = None
    if any(k in response for k in ("musicality_1_10", "defects", "confidence")):
        parsed_json = response
    else:
        raw_text = response.get("raw_text") if isinstance(response.get("raw_text"), str) else response.get("caption")
        if isinstance(raw_text, str):
            parsed_json = _extract_json_object(raw_text)

    if isinstance(parsed_json, dict):
        caption = str(parsed_json.get("caption") or response.get("caption") or "").strip()[:600]
        raw_m = parsed_json.get("musicality_1_10")
        musicality = None
        if isinstance(raw_m, (int, float)) and not isinstance(raw_m, bool) and math.isfinite(float(raw_m)):
            musicality = round(max(1.0, min(10.0, float(raw_m))), 2)
        raw_conf = parsed_json.get("confidence")
        has_explicit_conf = (
            isinstance(raw_conf, (int, float))
            and not isinstance(raw_conf, bool)
            and math.isfinite(float(raw_conf))
        )
        if has_explicit_conf:
            confidence = round(max(0.0, min(1.0, float(raw_conf))), 3)
        else:
            confidence = 0.8 if (musicality is not None or "defects" in parsed_json) else 0.0
        default_defect_conf = confidence if has_explicit_conf else (0.75 if confidence is None else confidence)
        defects: list[dict] = []
        raw_defects = parsed_json.get("defects")
        if isinstance(raw_defects, list):
            for entry in raw_defects[:12]:
                norm = _normalize_omni_defect(entry, default_defect_conf)
                if norm is not None:
                    defects.append(norm)
        elif raw_defects is None and caption:
            for code, pat, sev in _OMNI_CAPTION_CUE_RULES:
                if pat.search(caption):
                    defects.append({
                        "code": code,
                        "detail": caption[:200],
                        "confidence": 0.8,
                        "severity": sev,
                    })
        if not caption and musicality is None and not defects:
            return None
        out: dict = {"caption": caption, "defects": defects, "confidence": confidence}
        if musicality is not None:
            out["musicality_1_10"] = musicality
        if isinstance(windows_s, list) and windows_s:
            out["windows_s"] = windows_s
        return out

    plain = str(response.get("caption") or response.get("raw_text") or "").strip()[:600]
    if not plain:
        return None
    cues = [
        {"code": code, "detail": plain[:200], "confidence": 0.8, "severity": sev}
        for code, pat, sev in _OMNI_CAPTION_CUE_RULES
        if pat.search(plain)
    ]
    out = {"caption": plain, "defects": cues, "confidence": 0.8 if cues else 0.0}
    if isinstance(windows_s, list) and windows_s:
        out["windows_s"] = windows_s
    return out


def _key(root, scale):
    if not root or not scale:
        return None
    parsed = audio_analysis._parse_key(root)
    intervals = music_theory.SCALES.get(str(scale).strip().lower().replace(" ", "_"))
    if not parsed or not intervals:
        raise CriticError("critic.bad_key", "Expected a note name and a supported DAW scale")
    return {(music_theory.ROOT_TO_PC[parsed[0]] + step) % 12 for step in intervals}


@lru_cache(maxsize=8)
def _window(n):
    return [0.54 - 0.46 * math.cos(math.tau * i / n) for i in range(n)]


@lru_cache(maxsize=16)
def _roots(n):
    return [complex(math.cos(math.tau * k / n), -math.sin(math.tau * k / n)) for k in range(n // 2)]


@lru_cache(maxsize=6)
def _bit_reversal(n):
    order = [0]
    stride = n // 2
    while stride:
        order.extend([i + stride for i in order])
        stride //= 2
    return order


def _fft(samples):
    """Radix-2 DIT. Fuse the length-two stage with the bit reversal."""
    n = len(samples)
    order = _bit_reversal(n)
    a = list(map(samples.__getitem__, order[::2]))
    b = list(map(samples.__getitem__, order[1::2]))
    z = [0j] * n
    z[::2], z[1::2] = map(operator.add, a, b), map(operator.sub, a, b)
    size = 4
    while size <= n:
        half = size // 2
        roots = _roots(size)
        for i in range(0, n, size):
            a = z[i:i + half]
            b = list(map(operator.mul, z[i + half:i + size], roots))
            z[i:i + half] = map(operator.add, a, b)
            z[i + half:i + size] = map(operator.sub, a, b)
        size *= 2
    return z


def _spectrum(left, right, size, low):
    """Sum channel powers (so phase cancellation cannot hide a fault) and low-band cross power."""
    taper = _window(len(left))
    if _np is not None:
        a, b = _np.fft.rfft(_np.asarray((left, right)) * taper, n=size)
        power = (abs(a) ** 2 + abs(b) ** 2).tolist()
        a, b = a[low], b[low]
        return power, tuple(float(_np.vdot(x, y).real) for x, y in ((a, a), (b, b), (a, b)))
    # Two real transforms for the cost of one complex transform. Conjugate
    # symmetry recovers L and R separately only where the cross term is needed.
    samples = [complex(x * w, y * w) for x, y, w in zip(left, right, taper)]
    z = _fft(samples + [0j] * (size - len(samples)))
    power = [(abs(z[i]) ** 2 + abs(z[-i]) ** 2) * 0.5 for i in range(size // 2 + 1)]
    ll = rr = lr = 0.0
    for i in range(*low.indices(len(power))):
        a, b = z[i], z[-i].conjugate()
        x, y = (a + b) * 0.5, (a - b) * -0.5j
        ll += abs(x) ** 2
        rr += abs(y) ** 2
        lr += (x * y.conjugate()).real
    return power, (ll, rr, lr)


def _add_chroma(power, hz, chroma):
    """Accumulate resolved partials, rejecting broadband and ambiguous frames."""
    total = sum(power[1:])
    floor = max(1e-10, total * 0.012)
    peaks = []
    for i in range(max(1, math.ceil(55 / hz)), min(len(power) - 1, math.ceil(2100 / hz))):
        peak = power[i]
        if peak < floor or not power[i - 1] < peak >= power[i + 1]:
            continue
        # Parabolic interpolation prevents a bass note being rounded to the next semitone.
        a, b, c = (math.log(max(1e-20, v)) for v in power[i - 1:i + 2])
        offset = 0.5 * (a - c) / (a - 2 * b + c) if a != b or b != c else 0
        note = round(69 + 12 * math.log2((i + offset) * hz / 440))
        peaks.append((note % 12, sum(power[i - 1:i + 2])))
    if sum(p for _, p in peaks) >= 0.22 * total:
        for pitch, weight in peaks:
            chroma[pitch] += weight


class _Events:
    """10 ms silence gate and local impulse checks with lookaround across block seams."""

    def __init__(self, rate):
        self.rate = rate
        self.last_active = self.gap = self.first_click = None
        self.dropouts = self.clicks = 0
        self.history = [[], []]
        self.last_click = -rate

    def scan(self, left, right, start, final):
        hop = max(1, round(self.rate / 100))
        for i in range(0, len(left), hop):
            a, b = left[i:i + hop], right[i:i + hop]
            if math.sumprod(a, a) + math.sumprod(b, b) < 2 * len(a) * _QUIET ** 2:
                continue
            # Refine gate edges so an exactly 1.5 s gap need not align to a hop.
            if self.last_active is not None and start + i - self.last_active >= 1.5 * self.rate - hop:
                onset = next((j for j, (x, y) in enumerate(zip(a, b)) if max(abs(x), abs(y)) >= _QUIET), 0)
                end = start + i + onset
                if end - self.last_active >= 1.5 * self.rate:
                    self.dropouts += 1
                    self.gap = self.gap or [self.last_active / self.rate, end / self.rate]
            j = len(a)
            while j and max(abs(a[j - 1]), abs(b[j - 1])) < _QUIET:
                j -= 1
            self.last_active = start + i + j

        radius = max(8, self.rate // 500)
        events = set()
        for ch, samples in enumerate((left, right)):
            data = self.history[ch] + samples
            origin = start - len(self.history[ch])
            first = max(1, len(self.history[ch]) - radius)
            stop = len(data) if final else len(data) - radius
            if _np is not None:
                candidates = _np.flatnonzero(abs(_np.diff(data[first - 1:stop])) > 0.45) + first
            else:
                candidates = (j for j in range(first, stop) if abs(data[j] - data[j - 1]) > 0.45)
            for j in candidates:
                j = int(j)
                neighborhood = data[max(0, j - radius - 1):j - 1] + data[j + 1:j + 1 + radius]
                rms = math.sqrt(math.sumprod(neighborhood, neighborhood) / max(1, len(neighborhood)))
                if abs(data[j] - data[j - 1]) > rms * 10 ** (18 / 20):
                    events.add(origin + j)
            self.history[ch] = data[-(2 * radius + 1):]
        for frame in sorted(events):
            if frame - self.last_click > 1:
                self.clicks += 1
                self.first_click = self.first_click or [max(0, frame - radius) / self.rate,
                                                        min(start + len(left), frame + radius) / self.rate]
            self.last_click = frame


class _Form:
    """Online statistics over complete, non-overlapping four-second sections."""

    def __init__(self):
        self.n = self.sim = self.db = self.db2 = self.hz = self.hz2 = 0
        self.previous = None

    def add(self, profile, level, centroid):
        norm = math.hypot(*profile)
        unit = [v / norm for v in profile] if norm else [0.0] * len(profile)
        if self.previous is not None:
            self.sim += math.sumprod(self.previous, unit)
        self.previous = unit
        self.n += 1
        self.db += level
        self.db2 += level ** 2
        self.hz += centroid
        self.hz2 += centroid ** 2

    def metrics(self):
        n = max(1, self.n)
        return (min(1.0, self.sim / max(1, n - 1)),
                math.sqrt(max(0, self.db2 / n - (self.db / n) ** 2)),
                math.sqrt(max(0, self.hz2 / n - (self.hz / n) ** 2)))


def _hear(app, path, meter, key, *, key_threshold: float = _KEY_CLASH_THRESHOLD_DEFAULT):
    rate, channels, width = (meter[k] for k in ("sample_rate", "channels", "sample_width"))
    if channels not in (1, 2) or not 4000 <= rate <= 192000:
        raise CriticError("critic.bad_format", "Expected mono or stereo PCM at 4–192 kHz")
    frames = meter["frames"]
    size = 1 << (math.ceil(rate / 4) - 1).bit_length()
    hz = rate / size
    edges = [math.ceil(f / hz) for f in _EDGES]
    low = slice(1, edges[2])
    events, form = _Events(rate), _Form()
    totals = [0.0] * 6
    chroma = [0.0] * 12
    ll = rr = lr = low_l = low_r = low_lr = dc_l = dc_r = 0.0
    harsh_db = harsh_hz = 0.0
    harsh = mud = clash = None
    previous = None
    position = 0
    with audio_meter._pcm_reader(app, path) as (wav, _):
        is_float = bool(getattr(wav, "is_float", False))
        while raw := wav.readframes(rate * 4):
            count = len(raw) // (width * channels)
            if not count or len(raw) != count * width * channels:
                raise CriticError("critic.bad_format", "Incomplete PCM frame")
            if is_float:
                left, right = audio_meter.decode_float_stereo(raw, width, channels)
            else:
                left, right, _ = sample_prep._decode_pcm(raw, count, channels, width, rate)
            a, b = math.sumprod(left, left), math.sumprod(right, right)
            ll += a
            rr += b
            lr += math.sumprod(left, right)
            dc_l += sum(left)
            dc_r += sum(right)
            events.scan(left, right, position, position + count >= frames)
            window = [position / rate, (position + count) / rate]
            position += count
            profile = [0.0] * (size // 2 + 1)
            notes = [0.0] * 12
            for j in range(16):
                start, stop = j * rate // 4, (j + 1) * rate // 4
                if start >= count:
                    break
                # Reuse the preceding transform on exact repeats and long digital silences.
                pcm = raw[start * channels * width:stop * channels * width]
                if pcm != previous:
                    power, (x, y, xy) = _spectrum(left[start:stop], right[start:stop], size, low)
                    previous = pcm
                low_l += x
                low_r += y
                low_lr += xy
                profile = list(map(operator.add, profile, power))
                if key and min(count, stop) - start >= rate * 0.1:
                    _add_chroma(power, hz, notes)
            bands = [sum(profile[i:k]) for i, k in zip(edges, edges[1:])]
            totals = list(map(operator.add, totals, bands))
            chroma = list(map(operator.add, chroma, notes))
            total = sum(bands) or 1.0
            if count == rate * 4:
                centroid = hz * math.sumprod(range(len(profile)), profile) / (sum(profile) or 1)
                form.add(bands, 10 * math.log10(max(1e-12, (a + b) / (2 * count))), centroid)
            if a + b < 2 * count * _QUIET ** 2:
                continue
            tonal_sum = sum(notes)
            if key and tonal_sum > 0.05 * total:
                ratio = sum(notes[p] for p in key) / tonal_sum
                if ratio < key_threshold and (clash is None or ratio < clash[0]):
                    clash = ratio, window
            if bands[2] / total > 0.44 and bands[2] > max(bands[1], bands[3]):
                if mud is None or bands[2] / total > mud[0]:
                    mud = bands[2] / total, window
            presence = profile[edges[4]:math.ceil(8000 / hz)]
            if presence:
                peak = max(presence)
                # Require an audible partial. Dither or distant harmonic leakage can
                # exceed a near-zero median by many dB without sounding piercing.
                db = 10 * math.log10(max(1, peak / max(1e-20, statistics.median(presence))))
                if db > harsh_db and peak > 0.01 * total:
                    harsh_db, harsh_hz = db, (edges[4] + presence.index(peak)) * hz
                peaked = peak * len(presence) > 10 * sum(presence)
                if (db > 14 and peak > 0.01 * total) or (bands[4] > 0.45 * total and peaked):
                    if harsh is None or db > harsh[0]:
                        harsh = db, (edges[4] + presence.index(peak)) * hz, window
    if position != frames:
        raise CriticError("critic.changed", "Frame count changed during analysis")
    low_corr = 1.0
    if low_l + low_r > 1e-5 * sum(totals) and low_l * low_r > 0:
        low_corr = max(-1.0, min(1.0, low_lr / math.sqrt(low_l * low_r)))
    mono_fraction = (ll + rr + 2 * lr) / (2 * (ll + rr)) if ll + rr else 1.0
    mono_loss = -10 * math.log10(max(1e-12, min(1.0, mono_fraction)))
    similarity, rms_std, centroid_std = form.metrics()
    in_key = sum(chroma[p] for p in key) / sum(chroma) if key and sum(chroma) else None
    dc = max(dc_l, dc_r, key=abs) / frames
    metrics = {k: meter[k] for k in ("duration_s", "integrated_lufs", "true_peak_dbtp", "stereo_correlation")}
    metrics.update(
        clipped_samples=meter["clipping_sample_count"], low_end_correlation=round(low_corr, 6),
        mono_loss_db=round(mono_loss, 3), in_key_ratio=round(in_key, 6) if in_key is not None else None,
        bands={k: round(v / (sum(totals) or 1), 6) for k, v in zip(_BANDS, totals)},
        dc_offset=round(dc, 7), silence_dropouts=events.dropouts, click_events=events.clicks,
        peak_to_median_db=round(harsh_db, 2), resonance_hz=round(harsh_hz, 1),
        avg_similarity=round(similarity, 6), rms_std_db=round(rms_std, 4),
        centroid_std_hz=round(centroid_std, 3),
        section_contrast=round(1 - similarity * 10 ** (-rms_std / 20), 5) if form.n >= 2 else 0.0,
    )
    return metrics, events, clash, mud, harsh


def _diagnose(metrics, events, clash, mud, harsh):
    faults = []
    axes = dict.fromkeys(_AXES, 100.0)

    def flag(code, axis, detail, fix, window=None, severity="high"):
        axes[axis] = max(0.0, axes[axis] - (95 if severity == "high" else 72))
        faults.append(dict(code=code, severity=severity, detail=detail, suggested_fix=fix,
                           window_s=[round(t, 4) for t in (window or [0, metrics["duration_s"]])]))

    tp, clips, lufs = (metrics[k] for k in ("true_peak_dbtp", "clipped_samples", "integrated_lufs"))
    if tp > -0.3 or clips > 10 or lufs > -5:
        flag("clipping_true_peak", "technical", f"{tp} dBTP, {clips} clipped samples, {lufs} LUFS.",
             "Reduce pre-limiter gain and set the master true-peak ceiling to -1 dBTP.")
    if clash:
        flag("out_of_key_clash", "tuning_harmony", f"Only {clash[0]:.1%} of tonal energy is in scale.",
             "Solo the bass and melody here. Retune sustained clashes to the project scale.", clash[1])
    corr, low, loss = (metrics[k] for k in ("stereo_correlation", "low_end_correlation", "mono_loss_db"))
    if corr < -0.15 or low < 0.25 or loss > 4.5:
        flag("phase_inversion_mono_loss", "stereo_mono",
             f"Correlation {corr:.2f}, below 160 Hz {low:.2f}. Mono loses {loss:.1f} dB.",
             "Check channel polarity and delay alignment. Narrow the bass below 160 Hz and audition in mono.")
    if mud:
        flag("muddy_lowmid_buildup", "tonal_balance", f"160–450 Hz holds {mud[0]:.1%} of the energy.",
             "Sweep the competing bass and pad parts and cut 2–3 dB around 250–350 Hz.", mud[1], "medium")
    if harsh:
        flag("harsh_resonant_spike", "tonal_balance",
             f"Peak near {harsh[1]:.0f} Hz sits {harsh[0]:.1f} dB above the presence median.",
             f"Use a narrow dynamic EQ cut near {harsh[1]:.0f} Hz and audition the loudest notes.", harsh[2])
    if events.dropouts:
        flag("dead_silence_dropout", "dynamics_form", f"{events.dropouts} internal gaps below -58 dBFS.",
             "Check clip edges, mute automation and missing media. Restore the gap and crossfade.", events.gap)
    if (metrics["duration_s"] >= 12 and metrics["avg_similarity"] > 0.985
            and metrics["rms_std_db"] < 0.35 and metrics["centroid_std_hz"] < 15):
        flag("monotonous_static_loop", "dynamics_form", "Four-second sections have nearly identical level and tone.",
             "Vary the drum pattern, automate a filter and drop one layer before the next section.", severity="medium")
    if abs(metrics["dc_offset"]) > 0.025 or events.clicks:
        flag("boundary_click_dc_offset", "technical",
             f"DC offset {metrics['dc_offset']:.4f}, {events.clicks} isolated clicks.",
             "Remove DC with a 20 Hz high-pass and add short fades at the affected edits.", events.first_click)
    return faults, axes


def evaluate_audio(app_dir: Path, wav_path: Path | str, *, genre: str | None = None, root: str | None = None,
                   scale: str | None = None, prompt: str = "", mode: str = "auto",
                   target_lufs: float | None = None, read_only: bool = False) -> dict:
    app = Path(app_dir)
    key = _key(root, scale)
    if target_lufs is None and genre:
        try:
            target_lufs = genres.get_genre(genre)["target_lufs"]
        except KeyError:
            pass  # A free-form genre can still inform the semantic comparison.
    if target_lufs is not None and (type(target_lufs) not in (int, float) or not math.isfinite(target_lufs)):
        raise CriticError("critic.bad_target", "target_lufs must be a finite number")
    try:
        if not isinstance(wav_path, (Path, str)) or Path(wav_path).suffix.lower() not in (".wav", ".flac"):
            raise CriticError("critic.bad_format", "Expected a WAV or FLAC file")
        # Without a workspace override the meter returns a validated app-relative
        # path under data/. Reopen that path, never the caller's raw string.
        meter = audio_meter.analyze_wav(app, {"wav_path": str(wav_path)})
        path = app.resolve() / meter["path"]
        key_threshold = _key_clash_threshold(genre, str(prompt or ""))
        metrics, events, clash, mud, harsh = _hear(app, path, meter, key, key_threshold=key_threshold)
    except CriticError:
        raise
    except (audio_meter.AudioMeterError, sample_prep.SamplePrepError, backends.BackendError) as exc:
        raise CriticError(exc.code, str(exc)) from exc
    except (OSError, wave.Error, EOFError, ValueError, OverflowError) as exc:
        raise CriticError("critic.invalid_audio", f"Cannot analyze audio: {exc}") from exc

    faults, axes = _diagnose(metrics, events, clash, mud, harsh)
    findings = {}
    warnings: list[str] = []
    if mode != "deterministic" and not read_only:
        findings = _neural(
            app,
            path,
            str(prompt or genre or ""),
            meter["sample_rate"],
            duration_s=metrics["duration_s"],
            warnings=warnings,
        )
    ears = ("full_omni_critic" if "omni_critic" in findings else
            "deterministic+aesthetics" if "audiobox_aesthetics" in findings else
            "deterministic+clap" if "clap" in findings else "deterministic")
    # Preserve a level-independent score for blind comparisons. Only real damage
    # (overload, clipping, missing audio) follows the signal into that comparison.
    quality = sum(axes.values()) / len(axes)
    if "clap" in findings:
        quality -= 5 * (1 - findings["clap"])
    if "audiobox_aesthetics" in findings:
        quality -= 5 * (1 - min(1, max(0, findings["audiobox_aesthetics"]["PQ"] / 10)))

    omni = findings.get("omni_critic")
    if isinstance(omni, dict):
        omni_adj = 0.0
        raw_omni_conf = omni.get("confidence")
        if (
            isinstance(raw_omni_conf, (int, float))
            and not isinstance(raw_omni_conf, bool)
            and math.isfinite(float(raw_omni_conf))
        ):
            omni_conf = max(0.0, min(1.0, float(raw_omni_conf)))
        else:
            omni_conf = 0.0
        mus = omni.get("musicality_1_10")
        if (
            omni_conf > 0.0
            and isinstance(mus, (int, float))
            and not isinstance(mus, bool)
            and math.isfinite(float(mus))
        ):
            omni_adj += (float(mus) - 6.0) * 2.0
        seen_neural_codes: set[str] = set()
        for defect in (omni.get("defects") or []):
            if not isinstance(defect, dict):
                continue
            raw_d_conf = defect.get("confidence")
            if (
                isinstance(raw_d_conf, (int, float))
                and not isinstance(raw_d_conf, bool)
                and math.isfinite(float(raw_d_conf))
            ):
                conf = max(0.0, min(1.0, float(raw_d_conf)))
            else:
                conf = omni_conf
            if conf < _OMNI_DEFECT_CONF_THRESHOLD:
                continue
            sev = str(defect.get("severity") or "medium").lower()
            omni_adj -= 4.0 if sev == "high" else 2.5
            code_slug = re.sub(r"[^a-z0-9_]+", "_", str(defect.get("code") or "defect").lower()).strip("_") or "defect"
            fault_code = code_slug if code_slug.startswith("neural_") else f"neural_{code_slug}"
            if fault_code not in seen_neural_codes:
                seen_neural_codes.add(fault_code)
                faults.append(dict(
                    code=fault_code,
                    severity="medium" if sev == "high" else "low",
                    detail=f"[omni_critic] {str(defect.get('detail') or code_slug)[:200]}",
                    suggested_fix="Audit the neural-flagged cue by ear and refine the affected mix or musical element.",
                    window_s=[0, metrics["duration_s"]],
                    source="omni_critic",
                    confidence=round(conf, 3),
                ))
        omni_adj = max(-_OMNI_MAX_SCORE_DELTA, min(_OMNI_MAX_SCORE_DELTA, omni_adj))
        if omni_adj != 0.0:
            quality = min(100.0, max(0.0, quality + omni_adj))
            metrics["omni_adjustment"] = round(omni_adj, 2)

    if meter["rms_dbfs"] < -58:
        quality = 0
        axes["technical"] = axes["dynamics_form"] = 0.0
    quality = round(min(100.0, max(0.0, quality)), 2)
    delta = None if target_lufs is None else round(metrics["integrated_lufs"] - target_lufs, 2)
    if delta is not None and abs(delta) > LOUDNESS_TARGET_TOLERANCE_LU:
        direction = "above" if delta > 0 else "below"
        faults.append(dict(
            code="loudness_out_of_target",
            severity="high",
            detail=(
                f"Integrated loudness {metrics['integrated_lufs']:.1f} LUFS is "
                f"{abs(delta):.1f} LU {direction} target {target_lufs:.1f} LUFS "
                f"(> {LOUDNESS_TARGET_TOLERANCE_LU:.1f} LU)."
            ),
            suggested_fix=(
                f"Stage master bus compression/gain and true-peak limiting (-1.0 dBTP) "
                f"so integrated loudness lands near {target_lufs:.1f} LUFS."
            ),
            window_s=[0, metrics["duration_s"]],
        ))
    metrics.update(target_lufs=target_lufs, loudness_delta_lu=delta, matched_score=quality)
    if delta is not None and abs(delta) > LOUDNESS_TARGET_TOLERANCE_LU:
        loudness_penalty = min(30.0, 8.0 + (abs(delta) - LOUDNESS_TARGET_TOLERANCE_LU) * 1.5)
    else:
        loudness_penalty = min(8.0, max(0.0, abs(delta or 0.0) - 2.0) * 0.5)
    score = round(max(0.0, quality - loudness_penalty), 2)
    high = any(f["severity"] == "high" for f in faults)
    verdict = ("release_ready" if score >= 82 and not high else "needs_polish" if score >= 68
               else "needs_revision" if score >= 45 else "reject")
    return dict(score=score, verdict=verdict, ears_mode=ears, axes=axes, metrics=metrics, faults=faults,
                neural=findings, neural_scores=findings, warnings=warnings)


def compare_ab(eval_a: dict, eval_b: dict) -> dict:
    """Undo target-distance penalties so raw loudness alone never cheats quality.

    When B has no perceptual regression (`matched_score_b >= matched_score_a - 0.5`),
    B wins if it resolves a high-severity fault that A had (non-loudness fault, or
    `loudness_out_of_target` when A failed compliance with needs_revision/reject)
    while reducing high-severity fault count and improving overall score.
    """
    def matched(report):
        return float(report.get("metrics", {}).get("matched_score", report["score"]))

    a, b = matched(eval_a), matched(eval_b)
    raw_a, raw_b = float(eval_a.get("score", a)), float(eval_b.get("score", b))
    faults_a = [f for f in (eval_a.get("faults") or []) if isinstance(f, dict) and f.get("code")]
    faults_b = [f for f in (eval_b.get("faults") or []) if isinstance(f, dict) and f.get("code")]
    codes_a = {str(f["code"]) for f in faults_a}
    codes_b = {str(f["code"]) for f in faults_b}
    resolved, new = sorted(codes_a - codes_b), sorted(codes_b - codes_a)
    high_a = {str(f["code"]) for f in faults_a if f.get("severity") == "high"}
    high_b = {str(f["code"]) for f in faults_b if f.get("severity") == "high"}
    resolved_high = sorted(high_a - high_b)
    delta = round(b - a, 2)
    reason = ""
    if delta > 0.25:
        winner = "B"
    elif delta < -0.25:
        winner = "A"
    elif b >= a - 0.5 and not new and len(high_b) < len(high_a) and raw_b > raw_a:
        non_loud_resolved = [c for c in resolved_high if c != "loudness_out_of_target"]
        verdict_a = str(eval_a.get("verdict") or "")
        severe_loudness_fix = (
            "loudness_out_of_target" in resolved_high
            and verdict_a in ("needs_revision", "reject")
        )
        if non_loud_resolved or severe_loudness_fix:
            winner = "B"
            reason = f" B resolves high-severity fault(s) {', '.join(resolved_high)} ({raw_a:.2f} -> {raw_b:.2f})."
        else:
            winner = "tie"
    else:
        winner = "tie"
    if reason:
        summary = f"Level-matched A {a:.2f}, B {b:.2f}.{reason}"
    else:
        summary = f"Level-matched A {a:.2f}, B {b:.2f}. " + ("No clear change." if winner == "tie"
                                                              else f"{winner} wins by {abs(delta):.2f} points.")
    return dict(winner=winner, keep_b=winner == "B", score_a=a, score_b=b, delta_score=delta,
                resolved_faults=resolved, new_faults=new, summary=summary)


def _reference(seed, rate, beats):
    """Short stereo test phrases with alternating bass, changing voicings and a pulse."""
    length = rate // 4
    left, right = [], []
    phrases = {}
    for beat in range(beats):
        step = (seed + beat) % 4
        bass = (110.0, 130.813, 97.999, 82.407)[step]
        lead = (659.255, 783.991, 587.33, 523.251)[step]
        level = (0.65, 1.0, 0.8)[beat * 3 // beats]
        if (step, level) in phrases:
            x, y = phrases[step, level]
            left.extend(x)
            right.extend(y)
            continue
        for i in range(length):
            t = math.tau * i / rate
            envelope = min(1, i / 64, (length - i) / 64) * level
            pulse = 0.10 * math.sin(65.406 * t) * math.exp(-10 * t)
            mid = 0.14 * math.sin(bass * t) + 0.16 * math.sin(lead * t) + pulse
            side = 0.045 * math.sin(2 * lead * t + seed * 0.17)
            left.append(envelope * (mid + side))
            right.append(envelope * (mid - side))
        phrases[step, level] = left[-length:], right[-length:]
    return left, right


def _plant(code, left, right, rate, variant, clean_pcm):
    # Edits on frame boundaries can preserve the original quantized samples.
    # Each quarter second of stereo PCM16 occupies exactly rate bytes.
    if code == "monotonous_static_loop":
        return clean_pcm[variant * rate:(variant + 1) * rate] * (len(clean_pcm) // rate)
    if code == "dead_silence_dropout":
        start = rate + variant * rate // 4
        span = 6 * rate + variant * rate // 2
        return clean_pcm[:start] + bytes(span) + clean_pcm[start + span:]
    n = len(left)
    if code == "clipping_true_peak":
        gain = 5 + variant
        left, right = [x * gain for x in left], [x * gain for x in right]
    elif code == "phase_inversion_mono_loss":
        right = [-x * (1 - 0.15 * variant) for x in right]
    elif code == "boundary_click_dc_offset":
        if variant == 0:
            left = left.copy()
            left[rate // 2] = 0.94
        else:
            left = [x + (0.05 if variant == 1 else -0.06) for x in left]
    else:
        freq = {"muddy_lowmid_buildup": (196.0, 261.626, 329.628),
                "out_of_key_clash": (554.365, 739.989, 622.254),
                "harsh_resonant_spike": (2850, 3200, 3600)}[code][variant]
        injected = [0.32 * math.sin(math.tau * freq * i / rate) for i in range(n)]
        left, right = (list(map(operator.add, ch, injected)) for ch in (left, right))
    return sample_prep._stereo_pcm16(left, right, n)


def run_qualification_harness(app_dir: Path, *, pairs_per_fault: int = 3) -> dict:
    """Each control is metered once and paired with up to three distinct corruptions."""
    if type(pairs_per_fault) is not int or not 1 <= pairs_per_fault <= 200:
        raise CriticError("critic.bad_pairs", "pairs_per_fault must be an integer in 1..200")
    app = Path(app_dir)
    root = worker.storage_root(app)
    root.mkdir(parents=True, exist_ok=True)
    per_class = {}
    hits = clean_count = false_alarms = 0
    with (tempfile.TemporaryDirectory(prefix="qualify-", dir=root) as folder,
          (Path(folder) / "control.wav").open("w+b") as stream):
        path = Path(stream.name)

        def listen(pcm, rate):
            # Keep one writer open on removable storage. Every evaluation reopens
            # the flushed WAV through the ordinary path validator and meter.
            stream.seek(0)
            with wave.open(stream, "wb") as wav:
                wav.setparams((2, 2, rate, 0, "NONE", ""))
                wav.writeframes(pcm)
            stream.flush()
            if stream.tell() < path.stat().st_size:
                stream.truncate()
            report = evaluate_audio(app, path, root="C", scale="major", mode="deterministic")
            return {f["code"] for f in report["faults"]}

        for seed, code in enumerate(FAULT_CLASSES):
            # Use the lowest clock that covers the test spectrum. Only the
            # piercing-tone variants extend beyond 2 kHz.
            rate, beats = {"monotonous_static_loop": (4000, 48),
                           "dead_silence_dropout": (4000, 10),
                           "harsh_resonant_spike": (8000, 3)}.get(code, (4000, 3))
            detected = alarms = 0
            for i in range(pairs_per_fault):
                variant = i % 3
                if not variant:
                    left, right = _reference(seed + i, rate, beats)
                    clean = sample_prep._stereo_pcm16(left, right, len(left))
                    alarms += bool(listen(clean, rate))
                    clean_count += 1
                faulted = _plant(code, left, right, rate, variant, clean)
                detected += code in listen(faulted, rate)
            hits += detected
            false_alarms += alarms
            per_class[code] = dict(detected=detected, planted=pairs_per_fault,
                                   recall=detected / pairs_per_fault, false_alarms=alarms)
    faulted_count = pairs_per_fault * len(FAULT_CLASSES)
    recall = hits / faulted_count
    far = false_alarms / clean_count
    passed = recall >= 0.85 and min(row["recall"] for row in per_class.values()) >= 0.80 and far < 0.1
    return dict(qualified=passed, per_class=per_class, recall=recall, overall_recall=recall,
                false_alarm_rate=far, false_alarms=false_alarms, pairs_per_fault=pairs_per_fault,
                clean_count=clean_count, faulted_count=faulted_count, total_tests=clean_count + faulted_count)


# Only the isolated interpreter imports model packages. Reserve stdout for JSON
# even when third-party libraries print initialization messages.
_RUNNER = """
import contextlib, json, sys

def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise PermissionError("Local models only")

sys.addaudithook(offline)
request = json.load(sys.stdin)
sys.path.insert(0, request.pop("src"))
with contextlib.redirect_stdout(sys.stderr):
    import critic
    result = critic._infer(**request)
print(json.dumps(result, allow_nan=False))
"""


def _load_omni_windows(path: Path, sample_rate: int, duration_s: float | None = None):
    import torchaudio

    rate = int(sample_rate)
    total_s = float(duration_s) if isinstance(duration_s, (int, float)) and duration_s > 0 else None
    try:
        info = torchaudio.info(str(path))
        if info.sample_rate > 0:
            rate = int(info.sample_rate)
        if info.num_frames > 0 and info.sample_rate > 0:
            total_s = info.num_frames / float(info.sample_rate)
    except Exception:
        pass
    if total_s is None:
        waveform, loaded_rate = torchaudio.load(str(path))
        rate = int(loaded_rate)
        total_s = waveform.shape[-1] / float(max(1, rate))
        windows = _select_omni_windows(total_s)
        mono = waveform.mean(dim=0)
        segments = []
        for start_s, end_s in windows:
            s_idx = max(0, int(round(start_s * rate)))
            e_idx = min(mono.shape[-1], max(s_idx + 1, int(round(end_s * rate))))
            seg = torchaudio.functional.resample(mono[s_idx:e_idx], rate, 16000).numpy()
            segments.append(seg)
        return segments, windows

    windows = _select_omni_windows(total_s)
    segments = []
    for start_s, end_s in windows:
        offset = max(0, int(round(start_s * rate)))
        num_frames = max(1, int(round((end_s - start_s) * rate)))
        waveform, loaded_rate = torchaudio.load(str(path), frame_offset=offset, num_frames=num_frames)
        seg = torchaudio.functional.resample(waveform.mean(dim=0), int(loaded_rate), 16000).numpy()
        segments.append(seg)
    return segments, windows


_OMNI_JSON_INSTRUCTION = (
    "Listen carefully to the audio excerpt(s) (start, middle, end) and reply ONLY with valid JSON: "
    '{"caption":"<concise 1-2 sentence musical and mix summary>","musicality_1_10":<number 1-10>,'
    '"confidence":<number 0-1>,"defects":[{"code":"<short_snake_case>","detail":"<brief defect>",'
    '"confidence":<number 0-1>,"severity":"high|medium|low"}]}. Use "defects":[] if no clear defects exist.'
)


def _caption(path, checkpoint, sample_rate, duration_s=None):
    pylib = Path(checkpoint) / "pylib"
    if pylib.is_dir() and str(pylib) not in sys.path:
        sys.path.insert(0, str(pylib))

    import torch
    import transformers

    config = next(
        p for p in sorted(checkpoint.rglob("config.json"))
        if any(p.parent.glob("*.safetensors")) or any(p.parent.glob("pytorch_model*.bin"))
    )
    folder = config.parent
    cfg_data = json.loads(config.read_text("utf-8"))
    kind = str(cfg_data.get("model_type") or "").lower()
    qcfg = cfg_data.get("quantization_config") or {}
    if (
        "qwen3" in kind
        and str(qcfg.get("quant_method") or "").lower() == "compressed-tensors"
        and torch.cuda.is_available()
    ):
        import importlib.util
        total_vram_gb = torch.cuda.get_device_properties(0).total_memory / (1024**3)
        if total_vram_gb < 32.0 and importlib.util.find_spec("vllm") is None:
            raise RuntimeError(
                "Qwen3-Omni-30B-A3B compressed-tensors AWQ needs vLLM/Marlin or >=32 GB VRAM "
                "in plain Transformers; skipping to avoid CPU offload stall."
            )
    segments, windows = _load_omni_windows(path, sample_rate, duration_s=duration_s)
    options = dict(local_files_only=True, device_map="auto", torch_dtype="auto")
    cache_key = ("omni_critic", str(folder))
    if "minicpm" in kind:
        cached = _MODEL_CACHE.get(cache_key)
        if cached is None:
            model = transformers.AutoModel.from_pretrained(folder, **options).eval()
            tokenizer = transformers.AutoTokenizer.from_pretrained(folder, local_files_only=True)
            cached = (model, tokenizer)
            _MODEL_CACHE[cache_key] = cached
        else:
            model, tokenizer = cached
        raw_text = model.chat(
            msgs=[{"role": "user", "content": [*segments, _OMNI_JSON_INSTRUCTION]}],
            tokenizer=tokenizer,
            generate_audio=False,
            sampling=False,
        )
    else:
        omni = "qwen3" in kind
        cached = _MODEL_CACHE.get(cache_key)
        if cached is None:
            cls = (transformers.Qwen3OmniMoeForConditionalGeneration if omni
                   else transformers.Qwen2AudioForConditionalGeneration)
            model = cls.from_pretrained(folder, **options).eval()
            processor = transformers.AutoProcessor.from_pretrained(folder, local_files_only=True)
            cached = (model, processor)
            _MODEL_CACHE[cache_key] = cached
        else:
            model, processor = cached
        content = [{"type": "audio", "audio": str(path)} for _ in segments]
        content.append({"type": "text", "text": _OMNI_JSON_INSTRUCTION})
        text = processor.apply_chat_template([{"role": "user", "content": content}],
                                             add_generation_prompt=True, tokenize=False)
        inputs = processor(text=text, audio=segments, sampling_rate=16000,
                           return_tensors="pt", padding=True).to(model.device)
        with torch.inference_mode():
            if omni:
                output, _ = model.generate(**inputs.to(model.dtype), thinker_return_dict_in_generate=True,
                                           thinker_max_new_tokens=256, return_audio=False)
                ids = output.sequences
            else:
                ids = model.generate(**inputs, max_new_tokens=256, do_sample=False)
        raw_text = processor.batch_decode(ids[:, inputs["input_ids"].shape[1]:], skip_special_tokens=True)[0]
    parsed = _parse_omni_response({
        "raw_text": str(raw_text),
        "windows_s": [[round(s, 3), round(e, 3)] for s, e in windows],
    })
    return parsed or {
        "caption": str(raw_text).strip()[:600],
        "defects": [],
        "confidence": 0.0,
        "windows_s": [[round(s, 3), round(e, 3)] for s, e in windows],
    }


def _aesthetics(checkpoint):
    cache_key = ("audiobox_aesthetics", str(checkpoint))
    cached = _MODEL_CACHE.get(cache_key)
    if cached is not None:
        return cached

    pylib = Path(checkpoint) / "pylib"
    if pylib.is_dir() and str(pylib) not in sys.path:
        sys.path.insert(0, str(pylib))

    from audiobox_aesthetics.infer import initialize_predictor

    weights = next(p for p in sorted(checkpoint.rglob("*"))
                   if "audiobox" in str(p.relative_to(checkpoint)).lower()
                   and p.suffix.lower() in (".pt", ".pth", ".ckpt", ".safetensors"))
    if weights.suffix != ".safetensors":
        try:
            predictor = initialize_predictor(str(weights))
        except Exception as exc:
            if "weights_only" not in str(exc) and "UnpicklingError" not in type(exc).__name__:
                raise
            import torch

            orig_load = torch.load
            ckpt_root = checkpoint.resolve()

            def _scoped_legacy_load(f, *args, **kwargs):
                if "weights_only" not in kwargs:
                    try:
                        if isinstance(f, (str, Path)) and Path(f).resolve().is_relative_to(ckpt_root):
                            kwargs["weights_only"] = False
                    except OSError:
                        pass
                return orig_load(f, *args, **kwargs)

            torch.load = _scoped_legacy_load
            try:
                predictor = initialize_predictor(str(weights))
            finally:
                torch.load = orig_load
        _MODEL_CACHE[cache_key] = predictor
        return predictor

    # The package's default safetensors loader resolves a public repo ID.
    # Bind the verified local directory instead, retaining its batch predictor.
    import torch
    from audiobox_aesthetics.infer import AesPredictor
    from audiobox_aesthetics.model.aes import AesMultiOutput, Normalize

    class LocalPredictor(AesPredictor):
        def setup_model(self):
            self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
            model = AesMultiOutput.from_pretrained(str(weights.parent), local_files_only=True)
            self.model = model.to(self.device).eval()
            self.target_transform = {k: Normalize(mean=v["mean"], std=v["std"])
                                     for k, v in model.target_transform.items()}

    predictor = LocalPredictor(checkpoint_pth=None)
    _MODEL_CACHE[cache_key] = predictor
    return predictor


def _infer(ear, path, checkpoint, prompt, sample_rate, duration_s=None):
    path, checkpoint = Path(path), Path(checkpoint)
    if ear == "audiobox_aesthetics":
        scores = _aesthetics(checkpoint).forward([{"path": str(path)}])[0]
        return {key: float(scores[key]) for key in ("PQ", "PC", "CE", "CU")}
    if ear == "omni_critic":
        return _caption(path, checkpoint, sample_rate, duration_s=duration_s)
    if path.suffix.lower() == ".flac":
        # The existing CLAP adapter takes PCM WAV previews.
        import subprocess
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            preview = Path(folder) / "preview.wav"
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                            "-f", "flac", "-i", str(path), "-t", "10", str(preview)], check=True)
            similarity = audio_analysis._clap_inference(preview, prompt, checkpoint)
    else:
        similarity = audio_analysis._clap_inference(path, prompt, checkpoint)
    return {"similarity": similarity}


def _uses_legacy_pt(ear: str, checkpoint: Path) -> bool:
    """Return True when a verified pack loads a legacy PyTorch .pt/.pth/.ckpt checkpoint."""
    if ear not in ("audiobox_aesthetics", "clap"):
        return False
    try:
        if checkpoint.is_file():
            return checkpoint.suffix.lower() in (".pt", ".pth", ".ckpt")
        if checkpoint.is_dir():
            has_safetensors = any(checkpoint.rglob("*.safetensors"))
            has_pt = any(checkpoint.rglob(f"*{ext}") for ext in (".pt", ".pth", ".ckpt"))
            return has_pt and not has_safetensors
    except OSError:
        pass
    return False


def _neural(app, path, prompt, sample_rate, *, duration_s=None, warnings=None):
    results = {}
    warn_list = warnings if warnings is not None else []
    paths = worker.ear_paths(app)
    gpu_roles: dict[str, str | None] = {}
    if paths:
        try:
            gpu_roles = worker.assign_gpu_roles().get("roles") or {}
        except Exception:
            gpu_roles = {}
    for ear in ("clap", "audiobox_aesthetics", "omni_critic"):
        if ear not in paths or (ear == "clap" and not prompt.strip()):
            continue
        try:
            checkpoint = Path(paths[ear])
            python = (backends._venv_python(checkpoint / "venv")
                      or audio_analysis._find_ml_python(app) or sys.executable)
            payload = dict(
                ear=ear,
                src=str(Path(__file__).resolve().parent),
                path=str(path),
                checkpoint=str(checkpoint),
                prompt=prompt,
                sample_rate=sample_rate,
                duration_s=duration_s,
            )
            primary = ear == "omni_critic"
            target_role = "primary_24g" if primary else "aux_12g"
            use_lease = primary or bool(gpu_roles.get(target_role))
            response = worker.run_isolated_python(
                app,
                python,
                _RUNNER,
                payload,
                role=target_role,
                exclusive_lease=use_lease,
                weights_only_load=not _uses_legacy_pt(ear, checkpoint),
                daemon_name=f"critic-{ear}",
                daemon_module="critic",
                daemon_func="_infer",
            )
            if ear == "clap":
                value = float(response["similarity"])
                if math.isfinite(value):
                    results[ear] = round(min(1, max(0, (value + 1) / 2)), 4)
            elif ear == "audiobox_aesthetics":
                scores = {k: float(response[k]) for k in ("PQ", "PC", "CE", "CU")}
                if all(math.isfinite(x) for x in scores.values()):
                    results[ear] = scores
            else:
                parsed = _parse_omni_response(response)
                if parsed is not None:
                    results[ear] = parsed
        except (backends.BackendError, OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
            # A missing runtime, model incompatibility or busy card must not
            # suppress results from the remaining ears or the program meter,
            # but always surface the error in warnings instead of hiding it.
            detail = str(exc).strip() or exc.__class__.__name__
            if isinstance(exc, backends.BackendError) and exc.extra.get("stderr"):
                tail = str(exc.extra["stderr"]).strip().splitlines()[-1:]
                if tail:
                    detail = f"{detail} ({tail[0][:140]})"
            warn_list.append(f"{ear}: {detail[:240]}")
            continue
    return results


def _record(con, pid, section, rid):
    if con is None or not pid:
        return {}
    row = con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section=? AND id=?",
                      (pid, section, rid)).fetchone()
    if row is None:
        return {}
    try:
        data = json.loads(row[0])
        if isinstance(data, dict):
            return data
    except (ValueError, TypeError):
        pass
    raise CriticError("critic.bad_record", f"Invalid project record {rid!r}")


def critic_action(app_dir: Path, con, project: dict | None, args: dict) -> dict:
    action = args.get("action", "status")
    if action == "status":
        return dict(worker.worker_status(app_dir), fault_classes=list(FAULT_CLASSES),
                    capabilities=["evaluate", "compare_ab", "qualify"], formats=["wav", "flac"])
    if action == "qualify":
        return run_qualification_harness(app_dir, pairs_per_fault=args.get("pairs_per_fault", 3))
    if action not in ("evaluate", "compare_ab"):
        raise CriticError("critic.bad_action", f"Unknown critic action {action!r}")
    project = project or {}
    pid = args.get("project_id") or project.get("id") or project.get("project_id")
    meta = _record(con, pid, "meta", "producer")
    brief = {**(project.get("musical_brief") or {}), **project, **(meta.get("musical_brief") or {}), **meta}
    options = {k: args.get(k, brief.get(k)) for k in ("genre", "root", "scale", "target_lufs")}
    options.update(prompt=args.get("prompt", ""), mode=args.get("mode", "auto"),
                   read_only=bool(args.get("read_only", False)))

    def evaluate(suffix):
        path = args.get("wav_path" + suffix) or args.get("relative_path" + suffix)
        rid = args.get("audio_ref_id" + suffix)
        if rid:
            ref = _record(con, pid, "audio_refs", rid)
            if not ref and con is None:
                ref = next((r for r in project.get("audio_refs", []) if r.get("id") == rid), {})
            path = ref.get("relative_path")
            if not path:
                raise CriticError("critic.not_found", f"Unknown audio reference {rid!r}")
        if not path:
            raise CriticError("critic.bad_path", f"Missing wav_path{suffix} or audio reference")
        return evaluate_audio(app_dir, path, **options)

    if action == "evaluate":
        return evaluate("")
    return compare_ab(evaluate("_a"), evaluate("_b"))
