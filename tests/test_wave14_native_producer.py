"""Native producer regressions covering the tool boundary and persisted session."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_backend import ROOT, call, main, make_context, put, records
from test_wave_c_ai_producer import SCHEMAS, validate_tool_arguments
import audio_analysis
import producer
import sample_prep


DARK = "dark hypnotic intense driving minimal techno"
BRIGHT = "bright lush rich melodic euphoric"
SETTINGS = dict(style="dark_minimal_techno", bpm=128, root="F", scale="phrygian", bars=64)


class NativeProducerTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.ctx = make_context(self.folder)
        created = call(self.ctx, "project_create", name="Native test", bpm=128)
        self.assertTrue(created["ok"], created)
        self.pid, self.rev = created["project_id"], created["revision"]

    def invoke(self, tool="producer_session", *, read=False, **args):
        args = {"project_id":self.pid,**args}
        result = call(dict(self.ctx, read_only=read), tool, **args)
        self.assertLess(len(json.dumps(result, allow_nan=False).encode()), 36000)
        if validate_tool_arguments:
            validate_tool_arguments(SCHEMAS[tool]["input_schema"],args)
            validate_tool_arguments(SCHEMAS[tool]["output_schema"],result)
        return result

    def test_same_settings_opposite_briefs(self):
        dark = self.invoke(action="plan", prompt=DARK, read=True, **SETTINGS)
        bright = self.invoke(action="plan", prompt=BRIGHT, read=True, **SETTINGS)
        for plan in (dark, bright):
            self.assertTrue(plan["ok"], plan)
            self.assertEqual(plan["musical_brief"]["bpm"], 128)
            self.assertEqual(plan["musical_brief"]["root"], "F")
        d, b = dark["musical_brief"], bright["musical_brief"]
        self.assertEqual((d["density"], d["harmonic_mode"], d["max_foreground_melodies"]), ("minimal", "pedal", 1))
        self.assertEqual((b["density"], b["harmonic_mode"], b["max_foreground_melodies"]), ("dense", "progressive", 3))
        self.assertGreaterEqual(d["darkness"], .78)
        self.assertGreaterEqual(d["drive"], .85)
        self.assertLessEqual(b["darkness"], .3)
        self.assertEqual(len({c["name"] for c in dark["chords"]}), 1)
        self.assertGreater(len({c["name"] for c in bright["chords"]}), 1)
        self.assertNotEqual(dark["tracks"], bright["tracks"])
        self.assertNotEqual(dark["provenance"]["planned_clips"], bright["provenance"]["planned_clips"])
        self.assertNotEqual(dark["provenance"]["automation"], bright["provenance"]["automation"])
        atmosphere = next(t for t in dark["tracks"] if t["preset"] == "dark_drone")
        self.assertLessEqual(atmosphere["gain"], .85)
        self.assertLessEqual(next(e["frequency"] for e in atmosphere["fx_chain"] if e["type"] == "highpass"), 90)
        self.assertLessEqual(next(e["frequency"] for e in atmosphere["fx_chain"] if e["type"] == "lowpass"), 1500)
        self.assertEqual(atmosphere.get("sidechain_source_track_id"), "kick")

    def test_real_minimal_commit_audition_and_subtractive_revision(self):
        plan = self.invoke(action="plan", prompt=DARK, **SETTINGS)
        with patch.object(main, "_warm_preview_cache"):
            result = self.invoke(action="commit", prompt=DARK, request_id="native", expected_revision=self.rev, **SETTINGS)
        self.assertTrue(result["ok"], result)
        self.rev = result["revision"]
        tracks = records(self.ctx, self.pid, "tracks")
        clips = records(self.ctx, self.pid, "clips")
        meta = records(self.ctx, self.pid, "meta")[0]
        self.assertEqual(meta["provenance"]["generator"], "rocko_native")
        self.assertEqual(meta["musical_brief"]["max_foreground_melodies"], 1)
        kick = next(t for t in tracks if t.get("role") == "kick")
        sub = next(t for t in tracks if t.get("role") == "rumble")
        self.assertEqual(sub["sidechain_source_track_id"], kick["id"])
        self.assertTrue(producer._has_compressor(sub))
        for tr in (kick, sub):
            tr_clips = [c for c in clips if c["track_id"] == tr["id"]]
            self.assertLess(min(c["start_tick"] for c in tr_clips), 8 * producer.BAR)
            self.assertTrue(all(c["fade_in_ticks"] == c["fade_out_ticks"] == 0 for c in tr_clips))
        self.assertEqual(result["clips_created"], len(plan["provenance"]["planned_clips"]))
        audit = self.invoke(action="audition", read=True)
        self.assertTrue(audit["ok"], audit)
        metrics = audit["audition_metrics"]
        self.assertEqual(metrics["total_bars"], 64)
        self.assertLessEqual(metrics["percent_bars_exceeding_voice_budget"], 10)
        self.assertEqual(metrics["missing_sidechain_compressors"], 0)
        preview = self.invoke(action="audition", render_preview=True, read=True)
        self.assertTrue(preview["ok"], preview)
        self.assertEqual(preview["revision"], self.rev)
        for key in ("integrated_lufs", "true_peak_dbtp", "sub_energy_ratio", "low_mid_energy_ratio"):
            self.assertIn(key,preview["audition_metrics"],preview)
        self.assertEqual(list((self.folder/"data/renders").glob("audition-*.wav")),[])
        rendered = self.invoke("arrangement_render",format="wav",start_seconds=8,end_seconds=9)
        self.assertTrue(rendered["ok"],rendered)
        self.assertEqual(rendered["file_size_bytes"],(self.folder/rendered["relative_path"]).stat().st_size)
        # Insert two independent competing melodic layers spanning the groove.
        edits = []
        for i, role in enumerate(("lead", "chord")):
            tid = f"competing-{i}"
            edits.extend((put("tracks", dict(id=tid, name=role, kind="midi", role=role, gain=.6)),
                          put("clips", dict(id=f"comp-clip-{i}", kind="midi", track_id=tid,
                                           start_tick=8*producer.BAR, length_ticks=40*producer.BAR))))
        edited = self.invoke("project_edit", expected_revision=self.rev, request_id="competition", edits=edits)
        self.assertTrue(edited["ok"], edited)
        self.rev = edited["revision"]
        before = self.invoke(action="audition", read=True)["audition_metrics"]
        self.assertEqual(before["max_foreground_concurrency"], 3)
        self.assertEqual(before["bars_exceeding_voice_budget"], 40)
        cmd = dict(action="revise", prompt="less chaos, darker, more minimal", expected_revision=self.rev, request_id="subtract")
        self.assertEqual(self.invoke(read=True, **cmd)["error"]["code"], "daw.read_only")
        revised = self.invoke(**cmd)
        self.assertTrue(revised["ok"], revised)
        self.assertEqual(revised, self.invoke(**cmd))
        self.assertGreaterEqual(revised["clips_muted"], 2)
        self.assertEqual(revised["revision"], self.rev+1)
        after = self.invoke(action="audition", read=True)["audition_metrics"]
        self.assertEqual(after["max_foreground_concurrency"], 1)
        self.assertLessEqual(after["percent_bars_exceeding_voice_budget"], 10)
        before_groove = [c for c in clips if c["track_id"] in (kick["id"], sub["id"])]
        after_groove = [c for c in records(self.ctx,self.pid,"clips") if c["track_id"] in (kick["id"],sub["id"])]
        self.assertEqual(before_groove,after_groove)
        self.assertEqual(len(records(self.ctx,self.pid,"meta")[0]["provenance"]["revisions"]),1)

    def test_long_plan_ignores_unclassified_and_enforces_budget(self):
        bank = [{"audio_ref_id":role,"role":role,"bars":2} for role in ("kick","rumble","hats","perc","synth","chord","pad","other")]
        args = dict(duration_minutes=180, prompt=DARK, sample_bank=bank, root="F", scale="phrygian")
        plan = self.invoke("arrangement_plan", read=True, **args)
        self.assertTrue(plan["ok"], plan)
        self.assertIn("unclassified",plan["sample_roles_available"])
        self.assertTrue(all(c["audio_ref_id"] != "other" for c in plan["clips"]))
        for section in plan["sections"]:
            self.assertLessEqual(len(set(section["active_roles"]) & {"synth","chord","pad"}),1)
        alternate = self.invoke("arrangement_plan", read=True, **dict(args,root="G",scale="major"))
        self.assertNotEqual(plan["automation"],alternate["automation"])
        brief = self.invoke(action="plan",prompt=DARK,**SETTINGS)["musical_brief"]
        inherited = self.invoke("arrangement_plan",read=True,duration_minutes=15,brief=brief,sample_bank=bank)
        self.assertTrue(inherited["ok"],inherited)
        self.assertEqual(inherited["musical_brief"]["max_foreground_melodies"],1)
        self.assertEqual(inherited["root"],brief["root"])

    def test_long_render_read_and_restricted_paths(self):
        data = self.folder / "data"
        render = data / "renders" / "long.wav"
        render.parent.mkdir(parents=True,exist_ok=True)
        render.write_bytes(b"RIFF")
        # Mock only the size; the real path validation and chunked file read run.
        stat = Path.stat
        limit = sample_prep.MAX_SAMPLE_BYTES
        def fake_stat(path, *a, **kw):
            info = stat(path,*a,**kw)
            if path == render or path == data / "ordinary.wav":
                return type("Stat",(),{**{name:getattr(info,name) for name in dir(info) if name.startswith("st_")}, "st_size":limit+4096})()
            return info
        (data / "ordinary.wav").write_bytes(b"RIFF")
        with patch.object(Path,"stat",fake_stat):
            result = self.invoke("audio_read",relative_path="data/renders/long.wav",limit=4,read=True)
            self.assertTrue(result["ok"],result)
            self.assertEqual(result["total_bytes"],limit+4096)
            self.assertFalse(result["done"])
            self.assertFalse(self.invoke("audio_read",relative_path="data/ordinary.wav",read=True)["ok"])
        self.assertFalse(self.invoke("audio_read",relative_path="data/renders/../ordinary.wav",read=True)["ok"])
        link = render.parent / "linked.wav"
        try:
            link.symlink_to(data / "ordinary.wav")
        except OSError:
            with patch.object(sample_prep,"_is_symlink_or_junction",side_effect=lambda p:p==render):
                self.assertFalse(self.invoke("audio_read",relative_path="data/renders/long.wav",read=True)["ok"])
        else:
            self.assertFalse(self.invoke("audio_read",relative_path="data/renders/linked.wav",read=True)["ok"])

    def test_v152_audition_guardrails_and_large_render_analyze(self):
        # 1. Clean minimal commit has zero quality warnings.
        with patch.object(main, "_warm_preview_cache"):
            committed = self.invoke(action="commit", prompt=DARK, request_id="v152-clean", expected_revision=self.rev, **SETTINGS)
        self.assertTrue(committed["ok"], committed)
        self.rev = committed["revision"]
        clean_audit = self.invoke(action="audition", read=True)["audition_metrics"]
        self.assertEqual(clean_audit["recommendations"], [], clean_audit)

        # 2. Inject every real-world MONOLITH IV failure mode and verify audition catches all of them.
        edits = [
            put("audio_refs", dict(
                id="aref-bad-stem", name="Corroded Bleed", role="fx", bpm=128, bars=4,
                relative_path="data/outputs/samples/fake.wav",
                dsp_applied=["pitch:+3.00st", "warning:varispeed_tempo_shifted", "warning:bleed_gain_capped"],
                analysis=dict(key_root="F#", key_mode="minor", key_confidence=0.82,
                              bpm_estimate=152.4, bpm_confidence=0.72, predicted_role="synth", rms_dbfs=-42.8),
            )),
            put("tracks", dict(
                id="t-bad-fx", name="Corroded Glass", kind="audio", role="fx", gain=1.4,
                fx_chain=[
                    dict(type="lowpass", enabled=True, params=dict(frequency=1800, q=2.6)),
                    dict(type="eq3", enabled=True, params=dict(mid_gain=5.0, mid_freq=1480)),
                ],
            )),
            put("clips", dict(
                id="clip-bad-fx", kind="audio", track_id="t-bad-fx", audio_ref_id="aref-bad-stem",
                relative_path="data/outputs/samples/fake.wav",
                start_tick=8 * producer.BAR, length_ticks=16 * producer.BAR, gain_db=4.0,
            )),
            put("tracks", dict(id="t-bad-midi", name="OutOfKey Pad", kind="midi", role="drone", gain=0.4)),
            put("clips", dict(
                id="clip-bad-midi", kind="midi", track_id="t-bad-midi",
                start_tick=8 * producer.BAR, length_ticks=8 * producer.BAR,
            )),
            # F Phrygian has F(5),Gb(6),Ab(8),Bb(10),C(0),Db(1),Eb(3); A(9) and B(11) are out of scale!
            put("notes", dict(id="n-bad-1", clip_id="clip-bad-midi", pitch=57, velocity=90, start_tick=0, length_ticks=960)),
            put("notes", dict(id="n-bad-2", clip_id="clip-bad-midi", pitch=59, velocity=90, start_tick=960, length_ticks=960)),
            put("tracks", dict(id="t-bad-riser", name="Looped Riser", kind="audio", role="riser", gain=0.6)),
            put("clips", dict(
                id="clip-bad-riser", kind="audio", track_id="t-bad-riser",
                start_tick=16 * producer.BAR, length_ticks=2 * producer.BAR,
                loop_enabled=True, loop_length_ticks=producer.BAR,
            )),
        ]
        edited = self.invoke("project_edit", expected_revision=self.rev, request_id="inject-bad", edits=edits)
        self.assertTrue(edited["ok"], edited)
        self.rev = edited["revision"]
        bad_audit = self.invoke(action="audition", read=True)["audition_metrics"]
        recs = " | ".join(bad_audit["recommendations"])
        self.assertGreaterEqual(bad_audit["max_foreground_concurrency"], 2, bad_audit)
        self.assertIn("Varispeed pitch shift", recs)
        self.assertIn("Weak/bleed source", recs)
        self.assertIn("Key clash", recs)
        self.assertIn("Tempo mismatch", recs)
        self.assertIn("Out-of-scale MIDI notes", recs)
        self.assertIn("Looped riser", recs)
        self.assertIn("Harsh resonance or mid-EQ boost", recs)

        # 2b. Check Opus audit edge cases: unanalyzed external ref, bus Q/stacked EQ, wrong-key dark_drone, 1-in-10 bad MIDI, and revise preserving drone + muting pitched fx bypass.
        bus_id = next(t["id"] for t in records(self.ctx, self.pid, "tracks") if t.get("kind") == "bus")
        bus_rec = next(t for t in records(self.ctx, self.pid, "tracks") if t["id"] == bus_id)
        bus_rec["fx_chain"] = [
            dict(type="eq3", enabled=True, params=dict(mid_gain=2.5, mid_freq=1500)),
            dict(type="eq3", enabled=True, params=dict(mid_gain=2.5, mid_freq=1800)),
        ]
        ten_notes = [
            put("notes", dict(id=f"n10-{i}", clip_id="clip-ten-midi", pitch=(53 if i < 9 else 57),
                              velocity=90, start_tick=i * 240, length_ticks=200))
            for i in range(10)
        ]
        extra_edits = [
            put("tracks", bus_rec),
            put("audio_refs", dict(id="aref-unanal", name="Raw Ext", role="synth", bpm=128, bars=4,
                                   relative_path="data/outputs/samples/ext.wav", dsp_applied=[])),
            put("tracks", dict(id="t-unanal", name="Unanalyzed Ext", kind="audio", role="synth", gain=1.0)),
            put("clips", dict(id="clip-unanal", kind="audio", track_id="t-unanal", audio_ref_id="aref-unanal",
                              relative_path="data/outputs/samples/ext.wav", start_tick=0, length_ticks=4 * producer.BAR)),
            put("audio_refs", dict(id="aref-bad-drone", name="WrongKey Drone", role="fx", synth_preset="dark_drone",
                                   root="F#", scale="minor", bpm=128, bars=4, relative_path="data/outputs/samples/wd.wav", dsp_applied=[])),
            put("tracks", dict(id="t-bad-drone", name="WrongKey Drone", kind="audio", role="fx", preset="dark_drone", gain=0.6)),
            put("clips", dict(id="clip-bad-drone", kind="audio", track_id="t-bad-drone", audio_ref_id="aref-bad-drone",
                              relative_path="data/outputs/samples/wd.wav", start_tick=0, length_ticks=4 * producer.BAR)),
            put("tracks", dict(id="t-ten-midi", name="TenNote", kind="midi", role="synth", gain=0.6)),
            put("clips", dict(id="clip-ten-midi", kind="midi", track_id="t-ten-midi",
                              start_tick=32 * producer.BAR, length_ticks=4 * producer.BAR)),
            *ten_notes,
        ]
        ed2 = self.invoke("project_edit", expected_revision=self.rev, request_id="opus-edges", edits=extra_edits)
        self.assertTrue(ed2["ok"], ed2)
        self.rev = ed2["revision"]
        edge_recs = " | ".join(self.invoke(action="audition", read=True)["audition_metrics"]["recommendations"])
        self.assertIn("Unanalyzed external audio on 'Unanalyzed Ext'", edge_recs)
        self.assertIn(f"Harsh resonance or mid-EQ boost on '{bus_rec['name']}'", edge_recs)
        self.assertIn("Key clash on 'WrongKey Drone'", edge_recs)
        self.assertIn("Out-of-scale MIDI notes on 'TenNote' for F phrygian (1/10 outside scale)", edge_recs)

        # revise must mute pitched role="fx" bypass ('Corroded Glass') while preserving dark_drone low-end!
        rev_res = self.invoke(action="revise", prompt="less chaos, darker, more minimal", expected_revision=self.rev, request_id="rev-opus")
        self.assertTrue(rev_res["ok"], rev_res)
        self.rev = rev_res["revision"]
        clips_after = {c["id"]: c for c in records(self.ctx, self.pid, "clips")}
        self.assertTrue(clips_after["clip-bad-fx"].get("muted"), "revise must mute pitched role='fx' bypass")
        drone_tr = next(t for t in records(self.ctx, self.pid, "tracks") if t.get("preset") == "dark_drone" and t["id"] != "t-bad-drone")
        hp_freq = next(e["params"]["frequency"] for e in drone_tr["fx_chain"] if e["type"] == "highpass")
        lp_freq = next(e["params"]["frequency"] for e in drone_tr["fx_chain"] if e["type"] == "lowpass")
        self.assertLessEqual(hp_freq, 90)
        self.assertLessEqual(lp_freq, 1200)
        self.assertGreaterEqual(drone_tr["gain"], 0.6)

        # 3. media_analyze accepts data/renders/*.wav above 96 MiB via bounded prefix decoding.
        render_wav = self.folder / "data" / "renders" / "huge_render.wav"
        render_wav.parent.mkdir(parents=True, exist_ok=True)
        sr = 44100
        left = [0.2 * __import__("math").sin(2 * __import__("math").pi * 220 * i / sr) for i in range(sr // 2)]
        sample_prep.write_wav_stereo_pcm16(render_wav, left, left, sr)
        orig_stat = Path.stat
        def fake_stat(path, *a, **kw):
            info = orig_stat(path, *a, **kw)
            if path == render_wav:
                return type("Stat", (), {**{n: getattr(info, n) for n in dir(info) if n.startswith("st_")},
                                         "st_size": sample_prep.MAX_SAMPLE_BYTES + 1024 * 1024})()
            return info
        with patch.object(Path, "stat", fake_stat):
            analyzed = self.invoke("media_analyze", relative_path="data/renders/huge_render.wav", read=True)
        self.assertTrue(analyzed["ok"], analyzed)
        self.assertIn("integrated_lufs", analyzed)


class ContextAndManifestTests(unittest.TestCase):
    def test_contextual_penalties(self):
        clean = dict(integrated_lufs=-12,true_peak_dbtp=-2,rms_dbfs=-18,bpm_confidence=1,key_confidence=1,loop_seam_score=1,
                     band_energies={"sub":.1,"low_mid":.2,"mid":.5,"high":.2},predicted_role="synth")
        context = dict(role="synth",density="minimal",existing_roles=[],avoid_sub_mud=True)
        base = audio_analysis.score_candidate(clean,context=context)
        self.assertIn("compatibility",base["breakdown"])
        self.assertNotIn("compatibility",audio_analysis.score_candidate(clean)["breakdown"])
        for data,ctx,note in (
            (dict(clean,band_energies={"sub":.6,"mid":.3,"high":.1}),context,"Low-end clash (<145 Hz) for non-bass role"),
            (dict(clean,rms_dbfs=-40),context,"Weak/bleed melodic energy"),
            (clean,dict(context,existing_roles=["lead"]),"Minimal voice-budget clash"),
        ):
            scored = audio_analysis.score_candidate(data,context=ctx)
            self.assertLess(scored["score"],base["score"])
            self.assertIn(note,scored["notes"])
            self.assertGreaterEqual(scored["score"],0)

    def test_ml_environment_selection_and_c_drive_rejection(self):
        with TemporaryDirectory() as directory:
            app = Path(directory)
            selected = app / "shared/components/runtime/.python-env"
            selected.mkdir(parents=True)
            (selected/"selected.json").write_text('{"environment":"ml"}',encoding="utf-8")
            exe = selected/"ml/bin/python"
            exe.parent.mkdir(parents=True)
            exe.touch()
            with patch.object(audio_analysis.backends,"resolve_state_root",return_value=app/"shared"):
                self.assertEqual(audio_analysis._find_ml_python(app),str(exe))
                local = app/"data/runtime/clap/venv/bin/python"
                local.parent.mkdir(parents=True)
                local.touch()
                self.assertEqual(audio_analysis._find_ml_python(app),str(local))
                local.unlink()
                model = app/"shared/models/clap"
                model.mkdir(parents=True)
                (model/"config.json").touch()
                (model/"model.safetensors").touch()
                self.assertEqual(audio_analysis._local_clap(app),model)
                exe.unlink()
                with patch.object(sys,"executable",r"C:\Python\python.exe"):
                    self.assertIsNone(audio_analysis._find_ml_python(app))

    def test_manifest_and_documentation(self):
        path = ROOT / "rocko-app.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        self.assertLessEqual(path.stat().st_size,65536)
        self.assertEqual(manifest["version"],"2.1.0")
        self.assertEqual(len(manifest["tools"]),39)
        self.assertEqual(manifest["python"]["requirements"],[])
        docs = (ROOT/"docs/SKILL.md").read_text(encoding="utf-8")
        for t in manifest["tools"]:
            self.assertIn(f"### {t['name']}\n",docs)


if __name__ == "__main__":
    unittest.main()
