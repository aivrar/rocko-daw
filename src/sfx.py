"""Deterministic arcade SFX using the jsfxr-style oscillator, slide and envelope."""
from io import BytesIO
from pathlib import Path
import hashlib
import math
import random
import struct
import tempfile
import wave

SAMPLE_RATE = 44_100
# Waveform, start Hz, slide in octaves/second, attack, sustain, decay in seconds.
PRESETS = {
    "pickup": ("square", 660, 6, .003, .055, .12),
    "laser": ("sawtooth", 1400, -12, .002, .065, .20),
    "explosion": ("noise", 1900, -4, .008, .10, .65),
    "powerup": ("triangle", 220, 7, .025, .22, .29),
    "hit": ("noise", 3400, -20, .001, .016, .13),
    "jump": ("square", 240, 9, .004, .065, .15),
    "blip": ("sine", 880, 0, .003, .045, .055),
    "click": ("noise", 8500, 0, .001, .003, .014),
    "custom": ("square", 440, 0, .01, .12, .19),
}
WAVES = ("square", "sawtooth", "triangle", "sine", "noise")


def number(value, name, low, high):
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError(f"{name} must be a number between {low} and {high}")
    return value


def synthesize(options):
    preset = options.get("preset", "pickup")
    if not isinstance(preset, str) or preset not in PRESETS:
        raise ValueError("Unknown SFX preset")
    shape, hz, slide, attack, sustain, decay = PRESETS[preset]
    shape = options.get("waveform", shape)
    if shape not in WAVES:
        raise ValueError("Unknown SFX waveform")
    hz = number(options.get("frequency_hz", hz), "frequency_hz", 20, 12000)
    slide = number(options.get("pitch_slide", slide), "pitch_slide", -24, 24)
    seed = options.get("seed", 0)
    if type(seed) is not int or not 0 <= seed <= 2**32 - 1:
        raise ValueError("seed must be an unsigned 32-bit integer")
    envelope = options.get("envelope", {})
    defaults = {"attack": attack, "sustain": sustain, "decay": decay}
    if not isinstance(envelope, dict) or envelope.keys() - defaults.keys():
        raise ValueError("envelope accepts attack, sustain and decay in seconds")
    attack, sustain, decay = (
        round(SAMPLE_RATE * number(envelope.get(key, default), key, .001, 2))
        for key, default in defaults.items()
    )

    rng = random.Random(seed)
    phase = rng.random()
    noise = rng.uniform(-1, 1)
    frames = attack + sustain + decay
    pcm = bytearray(frames * 2)
    ratio = 2 ** (slide / SAMPLE_RATE)
    for i in range(frames):
        if i < attack:
            level = i / attack
        elif i < attack + sustain:
            level = 1
        else:
            level = (frames - i - 1) / decay
        if shape == "square":
            value = 1 if phase < .42 else -1
        elif shape == "sawtooth":
            value = 2 * phase - 1
        elif shape == "triangle":
            value = 1 - 4 * abs(phase - .5)
        elif shape == "sine":
            value = math.sin(phase * math.tau)
        else:
            value = noise
        struct.pack_into("<h", pcm, i * 2, round(value * level * 26000))
        phase += hz / SAMPLE_RATE
        if phase >= 1:
            phase -= 1
            if shape == "noise":
                noise = rng.uniform(-1, 1)
        hz = max(20, min(12000, hz * ratio))

    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return preset, seed, output.getvalue()


def generate(folder: Path, project_id: str, options: dict):
    preset, seed, wav = synthesize(options)
    digest = hashlib.sha256(wav).hexdigest()
    root = folder.resolve()
    # A project ID comes from SQLite, and is never used verbatim as a path component.
    project_key = hashlib.sha256(project_id.encode()).hexdigest()[:16]
    relative = Path("data", "outputs", "sfx", project_key, f"{preset}-{digest}.wav")
    out = root / relative
    if out.parent.resolve() != out.parent or out.parent.drive.upper() == "C:":
        raise OSError("SFX output must be inside the app on a non-system drive")
    out.parent.mkdir(parents=True, exist_ok=True)
    # Publish atomically so repeat and concurrent renders never expose partial WAVs.
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=out.parent, delete=False) as staging:
            tmp = Path(staging.name)
            staging.write(wav)
        tmp.replace(out)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    return {
        "project_id": project_id, "preset": preset, "seed": seed,
        "relative_path": relative.as_posix(), "sha256": digest,
        "bytes": len(wav), "sample_rate": SAMPLE_RATE, "channels": 1, "sample_width": 2,
    }
