"""End-to-end main.invoke wiring tests for v2.0.0 Wave 4 (ai_critic, auto_produce, match_reference)."""
from __future__ import annotations

import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import wave

from test_backend import ROOT, call, make_context, mk


def _write_tone(path: Path, freqs: list[float], duration_s: float = 1.5, sr: int = 44100) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(round(duration_s * sr))
    buf = bytearray()
    scale = 0.28 / max(1, len(freqs))
    for i in range(n):
        t = i / sr
        val = sum(math.sin(2.0 * math.pi * f * t) for f in freqs) * scale
        s = int(max(-32767, min(32767, round(val * 32767))))
        lo, hi = s & 0xFF, (s >> 8) & 0xFF
        buf.extend((lo, hi, lo, hi))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(buf))


class Wave4MainWiringTests(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory()))
        self.ctx = make_context(self.app)
        self.pid, self.rev = mk(self.ctx)

    def test_ai_critic_status_evaluate_qualify_and_readonly(self):
        st = call({**self.ctx, "read_only": True}, "ai_critic", action="status")
        self.assertTrue(st["ok"], st)
        self.assertEqual(len(st["fault_classes"]), 8)

        ro_qual = call({**self.ctx, "read_only": True}, "ai_critic", action="qualify", pairs_per_fault=1)
        self.assertFalse(ro_qual["ok"])
        self.assertEqual(ro_qual["error"]["code"], "daw.read_only")

        ref_rel = "data/outputs/samples/clean_c_major.wav"
        _write_tone(self.app / ref_rel, [261.63, 329.63, 392.0], duration_s=1.5)
        ev = call(
            {**self.ctx, "read_only": True},
            "ai_critic",
            action="evaluate",
            project_id=self.pid,
            relative_path=ref_rel,
            root="C",
            scale="major",
            mode="deterministic",
        )
        self.assertTrue(ev["ok"], ev)
        self.assertGreaterEqual(ev["score"], 0.0)
        self.assertIn("axes", ev)
        self.assertIn("faults", ev)

        qual = call(self.ctx, "ai_critic", action="qualify", pairs_per_fault=1)
        self.assertTrue(qual["ok"], qual)
        self.assertTrue(qual["qualified"], qual)

    def test_master_match_reference_and_auto_produce_via_main_invoke(self):
        ref_rel = "data/outputs/samples/ref_bright.wav"
        _write_tone(self.app / ref_rel, [100.0, 500.0, 4500.0, 9000.0], duration_s=1.5)
        mres = call(
            self.ctx,
            "master_action",
            project_id=self.pid,
            action="match_reference",
            expected_revision=self.rev,
            request_id="match-ref-1",
            reference_wav_path=ref_rel,
            max_band_db=3.5,
        )
        self.assertTrue(mres["ok"], mres)
        self.assertIn("eq_deltas_db", mres)
        rev = mres["revision"]

        ro_auto = call(
            {**self.ctx, "read_only": True},
            "auto_produce",
            project_id=self.pid,
            expected_revision=rev,
            request_id="auto-ro",
            prompt="jazz trio",
        )
        self.assertFalse(ro_auto["ok"])
        self.assertEqual(ro_auto["error"]["code"], "daw.read_only")

        ap = call(
            self.ctx,
            "auto_produce",
            project_id=self.pid,
            expected_revision=rev,
            request_id="auto-jazz-1",
            prompt="smoky jazz trio",
            genre="jazz",
            bars=8,
            seed=7,
            max_iterations=1,
            critic_mode="deterministic",
        )
        self.assertTrue(ap["ok"], ap)
        self.assertEqual(ap["genre"], "jazz")
        self.assertTrue((self.app / ap["final_render_path"]).is_file())
        self.assertGreater(ap["revision"], rev)

    def test_manifest_v200_contract(self):
        manifest_path = ROOT / "rocko-app.json"
        self.assertLessEqual(manifest_path.stat().st_size, 58000)
        m = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(m["version"], "2.1.1")
        names = {t["name"] for t in m["tools"]}
        self.assertEqual(len(names), 39)
        self.assertIn("ai_critic", names)
        self.assertIn("auto_produce", names)


if __name__ == "__main__":
    unittest.main()
