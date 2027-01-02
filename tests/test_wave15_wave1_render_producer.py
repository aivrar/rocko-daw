"""Render, stem, producer and ACE-Step contracts of v1.6.0 Wave 1 (Track 1B)."""
from __future__ import annotations

from array import array
from contextlib import closing
import io
from itertools import count
import json
import math
import os
from pathlib import Path
import random
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

from test_backend import call, main, make_context
import arrangement_plan
import arrangement_render as ar
import audio_meter
import backends
import bounce
import db
import fx
import fx_dsp
import producer

SR = 48000
CEILING = 10 ** (-1 / 20)


def db_fs(value):
    return 20 * math.log10(max(1e-12, value))


def sine(freq, seconds=0.5, amp=0.2, rate=SR, phase=0.0):
    return [amp * math.sin(math.tau * freq * i / rate + phase) for i in range(round(seconds * rate))]


def level(samples, freq, rate=SR):
    """Amplitude of one frequency, measured under a Hann window."""
    n = len(samples)
    re = im = 0.0
    for i, x in enumerate(samples):
        weight = x * (1 - math.cos(math.tau * i / n))
        re += weight * math.cos(math.tau * freq * i / rate)
        im += weight * math.sin(math.tau * freq * i / rate)
    return 2 * math.hypot(re, im) / n


def peak(samples):
    return max(map(abs, samples))


def read_wav(path):
    """Return (format tag, bits, left, right). The wave module cannot read float files."""
    raw = Path(path).read_bytes()
    pos, fmt = 12, None
    while True:
        name, size = struct.unpack_from("<4sI", raw, pos)
        if name == b"fmt ":
            fmt = struct.unpack_from("<HHIIHH", raw, pos + 8)
        if name == b"data":
            body = raw[pos + 8:pos + 8 + size]
            break
        pos += 8 + size + size % 2
    if fmt[0] == 3:
        values = struct.unpack(f"<{len(body) // 4}f", body)
        return fmt[0], fmt[5], values[::2], values[1::2]
    return fmt[0], fmt[5], *map(list, ar._decode_pcm(body, fmt[5] // 8, 2))


class RenderCase(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory()))
        (self.app / "data").mkdir()
        self.proj = {"id": "song", "revision": 1, "bpm": 120, "tracks": [], "clips": [], "notes": [],
                     "audio_refs": [], "automation": []}

    def wav(self, name, data, channels=1, rate=SR):
        path = f"data/{name}.wav"
        with wave.open(str(self.app / path), "wb") as wf:
            wf.setparams((channels, 2, rate, 0, "NONE", ""))
            wf.writeframes(array("h", [max(-32768, min(32767, round(32768 * x))) for x in data]).tobytes())
        return path

    def source(self, tid, data, *, rate=SR, clip=None, **track):
        self.proj["audio_refs"].append({"id": tid, "relative_path": self.wav(tid, data, rate=rate)})
        self.proj["tracks"].append({"id": tid, "kind": "audio", "gain": 1, **track})
        self.proj["clips"].append({"id": tid, "track_id": tid, "audio_ref_id": tid, "length_ticks": 480, **(clip or {})})

    def render(self, **args):
        return ar.render_arrangement(self.app, self.proj, {"master_gain": 1, "sample_rate": SR, **args})

    def mix(self, **args):
        """Render without the master limiter, as exact floats."""
        args = {"bypass_master_limiter": True, "bit_depth": 32, **args}
        return read_wav(self.app / self.render(**args)["relative_path"])[2:]

    def meter(self, result):
        return audio_meter.analyze_wav(self.app, {"wav_path": result["relative_path"]})


def stress_signals():
    n = SR // 2
    rng = random.Random(4)
    return {
        "nyquist": [(-1.0) ** i for i in range(n)],
        "quarter rate": [math.sin(math.pi / 2 * i + math.pi / 4) for i in range(n)],
        "half band": [math.sin(math.tau * 11000 * i / SR + 0.3) for i in range(n)],
        "square": [1.0 if i // 24 % 2 else -1.0 for i in range(n)],
        "impulses": [1.0 if i % 5000 == 2500 else 0.0 for i in range(n)],
        "step": [float(i >= n // 3) for i in range(n)],
        "starts and ends loud": [1.0] * n,
        "multi-sine": [sum(math.sin(math.tau * f * i / SR + f) for f in (55, 440, 3100, 9700, 17000, 21000)) / 6
                       for i in range(n)],
        "noise": [rng.uniform(-1, 1) for _ in range(n)],
    }


class MasterStageTests(RenderCase):
    def test_true_peak_ceiling_on_stress_signals(self):
        self.source("hot", [0.0] * 2, clip={"gain_db": 12})
        for name, signal in stress_signals().items():
            self.wav("hot", signal)
            for depth in (16, 24):
                with self.subTest(signal=name, depth=depth):
                    result = self.render(bit_depth=depth)
                    measured = self.meter(result)["true_peak_dbtp"]
                    self.assertLessEqual(measured, -1.0)
                    self.assertGreater(measured, -1.3)  # Limited to the ceiling, not simply turned down.
                    self.assertGreater(result["pre_limiter_overload_samples"], 0)
        self.assertLessEqual(self.meter(self.render(true_peak_ceiling_dbtp=-6))["true_peak_dbtp"], -6.0)
        for bad in (1, -60, "loud", True, math.nan):
            with self.assertRaises(ar.ArrangementRenderError) as error:
                self.render(true_peak_ceiling_dbtp=bad)
            self.assertEqual(error.exception.code, "render.bad_field")

    def test_lookahead_acts_only_around_the_peak(self):
        data = sine(1000)
        data[SR // 4] = 1.0
        self.source("t", data, clip={"gain_db": 6})
        dry, limited = self.mix()[0], self.mix(bypass_master_limiter=False)[0]
        reach = round(0.0065 * SR)
        self.assertEqual(dry[:SR // 4 - reach], limited[:SR // 4 - reach])
        self.assertLessEqual(peak(limited), CEILING)
        # The gain is already down just before the peak, and it is fully back 0.25 s later.
        before = slice(SR // 4 - 40, SR // 4 - 8)
        self.assertLess(peak(limited[before]), 0.6 * peak(dry[before]))
        self.assertLess(max(abs(a - b) for a, b in zip(dry[SR // 2 - 480:], limited[SR // 2 - 480:])), 1e-3)
        # A hard-panned hit leaves the other side alone.
        self.proj["tracks"][0]["pan"] = 1
        self.source("quiet", sine(440), pan=-1)
        self.assertEqual(self.mix()[0], self.mix(bypass_master_limiter=False)[0])

    def test_limiter_does_not_depend_on_backend_chunks_or_steps(self):
        self.source("t", [x + y for x, y in zip(sine(70, amp=0.6), sine(3000, amp=0.4))], clip={"gain_db": 6})
        args = {"target_lufs": -9, "start_seconds": 0.1}
        for depth in (16, 24):
            whole = self.render(bit_depth=depth, **args)
            self.assertLessEqual(self.meter(whole)["true_peak_dbtp"], -1.0)
            for backend in (ar._np, None):
                with self.subTest(depth=depth, backend=backend and "numpy"), patch.object(ar, "_np", backend), \
                        patch.object(ar, "CHUNK_SECONDS", 0.07), patch.object(ar, "time") as clock:
                    self.assertEqual(self.render(bit_depth=depth, **args)["sha256"], whole["sha256"])
                    clock.monotonic.side_effect = count()
                    job = self.render(bit_depth=depth, max_wall_seconds=0.2, **args)
                    progress = [job["progress_pct"]]
                    while not job["done"]:
                        job = ar.render_arrangement(self.app, self.proj, {"job_id": job["job_id"], "max_wall_seconds": 0.2})
                        progress.append(job["progress_pct"])
                    self.assertEqual(job["sha256"], whole["sha256"])
                    self.assertEqual(progress, sorted(set(progress)))
                    self.assertGreater(len(progress), 8)
        self.assertEqual(list((self.app / "data/renders/.jobs").iterdir()), [])

    def test_loudness_target(self):
        self.source("t", sine(997, seconds=2, amp=0.1), clip={"length_ticks": 1920})
        for target in (-30, -14):
            result = self.render(target_lufs=target, bit_depth=24)
            self.assertAlmostEqual(self.meter(result)["integrated_lufs"], target, delta=0.05)
        self.assertGreater(result["lufs_gain_db"], 0)
        # A target the peaks cannot reach gives way to the ceiling.
        self.assertLessEqual(self.meter(self.render(target_lufs=-5))["true_peak_dbtp"], -1.0)
        self.wav("t", [0.0] * SR)
        self.assertFalse(any(self.mix(target_lufs=-14)[0]))

    def test_tpdf_dither_only_on_16_bit(self):
        # Two fifths of one 16-bit step vanish without dither and survive under its noise.
        self.source("t", sine(1000, seconds=1, amp=0.5), gain=0.8 / 32768, clip={"length_ticks": 960})
        plain = read_wav(self.app / self.render(dither=False)["relative_path"])[2]
        self.assertFalse(any(plain))
        result = self.render()
        left, right = read_wav(self.app / result["relative_path"])[2:]
        self.assertAlmostEqual(level(left, 1000) * 32768, 0.4, delta=0.03)
        error = [x * 32768 - y for x, y in zip(left, sine(1000, seconds=1, amp=0.4))]
        self.assertAlmostEqual(sum(error) / len(error), 0, delta=0.01)
        # TPDF dither and rounding add a quarter of a squared step, wherever the signal is.
        loud = [e for i, e in enumerate(error) if i % 48 in range(9, 16)]
        for part in (error, loud):
            self.assertAlmostEqual(sum(e * e for e in part) / len(part), 0.25, delta=0.02)
        self.assertEqual(left, right)
        self.assertEqual(self.render()["sha256"], result["sha256"])
        self.assertEqual(self.render(bit_depth=24)["sha256"], self.render(bit_depth=24, dither=False)["sha256"])
        # Digital silence and untouched 16-bit audio stay exact.
        self.proj["tracks"][0]["gain"] = 1
        self.assertEqual(self.render()["sha256"], self.render(dither=False)["sha256"])
        with self.assertRaises(ar.ArrangementRenderError):
            self.render(dither="yes")

    def test_float_wav_keeps_overs_and_declares_its_format(self):
        self.source("t", sine(500, amp=0.9), clip={"gain_db": 6})
        result = self.render(bit_depth=32, bypass_master_limiter=True)
        self.assertEqual((result["bit_depth"], result["sample_width"]), (32, 4))
        tag, bits, left, _ = read_wav(self.app / result["relative_path"])
        self.assertEqual((tag, bits, len(left)), (3, 32, SR // 2))
        self.assertAlmostEqual(peak(left), 0.9 * 10 ** (6 / 20), delta=0.001)
        raw = (self.app / result["relative_path"]).read_bytes()
        self.assertEqual(struct.unpack_from("<I", raw, 4)[0], len(raw) - 8)
        self.assertEqual(result["bytes"], len(raw))
        self.assertEqual(raw[38:42] + struct.pack("<I", SR // 2), b"fact" + raw[46:50])
        with patch.object(ar, "_np", None), patch.object(ar, "CHUNK_SECONDS", 0.1):
            self.assertEqual(self.render(bit_depth=32, bypass_master_limiter=True)["sha256"], result["sha256"])
        self.assertLessEqual(peak(self.mix(bypass_master_limiter=False)[0]), CEILING)
        for args in ({"bit_depth": 32, "format": "flac"}, {"bit_depth": 20}):
            with self.assertRaises(ar.ArrangementRenderError) as error:
                self.render(**args)
            self.assertEqual(error.exception.code, "render.bad_field")

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is not installed")
    def test_24_bit_flac_is_lossless(self):
        self.source("t", [x + y for x, y in zip(sine(440, amp=0.01), sine(5000, amp=0.3))], gain=0.777)
        reference = self.render(bit_depth=24)
        self.assertEqual(reference["bit_depth"], 24)
        pcm = (self.app / reference["relative_path"]).read_bytes()[44:]
        self.assertGreater(len(set(pcm[::6])), 200)  # The lowest byte carries signal.

        def decoded(result):
            path = self.app / result["relative_path"]
            self.assertEqual((path.suffix, result["bit_depth"], result["sample_width"]), (".flac", 24, 3))
            probe = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(path)], capture_output=True, text=True)
            self.assertIn("24 bit", probe.stderr)
            return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "s24le", "-"],
                                  capture_output=True, check=True).stdout

        self.assertEqual(decoded(self.render(bit_depth=24, format="flac")), pcm)
        job = self.render(bit_depth=24, format="flac", max_wall_seconds=60, output_name="job")
        self.assertTrue(job["done"])
        self.assertEqual(decoded(job), pcm)


class InstrumentTests(RenderCase):
    def pads(self, *pads, hits, length=480):
        self.proj.update(
            tracks=[dict(id="rack", kind="sampler", gain=1, drum_pads=list(pads))],
            clips=[dict(id="c", track_id="rack", start_tick=0, length_ticks=length)],
            notes=[dict(clip_id="c", pitch=pitch, velocity=127, start_tick=tick, length_ticks=60) for pitch, tick in hits])

    def test_pad_gain_and_equal_power_pan(self):
        self.proj["audio_refs"] = [dict(id="a", relative_path=self.wav("a", [0.25] * 4800)),
                                   dict(id="st", relative_path=self.wav("st", [0.25, -0.125] * 4800, channels=2))]
        for backend in (ar._np, None):
            with patch.object(ar, "_np", backend):
                for pan in (-1, -0.5, 0, 0.5, 1):
                    self.pads(dict(note=36, audio_ref_id="a", gain=0.5, pan=pan), hits=[(36, 0)])
                    left, right = self.mix()
                    angle = (pan + 1) * math.pi / 4
                    self.assertAlmostEqual(left[100], 0.125 * math.sqrt(2) * math.cos(angle), delta=1e-6)
                    self.assertAlmostEqual(right[100], 0.125 * math.sqrt(2) * math.sin(angle), delta=1e-6)
                # A stereo sample folds toward its side and keeps both channels.
                self.pads(dict(note=36, audio_ref_id="st", pan=1), hits=[(36, 0)])
                left, right = self.mix()
                self.assertAlmostEqual(left[100], 0, delta=1e-6)
                self.assertAlmostEqual(right[100], 0.125, delta=1e-6)
                # Defaults match an old rack, and a drum voice without a sample follows the same controls.
                self.pads(dict(note=36, audio_ref_id="a"), dict(note=38, gain=0), dict(note=40, pan=-1),
                          hits=[(36, 0), (38, 120), (40, 240)])
                left, right = self.mix()
                self.assertEqual((left[100], right[100]), (0.25, 0.25))
                self.assertFalse(any(left[6000:12000]))
                self.assertGreater(peak(left[12000:18000]), 0.01)
                self.assertLess(peak(right[12000:18000]), 1e-9)

    def test_pad_pitch_is_varispeed(self):
        self.proj["audio_refs"] = [dict(id="a", relative_path=self.wav("a", sine(400, seconds=0.2)))]
        for semitones, ratio in ((12, 2), (-12, 0.5), (7, 2 ** (7 / 12))):
            self.pads(dict(note=60, audio_ref_id="a", pitch_semitones=semitones), hits=[(60, 0)])
            left, _ = self.mix()
            end = max(i for i, x in enumerate(left) if abs(x) > 1e-4)
            self.assertAlmostEqual(end / SR, min(0.5, 0.2 / ratio), delta=0.002)
            self.assertAlmostEqual(level(left[480:4320], 400 * ratio), 0.2, delta=0.004)

    def test_closed_hat_chokes_open_hat(self):
        self.proj["audio_refs"] = [dict(id="open", relative_path=self.wav("open", [0.2] * SR)),
                                   dict(id="closed", relative_path=self.wav("closed", [0.1] * 960))]
        rack = (dict(note=46, audio_ref_id="open", choke_group="hats"), dict(note=42, audio_ref_id="closed", choke_group="hats"))
        hits = [(46, 0), (42, 120), (46, 240), (36, 300)]
        for backend in (ar._np, None):
            with patch.object(ar, "_np", backend), patch.object(ar, "CHUNK_SECONDS", 0.11):
                self.pads(*rack, dict(note=36, audio_ref_id="closed"), hits=hits)
                left, _ = self.mix()
                self.assertAlmostEqual(left[5999], 0.2, delta=1e-4)
                self.assertAlmostEqual(left[6000 + 500], 0.1, delta=1e-4)  # The open hat is gone within 5 ms.
                self.assertFalse(any(left[6960:12000]))
                self.assertAlmostEqual(left[16000], 0.2, delta=1e-4)  # Another group leaves the next one ringing.
                self.assertLess(max(abs(a - b) for a, b in zip(left[5990:6300], left[5991:6301])), 0.11)  # No click.
                # The start of a slice knows about earlier chokes.
                self.assertFalse(any(self.mix(start_seconds=0.15, end_seconds=0.24)[0]))
                self.pads(*(dict(p, choke_group=None) for p in rack), hits=hits[:2])
                self.assertAlmostEqual(self.mix()[0][8000], 0.2, delta=1e-4)

    def midi_track(self, **track):
        self.proj["tracks"].append(dict(dict(id="m", kind="midi", voice="piano", gain=0.5), **track))
        self.proj["clips"].append(dict(id="mc", track_id="m", start_tick=0, length_ticks=480))
        self.proj["notes"].append(dict(id="n", clip_id="mc", pitch=60, velocity=100, start_tick=0, length_ticks=240))

    def test_fluidsynth_audio_runs_through_the_whole_channel(self):
        calls = []
        instrument = self.wav("instrument", sine(440, seconds=0.6, amp=0.3))

        def play(app_dir, project, track_id, **options):
            calls.append((track_id, options, [t["id"] for t in project["tracks"]], [n["id"] for n in project["notes"]]))
            return app_dir / instrument

        channel = dict(pan=-0.4, output_bus_id="bus", sends=[dict(bus_id="aux", level=0.5)],
                       fx_chain=[dict(type="lowpass", params=dict(frequency=600)),
                                 dict(type="saturator", params=dict(drive=3))])
        groups = [dict(id="bus", kind="bus", gain=0.7, fx_chain=[dict(type="eq3", params=dict(low_gain=-6))]),
                  dict(id="aux", kind="aux", fx_chain=[dict(type="delay", params=dict(delay_time=0.05))])]
        lane = dict(param="gain_db", points=[dict(tick=0, value=-9), dict(tick=480, value=0)])
        self.midi_track(**channel)
        self.proj["tracks"] += [*groups, dict(id="other", kind="midi")]
        self.proj["automation"] = [dict(lane, track_id="m")]
        with patch.object(ar.midi_render, "render_track_wav", play, create=True), \
                patch.object(ar, "_mix_midi_chunk", side_effect=AssertionError("oscillators played")):
            mixed = self.mix(strict_midi_engine=True)
            job = self.render(max_wall_seconds=60)
            self.assertTrue(job["done"])
        self.assertEqual(calls[0], ("m", dict(sample_rate=SR, bit_depth=24), ["m"], ["n"]))
        # The same audio on an audio track must give the same mix.
        self.proj.update(tracks=[dict(id="m", kind="audio", gain=0.5, **channel), *groups], notes=[],
                         clips=[dict(id="mc", track_id="m", audio_ref_id="i", length_ticks=576)],
                         audio_refs=[dict(id="i", relative_path=instrument)])
        reference = self.mix(end_seconds=0.5)
        self.assertEqual(mixed, reference)
        self.assertGreater(peak(mixed[0]), peak(mixed[1]))

    def test_strict_engine_and_fallback(self):
        self.midi_track()
        unavailable = [patch.object(ar.midi_render, "render_track_wav", return_value=None, create=True),
                       patch.object(ar.midi_render, "render_track_wav", create=True,
                                    side_effect=ar.midi_render.RenderError("fluidsynth.failed", "crashed"))]
        for engine in unavailable:
            with engine:
                self.assertGreater(peak(self.mix()[0]), 0.01)
                with self.assertRaises(ar.ArrangementRenderError) as error:
                    self.render(strict_midi_engine=True)
                self.assertEqual(error.exception.code, "engine.required")
        # A track without audible notes needs no engine.
        self.source("a", sine(300))
        self.proj["clips"][0]["muted"] = True
        with unavailable[0]:
            self.render(strict_midi_engine=True)

    def test_fallback_voices_are_rich_and_band_limited(self):
        self.midi_track(gain=1)
        tone = 440 * 2 ** ((93 - 69) / 12)
        prints = {}
        with patch.object(ar.midi_render, "render_track_wav", return_value=None, create=True):
            for voice in ("piano", "bass", "pad", "synth", "arp", "strings"):
                with self.subTest(voice=voice):
                    self.proj["tracks"][0]["voice"] = voice
                    self.proj["notes"][0].update(pitch=45, length_ticks=400)
                    left, _ = self.mix()
                    body = left[2400:12000]
                    root = 110 * (0.5 if voice == "bass" else 1)
                    # A sine or three-sine tone has nothing at the fifth and seventh harmonics.
                    overtones = [level(body, root * k) / level(body, root) for k in (3, 5, 7)]
                    self.assertTrue(all(db_fs(x) > -50 for x in overtones), overtones)
                    prints[voice] = tuple(round(x, 3) for x in overtones)
                    # A naive saw at 1760 Hz folds harmonics 20 to 26 onto 12.8 to 2.2 kHz, only 28 dB down.
                    self.proj["notes"][0]["pitch"] = 93
                    body = self.mix()[0][2400:7200]
                    folded = max(level(body, SR - tone * k) for k in range(20, 27))
                    self.assertLess(db_fs(folded / level(body, tone)), -45)
        self.assertEqual(len(set(prints.values())), 6)


class TimelineTests(RenderCase):
    def tempo(self, *points):
        self.proj["meta"] = [{"id": "timeline", "tempo_map": [dict(tick=t, bpm=b, curve=c) for t, b, c in points]}]

    def test_resampling_has_no_images(self):
        self.source("t", sine(10000, rate=44100, amp=0.5), rate=44100)
        left = self.mix()[0][2400:21600]
        self.assertAlmostEqual(level(left, 10000), 0.5, delta=0.005)
        # Linear interpolation put the 34.1 kHz image at 13.9 kHz, 21 dB below the tone.
        self.assertLess(db_fs(level(left, 13900) / 0.5), -75)
        residue = [x - 0.5 * math.sin(math.tau * 10000 * (i + 2400) / SR) for i, x in enumerate(left)]
        self.assertLess(db_fs(peak(residue)), -50)
        # Every page seam matches one continuous conversion, in both directions.
        for reverse in (False, True):
            self.proj["clips"][0]["reverse"] = reverse
            whole = self.mix()[0]
            with patch.object(ar, "_WINDOW_FRAMES", 777):
                self.assertEqual(self.mix()[0], whole)

    def test_constant_tempo_map_is_bit_identical(self):
        self.source("t", sine(300), clip=dict(start_tick=37, loop_enabled=True, loop_length_ticks=101, fade_in_ticks=50))
        self.proj["automation"] = [dict(track_id="t", param="lowpass_hz", points=[dict(tick=0, value=400), dict(tick=480, value=9000)]),
                                   dict(track_id="t", param="sidechain_depth", points=[dict(tick=0, value=0.8)])]
        plain = self.render()["sha256"]
        self.tempo((0, 120, "step"), (960, 120, "linear"))
        self.assertEqual(self.render()["sha256"], plain)
        with patch.object(ar, "timemap", None):
            self.assertEqual(self.render()["sha256"], plain)

    def test_tempo_change_places_clips_loops_notes_and_automation(self):
        # Beat one lasts 0.5 s at 120 BPM. Every later beat lasts 1 s at 60 BPM.
        self.tempo((0, 120, "step"), (480, 60, "step"))
        hit = [0.5] * 480 + [0.0] * (SR * 2 - 480)
        self.source("t", hit, clip=dict(length_ticks=1440, loop_enabled=True, loop_length_ticks=240))
        for backend in (ar._np, None):
            with patch.object(ar, "_np", backend), patch.object(ar, "CHUNK_SECONDS", 0.3):
                left = self.mix()[0]
                self.assertEqual(len(left), round(2.5 * SR))
                onsets = [i for i in range(len(left)) if left[i] and not (i and left[i - 1])]
                self.assertEqual(onsets, [0, 12000, 24000, 48000, 72000, 96000])
        self.proj["clips"][0].update(start_tick=720, length_ticks=480, loop_enabled=False, offset_ticks=0)
        self.proj["automation"] = [dict(track_id="t", param="gain_db", points=[dict(tick=0, value=-60, curve="step"),
                                                                              dict(tick=724, value=0)])]
        left = self.mix()[0]
        self.assertEqual(next(i for i, x in enumerate(left) if x), SR)
        self.assertLess(peak(left[SR:SR + 200]), 0.01)
        self.proj.update(tracks=[dict(id="m", kind="midi", gain=1)], automation=[],
                         clips=[dict(id="c", track_id="m", start_tick=480, length_ticks=960)],
                         notes=[dict(clip_id="c", pitch=60, start_tick=480, length_ticks=240)])
        left = self.mix()[0]
        self.assertFalse(any(left[:SR * 3 // 2]))
        self.assertTrue(any(left[SR * 3 // 2:SR * 3 // 2 + 480]))
        self.assertFalse(any(left[SR * 2 + round(0.08 * SR):]))

    def test_ducking_follows_a_tempo_ramp(self):
        self.tempo((0, 60, "linear"), (1920, 180, "step"))
        self.source("t", [0.5] * (SR * 3), clip=dict(length_ticks=1920))
        self.proj["automation"] = [dict(track_id="t", param="sidechain_depth", points=[dict(tick=0, value=0.9)])]
        left = self.mix()[0]
        tempo = ar.timemap.TimeMap.from_project(self.proj)
        for beat in (1, 2, 3):
            # The envelope bottoms out 1.5 percent into each beat.
            around = round(tempo.tick_to_seconds(480 * (beat + 0.015)) * SR)
            lowest = min(range(around - 3000, around + 3000), key=left.__getitem__)
            self.assertAlmostEqual(lowest, around, delta=30)

    def test_clip_warp_is_resolved_before_reading(self):
        self.source("t", sine(400, seconds=1), clip=dict(
            warp=dict(enabled=True, time_ratio=0.5, pitch_semitones=3, fine_cents=10, mode="r3_finer", formant_preserve=True,
                      markers=[])))
        before = (self.app / "data/t.wav").read_bytes()
        warped = self.app / self.wav("warped", sine(900))
        with patch.object(ar.elastic, "render_warped_wav", return_value=(warped, {})) as render:
            left = self.mix()[0]
        render.assert_called_once_with(self.app, (self.app / "data/t.wav").resolve(), time_ratio=0.5, pitch_semitones=3,
                                       fine_cents=10, mode="r3_finer", formant_preserve=True, markers=[], target_sr=SR)
        self.assertAlmostEqual(level(left[2400:21600], 900), 0.2, delta=0.002)
        # The real engine, with a tempo taken from the clip.
        self.proj["clips"][0]["warp"] = dict(enabled=True, mode="varispeed", source_bpm=60)
        left = self.mix()[0]
        self.assertAlmostEqual(level(left[2400:21600], 800), 0.2, delta=0.004)
        self.assertEqual((self.app / "data/t.wav").read_bytes(), before)
        self.proj["clips"][0]["warp"]["enabled"] = False
        self.assertAlmostEqual(level(self.mix()[0][2400:21600], 400), 0.2, delta=0.002)
        self.proj["clips"][0]["warp"] = dict(enabled=True, time_ratio=-1)
        with self.assertRaises(ar.ArrangementRenderError) as error:
            self.mix()
        self.assertEqual(error.exception.code, "elastic.bad_field")
        with patch.object(ar, "elastic", None), self.assertRaises(ar.ArrangementRenderError) as error:
            self.mix()
        self.assertEqual(error.exception.code, "warp.unavailable")


class StemTests(RenderCase):
    def stems(self, **args):
        found = bounce.export_stems(self.app, self.proj, {"sample_rate": SR, **args})["stems"]
        return {s["track_id"]: read_wav(self.app / s["relative_path"]) for s in found}

    def assert_null_sum(self, stems):
        """The stems must add up to the pre-master mix within -90 dBFS."""
        for side, mixed in enumerate(self.mix()):
            self.assertGreater(peak(mixed), 0.05)
            total = [math.fsum(frame) for frame in zip(*(s[2 + side] for s in stems.values()), strict=True)]
            self.assertLessEqual(db_fs(max(abs(a - b) for a, b in zip(total, mixed, strict=True))), -90)

    def routed_project(self):
        self.source("drums", sine(80, amp=0.4), output_bus_id="group", gain=0.9)
        self.source("bass", sine(55, amp=0.3), output_bus_id="group", pan=0.3, fx_chain=[
            dict(type="saturator", params=dict(drive=3))], sidechain_source_track_id="drums")
        self.source("lead", sine(700), pan=-0.6, sends=[dict(bus_id="verb", level=0.5), dict(bus_id="echo", level=0.3, pre_fader=True)])
        self.source("muted", sine(900), mute=True)
        self.proj["tracks"] += [
            dict(id="group", kind="bus", gain=0.6, pan=0.2, output_bus_id="sum", sends=[dict(bus_id="verb", level=0.4)],
                 fx_chain=[dict(type="eq3", params=dict(low_gain=4, high_gain=-3)), dict(type="chorus")]),
            dict(id="sum", kind="bus", gain=0.9),
            dict(id="verb", kind="aux", fx_chain=[dict(type="reverb", params=dict(wet=1))]),
            dict(id="echo", kind="aux", gain=0.7, output_bus_id="sum", fx_chain=[dict(type="delay", params=dict(delay_time=0.06))]),
            dict(id="empty", kind="audio"), dict(id="unused", kind="aux"),
        ]
        self.proj["automation"] = [
            dict(track_id="group", param="lowpass_hz", points=[dict(tick=0, value=500), dict(tick=480, value=12000)]),
            dict(track_id="sum", param="sidechain_depth", points=[dict(tick=0, value=0.7)])]

    def test_default_stems_add_up_to_the_mix(self):
        self.routed_project()
        stems = self.stems()
        self.assertEqual(list(stems), ["drums", "bass", "lead", "verb", "echo"])
        self.assertEqual({s[:2] for s in stems.values()}, {(1, 24)})
        self.assert_null_sum(stems)
        with patch.object(ar, "_np", None):
            self.assertEqual(self.stems(), stems)

    def test_hot_stems_keep_their_overs(self):
        self.source("hot", sine(300, amp=0.9), clip=dict(gain_db=9))
        self.source("cool", sine(500))
        stems = self.stems(bit_depth=16)
        self.assertEqual((stems["hot"][:2], stems["cool"][:2]), ((3, 32), (1, 16)))
        self.assertGreater(peak(stems["hot"][2]), 2.5)
        self.assert_null_sum(self.stems())

    def test_buses_that_cannot_be_split_replace_their_members(self):
        cases = {
            "compressor": dict(fx_chain=[dict(type="compressor", params=dict(threshold=-30, ratio=8))]),
            "sidechain": dict(sidechain_source_track_id="lead"),
        }
        for name, settings in cases.items():
            with self.subTest(bus=name):
                self.setUp()
                self.routed_project()
                next(t for t in self.proj["tracks"] if t["id"] == "group").update(settings)
                stems = self.stems()
                self.assertEqual(list(stems), ["lead", "group", "verb", "echo"])
                self.assert_null_sum(stems)
        # A send into a group arrives there together with the group's members.
        self.setUp()
        self.routed_project()
        self.proj["tracks"][2]["sends"].append(dict(bus_id="group", level=0.5))
        stems = self.stems()
        self.assertEqual(list(stems), ["lead", "group", "verb", "echo"])
        self.assert_null_sum(stems)
        next(t for t in self.proj["tracks"] if t["id"] == "sum")["mute"] = True
        stems = self.stems()
        self.assertEqual(list(stems), ["lead", "verb"])
        self.assert_null_sum(stems)

    def test_explicit_ids_and_the_stem_limit(self):
        self.routed_project()
        stems = self.stems(track_ids=["group", "drums", "group"])
        self.assertEqual(list(stems), ["group", "drums"])
        self.assertEqual(stems["drums"], self.stems()["drums"])
        self.assertGreater(peak(stems["group"][2]), peak(stems["drums"][2]))
        # More than 24 sources collapse into their groups, so that nothing is left out.
        for i in range(24):
            self.proj["tracks"].append(dict(id=f"x{i}", kind="audio", gain=0.1, output_bus_id="sum"))
            self.proj["clips"].append(dict(id=f"x{i}", track_id=f"x{i}", audio_ref_id="lead", length_ticks=480))
        stems = self.stems()
        self.assertEqual(list(stems), ["lead", "sum", "verb"])
        self.assert_null_sum(stems)
        for track in self.proj["tracks"][-24:]:
            del track["output_bus_id"]
        with self.assertRaises(bounce.BounceError) as error:
            self.stems()
        self.assertEqual(error.exception.code, "bounce.too_many_stems")

    def test_frozen_and_bounced_tracks_keep_their_level(self):
        con = self.enterContext(closing(db.connect(str(self.app / "data" / "print.db"))))
        con.execute("INSERT INTO daw_projects VALUES ('song','Test',120,1,0,0)")
        self.source("key", [0.937] * (SR // 2), gain=0.25, clip=dict(gain_db=12))
        self.proj["meta"] = [dict(id="timeline", tempo_map=[dict(tick=240, bpm=90)])]
        for section in ("tracks", "clips", "audio_refs", "meta"):
            for record in self.proj[section]:
                bounce._put(con, "song", section, record)
        self.proj = main._load(con, "song")
        before = self.mix(sample_rate=44100)[0]
        self.assertGreater(peak(before), 0.9)
        bounce.freeze_track(self.app, con, self.proj, "key")
        self.proj = main._load(con, "song")
        print_ref = next(r for r in self.proj["audio_refs"] if r["id"].startswith("aref-freeze"))
        self.assertEqual(print_ref["length_ticks"], 480)
        frozen = self.mix(sample_rate=44100)[0]
        self.assertLess(max(abs(a - b) for a, b in zip(before, frozen, strict=True)), 1e-5)
        bounce.unfreeze_track(con, self.proj, "key")
        bounce.bounce_track_in_place(self.app, con, main._load(con, "song"), "key")
        self.proj = main._load(con, "song")
        bounced = self.mix(sample_rate=44100)[0]
        self.assertLess(max(abs(a - b) for a, b in zip(before, bounced, strict=True)), 1e-5)


class ProducerTests(unittest.TestCase):
    PROJECT = {"id": "p", "revision": 1, "bpm": 120, "clips": [], "tracks": []}

    def plan(self, prompt, **args):
        return producer.build_session_plan(Path("."), self.PROJECT, {"prompt": prompt, **args})

    def test_unsupported_genres_are_refused(self):
        # Genuinely unsupported genres are still refused cleanly (never silently turned into techno).
        for prompt in ("R&B slow jam", "bossa nova", "acoustic folk", "country bluegrass"):
            with self.subTest(prompt=prompt):
                with self.assertRaises(producer.ProducerError) as error:
                    self.plan(prompt)
                self.assertEqual(error.exception.code, "producer.unsupported_style")
        # Wave 3 universal genre packs now resolve these directly to their authentic genres!
        for prompt, expected in (
            ("smoky jazz trio", "jazz"), ("thrash metal at 200 bpm", "metal"),
            ("dusty boom-bap", "boom_bap"), ("90s boombap", "boom_bap"),
            ("liquid DnB roller", "dnb"), ("drum and bass", "dnb"), ("drum & bass", "dnb"),
            ("lo-fi study beats", "lofi_hiphop"), ("lofi", "lofi_hiphop"),
            ("funk groove", "funk_soul"), ("3/4 waltz", "orchestral"),
            ("punk rock", "rock"), ("orchestral score", "orchestral"), ("dubstep drop", "dubstep"),
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.plan(prompt)["style"], expected)
        # An explicit style or a named native one wins, and lookalike words are not genres.
        self.assertEqual(self.plan("jazz chords", style="house")["style"], "house")
        for prompt, style in (("jazz-tinged deep dub techno", "dub_techno"), ("synthwave with a rock edge", "synthwave"),
                              ("metallic warehouse percussion", "dark_minimal_techno"), ("", "dark_minimal_techno"),
                              ("popping bassline by Rocko", "dark_minimal_techno"), ("dark trap", "trap_808")):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.plan(prompt)["style"], style)

    def test_sparse_and_clean_keep_the_chosen_style(self):
        berlin = {"techno_kick_4x4", "sub_rumble", "acid_ostinato", "dark_drone"}
        for style in ("ambient", "cinematic", "house", "synthwave", "dub_techno", "trap_808"):
            own = {part["preset"] for part in producer.STYLE_TEMPLATES[style]["tracks"]}
            for prompt in ("sparse", "clean", "sparse clean minimal"):
                with self.subTest(style=style, prompt=prompt):
                    plan = self.plan(prompt, style=style)
                    used = {t["preset"] for t in plan["tracks"]}
                    self.assertEqual(plan["style"], style)
                    self.assertLessEqual(used, own)
                    self.assertFalse(berlin <= used)
        self.assertEqual(self.plan("sparse ambient")["style"], "ambient")
        self.assertLessEqual(berlin, {t["preset"] for t in self.plan("clean", style="dark_minimal_techno")["tracks"]})

    def test_progressions_never_leave_the_key(self):
        rendered = []

        def render(seed, **options):
            rendered.append(options)
            return dict(id=f"r{len(rendered)}", relative_path="data/x.wav", name="x")

        batch = SimpleNamespace(folder=Path("."), render=render)
        for style, root, scale in (("house", "D", "minor"), ("synthwave", "A", "major")):
            rendered.clear()
            plan = dict(prompt="lush rich melodic", style=style, root=root, scale=scale)
            found, _ = producer._session(batch, self.PROJECT, plan)
            self.assertGreater(len({m["name"] for m in found["markers"]}), 3)  # There is a progression.
            self.assertEqual({(o["root"], o["scale"]) for o in rendered}, {(root, scale)})
            self.assertEqual(len(rendered), len({c["track_id"] for c in found["clips"]}))

    def test_variations_keep_exact_time(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        seen = []
        real = producer.sp.prepare_sample

        def prepare(con, project, options, *args, **kwargs):
            seen.append(options)
            return real(con, project, options, *args, **kwargs)

        with closing(producer.sqlite3.connect(":memory:", isolation_level=None)) as scratch, \
                patch.object(producer.sp, "prepare_sample", prepare):
            batch = producer._Renders(scratch, folder, dict(bpm=124, root="F", scale="minor"), None)
            frames = []
            for seed in range(1, 5):
                ref = batch.render(seed, preset="techno_kick_4x4", bars=1, variation=True)
                with wave.open(str(folder / ref["relative_path"]), "rb") as wf:
                    frames.append(wf.getnframes() / wf.getframerate())
        self.assertFalse(any(options.get("pitch_semitones") for options in seen))
        self.assertEqual(len({(o["seed"], o["lowpass_hz"]) for o in seen}), 4)
        for seconds in frames:
            self.assertAlmostEqual(seconds, 4 * 60 / 124, delta=1 / 44100)

    def test_full_racks_refuse_instead_of_dropping_an_insert(self):
        chain = fx.normalize([{"type": "eq3"}] * 12)
        self.assertEqual(len(fx_dsp.TrackFxChain(chain, SR).slots), 12)
        with self.assertRaises(ValueError):
            fx.normalize([{"type": "eq3"}] * 13)
        track = dict(id="t", name="Lead", fx_chain=chain[:11])
        producer._set_effect(track, "highpass", {"frequency": 120})
        self.assertEqual([e["type"] for e in track["fx_chain"]], ["eq3"] * 11 + ["highpass"])
        producer._set_effect(track, "highpass", {"frequency": 150})
        before = json.dumps(track)
        with self.assertRaises(producer.ProducerError) as error:
            producer._set_effect(track, "compressor", {})
        self.assertEqual(error.exception.code, "fx.chain_full")
        self.assertEqual(json.dumps(track), before)

    def test_vocal_stems_keep_their_role(self):
        for record in (dict(role="vocals"), dict(role="vocal"), dict(name="Song (vocals)"), dict(name="take_vocal"),
                       dict(analysis=dict(predicted_role="vocals"))):
            self.assertEqual(arrangement_plan._sample_role(record), "vocals", record)
        self.assertEqual(arrangement_plan._sample_role(dict(role="instrumental")), "synth")
        self.assertEqual([lane["id"] for lane in arrangement_plan.LANE_DEFS if lane["role"] == "vocals"], ["t-arr-vocals"])


class AceStepTests(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory()))
        self.ctx = make_context(self.app)
        self.pid = call(self.ctx, "project_create", name="Ace", bpm=120)["project_id"]
        self.con = self.enterContext(closing(db.connect(self.ctx["db_path"])))
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wf:
            wf.setparams((2, 2, SR, 0, "NONE", ""))
            wf.writeframes(array("h", [round(9000 * math.sin(i / 20)) for i in range(2 * SR * 7)]).tobytes())
        self.audio = buffer.getvalue()

    def render(self, **args):
        """Return the payload that reaches a local service."""
        with patch.object(backends, "_ace_candidate_urls", return_value=["http://127.0.0.1:9"]), \
                patch.object(backends, "_try_ace_http_render", return_value=(self.audio, "ep")) as post:
            result = backends.ace_flash_render(self.con, {"id": self.pid, "bpm": 120}, {"prompt": "song", **args}, self.app)
        return post.call_args.args[1], result

    def test_text_payload(self):
        payload, _ = self.render(key="F minor", time_signature="3/4", cfg_scale=6.5)
        self.assertEqual({k: payload[k] for k in ("task_type", "cfg_scale", "key", "keyscale", "time_signature", "timesignature")},
                         dict(task_type="text2music", cfg_scale=6.5, key="F minor", keyscale="F minor",
                              time_signature="3/4", timesignature="3"))
        self.assertNotIn("cfg", payload)
        payload, _ = self.render()
        self.assertEqual((payload["task_type"], payload["cfg_scale"]), ("text2music", 4.0))
        self.assertFalse({"key", "time_signature", "src_audio_path", "repaint_start"} & payload.keys())

    def test_edits_send_the_source_and_range(self):
        _, first = self.render()
        ref = first["audio_ref_id"]
        payload, _ = self.render(task_type="repaint", source_audio_ref_id=ref, repaint_start_s=1.5, repaint_end_s=4)
        self.assertEqual((payload["task_type"], payload["repaint_start"], payload["repaint_end"]), ("repaint", 1.5, 4.0))
        self.assertEqual(backends.base64.b64decode(payload["init_audio_base64"]), self.audio)
        self.assertEqual(Path(payload["src_audio_path"]).read_bytes(), self.audio)
        self.assertEqual(payload["duration_seconds"], 7)  # As long as the source.
        payload, _ = self.render(task_type="cover", src_audio_path=first["relative_path"])
        self.assertEqual(payload["task_type"], "cover")
        for task in ("lego", "extract", "complete"):
            payload, _ = self.render(task_type=task, source_audio_ref_id=ref, track_name="drums")
            self.assertEqual((payload["task_type"], payload["track_name"]), (task, "drums"))
        revision = self.con.execute("SELECT revision FROM daw_projects").fetchone()[0]
        for bad in (dict(task_type="remix"), dict(task_type="cover"), dict(source_audio_ref_id=ref), dict(key="H major"),
                    dict(time_signature="7/8"), dict(cfg_scale="high"), dict(repaint_end_s=3),
                    dict(task_type="repaint", source_audio_ref_id=ref, repaint_start_s=3, repaint_end_s=3),
                    dict(task_type="cover", source_audio_ref_id="missing"),
                    dict(task_type="cover", src_audio_path="../outside.wav")):
            with self.subTest(bad=bad), self.assertRaises(backends.BackendError):
                self.render(**bad)
        self.assertEqual(self.con.execute("SELECT revision FROM daw_projects").fetchone()[0], revision)

    def test_local_runner_gets_the_same_options_on_the_largest_gpu(self):
        _, first = self.render()
        seen = {}

        def run(cmd, **options):
            if "nvidia-smi" in cmd[0]:
                return SimpleNamespace(returncode=0, stderr="", stdout="0, 8192, NVIDIA GeForce RTX 3070\n"
                                                                       "1, 24576, NVIDIA GeForce RTX 3090\n")
            seen.update(env=options["env"], code=Path(cmd[1]).read_text(encoding="utf-8"),
                        request=json.loads(Path(cmd[3]).read_text(encoding="utf-8")))
            Path(cmd[4]).write_bytes(self.audio)
            return SimpleNamespace(returncode=0, stderr="", stdout="")

        environment = {k: v for k, v in os.environ.items() if not k.startswith("CUDA_")}
        for preset in (None, "2"):
            with patch.dict(os.environ, environment | ({"CUDA_VISIBLE_DEVICES": preset} if preset else {}), clear=True), \
                    patch.object(backends, "_ace_candidate_urls", return_value=[]), \
                    patch.object(backends.ace_flash, "detect_runtime", return_value={}), \
                    patch.object(backends, "_detect_local_omni_ace_step", return_value=("python", "server")), \
                    patch.object(backends.shutil, "which", return_value="nvidia-smi"), \
                    patch.object(backends.subprocess, "run", side_effect=run):
                backends.ace_flash_render(self.con, {"id": self.pid, "bpm": 120}, dict(
                    prompt="song", task_type="repaint", source_audio_ref_id=first["audio_ref_id"], key="Am",
                    time_signature="6/8", repaint_start_s=1, repaint_end_s=2), self.app)
            self.assertEqual(seen["env"]["CUDA_VISIBLE_DEVICES"], preset or "1")
        request = seen["request"]
        self.assertEqual((request["task_type"], request["cfg_scale"], request["keyscale"], request["timesignature"]),
                         ("repaint", 4.0, "Am", "6"))
        self.assertEqual((request["mask_start_s"], request["mask_end_s"]), (1.0, 2.0))
        compile(seen["code"], "runner", "exec")
        self.assertIn("'cfg_scale'", seen["code"])
        self.assertNotIn("'cfg'", seen["code"])


if __name__ == "__main__":
    unittest.main()
