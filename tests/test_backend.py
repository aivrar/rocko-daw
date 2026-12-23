import base64
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import main  # noqa: E402

ALLOWED = {"schema_version", "app_id", "name", "version", "description", "tier", "uses_rocko_components",
           "isolate_from_shared", "python", "resources", "ui", "tools", "permissions", "source"}
TOOLS = {"project_list", "project_create", "project_read", "project_edit", "midi_import", "midi_export",
         "midi_render", "pack_list", "pack_set", "pack_update_plan", "ace_flash_plan"}


@pytest.fixture
def ctx(tmp_path):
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


def test_manifest_keys():
    m = json.loads((ROOT / "rocko-app.json").read_text())
    assert set(m) <= ALLOWED
    assert {t["name"] for t in m["tools"]} == TOOLS

    def objs(s):
        if s.get("type") == "object":
            assert s.get("additionalProperties") is False
        for v in s.get("properties", {}).values():
            objs(v)
        if "items" in s:
            objs(s["items"])
    for t in m["tools"]:
        assert set(t) == {"name", "description", "handler", "input_schema", "output_schema", "permissions"}
        objs(t["input_schema"])
        objs(t["output_schema"])


def test_reload_and_watermark(ctx):
    pid, rev = mk(ctx)
    assert rev == 2
    assert [t["name"] for t in records(ctx, pid, "tracks")] == ["Lead"]
    assert call(ctx, "project_list")["projects"] == [{"id": pid, "name": "t", "revision": 2}]
    c = sqlite3.connect(ctx["db_path"])
    assert c.execute("SELECT state_revision FROM app_state").fetchone()[0] == 2
    assert json.loads(c.execute("SELECT state_json FROM app_state").fetchone()[0])["daw"]["rev"] == 2


def test_conflict(ctx):
    pid, rev = mk(ctx)
    r = call(ctx, "project_edit", project_id=pid, expected_revision=1, request_id="r2",
             edits=[{"op": "delete", "section": "notes", "id": "n1"}])
    assert r["error"]["code"] == "daw.revision_conflict" and r["error"]["current_revision"] == rev
    assert len(records(ctx, pid, "notes")) == 2


def test_replay(ctx):
    pid, rev = mk(ctx)
    ed = [put("tracks", {"id": "t2", "name": "B", "kind": "audio", "color": "#000", "order": 1})]
    r1 = call(ctx, "project_edit", project_id=pid, expected_revision=rev, request_id="r9", edits=ed)
    r2 = call(ctx, "project_edit", project_id=pid, expected_revision=rev, request_id="r9", edits=ed)
    assert r1 == r2 and r1["revision"] == rev + 1
    assert len(records(ctx, pid, "tracks")) == 2


def test_dangling(ctx):
    pid, rev = mk(ctx)
    r = call(ctx, "project_edit", project_id=pid, expected_revision=rev, request_id="r3",
             edits=[put("clips", {"id": "c2", "track_id": "nope", "start_tick": 0, "length_ticks": 10, "name": "x"})])
    assert r["error"]["code"] == "daw.dangling_reference"
    assert len(records(ctx, pid, "clips")) == 1


def test_midi_round_trip(ctx):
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


def test_render_without_fluidsynth(ctx, monkeypatch):
    pid, _ = mk(ctx)
    monkeypatch.setattr(main.mr.shutil, "which", lambda name: None)
    assert call(ctx, "midi_render", project_id=pid)["error"]["code"] == "fluidsynth.absent"
