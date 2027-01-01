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
        self.assertLessEqual(atmosphere["gain"], .30)
        self.assertGreaterEqual(next(e["frequency"] for e in atmosphere["fx_chain"] if e["type"] == "highpass"), 220)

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
        self.assertEqual(manifest["version"],"1.5.1")
        self.assertEqual(len(manifest["tools"]),34)
        self.assertEqual(manifest["python"]["requirements"],[])
        docs = (ROOT/"docs/SKILL.md").read_text(encoding="utf-8")
        for t in manifest["tools"]:
            self.assertIn(f"### {t['name']}\n",docs)


if __name__ == "__main__":
    unittest.main()
