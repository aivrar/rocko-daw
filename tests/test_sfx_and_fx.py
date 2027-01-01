import hashlib
import json
import unittest
import wave
from pathlib import Path
from tempfile import TemporaryDirectory

from test_backend import call, make_context, mk, put, records


class SfxAndFxTests(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory()))
        self.ctx = make_context(self.app)
        self.pid, self.revision = mk(self.ctx)

    def test_sfx_presets_make_distinct_valid_pcm_wavs(self):
        receipts = []
        for preset in ("pickup", "laser", "explosion", "powerup", "hit", "jump", "blip", "click"):
            with self.subTest(preset=preset):
                receipt = call(self.ctx, "sfx_generate", project_id=self.pid, preset=preset, seed=42)
                self.assertTrue(receipt["ok"], receipt)
                path = self.app / receipt["relative_path"]
                data = path.read_bytes()
                self.assertEqual(receipt["sha256"], hashlib.sha256(data).hexdigest())
                self.assertEqual(receipt["bytes"], len(data))
                with wave.open(str(path), "rb") as wav:
                    self.assertEqual((wav.getframerate(), wav.getsampwidth(), wav.getnchannels()), (44100, 2, 1))
                    self.assertTrue(any(wav.readframes(wav.getnframes())))
                receipts.append(receipt["sha256"])
        self.assertEqual(len(set(receipts)), 8)

    def test_custom_sfx_envelope_and_seed_are_reproducible(self):
        args = dict(project_id=self.pid, preset="custom", waveform="noise", frequency_hz=4000,
                    pitch_slide=-2, envelope=dict(attack=.01, sustain=.03, decay=.06))
        first = call(self.ctx, "sfx_generate", **args, seed=10)
        self.assertTrue(first["ok"], first)
        self.assertEqual(first, call(self.ctx, "sfx_generate", **args, seed=10))
        self.assertNotEqual(first["sha256"], call(self.ctx, "sfx_generate", **args, seed=11)["sha256"])
        with wave.open(str(self.app / first["relative_path"]), "rb") as wav:
            self.assertEqual(wav.getnframes(), 4410)

    def test_invalid_or_readonly_sfx_does_not_write(self):
        for args in (dict(preset="missing"), dict(seed=True), dict(pitch_slide=float("nan")),
                     dict(envelope={"sustain": 3}), dict(waveform="unknown")):
            with self.subTest(args=args):
                invalid = call(self.ctx, "sfx_generate", project_id=self.pid, **args)
                self.assertEqual(invalid["error"]["code"], "daw.bad_field")
        readonly = call({**self.ctx, "read_only": True}, "sfx_generate", project_id=self.pid)
        self.assertEqual(readonly["error"]["code"], "daw.read_only")
        self.assertFalse((self.app / "data" / "outputs").exists())

    def set_rack(self, chain, **kwargs):
        args = dict(project_id=self.pid, track_id="t1", expected_revision=self.revision, chain=chain)
        return call(self.ctx, "fx_chain_set", **{**args, **kwargs})

    def test_order_defaults_and_revision_conflict(self):
        kinds = ["reverb", "delay", "chorus", "bitcrusher", "lowpass", "compressor"]
        rack = [{"type": kind} for kind in kinds]
        rack[1]["params"] = {"delay_time": .4}
        saved = self.set_rack(rack)
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(saved["revision"], self.revision + 1)
        self.assertEqual([effect["type"] for effect in saved["chain"]], kinds)
        self.assertEqual(saved["chain"][1]["params"], {"delay_time": .4, "feedback": .35, "wet": .3})
        self.assertEqual(records(self.ctx, self.pid, "tracks")[0]["fx_chain"], saved["chain"])
        conflict = self.set_rack([])
        self.assertEqual(conflict["error"]["code"], "daw.revision_conflict")
        self.assertEqual(conflict["error"]["current_revision"], saved["revision"])

        old_style = call(self.ctx, "project_edit", project_id=self.pid, expected_revision=saved["revision"],
                         request_id="legacy", edits=[put("tracks", {"id": "t1", "name": "Renamed"})])
        self.assertTrue(old_style["ok"], old_style)
        self.assertEqual(records(self.ctx, self.pid, "tracks")[0]["fx_chain"], saved["chain"])
        self.assertTrue(self.set_rack([], expected_revision=old_style["revision"])["ok"])
        self.assertEqual(records(self.ctx, self.pid, "tracks")[0]["fx_chain"], [])

    def test_invalid_rack_leaves_revision_unchanged(self):
        for chain in ([{"type": "delay", "params": {"feedback": .99}}],
                      [{"type": "bitcrusher", "params": {"bits": 2.5}}],
                      [{"type": "reverb", "params": {"wet": True}}],
                      [{"type": "unknown"}], [{"type": "delay"}] * 13):
            with self.subTest(chain=chain):
                self.assertEqual(self.set_rack(chain)["error"]["code"], "daw.bad_field")
        self.assertEqual(self.set_rack([], track_id="missing")["error"]["code"], "daw.dangling_reference")
        self.assertEqual(call(self.ctx, "project_read", project_id=self.pid, section="meta")["revision"], self.revision)
        self.assertEqual(call({**self.ctx, "read_only": True}, "fx_chain_set")["error"]["code"], "daw.read_only")

    def test_project_read_can_page_by_response_bytes(self):
        track_ids = [f"extra-{i:03}" for i in range(90)]
        changes = [put("tracks", {"id": track, "name": "🎵" * 100}) for track in track_ids]
        result = call(self.ctx, "project_edit", project_id=self.pid, expected_revision=self.revision,
                      request_id="dense", edits=changes)
        self.assertTrue(result["ok"], result)
        seen = []
        while len(seen) < 91:
            page = call(self.ctx, "project_read", project_id=self.pid, section="tracks", offset=len(seen))
            self.assertTrue(page["records"])
            self.assertLess(len(json.dumps(page).encode()), 36000)
            seen.extend(json.loads(record)["id"] for record in page["records"])
        self.assertEqual(seen, track_ids + ["t1"])
