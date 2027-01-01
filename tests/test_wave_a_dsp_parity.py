"""Offline insert, MIDI, streaming and render checkpoint regression tests."""
from array import array
from itertools import count
import json
import math
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import arrangement_render as ar  # noqa: E402
import fx  # noqa: E402
import fx_dsp  # noqa: E402
import midi_io  # noqa: E402
import midi_render  # noqa: E402


SR = 48000
PARAMS = {
    "eq3": {"low_gain": 5, "mid_gain": -8, "high_gain": 4},
    "compressor": {"threshold": -22, "ratio": 6},
    "lowpass": {"frequency": 280},
    "highpass": {"frequency": 1600},
    "saturator": {"drive": 4, "tone": 3000},
    "delay": {"delay_time": 0.037, "feedback": 0.6, "wet": 0.55},
    "reverb": {"decay": 1.8, "wet": 0.55},
    "chorus": {"rate": 4, "depth": 0.006},
    "bitcrusher": {"bits": 3},
    "limiter": {"ceiling": -12},
}


def rack(*kinds):
    return [{"type": k, "params": PARAMS[k]} for k in kinds]


def midi_project(voice, pitch):
    return {
        "id": "notes", "bpm": 120, "revision": 1,
        "tracks": [{"id": "t", "kind": "midi", "voice": voice, "gain": 1}],
        "clips": [{"id": "c", "track_id": "t", "length_ticks": 480}],
        "notes": [{"clip_id": "c", "pitch": pitch, "velocity": 120, "length_ticks": 240}],
    }


class OfflineDSPTests(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory()))
        (self.app / "data").mkdir()
        self.path = self.app / "data" / "input.wav"
        self.project = {
            "id": "pcm", "revision": 1, "bpm": 120,
            "tracks": [{"id": "t", "kind": "audio", "gain": 1}],
            "clips": [{"id": "c", "track_id": "t", "audio_ref_id": "a",
                       "length_ticks": 192, "loop_enabled": True}],
            "audio_refs": [{"id": "a", "relative_path": "data/input.wav"}],
        }
        self.tone = array("h", (round(32768 * 10 ** (-6 / 20) * math.sin(math.tau * 440 * i / SR))
                                for i in range(SR // 5)))
        with wave.open(str(self.path), "wb") as wav:
            wav.setparams((1, 2, SR, 0, "NONE", ""))
            wav.writeframes(self.tone.tobytes())

    def render(self, project=None, **opts):
        result = ar.render_arrangement(self.app, project or self.project,
                                       {"sample_rate": SR, "master_gain": 1, **opts})
        with wave.open(str(self.app / result["relative_path"]), "rb") as wav:
            pcm = array("h", wav.readframes(wav.getnframes()))
        return result, pcm[::2]

    def test_all_inserts_change_wav_and_bypass_exactly(self):
        dry, samples = self.render()
        self.assertEqual(PARAMS.keys(), fx.EFFECTS.keys())
        for kind in fx.EFFECTS:
            with self.subTest(kind=kind):
                chain = rack(kind)
                self.project["tracks"][0]["fx_chain"] = chain
                _, wet = self.render()
                self.assertGreater(sum(abs(a - b) for a, b in zip(samples, wet)), 20 * len(wet))
                if kind == "limiter":
                    self.assertLessEqual(max(map(abs, wet)), round(32767 * 10 ** (-12 / 20)))
                chain[0]["enabled"] = False
                self.assertEqual(self.render()[0]["sha256"], dry["sha256"])

    def test_order_and_json_round_trip_across_every_slot(self):
        track = self.project["tracks"][0]
        track["fx_chain"] = rack("bitcrusher", "lowpass")
        a = self.render()[0]
        track["fx_chain"].reverse()
        self.assertNotEqual(a["sha256"], self.render()[0]["sha256"])
        chain = rack(*PARAMS)
        full = fx_dsp.TrackFxChain(chain, SR)
        samples = [v / 32768 for v in self.tone]
        expected = full.process_block(samples.copy(), samples[::-1])
        first = fx_dsp.TrackFxChain(chain, SR)
        first.process_block(samples[:3701], samples[::-1][:3701])
        resumed = fx_dsp.TrackFxChain(chain, SR)
        resumed.restore_state(json.loads(json.dumps(first.snapshot_state())))
        actual = resumed.process_block(samples[3701:], samples[::-1][3701:])
        for channel in (0, 1):
            self.assertEqual(actual[channel], expected[channel][3701:])

    def test_job_checkpoint_sha_and_stdlib_parity(self):
        self.project["tracks"][0]["fx_chain"] = rack("eq3", "compressor", "delay", "reverb")
        opts = {"sample_rate": SR, "master_gain": 0.75, "tail_seconds": 0.17}
        expected, _ = self.render(**opts)
        with (patch.object(ar, "CHUNK_SECONDS", 0.09), patch.object(ar, "_np", None),
              patch.object(ar, "time") as clock):
            clock.monotonic.side_effect = count()
            result = ar.render_arrangement(self.app, self.project, {**opts, "max_wall_seconds": 0.2})
            self.assertFalse(result["done"])
            for _ in range(8):
                result = ar.render_arrangement(self.app, self.project,
                                               {"job_id": result["job_id"], "max_wall_seconds": 0.2})
                if result["done"]:
                    break
        self.assertTrue(result["done"])
        self.assertGreater(result["chunks_streamed"], 2)
        self.assertEqual(result["sha256"], expected["sha256"])

    def test_master_gain_knee_and_overload(self):
        for gain in (0, -1):
            self.assertFalse(any(self.render(master_gain=gain)[1]))
        result, samples = self.render()
        self.assertAlmostEqual(20 * math.log10(max(samples) / 32767), -6, delta=0.2)
        self.assertEqual(result["pre_limiter_overload_samples"], 0)
        self.project["tracks"][0]["gain"] = 2
        hot, samples = self.render(master_gain=3)
        self.assertEqual(hot["pre_limiter_overload_samples"],
                         2 * sum(abs(x) * 3 > 32768 for x in self.tone))
        self.assertLessEqual(max(map(abs, samples)), round(32767 * 10 ** (-0.3 / 20)))
        self.assertEqual(hot["sha256"], self.render(master_gain=1.5)[0]["sha256"])

    def test_tail_and_explicit_end(self):
        with patch.object(ar, "CHUNK_SECONDS", 0.1):
            for kind in ("delay", "reverb"):
                with self.subTest(kind=kind):
                    self.project["tracks"][0]["fx_chain"] = rack(kind)
                    result, pcm = self.render(tail_seconds=1)
                    self.assertEqual(result["duration_s"], 1.2)
                    self.assertGreater(max(map(abs, pcm[SR // 4:])), 100)
            self.assertEqual(len(self.render(tail_seconds=1, end_seconds=0.1)[1]), SR // 10)

    def test_drums_are_broadband_and_repeatable(self):
        for pitch in (38, 39, 40, 42, 44, 46):
            with self.subTest(pitch=pitch):
                project = midi_project("drums", pitch)
                result, pcm = self.render(project)
                with patch.object(ar, "CHUNK_SECONDS", 0.05):
                    self.assertEqual(result["sha256"], self.render(project)[0]["sha256"])
                # A decaying sinusoid is almost perfectly correlated at its period.
                x = pcm[100:1300]
                energy = sum(v * v for v in x)
                self.assertGreater(energy, 1_000_000)
                correlations = [abs(sum(a * b for a, b in zip(x, x[lag:]))) / energy
                                for lag in range(4, 40)]
                self.assertLess(max(correlations), 0.78)

    def test_instrument_release_and_trimmed_midi_loops(self):
        voices = set()
        for voice in ("synth", "bass", "pad", "arp", "piano"):
            project = midi_project(voice, 64)
            result, pcm = self.render(project)
            voices.add(result["sha256"])
            off = SR // 4
            stop = off + round(0.08 * SR)
            self.assertGreater(max(map(abs, pcm[off:off + 480])), 50)
            self.assertLess(max(map(abs, pcm[stop - 32:])), 4)
            self.assertFalse(any(pcm[stop:]))
        self.assertEqual(len(voices), 5)
        project = midi_project("synth", 64)
        clip = project["clips"][0]
        clip.update(length_ticks=1440, loop_enabled=True, loop_length_ticks=480)
        _, untrimmed = self.render(project)
        clip.update(offset_ticks=600, length_ticks=840)
        _, trimmed = self.render(project)
        self.assertEqual(trimmed, untrimmed[30000:])

    def test_streamed_stem_seek_and_reverse(self):
        # Seek near the end of a four-minute source without decoding the whole file.
        frames = 240 * SR
        with self.path.open("wb") as out:
            ar._write_wav_header(out, frames * 4, SR)
            out.seek(44 + (frames - 1) * 4)
            out.write(struct.pack("<hh", 12345, -9876))
        clip = self.project["clips"][0]
        clip.update(offset_ticks=240 * 960 - 192, loop_enabled=False)
        reads = []
        original = wave.Wave_read.readframes

        def bounded_read(wav, count):
            reads.append(count)
            return original(wav, count)

        with patch.object(wave.Wave_read, "readframes", bounded_read):
            self.assertEqual(self.render()[1][-1], 12345)
            clip.update(reverse=True, offset_ticks=0)
            self.assertEqual(self.render()[1][0], 12345)
        self.assertLessEqual(max(reads), ar._WINDOW_FRAMES)

    def test_windowed_resampling_loop_and_filters(self):
        clip = self.project["clips"][0]
        clip.update(reverse=True, hp_hz=65, lp_hz=9100, length_ticks=600, offset_ticks=29)
        expected, _ = self.render(sample_rate=44100)
        with (patch.object(ar, "_WINDOW_FRAMES", 2048), patch.object(ar, "MAX_SAMPLE_CACHE_BYTES", 16384),
              patch.object(ar, "_np", None)):
            actual, _ = self.render(sample_rate=44100)
        self.assertEqual(expected["sha256"], actual["sha256"])

    def test_midi_engines_filter_tracks_and_scrub_temp(self):
        project = midi_project("synth", 64)
        expected = midi_render.render_builtin(self.app, project)
        project["tracks"][0]["solo"] = True
        for i, flags in enumerate(({}, {"mute": True, "solo": True})):
            tid = str(i)
            project["tracks"].append({"id": tid, **flags})
            project["clips"].append({"id": tid, "track_id": tid})
            project["notes"].append({"clip_id": tid, "pitch": 40 + i})
        self.assertEqual(expected["sha256"], midi_render.render_builtin(self.app, project)["sha256"])

        def run(command, **opts):
            for key in ("TEMP", "TMP", "TMPDIR"):
                self.assertTrue(Path(opts["env"][key]).is_relative_to(self.app / "data" / "runtime"))
            notes = midi_io.parse(Path(command[-1]).read_bytes())
            self.assertEqual([n["pitch"] for n in notes], [64])
            Path(command[command.index("-F") + 1]).write_bytes(b"test")
            return midi_render.subprocess.CompletedProcess(command, 0)

        with (patch.object(midi_render, "_find_soundfont", return_value=self.app / "test.sf2"),
              patch.object(midi_render.shutil, "which", return_value="fluidsynth"),
              patch.object(midi_render.subprocess, "run", run)):
            midi_render.render(self.app, "notes", 1, midi_io.build(project), project=project)
