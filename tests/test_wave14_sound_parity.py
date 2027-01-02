"""Wave 14 regressions: GM instruments, loop seams, live/offline DSP parity and stem engine order."""
from array import array
from contextlib import closing
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

ROOT = Path(__file__).resolve().parents[1]
# Lets the sibling modules named on the same command line import test_backend.
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]
import arrangement_render as ar  # noqa: E402
import db  # noqa: E402
import fx_dsp  # noqa: E402
import main  # noqa: E402
import midi_io  # noqa: E402
import midi_render  # noqa: E402
import sample_prep as sp  # noqa: E402
import separation  # noqa: E402

SR = 48000
NODE = shutil.which("node")


def rms(data):
    return math.sqrt(sum(x * x for x in data) / len(data))


def db20(x):
    return 20 * math.log10(max(x, 1e-12))


def read_wav(path):
    with wave.open(str(path), "rb") as wf:
        left, right = ar._decode_pcm(wf.readframes(wf.getnframes()), wf.getsampwidth(), wf.getnchannels())
    return list(left), list(right)


class AppCase(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory()))
        (self.app / "data").mkdir()
        self.proj = dict(id="song", revision=1, bpm=120, tracks=[], clips=[], audio_refs=[], automation=[])

    def wav(self, name, left, right=None, rate=SR):
        path = f"data/{name}.wav"
        pcm = array("h", (round(32767 * x) for pair in zip(left, left if right is None else right) for x in pair))
        if sys.byteorder != "little":
            pcm.byteswap()
        with wave.open(str(self.app / path), "wb") as wf:
            wf.setparams((2, 2, rate, 0, "NONE", ""))
            wf.writeframes(pcm.tobytes())
        return path

    def track(self, tid, left, right=None, *, start=0, length=960, clip=None, **options):
        self.proj["audio_refs"].append(dict(id=tid, relative_path=self.wav(tid, left, right)))
        self.proj["tracks"].append(dict(dict(id=tid, kind="audio", gain=1), **options))
        self.proj["clips"].append(dict(dict(id=tid, track_id=tid, audio_ref_id=tid, start_tick=start,
                                            length_ticks=length), **(clip or {})))

    def mix(self, **args):
        result = ar.render_arrangement(self.app, self.proj,
                                       dict(master_gain=1, sample_rate=SR, bit_depth=24) | args)
        return read_wav(self.app / result["relative_path"])

    def each_backend(self):
        for backend in (ar._np, None) if ar._np is not None else (None,):
            with self.subTest(numpy=backend is not None), patch.object(ar, "_np", backend):
                yield


class MidiProgramTests(unittest.TestCase):
    def chunks(self, *tracks, notes=True):
        project = dict(
            bpm=120, tracks=[dict(id=str(i), kind="midi", **t) for i, t in enumerate(tracks)],
            clips=[dict(id=str(i), track_id=str(i), start_tick=0, length_ticks=960) for i in range(len(tracks))],
            notes=[dict(id=f"n{i}", clip_id=str(i), pitch=60, velocity=90, start_tick=0, length_ticks=240)
                   for i in range(len(tracks))] if notes else [])
        data = midi_io.build(project)
        out, pos = [], 14
        while pos < len(data):
            size = int.from_bytes(data[pos + 4:pos + 8], "big")
            out.append(self.events(data[pos + 8:pos + 8 + size]))
            pos += 8 + size
        return [events for events in out if any(0x90 <= e[1][0] < 0xA0 for e in events)]

    @staticmethod
    def events(body):
        tick, pos, out = 0, 0, []
        while pos < len(body):
            delta, pos = midi_io._vlq_decode(body, pos)
            tick += delta
            if body[pos] == 0xFF:
                size, end = midi_io._vlq_decode(body, pos + 2)
                end += size
            else:
                end = pos + (2 if body[pos] & 0xF0 == 0xC0 else 3)
            out.append((tick, body[pos:end]))
            pos = end
        return out

    def test_voices_select_distinct_instruments_before_the_first_note(self):
        expected = dict(pad=89, arp=80, piano=0, bass=38, strings=48, cello=42)
        tracks = self.chunks(*(dict(name=voice, voice=voice) for voice in expected))
        self.assertEqual(len(tracks), len(expected))
        for (voice, program), events in zip(expected.items(), tracks):
            with self.subTest(voice=voice):
                kinds = [(tick, e[0] & 0xF0) for tick, e in events]
                change = kinds.index((0, 0xC0))
                self.assertLess(change, kinds.index((0, 0x90)))
                self.assertEqual(events[change][1][1], program)
                self.assertEqual(events[change][1][0] & 0xF, events[kinds.index((0, 0x90))][1][0] & 0xF)

    def test_names_refine_broad_voices(self):
        for voice, name, program in (
            ("epiano", "", 4), (None, "Rhodes", 4), ("organ", "", 16), ("marimba", "", 12), ("bell", "", 14),
            (None, "Vibraphone", 11), ("pluck", "", 45), ("pad", "Cello Line", 42), ("bass", "Rolling_Bass", 38),
            ("bass", "Sub Bass", 39), ("synth_bass", "", 38), (None, "dark_strings", 48), ("drone", "", 95),
            ("warm_pad", "", 89), ("lead", "", 81), ("acid", "", 81), ("square", "", 80), ("synth", "Lead", 81),
            ("brass", "", 62), ("choir", "", 52), ("guitar", "", 29), ("piano", "Strings", 0), (None, None, 81),
        ):
            with self.subTest(voice=voice, name=name):
                self.assertEqual(midi_io.gm_program(dict(voice=voice, name=name)), program)

    def test_explicit_program_and_bank_precede_the_note(self):
        (events,) = self.chunks(dict(name="x", voice="pad", channel=3, program=7, bank_msb=1, bank_lsb=2))
        payloads = [e for tick, e in events if tick == 0 and e[0] != 0xFF]
        self.assertEqual([p[:3] for p in payloads[:4]],
                         [bytes([0xB3, 0, 1]), bytes([0xB3, 32, 2]), bytes([0xC3, 7]), bytes([0x93, 60, 90])])
        for bad in (True, 128, -1, 1.0, "7"):
            self.assertEqual(midi_io.gm_program(dict(voice="pad", program=bad)), 89)

    def test_drums_keep_their_kit_and_shared_channels_reselect(self):
        drums, one, two = self.chunks(dict(name="Kit", voice="drums", channel=9),
                                      dict(name="a", voice="cello", channel=0), dict(name="b", voice="piano", channel=0))
        self.assertFalse(any(e[0] & 0xF0 == 0xC0 for _, e in drums))
        for events, program in ((one, 42), (two, 0)):
            self.assertIn((0, bytes([0xC0, program])), events)

    def test_simultaneous_events_sort_by_dependency(self):
        on, off, meta = bytes([0x90, 60, 90]), bytes([0x80, 60, 0]), b"\xff\x03\x00"
        bank, program = bytes([0xB0, 0, 1]), bytes([0xC0, 5])
        ordered = sorted([(0, on), (0, program), (0, bank), (0, meta), (0, off)], key=midi_io._event_sort_key)
        self.assertEqual([e for _, e in ordered], [off, meta, bank, program, on])

    def test_soundfont_render_keeps_programs_and_uses_bank_lsb(self):
        app = Path(self.enterContext(TemporaryDirectory()))
        (app / "data").mkdir()
        project = dict(id="p", revision=1, bpm=120,
                       tracks=[dict(id="a", kind="midi", voice="cello"), dict(id="b", kind="midi", voice="piano", mute=True)],
                       clips=[dict(id=t, track_id=t, start_tick=0, length_ticks=960) for t in "ab"],
                       notes=[dict(id=t, clip_id=t, pitch=60, velocity=90, start_tick=0, length_ticks=240) for t in "ab"])
        calls = []

        def fluidsynth(cmd, **_):
            calls.append((cmd, Path(cmd[-1]).read_bytes()))
            return subprocess.CompletedProcess(cmd, 1, "", "stop here")

        for lsb in (None, 3):
            project["tracks"][0]["bank_lsb"] = lsb
            with (patch.object(midi_render.shutil, "which", return_value="fluidsynth"),
                  patch.object(midi_render, "_find_soundfont", return_value=app / "gm.sf2"),
                  patch.object(midi_render.subprocess, "run", side_effect=fluidsynth),
                  self.assertRaises(midi_render.RenderError)):
                midi_render.render(app, "p", 1, midi_io.build(project), project=project)
            cmd, data = calls[-1]
            self.assertIn(bytes([0xC0, 42]), data)
            self.assertEqual("synth.midi-bank-select=mma" in cmd, lsb is not None)


class LoopTests(AppCase):
    """ACE-Step style clips: a steady groove, then a song-ending fade and silence."""
    BPM, RATE = 128, 22050

    def groove(self, seconds, fade=0.0):
        out, n = [], round(seconds * self.RATE)
        start = n - round(fade * self.RATE)
        for i in range(n):
            t = i / self.RATE
            beat = t * self.BPM / 60 % 1
            x = 0.4 * math.exp(-7 * beat) * math.sin(math.tau * 60 * t) + 0.15 * math.sin(math.tau * 320 * t)
            out.append(x if i < start else x * max(0.0, 1 - (i - start) / (0.5 * fade * self.RATE)))
        return out

    def prepare(self, samples, **args):
        path = self.wav("src", samples, rate=self.RATE)
        con = self.enterContext(closing(db.connect(str(self.app / "data" / f"{len(list(self.app.rglob('*')))}.db"))))
        con.execute("INSERT INTO daw_projects VALUES ('song','Test',?,1,0,0)", (self.BPM,))
        result = sp.prepare_sample(con, main._load(con, "song"), dict(relative_path=path, name="loop") | args, self.app)
        return result, read_wav(self.app / result["relative_path"])[0]

    def test_seam_keeps_its_level_when_fades_are_also_requested(self):
        groove = self.groove(6)
        result, left = self.prepare(groove, target_bars=2, seamless_loop_ms=40, fade_in_ms=20, fade_out_ms=20)
        self.assertEqual(len(left), round(2 * 240 / self.BPM * self.RATE))
        self.assertIn("edge_fades:skipped_for_loop", result["dsp_applied"])
        self.assertFalse(any(d.startswith("fade_") for d in result["dsp_applied"]))
        window = round(0.01 * self.RATE)
        for edge, source in ((left[:window], groove[len(left):len(left) + window]),
                             (left[-window:], groove[len(left) - window:len(left)])):
            self.assertAlmostEqual(db20(rms(edge)), db20(rms(source)), delta=0.6)
        # The step across the seam is no bigger than the ones inside the loop.
        self.assertLess(abs(left[0] - left[-1]), max(abs(a - b) for a, b in zip(left, left[1:])) + 1e-4)

    def test_one_shots_still_fade_to_zero(self):
        for args in (dict(seamless_loop_ms=0), dict(seamless_loop_ms=40, role="impact")):
            result, left = self.prepare(self.groove(2), fade_in_ms=10, fade_out_ms=10, **args)
            self.assertEqual((left[0], left[-1]), (0, 0))
            self.assertIn("fade_in_ms:10.0", result["dsp_applied"])

    def test_song_ending_fade_is_cut_at_a_strong_bar(self):
        faded, clean = self.groove(15, fade=1.8), self.groove(15)
        four = round(4 * 240 / self.BPM * self.RATE)
        left, right, tail, _ = sp.extract_clean_loop_window(faded, faded, self.RATE, self.BPM, overlap_frames=200)
        self.assertEqual(len(left), four)
        self.assertEqual(left, clean[:four])
        self.assertEqual(tail, clean[four:four + 200])
        self.assertEqual(left, right)
        # Eight bars do not fit before the fade. Repeat whole bars, never silence.
        result, looped = self.prepare(faded, target_bars=8, seamless_loop_ms=40)
        self.assertEqual(len(looped), round(8 * 240 / self.BPM * self.RATE))
        self.assertIn("trim_silence", result["dsp_applied"])
        beat = four // 16
        levels = [db20(rms(looped[i:i + beat])) for i in range(0, 32 * beat, beat)]
        self.assertLess(max(levels) - min(levels), 1)
        kept, raw = self.prepare(faded, target_bars=8, seamless_loop_ms=40, trim_silence=False)
        self.assertNotIn("trim_silence", kept["dsp_applied"])
        self.assertLess(db20(rms(raw[-beat:])), -60)

    def test_trim_silence_tail_and_rests_inside_the_groove(self):
        tail = [0.5] * 1000 + [0.0005] * 5000
        left, right = sp.trim_silence_tail(tail, tail, 1000)
        self.assertEqual((len(left), len(right)), (1005, 1005))
        silence = [0.0] * 100
        self.assertEqual(len(sp.trim_silence_tail(silence, silence, 1000)[0]), 100)
        # A rest on beat four of every bar is part of the loop.
        gated = [x if t * self.BPM / 60 / self.RATE % 4 < 3 else 0 for t, x in enumerate(self.groove(7.5))]
        self.assertEqual(sp._fade_out_start(gated, gated, self.RATE, self.BPM), len(gated))

    def test_thousand_repeats_stay_on_the_grid_without_gaps(self):
        # 24 ticks at 127 BPM are 1133.86 samples, so the buffer is a fraction too short.
        self.proj["bpm"] = 127
        period = 24 / 480 * 60 / 127 * SR
        data = [0.25] * int(period)
        data[0] = 0.75
        self.track("imp", data, length=24 * 1001, clip=dict(loop_enabled=True, loop_length_ticks=24))
        left, _ = self.mix()
        hits = [i for i, x in enumerate(left) if x > 0.5]
        self.assertEqual(len(hits), 1001)
        self.assertLessEqual(max(abs(at - k * period) for k, at in enumerate(hits)), 1)
        self.assertGreater(min(left), 0.24)


class OfflineParityTests(AppCase):
    KICK = [0.8 * math.sin(math.tau * 60 * i / SR) if 0.25 <= i / SR < 0.5 else 0.0 for i in range(SR)]

    def gains(self, chain=None, key=None, **options):
        """Render a constant through the sidechain. The output is the gain itself."""
        self.proj.update(tracks=[], clips=[], audio_refs=[])
        self.track("pad", [0.25] * SR, sidechain_source_track_id="kick",
                   **({} if chain is None else {"fx_chain": chain}))
        # The key listens before its fader, so a silent kick track still ducks.
        self.track("kick", self.KICK, **dict(gain=0) | (key or {}))
        scale = 32767 * 0.25 / 32768
        return [x / (round(scale * 32768) / 32768) for x in self.mix(**options)[0]]

    def follow(self, threshold, ratio, attack, release, cap=None):
        level, out = 0.0, []
        for x in self.KICK:
            peak = abs(round(x * 32767) / 32768)
            level = peak + math.exp(-1 / ((attack if peak > level else release) * SR)) * (level - peak)
            over = max(0, db20(level) - threshold)
            out.append(10 ** (max(-over * (1 - 1 / ratio), cap or -999) / 20))
        return out

    def assertGains(self, got, want):
        self.assertLess(max(abs(db20(a) - db20(b)) for a, b in zip(got, want)), 0.01)

    def test_active_compressor_is_driven_by_the_key(self):
        params = dict(threshold=-20, ratio=4, attack=0.004, release=0.16)
        for _ in self.each_backend():
            got = self.gains([dict(type="compressor", params=params)])
            self.assertGains(got, self.follow(**params))
            self.assertLess(min(got), 10 ** (-12 / 20))

    def test_bypassed_compressors_never_duck(self):
        bypassed = dict(type="compressor", enabled=False, params=dict(threshold=-60, ratio=20))
        for chain in ([bypassed], [bypassed, dict(bypassed)]):
            self.assertGains(self.gains(chain), [1] * SR)

    def test_missing_compressor_uses_the_documented_duck(self):
        self.assertEqual((fx_dsp.DEFAULT_DUCK, fx_dsp.DEFAULT_DUCK_CAP_DB),
                         (dict(threshold=-24, ratio=4, attack=0.005, release=0.11), -6))
        want = self.follow(-24, 4, 0.005, 0.11, cap=-6)
        for _ in self.each_backend():
            for chain in (None, [dict(type="eq3")]):
                got = self.gains(chain)
                self.assertGains(got, want)
                self.assertAlmostEqual(db20(min(got)), -6, delta=0.01)

    def test_muted_key_is_silent_and_a_bypassed_slot_does_not_hide_an_active_one(self):
        self.assertGains(self.gains(key=dict(mute=True)), [1] * SR)
        params = dict(threshold=-30, ratio=2, attack=0.01, release=0.05)
        chain = [dict(type="compressor", enabled=False), dict(type="compressor", params=params)]
        self.assertGains(self.gains(chain), self.follow(**params))

    def test_duck_survives_checkpoints(self):
        whole = self.gains()
        with patch.object(ar, "CHUNK_SECONDS", 0.07):
            self.assertEqual(self.gains(), whole)

    def test_pan_law_matches_stereo_panner_node(self):
        left = [0.2 * math.sin(math.tau * 441 * i / SR) for i in range(4800)]
        right = [0.1 * math.sin(math.tau * 777 * i / SR) for i in range(4800)]
        pcm = [[round(x * 32767) / 32768 for x in side] for side in (left, right)]
        for _ in self.each_backend():
            for pan in (-1, -0.6, 0, 0.25, 1):
                self.proj.update(tracks=[], clips=[], audio_refs=[])
                self.track("a", left, right, pan=pan, length=96)
                out_l, out_r = self.mix()
                # https://webaudio.github.io/web-audio-api/#stereopanner-algorithm
                angle = (pan + 1 if pan <= 0 else pan) * math.pi / 2
                gl, gr = math.cos(angle), math.sin(angle)
                for i in range(0, 4800, 37):
                    a, b = pcm[0][i], pcm[1][i]
                    want = (a + b * gl, b * gr) if pan <= 0 else (a * gl, b + a * gr)
                    self.assertAlmostEqual(out_l[i], want[0], delta=1e-6)
                    self.assertAlmostEqual(out_r[i], want[1], delta=1e-6)

    def test_overlaps_hold_their_power_with_or_without_edge_fades(self):
        for _ in self.each_backend():
            for fade in (0, 120, 480):
                self.proj.update(tracks=[], clips=[], audio_refs=[])
                self.track("a", [0.2 * math.sin(math.tau * 400 * i / SR) for i in range(SR)],
                           clip=dict(fade_out_ticks=fade))
                self.track("b", [0.2 * math.sin(math.tau * 800 * i / SR) for i in range(SR)], start=480,
                           clip=dict(track_id="a", fade_in_ticks=fade))
                left, _ = self.mix()
                for i in range(20, 50):
                    self.assertAlmostEqual(db20(rms(left[i * 1200:(i + 1) * 1200])), db20(0.2 / math.sqrt(2)), delta=0.1)

    def test_exp_and_linear_frequency_sweeps_differ(self):
        lane = ([0, 960], [100.0, 10000.0], ["linear", "linear"])
        linear = ar._eval_track_param({"lowpass_hz": lane}, "lowpass_hz", 480, 20000)
        lane = (lane[0], lane[1], ["exp", "linear"])
        exp = ar._eval_track_param({"lowpass_hz": lane}, "lowpass_hz", 480, 20000)
        self.assertAlmostEqual(linear, 1000)
        self.assertAlmostEqual(exp, 100 + 9900 * (math.exp(1.5) - 1) / (math.exp(3) - 1))


@unittest.skipUnless(NODE, "Node.js runs the live engine")
class LiveEngineTests(AppCase):
    """Run the shipped JavaScript against the offline renderer."""
    HARNESS = """
const param = value => {
  const p = { value, events: [] };
  for (const name of ['setValueAtTime', 'linearRampToValueAtTime', 'setTargetAtTime']) {
    p[name] = (v, at, tau) => { p.events.push([name, v, at, tau]); p.value = v; };
  }
  p.cancelScheduledValues = () => {};
  return p;
};
const sources = [];
const node = extra => ({
  outputs: new Set(), connect(d) { this.outputs.add(d); return d; },
  disconnect(d) { if (d) this.outputs.delete(d); else this.outputs.clear(); }, ...extra,
});
const ctx = {
  currentTime: 0, sampleRate: 48000, state: 'running', destination: node(),
  createGain: () => node({ gain: param(1) }),
  createBiquadFilter: () => node({ frequency: param(350), Q: param(0), gain: param(0) }),
  createStereoPanner: () => node({ pan: param(0) }),
  createAnalyser: () => node(), createWaveShaper: () => node(),
  createDynamicsCompressor: () => node({ reduction: -3, threshold: {}, knee: {}, ratio: {}, attack: {}, release: {} }),
  createBufferSource() {
    const src = node({ playbackRate: param(1), start(...a) { this.started = a; }, stop(at) { this.stopped = at; } });
    sources.push(src);
    return src;
  },
};
globalThis.window = { AudioContext: function () { return ctx; } };
const { DawAudioEngine, ...engineModule } = await import(ENGINE);
const engine = new DawAudioEngine();
const out = value => console.log(JSON.stringify(value));
"""

    def node(self, body, stdin=None):
        uri = json.dumps((ROOT / "ui/audio_engine.js").as_uri())
        proc = subprocess.run([NODE, "--input-type=module", "-e", self.HARNESS.replace("ENGINE", uri) + body],
                              input=stdin, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_audio_worklet_ducks_exactly_like_the_offline_render(self):
        offline = OfflineParityTests("gains")
        offline.app, offline.proj = self.app, self.proj
        key = [round(x * 32767) / 32768 for x in offline.KICK]
        params = dict(threshold=-20, ratio=4, attack=0.004, release=0.16)
        chains = [[dict(type="compressor", params=params)], [], [dict(type="compressor", enabled=False)]]
        live = self.node("""
import { readFileSync } from 'node:fs';
const { key, chains } = JSON.parse(readFileSync(0, 'utf8'));
let Processor;
globalThis.sampleRate = 48000;
globalThis.AudioWorkletProcessor = class { port = { postMessage() {} }; };
globalThis.registerProcessor = (name, type) => { Processor = type; };
await import(ENGINE + '?worklet');
out(chains.map(chain => {
  const duck = engineModule.sidechainDuck(chain);
  if (!duck) return null;
  const p = new Processor({ processorOptions: duck });
  const gains = [];
  for (let i = 0; i < key.length; i += 128) {
    const block = new Float32Array(128);
    p.process([[Float32Array.from(key.slice(i, i + 128))]], [[block]]);
    gains.push(...block);
  }
  return gains.map(g => +(1 + g).toFixed(7));
}));
""".replace("ENGINE", json.dumps((ROOT / "ui/audio_engine.js").as_uri())), json.dumps(dict(key=key, chains=chains)))
        for chain, gains in zip(chains, live):
            rendered = offline.gains(chain)
            self.assertLess(max(abs(db20(a) - db20(b)) for a, b in zip(rendered, gains or [1] * SR)), 0.01)
        self.assertIsNone(live[2])

    def test_master_curve_and_automation_match_offline(self):
        levels = [0, 0.3, 0.84, 0.9, 1.0, -1.7, 4.0]
        lanes = [dict(points=[dict(tick=0, value=200, curve=c), dict(tick=960, value=12000)])
                 for c in ("linear", "exp", "step")]
        ticks = [0, 100, 480, 900, 960]
        live = self.node(f"""
engine.ensureCtx();
out({{
  master: {levels}.map(engineModule.masterLimit),
  curve: [...engine.masterLimiter.curve].filter((_, i) => i % 1024 === 0),
  lanes: {json.dumps(lanes)}.map(lane => {ticks}.map(t => engine._evalAutomation(lane, t, 0, true))),
}});
""")
        for x, y in zip(levels, live["master"]):
            self.assertAlmostEqual(y, ar._master_limit(x), places=12)
        for i, y in enumerate(live["curve"]):
            self.assertAlmostEqual(y, ar._master_limit((i / 8 - 1) * 8), places=6)
        for lane, values in zip(lanes, live["lanes"]):
            points = lane["points"]
            compiled = {"lowpass_hz": ([0, 960], [200.0, 12000.0], [points[0]["curve"], "linear"])}
            for tick, value in zip(ticks, values):
                self.assertAlmostEqual(value, ar._eval_track_param(compiled, "lowpass_hz", tick, 0), places=6)

    def test_overlap_windows_and_short_loops_match_offline(self):
        live = self.node("""
engine.bpm = 127;
engine.totalSteps = 400;
engine.audioBuffers.set('a', { buffer: { duration: 1133 / 48000 } });
engine.audioBuffers.set('b', { buffer: { duration: 8 } });
const tracks = [{ id: 't' }];
const clips = [
  { id: 'loop', track_id: 't', audio_ref_id: 'a', start_tick: 0, length_ticks: 24000, loop_enabled: true, loop_length_ticks: 24 },
];
engine.start(() => [], 0, () => ({ clips, tracks }));
const [loop] = sources;
engine.stop();
sources.length = 0;
engine.bpm = 120;
const pair = [0, 480].map(start_tick => ({ id: `c${start_tick}`, track_id: 't', audio_ref_id: 'b', start_tick,
  length_ticks: 960, fade_in_ticks: 480, fade_out_ticks: 480 }));
const gains = [];
const createGain = ctx.createGain;
ctx.createGain = () => { const g = createGain(); g.gain.setValueCurveAtTime = (c, at, span) => gains.push([at, span, c[32]]); return g; };
engine._scheduleAudioWindow(pair, tracks, 0, 2, t => t);
const clipGains = sources.map(s => [...s.outputs][0]).map(x => [...x.outputs][0].gain.events);
out({ loop: [loop.loopEnd, loop.playbackRate.value, sources.length], gains, clipGains });
""")
        end, rate, count = live["loop"]
        # Buffer length divided by rate is the exact period, so repeats cannot drift.
        self.assertAlmostEqual(end / rate, 24 / 480 * 60 / 127, places=12)
        self.assertEqual(count, 2)
        self.assertEqual([g[:2] for g in live["gains"]], [[0.5, 0.5], [0.5, 0.5]])
        self.assertTrue(all(abs(g[2] - math.sqrt(0.5)) < 0.001 for g in live["gains"]))
        # Only the free outer edges still carry their explicit fades.
        first, second = live["clipGains"]
        self.assertAlmostEqual(first[0][1], 0.0001)
        self.assertEqual({e[1] for e in first[1:]}, {1})
        self.assertEqual(second[0][1], 1)
        self.assertAlmostEqual(second[-1][1], 0.0001)

    def test_warm_seek_keeps_the_engine_running_and_fades_old_voices(self):
        live = self.node("""
const tracks = [{ id: 't' }], clips = [{ id: 'c', track_id: 't', audio_ref_id: 'a', start_tick: 0, length_ticks: 7680 }];
const provider = () => ({ clips, tracks });
const stopped = { ok: engine.seekWarm(4), step: engine.step, quality: engine.getMonitorQuality() };
engine.audioBuffers.set('a', { buffer: { duration: 8 } });
engine.bpm = 120;
engine.start(() => [], 0, provider);
const { timer, audioBuffers, masterGain } = engine;
const strip = engine.trackStrips.get('t');
const oldBus = [...engine._voiceBuses.audio.values()][0];
ctx.currentTime = 1;
const ok = engine.seekWarm(16, () => [], provider, { exactMidi: true });
const [before, after] = sources;
const same = engine.ctx === ctx && engine.timer === timer && engine.audioBuffers === audioBuffers
  && engine.masterGain === masterGain && engine.trackStrips.get('t') === strip && audioBuffers.size === 1;
before.onended();
const keys = engine._scheduledAudioKeys.size;
ctx.currentTime = 2;
const newBus = [...engine._voiceBuses.audio.values()][0];
engine.stop();
out({ stopped, ok, same, keys, exact: engine._exactMidi, seekFade: oldBus.gain.events, stopFade: newBus.gain.events,
  ended: [before.stopped, after.stopped], restart: after.started, playing: engine.playing, timer: engine.timer,
  modes: ['source', 'bogus'].map(q => engine.setMonitorQuality(q) && engine.getMonitorQuality()) });
""")
        self.assertEqual(live["stopped"], dict(ok=False, step=4, quality="preview"))
        self.assertTrue(live["ok"] and live["same"] and live["exact"])
        self.assertEqual(live["keys"], 1)  # The fading source must not free the new clip's key.
        self.assertEqual([e[:3] for e in live["seekFade"]], [["setValueAtTime", 1, 1], ["linearRampToValueAtTime", 0, 1.005]])
        self.assertEqual(live["stopFade"][-1][:3], ["linearRampToValueAtTime", 0, 2.004])
        self.assertEqual(live["ended"], [1.005, 2.004])
        when, offset, _ = live["restart"]
        self.assertTrue(1.005 <= when <= 1.05)
        self.assertEqual(offset, 2)
        self.assertEqual((live["playing"], live["timer"]), (False, None))
        self.assertEqual(live["modes"], ["source", "preview"])

    def test_sidechain_routing_reduction_and_insert_order(self):
        live = self.node("""
const nodes = [];
globalThis.AudioWorkletNode = class {
  constructor(_, name, options) { Object.assign(this, node({ name, options, port: { sent: [], postMessage(m) { this.sent.push(m); } } })); nodes.push(this); }
};
ctx.loaded = [];
ctx.audioWorklet = { addModule: url => { ctx.loaded.push(String(url)); return Promise.resolve(); } };
const comp = { type: 'compressor', params: { threshold: -30 } }, sat = { type: 'eq3' };
const setup = (chain, key = {}) => engine.setTrackRacks([{ id: 'pad', sidechain_source_track_id: 'kick', fx_chain: chain }, { id: 'kick', ...key }]);
engine.ensureCtx();
setup([sat, comp, sat]);
for (const id of ['pad', 'kick']) engine.trackOutput(ctx, id);
await new Promise(r => setTimeout(r));
const [pad, kick] = ['pad', 'kick'].map(id => engine.trackStrips.get(id));
const sidechainNodes = nodes.filter(n => n.name !== 'rocko-meter-processor');
const [duck] = sidechainNodes;
const listening = () => kick.autoGain.outputs.has(duck);
const first = { urls: ctx.loaded, threshold: duck.options.processorOptions.threshold, listening: listening(),
  drivesGain: duck.outputs.has(pad.sidechainGain.gain), direct: pad.sidechainGain.outputs.has(pad.autoHp),
  slots: [...engine.racks.get('pad').eqSlots.keys()], compressors: engine.racks.get('pad').getReductionDb() };
duck.port.onmessage({ data: 0.5 });
const reduction = engine.getTrackReductionDb('pad');
setup([sat, comp, sat], { mute: true });
const muted = listening();
setup([{ ...comp, enabled: false }]);
const bypassed = listening();
setup([]);
out({ first, reduction, muted, bypassed, missing: listening(), config: duck.port.sent.at(-1), count: sidechainNodes.length });
""")
        first = live["first"]
        self.assertTrue(any(u.endswith("ui/audio_engine.js") for u in first["urls"]))
        self.assertEqual((first["threshold"], first["listening"], first["drivesGain"]), (-30, True, True))
        self.assertEqual((first["direct"], first["slots"], first["compressors"]), (False, [0, 2], 0))
        self.assertAlmostEqual(live["reduction"], db20(0.5))
        self.assertEqual((live["muted"], live["bypassed"], live["missing"], live["count"]), (False, False, True, 1))
        self.assertEqual(live["config"], dict(threshold=-24, ratio=4, attack=0.005, release=0.11, cap=-6))

    def test_metered_fallback_follows_the_same_contract(self):
        live = self.node("""
let level = 1;
engine.getTrackMeter = () => ({ l: level, r: 0 });
const setup = chain => engine.setTrackRacks([{ id: 'pad', sidechain_source_track_id: 'kick', ...(chain && { fx_chain: chain }) }, { id: 'kick' }]);
const result = [];
engine.ensureCtx();
for (const chain of [null, [{ type: 'compressor', enabled: false }], [{ type: 'compressor', params: { threshold: -20, ratio: 2 } }]]) {
  setup(chain);
  engine.trackOutput(ctx, 'pad');
  engine.start(() => []);
  ctx.currentTime += 1;
  result.push([engine.getTrackReductionDb('pad'), engine.trackStrips.get('pad').sidechainGain.gain.value, Boolean(engine._duckTimer)]);
  engine.stop();
  ctx.currentTime += 3;
}
out([...result, engine.getTrackReductionDb('pad'), engine._duckTimer]);
""")
        for (reduction, gain, polling), want in zip(live, (-6, 0, -10)):
            self.assertAlmostEqual(reduction, want, delta=0.01)
            self.assertAlmostEqual(db20(gain), want, delta=0.01)
            self.assertEqual(polling, want != 0)
        self.assertAlmostEqual(live[3], 0, delta=0.01)
        self.assertIsNone(live[4])


class SeparationTests(AppCase):
    def run_auto(self, outcomes):
        calls = []

        def cli(app, mode, *args, **kwargs):
            calls.append(mode)
            raise separation.SeparationError("separation.engine_failed", "failed")

        con = self.enterContext(closing(db.connect(str(self.app / "data" / "s.db"))))
        con.execute("INSERT INTO daw_projects VALUES ('song','Test',120,1,0,0)")
        path = self.wav("src", [0.2 * math.sin(i / 9) for i in range(8000)], rate=8000)
        with (patch.object(separation, "_run_cli", side_effect=cli),
              patch.object(separation, "_find_cli", side_effect=lambda app, exe: str(app / exe))):
            result = separation.separate_audio(self.app, con, main._load(con, "song"),
                                               dict(relative_path=path, quality="auto"), **outcomes)
        return calls, result

    def test_auto_tries_htdemucs_before_roformer(self):
        calls, result = self.run_auto({})
        self.assertEqual(calls, ["studio_htdemucs", "premium_roformer"])
        self.assertEqual(result["separator_used"], "instant_dsp")

    def test_htdemucs_gets_a_portable_torch_home(self):
        shared, models, portable = (self.app / name for name in ("torch", "models", "portable"))
        for path in (shared, models / "torch/hub/checkpoints", portable):
            path.mkdir(parents=True)
        (models / "torch/hub/checkpoints/955717e8-8726e21a.th").touch()
        with patch.object(separation, "_SHARED_STATE", self.app / "none"):
            with patch.dict(os.environ, TORCH_HOME=str(shared), AR_MODEL_ROOT=str(models)):
                self.assertEqual(separation._torch_home(self.app, {}), models / "torch")
            with patch.dict(os.environ, TORCH_HOME=str(shared), AR_MODEL_ROOT=""):
                self.assertEqual(separation._torch_home(self.app, {}), shared)
                with patch.object(separation.backends, "is_c_drive_path", side_effect=lambda p: Path(p) == shared):
                    local = separation._torch_home(self.app, {})
                self.assertEqual(local, self.app / "data/runtime/.tmp/torch")
                self.assertTrue(local.is_dir())

    def test_htdemucs_command_sets_torch_home_and_leaves_the_device_to_demucs(self):
        work = self.app / "work"
        work.mkdir()
        env, seen = {}, {}

        def run(cmd, **kwargs):
            seen.update(cmd=cmd, env=dict(kwargs["env"]))
            return subprocess.CompletedProcess(cmd, 1, "", "no")

        with (patch.object(separation, "_SHARED_STATE", self.app / "none"),
              patch.dict(os.environ, TORCH_HOME="", AR_MODEL_ROOT=""),
              patch.object(subprocess, "run", side_effect=run), self.assertRaises(separation.SeparationError)):
            separation._run_cli(self.app, "studio_htdemucs", "demucs", self.app / "a.wav", work, env,
                                separation.time.monotonic() + 60, auto=False)
        self.assertEqual(seen["cmd"][:3], ["demucs", "-n", "htdemucs"])
        self.assertNotIn("-d", seen["cmd"])
        self.assertEqual(Path(seen["env"]["TORCH_HOME"]), self.app / "data/runtime/.tmp/torch")


class SamplePrepGuardrailTests(AppCase):
    def _prep(self, args):
        con = self.enterContext(closing(db.connect(str(self.app / "data" / f"sp_{len(list(self.app.rglob('*.db')))}.db"))))
        con.execute("INSERT INTO daw_projects VALUES ('song','Test',128,1,0,0)")
        res = sp.prepare_sample(con, main._load(con, "song"), args, self.app)
        return res, read_wav(self.app / res["relative_path"])[0]

    def test_varispeed_warning_and_bleed_gain_cap(self):
        # Tiny -44 dBFS neural bleed signal must NEVER be normalized +40 dB to -3 dBFS, even across TWO passes!
        sr = 22050
        bleed = [0.009 * math.sin(math.tau * 440 * i / sr) for i in range(sr * 2)]
        path = self.wav("bleed", bleed, rate=sr)
        con = self.enterContext(closing(db.connect(str(self.app / "data" / "sp_two_pass.db"))))
        con.execute("INSERT INTO daw_projects VALUES ('song','Test',128,1,0,0)")
        res = sp.prepare_sample(con, main._load(con, "song"), dict(
            relative_path=path, name="bleed_norm", bpm=128, target_bars=1,
            pitch_semitones=2.0, normalize_peak_db=-3.0,
        ), self.app)
        out = read_wav(self.app / res["relative_path"])[0]
        self.assertIn("warning:varispeed_tempo_shifted", res["dsp_applied"])
        self.assertIn("warning:bleed_gain_capped", res["dsp_applied"])
        self.assertLess(db20(max(abs(x) for x in out)), -24.0)

        # Second pass on the already-capped audio_ref_id must NOT gain more or drop either warning!
        res_pass2 = sp.prepare_sample(con, main._load(con, "song"), dict(
            audio_ref_id=res["audio_ref_id"], name="bleed_pass2", bpm=128, target_bars=1,
            normalize_peak_db=-3.0,
        ), self.app)
        out2_bleed = read_wav(self.app / res_pass2["relative_path"])[0]
        self.assertIn("warning:varispeed_tempo_shifted", res_pass2["dsp_applied"])
        self.assertIn("warning:bleed_gain_capped", res_pass2["dsp_applied"])
        self.assertLess(db20(max(abs(x) for x in out2_bleed)), -24.0)

        # Clean full-level stem (-12 dBFS RMS) normalizes normally without bleed cap.
        clean = [0.35 * math.sin(math.tau * 220 * i / sr) for i in range(sr * 2)]
        cpath = self.wav("clean", clean, rate=sr)
        res2, out2 = self._prep(dict(
            relative_path=cpath, name="clean_norm", bpm=128, target_bars=1,
            pitch_semitones=0.0, normalize_peak_db=-3.0,
        ))
        self.assertNotIn("warning:varispeed_tempo_shifted", res2["dsp_applied"])
        self.assertNotIn("warning:bleed_gain_capped", res2["dsp_applied"])
        self.assertAlmostEqual(db20(max(abs(x) for x in out2)), -3.0, delta=0.25)

    def test_upgraded_dark_drone_and_acid_ostinato_evolve_in_key(self):
        # 4-bar evolving acid_ostinato differs between bar 1 and bar 3, has zero clipping, and smooth note releases!
        _, acid = self._prep(dict(
            synth_preset="acid_ostinato", bpm=128, target_bars=4, root="F", scale="phrygian",
            seed=42, sample_rate=44100, seamless_loop_ms=40,
        ))
        bar_len = len(acid) // 4
        diff_1_3 = sum(abs(a - b) for a, b in zip(acid[:bar_len], acid[2 * bar_len:3 * bar_len])) / bar_len
        self.assertGreater(diff_1_3, 0.01)
        self.assertLess(db20(max(abs(x) for x in acid)), -1.0, "acid_ostinato must not clip")
        hp_acid = sp._apply_biquad(acid, "highpass", 1500.0, 0.707, 44100)
        step_s = (60.0 / 128.0) / 4.0
        # Check note-end release boundaries on accented steps (1.25 steps long -> e.g. step 0, 6, 12, 16, 19, 38)
        for st in (0, 6, 12, 16, 19, 38):
            end_i = int(round(st * step_s * 44100)) + int(round(step_s * 1.25 * 44100))
            end_pk = max(abs(x) for x in hp_acid[max(0, end_i - 48):min(len(hp_acid), end_i + 48)])
            self.assertLess(db20(end_pk), -55.0, f"acid_ostinato clicked at step {st} end ({db20(end_pk):.1f} dBFS)")

        # 4-bar dark_drone has brooding low-end AND stays mono-coherent below 150 Hz (zero phase cancellation!)
        res_d, _ = self._prep(dict(
            synth_preset="dark_drone", bpm=128, target_bars=4, root="F", scale="phrygian",
            seed=42, sample_rate=44100, seamless_loop_ms=40,
        ))
        dl, dr = read_wav(self.app / res_d["relative_path"])
        self.assertGreater(db20(rms(dl)), -28.0)
        lp_l = sp._apply_biquad(dl, "lowpass", 150.0, 0.707, 44100)
        lp_r = sp._apply_biquad(dr, "lowpass", 150.0, 0.707, 44100)
        mono_lp = [0.5 * (a + b) for a, b in zip(lp_l, lp_r)]
        mono_loss_db = db20(rms(lp_l)) - db20(rms(mono_lp))
        self.assertLess(mono_loss_db, 0.8, f"dark_drone low-end lost {mono_loss_db:.2f} dB in mono")

        # Placing a loopable synth preset on a track without explicit seamless_loop_ms defaults to 40ms wrap (no seam click).
        con = self.enterContext(closing(db.connect(str(self.app / "data" / "sp_place.db"))))
        con.execute("INSERT INTO daw_projects VALUES ('song','Test',128,1,0,0)")
        con.execute("INSERT INTO daw_records VALUES ('song','tracks','t1','{\"id\":\"t1\",\"name\":\"Drone\",\"kind\":\"audio\",\"gain\":0.7}')")
        placed = sp.prepare_sample(con, main._load(con, "song"), dict(
            synth_preset="dark_drone", bpm=128, target_bars=2, root="F", scale="phrygian",
            place_on_track_id="t1",
        ), self.app)
        self.assertIn("loop_xfade:40.0ms", placed["dsp_applied"])


if __name__ == "__main__":
    unittest.main()
