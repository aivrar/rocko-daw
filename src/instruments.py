"""Offline pre-fader instrument prints and revision-checked instrument edits."""
from __future__ import annotations

from array import array
from bisect import bisect_right
from collections import defaultdict
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import backends
import instrument_packs as packs
import midi_io
import midi_render
import midi_tools
import sample_prep as sp
from timemap import TimeMap


class InstrumentError(backends.BackendError):
    pass


def _preset(a, b, cutoff, **settings):
    return dict(osc1=a, osc2=b, cutoff_hz=cutoff, **settings)


NATIVE_PRESETS = {
    "analog_sub": _preset("sine", "sub", 580, mix=.36, drive=1.5, glide_s=.04),
    "berlin_acid": _preset("saw", "pulse", 740, q=3.2, filter_env=3.4, filter_decay_s=.18,
                           filter_sustain=.08, drive=1.9, slope=24, glide_s=.035),
    "reese_dark": _preset("saw", "saw", 600, detune=17, unison=3, drive=2.2, slope=24),
    "supersaw_lead": _preset("saw", "saw", 5900, unison=5, detune=13, spread=21, release_s=.23),
    "warm_polysynth": _preset("saw", "pulse", 1750, pwm=.13, detune=6, unison=2,
                              attack_s=.018, release_s=.28, slope=24),
    "fm_epiano": _preset("fm", "sine", 5400, fm_ratio=2, fm_index=2.3, mix=.2, decay_s=.85,
                         sustain=.36, release_s=.27, filter_decay_s=.28),
    "fm_bell": _preset("fm", "tri", 7900, fm_ratio=3.51, fm_index=3.7, decay_s=1.5,
                       sustain=.07, release_s=1.1),
    "dub_chord": _preset("pulse", "saw", 880, q=1.6, interval=7, filter_env=3, sustain=.23, release_s=.47),
    "dark_cello_va": _preset("saw", "tri", 1140, attack_s=.052, release_s=.35, detune=-5,
                             vibrato=.08, unison=2, q=1.1),
    "obsidian_pad": _preset("tri", "pulse", 950, attack_s=.42, release_s=1.2, unison=3,
                            filter_attack_s=.6, pwm=.23, detune=9),
    "glass_pluck": _preset("fm", "tri", 6100, fm_ratio=4, fm_index=1.4, decay_s=.23,
                           sustain=.03, release_s=.2, interval=12),
    "acid_303": _preset("saw", "pulse", 480, mix=.14, q=4, drive=2.5, filter_env=4.2,
                        filter_sustain=.03, filter_decay_s=.14, glide_s=.065, slope=24),
    "funk_clav": _preset("pulse", "tri", 1600, width=.24, mode="bp", decay_s=.19, sustain=.19, release_s=.055),
    "brass_stab": _preset("saw", "pulse", 2050, attack_s=.02, filter_attack_s=.04, unison=2, detune=12),
    "organ_drawbar": _preset("sine", "tri", 6200, interval=19, sustain=.94, release_s=.05),
    "shimmer_strings": _preset("saw", "tri", 3700, interval=12, unison=3, attack_s=.17, release_s=.65),
    "lo_fi_keys": _preset("tri", "noise", 1470, mix=.035, vibrato=.13, decay_s=.52,
                          sustain=.32, slope=24, drive=1.7),
    "sub_808_glide": _preset("sine", "tri", 370, mix=.22, glide_s=.14, pitch_env=15,
                             decay_s=.72, sustain=.26, release_s=.34, drive=2.4),
}
_WORKERS = {"sfz": "sfz-essentials", "surge_xt": "synth-surge-xt", "vst3": "vst3-studio-pack"}
_ENGINES = ("native_va", "fluidsynth", *_WORKERS, "sampler")
_EXTENSIONS = {".sfz": "sfz", ".sf2": "fluidsynth", ".sf3": "fluidsynth",
               ".vst3": "vst3", ".fxp": "surge_xt"}


def _voice_patch(track):
    voice = str(track.get("voice") or "").lower()
    if voice in NATIVE_PRESETS:
        return voice
    if "acid" in voice:
        return "berlin_acid"
    if "808" in voice:
        return "sub_808_glide"
    program = midi_io.gm_program(track)
    return {0: "fm_epiano", 1: "fm_bell", 2: "organ_drawbar", 3: "funk_clav",
            4: "analog_sub", 5: "dark_cello_va", 6: "shimmer_strings", 7: "brass_stab",
            10: "supersaw_lead", 11: "obsidian_pad"}.get(program // 8, "warm_polysynth")


def _instrument(track):
    raw = track.get("instrument") or {}
    if isinstance(raw, str):
        raw = {"engine": raw}
    if not isinstance(raw, dict) or not isinstance(raw.get("params", {}), dict):
        raise InstrumentError("instrument.bad_field", "Expected an instrument with a params object")
    default = "sampler" if track.get("kind") == "sampler" else "native_va"
    voice = track.get("voice")
    engine = raw.get("engine") or (voice if voice in _ENGINES else default)
    if engine not in _ENGINES:
        raise InstrumentError("instrument.bad_engine", f"Unknown engine {engine!r}")
    params = raw.get("params", {})
    patch = raw.get("patch_id") or raw.get("preset") or params.get("preset") or ""
    if not isinstance(patch, str):
        raise InstrumentError("instrument.bad_patch", "Expected a patch ID")
    if engine == "native_va":
        patch = patch or _voice_patch(track)
        if patch not in NATIVE_PRESETS:
            raise InstrumentError("instrument.bad_patch", f"Unknown native preset {patch!r}")
    return dict(engine=engine, patch_id=patch, params=params)


def _blep(t, dt):
    if t < dt:
        return -(t / dt - 1)**2
    if t > 1 - dt:
        return ((t - 1) / dt + 1)**2
    return 0.0


def _osc(kind, phase, dt, width, index, ratio, noise):
    t = phase % 1
    if kind == "saw":
        return 2*t - 1 - _blep(t, dt)
    if kind in ("pulse", "pwm"):
        return (1 if t < width else -1) + _blep(t, dt) - _blep((t-width) % 1, dt)
    if kind == "tri":
        # Integrated BLEP at each corner of the triangle.
        d = abs(t - .5)
        return 1 - 4*d + (4*dt/3)*(max(0, 1-(.5-d)/dt)**3 - max(0, 1-d/dt)**3)
    if kind == "fm":
        return math.sin(math.tau*t + index*math.sin(math.tau*phase*ratio))
    if kind == "sub":
        return math.sin(math.pi*phase)
    if kind == "noise":
        return noise
    return math.sin(math.tau*t)


def _adsr(t, gate, attack, decay, sustain, release, hold=0):
    age = min(t, gate)
    if age < attack:
        value = age / attack
    elif age < attack + hold:
        value = 1.0
    elif age < attack + hold + decay:
        value = 1 - (1-sustain) * (age - attack - hold) / decay
    else:
        value = sustain
    if t < gate:
        return value
    return value * max(0, 1 - (t-gate)/release) if release else 0.0


class _SVF:
    """Cytomic topology-preserving state-variable filter, one 12 dB stage."""
    def __init__(self, mode):
        self.mode = mode
        self.ic1 = self.ic2 = 0.0

    def process(self, x, coeffs):
        a1, a2, a3, k = coeffs
        v3 = x - self.ic2
        v1 = a1*self.ic1 + a2*v3
        v2 = self.ic2 + a2*self.ic1 + a3*v3
        self.ic1 = 2*v1 - self.ic1
        self.ic2 = 2*v2 - self.ic2
        if self.mode == "hp":
            return x - k*v1 - v2
        return v1 if self.mode == "bp" else v2


def _coeffs(hz, q, sr):
    g = math.tan(math.pi * min(.46, max(15, hz) / sr))
    k = 1 / q
    a1 = 1 / (1 + g * (g + k))
    return a1, g*a1, g*g*a1, k


def _settings(inst):
    params = dict(NATIVE_PRESETS[inst["patch_id"]], **inst["params"])
    for key in ("osc1", "osc2"):
        if params[key] not in ("saw", "pulse", "pwm", "tri", "sine", "sub", "fm", "noise"):
            raise InstrumentError("instrument.bad_field", f"Invalid {key}")
    if params.get("mode", "lp") not in ("lp", "hp", "bp") or params.get("slope", 12) not in (12, 24):
        raise InstrumentError("instrument.bad_field", "Expected lp, bp or hp and 12 or 24 dB")
    for key, default, lo, hi in (
        ("attack_s", .004, 0, 60), ("decay_s", .24, 0, 60), ("sustain", .7, 0, 1),
        ("release_s", .14, 0, 60), ("filter_attack_s", .006, 0, 60), ("filter_decay_s", .22, 0, 60),
        ("filter_sustain", .25, 0, 1), ("filter_release_s", .18, 0, 60),
        ("glide_s", 0, 0, 10), ("cutoff_hz", 2000, 15, 96000), ("q", .75, .1, 12),
        ("unison", 1, 1, 8), ("detune", 0, -100, 100), ("spread", 9, 0, 100),
        ("mix", .36, 0, 1), ("interval", 0, -36, 36), ("drive", 1, 0, 12),
        ("width", .46, .05, .95), ("pwm", .03, 0, .45), ("bend_range", 2, 0, 48),
        ("vibrato", 0, 0, 4), ("filter_env", 1.3, -8, 8), ("velocity_cutoff", 1.5, 0, 6),
        ("pitch_env", 0, -48, 48), ("fm_ratio", 2, .01, 32), ("fm_index", 1, 0, 20),
    ):
        params[key] = midi_tools._number(params, key, default, lo, hi, integer=key == "unison")
    return params


def _stereo(frames):
    if not 0 < frames <= sp.MAX_SAMPLE_FRAMES:
        raise InstrumentError("instrument.too_long", "Instrument print exceeds the PCM frame limit")
    return array("f", [0]) * frames, array("f", [0]) * frames


def _performance(project, sr):
    """Expand the same trims, repeats, controller events and tempo map as MIDI export."""
    tm = TimeMap.from_project(project)
    by_clip = defaultdict(list)
    for n in project["notes"]:
        if not (n.get("mute") or n.get("muted")):
            by_clip[n.get("clip_id")].append(n)
    gates = []
    lanes = defaultdict(list)
    end = 0
    for clip in project["clips"]:
        if clip.get("mute") or clip.get("muted"):
            continue
        notes = by_clip[clip["id"]]
        end = max(end, (clip.get("start_tick") or 0) + (clip.get("length_ticks") or 0))
        # clip_note_events applies note_triggers before expanding repeats, as in SMF export.
        for note, tick, length in midi_io.clip_note_events(clip, notes, clock=tm):
            if len(gates) >= 20000:
                raise InstrumentError("instrument.too_many_notes", "Too many expanded notes")
            end = max(end, tick + length)
            gates.append((tick, tick + length, max(0, min(127, int(note.get("pitch", 60)))),
                          max(1, min(127, int(note.get("velocity", 90))))))
        for tick, msg in midi_io._expression_events(clip, notes, 0, tm):
            if msg[0] == 0xB0:
                lane, value = msg[1:]
            elif msg[0] == 0xE0:
                lane, value = "bend", (msg[2] << 7) + msg[1] - 8192
            else:
                continue
            if len(lanes[lane]) >= 200000:
                raise InstrumentError("instrument.too_many_events", "Too many controller events")
            lanes[lane].append((tick, value))
    for events in lanes.values():
        events.sort(key=lambda e: e[0])
    pedal = lanes[64]
    releases = [tick for tick, v in pedal if v < 64]
    result = []
    for tick, off, pitch, velocity in sorted(gates, key=lambda g: g[0]):
        i = bisect_right(pedal, off, key=lambda e: e[0])
        if i and pedal[i-1][1] >= 64:
            k = bisect_right(releases, off)
            off = releases[k] if k < len(releases) else end
        start = round(sr * tm.tick_to_seconds(tick))
        stop = max(start + 1, round(sr * tm.tick_to_seconds(off)))
        result.append((start, stop, pitch, velocity))
    controls = []
    for lane, default in ((1, 0), (11, 127), (74, 64), ("bend", 0)):
        events = [(0, default)] + [(round(tm.tick_to_seconds(t)*sr), v) for t, v in lanes[lane]]
        controls.extend((frame, lane, value) for frame, value in events)
    state = {}
    groups = {}
    for frame, lane, value in sorted(controls, key=lambda e: e[0]):
        state[lane] = value
        groups[frame] = (state.get(1, 0)/127, state.get(11, 127)/127,
                         (state.get(74, 64)-64)/32, state.get("bend", 0)/8192)
    return result, list(groups.items())


def _native(inst, gates, controls, sr):
    p = _settings(inst)
    tail = round(p["release_s"] * sr)
    left, right = _stereo(max(n[1] for n in gates) + tail)
    amp_adsr = (p["attack_s"], p["decay_s"], p["sustain"], p["release_s"])
    fil_adsr = tuple(p["filter_" + k] for k in ("attack_s", "decay_s", "sustain", "release_s"))
    unison, mix = p["unison"], p["mix"]
    ratio = 2**((p["interval"] + p["detune"]/100)/12)
    previous = gates[0][2]
    for start, stop, pitch, vel in gates:
        gate = (stop-start)/sr
        for voice in range(unison):
            spread = 2*voice/(unison-1)-1 if unison > 1 else 0
            angle = (.5 + .36*spread)*math.pi/2
            gain = .39 * vel/127 / unison**.72
            gl, gr = gain*math.cos(angle), gain*math.sin(angle)
            pitch0 = pitch - 69 + spread * p["spread"]/100
            phase1 = .139 * voice
            phase2 = phase1 + .105
            first = _SVF(p.get("mode", "lp"))
            second = _SVF(first.mode) if p.get("slope") == 24 else None
            seed = (start + pitch*257 + voice*31) & 0xffffffff
            cursor = bisect_right(controls, start, key=lambda x: x[0]) - 1
            mod, expr, brightness, bend = controls[cursor][1]
            for j in range(stop-start+tail):
                i = start + j
                t = j/sr
                change = cursor+1 < len(controls) and i >= controls[cursor+1][0]
                if change:
                    cursor += 1
                    mod, expr, brightness, bend = controls[cursor][1]
                if not j % 16 or change:
                    env = _adsr(t, gate, *fil_adsr)
                    fc = p["cutoff_hz"] * 2**(brightness + p["filter_env"]*env + p["velocity_cutoff"]*(vel/127-.65))
                    coeffs = _coeffs(fc, p["q"], sr)
                    vibrato = (p["vibrato"]+.55*mod) * math.sin(math.tau*5.3*t)
                    glide = (previous-pitch)*(1-t/p["glide_s"]) if t < p["glide_s"] else 0
                    key = pitch0 + glide + bend*p["bend_range"] + vibrato + p["pitch_env"]*math.exp(-36*t)
                    dt1 = min(.46, 440 * 2**(key/12) / sr)
                    dt2 = min(.46, dt1 * ratio)
                    width = min(.95, max(.05, p["width"] + p["pwm"]*math.sin(math.tau*.81*t)))
                    index = p["fm_index"] * (.35+.65*env)
                seed = (1664525*seed + 1013904223) & 0xffffffff
                noise = seed/2147483648 - 1
                a = _osc(p["osc1"], phase1, dt1, width, index, p["fm_ratio"], noise)
                b = _osc(p["osc2"], phase2, dt2, width, index, p["fm_ratio"], noise)
                phase1 += dt1
                phase2 += dt2
                sample = first.process(a + mix*(b-a), coeffs)
                if second:
                    sample = second.process(sample, coeffs)
                sample = math.tanh(sample*p["drive"]) * expr * _adsr(t, gate, *amp_adsr)
                left[i] += sample*gl
                right[i] += sample*gr
        previous = pitch
    return left, right


def _pad_ids(pad):
    if pad.get("audio_ref_id"):
        yield pad["audio_ref_id"]
    yield from pad.get("round_robin", [])
    for layer in pad.get("velocity_layers", []):
        yield layer["audio_ref_id"]


def _pad_plan(app_dir, project, track, gates):
    pads = midi_tools.normalize_sampler_pads(track.get("drum_pads", track.get("pads", [])))
    by_note = {p["note"]: p for p in pads}
    chromatic = [p for p in pads if p.get("chromatic")]
    refs = {r["id"]: r for r in project.get("audio_refs", [])}
    active, count, assets = {}, defaultdict(int), {}
    hits = []
    for start, stop, pitch, velocity in gates:
        pad = by_note.get(pitch)
        if not pad and chromatic:
            pad = min(chromatic, key=lambda p: abs(p["note"] - pitch))
        if not pad:
            continue
        rid = next((v["audio_ref_id"] for v in pad.get("velocity_layers", [])
                    if v["min_vel"] <= velocity <= v["max_vel"]), None)
        rr = pad.get("round_robin")
        if rid is None and rr:
            rid = rr[count[pad["note"]] % len(rr)]
            count[pad["note"]] += 1
        rid = rid or pad.get("audio_ref_id")
        group = pad.get("choke_group")
        if group and group in active:
            active[group]["choke"] = start
        if not rid:
            continue
        if rid not in assets:
            if rid not in refs:
                raise InstrumentError("sample.not_found", f"Unknown sample {rid!r}")
            ref = refs[rid]
            path = packs.checked_path(sp._checked_data_file(app_dir, ref.get("relative_path")))
            assets[rid] = (path, ref.get("playback_gain", 1), packs._sha(path))
        hit = dict(start=start, stop=stop, velocity=velocity, pad=pad, rid=rid,
                   shift=pad.get("pitch_semitones", 0) + pitch - pad["note"])
        hits.append(hit)
        if group:
            active[group] = hit
    return hits, assets


def _sampler(hits, assets, sr):
    from elastic import resample_sinc

    loaded = {}
    end = 0
    for hit in hits:
        pad, rid = hit["pad"], hit["rid"]
        if rid not in loaded:
            loaded[rid] = sp.read_wav_stereo_float(assets[rid][0])
        left, right, rate = loaded[rid]
        begin = round(pad.get("start_s", 0)*rate)
        limit = min(len(left), round(pad["end_s"]*rate)) if pad.get("end_s") is not None else len(left)
        if limit <= begin:
            raise InstrumentError("sample.bad_trim", "Empty sampler pad after trimming")
        step = rate / sr * 2**(hit["shift"]/12)
        length = max(1, round((limit-begin)/step))
        # Without an explicit mode, retain the legacy release/chromatic gate convention.
        default_mode = "gate" if "release_s" in pad or pad.get("chromatic") else "one_shot"
        gated = pad.get("play_mode", default_mode) == "gate"
        release = pad.get("release_s", .05) if gated else 0
        gate = hit["stop"] - hit["start"] if gated else length
        if gated:
            length = min(length, gate + round(release*sr))
        if "choke" in hit:
            length = min(length, hit["choke"] - hit["start"])
        hit.update(begin=begin, limit=limit, step=step, length=length, gate=gate, release=release)
        end = max(end, hit["start"] + length)
    out_l, out_r = _stereo(end)
    for hit in hits:
        pad, rid = hit["pad"], hit["rid"]
        left, right, _ = loaded[rid]
        offset = hit["begin"]
        if hit["step"] != 1:
            # Band-limit a transposition and skip unused source beyond the
            # choke/gate plus the sinc kernel's right wing.
            hi = min(hit["limit"], offset + math.ceil(hit["length"] * hit["step"]) + 16)
            left = resample_sinc(left[offset:hi], hit["step"])
            right = resample_sinc(right[offset:hi], hit["step"])
            offset = 0
        pan = max(-1.0, min(1.0, float(pad.get("pan", 0.0))))
        gain = pad.get("gain", 1) * hit["velocity"]/127 * assets[rid][1]
        # Match StereoPannerNode / arrangement_render._pan_matrix unity-at-center equal-power law.
        if pan == 0.0:
            ll, rl, lr, rr = gain, 0.0, 0.0, gain
        else:
            p_ang = (pan + 1.0 if pan < 0.0 else pan) * math.pi / 2.0
            if pan < 0.0:
                ll, rl, lr, rr = gain, gain * math.cos(p_ang), 0.0, gain * math.sin(p_ang)
            else:
                ll, rl, lr, rr = gain * math.cos(p_ang), 0.0, gain * math.sin(p_ang), gain
        drive = pad.get("drive", 0)
        hz = pad.get("filter_hz")
        if hz:
            coeffs = _coeffs(hz, pad.get("filter_q", .707), sr)
            fl, fr = _SVF("lp"), _SVF("lp")
        decay = pad.get("decay_s", 0)
        env = (hit["gate"]/sr, pad.get("attack_s", 0), decay, pad.get("sustain", .5 if decay else 1),
               hit["release"], pad.get("hold_s", 0))
        fade = max(1, round(.003 * sr))
        for j in range(hit["length"]):
            a, b = left[offset+j], right[offset+j]
            if hz:
                a, b = fl.process(a, coeffs), fr.process(b, coeffs)
            if drive:
                a, b = math.tanh(a*(1+drive)), math.tanh(b*(1+drive))
            amp = _adsr(j/sr, *env)
            if "choke" in hit:
                amp *= min(1, (hit["length"]-j)/fade)
            k = hit["start"] + j
            out_l[k] += (a*ll + b*rl)*amp
            out_r[k] += (a*lr + b*rr)*amp
    return out_l, out_r


def _patches(app_dir, root):
    """Return stable IDs and local paths. Never let a project name an arbitrary executable."""
    data = app_dir / "data"
    locations = [(root, ""), (data / "soundfonts", "soundfonts/"),
                 (data / "runtime/soundfonts", "runtime/soundfonts/"), (data / "sfz", "sfz/")]
    for base, prefix in locations:
        if not packs.checked_path(base).is_dir():
            continue
        for directory, dirs, files in os.walk(base, followlinks=False):
            folder = Path(directory)
            for name in sorted(dirs + files):
                path = folder / name
                if name.startswith((".", "_")) or name == "venv" or path.is_symlink() or path.is_junction():
                    if name in dirs:
                        dirs.remove(name)
                    continue
                engine = _EXTENSIONS.get(path.suffix.lower())
                if not engine:
                    continue
                if name in dirs:
                    if engine != "vst3":
                        continue
                    dirs.remove(name)
                if engine in ("vst3", "surge_xt") and not path.is_relative_to(root / _WORKERS[engine]):
                    continue
                yield engine, prefix + path.relative_to(base).as_posix(), path


def _patch(app_dir, root, inst):
    engine, key = inst["engine"], inst["patch_id"]
    if engine == "fluidsynth" and not key:
        found = midi_render._find_soundfont(app_dir)
        if found:
            return packs.checked_path(found)
    if engine == "surge_xt" and key in ("", "init"):
        return None
    hits = [(pid, path) for kind, pid, path in _patches(app_dir, root) if engine == kind]
    if not key:
        if len(hits) == 1:
            return hits[0][1]
        if engine == "fluidsynth" and not hits:
            return None
        preferred = {"sfz": "salamander", "vst3": "dexed"}.get(engine)
        if preferred:
            for pid, path in sorted(hits):
                if preferred in path.stem.lower():
                    return path
    for pid, path in hits:
        if key in (pid, str(path), path.as_posix()):
            return path
    candidates = [path for pid, path in hits if key in (path.name, path.stem)]
    if len(candidates) == 1:
        return candidates[0]
    raise InstrumentError("instrument.patch_missing", f"Missing or ambiguous {engine} patch {key!r}")


def _worker(root, engine):
    folder = packs.checked_path(root / _WORKERS[engine])
    commands = {"sfz": ("sfizz_render", "sfizz-render"), "surge_xt": ("surge-xt-cli", "surgepy"),
                "vst3": ("pedalboard-worker", "vst3-worker")}
    for name in commands[engine]:
        for directory in (folder / "bin", folder):
            for suffix in ("", ".exe"):
                path = packs.checked_path(directory / (name + suffix))
                if path.is_file():
                    return [str(path)]
        if engine == "sfz":
            exe = shutil.which(name)
            if exe:
                return [exe]
    python = backends._venv_python(folder / "venv") or backends._venv_python(folder / ".venv")
    if python:
        packs.checked_path(python)
    interpreter = str(python or sys.executable)
    workers = {"sfz": "sfizz_worker.py", "surge_xt": "surgepy_worker.py", "vst3": "pedalboard_worker.py"}
    for name in (engine + "_worker.py", workers[engine], "worker.py"):
        script = packs.checked_path(folder / name)
        if script.is_file():
            return [interpreter, "-B", "-s", str(script)]
    if engine in ("vst3", "surge_xt") and (python or (engine == "surge_xt" and
            any(folder.glob("surgepy*")))):
        return [interpreter, "-B", "-s", str(Path(__file__).absolute()), engine, str(folder)]
    return None


def _midi_messages(smf):
    parsed = midi_io.parse(smf)
    tm = TimeMap(tempo_map=parsed.tempo_map)
    events = []
    for clip in parsed.clips:
        channel = clip["channel"]
        events.extend(midi_io._expression_events(clip, clip["notes"], channel))
        if "program" in clip:
            events.append((0, bytes([0xC0 | channel, clip["program"]])))
        for note in clip["notes"]:
            key, tick = note["pitch"], note["start_tick"]
            events.append((tick, bytes([0x90 | channel, key, note["velocity"]])))
            events.append((tick + note["length_ticks"], bytes([0x80 | channel, key, 0])))
    return [(msg, tm.tick_to_seconds(tick)) for tick, msg in sorted(events, key=midi_io._event_sort_key)]


def _python_worker(engine, folder, *args):
    """Runs only in the isolated pack interpreter, never imports plugins into the host."""
    opts = dict(zip(args[::2], args[1::2]))
    sr = int(opts["--samplerate"])
    events = _midi_messages(Path(opts["--midi"]).read_bytes())
    duration = events[-1][1] + 2
    if duration * sr > sp.MAX_SAMPLE_FRAMES:
        raise ValueError("Instrument print is too long")
    if engine == "vst3":
        from pedalboard import load_plugin
        plugin = load_plugin(opts["--plugin"])
        params = json.loads(Path(opts["--params"]).read_text("utf-8"))
        for key, value in params.get("parameters", {}).items():
            if key not in plugin.parameters:
                raise ValueError(f"Unknown VST3 parameter {key!r}")
            setattr(plugin, key, value)
        audio = plugin(events, duration=duration, sample_rate=sr, num_channels=2)
    else:
        sys.path.insert(0, folder)
        import surgepy
        synth = surgepy.createSurge(sr)
        if opts["--patch"]:
            synth.loadPatch(opts["--patch"])
        block = synth.getBlockSize()
        total = math.ceil(duration * sr / block)
        audio = synth.createMultiBlock(total)
        cursor = 0
        for msg, t in events:
            target = round(t * sr / block)
            if target > cursor:
                synth.processMultiBlock(audio, cursor, target-cursor)
                cursor = target
            op, ch = msg[0] & 240, msg[0] & 15
            if op == 0x90:
                synth.playNote(ch, msg[1], msg[2])
            elif op == 0x80:
                synth.releaseNote(ch, msg[1], msg[2])
            elif op == 0xb0:
                synth.channelController(ch, msg[1], msg[2])
            elif op == 0xe0:
                synth.pitchBend(ch, msg[1] + (msg[2] << 7) - 8192)
        synth.processMultiBlock(audio, cursor, total-cursor)
    sp.write_wav_stereo_pcm24(Path(opts["--wav"]), audio[0], audio[1], sr)


def _dispatch(cmd, inst, patch, smf, sr, work):
    mid, out = work / "input.mid", work / "output.wav"
    mid.write_bytes(smf)
    engine = inst["engine"]
    field = {"sfz": "--sfz", "surge_xt": "--patch", "vst3": "--plugin"}[engine]
    args = [*cmd, field, str(patch or ""), "--midi", str(mid), "--samplerate", str(sr)]
    if engine != "sfz" and not Path(cmd[0]).stem.startswith("surge-xt-cli"):
        params = work / "params.json"
        params.write_text(json.dumps(inst["params"]), "utf-8")
        args.extend(["--params", str(params)])
    env = packs.worker_env(work)
    if engine == "sfz" and os.name == "posix" and Path(cmd[0]).is_absolute():
        variable = "DYLD_LIBRARY_PATH" if sys.platform == "darwin" else "LD_LIBRARY_PATH"
        env[variable] = os.pathsep.join(filter(None, (str(Path(cmd[0]).parent), env.get(variable))))
    proc = subprocess.run([*args, "--wav", str(out)], cwd=work, env=env,
                          capture_output=True, text=True, errors="replace", timeout=300, check=False)
    if proc.returncode or not packs.checked_path(out).is_file():
        detail = (proc.stderr or proc.stdout or "No WAV produced").strip()[:300]
        raise InstrumentError("instrument.worker_failed", f"{engine} failed. {detail}")
    return out


def _isolated(project, track, clips, notes, inst):
    tid = track.get("id", "instrument")
    tr = dict(track, id=tid, kind="midi", mute=False, muted=False, solo=False)
    for key in ("bank_msb", "bank_lsb", "program"):
        if key in inst["params"]:
            tr[key] = midi_tools._number(inst["params"], key, None, 0, 127, integer=True)
    own = [dict(c, track_id=tid, id=c.get("id", f"clip-{i}")) for i, c in enumerate(clips)
           if c.get("track_id", tid) == tid and c.get("kind") != "audio"]
    if not clips and notes:
        own = [dict(id="instrument", track_id=tid)]
    ids = {c["id"] for c in own}
    local = []
    for note in notes:
        cid = note.get("clip_id") if clips else "instrument"
        if cid is None and len(own) == 1:
            cid = own[0]["id"]
        if cid in ids:
            local.append(dict(note, clip_id=cid))
    global_events = {k: track[k] for k in ("cc_events", "pitch_bend", "aftertouch") if track.get(k)}
    switches = inst["params"].get("keyswitches", track.get("keyswitches", []))
    if global_events or switches:
        own.append(dict(id="__controllers__" + str(tid), track_id=tid, keyswitches=switches, **global_events))
    if inst["engine"] == "sfz":
        selectors = []
        for clip in own:
            for switch in clip.get("keyswitches", []):
                if type(switch) is int:
                    switch = {"pitch": switch}
                selectors.append(dict(clip_id=clip["id"], start_tick=switch.get("tick", switch.get("start_tick", 0)),
                                      pitch=switch.get("pitch", switch.get("note")), velocity=switch.get("velocity", 100),
                                      length_ticks=switch.get("length_ticks", 24)))
        # Send articulation selectors before sounding notes at the same tick.
        local = selectors + local
        if switches:
            own.insert(0, own.pop())
    return dict(bpm=project.get("bpm", 120), meta=project.get("meta", []), tracks=[tr], clips=own, notes=local)


def _fluid(app_dir, isolated, sr, patch, work):
    if patch and patch != midi_render._find_soundfont(app_dir):
        # The existing renderer accepts a SoundFont via its process environment.
        # Never change that setting globally while another track is printing.
        job = work / "fluid.json"
        job.write_text(json.dumps(isolated), "utf-8")
        proc = subprocess.run([sys.executable, "-B", "-s", str(Path(__file__).absolute()),
                               "fluidsynth", str(job), str(sr)], cwd=work,
                              env=dict(packs.worker_env(work), ROCKO_DAW_SOUNDFONT=str(patch)),
                              capture_output=True, text=True, errors="replace", timeout=300)
        if proc.returncode:
            raise InstrumentError("instrument.worker_failed", proc.stderr[-300:])
        return work / "output.wav"
    return midi_render.render_track_wav(app_dir, isolated, isolated["tracks"][0]["id"],
                                       sample_rate=sr, bit_depth=24)


def _render(app_dir, project, track, clips, notes, sr):
    if type(sr) is not int or not 8000 <= sr <= 192000:
        raise InstrumentError("instrument.bad_field", "Expected an integer sample rate in 8000..192000")
    cache = packs.checked_path(app_dir / "data/cache/instruments")
    inst = _instrument(track)
    engine = inst["engine"]
    isolated = _isolated(project, track, clips, notes, inst)
    gates, controls = _performance(isolated, sr)
    if not gates:
        return None, engine, False
    if max(stop for _, stop, _, _ in gates) > sp.MAX_SAMPLE_FRAMES:
        raise InstrumentError("instrument.too_long", "Instrument print exceeds the PCM frame limit")
    key = ["instrument-v1", sr, inst, gates, controls]
    if engine == "sampler":
        hits, assets = _pad_plan(app_dir, project, track, gates)
        if not hits:
            return None, engine, False
        key.extend([hits, {rid: data[1:] for rid, data in assets.items()}])
    elif engine != "native_va":
        root = packs.pack_storage_root(app_dir).absolute()
        if engine in _WORKERS:
            cmd = _worker(root, engine)
            if not cmd:
                raise InstrumentError("instrument.engine_missing", f"{engine} worker is unavailable")
            key.append(cmd)
            for arg in cmd:
                file = Path(arg)
                if file.is_absolute() and file.is_file():
                    key.append(packs._sha(file))
        patch = _patch(app_dir.absolute(), root, inst)
        if patch:
            if patch.is_dir():
                key.append(sorted((name, packs._sha(file)) for name, file in packs._files(patch)))
            else:
                key.append(packs._sha(patch))
            if patch.is_relative_to(root):
                receipt = root / patch.relative_to(root).parts[0] / ".installed.json"
                if packs.checked_path(receipt).is_file():
                    key.append(packs._sha(receipt))
        smf = midi_io.build(isolated)
        key.append(hashlib.sha256(smf).hexdigest())
    digest = hashlib.sha256(json.dumps(key, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())
    path = packs.checked_path(cache / f"{engine}-{digest.hexdigest()}.wav")
    if midi_render._valid_instrument(path, sr, (24,)):
        return path, engine, True
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as stage:
        work = Path(stage).absolute()
        if engine == "native_va":
            left, right = _native(inst, gates, controls, sr)
        elif engine == "sampler":
            left, right = _sampler(hits, assets, sr)
        else:
            if engine == "fluidsynth":
                output = _fluid(app_dir, isolated, sr, patch, work)
                if not output:
                    raise InstrumentError("instrument.engine_missing", "FluidSynth or its SoundFont is unavailable")
            else:
                output = _dispatch(cmd, inst, patch, smf, sr, work)
            left, right, rate = sp.read_wav_stereo_float(packs.checked_path(output))
            if rate != sr:
                from elastic import resample_sinc
                left, right = resample_sinc(left, rate/sr), resample_sinc(right, rate/sr)
        staged = work / "print.wav"
        sp.write_wav_stereo_pcm24(staged, left, right, sr)
        os.replace(staged, packs.checked_path(path))
    return path, engine, False


def render_instrument_track(app_dir: Path, project: dict, track: dict, clips: list[dict], notes: list[dict],
                            *, sample_rate: int = 48000, strict: bool = False) -> Path | None:
    """Return an isolated print from timeline zero, or None for an unavailable optional engine."""
    try:
        return _render(Path(app_dir), project, track, clips, notes, sample_rate)[0]
    except InstrumentError as exc:
        if strict or exc.code not in ("instrument.engine_missing", "instrument.patch_missing", "instrument.worker_failed"):
            raise
    except (subprocess.SubprocessError, OSError, midi_render.RenderError, sp.SamplePrepError) as exc:
        if strict:
            raise InstrumentError("instrument.render_failed", str(exc)) from exc
    except (midi_tools.MidiToolsError, ValueError, TypeError, KeyError) as exc:
        raise InstrumentError("instrument.bad_field", str(exc)) from exc
    return None


def _catalog(app_dir, args):
    root = packs.pack_storage_root(app_dir)
    menu = packs.list_packs(app_dir, category=args.get("category"),
                            commercial_only=args.get("commercial_only", False),
                            installed_only=args.get("installed_only", False))
    allowed = {p["pack_id"] for p in menu}
    patches = []
    for engine, pid, path in _patches(app_dir, root):
        owner = pid.partition("/")[0]
        filtered = args.get("category") or args.get("commercial_only") or args.get("installed_only")
        if owner not in allowed and (filtered or owner in packs.PACK_CATALOG):
            continue
        patches.append(dict(engine=engine, patch_id=pid, name=path.stem))
    engines = []
    for engine in _ENGINES:
        ready = True
        if engine in _WORKERS:
            ready = bool(_worker(root, engine))
        elif engine == "fluidsynth":
            ready = bool(midi_render._find_fluidsynth() and (midi_render._find_soundfont(app_dir)
                         or any(p["engine"] == engine for p in patches)))
        if ready or not args.get("installed_only"):
            engines.append(dict(engine=engine, installed=ready, available=ready, pack_id=_WORKERS.get(engine)))
    patches.sort(key=lambda p: p["patch_id"])
    start = midi_tools._number(args, "offset", 0, 0, 2**31, integer=True)
    page = []
    size = 0
    for item in patches[start:]:
        size += len(json.dumps(item)) + 2
        if size > 18000:
            break
        page.append(item)
    end = start + len(page)
    return dict(engines=engines, native_va_presets=list(NATIVE_PRESETS), patches=page,
                patch_count=len(patches), next_offset=end if end < len(patches) else None,
                packs=menu)


def _edit(con, args):
    import main
    pid, tid = args["project_id"], args.get("track_id")
    track = main._tracks_by_id(con, pid).get(tid)
    if not track:
        raise InstrumentError("daw.not_found", f"Missing track {tid!r}")
    if track.get("kind", "midi") not in ("midi", "sampler"):
        raise InstrumentError("instrument.bad_track", "An instrument requires a MIDI or sampler track")
    if args["action"] == "assign":
        raw = args.get("instrument", args)
        if not isinstance(raw, dict) or not raw.get("engine"):
            raise InstrumentError("instrument.bad_field", "Specify an engine")
        inst = _instrument(dict(track, instrument=raw))
        if inst["engine"] == "native_va":
            _settings(inst)
        track["instrument"] = inst
        track["kind"] = "sampler" if inst["engine"] == "sampler" else "midi"
        details = dict(instrument=inst)
    else:
        raw = args.get("pad", {})
        if not isinstance(raw, dict):
            raise InstrumentError("instrument.bad_field", "Expected a pad object")
        raw = {**args, **raw}
        note = midi_tools._number(raw, "note", None, 0, 127, integer=True)
        pads = {p["note"]: p for p in midi_tools.normalize_sampler_pads(track.get("drum_pads", []))}
        pad = {**pads.get(note, {}), **{k: raw[k] for k in midi_tools.PAD_FIELDS if k in raw}}
        # A new level replaces the previous value, including a default kit's gain=1.
        if "gain_db" in raw and "gain" not in raw:
            pad.pop("gain", None)
        elif "gain" in raw and "gain_db" not in raw:
            pad.pop("gain_db", None)
        pads[note] = pad = midi_tools.validate_sampler_pad(pad, note)
        for rid in set(_pad_ids(pad)):
            if not con.execute("SELECT 1 FROM daw_records WHERE project_id=? AND section='audio_refs' AND id=?",
                               (pid, rid)).fetchone():
                raise InstrumentError("daw.not_found", f"Missing sample {rid!r}")
        track.update(kind="sampler", drum_pads=[pads[n] for n in sorted(pads)])
        if not track.get("instrument") or _instrument(track)["engine"] != "sampler":
            track["instrument"] = dict(engine="sampler", patch_id="", params={})
        details = dict(pad=pad)
    main._validate_track_record(track)
    main._put_record(con, pid, "tracks", track)
    return dict(track_id=tid, **details)


def instrument_action(app_dir: Path, con, project: dict | None, args: dict) -> dict:
    """Catalog and pack actions are project-independent. Only track edits advance revision."""
    app_dir = Path(app_dir)
    action = args.get("action")
    try:
        if action == "catalog":
            return _catalog(app_dir, args)
        if action == "install_pack":
            options = {k: args[k] for k in ("accept_license", "allow_non_commercial", "timeout_seconds") if k in args}
            return packs.install_pack(app_dir, args.get("pack_id"), **options)
        if action == "remove_pack":
            return packs.remove_pack(app_dir, args.get("pack_id"))
        import main
        pid = args.get("project_id", (project or {}).get("id"))
        if not pid or (project and project.get("id") != pid):
            raise InstrumentError("daw.bad_field", "Invalid project_id")
        if action in ("assign", "set_pad"):
            return main._project_action(con, dict(args, project_id=pid), "instrument_action", _edit)
        if action == "render_track":
            snapshot = main._load(con, pid, sections=main.SECTIONS) if con is not None else project
            tid = args.get("track_id")
            track = next((t for t in snapshot["tracks"] if t["id"] == tid), None)
            if not track:
                raise InstrumentError("daw.not_found", f"Missing track {tid!r}")
            path, engine, cached = _render(app_dir, snapshot, track, snapshot.get("clips", []),
                                           snapshot.get("notes", []), args.get("sample_rate", 48000))
            if not path:
                raise InstrumentError("instrument.empty", "No playable notes on track")
            info = backends.inspect_wav_file(path)
            return dict(track_id=tid, engine_used=engine, cached=cached, sha256=info["sha256"],
                        duration_s=info["duration_s"], relative_path=path.relative_to(app_dir).as_posix())
        raise InstrumentError("instrument.bad_action", "Unknown instrument action")
    except (midi_tools.MidiToolsError, ValueError, TypeError, KeyError) as exc:
        raise InstrumentError("instrument.bad_field", str(exc)) from exc
    except (subprocess.SubprocessError, OSError, midi_render.RenderError, sp.SamplePrepError) as exc:
        raise InstrumentError("instrument.render_failed", str(exc)) from exc


if __name__ == "__main__":
    if sys.argv[1] == "fluidsynth":
        job = Path(sys.argv[2])
        isolated = json.loads(job.read_text("utf-8"))
        output = midi_render.render_track_wav(job.parent, isolated, isolated["tracks"][0]["id"],
                                             sample_rate=int(sys.argv[3]), bit_depth=24)
        if output is None:
            raise SystemExit("FluidSynth unavailable")
        output.replace(job.parent / "output.wav")
    else:
        _python_worker(*sys.argv[1:])
