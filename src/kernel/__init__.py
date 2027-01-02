"""Studio DSP kernel: rocko_dsp.c compiled on demand, and the same processors in Python.

create() turns validated effect settings into a Processor. Its plan (coefficients) and its state
are flat arrays of doubles, and rocko_dsp.c and the Python versions below share their layout.
A render can therefore stop on one backend and resume on the other.

The library is built with gcc into data/cache/kernel, never on C:. Without gcc everything runs on
NumPy and SciPy, and without those on the standard library. All three agree to within rounding.
On every backend the output is independent of how the caller divides the audio into blocks.
"""
from __future__ import annotations

from array import array
from contextlib import contextmanager
import ctypes
from functools import lru_cache
import hashlib
from itertools import accumulate, chain, repeat
import math
import operator
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import threading
import uuid

try:
    import numpy as _np  # type: ignore
except ImportError:  # pragma: no cover
    _np = None
try:
    from scipy.signal import lfilter as _lfilter  # type: ignore
except ImportError:  # pragma: no cover
    _lfilter = None

SOURCE = Path(__file__).resolve().with_name("rocko_dsp.c")
APP_DIR = SOURCE.parents[2]
ABI_VERSION = 1
# Contraction would let results depend on the CPU, so it stays off.
FLAGS = ("-std=c99", "-O3", "-ffp-contract=off", "-shared", "-fPIC")
STEREO = ("biquad", "eq_pro", "multiband_comp", "transient_shaper", "deesser", "ms_imager", "mod_fx",
          "delay_pro", "fdn_reverb", "convolution", "saturator_os", "amp_cab", "bitcrusher_pro",
          "true_peak_limiter")


class KernelError(RuntimeError):
    """The C library cannot be built or loaded here."""


# ---------------------------------------------------------------- C library

_library = None
_problem = None
_disabled = False
_lock = threading.Lock()


def compile_library(app_dir: Path) -> Path:
    """Build rocko_dsp.c into app_dir/data/cache/kernel, or return the build that is already there."""
    import backends

    app_dir = Path(app_dir)
    folder = app_dir / "data" / "cache" / "kernel"
    source = SOURCE.read_bytes()
    target = repr((FLAGS, sys.platform, platform.machine(), struct.calcsize("P")))
    digest = hashlib.sha256(source + target.encode()).hexdigest()
    path = folder / f"librocko_dsp_{digest[:12]}{'.dll' if os.name == 'nt' else '.so'}"
    try:
        backends.assert_off_c_drive(folder, "DSP kernel")
        backends._assert_no_symlinks(app_dir, path, "DSP kernel")
        if path.is_file():
            return path
        gcc = shutil.which("gcc")
        if not gcc:
            raise KernelError("gcc is not installed")
        env, _ = backends.runtime_tmp_env(app_dir)
        folder.mkdir(parents=True, exist_ok=True)
        staged = folder / f"{uuid.uuid4().hex}.tmp"
        try:
            built = subprocess.run([gcc, *FLAGS, str(SOURCE), "-o", str(staged), "-lm"], cwd=folder, env=env,
                                   stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                                   timeout=120, check=False)
            if built.returncode or not staged.is_file():
                raise KernelError(f"gcc failed: {(built.stderr or built.stdout).strip()[:400]}")
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)
    except (backends.BackendError, OSError, subprocess.SubprocessError) as exc:
        raise KernelError(str(exc)) from exc
    return path


def open_library(path: Path) -> ctypes.CDLL:
    """Load a build and declare its functions."""
    address, count, number = ctypes.c_void_p, ctypes.c_int64, ctypes.c_double
    try:
        lib = ctypes.CDLL(str(path))
        if lib.rocko_abi_version() != ABI_VERSION:
            raise KernelError("The DSP kernel has another ABI version")
        signatures = {f"rocko_{name}_process": [address, address, count, address, address] for name in STEREO}
        signatures.update(
            rocko_comp_pro_process=[address, address, count, address, address, address, address],
            rocko_biquad_design=[ctypes.c_int32, number, number, number, number, address],
            rocko_biquad_mono=[address, count, address, address],
            rocko_convolution_prepare=[address, address, count, address, address],
            rocko_mix=[address, address, count, number],
            rocko_dynamics=[address, address, count, address, number, address, address],
            rocko_delay=[address, count, count, address, count, number, address, address],
            rocko_chorus=[address, count, count, address, count, number, number, number, number],
            rocko_comb=[address, address, count, count, address, count, number, number],
            rocko_allpass=[address, count, count, address, count],
            rocko_saturate=[address, count, number, number],
            rocko_crush=[address, count, count, number, count, number],
        )
        for name, arguments in signatures.items():
            function = getattr(lib, name)
            function.argtypes, function.restype = arguments, None
        for name in ("rocko_dynamics", "rocko_comb", "rocko_crush"):
            getattr(lib, name).restype = number
    except (OSError, AttributeError) as exc:
        raise KernelError(str(exc)) from exc
    return lib


def load(app_dir: Path | None = None):
    """Return the C library, or None when Python has to do the work.

    The process tries once. The build belongs to this source, so it is cached in the app that
    ships it, and in app_dir only if that one is not writable or is on C:.
    """
    global _library, _problem
    if _disabled:
        return None
    if _library is None and _problem is None:
        with _lock:
            if _library is None and _problem is None:
                problem = None
                for root in dict.fromkeys((APP_DIR, *([Path(app_dir).resolve()] if app_dir else []))):
                    try:
                        _library = open_library(compile_library(root))
                        break
                    except KernelError as exc:
                        problem = problem or str(exc)
                else:
                    _problem = problem
    return _library


@contextmanager
def python_only():
    """Run without the C library, to compare the two."""
    global _disabled
    before, _disabled = _disabled, True
    try:
        yield
    finally:
        _disabled = before


def status() -> dict:
    """Name the backend that processes audio, and say why the C library is not in use."""
    if load() is not None:
        return {"backend": "c", "problem": None}
    return {"backend": "python" if _np is None else "numpy" if _lfilter is None else "numpy+scipy",
            "problem": _problem}


# ------------------------------------------------------------------ vectors

class Vec(list):
    """The part of a NumPy vector that the processors below need, for hosts without NumPy."""

    __slots__ = ()

    def _with(self, other, op):
        return Vec(map(op, self, other if isinstance(other, list) else repeat(other)))

    def __add__(self, other):
        return self._with(other, operator.add)

    __radd__ = __iadd__ = __add__

    def __mul__(self, other):
        return self._with(other, operator.mul)

    __rmul__ = __imul__ = __mul__

    def __sub__(self, other):
        return self._with(other, operator.sub)

    def __truediv__(self, other):
        return self._with(other, operator.truediv)

    def __mod__(self, other):
        return self._with(other, operator.mod)

    def __rsub__(self, other):
        return Vec([other - x for x in self])

    def __rtruediv__(self, other):
        return Vec([other / x for x in self])

    def __rpow__(self, other):
        return Vec([other ** x for x in self])

    def __lt__(self, other):
        return self._with(other, operator.lt)

    def __gt__(self, other):
        return self._with(other, operator.gt)

    def __neg__(self):
        return Vec(map(operator.neg, self))

    def __abs__(self):
        return Vec(map(abs, self))

    def __getitem__(self, index):
        found = list.__getitem__(self, index)
        return Vec(found) if isinstance(index, slice) else found

    def tolist(self):
        return list(self)


def buffer(samples):
    """Return samples in the form that the active backend works on. It may be the same object."""
    if load() is not None:
        if isinstance(samples, array) and samples.typecode == "d":
            return samples
        if _np is not None and isinstance(samples, _np.ndarray):
            if samples.dtype == _np.float64 and samples.flags.c_contiguous and samples.flags.writeable:
                return samples
            samples = samples.tolist()
        return array("d", samples)
    return _vector(samples)


def store(target, samples) -> None:
    """Copy a result back into the caller's list, array or ndarray."""
    if target is samples:
        return
    if isinstance(target, array):
        samples = array(target.typecode, samples)
    elif isinstance(target, list) and not isinstance(samples, list):
        samples = samples.tolist()
    target[:] = samples


def _call(name, *arguments):
    """Call the C library. Arrays go in as addresses, and stay alive because `arguments` holds them."""
    return getattr(_library, name)(*[
        x.buffer_info()[0] if isinstance(x, array) else x.ctypes.data if hasattr(x, "ctypes") else x
        for x in arguments])


def _vector(x):
    if _np is not None:
        return _np.array(x, dtype=_np.float64)
    return x if isinstance(x, Vec) else Vec(x)


def _zeros(n):
    return _np.zeros(n) if _np is not None else Vec([0.0] * n)


def _frames(start, n):
    if _np is not None:
        return _np.arange(start, start + n, dtype=_np.float64)
    return Vec(map(float, range(start, start + n)))


def _map(name, x):
    return getattr(_np, name)(x) if _np is not None else Vec(map(getattr(math, name), x))


def _maximum(a, b):
    if _np is not None:
        return _np.maximum(a, b)
    return Vec(map(max, a, b if isinstance(b, list) else repeat(b)))


def _clip(x, low, high):
    return -_maximum(-_maximum(x, low), -high)


def _peak(x):
    return float(abs(x).max()) if _np is not None else max(map(abs, x))


def _where(mask, a, b):
    if _np is not None:
        return _np.where(mask, a, b)
    a, b = (x if isinstance(x, list) else repeat(x) for x in (a, b))
    return Vec([x if m else y for m, x, y in zip(mask, a, b)])


def _join(*parts):
    return _np.concatenate(parts) if _np is not None else Vec(chain(*parts))


def _flush(x):
    """Keep decaying feedback loops out of the slow denormal range."""
    return _where(abs(x) < 1e-30, 0.0, x)


def _frac(x):
    return x - _map("floor", x)


def _db(x):
    return _maximum(20.0 * _map("log10", _maximum(x, 1e-9)), -180.0)


def _from_db(x):
    return 10.0 ** (x / 20.0)


def _put(s, at, x):
    s[at:at + len(x)] = x if _np is not None else array("d", x)


def _read(s, base, size, at, n):
    """Copy n <= size values of the ring s[base:base + size], starting at position at."""
    at %= size
    first = s[base + at:base + min(size, at + n)]
    if len(first) == n:
        return first.copy() if _np is not None else Vec(first)
    return _join(first, s[base:base + n - len(first)])


def _write(s, base, size, at, x):
    at %= size
    fits = min(len(x), size - at)
    _put(s, base + at, x[:fits])
    if fits < len(x):
        _put(s, base, x[fits:])


def _take(s, base, size, index):
    """Read a ring at any whole positions."""
    if _np is not None:
        return s[base + index.astype(_np.int64) % size]
    return Vec([s[base + int(i) % size] for i in index])


def _delayed(x, s, base, size, at, ring=True):
    """Delay x by size frames. The ring starts at position at, a plain tail always at 0."""
    if not size:
        return x
    joined = _join(_read(s, base, size, at if ring else 0, size), x)
    _write(s, base, size, at + len(x) if ring else 0, joined[len(x):])
    return joined[:len(x)]


# -------------------------------------------------------- recursive filters

def _biquad(x, c, s, at):
    """Transposed direct form II with its two state values at s[at]."""
    if _np is not None and _lfilter is not None:
        y, s[at:at + 2] = _lfilter(c[:3], (1.0, c[3], c[4]), x, zi=s[at:at + 2])
        return y
    z = s[at:at + 2].tolist()
    y = _vector(_biquad_scalar(x.tolist(), c, z))
    s[at], s[at + 1] = z
    return y


def _biquad_scalar(x, c, z):
    b0, b1, b2, a1, a2 = c
    z1, z2 = z
    out = []
    for v in x:
        y = b0 * v + z1
        z1, z2 = b1 * v - a1 * y + z2, b2 * v - a2 * y
        out.append(y)
    z[:] = z1, z2
    return out


def _twice(x, c, s, at):
    return _biquad(_biquad(x, c, s, at), c, s, at + 2)


def _leaky(x, pole, s, at):
    """y[n] = x[n] + pole * y[n - 1], with the last output kept in s[at]."""
    if _np is not None and _lfilter is not None:
        y = _lfilter((1.0,), (1.0, -pole), x, zi=(pole * s[at],))[0]
    else:
        y = _vector(list(accumulate(x.tolist(), lambda last, v: v + pole * last, initial=float(s[at])))[1:])
    s[at] = y[-1]
    return y


def _onepole(x, pole, s, at):
    return _leaky((1.0 - pole) * x, pole, s, at)


def _follow(x, attack, release, s, at):
    """Envelope follower with separate poles for rising and falling levels."""
    level = float(s[at])
    out = []
    for v in x.tolist():
        level = v + (attack if v > level else release) * (level - v)
        out.append(level)
    s[at] = level
    return _vector(out)


# -------------------------------------------------- processors, as in rocko_dsp.c

LOWPASS, HIGHPASS, BANDPASS, PEAK, LOWSHELF, HIGHSHELF, NOTCH, ALLPASS = range(8)
FILTERS = {"lowpass": LOWPASS, "highpass": HIGHPASS, "bandpass": BANDPASS, "peak": PEAK,
           "lowshelf": LOWSHELF, "highshelf": HIGHSHELF, "notch": NOTCH, "allpass": ALLPASS}
BUTTERWORTH = math.sqrt(0.5)


def _design(kind, c, s, q, gain):
    """Audio EQ Cookbook from cos(w0) and sin(w0), normalized to a0 = 1."""
    alpha = s / (2.0 * q)
    a = 10.0 ** (gain / 40.0)
    a0, a1, a2 = 1.0 + alpha, -2.0 * c, 1.0 - alpha
    if kind == LOWPASS:
        b0, b1, b2 = (1.0 - c) / 2.0, 1.0 - c, (1.0 - c) / 2.0
    elif kind == HIGHPASS:
        b0, b1, b2 = (1.0 + c) / 2.0, -(1.0 + c), (1.0 + c) / 2.0
    elif kind == BANDPASS:
        b0, b1, b2 = alpha, 0.0, -alpha
    elif kind == PEAK:
        b0, b1, b2 = 1.0 + alpha * a, -2.0 * c, 1.0 - alpha * a
        a0, a2 = 1.0 + alpha / a, 1.0 - alpha / a
    elif kind in (LOWSHELF, HIGHSHELF):
        sign = 1.0 if kind == LOWSHELF else -1.0
        beta = 2.0 * math.sqrt(a) * alpha
        u, v = a + 1.0, a - 1.0
        b0 = a * (u - sign * v * c + beta)
        b1 = 2.0 * a * (sign * v - u * c)
        b2 = a * (u - sign * v * c - beta)
        a0 = u + sign * v * c + beta
        a1 = -2.0 * (sign * v + u * c)
        a2 = u + sign * v * c - beta
    elif kind == NOTCH:
        b0, b1, b2 = 1.0, -2.0 * c, 1.0
    else:
        b0, b1, b2 = 1.0 - alpha, -2.0 * c, 1.0 + alpha
    return b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0


def design(kind: str, sr: float, hz: float, q: float = BUTTERWORTH, gain_db: float = 0.0) -> tuple:
    """Coefficients b0 b1 b2 a1 a2 of one second-order filter."""
    w = math.tau * min(hz, 0.45 * sr) / sr
    return _design(FILTERS[kind], math.cos(w), math.sin(w), q, gain_db)


def _py_biquad(l, r, p, s):
    return _biquad(l, p, s, 0), _biquad(r, p, s, 2)


def _py_eq_pro(l, r, p, s):
    frame = int(s[0])
    for b in range(int(p[0])):
        q, z, mode = p[4 + 24 * b:28 + 24 * b], 1 + 16 * b, int(p[5 + 24 * b])
        x, y = l, r
        if mode:
            mid, side = 0.5 * (l + r), 0.5 * (l - r)
            x, y = mid if mode == 1 else side, None
        if q[2]:
            x, y = _dynamic_band(x, y, q, p[1], p[2], s, z, frame)
        else:
            x = _biquad(x, q[9:14], s, z)
            if y is not None:
                y = _biquad(y, q[9:14], s, z + 2)
        if not mode:
            l, r = x, y
        elif mode == 1:
            l, r = x + side, x - side
        else:
            l, r = mid + x, mid - x
    s[0] = frame + len(l)
    return l, r


def _dynamic_band(x, y, q, attack, release, s, z, frame):
    """Redesign the filter every 16 frames from the level in its own band."""
    level = abs(_biquad(x, q[14:19], s, z + 4))
    if y is not None:
        level = _maximum(level, abs(_biquad(y, q[14:19], s, z + 6)))
    envelope = [float(s[z + 8]), *_follow(level, attack, release, s, z + 8).tolist()]
    c = s[z + 9:z + 14].tolist()
    channels = [(v.tolist(), at, s[at:at + 2].tolist(), []) for v, at in ((x, z), (y, z + 2)) if v is not None]
    i, n = 0, len(x)
    while i < n:
        phase = (frame + i) % 16
        if phase == 0:
            over = (20.0 * math.log10(envelope[i]) if envelope[i] > 1e-9 else -180.0) - q[4]
            s[z + 14] = reduction = over * q[5] if over > 0.0 else 0.0
            c = _design(int(q[0]), q[6], q[7], q[8], q[3] - reduction)
        end = min(n, i + 16 - phase)
        for samples, _, memory, out in channels:
            out += _biquad_scalar(samples[i:end], c, memory)
        i = end
    _put(s, z + 9, c)
    for _, at, memory, _ in channels:
        _put(s, at, memory)
    done = [_vector(out) for *_, out in channels]
    return done[0], done[1] if y is not None else None


def _knee(over, knee, slope):
    """Gain reduction in dB for a level `over` dB above the threshold, with a quadratic knee."""
    reduction = slope * _maximum(over, 0.0)
    if knee:
        bend = over + 0.5 * knee
        reduction = _where(abs(2.0 * over) < knee, slope * bend * bend / (2.0 * knee), reduction)
    return reduction


def _py_comp_pro(l, r, p, s, key=None):
    mode, look, at = int(p[0]), int(p[12]), int(s[9])
    x, y = key or (l, r)
    if p[13]:
        x, y = _biquad(x, p[14:19], s, 0), _biquad(y, p[14:19], s, 2)
    level = _maximum(abs(x), abs(y))
    square = _onepole(0.5 * (x * x + y * y), p[8], s, 4)
    if p[9]:
        level = level + p[9] * (_map("sqrt", 2.0 * square) - level)
    targets = _knee(_db(level) - p[1], p[3], p[2]).tolist()
    attack, release, slow, memory_pole = p[4:8]
    red, held, hold, memory = s[5:9].tolist()
    out = []
    for target in targets:
        if target >= held:
            held, hold = target, look
        elif hold > 0:
            hold -= 1
        else:
            held = target
        pole = attack
        if held <= red:
            pole = release + (slow - release) * memory / (memory + 6.0) if mode == 1 else release
        red = held + pole * (red - held)
        memory = red + memory_pole * (memory - red)
        out.append(red)
    _put(s, 5, [red, held, float(hold), memory])
    red = _vector(out)
    if look:
        l, r = _delayed(l, s, 10, look, at), _delayed(r, s, 10 + look, look, at)
        s[9] = (at + len(l)) % look
    gain = _from_db(-red)
    done = []
    for x in (l, r):
        u = x * gain
        if mode == 2:
            u = u + 0.35 * red / (red + 6.0) * (_map("tanh", 1.5 * u) / 1.5 - u)
        done.append(x + p[11] * (u * p[10] - x))
    return tuple(done)


def _py_multiband_comp(l, r, p, s):
    c = [p[4 + 5 * k:9 + 5 * k] for k in range(8)]
    split = []
    for z, x in ((0, l), (28, r)):
        low = _biquad(_twice(x, c[0], s, z), c[6], s, z + 8)
        high = _biquad(_twice(x, c[1], s, z + 4), c[7], s, z + 10)
        split.append([_twice(low, c[2], s, z + 12), _twice(low, c[3], s, z + 16),
                      _twice(high, c[4], s, z + 20), _twice(high, c[5], s, z + 24)])
    out = [0.0, 0.0]
    for b, bands in enumerate(zip(*split)):
        threshold, slope, makeup = p[44 + 4 * b:47 + 4 * b]
        target = _knee(_db(_maximum(abs(bands[0]), abs(bands[1]))) - threshold, p[2], slope)
        gain = 1.0 + p[3] * (_from_db(-_follow(target, p[0], p[1], s, 56 + b)) * makeup - 1.0)
        out = [total + band * gain for total, band in zip(out, bands)]
    return tuple(out)


def _py_transient_shaper(l, r, p, s):
    fast = _follow(_maximum(abs(l), abs(r)), p[0], p[1], s, 0)
    slow = _follow(fast, p[2], p[1], s, 1)
    tail = _follow(fast, 0.0, p[3], s, 2)
    target = 0.0
    for above, below, amount in ((fast, slow, p[5]), (tail, fast, p[6])):
        lead = 20.0 * _map("log10", (above + 1e-6) / (below + 1e-6)) / 9.0
        target = target + amount * _clip(lead, 0.0, 1.0)
    gain = 1.0 + p[7] * (_from_db(_onepole(target, p[4], s, 3)) - 1.0)
    return l * gain, r * gain


def _py_deesser(l, r, p, s):
    low, high = zip(*((_twice(x, p[5:10], s, z), _twice(x, p[10:15], s, z + 4)) for x, z in ((l, 0), (r, 8))))
    level = _follow(_maximum(abs(high[0]), abs(high[1])), p[3], p[4], s, 16)
    red = _clip((_db(level) - p[0]) * p[1], 0.0, p[2])
    s[17] = red[-1]
    gain = _from_db(-red)
    return low[0] + high[0] * gain, low[1] + high[1] * gain


def _py_ms_imager(l, r, p, s):
    mid, side = 0.5 * (l + r), 0.5 * (l - r) * p[0]
    if p[1]:
        side, mid = _twice(side, p[4:9], s, 0), _biquad(mid, p[9:14], s, 4)
    return (mid + side) * p[2], (mid - side) * p[3]


def _hermite(s, base, size, frames, delay):
    at = frames - delay
    i = _map("floor", at)
    t = at - i
    a, b, c, d = (_take(s, base, size, i + k) for k in (-1, 0, 1, 2))
    c1, c2, c3 = 0.5 * (c - a), a - 2.5 * b + 2.0 * c - 0.5 * d, 0.5 * (d - a) + 1.5 * (b - c)
    return ((c3 * t + c2) * t + c1) * t + b


def _linear(s, base, size, frames, delay):
    at = frames - delay
    i = _map("floor", at)
    t = at - i
    return _take(s, base, size, i) * (1.0 - t) + _take(s, base, size, i + 1) * t


def _py_mod_fx(l, r, p, s):
    mode, n, frame, size = int(p[0]), len(l), int(s[0]), int(p[9])
    frames = _frames(frame, n)
    out = []
    for ch, x in enumerate((l, r)):
        if mode == 3:
            angle = (p[2] * _map("sin", math.tau * (_frac(frames * p[1]) + (p[5] - 0.25 if ch else 0.0))) + 1.0)
            angle = angle * math.pi / 4.0
            y = x * 1.4142135623730951 * _map("sin" if ch else "cos", angle)
        else:
            lfo = _map("sin", math.tau * (_frac(frames * p[1]) + (p[5] if ch else 0.0)))
            y = (_phaser(x, lfo, p, s, ch) if mode == 2 else
                 _swept_delay(x, p[7] + p[8] * lfo, frames, p[3], s, 27 + size * ch, size, p[7] - abs(p[8])))
        out.append(x + p[6] * (y - x))
    s[0] = frame + n
    return tuple(out)


def _phaser(x, lfo, p, s, ch):
    t = _map("tan", math.pi * p[10] * _map("exp", p[11] * p[2] * (0.5 + 0.5 * lfo)))
    at, stages = 3 + 12 * ch, int(p[4])
    last, feedback = float(s[1 + ch]), p[3]
    z = s[at:at + stages].tolist()
    out = []
    for v, a in zip(x.tolist(), ((t - 1.0) / (t + 1.0)).tolist()):
        y = v + feedback * last
        for k in range(stages):
            v = a * y + z[k]
            z[k] = y - a * v
            y = v
        last = y
        out.append(y)
    s[1 + ch] = last
    _put(s, at, z)
    return _vector(out)


def _swept_delay(x, delay, frames, feedback, s, base, size, shortest):
    block = max(1, math.floor(shortest) - 2)
    out = []
    for i in range(0, len(x), block):
        y = _hermite(s, base, size, frames[i:i + block], delay[i:i + block])
        _write(s, base, size, int(frames[i]), _flush(x[i:i + block] + feedback * y))
        out.append(y)
    return _join(*out)


def _py_delay_pro(l, r, p, s):
    mode, n, frame, size = int(p[0]), len(l), int(s[0]), int(p[24])
    feedback, drive, wet = p[3], p[4], p[13]
    swept = p[5] or p[6]
    block = math.floor(min(p[1], p[2])) - 1 if swept else int(min(p[1], p[2]))
    taps = [], []
    for i in range(0, n, block):
        x = l[i:i + block], r[i:i + block]
        tap = []
        for ch, delay in enumerate(p[1:3]):
            base = 10 + size * ch
            if swept:
                frames = _frames(frame + i, len(x[0]))
                for depth, speed in ((p[5], p[7]), (p[6], p[8])):
                    delay = delay + depth * (1.0 + _map("sin", math.tau * (_frac(frames * speed) + 0.25 * ch)))
                y = _linear(s, base, size, frames, delay)
            else:
                y = _read(s, base, size, frame + i - int(delay), len(x[0]))
            y = _biquad(_biquad(y, p[14:19], s, 1 + 2 * ch), p[19:24], s, 5 + 2 * ch)
            tap.append(_map("tanh", drive * y) / drive if drive else y)
            taps[ch].append(tap[ch])
        inputs = [x[0] + feedback * tap[0], x[1] + feedback * tap[1]]
        if mode == 1:
            inputs = [0.5 * (x[0] + x[1]) + feedback * tap[1], feedback * tap[0]]
        for ch in (0, 1):
            _write(s, 10 + size * ch, size, frame + i, _flush(inputs[ch]))
    level = _clip(_maximum(abs(l), abs(r)) / p[12], 0.0, 1.0)
    gain = wet * (1.0 - p[9] * _follow(level, p[10], p[11], s, 9))
    s[0] = frame + n
    return (1.0 - wet) * l + gain * _join(*taps[0]), (1.0 - wet) * r + gain * _join(*taps[1])


def _hadamard(v):
    h = 1
    while h < 8:
        for i in range(0, 8, 2 * h):
            for j in range(i, i + h):
                v[j], v[j + h] = v[j] + v[j + h], v[j] - v[j + h]
        h *= 2
    return [0.35355339059327373 * x for x in v]


def _diffuse(x, s, base, size, frame, g):
    out = []
    for i in range(0, len(x), size):
        part = x[i:i + size]
        old = _read(s, base, size, frame + i, len(part))
        w = part - g * old
        _write(s, base, size, frame + i, _flush(w))
        out.append(old + g * w)
    return _join(*out)


def _py_fdn_reverb(l, r, p, s):
    n, frame, pre, wet, g = len(l), int(s[0]), int(p[1]), p[0], p[9]
    length, gains, speed, phase = (p[at:at + 8] for at in (15, 23, 31, 39))
    sizes, diffusers, pitch_size = [int(v) for v in p[47:55]], [int(v) for v in p[55:63]], int(p[63])
    window, nearest, swing, shimmer = int(p[7]), int(p[8]), p[5], p[6]
    starts = list(accumulate([pre, pre, *diffusers, *sizes, pitch_size], initial=13))
    ap, line, pitch = starts[2:10], starts[10:18], starts[18:20]
    inputs = []
    for ch, x in enumerate((l, r)):
        x = _biquad(_delayed(x, s, starts[ch], pre, frame), p[10:15], s, 1 + 2 * ch)
        for k in range(4 * ch, 4 * ch + 4):
            x = _diffuse(x, s, ap[k], diffusers[k], frame, g)
        inputs.append(x * p[2])
    block = math.floor(min(length) - swing) - 1 if swing else int(min(length))
    if shimmer:
        block = min(block, nearest)
    wets = [], []
    for i in range(0, n, block):
        x = [v[i:i + block] for v in inputs]
        m, now = len(x[0]), frame + i
        frames = _frames(now, m)
        damp = []
        for k in range(8):
            if swing:
                y = _linear(s, line[k], sizes[k], frames,
                            length[k] + swing * _map("sin", math.tau * (_frac(frames * speed[k]) + phase[k])))
            else:
                y = _read(s, line[k], sizes[k], now - int(length[k]), m)
            damp.append(_onepole(y, p[4], s, 5 + k))
        for ch in (0, 1):
            wets[ch].append(damp[ch] - damp[ch + 2] + damp[ch + 4] - damp[ch + 6])
        v = _hadamard([y * gain for y, gain in zip(damp, gains)])
        if shimmer:
            for ch in (0, 1):
                y = 0.0
                for head in (0, 1):
                    step = (frames + head * (window // 2)) % window
                    w = _map("sin", math.pi * step / window)
                    y = y + w * w * _take(s, pitch[ch], pitch_size, frames - nearest - window + step)
                _write(s, pitch[ch], pitch_size, now, _flush(v[ch]))
                v[ch] = v[ch] + shimmer * (y - v[ch])
        for k in range(8):
            _write(s, line[k], sizes[k], now, _flush(v[k] - x[k & 1] if k & 4 else v[k] + x[k & 1]))
    s[0] = frame + n
    return tuple((1.0 - wet) * x + wet * p[3] * _join(*out) for x, out in zip((l, r), wets))


CONV_BLOCK = 512
_BINS = CONV_BLOCK + 1


@lru_cache(maxsize=16)
def _twiddles(n):
    return tuple(complex(math.cos(math.tau * k / n), -math.sin(math.tau * k / n)) for k in range(n // 2))


def _fft(z):
    n = len(z)
    if n == 1:
        return z
    even = _fft(z[::2])
    odd = list(map(operator.mul, _twiddles(n), _fft(z[1::2])))
    return [*map(operator.add, even, odd), *map(operator.sub, even, odd)]


def _spectrum(x):
    """Bins 0..CONV_BLOCK of 2 * CONV_BLOCK real samples, as interleaved doubles."""
    if _np is not None:
        return _np.fft.rfft(x).view(_np.float64)
    return [part for z in _fft(list(map(complex, x)))[:_BINS] for part in (z.real, z.imag)]


def _multiply_spectra(p, s, parts, newest):
    """Sum the partition products of both channels and return the last half of each inverse transform."""
    response, spectra = 2 + 2 * CONV_BLOCK, 2 + 6 * CONV_BLOCK
    if _np is not None:
        shape = parts, 2, _BINS
        h = _np.frombuffer(p)[response:].view(_np.complex128).reshape(shape)
        v = s[spectra:].view(_np.complex128).reshape(shape)
        total = (_np.einsum("kcb,kcb->cb", h[:newest + 1], v[newest::-1])
                 + _np.einsum("kcb,kcb->cb", h[newest + 1:], v[:newest:-1]))
        return _np.fft.irfft(total, axis=1)[:, CONV_BLOCK:]
    out = []
    for ch in (0, 1):
        total = [0j] * _BINS
        for k in range(parts):
            a = response + 2 * _BINS * (2 * k + ch)
            b = spectra + 2 * _BINS * (2 * ((newest - k) % parts) + ch)
            h, v = (map(complex, x[i:i + 2 * _BINS:2], x[i + 1:i + 2 * _BINS:2]) for x, i in ((p, a), (s, b)))
            total = list(map(operator.add, total, map(operator.mul, h, v)))
        # The transform of the conjugate gives the conjugate of the inverse, whose output is real.
        whole = [z.conjugate() for z in total] + total[-2:0:-1]
        out.append([z.real / (2 * CONV_BLOCK) for z in _fft(whole)[CONV_BLOCK:]])
    return out


def _py_convolution(l, r, p, s):
    size, parts, wet = CONV_BLOCK, int(p[0]), p[1]
    fill, newest, done = int(s[0]), int(s[1]), 0
    history, output = (2, 2 + 2 * size), (2 + 4 * size, 2 + 5 * size)
    out = [], []
    while done < len(l):
        m = min(len(l) - done, size - fill)
        for ch, x in enumerate((l, r)):
            dry, late = (_read(s, at + fill, m, 0, m) for at in (history[ch], output[ch]))
            out[ch].append((1.0 - wet) * dry + wet * late)
            _put(s, history[ch] + size + fill, x[done:done + m])
        fill += m
        done += m
        if fill < size:
            break
        fill, newest = 0, (newest + 1) % parts
        for ch in (0, 1):
            _put(s, 2 + 6 * size + 2 * _BINS * (2 * newest + ch),
                 _spectrum(s[history[ch]:history[ch] + 2 * size]))
        for ch, y in enumerate(_multiply_spectra(p, s, parts, newest)):
            _put(s, output[ch], y)
            _put(s, history[ch], _read(s, history[ch] + size, size, 0, size))
    s[0], s[1] = fill, newest
    return _join(*out[0]), _join(*out[1])


_H1, _H2 = 16, 6
_OS_STATE, _OS_DELAY = 6 * _H1 + 6 * _H2, 2 * _H1 + _H2


def _up2x(x, t, s, at):
    h, n = len(t), len(x)
    b = _join(s[at:at + 2 * h], x)
    total = t[0] * (b[h:h + n] + b[h + 1:h + 1 + n])
    for j in range(1, h):
        total += t[j] * (b[h - j:h - j + n] + b[h + j + 1:h + j + 1 + n])
    _put(s, at, b[n:])
    if _np is None:
        return Vec(chain.from_iterable(zip(b[h:h + n], 2.0 * total)))
    y = _np.empty(2 * n)
    y[::2], y[1::2] = b[h:h + n], 2.0 * total
    return y


def _down2x(x, t, s, at):
    h, n = len(t), len(x) // 2
    b = _join(s[at:at + 4 * h], x)
    odd = b[1::2]
    total = t[0] * (odd[h - 1:h - 1 + n] + odd[h:h + n])
    for j in range(1, h):
        total += t[j] * (odd[h - j - 1:h - j - 1 + n] + odd[h + j:h + j + n])
    _put(s, at, b[2 * n:])
    return 0.5 * b[::2][h:h + n] + total


def _oversampled(x, factor, t, s, at, shaper):
    """Run shaper at factor times the sample rate."""
    if factor == 1:
        return shaper(x)
    t1, t2 = t[:_H1], t[_H1:]
    up2 = at + 2 * _H1
    down2 = up2 + 2 * _H2
    down1 = down2 + 4 * _H2
    x = _up2x(x, t1, s, at)
    x = _down2x(shaper(_up2x(x, t2, s, up2)), t2, s, down2) if factor == 4 else shaper(x)
    return _down2x(x, t1, s, down1)


def _shape(kind, u):
    if kind == 0:
        return _map("tanh", u)
    if kind == 1:
        positive = u > 0.0
        curve = _map("exp", _where(positive, -u, u / 0.8))
        return _where(positive, 1.0 - curve, 0.8 * (curve - 1.0))
    if kind == 2:
        return u / _where(u > 0.0, 1.0 + u, 1.0 - 1.6 * u)
    return _map("sin", _clip(2.0 * u, -1.0, 1.0) * math.pi / 2.0)


def _py_saturator_os(l, r, p, s):
    kind, latency = int(p[0]), int(p[8])
    out = []
    for z, dry in ((0, l), (_OS_STATE + _OS_DELAY + 4, r)):
        x = _oversampled(dry, int(p[6]), p[14:36], s, z,
                         lambda v: (_shape(kind, p[1] * v + p[2]) - p[3]) * p[4])
        dc = z + _OS_STATE + _OS_DELAY
        y = _leaky(x - _join(s[dc:dc + 1], x[:-1]), p[7], s, dc + 1)
        s[dc] = x[-1]
        y = _biquad(y, p[9:14], s, dc + 2)
        dry = _delayed(dry, s, z + _OS_STATE, latency, 0, ring=False)
        out.append(dry + p[5] * (y - dry))
    return tuple(out)


def _py_amp_cab(l, r, p, s):
    out = []
    for z, dry in ((0, l), (_OS_STATE + _OS_DELAY + 40, r)):
        stage = z + _OS_STATE + _OS_DELAY

        def preamp(x):
            for k in range(int(p[0])):
                q = p[32 + 16 * k:48 + 16 * k]
                y = _biquad(_biquad(x, q[3:8], s, stage + 4 * k), q[8:13], s, stage + 4 * k + 2)
                x = _shape(1, q[0] * y + q[1]) - q[2]
            return x

        x = _oversampled(dry, int(p[4]), p[8:30], s, z, preamp)
        for k in range(int(p[1])):
            x = _biquad(x, p[96 + 5 * k:101 + 5 * k], s, stage + 16 + 2 * k)
        x = x * p[2]
        dry = _delayed(dry, s, z + _OS_STATE, int(p[5]), 0, ring=False)
        out.append(dry + p[3] * (x - dry))
    return tuple(out)


def _noise01(k):
    h = (k * 2654435769) & 0xFFFFFFFF
    h ^= h >> 16
    h = (h * 2246822519) & 0xFFFFFFFF
    h ^= h >> 13
    return h / 4294967296.0


def _py_bitcrusher_pro(l, r, p, s):
    levels, hold, jitter, wet = p
    frame = int(s[0])
    cell, held_l, held_r = s[1:4].tolist()
    out = [], []
    for i, (x, y) in enumerate(zip(l.tolist(), r.tolist()), frame):
        now = math.floor(i / hold)
        if now > cell and i >= hold * (now + jitter * _noise01(now)):
            cell = now
            held_l = math.floor(x * levels + 0.5) / levels
            held_r = math.floor(y * levels + 0.5) / levels
        out[0].append(x + wet * (held_l - x))
        out[1].append(y + wet * (held_r - y))
    _put(s, 0, [float(frame + len(l)), float(cell), held_l, held_r])
    return _vector(out[0]), _vector(out[1])


_TP_TAPS = 32
_GRID = 68719476736.0  # 2**36, which makes the running sums of the limiter exact


def _fir(b, taps, n):
    """Correlate in the same order as the C kernel: four interleaved partial sums."""
    lanes = []
    for lane in range(4):
        total = taps[lane] * b[lane:lane + n]
        for k in range(lane + 4, len(taps), 4):
            total += taps[k] * b[k:k + n]
        lanes.append(total)
    return (lanes[0] + lanes[1]) + (lanes[2] + lanes[3])


def _py_true_peak_limiter(l, r, p, s):
    parts = [_limit_block(l[i:i + 4096], r[i:i + 4096], p, s) for i in range(0, len(l), 4096)]
    return tuple(_join(*channel) for channel in zip(*parts))


def _limit_block(l, r, p, s):
    n, count, ceiling = len(l), int(s[0]), p[0]
    ramp, span, latency, factor = (int(v) for v in (p[1], p[2], p[4], p[5]))
    box1 = 8 + 2 * (_TP_TAPS - 1)
    box2, queue = box1 + ramp, box1 + 2 * ramp
    line = queue + 2 * span
    peak = None
    for ch, x in enumerate((l, r)):
        at = 8 + (_TP_TAPS - 1) * ch
        b = _join(s[at:at + _TP_TAPS - 1], x)
        _put(s, at, b[n:])
        if _peak(b) * _tp_max_rise() <= ceiling:
            continue
        level = abs(b[_TP_TAPS // 2 - 1:_TP_TAPS // 2 - 1 + n])
        for k in {4: (0, 1, 2), 2: (1,), 1: ()}[factor]:
            level = _maximum(level, abs(_fir(b, p[8 + 32 * k:40 + 32 * k], n)))
            level = _maximum(level, abs(_fir(b[8:], p[104 + 16 * k:120 + 16 * k], n)))
        peak = level if peak is None else _maximum(peak, level)
    l, r = _delayed(l, s, line, latency, count), _delayed(r, s, line + latency, latency, count)
    s[0] = count + n
    head, length = int(s[4]), int(s[5])
    if peak is None and not (s[1] or s[2] or s[3] or (length and s[queue + head])):
        # Nothing is near the ceiling and every window holds only zeros.
        s[4], s[5], s[6] = 0.0, 1.0, 0.0
        s[queue], s[queue + span] = 0.0, count + n - 1
        return l, r
    needs = [0.0] * n if peak is None else (1.0 - ceiling / _maximum(peak, ceiling)).tolist()
    order = [(head + k) % span for k in range(length)]
    window = [(float(s[queue + span + k]), float(s[queue + k])) for k in order]
    release, pole, first, held = float(s[1]), p[3], 0, []
    for i, need in enumerate(needs, count):
        if first < len(window) and window[first][0] <= i - span:
            first += 1
        while len(window) > first and window[-1][1] <= need:
            window.pop()
        window.append((i, need))
        release = max(window[first][1], release * pole)
        if release < 1e-6:
            release = 0.0
        held.append(release)
    window = window[first:]
    s[1], s[4], s[5] = release, 0.0, len(window)
    _put(s, queue, [need for _, need in window])
    _put(s, queue + span, [float(i) for i, _ in window])
    v = _map("ceil", _vector(held) * _GRID) / _GRID
    for at, box in ((2, box1), (3, box2)):
        change = v - _delayed(v, s, box, ramp, count)
        total = (float(s[at]) + _np.cumsum(change) if _np is not None
                 else Vec(list(accumulate(change, initial=s[at]))[1:]))
        s[at] = total[-1]
        v = total / ramp
        if at == 2:
            v = _map("ceil", v * _GRID) / _GRID
    s[6] = v[-1]
    return l * (1.0 - v), r * (1.0 - v)


_PYTHON = {"biquad": _py_biquad, "eq_pro": _py_eq_pro, "comp_pro": _py_comp_pro,
           "multiband_comp": _py_multiband_comp, "transient_shaper": _py_transient_shaper,
           "deesser": _py_deesser, "ms_imager": _py_ms_imager, "mod_fx": _py_mod_fx,
           "delay_pro": _py_delay_pro, "fdn_reverb": _py_fdn_reverb, "convolution": _py_convolution,
           "saturator_os": _py_saturator_os, "amp_cab": _py_amp_cab, "bitcrusher_pro": _py_bitcrusher_pro,
           "true_peak_limiter": _py_true_peak_limiter}


class Processor:
    """One stereo processor: its name, plan, state and added latency in frames."""

    def __init__(self, name: str, plan, state, latency: int = 0):
        self.name, self.latency = name, latency
        self.plan = array("d", plan)
        self.state = array("d", bytes(8 * state) if type(state) is int else state)

    def run(self, left, right, key=None):
        """Process two vectors from buffer() and return the results. key is an optional pair of them."""
        n = len(left)
        if not n:
            return left, right
        if load() is None:
            s = _np.frombuffer(self.state) if _np is not None else self.state
            extra = (key,) if self.name == "comp_pro" else ()
            return _PYTHON[self.name](left, right, self.plan, s, *extra)
        extra = (key or (None, None)) if self.name == "comp_pro" else ()
        _call(f"rocko_{self.name}_process", left, right, n, self.plan, self.state, *extra)
        return left, right

    def process(self, left, right, key=None) -> None:
        """Process two lists, arrays or ndarrays in place."""
        done = self.run(buffer(left), buffer(right), key and tuple(map(buffer, key)))
        store(left, done[0])
        store(right, done[1])


# ------------------------------------------------------ settings to processors

def _pole(seconds, sr):
    return math.exp(-1.0 / (seconds * sr)) if seconds > 0 else 0.0


def _gain(db):
    return 10.0 ** (db / 20.0)


@lru_cache(maxsize=None)
def _halfband(h):
    """One side of a half-band filter with 2h odd taps and about 80 dB of rejection."""
    def bessel(x):
        total = term = 1.0
        for k in range(1, 40):
            term *= (x / (2 * k)) ** 2
            total += term
        return total

    taps = [(-1) ** j / (math.pi * (2 * j + 1)) * bessel(7.857 * math.sqrt(1 - ((2 * j + 1) / (2 * h)) ** 2))
            for j in range(h)]
    scale = 0.25 / math.fsum(taps)
    return tuple(t * scale for t in taps)


@lru_cache(maxsize=1)
def _tp_kernels():
    """Interpolators at 1/4, 1/2 and 3/4 of a frame. Meters differ, so check a long and a short one."""
    kernels = []
    for half in (16, 8):
        for fraction in (0.25, 0.5, 0.75):
            taps = []
            for k in range(1 - half, half + 1):
                x, u = math.pi * (k - fraction), math.pi * (k - fraction) / half
                taps.append((0.42 + 0.5 * math.cos(u) + 0.08 * math.cos(2 * u)) * math.sin(x) / x)
            total = sum(taps)
            kernels.append([t / total for t in taps])
    return kernels


@lru_cache(maxsize=1)
def _tp_max_rise():
    return max(sum(map(abs, taps)) for taps in _tp_kernels())


def biquad(sr, kind="peak", freq=1000.0, q=BUTTERWORTH, gain=0.0) -> Processor:
    return Processor("biquad", design(kind, sr, freq, q, gain), 4)


def _eq_pro(p, sr, bpm, frame):
    plan, state = [float(len(p["bands"])), _pole(0.005, sr), _pole(0.12, sr), 0.0], [float(frame)]
    detectors = {"lowshelf": "lowpass", "highshelf": "highpass"}
    for band in p["bands"]:
        kind, hz, q, gain = band["type"], band["freq"], band["q"], band["gain"]
        w = math.tau * min(hz, 0.45 * sr) / sr
        static = design(kind, sr, hz, q, gain)
        dynamic = band.get("dyn_thresh") is not None
        plan += [FILTERS[kind], ("stereo", "mid", "side").index(band["mode"]), dynamic, gain,
                 band["dyn_thresh"] if dynamic else 0.0, 1.0 - 1.0 / band.get("dyn_ratio", 1.0),
                 math.cos(w), math.sin(w), q, *static,
                 *design(detectors.get(kind, "bandpass"), sr, hz, q if kind == "peak" else BUTTERWORTH), *[0.0] * 5]
        state += [*[0.0] * 9, *static, 0.0, 0.0]
    return Processor("eq_pro", plan, state)


def _comp_pro(p, sr, bpm, frame):
    look = round(p["lookahead_ms"] * sr / 1000)
    slope = 1.0 - 1.0 / p["ratio"]
    # Automatic makeup restores half of what a full-scale signal loses.
    makeup = p["makeup_db"] - (0.5 * p["threshold"] * slope if p["auto_makeup"] else 0.0)
    plan = [("vca", "opto", "fet").index(p["mode"]), p["threshold"], slope, p["knee"],
            _pole(p["attack"], sr), _pole(p["release"], sr), _pole(8 * p["release"], sr), _pole(0.4, sr),
            _pole(0.01, sr), p["rms_mix"], _gain(makeup), p["mix"], look, p["sc_hpf_hz"] >= 20,
            *design("highpass", sr, max(20.0, p["sc_hpf_hz"]))]
    return Processor("comp_pro", plan, 10 + 2 * look, look)


def _multiband_comp(p, sr, bpm, frame):
    low, mid, high = (p[f"xover_{name}"] for name in ("low", "mid", "high"))
    plan = [_pole(p["attack"], sr), _pole(p["release"], sr), p["knee"], p["mix"]]
    for hz in (mid, low, high):
        plan += [*design("lowpass", sr, hz), *design("highpass", sr, hz)]
    plan += [*design("allpass", sr, high), *design("allpass", sr, low)]
    for band in ("low", "lowmid", "highmid", "high"):
        plan += [p[band + "_threshold"], 1.0 - 1.0 / p[band + "_ratio"], _gain(p[band + "_gain"]), 0.0]
    return Processor("multiband_comp", plan, 60)


def _limiter_tp(p, sr, bpm, frame):
    ramp = max(1, round(p["lookahead_ms"] * sr / 2000))
    latency = 2 * ramp - 2 + _TP_TAPS
    # Holding for half a cycle at 50 Hz keeps the gain from rippling along a bass note.
    span = latency + 1 + round(0.01 * sr)
    # The margin covers PCM rounding and dither.
    plan = [_gain(p["ceiling_dbtp"] - 0.05), ramp, span, _pole(p["release_ms"] / 1000, sr), latency,
            p["oversample"], 0.0, 0.0, *chain(*_tp_kernels())]
    return Processor("true_peak_limiter", plan, 8 + 2 * (_TP_TAPS - 1) + 2 * ramp + 2 * span + 2 * latency, latency)


def _next_prime(n):
    while n < 2 or any(n % k == 0 for k in range(2, math.isqrt(n) + 1)):
        n += 1
    return n


# Milliseconds of the eight delay lines, and the scale of the input diffusers.
_ROOMS = {
    "hall": ((41.3, 47.9, 53.7, 59.3, 67.1, 73.9, 79.7, 89.3), 1.0, 0.62),
    "plate": ((19.1, 22.3, 25.9, 28.7, 31.3, 34.9, 38.5, 42.7), 0.8, 0.7),
    "room": ((11.3, 13.7, 16.1, 18.7, 21.1, 23.3, 26.9, 29.9), 0.6, 0.55),
}
_ROOMS["shimmer"] = _ROOMS["hall"]


def _reverb_pro(p, sr, bpm, frame, impulse=None):
    if p["mode"] == "convolution" and impulse is not None:
        parts = len(impulse) // (4 * _BINS)
        plan = array("d", [parts, p["wet"], *_flat_twiddles()]) + impulse
        return Processor("convolution", plan, 2 + 6 * CONV_BLOCK + len(impulse), CONV_BLOCK)
    lines, scale, diffusion = _ROOMS.get(p["mode"], _ROOMS["hall"])
    lengths = [_next_prime(round(ms * sr / 1000)) for ms in lines]
    diffusers = [_next_prime(round(ms * scale * sr / 1000))
                 for ms in (4.77, 3.60, 12.73, 9.31, 5.03, 3.97, 11.93, 8.87)]
    swing = p["mod_depth"] * 0.0008 * sr
    shimmer = 0.9 * p["shimmer"]
    window, nearest = 2 * round(0.04 * sr), round(0.01 * sr)
    sizes = [math.ceil(n + swing) + 3 for n in lengths]
    pitch = window + nearest + 2 if shimmer else 0
    pre = round(p["predelay_ms"] * sr / 1000)
    gains = [0.001 ** (n / (sr * p["decay"])) for n in lengths]
    # Give the tail about the energy of the dry signal whatever the decay time.
    level = 1.5 * math.sqrt(1.0 - (math.fsum(gains) / 8) ** 2)
    plan = [p["wet"], pre, 0.5, level, math.exp(-math.tau * min(p["damping_hz"], 0.45 * sr) / sr), swing, shimmer,
            window, nearest, diffusion, *design("highpass", sr, p["lowcut_hz"]), *lengths, *gains,
            *(hz / sr for hz in (0.31, 0.37, 0.43, 0.53, 0.61, 0.71, 0.83, 0.97)), *(k * 0.381966 % 1 for k in range(8)),
            *sizes, *diffusers, pitch]
    state = [0.0] * (13 + 2 * pre + sum(diffusers) + sum(sizes) + 2 * pitch)
    state[0] = float(frame)
    return Processor("fdn_reverb", plan, state)


@lru_cache(maxsize=1)
def _flat_twiddles():
    return tuple(part for z in _twiddles(2 * CONV_BLOCK) for part in (z.real, z.imag))


def prepare_impulse(left, right) -> array:
    """Transform a stereo impulse response for reverb_pro's convolution mode."""
    parts = max(1, math.ceil(len(left) / CONV_BLOCK))
    left, right = (array("d", [*x, *repeat(0.0, parts * CONV_BLOCK - len(x))]) for x in (left, right))
    if load() is not None:
        out = array("d", bytes(8 * 4 * _BINS * parts))
        _call("rocko_convolution_prepare", left, right, parts, array("d", _flat_twiddles()), out)
        return out
    out = array("d")
    silence = [0.0] * CONV_BLOCK
    for i in range(0, len(left), CONV_BLOCK):
        for x in (left, right):
            out.extend(array("d", _spectrum([*x[i:i + CONV_BLOCK], *silence])))
    return out


def _delay_pro(p, sr, bpm, frame):
    beat = 60.0 / bpm
    left = beat * division_beats(p["sync_div"]) if p["sync_div"] else p["delay_time"]
    left, right = (max(64, min(8 * sr, round(seconds * sr))) for seconds in (left, p["delay_time_r"] or left))
    tape = p["mode"] == "tape"
    wow, flutter = (p["wow"] * depth * sr for depth in (0.0012, 0.00012))
    if not tape:
        flutter = 0.0
    size = max(left, right) + math.ceil(2 * (wow + flutter)) + 4
    plan = [("stereo", "ping_pong", "tape").index(p["mode"]), left, right, p["feedback"], 3.0 * p["drive"],
            wow, flutter, 0.7 / sr, 6.3 / sr, p["duck"], _pole(0.005, sr), _pole(0.25, sr), 0.25, p["wet"],
            *design("highpass", sr, p["hpf_hz"]), *design("lowpass", sr, p["lpf_hz"]), size]
    state = [0.0] * (10 + 2 * size)
    state[0] = float(frame)
    return Processor("delay_pro", plan, state)


def division_beats(division: str) -> float:
    """Quarter notes in a note value such as 1/8, 1/8d (dotted) or 1/8t (triplet)."""
    scale = {"d": 1.5, "t": 2.0 / 3.0}.get(division[-1], 1.0)
    return 4.0 / int(division.rstrip("dt").partition("/")[2]) * scale


def _saturator_os(p, sr, bpm, frame):
    kind, factor = ("tape", "tube", "triode", "fuzz").index(p["mode"]), p["oversample"]
    curve = _waveshaper(kind)
    drive, bias = p["drive"], p["bias"]
    offset = curve(bias)
    # Keep a peak of -9 dBFS where it is, so that drive adds color more than level.
    swing = 0.5 * (curve(drive * 0.35 + bias) - curve(bias - drive * 0.35))
    latency = {1: 0, 2: 2 * _H1, 4: _OS_DELAY}[factor]
    plan = [kind, drive, bias, offset, 0.35 / swing, p["wet"], factor, 1.0 - math.tau * 5.0 / sr, latency,
            *design("lowpass", sr, p["tone"]), *_halfband(_H1), *_halfband(_H2)]
    return Processor("saturator_os", plan, 2 * (_OS_STATE + _OS_DELAY + 4), latency)


def _waveshaper(kind):
    """The waveshaper as a function of one number."""
    def curve(u):
        if kind == 0:
            return math.tanh(u)
        if kind == 1:
            return 1.0 - math.exp(-u) if u >= 0 else 0.8 * (math.exp(u / 0.8) - 1.0)
        if kind == 2:
            return u / (1.0 + u if u >= 0 else 1.0 - 1.6 * u)
        return math.sin(max(-1.0, min(1.0, 2.0 * u)) * math.pi / 2.0)
    return curve


def _transient_shaper(p, sr, bpm, frame):
    plan = [_pole(0.0005, sr), _pole(0.06, sr), _pole(0.02, sr), _pole(0.4, sr), _pole(0.001, sr),
            p["attack_db"], p["sustain_db"], p["mix"]]
    return Processor("transient_shaper", plan, 4)


def _ms_imager(p, sr, bpm, frame):
    hz, balance = p["mono_below_hz"], p["balance"]
    plan = [p["width"] * _gain(p["side_gain_db"]), hz >= 20, min(1.0, 1.0 - balance), min(1.0, 1.0 + balance),
            *design("highpass", sr, max(20.0, hz)), *design("allpass", sr, max(20.0, hz))]
    return Processor("ms_imager", plan, 6)


def _mod_fx(p, sr, bpm, frame):
    mode, depth = p["mode"], p["depth"]
    center, swing = {"chorus": (0.016, 0.008), "flanger": (0.0025, 0.002)}.get(mode, (0.0, 0.0))
    center, swing = center * sr, swing * sr * depth
    size = math.ceil(center + swing) + 4 if center else 0
    plan = [("chorus", "flanger", "phaser", "autopan").index(mode), p["rate"] / sr, depth, p["feedback"], p["stages"],
            p["stereo_phase"] / 360.0, p["wet"], center, swing, size, 200.0 / sr, math.log(20.0)]
    return Processor("mod_fx", plan, [float(frame), *[0.0] * (26 + 2 * size)])


def _deesser(p, sr, bpm, frame):
    plan = [p["threshold_db"], 1.0 - 1.0 / p["ratio"], p["range_db"], _pole(0.0005, sr), _pole(0.05, sr),
            *design("lowpass", sr, p["freq_hz"]), *design("highpass", sr, p["freq_hz"])]
    return Processor("deesser", plan, 18)


# Preamp stages: gain in dB, dB per step of the gain knob, grid bias, and the band that reaches the tube.
_AMPS = {
    "clean": ((-6, 2.0, 0.05, 40, 12000), (0, 0.6, 0.1, 30, 11000)),
    "crunch": ((6, 2.2, 0.15, 90, 9000), (10, 0.8, 0.2, 120, 8000)),
    "high_gain": ((12, 2.0, 0.15, 120, 9000), (16, 1.0, 0.2, 180, 7500), (12, 0.5, 0.2, 100, 6500)),
    "bass": ((0, 1.8, 0.1, 25, 6000), (4, 0.6, 0.15, 30, 5000)),
}
_CABINETS = {
    "di": (),
    "1x12": (("highpass", 90, 0.9, 0), ("peak", 180, 1.0, 2.5), ("peak", 450, 0.9, -2), ("peak", 2800, 1.2, 4),
             ("lowpass", 5200, 0.9, 0), ("lowpass", 6500, 0.7, 0)),
    "4x12": (("highpass", 75, 1.0, 0), ("peak", 120, 1.0, 3.5), ("peak", 420, 0.9, -3.5), ("peak", 2600, 1.1, 4.5),
             ("lowpass", 4600, 0.95, 0), ("lowpass", 5600, 0.7, 0)),
    "bass_8x10": (("highpass", 42, 0.9, 0), ("peak", 90, 1.0, 2), ("peak", 700, 0.9, -3), ("peak", 1900, 1.0, 3),
                  ("lowpass", 4200, 0.8, 0), ("lowpass", 5200, 0.7, 0)),
}


def _amp_cab(p, sr, bpm, frame):
    curve = _waveshaper(1)
    level, stages = 0.25, []
    for gain, step, bias, low, high in _AMPS[p["model"]]:
        gain = _gain(gain + step * p["gain"])
        stages += [gain, bias, curve(bias), *design("highpass", 4 * sr, low), *design("lowpass", 4 * sr, high), *[0.0] * 3]
        level = 0.5 * (curve(gain * level + bias) - curve(bias - gain * level))
    count = len(stages) // 16
    tone = (("lowshelf", 110, BUTTERWORTH, 2.4 * (p["bass"] - 5)), ("peak", 600, 0.7, 2.4 * (p["mid"] - 5)),
            ("highshelf", 3200, BUTTERWORTH, 2.4 * (p["treble"] - 5)), ("peak", 4500, 0.8, 1.6 * (p["presence"] - 5)))
    filters = [design(kind, sr, hz, q, gain) for kind, hz, q, gain in (*tone, *_CABINETS[p["cab"]])
               if gain or kind in ("lowpass", "highpass")]
    plan = [count, len(filters), 0.25 / level, p["wet"], 4, _OS_DELAY, 0.0, 0.0, *_halfband(_H1), *_halfband(_H2),
            0.0, 0.0, *stages, *[0.0] * (16 * (4 - count)), *chain(*filters), *[0.0] * (5 * (12 - len(filters)))]
    return Processor("amp_cab", plan, 2 * (_OS_STATE + _OS_DELAY + 40), _OS_DELAY)


def _bitcrusher_pro(p, sr, bpm, frame):
    return Processor("bitcrusher_pro", [2.0 ** (p["bits"] - 1), p["downsample"], p["jitter"], p["wet"]],
                     [float(frame), -1e300, 0.0, 0.0])


_BUILDERS = {"eq_pro": _eq_pro, "comp_pro": _comp_pro, "multiband_comp": _multiband_comp,
             "limiter_tp": _limiter_tp, "reverb_pro": _reverb_pro, "delay_pro": _delay_pro,
             "saturator_os": _saturator_os, "transient_shaper": _transient_shaper, "ms_imager": _ms_imager,
             "mod_fx": _mod_fx, "deesser": _deesser, "amp_cab": _amp_cab, "bitcrusher_pro": _bitcrusher_pro}


def create(kind: str, params: dict, sr: int, *, bpm: float = 120.0, frame: int = 0, **extra) -> Processor:
    """Build a pro effect from a complete set of its fx.PRO_EFFECTS parameters.

    frame is the timeline position of the first sample. LFOs and sample-and-hold follow it, so a
    render that starts in the middle of a song matches the whole one.
    """
    return _BUILDERS[kind](params, sr, bpm, frame, **extra)


# ------------------------------------------------ inserts from before v1.7
# Each one takes a vector from buffer() and returns the result, which may be the same object.

def legacy_filter(x, coeffs, memory):
    c, z = array("d", coeffs), array("d", memory)
    if load() is not None:
        _call("rocko_biquad_mono", x, len(x), c, z)
    else:
        x = _biquad(x, c, _np.frombuffer(z) if _np is not None else z, 0)
    memory[:] = z.tolist()
    return x


def legacy_mix(x, dry, wet):
    if load() is not None:
        _call("rocko_mix", x, dry, len(x), wet)
        return x
    return (1 - wet) * dry + wet * x


def legacy_dynamics(left, right, settings, level, key):
    """Run the stereo-linked compressor or limiter. key is a pair of detector signals or None."""
    if load() is not None:
        level = _call("rocko_dynamics", left, right, len(left), array("d", settings), level, *(key or (None, None)))
        return left, right, level
    limiter, threshold, slope, attack, release, floor = settings
    peaks = _maximum(*map(abs, key or (left, right)))
    gains = []
    for peak in peaks.tolist():
        level = peak + (attack if peak > level else release) * (level - peak)
        gain = 1.0
        if level > threshold:
            gain = threshold / level
            if not limiter:
                gain = max(floor, gain ** slope)
        gains.append(gain)
    gains = _vector(gains)
    return left * gains, right * gains, level


def legacy_delay(x, frame, line, feedback, coeffs, memory):
    size = len(line)
    c, z = array("d", coeffs), array("d", memory)
    if load() is not None:
        _call("rocko_delay", x, len(x), frame, line, size, feedback, c, z)
    else:
        s, zs = (_np.frombuffer(v) if _np is not None else v for v in (line, z))
        out = []
        for i in range(0, len(x), size):
            part = x[i:i + size]
            out.append(_biquad(_read(s, 0, size, frame + i, len(part)), c, zs, 0))
            _write(s, 0, size, frame + i, part + feedback * out[-1])
        x = _join(*out) if out else x
    memory[:] = z.tolist()
    return x


def legacy_chorus(x, frame, line, speed, depth, base, phase):
    size = len(line)
    if load() is not None:
        _call("rocko_chorus", x, len(x), frame, line, size, speed, depth, base, phase)
        return x
    s = _np.frombuffer(line) if _np is not None else line
    block = max(1, int(base - depth))
    out = []
    for i in range(0, len(x), block):
        part = x[i:i + block]
        frames = _frames(frame + i, len(part))
        delay = base + depth * _map("sin", speed * frames + phase)
        whole = _map("floor", delay)
        part_way = delay - whole
        out.append(_take(s, 0, size, frames - whole) * (1 - part_way)
                   + _take(s, 0, size, frames - whole - 1) * part_way)
        _write(s, 0, size, frame + i, part)
    return _join(*out) if out else x


def legacy_reverb(x, frame, lines, feedback, damping):
    """Four parallel damped combs followed by two serial allpasses."""
    if load() is not None:
        out = array("d", bytes(8 * len(x)))
        for k, line in enumerate(lines):
            if k < 4:
                damping[k] = _call("rocko_comb", x, out, len(x), frame, line, len(line), feedback[k], damping[k])
            else:
                _call("rocko_allpass", out, len(x), frame, line, len(line))
        return out
    damp = _vector(damping)
    total = _zeros(len(x))
    for k, line in enumerate(lines):
        size = len(line)
        s = _np.frombuffer(line) if _np is not None else line
        parts = []
        for i in range(0, len(x), size):
            part = (x if k < 4 else total)[i:i + size]
            tap = _read(s, 0, size, frame + i, len(part))
            if k < 4:
                _write(s, 0, size, frame + i, part * 0.25 + feedback[k] * _leaky(0.75 * tap, 0.25, damp, k))
                parts.append(tap)
            else:
                y = tap - 0.5 * part
                _write(s, 0, size, frame + i, part + 0.5 * y)
                parts.append(y)
        if parts:
            total = total + _join(*parts) if k < 4 else _join(*parts)
    damping[:] = damp.tolist()
    return total


def legacy_saturate(x, drive, norm):
    if load() is not None:
        _call("rocko_saturate", x, len(x), drive, norm)
        return x
    return _map("tanh", drive * (x + 0.07 * x * x)) / norm


def legacy_crush(x, frame, levels, hold, held):
    """Quantize, and repeat each sample for hold frames. Return the audio and the held value."""
    if load() is not None:
        held = _call("rocko_crush", x, len(x), frame, levels, hold, held)
        return x, held
    if not len(x):
        return x, held
    y = _map("floor", x * levels + 0.5) / levels
    if hold > 1:
        out = []
        for i, v in enumerate(y.tolist(), frame):
            if i % hold == 0:
                held = v
            out.append(held)
        y = _vector(out)
    return y, float(y[-1])
