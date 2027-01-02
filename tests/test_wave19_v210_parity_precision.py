"""Track 5A audio precision, sampler and offline playback regressions."""
from __future__ import annotations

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
import audio_meter  # noqa: E402
import automation  # noqa: E402
import db  # noqa: E402
import instruments  # noqa: E402
import master  # noqa: E402
import midi_io  # noqa: E402
import midi_tools  # noqa: E402
import sample_prep as sp  # noqa: E402


SR = 48000


def float_wav(bits, extensible, values):
    width = bits // 8
    fmt = struct.pack("<HHIIHH", 0xFFFE if extensible else 3, 1, SR, SR * width, width, bits)
    if extensible:
        fmt += struct.pack("<HHI", 22, bits, 4) + bytes.fromhex("0300000000001000800000aa00389b71")
    data = struct.pack("<" + ("f" if bits == 32 else "d") * len(values), *values)
    body = (b"WAVEJUNK" + struct.pack("<I", 1) + b"x\0fmt " + struct.pack("<I", len(fmt)) + fmt
            + b"data" + struct.pack("<I", len(data)) + data)
    return b"RIFF" + struct.pack("<I", len(body)) + body


class ParityPrecisionTests(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory()))
        (self.app / "data").mkdir()
        self.source = self.app / "data/source.wav"
        self.track = dict(id="t", kind="audio", gain=1)
        self.clip = dict(id="c", track_id="t", audio_ref_id="a", start_tick=0, length_ticks=960)
        self.ref = dict(id="a", relative_path="data/source.wav")
        self.project = dict(id="p", bpm=120, revision=1, tracks=[self.track], clips=[self.clip],
                            notes=[], audio_refs=[self.ref])

    def database(self):
        con = db.connect(str(self.app / "data/test.db"))
        self.addCleanup(con.close)
        con.execute("INSERT INTO daw_projects VALUES ('p','Parity',120,1,0,0)")
        for section in ("tracks", "audio_refs"):
            for record in self.project[section]:
                con.execute("INSERT INTO daw_records VALUES ('p',?,?,?)",
                            (section, record["id"], json.dumps(record)))
        return con

    def render(self, **args):
        return ar.render_arrangement(self.app, self.project, dict(sample_rate=SR, master_gain=1, **args))

    def mix(self):
        result = self.render(bit_depth=32, bypass_master_limiter=True)
        return sp.read_wav_stereo_float(self.app / result["relative_path"])[0]

    def test_float_render_round_trip_and_reference(self):
        signal = [.2 * math.sin(math.tau * 1000 * i / SR) for i in range(SR)]
        sp.write_wav_stereo_pcm24(self.source, signal, signal, SR)
        path = self.app / self.render(bit_depth=32)["relative_path"]
        meter = audio_meter.analyze_wav(self.app, {"wav_path": str(path)})
        self.assertEqual((meter["bit_depth"], meter["frames"]), (32, SR))
        self.assertAlmostEqual(meter["peak_linear"], .2, places=6)
        self.assertAlmostEqual(meter["integrated_lufs"], -14, delta=.1)
        profile = master.analyze_reference_profile(self.app, path)
        self.assertEqual(profile["integrated_lufs"], meter["integrated_lufs"])
        self.assertEqual(max(profile["bands"], key=profile["bands"].get), "mid")
        left, right, rate = sp.read_wav_stereo_float(path)
        self.assertEqual((len(left), rate), (SR, SR))
        self.assertEqual(left, right)
        self.assertAlmostEqual(left[12], .2, places=6)
        imported = self.app / "data/imported.wav"
        info, peaks = sp.convert_import(path, imported, sp.MAX_SAMPLE_BYTES)
        self.assertEqual((info["sample_width"], max(peaks)), (3, 20))
        self.assertEqual(sp.read_wav_stereo_float(imported)[0], left)
        self.ref["relative_path"] = path.relative_to(self.app).as_posix()
        self.assertEqual(self.mix(), left)

    def test_float_formats_padding_and_malformed_chunks(self):
        for bits, extensible in ((32, True), (64, False), (64, True)):
            values = [-.25, 1.25, 0.0, 2**-22]
            self.source.write_bytes(float_wav(bits, extensible, values))
            self.assertEqual(sp.read_wav_stereo_float(self.source), (values, values, SR))
            meter = audio_meter.analyze_wav(self.app, {"wav_path": self.ref["relative_path"]})
            self.assertEqual((meter["bit_depth"], meter["peak_linear"]), (bits, 1.25))
            self.assertEqual(meter["clipping_sample_count"], 1)
        valid = float_wav(64, True, [.125])
        self.source.write_bytes(valid)
        with patch.object(audio_meter, "MAX_WAV_BYTES", len(valid) - 1), self.assertRaises(sp.SamplePrepError):
            sp.read_wav_stereo_float(self.source)
        for bad in (valid[:-1], valid.replace(b"data\x08", b"data\x07"),
                    valid.replace(b"JUNK\x01", b"JUNK\xff"), valid.replace(b"\x9b\x71", b"\x9b\x70"),
                    float_wav(32, False, [math.nan]), float_wav(64, False, [math.inf])):
            self.source.write_bytes(bad)
            with self.assertRaises(sp.SamplePrepError):
                sp.read_wav_stereo_float(self.source)
            with self.assertRaises(audio_meter.AudioMeterError):
                audio_meter.analyze_wav(self.app, {"wav_path": self.ref["relative_path"]})

    def test_pcm32_import_keeps_low_bits_and_split_writes_pcm24(self):
        with wave.open(str(self.source), "wb") as wav:
            wav.setparams((1, 4, SR, 0, "NONE", ""))
            wav.writeframes(struct.pack("<ii", 256, -256) * 1200)
        target = self.app / "data/converted.wav"
        info, _ = sp.convert_import(self.source, target, sp.MAX_SAMPLE_BYTES)
        self.assertEqual(info["sample_width"], 3)
        self.assertEqual(sp.read_wav_stereo_float(target)[0][:2], [2**-23, -(2**-23)])
        result = sp.split_audio_to_stems(self.database(), self.project, {"audio_ref_id": "a"}, self.app)
        self.assertEqual(len(result["stems"]), 3)
        for stem in result["stems"]:
            with wave.open(str(self.app / stem["relative_path"]), "rb") as wav:
                self.assertEqual(wav.getparams()[:4], (2, 3, SR, 2400))

    def test_set_pad_gain_gate_release_and_implicit_sampler(self):
        sp.write_wav_stereo_pcm24(self.source, [.25] * 12000, [.25] * 12000, SR)
        self.clip.pop("audio_ref_id")
        self.track.update(kind="sampler", drum_pads=[dict(note=36, gain=1)])
        self.project["notes"] = [dict(id="n", clip_id="c", start_tick=0, length_ticks=48, pitch=36, velocity=127)]
        con = self.database()

        def edit(revision, mode, db_level):
            args = dict(action="set_pad", track_id="t", note=36, audio_ref_id="a", gain_db=db_level,
                        play_mode=mode, pad={"release_s": .02}, expected_revision=revision, request_id=mode)
            result = instruments.instrument_action(self.app, con, self.project, args)
            stored = json.loads(con.execute("SELECT record_json FROM daw_records WHERE section='tracks'").fetchone()[0])
            self.track.update(stored)
            pad = stored["drum_pads"][0]
            self.assertEqual(pad, result["pad"])
            self.assertEqual((pad["gain_db"], pad["play_mode"]), (db_level, mode))
            self.assertEqual(pad["gain"], round(10 ** (db_level / 20), 6))

        edit(1, "one_shot", 0)
        full = self.mix()
        edit(2, "gate", -6)
        gated = self.mix()
        self.assertGreater(full[9000], .1)
        self.assertAlmostEqual(gated[500] / full[500], 10 ** (-6 / 20), places=5)
        self.assertAlmostEqual(gated[2880], gated[500] / 2, places=6)
        self.assertFalse(any(gated[3360:]))
        self.track.pop("instrument")
        self.assertEqual(self.mix(), gated)
        self.track["drum_pads"] = [dict(note=36, audio_ref_id="a", gain_db=-6)]
        self.assertAlmostEqual(self.mix()[500], .25 * 10 ** (-6 / 20), places=6)

    def test_unassigned_sampler_layers_and_round_robin(self):
        for name, value in (("source", .25), ("alternate", -.25)):
            sp.write_wav_stereo_pcm24(self.app / f"data/{name}.wav", [value] * 2000, [value] * 2000, SR)
        self.project["audio_refs"].append(dict(id="b", relative_path="data/alternate.wav"))
        self.clip.pop("audio_ref_id")
        self.track.update(kind="sampler", drum_pads=[dict(
            note=36, round_robin=["a", "b"], velocity_layers=[dict(min_vel=1, max_vel=60, audio_ref_id="b")])])
        self.project["notes"] = [dict(clip_id="c", pitch=36, start_tick=i*120, length_ticks=48, velocity=v)
                                 for i, v in enumerate((127, 50, 127, 127))]
        data = self.mix()
        self.assertEqual([math.copysign(1, data[i*6000+500]) for i in range(4)], [1, -1, -1, 1])
        self.assertNotIn("instrument", self.track)

    def test_sampler_validation(self):
        for invalid in ({"gain_db": -49}, {"gain_db": 25}, {"gain_db": True}, {"play_mode": "loop"}):
            with self.assertRaises(midi_tools.MidiToolsError):
                midi_tools.validate_sampler_pad(invalid)
        self.assertEqual(midi_tools.validate_sampler_pad({"gain_db": 24})["gain"], 4)
        self.assertEqual(midi_tools.validate_sampler_pad({"gain_db": 6, "gain": .5})["gain"], .5)

    def test_fade_curves_on_both_edges(self):
        sp.write_wav_stereo_pcm24(self.source, [.25] * SR, [.25] * SR, SR)
        self.clip.update(fade_in_ticks=480, fade_out_ticks=480)
        for key in ("fade_in_curve", "fade_out_curve"):
            for invalid in (-1.01, 1.01, True, math.nan):
                with self.assertRaises(ValueError):
                    automation.validate_clip_record({key: invalid})
        for backend in (ar._np, None):
            with patch.object(ar, "_np", backend):
                for curve in (-1, 0, 1):
                    self.clip.update(automation.validate_clip_record(dict(fade_in_curve=curve, fade_out_curve=curve)))
                    data = self.mix()
                    expected = .25 * .5 ** (2.0 ** (-2.0 * curve))
                    self.assertAlmostEqual(data[12000], expected, places=7)
                    self.assertAlmostEqual(data[-12001], expected, places=7)

    def test_probability_matches_fnv_in_export_performance_and_mix(self):
        self.clip.pop("audio_ref_id")
        self.track.update(kind="midi")
        notes = [dict(id=f"toma-ñ{i}", clip_id="c", pitch=60+i, start_tick=240*i, length_ticks=48,
                      probability=p) for i, p in enumerate([0.0, 1.0, None] + [.5] * 7)]
        self.clip["length_ticks"] = 240 * len(notes)
        self.project["notes"] = notes
        expected = []
        for note in notes:
            key = f"{note['id']}:{note['pitch']}:{note['start_tick']}"
            h = 2166136261
            for byte in key.encode("utf-8"):
                h = ((h ^ byte) * 16777619) & 0xFFFFFFFF
            p = note["probability"]
            fired = p is None or h / 2**32 < p
            self.assertEqual(midi_io.note_triggers(note), fired)
            self.assertFalse(midi_io.note_triggers(dict(note, probability=h / 2**32)))
            if fired:
                expected.append(note["pitch"])
        self.assertGreater(len(expected), 2)
        self.assertLess(len(expected), len(notes) - 1)
        self.assertEqual([n["pitch"] for n in midi_io.parse(midi_io.build(self.project))], expected)
        gates, _ = instruments._performance(self.project, SR)
        self.assertEqual([g[2] for g in gates], expected)
        loop = dict(self.clip, loop_enabled=True, length_ticks=5760)
        hits = [dict(notes[1], start_tick=0), dict(notes[0], start_tick=2400)]
        self.assertEqual([start for _, start, _ in midi_io.clip_note_events(loop, hits)], [0, 3840])
        with patch.object(ar.midi_render, "render_track_wav", return_value=None):
            data = self.mix()
            self.assertEqual(data, self.mix())
        for i, note in enumerate(notes):
            self.assertEqual(any(data[i*12000:(i+1)*12000]), note["pitch"] in expected)

    def test_loudness_corrects_limiter_loss_and_resumes(self):
        # Dense impulses force substantial gain reduction on an otherwise quiet tone.
        signal = [.85 if i % 6000 == 3000 else .05 * math.sin(math.tau * 440 * i / SR) for i in range(SR)]
        sp.write_wav_stereo_pcm24(self.source, signal, signal, SR)
        result = self.render(target_lufs=-14.0, true_peak_ceiling_dbtp=-1.0)
        meter = audio_meter.analyze_wav(self.app, {"wav_path": result["relative_path"]})
        self.assertAlmostEqual(meter["integrated_lufs"], -14, delta=1)
        self.assertLessEqual(meter["true_peak_dbtp"], -1.0)
        with patch.object(ar, "CHUNK_SECONDS", .26), patch.object(ar, "time") as clock:
            clock.monotonic.side_effect = count()
            job = self.render(target_lufs=-14, max_wall_seconds=.2)
            for _ in range(20):
                if job["done"]:
                    break
                last = job["progress_pct"]
                job = self.render(job_id=job["job_id"], max_wall_seconds=.2)
                self.assertGreater(job["progress_pct"], last)
            self.assertTrue(job["done"])
            self.assertEqual(job["sha256"], result["sha256"])
