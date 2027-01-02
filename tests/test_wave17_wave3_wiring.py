"""End-to-end main.invoke wiring tests for v1.8.0 Wave 3 universal-genre tools."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import wave

from test_backend import ROOT, call, make_context, mk, records


class Wave3MainWiringTests(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory()))
        self.ctx = make_context(self.app)
        self.pid, self.rev = mk(self.ctx)

    def test_midi_transform_generative_and_groove_actions(self):
        rev = self.rev
        chords = call(
            self.ctx,
            "midi_transform",
            project_id=self.pid,
            expected_revision=rev,
            request_id="gen-chords-1",
            track_id="t1",
            action="generate_chords",
            root="D",
            scale="dorian",
            voicing="jazz_rootless_a",
            numerals=["ii7", "V7", "Imaj7", "vi7"],
        )
        self.assertTrue(chords["ok"], chords)
        self.assertGreaterEqual(chords["notes_modified"], 12)
        cid = chords["clip_id"]
        rev = chords["revision"]

        grooved = call(
            self.ctx,
            "midi_transform",
            project_id=self.pid,
            expected_revision=rev,
            request_id="groove-1",
            clip_id=cid,
            action="apply_groove",
            groove="dilla_drunk",
            amount=0.85,
            seed=7,
        )
        self.assertTrue(grooved["ok"], grooved)
        rev = grooved["revision"]

        ramp = call(
            self.ctx,
            "midi_transform",
            project_id=self.pid,
            expected_revision=rev,
            request_id="cc-1",
            clip_id=cid,
            action="cc_ramp",
            cc=11,
            params_json=json.dumps({"start_tick": 0, "end_tick": 3840, "start_val": 60, "end_val": 115, "steps": 8, "curve": "arch"}),
        )
        self.assertTrue(ramp["ok"], ramp)
        self.assertGreaterEqual(ramp["cc_events_added"], 8)
        clip = next(c for c in records(self.ctx, self.pid, "clips") if c["id"] == cid)
        self.assertGreaterEqual(len(clip.get("cc_events") or []), 8)

    def test_producer_session_universal_genres_via_main_invoke(self):
        status = call({**self.ctx, "read_only": True}, "producer_session", action="status")
        self.assertTrue(status["ok"], status)
        self.assertEqual(len(status["genres"]), 19)

        plan = call(
            {**self.ctx, "read_only": True},
            "producer_session",
            action="plan",
            project_id=self.pid,
            prompt="3/4 orchestral waltz in D minor",
            bars=16,
            seed=11,
        )
        self.assertTrue(plan["ok"], plan)
        self.assertEqual(plan["musical_brief"]["style"], "orchestral")

        committed = call(
            self.ctx,
            "producer_session",
            action="commit",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="orch-commit-1",
            style="jazz",
            prompt="smoky jazz trio",
            bars=16,
            seed=42,
        )
        self.assertTrue(committed["ok"], committed)
        self.assertEqual(committed["musical_brief"]["style"], "jazz")
        self.assertGreater(len(records(self.ctx, self.pid, "notes")), 20)

    def test_sfx_generate_stereo_24bit_foley_via_main_invoke(self):
        res = call(
            self.ctx,
            "sfx_generate",
            project_id=self.pid,
            preset="riser_cinematic",
            duration_s=1.0,
            sample_rate=48000,
            intensity=0.8,
            seed=99,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["channels"], 2)
        self.assertEqual(res["sample_width"], 3)
        wav_path = self.app / res["relative_path"]
        with wave.open(str(wav_path), "rb") as wf:
            self.assertEqual((wf.getnchannels(), wf.getsampwidth(), wf.getframerate()), (2, 3, 48000))

    def test_manifest_v180_contract(self):
        m = json.loads((ROOT / "rocko-app.json").read_text(encoding="utf-8"))
        self.assertEqual(m["version"], "2.1.1")
        self.assertEqual(len(m["tools"]), 39)
        self.assertLessEqual((ROOT / "rocko-app.json").stat().st_size, 58000)


if __name__ == "__main__":
    unittest.main()
