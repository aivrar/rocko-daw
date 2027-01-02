"""Bounded PCM analysis and musical candidate ranking. CLAP is strictly opt-in via local weights."""
from __future__ import annotations

import math
import inspect
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import wave

import audio_meter
import backends
import sample_prep


class AudioAnalysisError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


_NOTES = "C C# D D# E F F# G G# A A# B".split()
_PROFILES = {
    "major": (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88),
    "minor": (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17),
}


def _unit(x):
    return min(1.0, max(0.0, x))


def _read_prefix(path, seconds):
    # Include the two real seam frames in the decode budget even at 192 kHz.
    max_frames = 2_880_000
    with audio_meter.open_wav(path) as wav:
        channels, width, rate, frames = wav.channels, wav.width, wav.rate, wav.frames
        if channels not in (1, 2) or not 8000 <= rate <= 192000:
            raise AudioAnalysisError("analysis.bad_wav", "Expected mono or stereo PCM or float WAV at 8–192 kHz")
        if frames <= 0:
            raise AudioAnalysisError("analysis.bad_wav", "Empty WAV")
        limit = min(frames, seconds * rate, max_frames)
        if frames > limit:
            limit = min(limit, max_frames - 2)

        def decode(count):
            raw = wav.readframes(count)
            if wav.is_float:
                return audio_meter.decode_float_stereo(raw, width, channels)
            return sample_prep._decode_pcm(raw, count, channels, width, rate)[:2]

        left, right = decode(limit)
        if frames > limit:
            wav.setpos(frames - 2)
            end_l, end_r = decode(2)
            return left, right, rate, frames, channels, end_l, end_r
    return left, right, rate, frames, channels, left[-2:], right[-2:]


def _levels(left, right, rate, channels, *, deadline=None):
    # Feed the DAW's continuous BS.1770 and 4x peak meter from decoded PCM.
    meter = audio_meter._ProgramMeter(rate, channels)
    peak = energy = 0.0
    envelope = []
    hop = round(rate / 100)
    for start in range(0, len(left), hop):
        if deadline is not None and time.monotonic() >= deadline:
            raise AudioAnalysisError("producer.timeout", "Take scoring timed out")
        a, b = left[start:start + hop], right[start:start + hop]
        power = (math.sumprod(a, a) + math.sumprod(b, b)) / 2
        envelope.append(power / len(a))
        energy += power
        peak = max(peak, max(map(abs, a)), max(map(abs, b)))
        samples = a
        if channels == 2:
            samples = [0.0] * (2 * len(a))
            samples[::2], samples[1::2] = a, b
        meter.add(samples, start + hop >= len(left))
    rms = math.sqrt(energy / len(left))

    def db(value):
        return round(20 * math.log10(max(1e-6, value)), 2)

    return envelope, {
        "peak_linear": peak, "peak_dbfs": db(peak), "rms_dbfs": db(rms),
        "integrated_lufs": meter.integrated_lufs(), "true_peak_dbtp": db(max(meter.peak, peak)),
        "crest_factor_db": round(db(peak) - db(rms), 2),
        "clipping_risk": peak >= 0.994 or meter.peak >= 1,
        "is_silent": rms < 1e-5,
    }


def _envelope_shape(energy):
    """Measure sustain and the largest 50 ms rise, ignoring individual wave cycles."""
    averaged = [sum(energy[i:i + 5]) for i in range(len(energy) - 4)] or energy
    peak = max(averaged) or 1.0
    sustain = sum(x > 0.1 * peak for x in averaged) / len(averaged)
    attack = max((b - a for a, b in zip(averaged, averaged[5:])), default=0) / peak
    return sustain, attack


def _tempo(energy, hop_hz, target):
    # A steady chord can beat at a strong periodicity without rhythmic attacks.
    if _envelope_shape(energy)[1] < 0.2:
        return 0.0, 0.0, 0.0
    # Remove the low-level envelope ripple of sustained tones. A short
    # triangular kernel spreads attacks straddling two adjacent hops.
    flux = [max(0.0, x - prev) for x, prev in zip(energy, [0.0] + energy)]
    floor = max(flux) * 0.06
    flux = [max(0.0, x - floor) for x in flux]
    smooth = [x + 0.5 * (a + b) for a, x, b in zip([0.0] + flux, flux, flux[1:] + [0.0])]
    norm = math.sumprod(smooth, smooth)
    if not norm or len(energy) < hop_hz * 0.5:
        return 0.0, 0.0, 0.0

    def corr(lag):
        return math.sumprod(smooth[:-lag], smooth[lag:]) / norm

    minute = 60 * hop_hz
    low, high = math.floor(minute / 175), math.ceil(minute / 70)
    ac = {i: corr(i) for i in range(low - 1, high + 2)}

    def weight(i):
        bpm = minute / i
        # Prefer the fundamental pulse over a repeated two-beat pattern.
        # A supplied target can resolve an octave tie, never create a pulse.
        prior = math.exp(-abs(math.log2(bpm / (target or 120))) * 4)
        return ac[i] * (1 + (0.7 if target else 0.12) * prior)

    lag = max(range(low, high + 1), key=weight)
    if ac[lag] < 0.08:
        return 0.0, 0.0, 0.0
    if not target and lag >= 2 * low:
        half = max((lag // 2, (lag + 1) // 2), key=ac.get)
        if ac[half] >= 0.8 * ac[lag]:
            lag = half
    # Refine over several beats to resolve fractional hops (128 BPM = 46.875).
    period = float(lag)
    for beats in (2, 4, 8, 16):
        if beats * period > len(flux) * 0.8:
            break
        center = round(beats * period)
        at = max(range(center - 2, center + 3), key=corr)
        if corr(at) > 0.1 * ac[lag]:
            period = at / beats
    bpm = max(70.0, min(175.0, minute / period))
    if target:
        for alternative in (bpm * 2, bpm / 2):
            if 70 <= alternative <= 175 and abs(alternative / target - 1) < 0.04:
                bpm = alternative
                period = minute / bpm
                break
    # Fold onset energy onto a four-beat grid. Equal accents favour the
    # earliest phase. Use the raw attack bin for precise placement.
    bar = 4 * period
    bins = round(bar)
    phases = [0.0] * bins
    for i, value in enumerate(flux):
        phases[round(i * bins / bar) % bins] += value
    accents = [sum(phases[(i + j) % bins] * (4 - abs(j)) for j in range(-2, 3))
               for i in range(bins)]
    strongest = max(accents)
    phase = next(i for i, strength in enumerate(accents)
                 if strength >= strongest * 0.75 and accents[i - 1] <= strength >= accents[(i + 1) % bins])
    if accents[-1] >= strongest * 0.75 and flux[0]:
        phase = 0
    confidence = _unit(ac[lag] * min(1.0, len(flux) / (period * 4)))
    return round(bpm, 1), round(confidence, 3), round(phase / hop_hz, 4)


def _chroma(data, rate, chroma):
    """Hann-windowed Goertzel power at MIDI 36..95 (C2..B6)."""
    n = len(data)
    window = [x * (0.5 - 0.5 * math.cos(math.tau * i / n)) for i, x in enumerate(data)]
    for midi in range(36, 96):
        freq = 440 * 2 ** ((midi - 69) / 12)
        coeff = 2 * math.cos(math.tau * freq / rate)
        a = b = 0.0
        for sample in window:
            a, b = sample + coeff * a - b, a
        chroma[midi % 12] += max(0.0, a * a + b * b - coeff * a * b)


def _key(chroma):
    def centered(values):
        mean = sum(values) / 12
        delta = [x - mean for x in values]
        norm = math.hypot(*delta) or 1.0
        return [x / norm for x in delta]

    vector = centered([math.sqrt(x) for x in chroma])
    matches = []
    for mode, profile in _PROFILES.items():
        weights = centered(profile)
        for i, note in enumerate(_NOTES):
            matches.append((math.sumprod(vector[i:] + vector[:i], weights), note, mode))
    matches.sort(key=lambda m: m[0], reverse=True)
    best, root, mode = matches[0]
    confidence = _unit(best * 0.55 + 2 * (best - matches[1][0]))
    return root, mode, round(confidence, 3)


def _spectrum(left, right, rate):
    # Sample across the take, including its attack. Butterworth cumulative
    # powers yield complementary bands without a mandatory FFT dependency.
    length = min(len(left), round(0.36 * rate))
    count = min(12, math.ceil(len(left) / length))
    powers = [0.0] * 4
    crosses = 0
    chroma = [0.0] * 12
    for j in range(count):
        start = round((len(left) - length) * j / max(1, count - 1))
        a, b = left[start:start + length], right[start:start + length]
        channel = max((a, b), key=lambda x: math.sumprod(x, x))
        crosses += sum((x < 0) != (y < 0) for x, y in zip(channel, channel[1:]))
        for i, freq in enumerate((145, 400, 3500)):
            band = sample_prep._apply_biquad(channel, "lowpass", freq, math.sqrt(0.5), rate)
            powers[i] += math.sumprod(band, band)
        powers[3] += math.sumprod(channel, channel)
        if any(channel):
            _chroma(sample_prep._resample_linear(channel, rate / 8000, rate), 8000, chroma)
    bands = [max(0.0, v - u) for u, v in zip([0.0] + powers, powers)]
    total = sum(bands) or 1.0
    return [x / total for x in bands], crosses / (count * length), chroma


def _role(bands, crossings, rate, crest, chroma, energy):
    sub, low_mid, mid, high = bands
    bright = high > 0.22 or crossings * rate > 5500
    color = "bright" if bright else "dark" if sub + low_mid > 0.83 else "warm"
    sustained, attack = _envelope_shape(energy)
    transient = (crest > 10 and attack > 0.3) or sustained < 0.45
    if sub > 0.60:
        role = "kick" if transient else "bass"
    elif high > 0.55 or crossings * rate > 7500:
        role = "perc" if transient or high > 0.8 else "fx"
    elif transient:
        role = "drums" if sub > 0.12 else "perc"
    elif sub > 0.12 and mid > 0.1 and high > 0.04:
        role = "full_mix"
    elif sustained > 0.55 and (len(energy) >= 150 or mid > 0.5):
        role = "pad"
    elif sum(x > max(chroma) * 0.15 for x in chroma) >= 3:
        role = "chords"
    else:
        role = "synth"
    return role, color


def _local_clap(app_dir):
    """Accept an explicit local model, app weights or a cached HF snapshot."""
    roots = [app_dir / "data" / folder / "clap" for folder in ("models", "runtime")]
    roots.extend((backends.resolve_state_root(app_dir) / "models/clap",
                  Path("/var/lib/agent-rocko/models/clap")))
    configured = os.getenv("ROCKO_CLAP_MODEL")
    if configured:
        roots.insert(0, Path(configured))
    if os.getenv("AR_MODEL_ROOT"):
        roots.append(Path(os.environ["AR_MODEL_ROOT"]) / "clap")
    for home in (os.getenv("HF_HOME"), app_dir / "data/runtime/.tmp/xdg-cache"):
        if home and Path(home).is_absolute() and not backends.is_c_drive_path(home):
            roots.extend(Path(home).glob("hub/models--laion--clap-*/snapshots/*"))
    for root in roots:
        if not root.is_absolute() or backends.is_c_drive_path(root):
            continue
        if root.is_dir() and (root / "config.json").is_file():
            for name in ("model.safetensors", "pytorch_model.bin"):
                if (root / name).is_file() and not backends.is_c_drive_path(root / name):
                    return root
        for weights in ([root] if root.is_file() else sorted(root.glob("*.pt"))):
            if weights.suffix == ".pt" and not backends.is_c_drive_path(weights):
                return weights
    return None


def _env_has_clap_deps(environment: Path) -> bool:
    """Fast filesystem check for numpy/torch in candidate venv before selecting it over a working ML env."""
    for pattern in ("lib/python*/site-packages", "Lib/site-packages"):
        for sp_dir in environment.glob(pattern):
            if (sp_dir / "torch").exists() and (
                (sp_dir / "transformers").exists() or (sp_dir / "laion_clap").exists()
            ):
                return True
    return False


def _find_ml_python(app_dir):
    runtime = Path(app_dir) / "data/runtime"
    environments = [runtime / "clap/venv", runtime / "venv"]
    shared_envs: list[Path] = []
    for state in dict.fromkeys((backends.resolve_state_root(app_dir), Path("/var/lib/agent-rocko"))):
        root = state / "components/runtime/.python-env"
        if backends.is_c_drive_path(root):
            continue
        receipt = backends._read_json_receipt(root / "selected.json") or {}
        name = receipt.get("environment")
        if isinstance(name, str) and re.fullmatch(r"[\w.-]+", name) and name not in (".", ".."):
            shared_envs.append(root / name)
    candidates: list[tuple[Path, str, bool]] = []
    for environment in [*environments, *shared_envs]:
        for relative in ("bin/python", "Scripts/python.exe"):
            candidate = environment / relative
            if not backends.is_c_drive_path(candidate) and candidate.is_file():
                is_dedicated_or_shared = (environment == runtime / "clap/venv") or (environment in shared_envs)
                has_deps = is_dedicated_or_shared or _env_has_clap_deps(environment)
                candidates.append((environment, str(candidate), has_deps))
                break
    for _, exe, has_deps in candidates:
        if has_deps:
            return exe
    if candidates:
        return candidates[0][1]
    return sys.executable if not backends.is_c_drive_path(sys.executable) else None


def _clap_inference(path, prompt, checkpoint):
    """Only executed in the offline child, never import ML packages in the host."""
    # LAION also loads a tokenizer. Fail closed even if an optional package
    # attempts to fetch missing assets outside the Hugging Face offline API.
    def offline(event, args):
        if event in ("socket.connect", "socket.getaddrinfo"):
            raise PermissionError("CLAP analysis requires local assets")

    sys.addaudithook(offline)
    import numpy as np
    import torch

    left, right, rate, *_ = _read_prefix(path, 10)
    mono = (np.asarray(left) + np.asarray(right)) * 0.5
    audio = np.interp(np.arange(round(len(mono) * 48000 / rate)) * rate / 48000,
                      np.arange(len(mono)), mono).astype(np.float32)
    def infer(device):
        if checkpoint.is_dir():
            from transformers import ClapModel, ClapProcessor

            processor = ClapProcessor.from_pretrained(checkpoint, local_files_only=True)
            model = ClapModel.from_pretrained(checkpoint, local_files_only=True).to(device).eval()
            audio_arg = "audios" if "audios" in inspect.signature(processor.__call__).parameters else "audio"
            inputs = processor(text=[prompt], **{audio_arg: audio}, sampling_rate=48000,
                               return_tensors="pt", padding=True)
            result = model(**{key: value.to(device) for key, value in inputs.items()})
            a, b = result.audio_embeds, result.text_embeds
        else:
            import laion_clap

            model = laion_clap.CLAP_Module(enable_fusion="fusion" in checkpoint.name, device=device)
            model.load_ckpt(ckpt=str(checkpoint))
            model.eval()
            a = model.get_audio_embedding_from_data(x=torch.from_numpy(audio[None, :]), use_tensor=True)
            b = model.get_text_embedding([prompt], use_tensor=True)
        return torch.nn.functional.cosine_similarity(a, b).item()

    with torch.inference_mode():
        if torch.cuda.is_available():
            try:
                return infer("cuda")
            except RuntimeError:
                torch.cuda.empty_cache()
        return infer("cpu")


def score_with_clap(wav_path, prompt, app_dir, *, deadline=None):
    """Return normalized similarity or None. No implicit model or tokenizer downloads."""
    if not app_dir or not prompt.strip():
        return None
    try:
        app = Path(app_dir).resolve()
        if backends.is_c_drive_path(app) or backends.is_c_drive_path(wav_path):
            return None
        checkpoint = _local_clap(app)
        python = _find_ml_python(app)
        if not checkpoint or not python:
            return None
        env, tmp = backends.runtime_tmp_env(app)
        env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
                   TORCH_FORCE_WEIGHTS_ONLY_LOAD="1",
                   TRANSFORMERS_CACHE=env["HF_HUB_CACHE"], PYTHONDONTWRITEBYTECODE="1")
        timeout = 60 if deadline is None else min(60, deadline - time.monotonic())
        if timeout <= 0:
            return None
        proc = subprocess.run(
            [python, str(Path(__file__).resolve()), str(Path(wav_path).resolve()), str(checkpoint)],
            cwd=tmp, env=env, timeout=timeout, input=prompt, encoding="utf-8", capture_output=True, check=True,
        )
        similarity = float(proc.stdout.strip().splitlines()[-1])
        if math.isfinite(similarity):
            return round(_unit((1 + similarity) / 2), 4)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError, backends.BackendError):
        pass
    return None


def _parse_key(value):
    text = str(value or "").strip().replace("♭", "b").replace("♯", "#")
    match = re.fullmatch(r"([A-Ga-g])([#b]?)\s*(major|minor|maj|min|m)?", text, re.I)
    if not match:
        return None
    root, accidental, suffix = match.groups()
    pos = (_NOTES.index(root.upper()) + {"#": 1, "b": -1, "": 0}[accidental.lower()]) % 12
    mode = "minor" if suffix != "M" and (suffix or "").lower() in ("m", "min", "minor") else "major"
    return _NOTES[pos], mode


def score_candidate(analysis, target_bpm=None, target_key=None, clap_score=None, *, context=None) -> dict:
    """Return additive point contributions. CLAP reserves 15% when available."""
    notes = []
    loudness = float(analysis.get("integrated_lufs", analysis.get("lufs", -20)))
    distance = max(-16 - loudness, loudness + 6, 0)
    technical = 35 * _unit(1 - distance / 24)
    if analysis.get("clipping_risk") or analysis.get("true_peak_dbtp", -1) >= 0:
        technical = 0.0
        notes.append("Clipping risk")
    elif distance:
        notes.append("Loudness outside -16 to -6 LUFS")

    tempo = _unit(analysis.get("bpm_confidence", 0))
    if target_bpm and target_bpm > 0:
        error = abs((analysis.get("bpm_estimate") or 0) / target_bpm - 1)
        tempo = _unit(1 - max(0, error - 0.01) / 0.12)
        if error > 0.05:
            notes.append("Tempo outside target")
    harmony = _unit(analysis.get("key_confidence", 0))
    target = _parse_key(target_key)
    if target:
        actual = _parse_key(f"{analysis.get('key_root', '')} {analysis.get('key_mode', '')}")
        harmony = float(actual == target)
        if not harmony:
            notes.append("Key differs from target")
    seam = _unit(analysis.get("loop_seam_score", 0))
    if seam < 0.5:
        notes.append("Audible loop boundary likely")
    if clap_score is None:
        clap_score = analysis.get("clap_score")
    semantic = clap_score is not None and math.isfinite(clap_score)
    points = {"technical": technical, "tempo": 25 * tempo, "harmony": 25 * harmony, "seam": 15 * seam}
    if semantic:
        points = {key: value * 0.85 for key, value in points.items()}
    points["semantic"] = 15 * _unit(clap_score) if semantic else 0.0
    if context is not None:
        role = context.get("role") or analysis.get("predicted_role")
        melodic = {"synth", "lead", "arp", "chord", "chords", "pad", "melodic", "motif"}
        bands = analysis.get("band_energies") or {}
        penalty = 0
        if (role in melodic | {"hat", "hats", "perc", "percussion"}
                and context.get("avoid_sub_mud", True) and bands.get("sub", 0) > .35):
            penalty += 22
            notes.append("Low-end clash (<145 Hz) for non-bass role")
        if (analysis.get("rms_dbfs", 0) < -34 or
                (role in {"synth", "lead", "arp"} and bands and bands.get("mid", 0) + bands.get("high", 0) < .08)):
            penalty += 30
            notes.append("Weak/bleed melodic energy")
        if context.get("density") == "minimal":
            existing = set(context.get("existing_roles") or ())
            busy = (analysis.get("transient_density", 0) > (.65 if role in melodic else .9) or analysis.get("harmonic_clash", 0) > .5
                    or (role in melodic and target and harmony < .5)
                    or analysis.get("predicted_role") in ("full_mix", "drums") and role in melodic)
            if busy or (role in melodic and existing & melodic) or (role == "full_mix" and existing):
                penalty += 20
                notes.append("Minimal voice-budget clash")
        points["compatibility"] = -min(float(penalty),sum(points.values()))
    if analysis.get("is_silent") or analysis.get("rms_dbfs", 0) <= -100:
        points = dict.fromkeys(points, 0.0)
        notes = ["Silent take"] if context is None else ["Silent take", *notes]
    breakdown = {key: round(value, 2) for key, value in points.items()}
    return {"score": max(0.0, min(100.0, round(sum(breakdown.values()), 2))),
            "scoring_mode": "clap+musical" if semantic else "musical_dsp",
            "breakdown": breakdown, "notes": notes}


def analyze_audio_file(wav_path: Path, prompt: str = "", target_bpm: float | None = None,
                       target_key: str | None = None, app_dir: Path | None = None, *,
                       read_only: bool = False, deadline: float | None = None, context=None) -> dict:
    """Analyze at most a minute. Duration and bar count describe the whole take."""
    path = Path(wav_path)
    if backends.is_c_drive_path(path):
        raise AudioAnalysisError("analysis.unsafe_path", "Keep WAV files off C:")
    if target_bpm is not None and (not math.isfinite(target_bpm) or target_bpm <= 0):
        raise AudioAnalysisError("analysis.bad_bpm", "Target BPM must be positive and finite")
    try:
        left, right, rate, frames, channels, end_l, end_r = _read_prefix(path, 60)
    except (OSError, EOFError, wave.Error, ValueError, sample_prep.SamplePrepError) as exc:
        raise AudioAnalysisError("analysis.bad_wav", f"Cannot analyze WAV: {exc}") from exc
    energy, levels = _levels(left, right, rate, channels, deadline=deadline)
    bpm, confidence, offset = _tempo(energy, rate / round(rate / 100), target_bpm)
    bands, zcr, chroma = _spectrum(left, right, rate)
    root, mode, key_confidence = _key(chroma)
    role, brightness = _role(bands, zcr, rate, levels["crest_factor_db"], chroma, energy)

    def discontinuity(start, end):
        # Discount the normal sample-to-sample slope of a continuous waveform.
        step = start[0] - end[-1]
        slope = ((start[1] - start[0]) + (end[-1] - end[-2])) / 2 if len(start) > 1 else 0
        return abs(step - slope)

    jump = max(discontinuity(left, end_l), discontinuity(right, end_r))
    seam = _unit(1 - jump / max(0.01, levels["peak_linear"]))
    clap = None
    if not read_only and not levels["is_silent"]:
        clap = score_with_clap(path, prompt, app_dir, deadline=deadline)
    result = {
        **levels, "duration_s": round(frames / rate, 4), "sample_rate": rate,
        "bpm_estimate": bpm, "bpm_confidence": confidence, "downbeat_offset_s": offset,
        "suggested_bars": round(frames / rate * (bpm or target_bpm or 0.0) / 240, 3),
        "key_root": root, "key_mode": mode, "key_confidence": key_confidence,
        "band_energies": dict(zip(("sub", "low_mid", "mid", "high"), bands)),
        "zero_crossing_density": round(zcr, 6), "predicted_role": role, "brightness": brightness,
        "loop_seam_score": round(seam, 4), "clap_score": clap,
    }
    if context is not None:
        # Count pronounced attacks per beat, ignoring adjacent bins of one onset.
        rises = [max(0.0, level-before) for before,level in zip(energy,energy[1:])]
        threshold = max(rises,default=0) * .22
        onsets = sum(value > threshold and value >= before and value > after
                     for before,value,after in zip([0.0]+rises,rises,rises[1:]+[0.0]))
        beats = max(1.0, len(energy)/100 * (target_bpm or bpm or 120)/60)
        result["transient_density"] = _unit(onsets/(beats*4))
    result.update(score_candidate(result, target_bpm, target_key, clap, context=context))
    return result


if __name__ == "__main__":
    print(_clap_inference(Path(sys.argv[1]), sys.stdin.buffer.read().decode("utf-8"), Path(sys.argv[2])))
