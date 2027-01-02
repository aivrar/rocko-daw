"""End-to-end main.invoke wiring tests for v1.7.0 Wave 2 tools."""
from __future__ import annotations

import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import wave

from test_backend import ROOT, call, make_context, mk, records


def _write_sine_wav(path: Path, freq: float = 440.0, duration_s: float = 0.6, sr: int = 44100) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = int(round(duration_s * sr))
    buf = bytearray()
    for i in range(frames):
        s = int(max(-32767, min(32767, round(0.5 * math.sin(2.0 * math.pi * freq * i / sr) * 32767))))
        lo, hi = s & 0xFF, (s >> 8) & 0xFF
        buf.extend((lo, hi, lo, hi))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(buf))


class Wave2MainWiringTests(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory()))
        self.ctx = make_context(self.app)
        self.pid, self.rev = mk(self.ctx)

    def test_instrument_action_catalog_assign_render_and_readonly(self):
        cat = call({**self.ctx, "read_only": True}, "instrument_action", action="catalog")
        self.assertTrue(cat["ok"], cat)
        self.assertEqual(len(cat["packs"]), 12)
        self.assertGreaterEqual(len(cat["native_va_presets"]), 18)

        ro_assign = call(
            {**self.ctx, "read_only": True},
            "instrument_action",
            action="assign",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="ro-assign",
            track_id="t1",
            engine="native_va",
            patch_id="berlin_acid",
        )
        self.assertFalse(ro_assign["ok"])
        self.assertEqual(ro_assign["error"]["code"], "daw.read_only")

        assigned = call(
            self.ctx,
            "instrument_action",
            action="assign",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="assign-1",
            track_id="t1",
            engine="native_va",
            patch_id="berlin_acid",
            params_json=json.dumps({"cutoff_hz": 1200, "q": 2.4}),
        )
        self.assertTrue(assigned["ok"], assigned)
        self.assertEqual(assigned["revision"], self.rev + 1)
        self.assertEqual(assigned["instrument"]["engine"], "native_va")
        self.assertEqual(assigned["instrument"]["patch_id"], "berlin_acid")
        self.assertEqual(assigned["instrument"]["params"]["cutoff_hz"], 1200)

        rendered = call(
            self.ctx,
            "instrument_action",
            action="render_track",
            project_id=self.pid,
            track_id="t1",
            sample_rate=44100,
        )
        self.assertTrue(rendered["ok"], rendered)
        self.assertEqual(rendered["engine_used"], "native_va")
        self.assertTrue((self.app / rendered["relative_path"]).is_file())

    def test_master_action_and_fx_chain_set_pro_params_json(self):
        ro = call({**self.ctx, "read_only": True}, "master_action", project_id=self.pid, action="get_chain")
        self.assertTrue(ro["ok"], ro)
        self.assertFalse(ro["exists"])
        self.assertIn("club_techno", ro["profiles"])

        ro_write = call(
            {**self.ctx, "read_only": True},
            "master_action",
            project_id=self.pid,
            action="auto_master",
            expected_revision=self.rev,
            request_id="m-ro",
            profile="jazz_acoustic",
        )
        self.assertFalse(ro_write["ok"])
        self.assertEqual(ro_write["error"]["code"], "daw.read_only")

        auto_m = call(
            self.ctx,
            "master_action",
            project_id=self.pid,
            action="auto_master",
            expected_revision=self.rev,
            request_id="m-auto-1",
            profile="streaming_balanced",
            ceiling_dbtp=-1.5,
        )
        self.assertTrue(auto_m["ok"], auto_m)
        self.assertEqual(auto_m["ceiling_dbtp"], -1.5)
        rev = auto_m["revision"]

        # fx_chain_set on t1 with pro FX using host-compliant params_json wrapper
        pro_chain = [
            {"type": "eq_pro", "params": {"params_json": json.dumps({"bands": [{"type": "highpass", "freq": 40, "gain": 0, "q": 0.707, "mode": "stereo"}]})}},
            {"type": "comp_pro", "params": {"params_json": json.dumps({"mode": "opto", "threshold": -18, "ratio": 3.0})}},
            {"type": "ms_imager", "params": {"params_json": json.dumps({"width": 1.15, "mono_below_hz": 120})}},
            {"type": "limiter_tp", "params": {"params_json": json.dumps({"ceiling_dbtp": -1.2, "oversample": 4})}},
        ]
        fx_res = call(
            self.ctx,
            "fx_chain_set",
            project_id=self.pid,
            track_id="t1",
            expected_revision=rev,
            chain=pro_chain,
        )
        self.assertTrue(fx_res["ok"], fx_res)
        self.assertEqual([s["type"] for s in fx_res["chain"]], ["eq_pro", "comp_pro", "ms_imager", "limiter_tp"])
        self.assertEqual(fx_res["chain"][1]["params"]["mode"], "opto")
        rev = fx_res["revision"]

        # master_action set_chain via chain_json
        custom_master = [
            {"type": "ms_imager", "params": {"width": 1.05, "mono_below_hz": 130}},
            {"type": "limiter_tp", "params": {"ceiling_dbtp": -1.0}},
        ]
        m_set = call(
            self.ctx,
            "master_action",
            project_id=self.pid,
            action="set_chain",
            expected_revision=rev,
            request_id="m-set-1",
            chain_json=json.dumps(custom_master),
        )
        self.assertTrue(m_set["ok"], m_set)
        self.assertEqual([s["type"] for s in m_set["chain"]], ["ms_imager", "limiter_tp"])

    def test_fx_chain_set_auto_materializes_master_bus(self):
        res = call(
            self.ctx,
            "fx_chain_set",
            project_id=self.pid,
            track_id="t-master",
            expected_revision=self.rev,
            chain=[{"type": "limiter_tp", "params": {"params_json": json.dumps({"ceiling_dbtp": -1.0})}}],
        )
        self.assertTrue(res["ok"], res)
        master_rec = next(t for t in records(self.ctx, self.pid, "tracks") if t["id"] == "t-master")
        self.assertEqual(master_rec["kind"], "master")

    def test_audio_elastic_audio_to_midi_via_main_invoke(self):
        rel = "data/outputs/samples/a440.wav"
        _write_sine_wav(self.app / rel, freq=440.0, duration_s=0.6)
        res = call(
            self.ctx,
            "audio_elastic",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="a2m-1",
            action="audio_to_midi",
            relative_path=rel,
            target_track_id="t1",
            min_note_s=0.05,
        )
        self.assertTrue(res["ok"], res)
        self.assertGreaterEqual(res["note_count"], 1)
        self.assertIn(69, res["pitches"])

    def test_manifest_v170_structure_and_size(self):
        manifest_path = ROOT / "rocko-app.json"
        self.assertLessEqual(manifest_path.stat().st_size, 58000)
        m = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(m["version"], "2.1.0")
        names = {t["name"] for t in m["tools"]}
        self.assertIn("instrument_action", names)
        self.assertIn("master_action", names)
        self.assertEqual(len(names), 39)


if __name__ == "__main__":
    unittest.main()
