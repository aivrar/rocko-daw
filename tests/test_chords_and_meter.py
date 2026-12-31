"""Unit tests for Rocko DAW v0.4.3 chord_progression_generate and audio_meter tools."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import main  # noqa: E402
from test_backend import call, make_context, mk  # noqa: E402


def _write_pcm16_wav(path: Path, samples: list[int], *, sample_rate: int = 44100, channels: int = 1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))


def _write_pcm24_wav(path: Path, samples: list[int], *, sample_rate: int = 48000, channels: int = 1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = bytearray()
    for s in samples:
        v = s & 0xFFFFFF
        raw.extend((v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(3)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(raw))


class ChordProgressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.app = self.tmp / "apps" / "rocko-daw"
        self.app.mkdir(parents=True)
        self.ctx = make_context(self.app)

    def test_all_12_keys_and_6_modes_supported(self):
        roots = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
        modes = ("major", "minor", "dorian", "mixolydian", "phrygian", "lydian")
        for pc, root in enumerate(roots):
            for mode in modes:
                for voicing in ("close", "open", "seventh", "bass_and_triad"):
                    for octave in (1, 6):
                        res = call(self.ctx, "chord_progression_generate", root=root, scale=mode,
                                   octave=octave, voicing=voicing, numerals=["i", "bVII", "#IV", "VIImaj9"])
                        self.assertTrue(res["ok"], res)
                        self.assertEqual(res["scale_notes"][0], 12 * (octave + 1) + pc)
                        pitches = [n for c in res["chords"] for n in c["midi_notes"]]
                        self.assertEqual(pitches, [e["pitch"] for e in res["events"]])
                        self.assertTrue(all(0 <= n <= 127 for n in pitches + res["scale_notes"]))

    def test_fractional_ticks_share_boundaries(self):
        res = call(self.ctx, "chord_progression_generate", ppq=97, beats_per_chord=0.5)
        chords = res["chords"]
        self.assertEqual([c["start_tick"] + c["length_ticks"] for c in chords],
                         [c["start_tick"] for c in chords[1:]] + [194])

    def test_oversized_numeric_fields_return_validation_errors(self):
        res = call(self.ctx, "chord_progression_generate", beats_per_chord=10**400)
        self.assertEqual(res["error"]["code"], "theory.bad_field")

    def test_all_classic_presets_and_event_structure(self):
        presets = {
            "pop_I_V_vi_IV": (4, ["C", "G", "Am", "F"]),
            "jazz_ii_V_I": (3, ["Dm7", "G7", "Cmaj7"]),
            "cinematic_i_VI_III_VII": (4, ["Cm", "Ab", "Eb", "Bb"]),
            "techno_i_bVII_bVI_V": (4, ["Cm", "Bb", "Ab", "G"]),
            "ambient_I_iii_vi_IV": (4, ["C", "Em", "Am", "F"]),
        }
        for preset, (expected_len, expected_labels) in presets.items():
            with self.subTest(preset=preset):
                res = call(self.ctx, "chord_progression_generate", root="C", preset=preset, octave=4, beats_per_chord=4)
                self.assertTrue(res["ok"], res)
                self.assertEqual(len(res["chords"]), expected_len)
                self.assertEqual([c["label"] for c in res["chords"]], expected_labels)
                self.assertEqual(res["total_beats"], expected_len * 4)
                self.assertTrue(res["events"])
                for ev in res["events"]:
                    self.assertTrue(0 <= ev["pitch"] <= 127)
                    self.assertGreater(ev["length_ticks"], 0)
                    self.assertGreaterEqual(ev["start_tick"], 0)

    def test_custom_numerals_voicings_and_piano_roll_drop_integration(self):
        res = call(
            self.ctx,
            "chord_progression_generate",
            root="D",
            scale="dorian",
            numerals=["i", "IV", "bVII", "V7"],
            voicing="bass_and_triad",
            octave=4,
            beats_per_chord=2,
            velocity=104,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["preset"], "custom")
        self.assertEqual([c["label"] for c in res["chords"]], ["Dm", "G", "C", "A7"])
        # bass_and_triad adds an octave-below root note to Dm (D3=50, D4=62, F4=65, A4=69)
        self.assertEqual(res["chords"][0]["midi_notes"], [50, 62, 65, 69])
        self.assertEqual(res["chords"][1]["start_beat"], 2.0)
        self.assertEqual(res["chords"][1]["start_tick"], 960)

        # Verify read_only context still allows chord_progression_generate
        ro_ctx = {**self.ctx, "read_only": True}
        ro_res = call(ro_ctx, "chord_progression_generate", root="A", preset="techno_i_bVII_bVI_V")
        self.assertTrue(ro_res["ok"], ro_res)

        # Drop events directly into a DAW project via project_edit
        pid, rev = mk(self.ctx)
        edits = [
            {
                "op": "put",
                "section": "notes",
                "id": f"n-gen-{idx}",
                "record": json.dumps({
                    "id": f"n-gen-{idx}",
                    "clip_id": "c1",
                    "pitch": ev["pitch"],
                    "start_tick": ev["start_tick"],
                    "length_ticks": ev["length_ticks"],
                    "velocity": ev["velocity"],
                }),
            }
            for idx, ev in enumerate(res["events"])
        ]
        ed_res = call(
            self.ctx,
            "project_edit",
            project_id=pid,
            expected_revision=rev,
            request_id="req-chord-drop",
            edits=edits,
        )
        self.assertTrue(ed_res["ok"], ed_res)
        self.assertEqual(ed_res["applied"], len(res["events"]))

    def test_invalid_inputs_rejected_cleanly(self):
        self.assertFalse(call(self.ctx, "chord_progression_generate", root="H")["ok"])
        self.assertFalse(call(self.ctx, "chord_progression_generate", scale="locrian")["ok"])
        self.assertFalse(call(self.ctx, "chord_progression_generate", preset="custom")["ok"])
        self.assertFalse(call(self.ctx, "chord_progression_generate", numerals=["BAD_CHORD"])["ok"])
        self.assertFalse(call(self.ctx, "chord_progression_generate", octave=9)["ok"])


class AudioMeterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.app = self.tmp / "apps" / "rocko-daw"
        self.app.mkdir(parents=True)
        self.ctx = make_context(self.app)
        self.renders = self.app / "data" / "renders"
        self.renders.mkdir(parents=True, exist_ok=True)

    def test_read_only_pcm_endpoints_all_widths(self):
        path = self.renders / "levels.wav"
        for width in (1, 2, 3, 4):
            limit = 1 << (8 * width - 1)
            raw = bytes([0, 255, 128, 128]) if width == 1 else b"".join(
                n.to_bytes(width, "little", signed=True) for n in (-limit, limit - 1, 0, 0))
            with wave.open(str(path), "wb") as wf:
                wf.setparams((2, width, 48000, 0, "NONE", ""))
                wf.writeframes(raw)
            with patch.object(main.db, "connect", side_effect=AssertionError("unexpected DB access")):
                res = call(dict(self.ctx, read_only=True), "audio_meter", wav_path=str(path))
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["bit_depth"], res["frames"], res["clipping_sample_count"]),
                             (8 * width, 2, 2))
            self.assertEqual(res["peak_dbfs"], 0)
            self.assertAlmostEqual(res["rms_dbfs"], -3.01, delta=0.05)
        res = call(self.ctx, "audio_meter", wav_path=str(path), clip_threshold_dbfs=10**400)
        self.assertEqual(res["error"]["code"], "audio_meter.bad_field")

    def test_corrupt_empty_and_short_pcm_rejected(self):
        path = self.renders / "broken.wav"
        _write_pcm16_wav(path, [])
        empty = path.read_bytes()
        _write_pcm16_wav(path, [0, 1, 2])
        valid = path.read_bytes()
        bad_chunk = valid[:36] + b"JUNK" + struct.pack("<I", 9999) + valid[44:]
        for data in (empty, empty + b"padding", valid[:-1], valid[:-2], bad_chunk, b"x" * 80):
            path.write_bytes(data)
            res = call(self.ctx, "audio_meter", wav_path=str(path))
            self.assertEqual(res["error"]["code"], "audio_meter.invalid_wav", res)

    def test_local_paths_only_and_linked_directories(self):
        path = self.renders / "levels.wav"
        _write_pcm16_wav(path, [1, 2])
        for name in ("//host/share/file.wav", "//?/C:/file.wav", str(path) + ":other.wav"):
            res = call(self.ctx, "audio_meter", wav_path=name)
            self.assertEqual(res["error"]["code"], "audio_meter.invalid_path")
        with patch.object(Path, "is_junction", lambda p: p == self.renders, create=True):
            res = call(self.ctx, "audio_meter", wav_path=str(path))
            self.assertEqual(res["error"]["code"], "audio_meter.symlink_forbidden")
        workspace = self.tmp / "workspace"
        _write_pcm16_wav(workspace / "take.wav", [1, 2])
        ctx = dict(self.ctx, workspace_dir=str(workspace), read_only=True)
        self.assertTrue(call(ctx, "audio_meter", wav_path="take.wav")["ok"])

    def test_healthy_sine_wav_metrics_exact(self):
        # 1 kHz sine at 0.5 amplitude (~-6.02 dBFS peak, ~-9.03 dBFS RMS, ~3.01 dB crest factor)
        sr = 44100
        n = 4410  # 0.1s
        samples = [int(round(0.5 * 32767 * math.sin(2.0 * math.pi * 1000.0 * i / sr))) for i in range(n)]
        wav_file = self.renders / "sine_healthy.wav"
        _write_pcm16_wav(wav_file, samples, sample_rate=sr, channels=1)

        ro_ctx = {**self.ctx, "read_only": True}
        res = call(ro_ctx, "audio_meter", wav_path="data/renders/sine_healthy.wav")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["sample_rate"], 44100)
        self.assertEqual(res["channels"], 1)
        self.assertEqual(res["bit_depth"], 16)
        self.assertAlmostEqual(res["duration_s"], 0.1, places=3)
        self.assertAlmostEqual(res["peak_dbfs"], -6.02, delta=0.15)
        self.assertAlmostEqual(res["rms_dbfs"], -9.03, delta=0.15)
        self.assertAlmostEqual(res["crest_factor_db"], 3.01, delta=0.15)
        self.assertEqual(res["clipping_sample_count"], 0)
        self.assertEqual(res["verdict"], "healthy_headroom")

    def test_clipping_silent_and_24bit_wav_verdicts(self):
        # Clipping stereo WAV
        clipped = [32767, -32768, 32767, -32768, 12000, -12000] * 100
        _write_pcm16_wav(self.renders / "clipped.wav", clipped, sample_rate=48000, channels=2)
        res_clip = call(self.ctx, "audio_meter", wav_path="data/renders/clipped.wav")
        self.assertTrue(res_clip["ok"], res_clip)
        self.assertEqual(res_clip["verdict"], "clipping")
        self.assertEqual(res_clip["clipping_sample_count"], 400)
        self.assertEqual(res_clip["channels"], 2)

        # Silent WAV
        _write_pcm16_wav(self.renders / "silent.wav", [0] * 2000, sample_rate=44100, channels=1)
        res_sil = call(self.ctx, "audio_meter", wav_path="data/renders/silent.wav")
        self.assertTrue(res_sil["ok"], res_sil)
        self.assertEqual(res_sil["verdict"], "silent")
        self.assertEqual(res_sil["peak_dbfs"], -120.0)
        self.assertEqual(res_sil["rms_dbfs"], -120.0)
        self.assertEqual(res_sil["crest_factor_db"], 0.0)

        # 24-bit PCM WAV
        amp24 = int(0.25 * 8388607)
        samples24 = [int(amp24 * math.sin(2.0 * math.pi * 440.0 * i / 48000)) for i in range(4800)]
        _write_pcm24_wav(self.renders / "master24.wav", samples24, sample_rate=48000, channels=1)
        res_24 = call(self.ctx, "audio_meter", wav_path="data/renders/master24.wav")
        self.assertTrue(res_24["ok"], res_24)
        self.assertEqual(res_24["bit_depth"], 24)
        self.assertEqual(res_24["verdict"], "healthy_headroom")
        self.assertAlmostEqual(res_24["peak_dbfs"], -12.04, delta=0.15)

    def test_security_blocks_c_drive_traversal_and_symlinks(self):
        # Block Windows C: and WSL /mnt/c paths
        for bad_c in (r"C:\Windows\Media\chimes.wav", "c:/temp/test.wav", "/mnt/c/Users/test.wav"):
            with self.subTest(bad_c=bad_c):
                res = call(self.ctx, "audio_meter", wav_path=bad_c)
                self.assertFalse(res["ok"], res)
                self.assertEqual(res["error"]["code"], "audio_meter.c_drive_forbidden")

        # Block .. traversal and paths outside data/
        outside_wav = self.tmp / "outside.wav"
        _write_pcm16_wav(outside_wav, [1000, -1000] * 100)
        for bad_trav in ("../outside.wav", "data/renders/../../../outside.wav", str(outside_wav)):
            with self.subTest(bad_trav=bad_trav):
                res = call(self.ctx, "audio_meter", wav_path=bad_trav)
                self.assertFalse(res["ok"], res)
                self.assertIn(
                    res["error"]["code"],
                    {"audio_meter.invalid_path", "audio_meter.path_outside_root"},
                )

        # Block symlinks (tested cross-platform via Path.is_symlink mock)
        sym_target = self.renders / "link.wav"
        _write_pcm16_wav(sym_target, [1000, -1000] * 100)
        real_is_symlink = Path.is_symlink
        with patch.object(Path, "is_symlink", lambda p: True if p.name == "link.wav" else real_is_symlink(p)):
            res_sym = call(self.ctx, "audio_meter", wav_path="data/renders/link.wav")
        self.assertFalse(res_sym["ok"], res_sym)
        self.assertEqual(res_sym["error"]["code"], "audio_meter.symlink_forbidden")

    def test_builtin_render_integrates_with_audio_meter(self):
        pid, _ = mk(self.ctx)
        rendered = call(self.ctx, "midi_render", project_id=pid, engine="builtin")
        self.assertTrue(rendered["ok"], rendered)
        metered = call(self.ctx, "audio_meter", wav_path=rendered["relative_path"])
        self.assertTrue(metered["ok"], metered)
        self.assertEqual(metered["sample_rate"], 44100)
        self.assertEqual(metered["channels"], 2)
        self.assertGreater(metered["duration_s"], 0.5)
        self.assertEqual(metered["clipping_sample_count"], 0)
        self.assertEqual(metered["verdict"], "healthy_headroom")


if __name__ == "__main__":
    unittest.main()
