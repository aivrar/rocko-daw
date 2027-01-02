"""v2.1.1 Zero-P1 Final Hardening regression tests covering all 10 dual-reaudit findings."""
from __future__ import annotations

from array import array
from contextlib import closing
import json
import math
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory, gettempdir
import unittest
from unittest.mock import patch
import wave

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import arrangement_render  # noqa: E402
import audio_meter  # noqa: E402
import backends  # noqa: E402
import db  # noqa: E402
import fx  # noqa: E402
import instruments  # noqa: E402
import main  # noqa: E402
import revise  # noqa: E402


def _off_c_temp() -> Path:
    if os.name == "nt":
        root = Path(os.environ.get("TEMP", ""))
        if not root.is_absolute() or backends.is_c_drive_path(root):
            root = Path(r"E:\AgentRocko_tmp\temp")
    else:
        root = Path(gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    return root


def _write_tone(path: Path, freq: float = 220.0, amp: float = 0.25, duration_s: float = 0.5, sr: int = 44100) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(round(duration_s * sr))
    pcm = array("h")
    for i in range(n):
        v = max(-32767, min(32767, int(round(amp * math.sin(math.tau * freq * i / sr) * 32767.0))))
        pcm.append(v)
        pcm.append(v)
    with wave.open(str(path), "wb") as wf:
        wf.setparams((2, 2, sr, 0, "NONE", ""))
        wf.writeframes(pcm.tobytes())


class ZeroP1Tests(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory(dir=_off_c_temp())))
        (self.app / "data").mkdir(parents=True, exist_ok=True)
        self.db_path = self.app / "data/project.db"
        self.con = self.enterContext(closing(db.connect(str(self.db_path))))
        self.ctx = {
            "app_id": "rocko-daw",
            "db_path": str(self.db_path),
            "read_only": False,
            "job_id": "",
            "report_progress": lambda *a: None,
        }
        res = main.invoke("project_create", {"name": "v2.1.1 Zero P1", "bpm": 120}, self.ctx)
        self.assertTrue(res["ok"], res)
        self.pid = res["project_id"]
        self.rev = res["revision"]

    def test_01_synth_commit_and_arrangement_apply_sync_timeline_bpm_and_keep_meter_changes(self):
        # Write a timeline with 120 BPM + 4/4 at tick 0 and 5/4 at tick 7680.
        tl = {
            "id": "timeline",
            "bpm": 120,
            "tempo_map": [{"tick": 0, "bpm": 120.0, "curve": "step"}],
            "meter_map": [
                {"tick": 0, "numerator": 4, "denominator": 4},
                {"tick": 7680, "numerator": 5, "denominator": 4},
            ],
        }
        ed = main.invoke("project_edit", {
            "project_id": self.pid,
            "expected_revision": self.rev,
            "request_id": "seed-tl",
            "edits": [{"op": "put", "section": "meta", "id": "timeline", "record": json.dumps(tl)}],
        }, self.ctx)
        self.assertTrue(ed["ok"], ed)
        self.rev = ed["revision"]

        # Synth commit at 160 BPM in 7/8 must update tick-0 BPM to 160 AND preserve the tick-7680 5/4 meter!
        commit = main.invoke("producer_session", {
            "project_id": self.pid,
            "expected_revision": self.rev,
            "request_id": "synth-160",
            "action": "commit",
            "style": "house",
            "compose_mode": "synth",
            "bpm": 160,
            "meter": "7/8",
            "bars": 16,
        }, self.ctx)
        self.assertTrue(commit["ok"], commit)
        self.rev = commit["revision"]

        meta_read = main.invoke("project_read", {"project_id": self.pid, "section": "meta"}, self.ctx)
        self.assertTrue(meta_read["ok"], meta_read)
        meta = json.loads(meta_read["records"][0])
        self.assertEqual(meta["bpm"], 160)
        self.assertEqual(meta["tempo_map"][0]["bpm"], 160)
        self.assertEqual((meta["meter_map"][0]["numerator"], meta["meter_map"][0]["denominator"]), (7, 8))
        self.assertTrue(
            any(m["tick"] == 7680 and m["numerator"] == 5 and m["denominator"] == 4 for m in meta["meter_map"]),
            meta["meter_map"],
        )

        # arrangement_apply changing BPM to 132 must also sync meta/timeline tick-0 BPM!
        arr = main.invoke("arrangement_apply", {
            "project_id": self.pid,
            "expected_revision": self.rev,
            "request_id": "arr-132",
            "genre": "house",
            "bpm": 132,
            "duration_minutes": 0.5,
        }, self.ctx)
        self.assertTrue(arr["ok"], arr)
        meta2 = json.loads(main.invoke("project_read", {"project_id": self.pid, "section": "meta"}, self.ctx)["records"][0])
        self.assertEqual(meta2["bpm"], 132)
        self.assertEqual(meta2["tempo_map"][0]["bpm"], 132)

    def test_02_oversized_tempo_map_refused_before_commit(self):
        # 640-point tempo map would exceed project_read(meta) 36,000 B ceiling.
        huge_tm = [{"tick": i * 480, "bpm": 100.0 + (i % 40), "curve": "step"} for i in range(640)]
        ed = main.invoke("project_edit", {
            "project_id": self.pid,
            "expected_revision": self.rev,
            "request_id": "huge-tl",
            "edits": [{"op": "put", "section": "meta", "id": "timeline", "record": json.dumps({"tempo_map": huge_tm})}],
        }, self.ctx)
        self.assertFalse(ed["ok"])
        self.assertEqual(ed["error"]["code"], "daw.response_too_large")
        # Project remains cleanly readable!
        rd = main.invoke("project_read", {"project_id": self.pid, "section": "meta"}, self.ctx)
        self.assertTrue(rd["ok"], rd)

    def test_03_direct_match_reference_preserves_existing_master_inserts(self):
        ref_wav = self.app / "data/ref_master.wav"
        _write_tone(ref_wav, freq=330.0, amp=0.30, duration_s=1.0)
        existing_chain = fx.normalize([
            {"type": "vst3_plugin", "enabled": True, "params": {"plugin_path": "E:/vst/console.vst3", "preset_name": "Warm", "wet": 0.4}},
            {"type": "highpass", "enabled": True, "params": {"frequency": 30.0}},
            {"type": "delay", "enabled": True, "params": {"delay_time": 0.25, "feedback": 0.2, "wet": 0.15}},
        ])
        set_r = main.invoke("master_action", {
            "project_id": self.pid,
            "action": "set_chain",
            "expected_revision": self.rev,
            "request_id": "seed-master",
            "chain_json": json.dumps(existing_chain),
        }, self.ctx)
        self.assertTrue(set_r["ok"], set_r)
        self.rev = set_r["revision"]

        matched = main.invoke("master_action", {
            "project_id": self.pid,
            "action": "match_reference",
            "expected_revision": self.rev,
            "request_id": "match-preserve",
            "reference_wav_path": "data/ref_master.wav",
            "ceiling_dbtp": -1.0,
        }, self.ctx)
        self.assertTrue(matched["ok"], matched)
        types = [item["type"] for item in matched["chain"]]
        self.assertIn("vst3_plugin", types)
        self.assertIn("highpass", types)
        self.assertIn("delay", types)
        self.assertIn("eq_pro", types)
        self.assertIn("ms_imager", types)
        self.assertIn("limiter_tp", types)
        vst = next(item for item in matched["chain"] if item["type"] == "vst3_plugin")
        self.assertEqual(vst["params"]["plugin_path"], "E:/vst/console.vst3")
        self.assertEqual(vst["params"]["preset_name"], "Warm")
        self.assertAlmostEqual(vst["params"]["wet"], 0.4, places=3)

    def test_04_neutral_sampler_params_keep_unity_gain_and_unmatched_layers_stay_silent(self):
        pad_wav = self.app / "data/kick_pad.wav"
        _write_tone(pad_wav, freq=120.0, amp=0.5, duration_s=0.25, sr=44100)
        aref = {
            "id": "aref-kick",
            "name": "Kick",
            "relative_path": "data/kick_pad.wav",
            "sample_rate": 44100,
            "channels": 2,
            "sample_width": 2,
            "duration_s": 0.25,
        }
        # Compare plain sampler pad (fast path) vs neutral advanced pad (hold_s=0, drive=0 via instruments._sampler).
        base_proj = {
            "id": "p-sam",
            "revision": 1,
            "bpm": 120,
            "meta": [],
            "audio_refs": [aref],
            "clips": [{"id": "c1", "track_id": "t1", "kind": "midi", "start_tick": 0, "length_ticks": 960}],
            "notes": [{"id": "n1", "clip_id": "c1", "pitch": 36, "start_tick": 0, "length_ticks": 480, "velocity": 127}],
        }
        tr_plain = {"id": "t1", "kind": "sampler", "gain": 1.0, "pan": 0.0, "drum_pads": [{"note": 36, "audio_ref_id": "aref-kick", "gain": 1.0, "pan": 0.0}]}
        tr_neutral = {"id": "t1", "kind": "sampler", "gain": 1.0, "pan": 0.0, "drum_pads": [{"note": 36, "audio_ref_id": "aref-kick", "gain": 1.0, "pan": 0.0, "hold_s": 0.0, "drive": 0.0}]}
        r_plain = arrangement_render.render_arrangement(
            self.app, {**base_proj, "tracks": [tr_plain]}, {"format": "wav", "bit_depth": 24, "sample_rate": 44100, "bypass_master_limiter": True, "output_name": "sam_plain"}
        )
        r_neutral = arrangement_render.render_arrangement(
            self.app, {**base_proj, "tracks": [tr_neutral]}, {"format": "wav", "bit_depth": 24, "sample_rate": 44100, "bypass_master_limiter": True, "output_name": "sam_neutral"}
        )
        m_plain = audio_meter.analyze_wav(self.app, {"wav_path": r_plain["relative_path"]})
        m_neutral = audio_meter.analyze_wav(self.app, {"wav_path": r_neutral["relative_path"]})
        self.assertAlmostEqual(m_plain["peak_dbfs"], m_neutral["peak_dbfs"], delta=0.15)

        # Velocity-50 note against 90..127-only layer MUST stay completely silent (zero fake synthetic drum hit!).
        tr_layer = {
            "id": "t1",
            "kind": "sampler",
            "gain": 1.0,
            "pan": 0.0,
            "drum_pads": [{"note": 36, "velocity_layers": [{"min_vel": 90, "max_vel": 127, "audio_ref_id": "aref-kick"}]}],
        }
        proj_silent = {
            **base_proj,
            "tracks": [tr_layer],
            "notes": [{"id": "n1", "clip_id": "c1", "pitch": 36, "start_tick": 0, "length_ticks": 480, "velocity": 50}],
        }
        r_silent = arrangement_render.render_arrangement(
            self.app, proj_silent, {"format": "wav", "bit_depth": 24, "sample_rate": 44100, "bypass_master_limiter": True, "output_name": "sam_silent"}
        )
        m_silent = audio_meter.analyze_wav(self.app, {"wav_path": r_silent["relative_path"]})
        self.assertLessEqual(m_silent["peak_linear"], 1e-6)

    def test_05_instruments_implicit_loop_respects_7_8_meter(self):
        proj = {
            "bpm": 120,
            "meta": [{"id": "timeline", "meter_map": [{"tick": 0, "numerator": 7, "denominator": 8}]}],
            "clips": [{"id": "c1", "track_id": "t1", "kind": "midi", "start_tick": 0, "length_ticks": 3360, "loop_enabled": True}],
            "notes": [{"id": "n1", "clip_id": "c1", "pitch": 60, "start_tick": 0, "length_ticks": 240, "velocity": 100}],
        }
        gates, _ = instruments._performance(proj, 44100)
        # In 7/8 at 120 BPM, 1 bar = 1680 ticks = 1.75s -> 2 repeats across 3360 ticks: frame 0 and round(1.75 * 44100) = 77175!
        self.assertEqual(len(gates), 2)
        self.assertEqual(gates[0][0], 0)
        self.assertEqual(gates[1][0], round(1.75 * 44100))

    def test_06_harmony_repair_skips_muted_notes_and_jazz_tritone_resolution(self):
        tr = {"id": "t-piano", "name": "Jazz Piano", "kind": "midi", "role": "chord", "gain": 0.85, "pan": 0.0, "fx_chain": []}
        clip = {"id": "c-jazz", "track_id": "t-piano", "kind": "midi", "start_tick": 0, "length_ticks": 3840}
        # Db7 (Db, F, Ab, B) resolving to Cmaj7 (C, E, G, B), plus a muted out-of-key note.
        notes = [
            {"id": "n1", "clip_id": "c-jazz", "pitch": 61, "start_tick": 0, "length_ticks": 1920, "velocity": 90},    # Db4
            {"id": "n2", "clip_id": "c-jazz", "pitch": 65, "start_tick": 0, "length_ticks": 1920, "velocity": 90},    # F4
            {"id": "n3", "clip_id": "c-jazz", "pitch": 68, "start_tick": 0, "length_ticks": 1920, "velocity": 90},    # Ab4
            {"id": "n4", "clip_id": "c-jazz", "pitch": 71, "start_tick": 0, "length_ticks": 1920, "velocity": 90},    # B4
            {"id": "n5", "clip_id": "c-jazz", "pitch": 60, "start_tick": 1920, "length_ticks": 1920, "velocity": 90}, # C4
            {"id": "n6", "clip_id": "c-jazz", "pitch": 64, "start_tick": 1920, "length_ticks": 1920, "velocity": 90}, # E4
            {"id": "n7", "clip_id": "c-jazz", "pitch": 67, "start_tick": 1920, "length_ticks": 1920, "velocity": 90}, # G4
            {"id": "n8", "clip_id": "c-jazz", "pitch": 71, "start_tick": 1920, "length_ticks": 1920, "velocity": 90}, # B4
            {"id": "nm", "clip_id": "c-jazz", "pitch": 66, "start_tick": 1920, "length_ticks": 1920, "velocity": 100, "muted": True},
        ]
        self.con.execute("INSERT OR REPLACE INTO daw_records VALUES (?,?,?,?)", (self.pid, "tracks", tr["id"], json.dumps(tr)))
        self.con.execute("INSERT OR REPLACE INTO daw_records VALUES (?,?,?,?)", (self.pid, "clips", clip["id"], json.dumps(clip)))
        for n in notes:
            self.con.execute("INSERT OR REPLACE INTO daw_records VALUES (?,?,?,?)", (self.pid, "notes", n["id"], json.dumps(n)))
        self.con.commit()

        fake_eval = {"faults": [{"code": "out_of_key_clash", "severity": "high"}], "metrics": {}}
        fixes = revise.plan_targeted_fixes(self.con, self.pid, fake_eval, "jazz", "C", "major", 1)
        self.assertFalse(any("scale_snap" in f for f in fixes), fixes)
        loaded = {json.loads(r[0])["id"]: json.loads(r[0])["pitch"]
                  for r in self.con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section='notes'", (self.pid,))}
        self.assertEqual(loaded["n1"], 61)
        self.assertEqual(loaded["n3"], 68)
        self.assertEqual(loaded["nm"], 66)

    def test_07_dropout_repair_preserves_user_fades_filters_and_muted_clips(self):
        tr1 = {"id": "t-lead", "name": "Lead", "kind": "midi", "role": "lead", "gain": 0.85, "pan": 0.0, "fx_chain": []}
        tr2 = {"id": "t-muted", "name": "Muted", "kind": "midi", "role": "pad", "gain": 0.85, "pan": 0.0, "mute": True, "fx_chain": []}
        c1 = {"id": "c1", "track_id": "t-lead", "kind": "midi", "start_tick": 0, "length_ticks": 960}
        c2 = {"id": "c2", "track_id": "t-lead", "kind": "midi", "start_tick": 2880, "length_ticks": 960}
        cm = {"id": "cm", "track_id": "t-lead", "kind": "midi", "start_tick": 960, "length_ticks": 1920, "muted": True}
        fade_lane = {
            "id": "lane-fade",
            "track_id": "t-lead",
            "param": "gain_db",
            "enabled": True,
            "points": [{"tick": 0, "value": -60.0, "curve": "linear"}, {"tick": 480, "value": 0.0, "curve": "linear"}, {"tick": 3840, "value": -60.0, "curve": "linear"}],
        }
        filt_lane = {
            "id": "lane-filt",
            "track_id": "t-muted",
            "param": "lowpass_hz",
            "enabled": True,
            "points": [{"tick": 0, "value": 90.0, "curve": "linear"}],
        }
        for sec, rec in (("tracks", tr1), ("tracks", tr2), ("clips", c1), ("clips", c2), ("clips", cm), ("automation", fade_lane), ("automation", filt_lane)):
            self.con.execute("INSERT OR REPLACE INTO daw_records VALUES (?,?,?,?)", (self.pid, sec, rec["id"], json.dumps(rec)))
        self.con.commit()

        fake_eval = {"faults": [{"code": "dead_silence_dropout", "severity": "high"}], "metrics": {}}
        revise.plan_targeted_fixes(self.con, self.pid, fake_eval, "house", "C", "minor", 1)

        # User fade (-60 dB), muted track 90 Hz filter, and deliberately muted clip MUST stay intact!
        fade_after = json.loads(self.con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND id='lane-fade'", (self.pid,)).fetchone()[0])
        filt_after = json.loads(self.con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND id='lane-filt'", (self.pid,)).fetchone()[0])
        cm_after = json.loads(self.con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND id='cm'", (self.pid,)).fetchone()[0])
        self.assertEqual(fade_after["points"][0]["value"], -60.0)
        self.assertEqual(fade_after["points"][-1]["value"], -60.0)
        self.assertEqual(filt_after["points"][0]["value"], 90.0)
        self.assertTrue(cm_after["muted"])

    def test_08_auto_produce_surfaces_vst3_bypass_warning_and_caps_verdict(self):
        # Seed a clean audio clip + unavailable VST3 insert on track.
        wav = self.app / "data/clean.wav"
        _write_tone(wav, freq=261.63, amp=0.25, duration_s=1.0)
        tr = {
            "id": "t1",
            "name": "Synth",
            "kind": "audio",
            "role": "synth",
            "gain": 0.9,
            "pan": 0.0,
            "fx_chain": fx.normalize([{"type": "vst3_plugin", "enabled": True, "params": {"plugin_path": "E:/missing/nope.vst3"}}]),
        }
        aref = {"id": "a1", "name": "Clean", "relative_path": "data/clean.wav", "sample_rate": 44100, "channels": 2, "sample_width": 2, "duration_s": 1.0}
        clip = {"id": "c1", "track_id": "t1", "kind": "audio", "audio_ref_id": "a1", "relative_path": "data/clean.wav", "start_tick": 0, "length_ticks": 960}
        for sec, rec in (("tracks", tr), ("audio_refs", aref), ("clips", clip)):
            self.con.execute("INSERT OR REPLACE INTO daw_records VALUES (?,?,?,?)", (self.pid, sec, rec["id"], json.dumps(rec)))
        self.con.commit()

        perfect_eval = {
            "score": 100.0,
            "verdict": "release_ready",
            "faults": [],
            "metrics": {"duration_s": 1.0, "integrated_lufs": -14.0, "matched_score": 100.0},
            "warnings": [],
            "ears_mode": "deterministic",
        }
        with patch("critic.evaluate_audio", return_value=perfect_eval):
            ap = main.invoke("auto_produce", {
                "project_id": self.pid,
                "expected_revision": self.rev,
                "request_id": "ap-vst3-warn",
                "skip_compose": True,
                "max_iterations": 0,
                "critic_mode": "deterministic",
            }, self.ctx)
        self.assertTrue(ap["ok"], ap)
        self.assertIn("warnings", ap)
        self.assertTrue(any("vst3" in w.lower() for w in ap["warnings"]), ap["warnings"])
        self.assertNotEqual(ap["final_verdict"], "release_ready")
        self.assertEqual(ap["final_verdict"], "needs_polish")


if __name__ == "__main__":
    unittest.main()
