"""Wave C producer contracts, using real offline renders and an optional Rocko host."""
from contextlib import closing
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

from test_backend import ROOT, call, main, make_context, mk, put, records
import producer

MANIFEST = ROOT / "rocko-app.json"
SCHEMAS = {t["name"]: t for t in json.loads(MANIFEST.read_text(encoding="utf-8"))["tools"]}
# The host is installed separately from the distributable DAW.
HOST_SRC = Path(ROOT.anchor) / "AgentRocko" / "src"
if HOST_SRC.is_dir():
    sys.path.append(str(HOST_SRC))
try:
    from agent_rocko.rocko_apps_contracts import load_manifest_file, validate_tool_arguments
except ModuleNotFoundError as exc:
    if exc.name != "agent_rocko":
        raise
    load_manifest_file = validate_tool_arguments = None


class ProducerTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.ctx = make_context(self.folder)
        self.pid, self.rev = mk(self.ctx)

    def invoke(self, tool="producer_session", *, read=False, **args):
        if args.get("action") != "status":
            args["project_id"] = self.pid
        result = call(dict(self.ctx, read_only=read), tool, **args)
        self.assertLess(len(json.dumps(result, allow_nan=False).encode()), 36000)
        if validate_tool_arguments:
            validate_tool_arguments(SCHEMAS[tool]["input_schema"], args)
            validate_tool_arguments(SCHEMAS[tool]["output_schema"], result)
        return result

    def test_status_plan_and_guards(self):
        status = self.invoke(action="status", read=True)
        self.assertTrue(status["ok"], status)
        self.assertEqual(len(status["styles"]), 7)
        self.assertIn("instant_dsp", status["separators"])
        self.assertIn({"name": "synth_kit", "ready": True}, status["engines"])
        for style in status["styles"]:
            plan = self.invoke(action="plan", style=style, bars=128, read=True)
            self.assertTrue(plan["ok"], plan)
            self.assertLess(len(json.dumps(plan).encode()), 30000)
            self.assertEqual(plan["chords"][-1]["tick"], 126 * producer.BAR)
        for action in ("commit", "generate_takes", "promote_take"):
            self.assertEqual(self.invoke(action=action, read=True)["error"]["code"], "daw.read_only")
            self.assertEqual(self.invoke(action=action)["error"]["code"], "daw.bad_field")
        self.assertEqual(self.invoke(action="plan", bars=15)["error"]["code"], "producer.bad_field")
        self.assertEqual(self.invoke(action="commit", expected_revision=1, request_id="stale")["error"]["code"],
                         "daw.revision_conflict")

    def test_large_plan_bounds_preservation_list(self):
        proj = dict(id=self.pid, revision=self.rev, bpm=120,
                    tracks=[dict(id=str(i), name="\u754c" * 80) for i in range(500)])
        plan = producer.build_session_plan(self.folder, proj, dict(bars=128, prompt="ambient texture"))
        self.assertEqual(plan["style"], "ambient")
        self.assertIn("500 tracks", plan["summary"])
        self.assertIn("truncated", plan["summary"])
        self.assertLess(len(json.dumps(plan).encode()), 30000)

    def test_session_keeps_manual_records_and_replays_once(self):
        before = {sec: records(self.ctx, self.pid, sec) for sec in ("tracks", "clips", "notes")}
        args = dict(style="dub_techno", bars=32, root="G", scale="minor", bpm=127, prompt="warm dub")
        plan = self.invoke(action="plan", read=True, **args)
        self.assertEqual(plan["preserved_tracks"], [{"id": "t1", "name": "Lead"}])
        self.assertEqual(plan["revision"], self.rev)
        cmd = dict(args, action="commit", expected_revision=self.rev, request_id="studio")
        with patch.object(main, "_warm_preview_cache", wraps=main._warm_preview_cache) as warm:
            receipt = self.invoke(**cmd)
            self.assertTrue(receipt["ok"], receipt)
            self.assertEqual(receipt["revision"], self.rev + 1)
            self.assertEqual((receipt["buses_created"], receipt["aux_returns_created"]), (4, 2))
            self.assertEqual(receipt, self.invoke(**cmd))
            self.assertEqual(warm.call_count, len(plan["tracks"]))
        self.assertEqual(self.invoke(**dict(cmd, bars=64))["error"]["code"], "daw.request_conflict")
        for sec, old in before.items():
            self.assertIn(old[0], records(self.ctx, self.pid, sec))
        with closing(sqlite3.connect(self.ctx["db_path"])) as con:
            self.assertEqual(con.execute("SELECT state_revision FROM app_state").fetchone()[0], self.rev + 1)
            self.assertEqual(con.execute("SELECT bpm FROM daw_projects").fetchone()[0], 127)
        tracks = records(self.ctx, self.pid, "tracks")
        groups = {t["id"]: t["name"] for t in tracks if t["kind"] == "bus"}
        self.assertEqual(set(groups.values()), {"BUS: Drums", "BUS: Bass", "BUS: Music", "BUS: FX"})
        returns = {t["id"]: t["fx_chain"][0]["type"] for t in tracks if t["kind"] == "aux"}
        self.assertEqual(set(returns.values()), {"reverb", "delay"})
        parts = [t for t in tracks if t["kind"] == "audio"]
        self.assertEqual(len(parts), receipt["tracks_created"])
        self.assertEqual({s["bus_id"] for t in parts for s in t["sends"]}, set(returns))
        self.assertTrue(all(t["output_bus_id"] in groups and t["fx_chain"] for t in parts))
        bass = next(t for t in parts if groups[t["output_bus_id"]] == "BUS: Bass")
        kick = next(t for t in parts if t["name"].startswith("Kick"))
        self.assertEqual(bass["sidechain_source_track_id"], kick["id"])
        markers = records(self.ctx, self.pid, "markers")
        self.assertEqual(len(markers), receipt["markers_created"])
        self.assertEqual({m["kind"] for m in markers}, {"section", "chord"})
        self.assertEqual({m["tick"] for m in markers}, {m["tick"] for m in plan["markers"] + plan["chords"]})
        self.assertTrue({"lowpass_hz", "gain_db"} <= {a["param"] for a in records(self.ctx, self.pid, "automation")})
        refs = records(self.ctx, self.pid, "audio_refs")
        self.assertEqual(len(refs), len(parts))
        for ref in refs:
            self.assertEqual(len(ref["peaks"]), 128)
            with wave.open(str(self.folder / ref["relative_path"])) as wav:
                self.assertEqual(wav.getnframes(), round(240 * ref["bars"] * wav.getframerate() / 127))
                self.assertEqual(wav.readframes(1), bytes(4))
                wav.setpos(wav.getnframes() - 1)
                self.assertEqual(wav.readframes(1), bytes(4))
        clips = records(self.ctx, self.pid, "clips")
        self.assertEqual(len(clips), receipt["clips_created"] + 1)
        self.assertEqual(max(c["start_tick"] + c["length_ticks"] for c in clips), 32 * producer.BAR)

    def test_generate_rank_and_promote(self):
        cmd = dict(action="generate_takes", engine="synth_kit", num_takes=3, preset="techno_kick_4x4",
                   prompt="steady kick", bars=2, base_seed=91, start_tick=720,
                   request_id="takes", expected_revision=self.rev)
        result = self.invoke(**cmd)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.invoke(**cmd), result)
        self.assertEqual(result["revision"], self.rev + 1)
        candidates = result["candidates"]
        self.assertEqual([c["rank"] for c in candidates], [1, 2, 3])
        self.assertEqual({c["seed"] for c in candidates}, {91, 92, 93})
        scores = [c["score"] for c in candidates]
        self.assertEqual(scores, sorted(scores, reverse=True))
        refs = records(self.ctx, self.pid, "audio_refs")
        self.assertEqual(len({r["sha256"] for r in refs}), 3)
        self.assertTrue(all(len(r["peaks"]) == 128 for r in refs))

        def active():
            return next(c for c in records(self.ctx, self.pid, "clips") if c["id"] == result["active_clip_id"])

        clip = active()
        self.assertEqual(clip["start_tick"], 720)
        self.assertEqual(clip["audio_ref_id"], candidates[0]["audio_ref_id"])
        clip.update(gain_db=-5, fade_in_ticks=60, fade_out_ticks=45)
        edit = call(self.ctx, "project_edit", project_id=self.pid, expected_revision=result["revision"],
                    request_id="fades", edits=[put("clips", clip)])
        second = candidates[1]
        promote = dict(action="promote_take", active_clip_id=clip["id"], audio_ref_id=second["audio_ref_id"],
                       expected_revision=edit["revision"], request_id="swap")
        swapped = self.invoke(**promote)
        self.assertTrue(swapped["ok"], swapped)
        self.assertEqual(swapped, self.invoke(**promote))
        self.assertEqual(swapped["revision"], edit["revision"] + 1)
        self.assertEqual(active(), dict(clip, audio_ref_id=second["audio_ref_id"], relative_path=second["relative_path"]))
        restored = self.invoke(action="promote_take", track_id=result["track_id"],
                               audio_ref_id=candidates[0]["audio_ref_id"], expected_revision=swapped["revision"],
                               request_id="restore")
        self.assertTrue(restored["ok"], restored)
        self.assertEqual(active(), clip)

    def test_failed_render_removes_provisional_wavs(self):
        render = main.sp.prepare_sample

        def fail_second(con, proj, args, folder):
            if args["synth_preset"] == "minimal_hats":
                raise main.sp.SamplePrepError("sample.test", "interrupted")
            return render(con, proj, args, folder)

        with patch.object(main.sp, "prepare_sample", side_effect=fail_second):
            res = self.invoke(action="commit", expected_revision=self.rev, request_id="interrupted")
        self.assertEqual(res["error"]["code"], "sample.test")
        self.assertFalse(list(self.folder.rglob("*.wav")))
        self.assertEqual(records(self.ctx, self.pid, "audio_refs"), [])
        self.assertEqual(self.invoke(action="plan")["revision"], self.rev)

    def test_concurrent_edit_wins_during_render(self):
        render = main.sp.prepare_sample

        def edit_during_render(con, proj, args, folder, **kwargs):
            if args["seed"] == 1:
                edited = call(self.ctx, "project_edit", project_id=self.pid, expected_revision=self.rev,
                              request_id="manual", edits=[put("tracks", dict(id="hand", kind="audio"))])
                self.assertTrue(edited["ok"], edited)
            return render(con, proj, args, folder, **kwargs)

        with patch.object(main.sp, "prepare_sample", side_effect=edit_during_render):
            result = self.invoke(action="generate_takes", engine="synth_kit", num_takes=2, preset="minimal_hats",
                                 bars=2, base_seed=1, request_id="race", expected_revision=self.rev)
        self.assertEqual(result["error"]["code"], "daw.revision_conflict")
        self.assertEqual({t["id"] for t in records(self.ctx, self.pid, "tracks")}, {"hand", "t1"})
        self.assertFalse(list(self.folder.rglob("*.wav")))

    def test_auto_ace_failure_keeps_project_unchanged(self):
        with patch.object(main.backends, "detect_ace_step", return_value={"ready": True}), patch.object(
            main.backends, "ace_flash_render", side_effect=main.backends.BackendError("ace.error", "offline")
        ) as render:
            result = self.invoke(action="generate_takes", prompt="dub", base_seed=14,
                                 request_id="offline", expected_revision=self.rev)
        self.assertEqual(result["error"]["code"], "producer.render_failed")
        self.assertEqual([item.args[2]["seed"] for item in render.call_args_list], [14, 15, 16])
        self.assertEqual(self.invoke(action="plan")["revision"], self.rev)

    def test_ace_partial_success_places_only_the_winner_on_requested_track(self):
        target = dict(id="target", kind="audio", name="Vox", gain=.63, pan=.12)
        edit = call(self.ctx, "project_edit", project_id=self.pid, expected_revision=self.rev,
                    request_id="target", edits=[put("tracks", target)])
        wav = call(self.ctx, "sample_prep", project_id=self.pid, synth_preset="minimal_hats", target_bars=.5)
        data = (self.folder / wav["relative_path"]).read_bytes()
        self.assertEqual(wav["revision"], edit["revision"] + 1)
        with patch.object(main.backends, "_try_ace_http_render", side_effect=[
            (data, "local"), main.backends.BackendError("ace.error", "offline"), (data, "local"),
        ]) as render:
            result = self.invoke(action="generate_takes", engine="ace_step", prompt="dub", base_seed=51,
                                 target_track_id="target", request_id="ace", expected_revision=wav["revision"])
        self.assertTrue(result["ok"], result)
        self.assertEqual([item.args[1]["seed"] for item in render.call_args_list], [51, 52, 53])
        self.assertEqual(result["revision"], wav["revision"] + 1)
        self.assertEqual(len(result["candidates"]), 2)
        self.assertIn("offline", result["errors"][0])
        self.assertEqual(result["track_id"], "target")
        self.assertEqual(len(records(self.ctx, self.pid, "clips")), 2)
        tracks = records(self.ctx, self.pid, "tracks")
        self.assertEqual(len(tracks), 2)
        self.assertIn(target, tracks)

    def test_ace_commit_failures_remove_only_new_wavs(self):
        source = self.folder / "data/source.wav"
        main.sp.write_wav_stereo_pcm16(source, [.2] * 1600, [.2] * 1600, 16000)
        outputs = self.folder / "data/outputs/ace_step"
        bump = main.db.bump

        def deny_commit(con, label, now):
            result = bump(con, label, now)
            if label == failing_tool:
                def authorize(action, arg, *_):
                    if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT":
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                con.set_authorizer(authorize)
            return result

        with patch.object(main.backends, "_try_ace_http_render", return_value=(source.read_bytes(), "local")):
            for failing_tool in ("ace_flash_render", "producer_session"):
                with patch.object(main.db, "bump", side_effect=deny_commit):
                    if failing_tool == "ace_flash_render":
                        result = self.invoke("ace_flash_render", prompt="test")
                    else:
                        result = self.invoke(action="generate_takes", engine="ace_step", num_takes=2,
                                             expected_revision=self.rev, request_id="failed", prompt="test")
                self.assertFalse(result["ok"], result)
                self.assertIn("authorized", result["error"]["message"])
                self.assertFalse(list(outputs.rglob("*.wav")))
                self.assertFalse(records(self.ctx, self.pid, "audio_refs"))
                self.assertEqual(self.invoke(action="plan")["revision"], self.rev)

            saved = self.invoke("ace_flash_render", prompt="test")
            self.assertTrue(saved["ok"], saved)
            failing_tool = "ace_flash_render"
            with patch.object(main.db, "bump", side_effect=deny_commit):
                self.assertFalse(self.invoke("ace_flash_render", prompt="test")["ok"])
            self.assertEqual((self.folder / saved["relative_path"]).read_bytes(), source.read_bytes())

    def test_synth_timeout_interrupts_generation_before_publication(self):
        synth = main.sp._synth_techno_loop
        now = 0

        def expire(*args, **kwargs):
            nonlocal now
            self.assertEqual(kwargs["deadline"], 480)
            now = 481
            return synth(*args, **kwargs)

        with (patch.object(producer.time, "monotonic", side_effect=lambda: now),
              patch.object(main.sp, "_synth_techno_loop", side_effect=expire),
              patch.object(main.sp, "write_wav_stereo_pcm16") as write):
            result = self.invoke(action="generate_takes", engine="synth_kit", bars=2,
                                 expected_revision=self.rev, request_id="timeout", preset="minimal_hats")
        self.assertEqual(result["error"]["code"], "producer.timeout")
        write.assert_not_called()
        self.assertFalse(records(self.ctx, self.pid, "audio_refs"))

    def test_scoring_consumes_same_budget_as_all_ace_renders(self):
        now = 0
        budgets = []

        def render(seed, **options):
            nonlocal now
            budgets.append(options["timeout_seconds"])
            now += options["timeout_seconds"]
            return dict(id=str(seed), relative_path="data/test.wav")

        def score(*args, deadline):
            nonlocal now
            self.assertEqual(deadline, 480)
            now += 50
            return dict.fromkeys(producer.METRICS, 1)

        with (patch.object(producer.time, "monotonic", side_effect=lambda: now),
              patch.object(producer._Renders, "render", side_effect=render),
              patch.object(producer, "analyze", side_effect=score) as analyze):
            result = self.invoke(action="generate_takes", engine="ace_step", num_takes=2,
                                 expected_revision=self.rev, request_id="timeout", prompt="test")
        self.assertEqual(result["error"]["code"], "producer.timeout")
        self.assertEqual(budgets, [240, 190])
        self.assertEqual(analyze.call_count, 1)
        self.assertFalse(records(self.ctx, self.pid, "audio_refs"))

    def test_host_entrypoint_revision_error(self):
        spec = importlib.util.spec_from_file_location("rocko_app_entry", ROOT / "src" / "main.py")
        entry = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entry)
        res = entry.invoke("producer_session", dict(project_id=self.pid, action="commit",
                                                    expected_revision=1, request_id="stale"), self.ctx)
        self.assertEqual(res["error"]["code"], "daw.revision_conflict")
        self.assertEqual(res["error"]["current_revision"], self.rev)

    def test_analysis_save_guards_and_concurrent_revision(self):
        wav = call(self.ctx, "sample_prep", project_id=self.pid, synth_preset="minimal_hats", target_bars=.25)
        req = dict(audio_ref_id=wav["audio_ref_id"], save_to_ref=True)
        revision = wav["revision"]
        with patch.object(producer, "analyze") as analyze:
            for extra in ({}, {"request_id": "save"}, {"expected_revision": revision}):
                self.assertEqual(self.invoke("media_analyze", **req, **extra)["error"]["code"], "daw.bad_field")
            self.assertEqual(self.invoke("media_analyze", **req, request_id="r1",
                                         expected_revision=revision)["error"]["code"], "daw.request_conflict")
            self.assertEqual(self.invoke("media_analyze", **req, request_id="stale",
                                         expected_revision=revision - 1)["error"]["code"], "daw.revision_conflict")
            analyze.assert_not_called()

        def edit(*args, **kwargs):
            self.assertFalse(kwargs["read_only"])
            changed = call(self.ctx, "project_edit", project_id=self.pid, expected_revision=revision,
                           request_id="race", edits=[put("markers", dict(id="m", name="New", tick=0))])
            self.assertTrue(changed["ok"], changed)
            return dict.fromkeys(producer.SUMMARY_FIELDS, 0)

        with patch.object(producer, "analyze", side_effect=edit):
            result = self.invoke("media_analyze", **req, request_id="late", expected_revision=revision)
        self.assertEqual(result["error"]["code"], "daw.revision_conflict")
        self.assertNotIn("analysis", records(self.ctx, self.pid, "audio_refs")[0])
        with closing(sqlite3.connect(self.ctx["db_path"])) as con:
            self.assertIsNone(con.execute("SELECT 1 FROM daw_requests WHERE request_id='late'").fetchone())

    def test_analysis_read_save_replay_and_stems(self):
        wav = call(self.ctx, "sample_prep", project_id=self.pid, synth_preset="minimal_hats", target_bars=1)
        self.assertTrue(wav["ok"], wav)
        by_id = dict(audio_ref_id=wav["audio_ref_id"])
        with (patch("audio_analysis._local_clap", return_value=self.folder),
              patch.object(main.backends, "runtime_tmp_env") as env):
            for read in (True, False):
                analysis = self.invoke("media_analyze", read=read, prompt="hats", **by_id)
                self.assertEqual(analysis["scoring_mode"], "musical_dsp")
            env.assert_not_called()
        self.assertTrue(analysis["ok"], analysis)
        self.assertIn("integrated_lufs", analysis)
        self.assertNotIn("analysis", records(self.ctx, self.pid, "audio_refs")[0])
        cmd = dict(by_id, save_to_ref=True, expected_revision=wav["revision"], request_id="save")
        self.assertEqual(self.invoke("media_analyze", read=True, **cmd)["error"]["code"], "daw.read_only")
        saved = self.invoke("media_analyze", **cmd)
        self.assertTrue(saved["ok"], saved)
        with patch.object(producer, "analyze") as analyze:
            self.assertEqual(saved, self.invoke("media_analyze", **cmd))
            other = self.invoke("media_analyze", **cmd, prompt="different")
            self.assertEqual(other["error"]["code"], "daw.request_conflict")
            analyze.assert_not_called()
        ref = records(self.ctx, self.pid, "audio_refs")[0]
        self.assertEqual(ref["analysis"], {k: saved[k] for k in producer.ANALYSIS_SAVE_FIELDS if k in saved and saved[k] is not None})
        self.assertIn("rms_dbfs", ref["analysis"])
        self.assertIn("key_confidence", ref["analysis"])
        self.assertIn("bpm_confidence", ref["analysis"])
        self.assertEqual(saved["revision"], wav["revision"] + 1)
        split = self.invoke("stem_split", quality_mode="instant_dsp", place_on_tracks=False, **by_id)
        self.assertEqual(split["separator_used"], "instant_dsp")
        self.assertEqual(len(split["stems"]), 3)


def test_manifest_limit_and_host():
    assert MANIFEST.stat().st_size <= 58000
    schema = SCHEMAS["media_analyze"]["input_schema"]
    assert schema["properties"]["expected_revision"] == {"type": "integer", "minimum": 1}
    assert schema["properties"]["request_id"] == {"type": "string", "maxLength": 128}
    assert not {"request_id", "expected_revision"}.intersection(schema.get("required", []))
    assert json.loads(MANIFEST.read_text(encoding="utf-8"))["version"] == "2.1.1"
    if load_manifest_file:
        assert load_manifest_file(MANIFEST, expected_app_id="rocko-daw").version == "2.1.1"
