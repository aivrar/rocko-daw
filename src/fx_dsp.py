"""Ordered offline stereo inserts. All delay lines and filter states use float64."""
from __future__ import annotations

from array import array
import base64
from itertools import repeat
import math

from fx import EFFECTS

# Ducking for a keyed track that has no compressor. ui/audio_engine.js uses the same values.
DEFAULT_DUCK = {"threshold": -24.0, "ratio": 4.0, "attack": 0.005, "release": 0.11}
DEFAULT_DUCK_CAP_DB = -6.0


def _biquad(kind, sr, hz, q=math.sqrt(0.5), gain=0.0):
    """Audio EQ Cookbook, normalized to a0=1. Shelves use slope S=1."""
    w = math.tau * min(hz, 0.45 * sr) / sr
    c, s = math.cos(w), math.sin(w)
    q_floor = 0.5 if kind in ("lowpass", "highpass") else 0.01
    alpha = s / (2 * max(q_floor, q))
    a = 10 ** (gain / 40)
    if kind in ("lowpass", "highpass"):
        sign = 1 if kind == "lowpass" else -1
        b0 = b2 = (1 - sign * c) / 2
        b1 = 2 * sign * b0
        a0, a1, a2 = 1 + alpha, -2 * c, 1 - alpha
    elif kind == "peaking":
        b0, b1, b2 = 1 + alpha * a, -2 * c, 1 - alpha * a
        a0, a1, a2 = 1 + alpha / a, -2 * c, 1 - alpha / a
    else:
        sign = 1 if kind == "lowshelf" else -1
        beta = math.sqrt(2 * a) * s
        u, v = a + 1, a - 1
        b0 = a * (u - sign * v * c + beta)
        b1 = 2 * a * (sign * v - u * c)
        b2 = a * (u - sign * v * c - beta)
        a0 = u + sign * v * c + beta
        a1 = -2 * (sign * v + u * c)
        a2 = u + sign * v * c - beta
    return tuple(x / a0 for x in (b0, b1, b2, a1, a2))


def _filter(samples, coeffs, memory):
    b0, b1, b2, a1, a2 = coeffs
    z1, z2 = memory
    for i, x in enumerate(samples):
        y = b0 * x + z1
        z1, z2 = b1 * x - a1 * y + z2, b2 * x - a2 * y
        samples[i] = y
    memory[:] = z1, z2


def _pole(seconds, sr):
    return math.exp(-1 / (seconds * sr)) if seconds else 0.0


class _Dynamics:
    """One peak detector and gain for both channels, with zero added latency."""

    def __init__(self, kind, p, sr, cap_db=None):
        self.limiter = kind == "limiter"
        self.threshold = 10 ** (p["ceiling" if self.limiter else "threshold"] / 20)
        self.slope = 1 - 1 / p.get("ratio", 1)
        self.attack = _pole(p.get("attack", 0), sr)
        self.release = _pole(p["release"], sr)
        self.floor = 0.0 if cap_db is None else 10 ** (cap_db / 20)
        self.envelope = 0.0

    def process(self, left, right, key=None):
        """Detect from key, an iterable of peaks, or from the audio itself when it is None."""
        level, threshold = self.envelope, self.threshold
        if key is None:
            key = map(max, map(abs, left), map(abs, right))
        for i, (xl, xr, peak) in enumerate(zip(left, right, key)):
            pole = self.attack if peak > level else self.release
            level = peak + pole * (level - peak)
            if level > threshold:
                gain = threshold / level
                if not self.limiter:
                    gain = max(self.floor, gain ** self.slope)
                left[i], right[i] = xl * gain, xr * gain
        self.envelope = level

    def snapshot_state(self):
        return self.envelope

    def restore_state(self, state):
        self.envelope = float(state)


class _Channel:
    """Independent channel history for filters and time-based inserts."""

    def __init__(self, kind, p, sr, channel):
        self.kind, self.p, self.sr = kind, p, sr
        self.frame = 0
        self.filters = []
        sizes = []
        if kind == "eq3":
            for band, shape in (("low", "lowshelf"), ("mid", "peaking"), ("high", "highshelf")):
                gain = p[band + "_gain"]
                if gain:
                    self.filters.append(_biquad(shape, sr, p[band + "_freq"], p["mid_q"], gain))
        elif kind in ("lowpass", "highpass"):
            self.filters.append(_biquad(kind, sr, p["frequency"], p["q"]))
        elif kind == "saturator":
            self.filters.append(_biquad("lowpass", sr, p["tone"]))
        elif kind == "delay":
            sizes = [round(sr * p["delay_time"])]
            self.filters.append(_biquad("lowpass", sr, 3400))
        elif kind == "chorus":
            sizes = [math.ceil(sr * 0.026) + 2]
        elif kind == "reverb":
            # Four parallel damped combs followed by two serial allpasses.
            sizes = [round((n + 23 * channel) * sr / 44100)
                     for n in (1116, 1188, 1277, 1356, 556, 441)]
            self.feedback = [0.001 ** (n / (sr * p["decay"])) for n in sizes[:4]]
        self.lines = [array("d", [0.0]) * max(1, n) for n in sizes]
        self.memory = [[0.0, 0.0] for _ in self.filters]
        if kind == "reverb":
            self.memory.append([0.0] * 4)

    def snapshot_state(self):
        return {
            "frame": self.frame,
            "memory": [row.copy() for row in self.memory],
            "lines": [base64.b64encode(line).decode("ascii") for line in self.lines],
        }

    def restore_state(self, state):
        self.frame = int(state["frame"])
        self.memory = [row.copy() for row in state["memory"]]
        for line, encoded in zip(self.lines, state["lines"], strict=True):
            values = array("d", base64.b64decode(encoded, validate=True))
            if len(values) != len(line):
                raise ValueError("Insert delay line length mismatch")
            line[:] = values

    def _delay(self, samples):
        line = self.lines[0]
        n = len(line)
        pos = self.frame % n
        feedback = self.p["feedback"]
        b0, b1, b2, a1, a2 = self.filters[0]
        z1, z2 = self.memory[0]
        for i, x in enumerate(samples):
            tap = line[pos]
            y = b0 * tap + z1
            z1, z2 = b1 * tap - a1 * y + z2, b2 * tap - a2 * y
            line[pos] = x + feedback * y
            samples[i] = y
            pos = (pos + 1) % n
        self.memory[0][:] = z1, z2

    def _chorus(self, samples):
        line = self.lines[0]
        n = len(line)
        speed = math.tau * self.p["rate"] / self.sr
        depth = self.p["depth"] * self.sr
        base = 0.016 * self.sr
        for i, x in enumerate(samples):
            frame = self.frame + i
            delay = base + depth * math.sin(speed * frame)
            whole = int(delay)
            frac = delay - whole
            j = (frame - whole) % n
            samples[i] = line[j] * (1 - frac) + line[j - 1] * frac
            line[frame % n] = x

    def _reverb(self, samples):
        out = [0.0] * len(samples)
        for k, line in enumerate(self.lines):
            n = len(line)
            pos = self.frame % n
            if k < 4:
                damp = self.memory[0][k]
                feedback = self.feedback[k]
                for i, x in enumerate(samples):
                    tap = line[pos]
                    damp = 0.75 * tap + 0.25 * damp
                    line[pos] = x * 0.25 + feedback * damp
                    out[i] += tap
                    pos = (pos + 1) % n
                self.memory[0][k] = damp
            else:
                for i, x in enumerate(out):
                    y = line[pos] - 0.5 * x
                    line[pos] = x + 0.5 * y
                    out[i] = y
                    pos = (pos + 1) % n
        samples[:] = out

    def process(self, samples):
        wet = self.p.get("wet", 1.0)
        dry = samples.copy() if wet < 1 else None
        if self.kind == "delay":
            self._delay(samples)
        elif self.kind == "reverb":
            self._reverb(samples)
        elif self.kind == "chorus":
            self._chorus(samples)
        elif self.kind == "bitcrusher":
            levels = 2 ** (int(self.p["bits"]) - 1)
            for i, x in enumerate(samples):
                samples[i] = math.floor(x * levels + 0.5) / levels
        else:
            if self.kind == "saturator":
                drive = self.p["drive"]
                norm = max(0.1, math.tanh(drive))
                for i, x in enumerate(samples):
                    samples[i] = math.tanh(drive * (x + 0.07 * x * x)) / norm
            for coeffs, memory in zip(self.filters, self.memory):
                _filter(samples, coeffs, memory)
        if dry is not None:
            for i, x in enumerate(dry):
                samples[i] = (1 - wet) * x + wet * samples[i]
        self.frame += len(samples)


class TrackFxChain:
    """Process mutable stereo blocks in place. Restore into the same rack and rate.

    With keyed=True, another track drives the gain of the first active compressor.
    A rack without any compressor ducks with DEFAULT_DUCK after its last insert, and a
    rack whose compressors are all bypassed does not duck.
    """

    def __init__(self, chain, sr, keyed=False):
        self.slots = []
        self.key_slot = None
        has_compressor = False
        for item in chain or ():
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            has_compressor = has_compressor or kind == "compressor"
            if item.get("enabled", True) is False or not isinstance(kind, str) or kind not in EFFECTS:
                continue
            params = item.get("params")
            p = {}
            for key, (default, low, high) in EFFECTS[kind].items():
                v = params.get(key) if isinstance(params, dict) else None
                p[key] = v if type(v) in (float, int) and low <= v <= high else default
            if p.get("wet") == 0:
                continue
            if kind in ("compressor", "limiter"):
                if keyed and kind == "compressor" and self.key_slot is None:
                    self.key_slot = len(self.slots)
                self.slots.append((_Dynamics(kind, p, sr),))
            else:
                self.slots.append(tuple(_Channel(kind, p, sr, ch) for ch in (0, 1)))
        if keyed and not has_compressor:
            self.key_slot = len(self.slots)
            self.slots.append((_Dynamics("compressor", DEFAULT_DUCK, sr, DEFAULT_DUCK_CAP_DB),))

    def process_block(self, left, right, key=None):
        """Process one block. key holds the sidechain source's peaks, or None for silence."""
        if not self.slots:
            return left, right
        # Work on Python floats for identical arithmetic with ndarray and list inputs.
        xl = left if isinstance(left, list) else list(map(float, left))
        xr = right if isinstance(right, list) else list(map(float, right))
        for i, slot in enumerate(self.slots):
            if i == self.key_slot:
                slot[0].process(xl, xr, repeat(0.0) if key is None else map(float, key))
            elif len(slot) == 1:
                slot[0].process(xl, xr)
            else:
                slot[0].process(xl)
                slot[1].process(xr)
        for dest, data in ((left, xl), (right, xr)):
            if dest is not data:
                dest[:] = array(dest.typecode, data) if isinstance(dest, array) else data
        return left, right

    def snapshot_state(self):
        return [[processor.snapshot_state() for processor in slot] for slot in self.slots]

    def restore_state(self, state):
        for slot, saved in zip(self.slots, state, strict=True):
            for processor, history in zip(slot, saved, strict=True):
                processor.restore_state(history)
