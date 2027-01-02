import base64
import json
import sqlite3
import sys
from pathlib import Path

import unittest
from contextlib import closing
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import main  # noqa: E402

ALLOWED = {"schema_version", "app_id", "name", "version", "description", "tier", "uses_rocko_components",
           "isolate_from_shared", "python", "resources", "ui", "tools", "permissions", "source"}
TOOLS = {"project_list", "project_create", "project_read", "project_edit", "clip_action", "midi_import", "midi_export",
         "midi_render", "pack_list", "pack_set", "pack_update_plan", "ace_flash_plan", "sfx_generate", "fx_chain_set",
         "backend_status", "backend_install", "backend_remove", "overtone_enhance", "ace_flash_render",
         "groova_render", "chord_progression_generate", "audio_meter", "media_analyze", "producer_session",
         "sample_prep", "stem_split", "audio_import_chunk", "track_action", "midi_transform", "audio_elastic",
         "instrument_action", "master_action", "ai_critic", "auto_produce",
         "automation_set", "arrangement_plan", "arrangement_apply", "arrangement_render", "audio_read"}


def make_context(tmp_path):
    (tmp_path / "data").mkdir()
    p = tmp_path / "data" / "app.db"
    c = sqlite3.connect(p)
    c.executescript(
        "CREATE TABLE app_state(id INTEGER PRIMARY KEY, state_json TEXT, state_revision INTEGER, updated_at_ns INTEGER);"
        "CREATE TABLE app_activity(id INTEGER PRIMARY KEY, note TEXT);"
        "CREATE TABLE app_jobs(id INTEGER PRIMARY KEY, note TEXT);"
        "INSERT INTO app_state VALUES(1,'{}',0,0);")
    c.commit()
    c.close()
    return {"app_id": "rocko-daw", "db_path": str(p), "read_only": False, "job_id": "", "report_progress": lambda *a: None}


def call(ctx, tool, **a):
    return main.invoke(tool, a, ctx)


def put(sec, rec):
    return {"op": "put", "section": sec, "id": rec["id"], "record": json.dumps(rec)}


def mk(ctx):
    pid = call(ctx, "project_create", name="t", bpm=120)["project_id"]
    note = {"clip_id": "c1", "start_tick": 0, "length_ticks": 480, "velocity": 90}
    ed = [put("tracks", {"id": "t1", "name": "Lead", "kind": "midi", "color": "#fff", "order": 0}),
          put("clips", {"id": "c1", "track_id": "t1", "start_tick": 0, "length_ticks": 1920, "name": "A"}),
          put("notes", {"id": "n1", "pitch": 60, **note}),
          put("notes", {"id": "n2", "pitch": 64, **{**note, "start_tick": 480}})]
    r = call(ctx, "project_edit", project_id=pid, expected_revision=1, request_id="r1", edits=ed)
    assert r["ok"], r
    return pid, r["revision"]


def records(ctx, pid, sec):
    r = call(ctx, "project_read", project_id=pid, section=sec, limit=500)
    return [json.loads(x) for x in r["records"]]


class BackendTests(unittest.TestCase):
    def setUp(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        self.ctx = make_context(tmp_path)

    def test_manifest_keys(self):
        manifest_path = ROOT / "rocko-app.json"
        assert manifest_path.stat().st_size <= 58000, "Preserve host manifest headroom"
        m = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert set(m) <= ALLOWED
        assert {t["name"] for t in m["tools"]} == TOOLS

        def objs(s, *, allow_open=False):
            assert "exclusiveMinimum" not in s, "exclusiveMinimum is not in Rocko host JSON schema subset"
            assert not isinstance(s.get("type"), list), "union type arrays are not in Rocko host JSON schema subset"
            if s.get("type") == "object":
                if not allow_open:
                    assert s.get("additionalProperties") is False
                assert len(s.get("properties", {})) <= 32
            for v in s.get("properties", {}).values():
                objs(v, allow_open=allow_open)
            if "items" in s:
                objs(s["items"], allow_open=allow_open)
        for t in m["tools"]:
            assert set(t) == {"name", "description", "handler", "input_schema", "output_schema", "permissions"}
            assert 1 <= len(t["description"]) <= 300, f"{t['name']} description exceeds 300-char host limit"
            objs(t["input_schema"], allow_open=False)
            objs(t["output_schema"], allow_open=True)


    def test_reload_and_watermark(self):
        ctx = self.ctx
        pid, rev = mk(ctx)
        assert rev == 2
        assert [t["name"] for t in records(ctx, pid, "tracks")] == ["Lead"]
        assert call(ctx, "project_list")["projects"] == [{"id": pid, "name": "t", "revision": 2}]
        c = self.enterContext(closing(sqlite3.connect(ctx["db_path"])))
        assert c.execute("SELECT state_revision FROM app_state").fetchone()[0] == 2
        assert json.loads(c.execute("SELECT state_json FROM app_state").fetchone()[0])["daw"]["rev"] == 2


    def test_conflict(self):
        ctx = self.ctx
        pid, rev = mk(ctx)
        r = call(ctx, "project_edit", project_id=pid, expected_revision=1, request_id="r2",
                 edits=[{"op": "delete", "section": "notes", "id": "n1"}])
        assert r["error"]["code"] == "daw.revision_conflict" and r["error"]["current_revision"] == rev
        assert len(records(ctx, pid, "notes")) == 2


    def test_replay(self):
        ctx = self.ctx
        pid, rev = mk(ctx)
        ed = [put("tracks", {"id": "t2", "name": "B", "kind": "audio", "color": "#000", "order": 1})]
        r1 = call(ctx, "project_edit", project_id=pid, expected_revision=rev, request_id="r9", edits=ed)
        r2 = call(ctx, "project_edit", project_id=pid, expected_revision=rev, request_id="r9", edits=ed)
        assert r1 == r2 and r1["revision"] == rev + 1
        assert len(records(ctx, pid, "tracks")) == 2


    def test_dangling(self):
        ctx = self.ctx
        pid, rev = mk(ctx)
        r = call(ctx, "project_edit", project_id=pid, expected_revision=rev, request_id="r3",
                 edits=[put("clips", {"id": "c2", "track_id": "nope", "start_tick": 0, "length_ticks": 10, "name": "x"})])
        assert r["error"]["code"] == "daw.dangling_reference"
        assert len(records(ctx, pid, "clips")) == 1


    def test_midi_round_trip(self):
        ctx = self.ctx
        pid, rev = mk(ctx)
        data, off = b"", 0
        while True:
            r = call(ctx, "midi_export", project_id=pid, offset=off)
            assert r["ok"], r
            data += base64.b64decode(r["base64"])
            off = r["next_offset"]
            if r["done"]:
                break
        off = 0
        while off < len(data):
            part = data[off:off + 64]
            r = call(ctx, "midi_import", project_id=pid, expected_revision=rev, request_id="i%d" % off, track_id="t1",
                     offset=off, base64=base64.b64encode(part).decode(), done=off + len(part) >= len(data))
            assert r["ok"], r
            off, rev = r["next_offset"], r["revision"]
        cid = r["clip_id"]
        got = sorted((n["pitch"], n["start_tick"], n["length_ticks"], n["velocity"])
                     for n in records(ctx, pid, "notes") if n["clip_id"] == cid)
        assert got == [(60, 0, 480, 90), (64, 480, 480, 90)]


    def test_render_without_fluidsynth(self):
        ctx = self.ctx
        pid, _ = mk(ctx)
        self.enterContext(patch.object(main.mr.shutil, "which", lambda name: None))
        assert call(ctx, "midi_render", project_id=pid)["error"]["code"] == "fluidsynth.absent"


    def test_render_builtin_and_auto_fallback_stereo_wav(self):
        ctx = self.ctx
        import wave

        pid, rev = mk(ctx)
        # Add a drum track (GM Ch 10) + bass track to exercise every voice path.
        ed = [
            put("tracks", {"id": "t_drums", "name": "Drums", "kind": "midi", "voice": "drums", "color": "#f43", "order": 1}),
            put("clips", {"id": "c_drums", "track_id": "t_drums", "start_tick": 0, "length_ticks": 1920, "name": "Beat"}),
            put("notes", {"id": "nd1", "clip_id": "c_drums", "pitch": 36, "start_tick": 0, "length_ticks": 120, "velocity": 110}),
            put("notes", {"id": "nd2", "clip_id": "c_drums", "pitch": 38, "start_tick": 480, "length_ticks": 120, "velocity": 100}),
            put("notes", {"id": "nd3", "clip_id": "c_drums", "pitch": 42, "start_tick": 240, "length_ticks": 80, "velocity": 85}),
        ]
        r_ed = call(ctx, "project_edit", project_id=pid, expected_revision=rev, request_id="r-drums", edits=ed)
        assert r_ed["ok"], r_ed

        self.enterContext(patch.object(main.mr.shutil, "which", lambda name: None))
        res = call(ctx, "midi_render", project_id=pid, engine="auto")
        assert res["ok"] is True, res
        assert res["engine"] == "builtin"
        assert res["bytes"] > 44100
        assert res["duration_s"] >= 1.0
        wav_path = Path(ctx["db_path"]).parent.parent / res["relative_path"]
        with wave.open(str(wav_path), "rb") as wf:
            assert wf.getnchannels() == 2
            assert wf.getsampwidth() == 2
            assert wf.getframerate() == 44100
            frames = wf.readframes(min(wf.getnframes(), 8820))
            assert any(b != 0 for b in frames)
