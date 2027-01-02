"""Seeded arcade oscillators and layered stereo Foley synthesis."""
from array import array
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
FOLEY_PRESETS = {
    "riser_cinematic": 4.0, "impact_boom": 2.4, "whoosh_sweep": 1.2,
    "vinyl_crackle": 5.0, "rain_ambience": 6.0, "room_tone": 5.0,
    "tape_stop": 1.1, "sub_drop": 2.2, "reverse_swell": 2.5,
    "crowd_swell": 4.0, "metallic_scrape": 1.8, "heart_pulse": 2.4,
}


def number(value, name, low, high):
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError(f"{name} must be a number between {low} and {high}")
    return value


def _seed(options):
    seed = options.get("seed", 0)
    if type(seed) is not int or not 0 <= seed <= 2**32 - 1:
        raise ValueError("seed must be an unsigned 32-bit integer")
    return seed


def _resonator(rate, hz, decay):
    """Two-pole resonator with an impulse response of exp(-t / decay) * sin(2 pi f t)."""
    angle = math.tau * hz / rate
    radius = math.exp(-1 / (decay * rate))
    a, b, gain = 2 * radius * math.cos(angle), radius * radius, math.sin(angle)
    prev = older = 0.0

    def ring(excitation):
        nonlocal prev, older
        prev, older = gain * excitation + a * prev - b * older, prev
        return prev

    return ring


def _transitions(preset, rate, frames, rng):
    """Sweep a resonant band through air, with a separate pitched layer."""
    sin, tau, noise = math.sin, math.tau, rng.random
    phase = tau * noise()
    low = band = air = 0.0
    for i in range(frames):
        x, t = i / frames, i / rate
        if preset == "whoosh_sweep":
            level = math.exp(-23 * (x - .52) ** 2)
            pan = .85 * math.tanh(5 * (x - .5))
            cutoff = 340 + 3400 * level
            phase += tau * (145 - 103 * x) / rate
            tone = .28 * sin(phase)
        elif preset == "riser_cinematic":
            level = x ** 1.55 * (.86 + .14 * sin(tau * t * (1 + 5 * x)))
            pan = .28 * sin(tau * t * (1 + x))
            cutoff = 230 * 24 ** x
            phase += tau * 52 * 19 ** x / rate
            tone = .38 * sin(phase) + .21 * sin(phase * 2.012) + .11 * sin(phase * 3.96)
        else:  # Reversed metallic attack, with the high partials arriving last.
            level = math.exp(-5.3 * (1 - x))
            pan = .4 * (1 - 2 * x)
            cutoff = 510 + 4300 * x * x
            phase += tau * 174 / rate
            tone = .58 * sin(phase) + x * (.34 * sin(2.72 * phase) + .23 * sin(5.18 * phase))
        # State variable bandpass. Limit the coefficient for stability at both rates.
        f = 2 * sin(math.pi * cutoff / rate)
        white = 2 * noise() - 1
        low += f * band
        band += f * (white - low - .39 * band)
        air += .08 * (white - air)
        mid = level * (tone + .67 * band + air)
        side = level * .12 * (noise() - noise())
        yield mid * (1 - pan) + side, mid * (1 + pan) - side


def _bass_effects(preset, rate, frames, rng):
    sin, exp, tau, noise = math.sin, math.exp, math.tau, rng.random
    phase = tau * noise()
    body = _resonator(rate, 94, .045)
    rumble = 0.0
    period = min(frames / rate, rng.uniform(.73, .81))
    for i in range(frames):
        t, x = i / rate, i / frames
        white = 2 * noise() - 1
        rumble += .014 * (white - rumble)
        if preset == "impact_boom":
            phase += tau * (39 + 138 * exp(-39 * t)) / rate
            punch = sin(phase) + .24 * sin(2.05 * phase)
            mid = punch * exp(-6 * x) + .031 * body(white) * exp(-4 * x)
            mid += .82 * white * exp(-76 * t) + rumble * 2.2 * exp(-3 * x)
            width = .32 * exp(-11 * x)
        elif preset == "sub_drop":
            phase += tau * (27 + 119 * exp(-5.4 * x)) / rate
            mid = (sin(phase) + .19 * sin(2 * phase) + .07 * sin(3 * phase)) * (1 - x ** 3)
            mid += rumble * exp(-3 * x)
            width = .13 * exp(-13 * x)
        elif preset == "tape_stop":
            speed = (1 - x ** 1.65) ** 2 * (1 + .014 * sin(tau * 6 * t) + .045 * rumble)
            phase += tau * 198 * speed / rate
            mid = math.sqrt(speed) * (sin(phase) + .44 * sin(2 * phase) + .28 * sin(3.01 * phase))
            mid += speed * (.08 * white + .33 * rumble)
            width = .11 * speed
        else:  # Distinct valve closures, the second shorter and higher.
            beat = t % period
            second = beat >= period * .31
            u = (beat / period - (.31 if second else 0)) * .78
            envelope = u * 102 * exp(-u * (42 if second else 31))
            mid = envelope * (sin(tau * u * ((78 if second else 54) + 21 * exp(-30 * u))) + 2.7 * rumble)
            mid += .011 * body(white * envelope)
            width = .053 * envelope
        yield mid + width * (noise() - .5), mid + width * (noise() - .5)


def _ambience(preset, rate, frames, rng):
    sin, tau, noise = math.sin, math.tau, rng.random
    vinyl = preset == "vinyl_crackle"
    left_ring = _resonator(rate, 2860 if vinyl else 1370, .0006 if vinyl else .004)
    right_ring = _resonator(rate, 3210 if vinyl else 1860, .0008 if vinyl else .003)
    air_l = air_r = low = 0.0
    offset = tau * noise()
    for i in range(frames):
        t = i / rate
        a, b = 2 * noise() - 1, 2 * noise() - 1
        air_l += .095 * (a - air_l)
        air_r += .095 * (b - air_r)
        low += .009 * (air_l + air_r - low)
        if vinyl:
            # Dust clicks and occasional deeper scratches over surface noise and platter rumble.
            event = noise() * rate
            pop = (noise() - .5) * (2 if event < 4 else .58) if event < 78 else 0
            mid = .024 * sin(tau * 36 * t + .45 * sin(3.49 * t)) + .18 * low + pop
            yield mid + .08 * air_l + left_ring(pop * a), mid + .08 * air_r + right_ring(pop * b)
        elif preset == "rain_ambience":
            gust = .77 + .14 * sin(2.9 * t + offset) + .09 * sin(5.1 * t)
            drop = (noise() - .5) if noise() * rate < 240 else 0
            bed = 1.6 * low * gust
            yield (bed + gust * (.14 * a + .56 * air_l) + left_ring(drop * a),
                   bed + gust * (.14 * b + .56 * air_r) + right_ring(drop * b))
        else:
            fan = .18 * sin(tau * 60 * t + offset) + .076 * sin(tau * 120 * t)
            mid = 2.5 * low + fan * (.83 + .17 * sin(1.7 * t))
            yield mid + .42 * air_l + .02 * a, mid + .42 * air_r + .02 * b


def _crowd_or_scrape(preset, rate, frames, rng):
    sin, tau, noise = math.sin, math.tau, rng.random
    crowd = preset == "crowd_swell"
    modes = (465, 760, 1180, 1570) if crowd else (911, 2231, 3793, 6367)
    a, b, c, d = (_resonator(rate, hz, .009 if crowd else .024) for hz in modes)
    phase = tau * noise()
    grain = 0.0
    for i in range(frames):
        t, x = i / rate, i / frames
        left, right = noise() - .5, noise() - .5
        if crowd:
            level = sin(math.pi * x ** 1.45) ** .8
            phase += tau * (1240 + 170 * sin(7 * t) + 47 * sin(18 * t)) / rate
            cheer = .16 * sin(phase) * max(0, sin(8 * t)) ** 6
            yield (level * (.17 * a(left) + .11 * c(right) + left + cheer),
                   level * (.17 * b(right) + .1 * d(left) + right - .4 * cheer))
        else:
            # Stick-slip impulses excite inharmonic modes that ring beyond each contact.
            if noise() * rate < 560 + 380 * sin(14 * t):
                grain = noise() ** 3
            grain *= .997
            scrape = left * grain * sin(math.pi * x) ** .42
            yield (.13 * (a(scrape) + c(scrape)) + scrape,
                   .11 * (b(scrape) + d(scrape)) + right * grain * .32)


def _foley(options, preset):
    seed = _seed(options)
    rate = options.get("sample_rate", 48_000)
    if type(rate) is not int or rate not in (44_100, 48_000):
        raise ValueError("sample_rate must be 44100 or 48000")
    duration = number(options.get("duration_s", FOLEY_PRESETS[preset]), "duration_s", .2, 16)
    intensity = number(options.get("intensity", .85), "intensity", .1, 1)
    frames = round(rate * duration)
    if preset in ("riser_cinematic", "whoosh_sweep", "reverse_swell"):
        layers = _transitions
    elif preset in ("impact_boom", "sub_drop", "tape_stop", "heart_pulse"):
        layers = _bass_effects
    elif preset in ("room_tone", "vinyl_crackle", "rain_ambience"):
        layers = _ambience
    else:
        layers = _crowd_or_scrape

    # Unequal early reflections above the bass range keep the sub centered.
    delay = [0.0] * round(rate * .017)
    offset = round(rate * .006)
    audio = array("f")
    peak = bass = 0.0
    for i, (left, right) in enumerate(layers(preset, rate, frames, random.Random(seed))):
        mid = (left + right) * .5
        bass += .023 * (mid - bass)
        envelope = min(1., i / (.002 * rate), (frames - 1 - i) / (.012 * rate))
        left = (left + .23 * delay[(i + offset) % len(delay)]) * envelope
        right = (right + .19 * delay[i % len(delay)]) * envelope
        delay[i % len(delay)] = mid - bass
        peak = max(peak, abs(left), abs(right))
        audio.append(left)
        audio.append(right)

    # Normalize both channels together before the single 24-bit quantization.
    gain = intensity * 7_500_000 / max(peak, 1e-9)
    pcm = bytearray()
    for sample in audio:
        pcm.extend(round(sample * gain).to_bytes(3, "little", signed=True))
    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((2, 3, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return preset, seed, output.getvalue()


def synthesize(options):
    preset = options.get("preset", "pickup")
    if isinstance(preset, str) and preset in FOLEY_PRESETS:
        return _foley(options, preset)
    if not isinstance(preset, str) or preset not in PRESETS:
        raise ValueError("Unknown SFX preset")
    shape, hz, slide, attack, sustain, decay = PRESETS[preset]
    shape = options.get("waveform", shape)
    if shape not in WAVES:
        raise ValueError("Unknown SFX waveform")
    hz = number(options.get("frequency_hz", hz), "frequency_hz", 20, 12000)
    slide = number(options.get("pitch_slide", slide), "pitch_slide", -24, 24)
    seed = _seed(options)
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
    with wave.open(BytesIO(wav), "rb") as reader:
        channels, width, rate = reader.getparams()[:3]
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
        "bytes": len(wav), "sample_rate": rate, "channels": channels, "sample_width": width,
    }
