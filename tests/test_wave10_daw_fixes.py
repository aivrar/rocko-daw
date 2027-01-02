"""Wave 10 regression tests for diatonic 7ths, shared AR_MODEL_ROOT HF_HOME, and strict CSP (v0.4.4)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import backends  # noqa: E402
from test_backend import call, make_context  # noqa: E402


class Wave10DawFixesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.app = self.tmp / "apps" / "rocko-daw"
        self.app.mkdir(parents=True)
        self.ctx = make_context(self.app)

    def test_diatonic_seventh_voicings_use_scale_degree_plus_6(self):
        # A natural minor: i=Am7, VI=Fmaj7 (not F7!), III=Cmaj7 (not C7!), VII=G7
        res_amin = call(
            self.ctx,
            "chord_progression_generate",
            root="A",
            scale="minor",
            numerals=["i", "VI", "III", "VII"],
            voicing="seventh",
            octave=4,
        )
        self.assertTrue(res_amin["ok"], res_amin)
        self.assertEqual([c["label"] for c in res_amin["chords"]], ["Am7", "Fmaj7", "Cmaj7", "G7"])
        # Check exact seventh intervals (major 7th = 11 semitones above root for Fmaj7 and Cmaj7)
        f_notes = res_amin["chords"][1]["midi_notes"]
        self.assertEqual(f_notes[-1] - f_notes[0], 11)
        c_notes = res_amin["chords"][2]["midi_notes"]
        self.assertEqual(c_notes[-1] - c_notes[0], 11)

        # C Mixolydian: I=C7 (not Cmaj7!), IV=Fmaj7, bVII=Bbmaj7
        res_mixo = call(
            self.ctx,
            "chord_progression_generate",
            root="C",
            scale="mixolydian",
            numerals=["I", "ii", "IV", "bVII"],
            voicing="seventh",
            octave=4,
        )
        self.assertTrue(res_mixo["ok"], res_mixo)
        self.assertEqual([c["label"] for c in res_mixo["chords"]], ["C7", "Dm7", "Fmaj7", "Bbmaj7"])
        c7_notes = res_mixo["chords"][0]["midi_notes"]
        self.assertEqual(c7_notes[-1] - c7_notes[0], 10)
        # Bare VII in C Mixolydian also gets a major 7th (11 semitones above root)
        res_mixo_vii = call(
            self.ctx,
            "chord_progression_generate",
            root="C",
            scale="mixolydian",
            numerals=["I", "VII"],
            voicing="seventh",
            octave=4,
        )
        self.assertEqual(res_mixo_vii["chords"][0]["label"], "C7")
        vii_notes = res_mixo_vii["chords"][1]["midi_notes"]
        self.assertEqual(vii_notes[-1] - vii_notes[0], 11)

        # Major, Dorian, Lydian, Phrygian diatonic 7ths
        res_maj = call(
            self.ctx,
            "chord_progression_generate",
            root="C",
            scale="major",
            numerals=["I", "ii", "iii", "IV", "V", "vi"],
            voicing="seventh",
        )
        self.assertEqual([c["label"] for c in res_maj["chords"]], ["Cmaj7", "Dm7", "Em7", "Fmaj7", "G7", "Am7"])

        res_dor = call(
            self.ctx,
            "chord_progression_generate",
            root="D",
            scale="dorian",
            numerals=["i", "III", "IV", "VII"],
            voicing="seventh",
        )
        self.assertEqual([c["label"] for c in res_dor["chords"]], ["Dm7", "Fmaj7", "G7", "Cmaj7"])

        res_lyd = call(
            self.ctx,
            "chord_progression_generate",
            root="C",
            scale="lydian",
            numerals=["I", "II", "V"],
            voicing="seventh",
        )
        self.assertEqual([c["label"] for c in res_lyd["chords"]], ["Cmaj7", "D7", "Gmaj7"])

        res_phr = call(
            self.ctx,
            "chord_progression_generate",
            root="E",
            scale="phrygian",
            numerals=["i", "II", "III", "VI"],
            voicing="seventh",
        )
        self.assertEqual([c["label"] for c in res_phr["chords"]], ["Em7", "Fmaj7", "G7", "Cmaj7"])

    def test_runtime_tmp_env_prefers_shared_ar_model_root_and_rejects_c_drive(self):
        local_cache = self.app / "data" / "runtime" / "overtone" / "cache"
        shared_models = self.tmp / "shared_models"
        shared_models.mkdir()

        # 1. AR_MODEL_ROOT configured -> HF_HOME derives <AR_MODEL_ROOT>/hub (no duplicate local HF cache)
        with patch.dict(os.environ, {"AR_MODEL_ROOT": str(shared_models), "HF_HOME": ""}, clear=False):
            env, _ = backends.runtime_tmp_env(self.app, extra_cache_dir=local_cache)
        self.assertEqual(Path(env["HF_HOME"]), shared_models / "hub")
        self.assertEqual(Path(env["HUGGINGFACE_HUB_CACHE"]), shared_models / "hub" / "hub")
        self.assertEqual(Path(env["TORCH_HOME"]), shared_models / "torch")

        # 2. Existing off-C: HF_HOME preserved when AR_MODEL_ROOT is unset
        existing_hf = self.tmp / "existing_hf"
        existing_hf.mkdir()
        with patch.dict(os.environ, {"AR_MODEL_ROOT": "", "HF_HOME": str(existing_hf)}, clear=False):
            env2, _ = backends.runtime_tmp_env(self.app, extra_cache_dir=local_cache)
        self.assertEqual(Path(env2["HF_HOME"]), existing_hf)
        self.assertEqual(Path(env2["TORCH_HOME"]), local_cache / "torch")

        # 3. Fallback to app-local cache when neither AR_MODEL_ROOT nor HF_HOME is set
        with patch.dict(os.environ, {"AR_MODEL_ROOT": "", "HF_HOME": ""}, clear=False):
            env3, _ = backends.runtime_tmp_env(self.app, extra_cache_dir=local_cache)
        self.assertEqual(Path(env3["HF_HOME"]), local_cache)
        self.assertEqual(Path(env3["HUGGINGFACE_HUB_CACHE"]), local_cache / "hub")

        # 4. C: drive AR_MODEL_ROOT / HF_HOME is refused and falls back safely to app-local cache
        with patch.dict(os.environ, {"AR_MODEL_ROOT": "C:\\models", "HF_HOME": "/mnt/c/hf"}, clear=False):
            env4, _ = backends.runtime_tmp_env(self.app, extra_cache_dir=local_cache)
        self.assertEqual(Path(env4["HF_HOME"]), local_cache)

    def test_runtime_tmp_env_without_extra_cache(self):
        keys = ("TEMP", "TMP", "TMPDIR", "HF_HOME", "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE",
                "HF_XET_CACHE", "TORCH_HOME", "XDG_CACHE_HOME", "PIP_CACHE_DIR", "TORCH_EXTENSIONS_DIR",
                "TRITON_CACHE_DIR", "CUDA_CACHE_PATH", "NUMBA_CACHE_DIR", "MPLCONFIGDIR")
        with patch.dict(os.environ, dict.fromkeys((*keys, "AR_MODEL_ROOT"), r"C:\cache")):
            env, _ = backends.runtime_tmp_env(self.app)
        for key in keys:
            self.assertFalse(backends.is_c_drive_path(env[key]), key)
            self.assertTrue(Path(env[key]).is_relative_to(self.app / "data"), key)

    def test_strict_csp_meta_and_version_130(self):
        html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn('http-equiv="Content-Security-Policy"', html)
        self.assertIn("default-src 'none'", html)
        self.assertIn("script-src 'self'", html)
        self.assertIn("style-src 'self'", html)
        self.assertNotIn("unsafe-inline", html)
        self.assertNotIn("<style", html.lower())
        self.assertNotRegex(html, r"\bstyle\s*=")
        self.assertNotRegex(html, r"\bon[a-z]+\s*=")
        manifest = json.loads((ROOT / "rocko-app.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "2.0.0")


if __name__ == "__main__":
    unittest.main()
