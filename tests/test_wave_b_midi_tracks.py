"""Wave B2 track, routing, replay and MIDI transform regressions."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from test_backend import ROOT, call, main, make_context, mk, put, records

midi = main.midi_tools


def send(bus_id, level=0.5):
    return {"bus_id": bus_id, "level": level, "pre_fader": False}


class MidiToolsTests(unittest.TestCase):
    def test_default_grid_and_linear_velocity_preserve_note_metadata(self):
        notes = [dict(id=str(i), start_tick=tick, velocity=vel, pitch=61, channel=9)
                 for i, (tick, vel) in enumerate(((12, 1), (237, 64), (491, 127)))]
        self.assertEqual(midi.transform_notes(notes, "quantize", {"strength": 0}), notes)
        snapped = midi.transform_notes(notes, "quantize", {})
        self.assertEqual([n["start_tick"] for n in snapped], [0, 240, 480])
        curved = midi.transform_notes(snapped, "velocity_curve", {"min_velocity": 20, "max_velocity": 100})
        self.assertEqual([n["velocity"] for n in curved], [20, 60, 100])
        self.assertEqual(curved[1], {**notes[1], "start_tick": 240, "velocity": 60})
        self.assertEqual(notes[1]["start_tick"], 237)
        self.assertEqual(snapped[1]["velocity"], 64)

    def test_humanize_extremes_and_invalid_parameters_on_empty_selection(self):
        notes = [dict(start_tick=0, velocity=v, length_ticks=1) for v in (1, 127) * 20]
        params = dict(timing_ticks=120, velocity_range=64, duration_pct=40)
        first = midi.transform_notes(notes, "humanize", {**params, "seed": 1})
        second = midi.transform_notes(notes, "humanize", {**params, "seed": 2})
        self.assertNotEqual(first, second)
        self.assertTrue(all(0 <= n["start_tick"] <= 120 and 1 <= n["velocity"] <= 127
                            and n["length_ticks"] >= 1 for n in first + second))
        with self.assertRaises(midi.MidiToolsError) as error:
            midi.transform_notes([], "quantize", {"strength": float("nan")})
        self.assertEqual(error.exception.code, "daw.bad_field")


class TrackAndMidiTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.ctx = make_context(self.folder)
        self.pid, self.rev = mk(self.ctx)

    def command(self, action, **args):
        tool = "midi_transform" if action in (
            "quantize", "humanize", "transpose", "scale_snap", "velocity_curve"
        ) else "track_action"
        if action == "project_edit":
            tool = action
        else:
            args["action"] = action
        args.setdefault("expected_revision", self.rev)
        args.setdefault("request_id", f"cmd-{self.rev}")
        response = call(self.ctx, tool, project_id=self.pid, **args)
        self.assertLess(len(json.dumps(response).encode()), 36000)
        return response

    def write(self, action, **args):
        result = self.command(action, **args)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["revision"], self.rev + (action != "export_stems"))
        self.rev = result["revision"]
        return result

    def saved(self, section):
        return {rec["id"]: rec for rec in records(self.ctx, self.pid, section)}

    def test_create_rename_and_reorder(self):
        self.write("project_edit", edits=[
            put("audio_refs", {"id": "k", "role": "kick"}), put("audio_refs", {"id": "h", "role": "hats"}),
            put("audio_refs", {"id": "o", "role": "open_hat"}),
        ])
        bus, aux, sampler = [self.write("create_bus", kind=k)["track_id"] for k in ("bus", "aux", "sampler")]
        for invalid in (" ", "x" * 81, False):
            self.assertEqual(self.command("rename", track_id=bus, name=invalid)["error"]["code"], "daw.bad_field")
        self.write("rename", track_id=bus, name="Drum Group")
        self.write("reorder", track_id=sampler, order=0)
        tracks = self.saved("tracks")
        self.assertEqual([tracks[k]["order"] for k in (sampler, "t1", bus, aux)], list(range(4)))
        self.assertEqual(tracks[bus]["name"], "Drum Group")
        self.assertEqual(tracks[bus]["kind"], "bus")
        self.assertEqual(tracks[aux]["fx_chain"][0]["type"], "reverb")
        self.assertEqual(tracks[sampler]["gain"], 1.0)
        self.assertEqual(tracks[sampler]["voice"], "drums")
        pads = tracks[sampler]["drum_pads"]
        self.assertEqual([p["note"] for p in pads], list(range(36, 52)))
        self.assertEqual([pads[i]["audio_ref_id"] for i in (0, 6, 10)], ["k", "h", "o"])
        self.assertEqual(pads[2]["name"], "Snare")
        self.assertEqual(self.command("reorder", track_id=bus, order=4)["error"]["code"], "daw.bad_field")

    def test_duplicate_and_transform_whole_track_beyond_edit_and_read_limits(self):
        self.write("project_edit", edits=[
            put("clips", {"id": "c2", "track_id": "t1", "start_tick": 1920, "length_ticks": 1920}),
            put("automation", {"id": "a", "track_id": "t1", "param": "pan", "points": [{"tick": 0, "value": 1}]}),
        ])
        self.write("project_edit", edits=[
            put("notes", dict(id=f"hit{i}", clip_id="c2", pitch=40, start_tick=i, length_ticks=1, velocity=100))
            for i in range(250)
        ])
        args = dict(track_id="t1", expected_revision=self.rev, request_id="copy")
        result = self.write("duplicate", **args)
        self.assertEqual(self.command("duplicate", **args), result)
        tid = result["track_id"]
        copied = {k for k, clip in self.saved("clips").items() if clip["track_id"] == tid}
        self.assertEqual(len(copied), 2)
        self.assertTrue(copied.isdisjoint({"c1", "c2"}))
        lanes = self.saved("automation")
        self.assertEqual({lane["track_id"] for lane in lanes.values()}, {"t1", tid})
        self.assertTrue(all(lane["points"] == lanes["a"]["points"] for lane in lanes.values()))
        self.assertEqual(self.write("transpose", track_id=tid, semitones=3)["notes_modified"], 252)
        with closing(sqlite3.connect(self.ctx["db_path"])) as con:
            notes = [json.loads(raw) for (raw,) in con.execute("SELECT record_json FROM daw_records WHERE section='notes'")]
        self.assertEqual(len(notes), 504)
        self.assertEqual(sorted(n["pitch"] for n in notes if n["clip_id"] in copied), [43] * 250 + [63, 67])
        self.assertEqual(sorted(n["pitch"] for n in notes if n["clip_id"] not in copied), [40] * 250 + [60, 64])

    def test_cascade_preserves_unrelated_routes_and_records(self):
        self.write("project_edit", edits=[
            put("tracks", {"id": "t1", "kind": "bus"}),
            put("tracks", {"id": "aux", "kind": "aux"}),
            put("tracks", {"id": "src", "kind": "audio", "output_bus_id": "t1", "sends": [send("t1"), send("aux")]}),
            put("tracks", {"id": "dst", "sidechain_source_track_id": "t1"}),
            put("clips", {"id": "keep", "track_id": "dst"}),
            put("notes", {"id": "other", "clip_id": "keep", "pitch": 50}),
            put("automation", {"id": "lane", "track_id": "t1", "param": "gain_db"}),
            put("automation", {"id": "keep", "track_id": "src", "param": "pan"}),
        ])
        self.write("delete", track_id="t1")
        tracks = self.saved("tracks")
        self.assertNotIn("t1", tracks)
        self.assertNotIn("output_bus_id", tracks["src"])
        self.assertNotIn("sidechain_source_track_id", tracks["dst"])
        self.assertEqual(tracks["src"]["sends"], [send("aux")])
        self.assertEqual(set(self.saved("clips")), {"keep"})
        self.assertEqual(set(self.saved("notes")), {"other"})
        self.assertEqual(set(self.saved("automation")), {"keep"})

    def test_routing_validates_complete_graph_and_rolls_back(self):
        bus = self.write("create_bus")["track_id"]
        aux = self.write("create_bus", kind="aux")["track_id"]
        self.write("set_routing", track_id="t1", output_bus_id=bus)
        self.write("set_routing", track_id=bus, sends=[send(aux, 1.5)])
        before = self.saved("tracks")
        for tid, fields in (("t1", {"sidechain_source_track_id": aux}), (aux, {"output_bus_id": bus}),
                            (aux, {"sends": [send(bus)]}), (bus, {"sidechain_source_track_id": bus})):
            error = self.command("set_routing", track_id=tid, **fields)["error"]
            self.assertEqual(error["code"], "daw.routing_cycle")
        for fields in ({"output_bus_id": "missing"}, {"sends": [send("missing")]},
                       {"sidechain_source_track_id": "missing"}):
            error = self.command("set_routing", track_id="t1", **fields)["error"]
            self.assertEqual(error["code"], "daw.dangling_reference")
        result = self.command("project_edit", edits=[
            put("tracks", {**before[bus], "name": "Must roll back"}),
            put("tracks", {**before[aux], "output_bus_id": bus}),
        ])
        self.assertEqual(result["error"]["code"], "daw.routing_cycle")
        self.assertEqual(self.saved("tracks"), before)
        self.write("set_routing", track_id="t1", output_bus_id="", sidechain_source_track_id=aux)
        self.assertNotIn("output_bus_id", self.saved("tracks")["t1"])
        self.write("set_routing", track_id="t1", sidechain_source_track_id="")
        self.assertNotIn("sidechain_source_track_id", self.saved("tracks")["t1"])

    def test_project_edit_rejects_bad_track_fields(self):
        for fields in ({"kind": "invalid"}, {"output_bus_id": 1}, {"frozen": 0}, {"frozen_audio_ref_id": []},
                       {"sidechain_source_track_id": True}, {"sends": [send("t1")] * 9}, {"sends": [None]},
                       {"sends": [send("t1", True)]}, {"sends": [send("t1", 1.51)]},
                       {"sends": [{**send("t1"), "pre_fader": "no"}]}, {"sends": [{"bus_id": "t1"}]}):
            result = self.command("project_edit", edits=[put("tracks", {"id": "t1", **fields})])
            self.assertEqual(result["error"]["code"], "daw.bad_field", fields)
        self.assertEqual(self.saved("tracks")["t1"]["name"], "Lead")

    def test_bounce_dispatch_and_replay(self):
        # B1 owns the module and its savepoint. The wrapper must not double-bump.
        def edit(con, project, tid):
            con.execute("UPDATE daw_projects SET revision=revision+1 WHERE id=?", (project["id"],))
            main.db.bump(con, "print")
            return {"revision": project["revision"] + 1, "track_id": tid}

        bounce = Mock()
        bounce.freeze_track.side_effect = bounce.bounce_track_in_place.side_effect = lambda folder, *args: edit(*args)
        bounce.unfreeze_track.side_effect = edit
        bounce.export_stems.side_effect = lambda folder, project, args: {"revision": project["revision"], "stems": []}
        with patch.dict(sys.modules, bounce=bounce):
            for action in ("freeze", "unfreeze", "bounce_in_place", "export_stems"):
                args = {"request_id": action, "expected_revision": self.rev}
                if action != "export_stems":
                    args["track_id"] = "t1"
                result = self.write(action, **args)
                self.assertEqual(self.command(action, **args), result)
        for fn in (bounce.freeze_track, bounce.unfreeze_track, bounce.bounce_track_in_place, bounce.export_stems):
            fn.assert_called_once()
        with closing(sqlite3.connect(self.ctx["db_path"])) as con:
            self.assertEqual(con.execute("SELECT state_revision FROM app_state").fetchone()[0], self.rev)

    def test_track_audio_references_protect_deletion_and_allow_atomic_reassignment(self):
        track = dict(id="rack", kind="sampler", frozen=True, frozen_audio_ref_id="print",
                     drum_pads=[dict(note=36, audio_ref_id="kick")])
        self.write("project_edit", edits=[put("tracks", track), put("audio_refs", {"id": "print"}),
                                          put("audio_refs", {"id": "kick"})])
        for aid in ("kick", "print"):
            deletion = dict(op="delete", section="audio_refs", id=aid)
            failed = self.command("project_edit", edits=[deletion])
            self.assertEqual(failed["error"]["code"], "daw.dangling_reference")
            self.assertEqual(set(self.saved("audio_refs")), {"kick", "print"})
        self.write("project_edit", edits=[dict(op="delete", section="audio_refs", id="kick"),
                                          put("tracks", dict(track, drum_pads=[dict(note=36)]))])
        self.assertEqual(set(self.saved("audio_refs")), {"print"})

    def test_quantize_keeps_last_note_inside_each_fixed_clip(self):
        self.write("project_edit", edits=[
            put("notes", dict(id="n1", clip_id="c1", pitch=60, length_ticks=1, start_tick=1919)),
            put("clips", dict(id="short", track_id="t1", length_ticks=60, start_tick=1920)),
            put("notes", dict(id="n3", clip_id="short", pitch=70, length_ticks=1, start_tick=59)),
        ])
        self.write("quantize", track_id="t1", grid_ticks=80, swing=0.75)
        notes = self.saved("notes")
        self.assertEqual(notes["n1"]["start_tick"], 1840)
        self.assertEqual(notes["n3"]["start_tick"], 0)
        snapped = midi.transform_notes([{"start_tick": 1919}], "quantize", {"max_start_tick": 1680})
        self.assertEqual(snapped[0]["start_tick"], 1680)

    def test_quantize_strength_swing_scope_and_replay(self):
        self.write("project_edit", edits=[
            put("notes", {"id": "n1", "clip_id": "c1", "pitch": 70, "start_tick": 220}),
            put("clips", {"id": "c2", "track_id": "t1"}),
            put("notes", {"id": "n3", "clip_id": "c2", "pitch": 50, "start_tick": 210}),
        ])
        args = dict(clip_id="c1", grid_ticks=240, strength=0.5, swing=0.5, expected_revision=self.rev, request_id="q")
        result = self.write("quantize", **args)
        self.assertEqual(result["notes_modified"], 1)
        self.assertEqual(self.command("quantize", **args), result)
        self.assertEqual(self.command("quantize", **{**args, "swing": 0})["error"]["code"], "daw.request_conflict")
        self.assertEqual(self.command("delete", track_id="t1", request_id="q")["error"]["code"], "daw.request_conflict")
        self.assertEqual([n["start_tick"] for n in self.saved("notes").values()], [260, 480, 210])
        self.assertEqual(self.command("transpose", clip_id="c1", expected_revision=1)["error"]["code"],
                         "daw.revision_conflict")

    def test_humanize_repeatable_and_bounded(self):
        params = dict(seed=24, timing_ticks=120, velocity_range=64, duration_pct=40)
        notes = list(self.saved("notes").values())
        original = json.loads(json.dumps(notes))
        expected = midi.transform_notes(notes, "humanize", params)
        self.assertEqual(notes, original)
        self.assertNotEqual(expected, notes)
        self.write("humanize", clip_id="c1", **params)
        self.assertEqual(list(self.saved("notes").values()), expected)
        for old, new in zip(notes, expected):
            self.assertTrue(0 <= new["start_tick"] and abs(old["start_tick"] - new["start_tick"]) <= 120)
            self.assertTrue(26 <= new["velocity"] <= 127)
            self.assertTrue(288 <= new["length_ticks"] <= 672)

    def test_pitch_clamps_scale_snap_and_velocity_curve(self):
        self.write("project_edit", edits=[
            put("notes", dict(id="n1", clip_id="c1", pitch=1, velocity=64, start_tick=0)),
            put("notes", dict(id="n2", clip_id="c1", pitch=126, velocity=64, start_tick=240)),
        ])
        self.write("transpose", clip_id="c1", semitones=48)
        self.assertEqual(self.saved("notes")["n2"]["pitch"], 127)
        self.write("transpose", clip_id="c1", semitones=-48)
        self.write("transpose", clip_id="c1", semitones=-1)
        self.assertEqual(self.saved("notes")["n1"]["pitch"], 0)
        self.write("scale_snap", clip_id="c1", root="Db", scale="pentatonic_major")
        self.assertEqual(self.saved("notes")["n1"]["pitch"], 1)
        self.write("velocity_curve", track_id="t1", min_velocity=20, max_velocity=100, curve=2, downbeat_accent=8)
        self.assertEqual([n["velocity"] for n in self.saved("notes").values()], [48, 40])
        for scale, intervals in midi.SCALES.items():
            notes = midi.transform_notes([{"pitch": p} for p in range(128)], "scale_snap", {"root": "A", "scale": scale})
            self.assertTrue(all(0 <= n["pitch"] <= 127 and (n["pitch"] - 9) % 12 in intervals for n in notes))

    def test_invalid_transform_and_oversized_write_are_atomic(self):
        for action, params in (("quantize", {"grid_ticks": 59}), ("quantize", {"swing": 0.76}),
                               ("humanize", {"seed": True}), ("humanize", {"duration_pct": 41}),
                               ("transpose", {"semitones": 49}), ("scale_snap", {"scale": "unknown"}),
                               ("velocity_curve", {"min_velocity": 90, "max_velocity": 89}),
                               ("transpose", {"track_id": "t1"})):
            self.assertEqual(self.command(action, clip_id="c1", **params)["error"]["code"], "daw.bad_field")
        before = self.saved("notes")
        original = main._record_json

        def oversized(rec):
            return original({**rec, "extra": "x" * 36000} if rec["id"] == "n2" else rec)

        with patch.object(main, "_record_json", oversized):
            result = self.command("transpose", track_id="t1", semitones=1)
        self.assertEqual(result["error"]["code"], "daw.response_too_large")
        self.assertEqual(self.saved("notes"), before)
        self.write("transpose", track_id="t1", semitones=1)

    def test_manifest_fields_and_read_only(self):
        manifest = json.loads((ROOT / "rocko-app.json").read_text(encoding="utf-8"))
        tools = {t["name"]: t for t in manifest["tools"]}
        for schema in ("input_schema", "output_schema"):
            self.assertEqual(tools["arrangement_render"][schema]["properties"]["bit_depth"],
                             {"type": "integer", "enum": [16, 24, 32]})
        for field in ("integrated_lufs", "true_peak_dbtp", "stereo_correlation"):
            self.assertEqual(tools["audio_meter"]["output_schema"]["properties"][field], {"type": "number"})
        for tool in ("midi_transform", "track_action"):
            self.assertEqual(call({**self.ctx, "read_only": True}, tool)["error"]["code"], "daw.read_only")
