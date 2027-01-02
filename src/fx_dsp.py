"""Ordered offline stereo inserts. All delay lines and filter states use float64.

The arithmetic runs in src/kernel: in C when gcc is available, otherwise in NumPy or plain Python.
Run as a script, this file is the worker that hosts a VST3 plugin in the pack's own interpreter.
"""
from __future__ import annotations

from array import array
import base64
from copy import copy
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import weakref

import fx
from fx import EFFECTS
import kernel

# Ducking for a keyed track that has no compressor. ui/audio_engine.js uses the same values.
DEFAULT_DUCK = {"threshold": -24.0, "ratio": 4.0, "attack": 0.005, "release": 0.11}
DEFAULT_DUCK_CAP_DB = -6.0
MAX_IMPULSE_SECONDS = 10


class FxError(RuntimeError):
    """An insert that cannot run here. The rack bypasses it and reports why."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _biquad(kind, sr, hz, q=math.sqrt(0.5), gain=0.0):
    """Audio EQ Cookbook, normalized to a0=1. Shelves use slope S=1."""
    if kind in ("lowshelf", "highshelf"):
        q = math.sqrt(0.5)
    else:
        q = max(0.5 if kind in ("lowpass", "highpass") else 0.01, q)
    return kernel.design("peak" if kind == "peaking" else kind, sr, hz, q, gain)


def _pole(seconds, sr):
    return math.exp(-1 / (seconds * sr)) if seconds else 0.0


def _encode(values):
    return base64.b64encode(values).decode("ascii")


def _decode(text, target):
    values = array("d", base64.b64decode(text, validate=True))
    if len(values) != len(target):
        raise ValueError("Insert state length mismatch")
    target[:] = values


class _Dynamics:
    """One peak detector and gain for both channels, with zero added latency."""

    latency = 0

    def __init__(self, kind, p, sr, cap_db=None):
        limiter = kind == "limiter"
        self.settings = (float(limiter), 10 ** (p["ceiling" if limiter else "threshold"] / 20),
                         1 - 1 / p.get("ratio", 1), _pole(p.get("attack", 0), sr), _pole(p["release"], sr),
                         0.0 if cap_db is None else 10 ** (cap_db / 20))
        self.envelope = 0.0

    def process(self, left, right, key=None):
        left, right, self.envelope = kernel.legacy_dynamics(left, right, self.settings, self.envelope, key)
        return left, right

    def snapshot_state(self):
        return self.envelope

    def restore_state(self, state):
        self.envelope = float(state)


class _Channel:
    """Independent channel history for filters and time-based inserts."""

    def __init__(self, kind, p, sr, channel, frame):
        self.kind, self.p, self.sr = kind, p, sr
        self.frame = frame
        # The right LFO runs a quarter cycle ahead, which spreads the chorus over the stereo field.
        self.phase = channel * math.pi / 2
        self.held = 0.0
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
            "held": self.held,
            "memory": [row.copy() for row in self.memory],
            "lines": [_encode(line) for line in self.lines],
        }

    def restore_state(self, state):
        self.frame, self.held = int(state["frame"]), float(state["held"])
        self.memory = [row.copy() for row in state["memory"]]
        for line, encoded in zip(self.lines, state["lines"], strict=True):
            _decode(encoded, line)

    def process(self, samples):
        p, sr, frame = self.p, self.sr, self.frame
        wet = p.get("wet", 1.0)
        dry = copy(samples) if wet < 1 else None
        if self.kind == "delay":
            samples = kernel.legacy_delay(samples, frame, self.lines[0], p["feedback"], self.filters[0], self.memory[0])
        elif self.kind == "reverb":
            samples = kernel.legacy_reverb(samples, frame, self.lines, self.feedback, self.memory[0])
        elif self.kind == "chorus":
            samples = kernel.legacy_chorus(samples, frame, self.lines[0], math.tau * p["rate"] / sr,
                                           p["depth"] * sr, 0.016 * sr, self.phase)
        elif self.kind == "bitcrusher":
            samples, self.held = kernel.legacy_crush(samples, frame, 2.0 ** (int(p["bits"]) - 1),
                                                     round(p["downsample"]), self.held)
        else:
            if self.kind == "saturator":
                samples = kernel.legacy_saturate(samples, p["drive"], max(0.1, math.tanh(p["drive"])))
            for coeffs, memory in zip(self.filters, self.memory):
                samples = kernel.legacy_filter(samples, coeffs, memory)
        self.frame += len(samples)
        return samples if dry is None else kernel.legacy_mix(samples, dry, wet)


class _Stereo:
    """An original insert with independent channels."""

    latency = 0

    def __init__(self, kind, p, sr, frame):
        self.channels = [_Channel(kind, p, sr, ch, frame) for ch in (0, 1)]

    def process(self, left, right, key=None):
        return self.channels[0].process(left), self.channels[1].process(right)

    def snapshot_state(self):
        return [channel.snapshot_state() for channel in self.channels]

    def restore_state(self, state):
        for channel, saved in zip(self.channels, state, strict=True):
            channel.restore_state(saved)


class _Pro:
    """A processor from src/kernel."""

    def __init__(self, kind, p, sr, bpm, frame, **extra):
        self.processor = kernel.create(kind, p, sr, bpm=bpm, frame=frame, **extra)
        self.latency = self.processor.latency

    def process(self, left, right, key=None):
        return self.processor.run(left, right, key)

    def snapshot_state(self):
        return _encode(self.processor.state)

    def restore_state(self, state):
        _decode(state, self.processor.state)


# --------------------------------------------------------- impulse responses

def _pack_root(app_dir):
    """Where the installed packs live. It can be outside the app, and is None without pack support."""
    try:
        import instrument_packs

        return instrument_packs.pack_storage_root(app_dir)
    except (ImportError, AttributeError, OSError, RuntimeError):
        return None


def _asset_file(app_dir, path, label):
    """Resolve a file inside the app's data directory or the installed packs, without links and off C:."""
    import backends

    app_dir = Path(app_dir or kernel.APP_DIR)
    target = Path(path)
    target = target if target.is_absolute() else app_dir / target
    try:
        backends.assert_off_c_drive(target, label)
        for root in (app_dir / "data", _pack_root(app_dir)):
            if root and (target.is_relative_to(root) or target.is_relative_to(root.resolve())):
                backends._assert_no_symlinks(root, target, label)
                return target.resolve()
    except (backends.BackendError, OSError, ValueError) as exc:
        raise FxError("fx.unsafe_path", str(exc)) from exc
    raise FxError("fx.unsafe_path", f"{label} must stay inside app data/ or an installed pack")


@lru_cache(maxsize=4)
def _impulse(path, stamp, sr, predelay_ms, lowcut_hz, damping_hz):
    """Load, filter, level and transform an impulse response. stamp renews the cache when the file changes."""
    import backends
    import sample_prep

    try:
        left, right, rate = sample_prep.read_wav_stereo_float(path)
        if rate != sr:
            import elastic
            left, right = (elastic.resample_sinc(x, rate / sr) for x in (left, right))
    except (sample_prep.SamplePrepError, backends.BackendError, OSError, EOFError, ValueError) as exc:
        raise FxError("fx.bad_impulse", f"Unreadable impulse response: {exc}") from exc
    gap = [0.0] * round(predelay_ms * sr / 1000)
    channels = []
    for x in (left, right):
        x = kernel.buffer([*gap, *map(float, x[:MAX_IMPULSE_SECONDS * sr])])
        for kind, hz in (("highpass", lowcut_hz), ("lowpass", damping_hz)):
            x = kernel.legacy_filter(x, kernel.design(kind, sr, hz), [0.0, 0.0])
        channels.append(x.tolist())
    energy = max(math.fsum(v * v for v in x) for x in channels)
    if not energy or not math.isfinite(energy):
        raise FxError("fx.bad_impulse", "The impulse response is silent")
    scale = 1 / math.sqrt(energy)
    return kernel.prepare_impulse(*([v * scale for v in x] for x in channels))


def _load_impulse(app_dir, p, sr):
    if not p["ir_path"]:
        raise FxError("fx.missing_impulse", "Convolution needs an ir_path")
    path = _asset_file(app_dir, p["ir_path"], "Impulse response")
    if not path.is_file():
        raise FxError("fx.missing_impulse", f"Missing impulse response {p['ir_path']!r}")
    info = path.stat()
    return _impulse(path, (info.st_mtime_ns, info.st_size), sr, p["predelay_ms"], p["lowcut_hz"], p["damping_hz"])


# ------------------------------------------------------------- VST3 inserts

def _vst3_command(app_dir):
    """Return the worker command and its environment, or None when the VST3 pack is not installed."""
    try:
        import backends

        folder = _pack_root(app_dir) / "vst3-studio-pack"
        python = backends._venv_python(folder / "venv") or backends._venv_python(folder / ".venv")
        if not python:
            return None
        env, _ = backends.runtime_tmp_env(app_dir)
        return [str(python), "-B", "-s", str(Path(__file__).resolve())], env, folder
    except (TypeError, OSError, RuntimeError):  # A TypeError means that there is no pack folder.
        return None


class _Vst3:
    """Stream audio through a plugin in a separate process, so a crash cannot take the render down.

    A plugin's state cannot be saved. A checkpoint keeps the latest input instead, and a resumed
    render plays it to the new instance first.
    """

    WARMUP_SECONDS = 2
    BLOCK = 65536

    def __init__(self, p, sr, app_dir):
        app_dir = Path(app_dir or kernel.APP_DIR)
        host = _vst3_command(app_dir)
        if host is None:
            raise FxError("fx.vst3_unavailable", "VST3 inserts need the VST3 Studio Pack. The insert is bypassed")
        command, env, folder = host
        if not p["plugin_path"]:
            raise FxError("fx.vst3_missing", "The VST3 insert has no plugin_path")
        plugin = _asset_file(app_dir, p["plugin_path"], "VST3 plugin")
        if plugin.suffix.lower() != ".vst3" or not plugin.exists():
            raise FxError("fx.vst3_missing", f"Missing VST3 plugin {p['plugin_path']!r}")
        # A project must not be able to name an arbitrary library to load.
        if not plugin.is_relative_to(folder.resolve()):
            raise FxError("fx.unsafe_path", "VST3 plugins must be installed in the VST3 Studio Pack")
        preset = p["preset_name"]
        if preset:
            # A preset file in the pack, or else the name of one of the plugin's own programs.
            files = (f for f in sorted(folder.rglob("*.vstpreset")) if preset in (f.stem, f.name))
            preset = str(next(files, preset))
        self.wet, self.history = p["wet"], [array("f"), array("f")]
        self.keep = self.WARMUP_SECONDS * sr
        try:
            self.worker = subprocess.Popen([*command, str(plugin), str(sr)], env=env, stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as exc:
            raise FxError("fx.vst3_unavailable", "The VST3 host could not start. The insert is bypassed") from exc
        weakref.finalize(self, _stop, self.worker)
        setup = json.dumps({"preset": preset, "parameters": json.loads(p["params_json"] or "{}")}).encode()
        try:
            self.worker.stdin.write(struct.pack("<I", len(setup)) + setup)
            self.worker.stdin.flush()
            self.latency = struct.unpack("<i", self._receive(4))[0]
        except (OSError, struct.error, FxError) as exc:
            _stop(self.worker)
            raise FxError("fx.vst3_failed", "The VST3 plugin did not load") from exc
        if self.latency < 0:
            _stop(self.worker)
            raise FxError("fx.vst3_failed", "The VST3 plugin, its preset or one of its parameters was refused")
        self.dry = [array("d", bytes(8 * self.latency)) for _ in (0, 1)]

    def _receive(self, size):
        data = self.worker.stdout.read(size)
        if len(data) != size:
            raise FxError("fx.vst3_failed", "The VST3 plugin stopped during the render")
        return data

    def _play(self, left, right):
        out = array("f"), array("f")
        for i in range(0, len(left), self.BLOCK):
            part = [x[i:i + self.BLOCK] for x in (left, right)]
            try:
                self.worker.stdin.write(struct.pack("<I", len(part[0])) + part[0].tobytes() + part[1].tobytes())
                self.worker.stdin.flush()
            except OSError as exc:
                raise FxError("fx.vst3_failed", "The VST3 plugin stopped during the render") from exc
            for channel in out:
                channel.frombytes(self._receive(4 * len(part[0])))
        return out

    def process(self, left, right, key=None):
        inputs = [array("f", x.tolist()) for x in (left, right)]
        self.history = [(old + new)[-self.keep:] for old, new in zip(self.history, inputs)]
        result = []
        for ch, (x, wet) in enumerate(zip((left, right), self._play(*inputs))):
            joined = self.dry[ch] + array("d", x.tolist())
            self.dry[ch] = joined[len(x):]
            result.append(kernel.buffer([d + self.wet * (w - d) for d, w in zip(joined, wet)]))
        return tuple(result)

    def snapshot_state(self):
        return {"history": [_encode(x) for x in self.history], "dry": [_encode(x) for x in self.dry]}

    def restore_state(self, state):
        self.history = [array("f", base64.b64decode(x, validate=True)) for x in state["history"]]
        for line, saved in zip(self.dry, state["dry"], strict=True):
            _decode(saved, line)
        self._play(*self.history)


def _stop(worker):
    worker.kill()
    worker.wait(timeout=10)
    for stream in (worker.stdin, worker.stdout):
        try:
            stream.close()
        except OSError:
            pass


def _serve_vst3(plugin_path, sr):  # Runs in the pack interpreter.
    # Redirect C-level fd 1 to stderr so chatty VST3 plugins (e.g. Dexed ASCII banner)
    # cannot corrupt the binary length-prefixed pipe on our private sink fd.
    proto_fd = os.dup(1)
    os.dup2(2, 1)
    source = sys.stdin.buffer
    sink = os.fdopen(proto_fd, "wb", buffering=0)
    import numpy as np
    from pedalboard import load_plugin

    setup = json.loads(source.read(struct.unpack("<I", source.read(4))[0]))
    try:
        preset = setup["preset"]
        parameters = dict(setup["parameters"] or {})
        plugin_name = parameters.pop("plugin_name", None)
        load_kwargs = {"plugin_name": plugin_name} if plugin_name else {}
        plugin = load_plugin(plugin_path, **load_kwargs)
        if preset.endswith(".vstpreset"):
            plugin.load_preset(preset)
        elif preset:
            parameters = {"program": preset, **parameters}
        for name, value in parameters.items():
            if name not in plugin.parameters:
                raise ValueError(f"Unknown parameter {name!r}")
            setattr(plugin, name, value)
        # Without a reset, the plugin withholds as many frames as it is late. After this second of
        # silence it returns every block in full, and a reset or a longer block would restart it.
        latency = sr - plugin.process(np.zeros((2, sr), np.float32), sr, buffer_size=8192, reset=False).shape[1]
        if latency >= sr:
            raise ValueError("The plugin is silent or more than a second late")
    except Exception as exc:
        print(exc, file=sys.stderr)
        latency = -1
    sink.write(struct.pack("<i", latency))
    sink.flush()
    while latency >= 0 and len(header := source.read(4)) == 4:
        count = struct.unpack("<I", header)[0]
        audio = np.frombuffer(source.read(8 * count), np.float32).reshape(2, count)
        audio = plugin.process(audio, sr, buffer_size=8192, reset=False)
        if audio.shape != (2, count):
            break
        sink.write(np.ascontiguousarray(audio, np.float32).tobytes())
        sink.flush()


# ---------------------------------------------------------------- the rack

def _legacy_params(kind, params):
    p = {}
    for key, (default, low, high) in {**EFFECTS[kind], **fx.OPTIONAL.get(kind, {})}.items():
        v = params.get(key) if isinstance(params, dict) else None
        p[key] = v if type(v) in (float, int) and low <= v <= high else default
    return p


def _pro_params(kind, params):
    """Validate the whole set first. Salvage the valid settings of a damaged one."""
    params = params if isinstance(params, dict) else {}
    try:
        return fx.pro_params(kind, params)
    except ValueError:
        pass
    good = {}
    for key, value in params.items():
        try:
            fx.pro_params(kind, {**good, key: value})
        except ValueError:
            continue
        good[key] = value
    return fx.pro_params(kind, good)


def _neutral(kind, p):
    """Whether the settings leave the audio alone, so that the insert can be skipped."""
    return (p.get("wet") == 0 or kind in fx.PRO_EFFECTS and p.get("mix") == 0
            or kind == "eq_pro" and not p["bands"])


class TrackFxChain:
    """Process mutable stereo blocks in place. Restore into the same rack and rate.

    With keyed=True, another track drives the gain of the first active compressor or comp_pro.
    A rack without any compressor ducks with DEFAULT_DUCK after its last insert, and a
    rack whose compressors are all bypassed does not duck.

    The output is `latency` frames late. key_latency is the part of it that comes before the keyed
    compressor. frame is the timeline position of the first sample, which LFOs follow.
    Inserts that cannot run here are bypassed and described in `warnings`.
    """

    def __init__(self, chain, sr, keyed=False, *, bpm=120.0, frame=0, app_dir=None):
        kernel.load(app_dir)
        self.slots = []
        self.warnings = []
        self.key_slot = None
        has_compressor = False
        for index, item in enumerate(chain or ()):
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            compressor = fx.is_compressor(kind)
            has_compressor = has_compressor or compressor
            if (item.get("enabled", True) is False or not isinstance(kind, str)
                    or kind not in EFFECTS and kind not in fx.PRO_EFFECTS):
                continue
            pro = kind in fx.PRO_EFFECTS
            p = (_pro_params if pro else _legacy_params)(kind, item.get("params"))
            keys_here = keyed and compressor and self.key_slot is None
            if _neutral(kind, p):
                # A keyed compressor at zero mix is a bypassed one.
                continue
            try:
                if kind == "vst3_plugin":
                    slot = _Vst3(p, sr, app_dir)
                elif pro:
                    slot = self._pro(index, kind, p, sr, bpm, frame, app_dir)
                elif kind in ("compressor", "limiter"):
                    slot = _Dynamics(kind, p, sr)
                else:
                    slot = _Stereo(kind, p, sr, frame)
            except FxError as exc:
                self._warn(index, kind, exc)
                continue
            if keys_here:
                self.key_slot = len(self.slots)
            self.slots.append(slot)
        if keyed and not has_compressor:
            self.key_slot = len(self.slots)
            self.slots.append(_Dynamics("compressor", DEFAULT_DUCK, sr, DEFAULT_DUCK_CAP_DB))
        self.latency = sum(slot.latency for slot in self.slots)
        self.key_latency = sum(slot.latency for slot in self.slots[:self.key_slot or 0])

    def _warn(self, index, kind, exc):
        self.warnings.append({"slot": index, "type": kind, "code": exc.code, "message": str(exc)})

    def _pro(self, index, kind, p, sr, bpm, frame, app_dir):
        if kind == "reverb_pro" and p["mode"] == "convolution":
            try:
                return _Pro(kind, p, sr, bpm, frame, impulse=_load_impulse(app_dir, p, sr))
            except FxError as exc:
                self._warn(index, kind, FxError(exc.code, f"{exc}. The hall algorithm replaces it"))
        return _Pro(kind, p, sr, bpm, frame)

    def process_block(self, left, right, key=None):
        """Process one block. key holds the sidechain source, or None for silence.

        It is a pair of channels, or one list of detector peaks.
        """
        if not self.slots or not len(left):
            return left, right
        # Inserts may work in place or return new buffers. Both are copied back at the end.
        xl, xr = kernel.buffer(left), kernel.buffer(right)
        if self.key_slot is not None:
            pair = key if isinstance(key, tuple) else (key, key)
            pair = tuple(kernel.buffer([0.0] * len(left) if x is None else x) for x in pair)
        for i, slot in enumerate(self.slots):
            xl, xr = slot.process(xl, xr, pair if i == self.key_slot else None)
        kernel.store(left, xl)
        kernel.store(right, xr)
        return left, right

    def snapshot_state(self):
        return [slot.snapshot_state() for slot in self.slots]

    def restore_state(self, state):
        for slot, saved in zip(self.slots, state, strict=True):
            slot.restore_state(saved)


if __name__ == "__main__":
    _serve_vst3(sys.argv[1], int(sys.argv[2]))
