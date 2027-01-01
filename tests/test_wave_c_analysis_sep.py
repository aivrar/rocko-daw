"""Wave C1 regressions using PCM fixtures, actual SQLite writes and simulated neural CLIs."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import audio_analysis as analysis  # noqa: E402
import db  # noqa: E402
import sample_prep  # noqa: E402
import separation  # noqa: E402


class Sandbox(unittest.TestCase):
    def setUp(self):
        root = Path(r"E:\AgentRocko_tmp\temp") if os.name == "nt" else Path(tempfile.gettempdir())
        self.app = root / f"wave-c1-{uuid.uuid4().hex}"
        self.data = self.app / "data"
        self.data.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.app)
        self.path = self.data / "source.wav"
        self.enterContext(patch.dict(os.environ, ROCKO_STATE_ROOT=str(self.app / "shared"),
                                     AR_MODEL_ROOT="", HF_HOME="", ROCKO_CLAP_MODEL=""))

    def write(self, values, rate=16000, path=None):
        sample_prep.write_wav_stereo_pcm16(path or self.path, values, values, rate)


class AnalysisTests(Sandbox):
    def analyze(self, signal, duration=1.0, **kwargs):
        self.write([signal(i / 16000) for i in range(round(duration * 16000))])
        result = analysis.analyze_audio_file(self.path, app_dir=self.app, **kwargs)
        json.dumps(result, allow_nan=False)
        for key in ("bpm_confidence", "key_confidence", "loop_seam_score"):
            self.assertTrue(0 <= result[key] <= 1)
        return result

    def test_four_on_floor_and_offset(self):
        def kick(t):
            t %= 60 / 128
            return 0.84 * math.exp(-24 * t) * math.sin(math.tau * 54 * t)

        result = self.analyze(kick, 7.5, prompt="kick")
        self.assertAlmostEqual(result["bpm_estimate"], 128, delta=2)
        self.assertGreater(result["bpm_confidence"], 0.6)
        self.assertAlmostEqual(result["suggested_bars"], 4, delta=0.05)
        self.assertLess(result["downbeat_offset_s"], 0.03)
        self.assertEqual(result["predicted_role"], "kick")
        self.assertEqual(result["scoring_mode"], "musical_dsp")
        shifted = self.analyze(lambda t: kick(t - 0.12) if t >= 0.12 else 0, 4, target_bpm=128)
        self.assertAlmostEqual(shifted["downbeat_offset_s"], 0.12, delta=0.03)

    def test_tempo_octaves(self):
        energy = [int(i % 40 == 0) for i in range(800)]
        for bpm in (75, 150):
            self.assertAlmostEqual(analysis._tempo(energy, 100, bpm)[0], bpm)

    def test_keys(self):
        for notes, expected in (((220, 261.626, 329.628), ("A", "minor")),
                                ((261.626, 329.628, 391.995), ("C", "major"))):
            with self.subTest(notes=notes):
                result = self.analyze(lambda t: 0.2 * sum(math.sin(math.tau * f * t) for f in notes))
                self.assertEqual((result["key_root"], result["key_mode"]), expected)
                self.assertGreater(result["key_confidence"], 0.4)
                self.assertFalse(result["clipping_risk"])

    def test_roles_and_seam(self):
        sub = self.analyze(lambda t: 0.6 * math.sin(math.tau * 55 * t))
        self.assertEqual((sub["predicted_role"], sub["brightness"]), ("bass", "dark"))
        self.assertGreater(sub["loop_seam_score"], 0.99)
        pad = self.analyze(lambda t: 0.16 * sum(math.sin(math.tau * f * t) for f in (440, 660, 880, 1320)), 2)
        self.assertEqual(pad["predicted_role"], "pad")
        hats = self.analyze(lambda t: 0.7 * math.sin(math.tau * 6100 * t) * math.exp(-90 * (t % 0.25)))
        self.assertEqual((hats["predicted_role"], hats["brightness"]), ("perc", "bright"))
        discontinuous = self.analyze(lambda t: t - 0.5, 0.25)
        self.assertLess(discontinuous["loop_seam_score"], 0.6)

    def test_slow_attack_shimmer_pad(self):
        left, right, _ = sample_prep._synth_techno_loop(
            "shimmer_pad", bpm=128, bars=2, root="C", scale="minor", seed=1, sr=16000)
        sample_prep.write_wav_stereo_pcm16(self.path, left, right, 16000)
        result = analysis.analyze_audio_file(self.path)
        self.assertEqual(result["predicted_role"], "pad")
        self.assertEqual(result["bpm_confidence"], 0)

    def test_ranking_and_silence(self):
        clean = dict(integrated_lufs=-12, bpm_estimate=128, key_root="A", key_mode="minor",
                     loop_seam_score=0.99, clipping_risk=False)
        silent = self.analyze(lambda t: 0, 0.1)
        self.assertTrue(silent["is_silent"])
        clipped = self.analyze(lambda t: 1.5 * math.sin(math.tau * 440 * t), 0.2)
        self.assertTrue(clipped["clipping_risk"])

        def score(data):
            return analysis.score_candidate(data, 128, "Am")["score"]

        self.assertGreater(score(clean), 95)
        self.assertLess(score(silent), 15)
        self.assertGreater(score(clean) - score({**clean, **clipped, "key_root": "F#"}), 45)
        self.assertGreater(score(clean) - score(dict(clean, bpm_estimate=98)), 20)
        semantic = analysis.score_candidate(clean, 128, "A minor", 0.8)
        self.assertEqual(semantic["scoring_mode"], "clap+musical")
        self.assertEqual(semantic["score"], sum(semantic["breakdown"].values()))

    def test_clap_offline_only(self):
        with patch.object(subprocess, "run") as run:
            self.assertIsNone(analysis.score_with_clap(self.path, "pad", self.app))
            run.assert_not_called()
            model = self.data / "models/clap"
            model.mkdir(parents=True)
            (model / "config.json").touch()
            (model / "model.safetensors").touch()
            run.return_value.stdout = "0.3\n"
            self.assertAlmostEqual(analysis.score_with_clap(self.path, "pad", self.app), 0.65)
            env = run.call_args.kwargs["env"]
            self.assertEqual(env["HF_HUB_OFFLINE"], "1")
            self.assertEqual(env["TRANSFORMERS_OFFLINE"], "1")
            run.side_effect = subprocess.CalledProcessError(1, "clap")
            self.assertIsNone(analysis.score_with_clap(self.path, "pad", self.app))

    def test_high_rate_prefix_caps_all_reads_including_seam(self):
        # Stub only the decoder. Exercise the real WAV header and seeks.
        with wave.open(str(self.path), "wb") as wav:
            wav.setparams((1, 1, 192000, 0, "NONE", ""))
            wav.writeframes(bytes(192000 * 20))
        with patch.object(sample_prep, "_decode_pcm", return_value=([0, 0], [0, 0], 192000)) as decode:
            result = analysis.analyze_audio_file(self.path)
        self.assertEqual(result["duration_s"], 20)
        self.assertEqual(sum(len(c.args[0]) for c in decode.call_args_list), 2_880_000)
        self.assertEqual(decode.call_args.args[1], 2)

    def test_read_only_bypasses_installed_clap_and_limits_scoring_timeout(self):
        with (patch.object(analysis, "_local_clap", return_value=self.data) as checkpoint,
              patch.object(analysis.backends, "runtime_tmp_env", wraps=analysis.backends.runtime_tmp_env) as env,
              patch.object(subprocess, "run") as run):
            result = self.analyze(lambda t: math.sin(440 * t), .1, prompt="bass", read_only=True)
            self.assertEqual(result["scoring_mode"], "musical_dsp")
            checkpoint.assert_not_called()
            env.assert_not_called()
            run.assert_not_called()
            self.assertFalse((self.data / "runtime").exists())
            run.return_value.stdout = "0.1"
            with patch.object(analysis.time, "monotonic", return_value=479):
                analysis.score_with_clap(self.path, "bass", self.app, deadline=480)
            self.assertEqual(run.call_args.kwargs["timeout"], 1)

    def test_long_take_reads_only_prefix_and_tail(self):
        with wave.open(str(self.path), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", ""))
            wav.writeframes(bytes(8000 * 2 * 61) + b"\xff\x7f" * 2)
        with patch.object(sample_prep, "_decode_pcm", wraps=sample_prep._decode_pcm) as decode:
            result = analysis.analyze_audio_file(self.path)
        self.assertEqual([c.args[1] for c in decode.call_args_list], [60 * 8000, 2])
        self.assertEqual(result["loop_seam_score"], 0.0)
        self.assertAlmostEqual(result["duration_s"], 61, places=3)


class SeparationTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.con = db.connect(str(self.data / "app.db"))
        self.addCleanup(self.con.close)
        self.proj = {"id": "p", "bpm": 128}
        self.con.execute("INSERT INTO daw_projects VALUES('p','Test',128,1,0,0)")
        self.write([0.25 * math.sin(i * 0.1) for i in range(1600)])
        self.timing = dict(start_tick=332, length_ticks=400, offset_ticks=127, reverse=True,
                           loop_enabled=True, loop_length_ticks=200, gain_db=-3, fade_in_ticks=4, fade_out_ticks=8)
        for section, record in (
            ("audio_refs", dict(id="src", name="Original", relative_path="data/source.wav")),
            ("clips", dict(id="original", audio_ref_id="src", muted=False, **self.timing)),
        ):
            self.con.execute("INSERT INTO daw_records VALUES('p',?,?,?)", (section, record["id"], json.dumps(record)))
        self.which = self.enterContext(patch.object(shutil, "which", return_value=None))
        self.enterContext(patch.object(separation, "_SHARED_STATE", self.app / "shared"))

    def split(self, mode, **kwargs):
        return separation.separate_audio(self.app, self.con, self.proj,
                                         dict(audio_ref_id="src", quality_mode=mode, **kwargs))

    def records(self, section):
        return {k: json.loads(v) for k, v in self.con.execute(
            "SELECT id,record_json FROM daw_records WHERE section=?", (section,))}

    def test_detect_and_unavailable(self):
        engines = {e["mode"]: e for e in separation.detect_separators(self.app)}
        self.assertTrue(engines["instant_dsp"]["ready"])
        self.assertFalse(engines["studio_htdemucs"]["ready"])
        self.assertFalse(engines["premium_roformer"]["ready"])
        for mode, code in (("mystery", "separation.bad_mode"), ("studio_htdemucs", "separation.engine_unavailable")):
            with self.assertRaises(separation.SeparationError) as caught:
                self.split(mode)
            self.assertEqual(caught.exception.code, code)
        local = self.data / "runtime/venv/Scripts/demucs.exe"
        local.parent.mkdir(parents=True)
        local.touch()
        shared = self.app / "shared/components/runtime/.python-env"
        (shared / "torch/bin").mkdir(parents=True)
        (shared / "selected.json").write_text('{"environment":"torch"}', encoding="utf-8")
        (shared / "torch/bin/audio-separator").touch()
        self.assertTrue(all(e["ready"] for e in separation.detect_separators(self.app)))

    def test_instant_dsp(self):
        result = self.split("instant_dsp", mute_source_clip_id="original")
        self.assertEqual(result["separator_used"], "instant_dsp")
        self.assertEqual([s["stem"] for s in result["stems"]], ["sub_kick", "drums_perc", "harmonic_synth"])
        self.assertTrue(self.records("clips")["original"]["muted"])
        self.assertEqual(self.split("auto", place_on_tracks=False)["separator_used"], "instant_dsp")

    def fake_engine(self, cmd, **kwargs):
        self.assertFalse(self.con.in_transaction)
        for key in ("TEMP", "TMP", "TMPDIR", "TORCH_HOME", "HF_HOME", "XDG_CACHE_HOME"):
            self.assertTrue(Path(kwargs["env"][key]).is_relative_to(self.data / "runtime"))
        if "-o" in cmd:
            folder = Path(cmd[cmd.index("-o") + 1]) / "htdemucs/source"
            labels = ("vocals", "drums", "bass", "other")
        else:
            folder = Path(cmd[cmd.index("--output_dir") + 1])
            labels = ("source_(Vocals)_model", "source_(Instrumental)_model")
        for i, name in enumerate(labels):
            self.write([0.15 * (i + 1)] * 1600, path=folder / f"{name}.wav")
        return subprocess.CompletedProcess(cmd, 0)

    def test_demucs_atomic_registration_and_reuse(self):
        self.which.return_value = str(self.app / "demucs")
        with patch.object(subprocess, "run", side_effect=self.fake_engine):
            with patch.object(db, "bump", side_effect=sqlite3.OperationalError("injected failure")):
                with self.assertRaises(sqlite3.OperationalError):
                    self.split("studio_htdemucs", mute_source_clip_id="original")
            self.assertFalse(self.records("clips")["original"]["muted"])
            self.assertEqual(len(self.records("audio_refs")), 1)
            self.assertFalse(self.records("tracks"))
            self.assertFalse(list((self.data / "samples").glob("*.wav")))
            result = self.split("studio_htdemucs", mute_source_clip_id="original")
            self.assertEqual(result["revision"], 2)
            self.assertEqual(result["separator_used"], "studio_htdemucs")
            self.assertEqual([s["stem"] for s in result["stems"]], ["vocals", "drums", "bass", "other"])
            clips, refs, tracks = (self.records(s) for s in ("clips", "audio_refs", "tracks"))
            self.assertTrue(clips["original"]["muted"])
            for stem in result["stems"]:
                self.assertIn(stem["track_id"], tracks)
                placed = clips[stem["clip_id"]]
                self.assertEqual({k: placed[k] for k in self.timing}, self.timing)
                ref = refs[stem["audio_ref_id"]]
                self.assertEqual(len(ref["peaks"]), 128)
                self.assertEqual(ref["source_audio_ref_id"], "src")
                path = self.app / ref["relative_path"]
                self.assertEqual(path.parent, self.data / "samples")
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), stem["sha256"])
            again = self.split("studio_htdemucs", place_on_tracks=False)
            self.assertTrue(all("clip_id" not in s for s in again["stems"]))
            self.assertEqual(len(list((self.data / "samples").glob("*.wav"))), 4)
            self.assertEqual(len(self.records("clips")), 5)
            existing = self.app / result["stems"][0]["relative_path"]
            existing.write_bytes(b"changed")
            with self.assertRaises(separation.SeparationError) as caught:
                self.split("studio_htdemucs")
            self.assertEqual(caught.exception.code, "separation.hash_mismatch")
            self.assertEqual(existing.read_bytes(), b"changed")

    def test_publication_rechecks_clip_after_engine_or_dsp_work(self):
        original_tx = db.tx
        self.which.return_value = str(self.app / "demucs")

        def swap_then_begin(con):
            con.execute("UPDATE daw_records SET record_json=json_set(record_json,'$.audio_ref_id','other') "
                        "WHERE section='clips'")
            return original_tx(con)

        for mode, prefix in (("instant_dsp", "sample"), ("studio_htdemucs", "separation")):
            self.con.execute("UPDATE daw_records SET record_json=json_set(record_json,'$.audio_ref_id','src') "
                             "WHERE section='clips'")
            with (patch.object(subprocess, "run", side_effect=self.fake_engine),
                  patch.object(db, "tx", side_effect=swap_then_begin),
                  self.assertRaises(separation.SeparationError) as caught):
                self.split(mode, mute_source_clip_id="original")
            self.assertEqual(caught.exception.code, prefix + ".source_mismatch")
            self.assertFalse(self.records("clips")["original"]["muted"])
            with (patch.object(subprocess, "run", side_effect=self.fake_engine),
                  self.assertRaises(separation.SeparationError) as missing):
                self.split(mode, mute_source_clip_id="deleted")
            self.assertEqual(missing.exception.code, prefix + ".source_mismatch")
            self.assertEqual(len(self.records("audio_refs")), 1)
            self.assertEqual(list(self.data.rglob("*.wav")), [self.path])

    def test_auto_deadline_includes_neural_attempts_and_dsp(self):
        self.which.side_effect = lambda exe: str(self.app / exe)
        now = 0
        timeouts = []

        def timeout(cmd, **kwargs):
            nonlocal now
            timeouts.append(kwargs["timeout"])
            now += kwargs["timeout"]
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

        def slow_filter(samples, sr):
            nonlocal now
            now += 50
            return samples

        with (patch.object(separation.time, "monotonic", side_effect=lambda: now),
              patch.object(subprocess, "run", side_effect=timeout),
              patch.object(sample_prep, "_zero_phase_lowpass_145", side_effect=slow_filter),
              self.assertRaises(separation.SeparationError) as caught):
            self.split("auto", mute_source_clip_id="original")
        self.assertEqual(caught.exception.code, "separation.timeout")
        self.assertEqual(len(timeouts), 2)
        self.assertLessEqual(sum(timeouts), 240)
        self.assertFalse(self.records("clips")["original"]["muted"])
        self.assertEqual(list(self.data.rglob("*.wav")), [self.path])

    def test_output_directories_reject_junction_or_symlink_escape(self):
        outside = self.app / "outside"
        outside.mkdir()
        link = self.data / "outputs"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(outside, target_is_directory=True)
            self.addCleanup(link.unlink)
        for render in (sample_prep.prepare_sample, sample_prep.split_audio_to_stems):
            with self.assertRaises(sample_prep.SamplePrepError) as caught:
                render(self.con, self.proj, {"audio_ref_id": "src"}, self.app)
            self.assertEqual(caught.exception.code, "sample.symlink_forbidden")
            self.assertFalse(list(outside.iterdir()))

    def test_output_checks_cover_staging_and_final_files(self):
        for render in (sample_prep.prepare_sample, sample_prep.split_audio_to_stems):
            for staged in (True, False):
                def linked(path):
                    return path.suffix == ".wav" and "outputs" in path.parts and path.name.startswith(".stage") == staged

                with (patch.object(sample_prep, "_is_symlink_or_junction", side_effect=linked),
                      self.assertRaises(sample_prep.SamplePrepError) as caught):
                    render(self.con, self.proj, {"audio_ref_id": "src"}, self.app)
                self.assertEqual(caught.exception.code, "sample.symlink_forbidden")
                self.assertEqual(list(self.data.rglob("*.wav")), [self.path])
                self.assertEqual(len(self.records("audio_refs")), 1)

    def test_partial_output_only_falls_back_in_auto(self):
        self.which.side_effect = lambda exe: str(self.app / exe)

        def incomplete(cmd, **kwargs):
            if "--output_dir" in cmd:
                folder = Path(cmd[cmd.index("--output_dir") + 1])
                self.write([0.1] * 1600, path=folder / "vocals.wav")
                return subprocess.CompletedProcess(cmd, 0)
            return self.fake_engine(cmd, **kwargs)

        with patch.object(subprocess, "run", side_effect=incomplete):
            with self.assertRaises(separation.SeparationError) as caught:
                self.split("premium_roformer", mute_source_clip_id="original")
            self.assertEqual(caught.exception.code, "separation.engine_failed")
            self.assertFalse(self.records("clips")["original"]["muted"])
            self.assertEqual(len(self.records("audio_refs")), 1)
            result = self.split("auto", start_tick=0, mute_source_clip_id="original")
        self.assertEqual(result["separator_used"], "studio_htdemucs")
        self.assertEqual(result["revision"], 2)
        self.assertEqual(len(self.records("audio_refs")), 5)
        clips = self.records("clips")
        for stem in result["stems"]:
            self.assertEqual(clips[stem["clip_id"]]["start_tick"], 0)

    def test_auto_prefers_htdemucs_and_recovers_from_failed_cli(self):
        self.which.side_effect = lambda exe: str(self.app / exe)
        with patch.object(subprocess, "run", side_effect=self.fake_engine):
            result = self.split("auto")
        self.assertEqual(result["separator_used"], "studio_htdemucs")
        self.assertEqual([s["stem"] for s in result["stems"]], ["vocals", "drums", "bass", "other"])
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stderr="failed")):
            with self.assertRaises(separation.SeparationError):
                self.split("premium_roformer")
            self.assertEqual(self.split("auto")["separator_used"], "instant_dsp")
        self.assertFalse(list((self.data / "runtime/.tmp").glob("split-*")))
