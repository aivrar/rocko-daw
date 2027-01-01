"""Wave A2 storage, transaction, and host envelope regressions."""
import base64
from contextlib import closing
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

from test_backend import ROOT, call, main, make_context, mk, put, records

db = main.db
backends = main.backends
sp = main.sp
CACHE_KEYS = ("TEMP", "TMP", "TMPDIR", "HF_HOME", "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE",
              "HF_XET_CACHE", "TORCH_HOME", "XDG_CACHE_HOME", "PIP_CACHE_DIR")


def wav(value=100, frames=512):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setparams((2, 2, 48000, frames, "NONE", "not compressed"))
        out.writeframes(value.to_bytes(2, "little") * (frames * 2))
    return buf.getvalue()


class BackendContracts(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory()))
        self.ctx = make_context(self.app)
        self.pid, self.rev = mk(self.ctx)
        self.con = self.enterContext(closing(db.connect(self.ctx["db_path"])))

    def invoke(self, tool, **args):
        result = call(self.ctx, tool, project_id=self.pid, **args)
        self.assertLess(len(json.dumps(result).encode("utf-8")), 36000)
        return result

    def write(self, tool, **args):
        args.setdefault("expected_revision", self.rev)
        args.setdefault("request_id", f"command-{self.rev}")
        result = self.invoke(tool, **args)
        self.assertTrue(result["ok"], result)
        self.rev = result["revision"]
        return result

    def saved(self, section):
        return {r["id"]: r for r in records(self.ctx, self.pid, section)}

    def watermark(self):
        return self.con.execute("SELECT state_revision FROM app_state").fetchone()[0]

    def test_temp_store_migration_retention_and_expired_uploads(self):
        legacy = self.app / "data" / "legacy.db"
        with closing(sqlite3.connect(legacy)) as con:
            con.execute("CREATE TABLE daw_requests(project_id TEXT,request_id TEXT,response_json TEXT,"
                        "created_at_ns INTEGER, PRIMARY KEY(project_id,request_id))")
            con.executemany("INSERT INTO daw_requests VALUES(?,?,?,?)",
                            ((pid, str(i), "{}", i) for pid in ("first", "second") for i in range(505)))
            con.commit()
        uploads = self.app / "data" / "jobs" / ".uploads"
        uploads.mkdir(parents=True)
        old, fresh = uploads / "old.wav.part", uploads / "fresh.wav.part"
        old.touch()
        fresh.touch()
        os.utime(old, (1, 1))
        for path, ro in ((legacy, True), (legacy, False), (legacy, True), (self.app / "missing", True)):
            with closing(db.connect(str(path), ro)) as con:
                self.assertEqual(con.execute("PRAGMA temp_store").fetchone()[0], 2)
                if not ro:
                    for pid in ("first", "second"):
                        row = con.execute("SELECT COUNT(*), MIN(created_at_ns) FROM daw_requests WHERE project_id=?",
                                          (pid,)).fetchone()
                        self.assertEqual(tuple(row), (500, 5))
                    with self.assertRaises(main.DawError) as err:
                        main.project_edit(con, dict(project_id="first", request_id="504", expected_revision=1, edits=[]))
                    self.assertEqual(err.exception.code, "daw.request_conflict")
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_replay_binds_tool_and_canonical_arguments(self):
        args = dict(edits=[], request_id="same", expected_revision=self.rev)
        res = self.write("project_edit", **args)
        self.assertEqual(self.invoke("project_edit", **dict(reversed(list(args.items())))), res)
        for tool, changes in (
            ("project_edit", {"expected_revision": self.rev}),
            ("project_edit", {"edits": [put("tracks", {"id": "x"})]}),
            ("arrangement_apply", {}), ("midi_import", {"track_id": "t1"}),
            ("audio_import_chunk", {"upload_id": "a", "done": False}),
            ("clip_action", {"action": "delete", "clip_id": "c1"}),
        ):
            other = {**args, **changes}
            if tool != "project_edit":
                del other["edits"]
            self.assertEqual(self.invoke(tool, **other)["error"]["code"], "daw.request_conflict")
        self.assertEqual(self.watermark(), self.rev)

    def test_explicit_fx_empty_and_omission(self):
        for attrs, expected in (({"fx_chain": [{"type": "delay"}]}, ["delay"]),
                                ({"name": "renamed"}, ["delay"]),
                                ({"fx_chain": [{"type": "limiter"}]}, ["limiter"]),
                                ({"fx_chain": []}, [])):
            self.write("project_edit", edits=[put("tracks", {"id": "t1", **attrs})])
            self.assertEqual([fx["type"] for fx in self.saved("tracks")["t1"]["fx_chain"]], expected)

    def test_midi_snapshot_during_concurrent_edit(self):
        original = main._proj
        observed = []

        def interleave(con, pid):
            row = original(con, pid)
            observed.append(con.in_transaction)
            if len(observed) == 1:
                self.write("project_edit", edits=[{"op": "delete", "id": "n1", "section": "notes"}])
            return row

        before = self.invoke("midi_export")
        with patch.object(main, "_proj", side_effect=interleave):
            during = self.invoke("midi_export")
        self.assertTrue(all(observed))
        self.assertEqual(before, during)
        after = self.invoke("midi_export")
        self.assertNotEqual(after["base64"], before["base64"])
        self.assertEqual(after["revision"], self.rev)

    def test_utf8_readback_rolls_back_whole_batch_and_bounds_response(self):
        oversized = json.dumps({"name": "\U0001f3b9" * 3000}, ensure_ascii=False)
        bad = self.invoke("project_edit", expected_revision=self.rev, request_id="large", edits=[
            put("tracks", {"id": "also-rolled-back"}),
            {"op": "put", "section": "tracks", "id": "big", "record": oversized},
        ])
        self.assertEqual(bad["error"]["code"], "daw.response_too_large")
        self.assertEqual(set(self.saved("tracks")), {"t1"})
        self.assertEqual(self.watermark(), self.rev)
        with self.assertRaises(main.DawError):
            main._success({"value": "\u6f22" * 6000})

    def test_project_list_paginates_past_200_with_unicode(self):
        with db.tx(self.con):
            self.con.executemany("INSERT INTO daw_projects VALUES(?,?,120,1,1,?)",
                                 ((str(i), "x" if i < 401 else "\u6f22" * 120, i) for i in range(460)))
        ids = []
        offset = 0
        while True:
            page = call(self.ctx, "project_list", offset=offset)
            self.assertLess(len(json.dumps(page).encode()), 36000)
            self.assertLessEqual(len(page["projects"]), 200)
            ids.extend(item["id"] for item in page["projects"])
            if "next_offset" not in page:
                break
            self.assertGreater(page["next_offset"], offset)
            offset = page["next_offset"]
        self.assertEqual(ids, [self.pid, *(str(i) for i in reversed(range(460)))])

    def test_lane_collision_cannot_overwrite_or_delete(self):
        self.write("project_edit", edits=[put("tracks", {"id": "t2"})])
        args = dict(lane_id="lane", param="pan", points=[{"tick": 0, "value": 0.2}])
        result = self.invoke("automation_set", expected_revision=self.rev, track_id="t1", **args)
        for delete in (True, False):
            bad = self.invoke("automation_set", expected_revision=result["revision"], track_id="t2",
                              delete=delete, **args)
            self.assertEqual(bad["error"]["code"], "daw.bad_field")
        self.assertEqual(self.saved("automation")["lane"]["track_id"], "t1")

    def test_bulk_duplicate_delete_and_clear_in_single_revisions(self):
        with db.tx(self.con):
            self.con.executemany(
                "INSERT INTO daw_records VALUES(?, 'notes', ?, ?)",
                ((self.pid, str(i), json.dumps(dict(id=str(i), clip_id="c1", pitch=72, start_tick=i % 120,
                                                     length_ticks=10))) for i in range(9998)),
            )
        args = dict(action="duplicate", clip_id="c1", expected_revision=self.rev, request_id="dup")
        self.assertEqual(call({**self.ctx, "read_only": True}, "clip_action", project_id=self.pid,
                              **args)["error"]["code"], "daw.read_only")
        dup = self.write("clip_action", **args)
        self.assertEqual(dup, self.invoke("clip_action", **args))
        self.assertEqual(dup["notes_affected"], 10000)
        self.assertEqual(self.saved("clips")[dup["clip_id"]]["start_tick"], 1920)
        self.assertEqual(self.invoke("project_read", section="notes")["total"], 20000)
        self.assertEqual(self.write("clip_action", action="delete", clip_id="c1")["notes_affected"], 10000)
        self.assertEqual(set(self.saved("clips")), {dup["clip_id"]})
        self.assertEqual(self.write("clip_action", action="clear_track_notes", track_id="t1")["notes_affected"], 10000)
        self.assertEqual(self.saved("notes"), {})
        self.assertEqual(set(self.saved("clips")), {dup["clip_id"]})
        self.assertEqual((self.rev, self.watermark()), (5, 5))

    def test_split_midi_sustains_and_late_notes_with_absolute_cut(self):
        self.write("project_edit", edits=[
            put("clips", {"id": "c1", "track_id": "t1", "start_tick": 120, "length_ticks": 1920}),
            put("notes", {"id": "at-cut", "clip_id": "c1", "start_tick": 200, "length_ticks": 25}),
        ])
        for tick in (120, 2040, None):
            bad = self.invoke("clip_action", action="split", clip_id="c1", split_tick=tick,
                              request_id="bad", expected_revision=self.rev)
            self.assertEqual(bad["error"]["code"], "daw.bad_field")
        result = self.write("clip_action", action="split", clip_id="c1", split_tick=320)
        right = result["clip_id"]
        clips = self.saved("clips")
        self.assertEqual(clips["c1"]["length_ticks"], 200)
        self.assertEqual((clips[right]["start_tick"], clips[right]["length_ticks"]), (320, 1720))
        notes = self.saved("notes")
        self.assertEqual(notes["n1"]["length_ticks"], 200)
        self.assertEqual((notes["n2"]["clip_id"], notes["n2"]["start_tick"]), (right, 280))
        self.assertEqual(notes["at-cut"]["start_tick"], 0)
        tail, = [n for n in notes.values() if n.get("pitch") == 60 and n["clip_id"] == right]
        self.assertEqual((tail["start_tick"], tail["length_ticks"], tail["velocity"]), (0, 280, 90))

    def test_split_during_repeated_midi_sustain(self):
        self.write("project_edit", edits=[put("clips", dict(
            id="c1", track_id="t1", start_tick=100, length_ticks=3840, loop_enabled=True, loop_length_ticks=960,
        ))])
        right = self.write("clip_action", action="split", clip_id="c1", split_tick=1300)["clip_id"]
        notes = self.saved("notes")
        self.assertEqual(notes["n1"]["length_ticks"], 480)
        segments = sorted((n["start_tick"], n["length_ticks"], n["pitch"])
                          for n in notes.values() if n["clip_id"] == right)
        self.assertEqual(segments, [(0, 240, 60), (240, 480, 64), (720, 240, 60)])

    def test_audio_split_offset_and_transaction_rollback(self):
        for loop, expected in ((False, 630), (True, 150)):
            cid = f"audio-{loop}"
            self.write("project_edit", edits=[put("clips", dict(
                id=cid, kind="audio", track_id="t1", start_tick=100, length_ticks=1200,
                offset_ticks=130, loop_enabled=loop, loop_length_ticks=480,
            ))])
            right = self.write("clip_action", action="split", clip_id=cid, split_tick=600)["clip_id"]
            self.assertEqual(self.saved("clips")[right]["offset_ticks"], expected)
        before = self.saved("clips"), self.saved("notes"), self.watermark()
        with patch.object(db, "bump", side_effect=sqlite3.OperationalError("injected failure")):
            bad = self.invoke("clip_action", action="delete", clip_id="c1", expected_revision=self.rev,
                              request_id="rollback")
        self.assertFalse(bad["ok"])
        self.assertEqual(before, (self.saved("clips"), self.saved("notes"), self.watermark()))

    def test_arrangement_ai_refs_pagination_and_mixer_retention(self):
        self.write("project_edit", edits=[put("audio_refs", {"id": "ai", "duration_s": 240})])
        for role in ("stem", "other"):
            args = dict(duration_minutes=0.5, sample_bank=[{"audio_ref_id": "ai", "role": role}])
            plan = self.invoke("arrangement_plan", **args)
            self.assertTrue(plan["clips"])
            self.assertNotIn("next_section_offset", plan)
        self.write("arrangement_apply", duration_minutes=2)
        track = next(tr for tr in self.saved("tracks").values() if tr["id"].startswith("t-arr-"))
        keys = ("gain", "pan", "mute", "solo", "name", "fx_chain")
        track.update(gain=0, pan=-0.3, mute=True, solo=True, name="Custom", fx_chain=[{"type": "reverb"}])
        self.write("project_edit", edits=[put("tracks", track)])
        old = self.saved("tracks")[track["id"]]
        self.write("arrangement_apply", duration_minutes=3)
        new = self.saved("tracks")[track["id"]]
        self.assertEqual([old[k] for k in keys], [new[k] for k in keys])

    def test_append_only_retry_skips_watermark_until_final_chunk(self):
        raw = wav()
        self.assertEqual(main.MAX_AUDIO_IMPORT_BYTES, 96 * 1024**2)
        args = dict(upload_id="up", offset=0, done=False, expected_revision=99,
                    request_id="first", base64=base64.b64encode(raw[:128]).decode())
        first = self.invoke("audio_import_chunk", **args)
        self.assertEqual(first["revision"], self.rev)
        self.assertEqual(self.invoke("audio_import_chunk", **args), first)
        folder = self.app / "data" / "jobs" / ".uploads"
        part = folder / (hashlib.sha256(self.pid.encode()).hexdigest()[:16] + "_up.wav.part")
        self.assertEqual(part.read_bytes(), raw[:128])
        for changes, code in (({"upload_id": "../bad"}, "daw.bad_field"),
                              ({"request_id": "rewind"}, "daw.bad_offset"),
                              ({"base64": ""}, "daw.request_conflict")):
            bad = self.invoke("audio_import_chunk", **{**args, **changes})
            self.assertEqual(bad["error"]["code"], code)
        args.update(offset=128, request_id="second", base64=base64.b64encode(raw[128:256]).decode())
        self.assertEqual(self.invoke("audio_import_chunk", **args)["next_offset"], 256)
        self.assertEqual(part.read_bytes(), raw[:256])
        self.assertEqual(self.watermark(), self.rev)
        self.assertEqual(self.saved("audio_refs"), {})
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM daw_requests WHERE tool='audio_import_chunk'").fetchone()[0], 2)
        args.update(offset=256, done=True, request_id="done", base64=base64.b64encode(raw[256:]).decode())
        self.assertEqual(self.invoke("audio_import_chunk", **args)["error"]["code"], "daw.revision_conflict")
        args.update(expected_revision=self.rev)
        with patch.object(db, "bump", side_effect=sqlite3.OperationalError("fail")):
            self.assertFalse(self.invoke("audio_import_chunk", **args)["ok"])
        self.assertEqual(part.read_bytes(), raw[:256])
        self.assertFalse(list((self.app / "data" / "outputs").rglob("*.wav")))
        final = self.invoke("audio_import_chunk", **args)
        self.assertEqual(final, self.invoke("audio_import_chunk", **args))
        self.assertEqual((self.watermark(), final["revision"]), (self.rev + 1, self.rev + 1))
        self.assertEqual((self.app / final["relative_path"]).read_bytes(), raw)
        self.assertFalse(list(folder.iterdir()))

    def test_preview_cached_across_ranges_and_content_changes(self):
        path = self.app / "data" / "source.wav"
        path.write_bytes(wav(frames=16000))
        encoded = b"OggS" + bytes(30000)
        poisoned = dict.fromkeys(CACHE_KEYS + ("AR_MODEL_ROOT",), "C:/bad")
        with (patch.dict(os.environ, poisoned), patch.object(main.shutil, "which", return_value="ffmpeg"),
              patch.object(main.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=encoded)) as run):
            args = dict(relative_path="data/source.wav", preview=True)
            first = self.invoke("audio_read", **args)
            self.assertNotIn("audio_ref_id", first)
            second = self.invoke("audio_read", offset=first["next_offset"], **args)
            self.assertEqual(base64.b64decode(first["base64"]) + base64.b64decode(second["base64"]), encoded)
            self.assertEqual(first["encoding"], "ogg-opus")
            run.assert_called_once()
            self.assertIn("48k", run.call_args.args[0])
            for key in CACHE_KEYS:
                self.assertFalse(backends.is_c_drive_path(run.call_args.kwargs["env"][key]))
            cache = self.app / "data" / "cache" / "previews"
            self.assertEqual([p.name for p in cache.iterdir()], [hashlib.sha256(path.read_bytes()).hexdigest() + ".ogg"])
            path.write_bytes(wav(frames=16001))
            self.invoke("audio_read", **args)
            self.assertEqual(run.call_count, 2)

    def test_stem_split_muting_rollback_placement_and_repetition(self):
        self.assertEqual(sp.MAX_SAMPLE_FRAMES, 18_000_000)
        self.assertGreater(sp.MAX_SAMPLE_BYTES, 360 * 48000 * 4)
        imported = self.write("audio_import_chunk", upload_id="stem", offset=0, done=True,
                              base64=base64.b64encode(wav()).decode(), track_id="t1")
        args = dict(audio_ref_id=imported["audio_ref_id"], mute_source_clip_id=imported["clip_id"])
        with patch.object(db, "bump", side_effect=sqlite3.OperationalError("fail")):
            self.assertFalse(self.invoke("stem_split", **args)["ok"])
        self.assertFalse(self.saved("clips")[imported["clip_id"]].get("muted"))
        self.assertEqual(len(self.saved("audio_refs")), 1)
        first = self.invoke("stem_split", **args)
        self.assertTrue(self.saved("clips")[imported["clip_id"]]["muted"])
        self.assertEqual(first["revision"], self.rev + 1)
        second = self.invoke("stem_split", **args)
        ids = {s["clip_id"] for s in first["stems"] + second["stems"]}
        self.assertEqual(len(ids), 6)
        self.assertTrue(ids <= self.saved("clips").keys())
        bank = self.invoke("stem_split", audio_ref_id=imported["audio_ref_id"], place_on_tracks=False)
        for stem in bank["stems"]:
            self.assertNotIn("track_id", stem)
            self.assertNotIn("clip_id", stem)

    def test_overtone_repeated_names_are_immutable(self):
        path = self.app / "data" / "renders" / "input.wav"
        path.parent.mkdir()
        path.write_bytes(wav())
        outputs = iter([wav(11), wav(22), wav(22)])

        def run(cmd, **kwargs):
            for key in CACHE_KEYS:
                self.assertFalse(backends.is_c_drive_path(kwargs["env"][key]))
            Path(cmd[2]).write_bytes(next(outputs))
            return SimpleNamespace(returncode=0)

        runtime = dict(ready=True, cli_path="overtone", source="test")
        with (patch.dict(os.environ, dict.fromkeys(CACHE_KEYS + ("AR_MODEL_ROOT",), "C:/bad")),
              patch.object(backends, "detect_overtone", return_value=runtime),
              patch.object(backends.subprocess, "run", side_effect=run)):
            results = [self.invoke("overtone_enhance", input_wav_path="data/renders/input.wav",
                                   output_name="master") for _ in range(3)]
        for result, value in zip(results, (11, 22, 22)):
            self.assertTrue(result["ok"], result)
            file = self.app / result["relative_path"]
            self.assertEqual(file.name, "master-" + hashlib.sha256(wav(value)).hexdigest()[:12] + ".wav")
            self.assertEqual(file.read_bytes(), wav(value))
        self.assertEqual(len(self.saved("audio_refs")), 2)

    def test_ace_repeated_placement_cli_fields_and_legacy_fallback(self):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            if len(calls) == 2:
                return SimpleNamespace(returncode=2, stderr="No such option: --duration")
            Path(cmd[cmd.index("-o") + 1]).write_bytes(wav())
            return SimpleNamespace(returncode=0)

        with (patch.dict(os.environ, {"ROCKO_ACE_URL": ""}),
              patch.object(backends, "_ace_candidate_urls", return_value=[]),
              patch.object(backends.ace_flash, "detect_runtime", return_value={"binary": "acemusic"}),
              patch.object(backends.subprocess, "run", side_effect=run)):
            args = dict(prompt="test", bpm=123, duration_seconds=300, seed=0)
            first = self.invoke("ace_flash_render", **args)
            second = self.invoke("ace_flash_render", **args, start_tick=3840)
            self.assertFalse(self.invoke("ace_flash_render", **args, start_tick=-1)["ok"])
        self.assertEqual((first["start_tick"], second["start_tick"]), (0, 3840))
        self.assertNotEqual(first["clip_id"], second["clip_id"])
        for result in (first, second):
            self.assertTrue(result["clip_id"].startswith("clip-ace-"))
            self.assertEqual(self.saved("clips")[result["clip_id"]]["start_tick"], result["start_tick"])
        for flag, value in (("--bpm", "123"), ("--duration", "300"), ("--seed", "0")):
            self.assertEqual(calls[0][calls[0].index(flag) + 1], value)
        self.assertNotIn("--duration", calls[-1])
        self.assertIn("--seed", calls[-1])

    def test_manifest_command_fields(self):
        manifest = json.loads((ROOT / "rocko-app.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "1.1.0")
        tools = {t["name"]: t for t in manifest["tools"]}
        for tool, optional in (("ace_flash_render", {"start_tick"}), ("stem_split", {"mute_source_clip_id"}),
                               ("arrangement_render", {"master_gain", "tail_seconds"}),
                               ("clip_action", {"clip_id", "track_id", "split_tick"})):
            schema = tools[tool]["input_schema"]
            self.assertTrue(optional <= schema["properties"].keys())
            self.assertTrue(optional.isdisjoint(schema["required"]))
        self.assertNotIn("maximum", tools["project_list"]["input_schema"]["properties"]["offset"])
        self.assertIn("start_tick", tools["ace_flash_render"]["output_schema"]["properties"])
        self.assertIn("clip_action", main.WRITES)
