"""End-to-end regressions for MIDI storage, project clocks and printed audio."""
from __future__ import annotations

import base64
from contextlib import closing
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

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

import arrangement_render as ar  # noqa: E402
import audio_analysis  # noqa: E402
import audio_meter  # noqa: E402
import elastic  # noqa: E402
import midi_io  # noqa: E402
import midi_render as mr  # noqa: E402
import music_theory  # noqa: E402
import sample_prep as sp  # noqa: E402
from test_backend import call, main, make_context, mk, put  # noqa: E402
from timemap import TimeMap  # noqa: E402

MANIFEST = json.loads((ROOT / "rocko-app.json").read_bytes())
TOOLS = {t["name"]: t for t in MANIFEST["tools"]}
HOST = Path(ROOT.anchor) / "AgentRocko/src/agent_rocko"
if (HOST / "rocko_apps_contracts.py").is_file():
    sys.path.append(str(HOST))
    import rocko_apps_contracts as host
else:
    host = None


def smf(events):
    body = events + b"\x00\xff\x2f\x00"
    return struct.pack(">4sIHHH4sI", b"MThd", 6, 0, 1, 480, b"MTrk", len(body)) + body


def timeline(bpm=120, curve="step"):
    return dict(id="timeline", tempo_map=[dict(tick=0, bpm=bpm, curve=curve), dict(tick=480, bpm=60)],
                meter_map=[dict(tick=0, numerator=3, denominator=4)])


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory()))
        self.ctx = make_context(self.app)
        self.pid, self.rev = mk(self.ctx)
        self.ids = count()

    def invoke(self, tool, **args):
        result = call(self.ctx, tool, project_id=self.pid, **args)
        self.assertTrue(result["ok"], result.get("error"))
        self.assertLess(len(json.dumps(result).encode()), 36_000)
        if host:
            host.validate_tool_arguments(TOOLS[tool]["output_schema"], result)
        return result

    def write(self, tool, **args):
        result = self.invoke(tool, expected_revision=self.rev, request_id=f"write-{next(self.ids)}", **args)
        self.rev = result["revision"]
        return result

    def read(self, section):
        records = []
        while True:
            page = self.invoke("project_read", section=section, offset=len(records), limit=500)
            self.assertEqual(page["revision"], self.rev)
            for raw in page["records"]:
                self.assertLessEqual(len(raw.encode()), 16_384)
                records.append(json.loads(raw))
            if len(records) == page["total"]:
                return records
            self.assertTrue(page["records"], "Pagination made no progress")

    def export(self):
        data = bytearray()
        while True:
            page = self.invoke("midi_export", offset=len(data))
            data.extend(base64.b64decode(page["base64"]))
            if page["done"]:
                return midi_io.parse(bytes(data))

    def test_dense_cc_file_is_loadable_and_lossless(self):
        raw = smf(b"".join(bytes((1, 0xB0, 11, i % 128)) for i in range(1200)))
        self.assertEqual(len(raw), 4826)
        receipt = self.write("midi_import", track_id="t1", offset=0, done=True,
                             base64=base64.b64encode(raw).decode())
        self.assertTrue(receipt["warnings"])
        all_records = {sec: self.read(sec) for sec in main.SECTIONS}
        clips = [c for c in all_records["clips"] if c["id"].startswith(receipt["clip_id"])]
        self.assertGreater(len(clips), 1)
        self.assertEqual(len(clips), receipt["clips_imported"])
        expected = midi_io.parse(raw).cc_events
        self.assertEqual([e for clip in clips for e in clip["cc_events"]], expected)
        self.assertEqual(self.export().cc_events, expected)

    def test_bend_pressure_and_notes_stay_on_grid_across_pages(self):
        events = b"\x00\x90\x46\x64" + b"".join(
            bytes((3, 0xE0, i % 128, 64, 0, 0xA0, 70, i % 128, 0, 0xD0, 32)) for i in range(800))
        raw = smf(events + b"\x00\x80\x46\x00")
        receipt = self.write("midi_import", track_id="t1", offset=0, done=True,
                             base64=base64.b64encode(raw).decode())
        self.assertEqual(receipt["notes_imported"], 1)
        self.read("clips")
        notes = [n for n in self.read("notes") if n["clip_id"] == receipt["clip_id"]]
        self.assertEqual([n["length_ticks"] for n in notes], [2400])
        parsed, expected = self.export(), midi_io.parse(raw)
        self.assertEqual(parsed.pitch_bend, expected.pitch_bend)
        self.assertEqual(parsed.aftertouch, expected.aftertouch)

    def test_oversize_note_rolls_back_clip_and_revision(self):
        notes = midi_io.ParsedMidi()
        notes.append(dict(pitch=60, start_tick=0, length_ticks=40, extra="x" * 16_384))
        before = self.read("clips")
        with patch.object(midi_io, "parse", return_value=notes):
            result = call(self.ctx, "midi_import", project_id=self.pid, expected_revision=self.rev,
                          request_id="bad", track_id="t1", offset=0, base64="", done=True)
        self.assertEqual(result["error"]["code"], "daw.too_large")
        self.assertEqual(self.read("clips"), before)

    def test_set_pad_keeps_sampler_notes_in_smf(self):
        original = self.export()
        self.write("instrument_action", action="set_pad", track_id="t1", pad_json=json.dumps({"note": 60}))
        self.assertEqual(self.read("tracks")[0]["kind"], "sampler")
        self.write("project_edit", edits=[
            put("tracks", dict(id="audio", kind="audio")), put("tracks", dict(id="kit", kind="midi")),
            put("clips", dict(id="kitclip", track_id="kit", length_ticks=100)),
            put("notes", dict(id="hit", clip_id="kitclip", pitch=36, start_tick=50, length_ticks=10)),
        ])
        parsed = self.export()
        self.assertEqual([n for n in parsed if n["pitch"] != 36], original)
        self.assertEqual([n["pitch"] for n in parsed], [60, 36, 64])
        self.assertEqual(len(parsed.clips), 2)

    def test_stems_freeze_and_bounce_share_the_project_clock(self):
        self.write("project_edit", edits=[put("meta", timeline()),
                   put("clips", dict(id="c1", track_id="t1", start_tick=0, length_ticks=960))])
        with patch.object(mr, "render_track_wav", return_value=None):
            stems = self.write("track_action", action="export_stems")["stems"]
            frozen = self.write("track_action", action="freeze", track_id="t1")
            self.write("track_action", action="unfreeze", track_id="t1")
            bounced = self.write("track_action", action="bounce_in_place", track_id="t1")
        self.assertEqual(len(stems), 1)
        for receipt in [*stems, frozen, bounced]:
            self.assertEqual(receipt["duration_s"], 1.5)
            with wave.open(str(self.app / receipt["relative_path"]), "rb") as wav:
                self.assertEqual(wav.getnframes(), wav.getframerate() * 1.5)
                wav.setpos(round(wav.getframerate() * 1.25))
                self.assertTrue(any(wav.readframes(2048)))
        for ref in self.read("audio_refs"):
            self.assertEqual(ref["length_ticks"], 960)
            self.assertAlmostEqual(ref["bars"], 2 / 3, places=4)

    def test_bpm_edit_keeps_ramp_meter_and_later_events(self):
        self.write("project_edit", edits=[put("meta", timeline(curve="linear"))])
        self.write("project_edit", edits=[put("meta", dict(id="project", bpm=160))])
        meta = self.read("meta")[0]
        self.assertEqual(meta["tempo_map"], [dict(tick=0, bpm=160, curve="linear"),
                                            dict(tick=480, bpm=60, curve="step")])
        self.assertEqual(meta["meter_map"], timeline()["meter_map"])
        self.assertEqual(self.export().tempo_map, meta["tempo_map"])
        self.assertAlmostEqual(TimeMap(160, meta["tempo_map"]).tick_to_seconds(480),
                               60 * math.log(160 / 60) / 100)
        self.write("project_edit", edits=[put("meta", dict(meta, id="project", bpm=150))])
        self.assertEqual(self.export().tempo_map[0], dict(tick=0, bpm=150, curve="linear"))

    def test_origin_insert_and_explicit_timeline_precedence(self):
        with closing(main.db.connect(self.ctx["db_path"])) as con:
            main._put_record(con, self.pid, "meta", dict(id="timeline", tempo_map=[dict(tick=480, bpm=60)]))
            con.commit()
        self.write("project_edit", edits=[put("meta", dict(id="project", bpm=160))])
        self.assertEqual([p["bpm"] for p in self.read("meta")[0]["tempo_map"]], [160, 60])
        for reverse in (False, True):
            edits = [put("meta", dict(id="project", bpm=130 + int(reverse))), put("meta", timeline(85))]
            self.write("project_edit", edits=edits[::-1] if reverse else edits)
            self.assertEqual(self.export().tempo_map[0]["bpm"], 85)
        self.write("project_edit", edits=[put("meta", dict(id="timeline", tempo_map=[dict(tick=0, bpm=120)]))])
        self.write("project_edit", edits=[put("meta", dict(id="project", bpm=160))])
        self.assertEqual(self.export().tempo_map, [dict(tick=0, bpm=160, curve="step")])

    def test_auto_fallback_bypasses_smf_expansion_cap_and_reports_event_limit(self):
        self.write("project_edit", edits=[put("clips", dict(id="c1", track_id="t1", length_ticks=30000,
                                                            loop_enabled=True, loop_length_ticks=1))])
        with (patch.object(mr, "_find_fluidsynth", return_value=None), patch.object(mr, "MAX_BUILTIN_EVENTS", 2),
              patch.object(mr, "_add_melodic_note") as synth):
            receipt = self.invoke("midi_render", engine="auto")
        self.assertEqual(receipt["engine"], "builtin")
        self.assertTrue(receipt["truncated"])
        self.assertIn("event", receipt["warnings"][0])
        self.assertEqual(synth.call_count, 2)

    def test_sample_prep_accepts_every_declared_scale(self):
        with patch.object(main, "_warm_preview_cache"):
            for preset in ("phrygian_stab", "dark_drone"):
                for scale in TOOLS["sample_prep"]["input_schema"]["properties"]["scale"]["enum"]:
                    with self.subTest(preset=preset, scale=scale):
                        receipt = self.invoke("sample_prep", synth_preset=preset, scale=scale, bpm=320, target_bars=.25)
                        self.rev = receipt["revision"]
                refs = [ref["scale"] for ref in self.read("audio_refs") if ref["synth_preset"] == preset]
                self.assertCountEqual(refs, list(music_theory.SCALES))


class AudioTests(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory()))
        (self.app / "data").mkdir()
        self.source = self.app / "data/source.wav"
        self.project = dict(id="p", bpm=120, revision=1, tracks=[dict(id="t", kind="midi")],
                            clips=[dict(id="c", track_id="t", length_ticks=1920)],
                            notes=[dict(clip_id="c", pitch=65, start_tick=960, length_ticks=480)],
                            meta=[timeline()])

    def test_builtin_tempo_map_onsets_gates_and_complete_receipt(self):
        self.project["notes"].append(dict(clip_id="c", pitch=61, start_tick=0, length_ticks=960))
        for curve in ("step", "linear"):
            self.project["meta"] = [timeline(curve=curve)]
            expected = 1.5 if curve == "step" else 1 + math.log(2)
            with patch.object(mr, "_add_melodic_note") as synth, patch.object(mr, "MAX_BUILTIN_EVENTS", 2):
                receipt = mr.render_builtin(self.app, self.project)
            self.assertFalse(receipt["truncated"])
            self.assertEqual(receipt["warnings"], [])
            first, second = synth.call_args_list
            self.assertEqual(first.args[3], int(expected * mr.SAMPLE_RATE))
            self.assertEqual(second.args[2], int(expected * mr.SAMPLE_RATE))
            self.assertAlmostEqual(second.args[3], mr.SAMPLE_RATE, delta=1)
            self.assertAlmostEqual(receipt["duration_s"], expected + 1.6, places=3)

    def test_duration_cap_catches_omitted_gate_crossing_gate_and_release(self):
        for cap in (1.0, 2.0, 2.6):
            with patch.object(mr, "MAX_BUILTIN_SECONDS", cap):
                receipt = mr.render_builtin(self.app, self.project)
            self.assertTrue(receipt["truncated"])
            self.assertIn("seconds", receipt["warnings"][0])
            self.assertLessEqual(receipt["duration_s"], cap)
        with patch.object(mr, "MAX_BUILTIN_VOICE_SECONDS", .5):
            receipt = mr.render_builtin(self.app, self.project)
        self.assertTrue(receipt["truncated"])
        self.assertIn("voice", receipt["warnings"][0])

    def test_builtin_expands_more_than_20000_events_beyond_three_minutes(self):
        self.project["meta"] = []
        self.project["notes"][0].update(start_tick=0, length_ticks=1)
        self.project["clips"][0].update(loop_enabled=True, loop_length_ticks=10, length_ticks=210000)
        starts = []
        with (patch.object(mr, "SAMPLE_RATE", 1000),
              patch.object(mr, "_add_melodic_note", lambda *args: starts.append(args[2]))):
            receipt = mr.render_builtin(self.app, self.project)
        self.assertFalse(receipt["truncated"])
        self.assertGreater(receipt["duration_s"], 180)
        self.assertEqual(len(starts), 21_000)
        self.assertEqual(starts[-1], int(209990 / 960 * 1000))

    def test_three_quarter_meter_sets_implicit_loop_period(self):
        self.project["notes"][0].update(start_tick=0, length_ticks=120)
        self.project["clips"][0].update(loop_enabled=True, cc_events=[dict(tick=0, cc=1, value=50)])
        parsed = midi_io.parse(midi_io.build(self.project))
        self.assertEqual([n["start_tick"] for n in parsed], [0, 1440])
        self.assertEqual([e["tick"] for e in parsed.cc_events], [0, 1440])
        with patch.object(mr, "_add_melodic_note") as synth:
            mr.render_builtin(self.app, self.project)
        self.assertEqual([c.args[2] for c in synth.call_args_list], [0, int(2.5 * mr.SAMPLE_RATE)])

    def test_float32_and_float64_analysis_seam_and_elastic(self):
        rate = 8000
        for width, code in ((4, "f"), (8, "d")):
            frames = rate + 2
            samples = [v for i in range(rate) for v in (.5 * math.sin(i * .3), .25 * math.cos(i * .3))]
            samples.extend([.625, -.75, .625, -.75])
            data = struct.pack(f"<{frames * 2}{code}", *samples)
            fmt = struct.pack("<HHIIHH", 3, 2, rate, rate * width * 2, width * 2, width * 8)
            self.source.write_bytes(b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
                                    + struct.pack("<I", 16) + fmt + b"data" + struct.pack("<I", len(data)) + data)
            with patch.object(audio_meter, "decode_float_stereo", wraps=audio_meter.decode_float_stereo) as decode:
                left, right, _, total, _, tail_l, tail_r = audio_analysis._read_prefix(self.source, 1)
            self.assertEqual([len(c.args[0]) for c in decode.call_args_list], [rate * 2 * width, 4 * width])
            self.assertEqual((len(left), len(right), total), (rate, rate, frames))
            self.assertEqual((tail_l, tail_r), ([.625] * 2, [-.75] * 2))
            stats = audio_analysis.analyze_audio_file(self.source, read_only=True)
            self.assertEqual(stats["peak_linear"], .75)
            result, info = elastic.render_warped_wav(self.app, self.source, mode="varispeed")
            self.assertEqual(info["frames"], frames)
            actual_l, actual_r, sr = sp.read_wav_stereo_float(result)
            self.assertEqual(sr, rate)
            self.assertAlmostEqual(actual_l[100], left[100], places=5)
            self.assertAlmostEqual(actual_r[100], right[100], places=5)

    def source_audio(self, impulses=False):
        rate = 48000
        signal = [.85 if impulses and i % 3300 == 1650 else .05 * math.sin(math.tau * 440 * i / rate)
                  for i in range(rate)]
        sp.write_wav_stereo_pcm24(self.source, signal, signal, rate)
        self.project.update(tracks=[dict(id="t", kind="audio", gain=1)], meta=[], notes=[],
                            clips=[dict(id="c", track_id="t", audio_ref_id="a", start_tick=0, length_ticks=960)],
                            audio_refs=[dict(id="a", relative_path="data/source.wav")])

    def verify_levels(self, receipt):
        actual = audio_meter.analyze_wav(self.app, {"wav_path": receipt["relative_path"]})
        for name in ("integrated_lufs", "true_peak_dbtp"):
            self.assertEqual(receipt["final_" + name], actual[name])
        self.assertLessEqual(receipt["final_true_peak_dbtp"], -1.0)

    def test_lufs_endpoints_and_written_pcm_including_float(self):
        self.source_audio()
        for target, depth in ((-4, 16), (-36, 24), (-14, 32)):
            receipt = ar.render_arrangement(self.app, self.project, dict(target_lufs=target, bit_depth=depth,
                                                                          sample_rate=48000))
            self.verify_levels(receipt)
            self.assertAlmostEqual(receipt["final_integrated_lufs"], target, delta=.05)
        for bad in (-36.01, -3.99, True, float("nan")):
            with self.assertRaises(ar.ArrangementRenderError):
                ar.render_arrangement(self.app, self.project, {"target_lufs": bad})
        limited = ar.render_arrangement(self.app, self.project, dict(target_lufs=-4, true_peak_ceiling_dbtp=-12))
        self.verify_levels(limited)
        self.assertLessEqual(limited["final_true_peak_dbtp"], -12)
        self.assertIn("render.lufs_target_missed", [w["code"] for w in limited["warnings"]])

    def test_limiter_second_refinement_and_meter_resume(self):
        self.source_audio(impulses=True)
        args = dict(sample_rate=48000, bit_depth=24, master_gain=1, target_lufs=-14)
        whole = ar.render_arrangement(self.app, self.project, args)
        self.verify_levels(whole)
        self.assertAlmostEqual(whole["final_integrated_lufs"], -14, delta=.75)
        with patch.object(ar, "CHUNK_SECONDS", .26), patch.object(ar, "time") as timer:
            timer.monotonic.side_effect = count()
            receipt = ar.render_arrangement(self.app, self.project, dict(args, max_wall_seconds=.2))
            for _ in range(20):
                if receipt["done"]:
                    break
                prev = receipt["progress_pct"]
                receipt = ar.render_arrangement(self.app, self.project,
                                                dict(job_id=receipt["job_id"], max_wall_seconds=.2))
                self.assertGreater(receipt["progress_pct"], prev)
        self.assertTrue(receipt["done"])
        self.assertEqual(receipt["sha256"], whole["sha256"])
        self.verify_levels(receipt)


class ContractTests(unittest.TestCase):
    def test_manifest_scale_catalog_and_render_limits(self):
        raw = (ROOT / "rocko-app.json").read_bytes()
        self.assertLessEqual(len(raw), 58_000)
        manifest = json.loads(raw)
        if host:
            host.validate_manifest_dict(manifest, expected_app_id="rocko-daw")
        self.assertEqual(manifest["python"]["requirements"], [])
        props = {t["name"]: t["input_schema"]["properties"] for t in manifest["tools"]}
        scales = props["sample_prep"]["scale"]["enum"]
        self.assertEqual(len(scales), 18)
        self.assertEqual(scales, list(music_theory.SCALES))
        self.assertEqual(scales, props["arrangement_plan"]["scale"]["enum"])
        self.assertEqual(props["arrangement_render"]["target_lufs"], dict(type="number", minimum=-36, maximum=-4))
        for field in ("final_integrated_lufs", "final_true_peak_dbtp"):
            self.assertEqual(TOOLS["arrangement_render"]["output_schema"]["properties"][field], dict(type="number"))

    def test_documented_catalog_and_evaluation_receipts(self):
        docs = (ROOT / "docs/SKILL.md").read_text(encoding="utf-8")
        self.assertNotRegex(docs, r"(?i)\bwave\b|dual-gpu")
        genres = TOOLS["producer_session"]["input_schema"]["properties"]["genre"]["enum"]
        self.assertEqual(len(genres), 19)
        for tool in ("arrangement_plan", "arrangement_apply"):
            section = docs.split("### " + tool + "\n", 1)[1].split("### ", 1)[0]
            self.assertIn("genre?:" + "|".join(genres), section)
        for field in ("aligned_words", "word_coverage", "full_song_evaluated", "evaluated_duration_s"):
            self.assertIn(field, docs)


if __name__ == "__main__":
    unittest.main()
