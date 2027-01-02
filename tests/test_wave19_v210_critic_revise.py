"""Wave 19 / v2.1.0 Track 5B tests: Critic, Revision Safety, Universal Genre Honesty & GPU Coordination."""
from __future__ import annotations

from array import array
from contextlib import closing
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory, gettempdir
import time
import unittest
from unittest.mock import patch
import wave

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TESTS = ROOT / "tests"
for _p in (str(SRC), str(TESTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import audio_meter  # noqa: E402
import backends  # noqa: E402
import composer  # noqa: E402
import critic  # noqa: E402
import db  # noqa: E402
import fx  # noqa: E402
import main  # noqa: E402
import master  # noqa: E402
import producer  # noqa: E402
import revise  # noqa: E402
import separation  # noqa: E402
import worker  # noqa: E402

SR = 44100
_DUAL_CARDS = [
    dict(index=0, uuid="GPU-3060-aux", name="NVIDIA GeForce RTX 3060", vram_total_mb=12288, vram_free_mb=11000),
    dict(index=1, uuid="GPU-3090-pri", name="NVIDIA GeForce RTX 3090", vram_total_mb=24576, vram_free_mb=20000),
]


def _off_c_temp() -> Path:
    if os.name == "nt":
        root = Path(os.environ.get("TEMP", ""))
        if not root.is_absolute() or backends.is_c_drive_path(root):
            root = Path(r"E:\AgentRocko_tmp\temp")
    else:
        root = Path(gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    backends.assert_off_c_drive(root, "Wave 19 test temp")
    return root


def _write_stereo_wav(path: Path, left: list[float], right: list[float], sr: int = SR) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = array("h")
    for a, b in zip(left, right):
        buf.append(max(-32767, min(32767, int(round(a * 32767.0)))))
        buf.append(max(-32767, min(32767, int(round(b * 32767.0)))))
    with wave.open(str(path), "wb") as wf:
        wf.setparams((2, 2, sr, 0, "NONE", ""))
        wf.writeframes(buf.tobytes())


def _wav_bytes(sr: int = 44100, frames: int = 2048) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setparams((2, 2, sr, 0, "NONE", ""))
        pcm = array("h", [int(round(6000 * math.sin(i / 20.0))) for i in range(frames * 2)])
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _c_major_chord(amp: float, duration_s: float = 1.0, sr: int = 8000) -> tuple[list[float], list[float]]:
    n = int(round(duration_s * sr))
    left = []
    right = []
    for i in range(n):
        t = math.tau * i / sr
        mid = amp * (0.45 * math.sin(110.0 * t) + 0.55 * math.sin(659.255 * t) + 0.20 * math.sin(987.767 * t))
        side = amp * 0.12 * math.sin(1318.51 * t)
        left.append(mid + side)
        right.append(mid - side)
    return left, right


class _ProjectFixture(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory(dir=_off_c_temp())))
        (self.app / "data").mkdir(parents=True, exist_ok=True)
        self.con = self.enterContext(closing(db.connect(str(self.app / "data/project.db"))))
        self.pid = "proj-v210"
        self.con.execute("INSERT INTO daw_projects VALUES (?,?,?,?,0,0)", (self.pid, "v2.1.0 Test", 120, 1))
        self.project = {"id": self.pid, "name": "v2.1.0 Test", "bpm": 120, "revision": 1}

    def put_record(self, section: str, record: dict) -> None:
        self.con.execute(
            "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
            (self.pid, section, record["id"], json.dumps(record, separators=(",", ":"))),
        )


class RevisionSafetyTests(_ProjectFixture):
    def test_full_12_slot_rack_never_deletes_user_inserts(self):
        # 12 distinct non-eq_pro/deesser/ms_imager/limiter_tp user inserts on source track & master.
        user_chain = fx.normalize([
            {"type": "chorus", "params": {"rate": round(0.5 + 0.2 * i, 2), "depth": 0.003, "wet": 0.25}}
            for i in range(fx.MAX_CHAIN)
        ])
        self.put_record(
            "tracks",
            {"id": "t-lead", "name": "Lead", "kind": "audio", "role": "lead", "gain": 0.9, "pan": 0.0, "fx_chain": user_chain},
        )
        self.put_record(
            "tracks",
            {"id": "t-bass", "name": "Bass", "kind": "audio", "role": "bass", "gain": 0.9, "pan": 0.0, "fx_chain": user_chain},
        )
        self.put_record(
            "tracks",
            {"id": master.MASTER_ID, "name": "Master", "kind": "master", "gain": 1.0, "pan": 0.0, "fx_chain": user_chain},
        )

        faults = [
            {"code": c, "severity": "high", "window_s": [0, 4], "detail": "", "suggested_fix": ""}
            for c in (
                "muddy_lowmid_buildup",
                "harsh_resonant_spike",
                "phase_inversion_mono_loss",
                "clipping_true_peak",
                "boundary_click_dc_offset",
                "loudness_out_of_target",
            )
        ]
        eval_fake = {
            "score": 25.0,
            "verdict": "reject",
            "faults": faults,
            "metrics": {"resonance_hz": 4100.0, "integrated_lufs": -32.0, "target_lufs": -14.0},
        }
        fixes = revise.plan_targeted_fixes(self.con, self.pid, eval_fake, "pop", "C", "major", 1, app_dir=self.app)
        loaded = {t["id"]: t for t in main._load(self.con, self.pid)["tracks"]}

        # Every single one of the 12 user inserts on t-lead, t-bass, and t-master MUST remain intact!
        for tid in ("t-lead", "t-bass", master.MASTER_ID):
            self.assertEqual(loaded[tid]["fx_chain"], user_chain, f"User insert modified/deleted on {tid}")
            self.assertIn(f"skipped_full_rack:{tid}", fixes)

    def test_full_12_slot_rack_updates_compatible_insert_in_place(self):
        # 11 user inserts + 1 existing eq_pro/limiter_tp -> updated IN-PLACE with zero user inserts lost!
        eleven_user = [
            {"type": "chorus", "params": {"rate": round(0.5 + 0.1 * i, 2), "depth": 0.003, "wet": 0.2}}
            for i in range(11)
        ]
        master_chain = fx.normalize([
            *eleven_user,
            {"type": "limiter_tp", "params": {"ceiling_dbtp": -0.2, "lookahead_ms": 5.0, "release_ms": 60.0, "oversample": 4}},
        ])
        lead_chain = fx.normalize([
            {"type": "eq_pro", "params": {"bands": [{"type": "peak", "freq": 280.0, "gain": 6.0, "q": 1.0, "mode": "stereo"}]}},
            *eleven_user,
        ])
        self.put_record("tracks", {"id": "t-lead", "name": "Lead", "kind": "audio", "role": "lead", "gain": 0.9, "pan": 0.0, "fx_chain": lead_chain})
        self.put_record("tracks", {"id": master.MASTER_ID, "name": "Master", "kind": "master", "gain": 1.0, "pan": 0.0, "fx_chain": master_chain})

        eval_fake = {
            "score": 40.0,
            "verdict": "reject",
            "faults": [
                {"code": "clipping_true_peak", "severity": "high", "window_s": [0, 4], "detail": "", "suggested_fix": ""},
                {"code": "muddy_lowmid_buildup", "severity": "medium", "window_s": [0, 4], "detail": "", "suggested_fix": ""},
            ],
            "metrics": {},
        }
        revise.plan_targeted_fixes(self.con, self.pid, eval_fake, "pop", "C", "major", 1)
        loaded = {t["id"]: t for t in main._load(self.con, self.pid)["tracks"]}
        # All 11 user chorus inserts remain preserved on both tracks.
        self.assertEqual(sum(1 for s in loaded[master.MASTER_ID]["fx_chain"] if s["type"] == "chorus"), 11)
        self.assertEqual(loaded[master.MASTER_ID]["fx_chain"][-1]["type"], "limiter_tp")
        self.assertEqual(loaded[master.MASTER_ID]["fx_chain"][-1]["params"]["ceiling_dbtp"], -1.0)
        self.assertEqual(sum(1 for s in loaded["t-lead"]["fx_chain"] if s["type"] == "chorus"), 11)
        eq_bands = loaded["t-lead"]["fx_chain"][0]["params"]["bands"]
        self.assertTrue(any(b["type"] == "peak" and b["gain"] < 0 for b in eq_bands))

    def test_clipping_attenuation_never_raises_zero_or_quiet_tracks(self):
        # All tracks are <= 0.75 (zero-gain silent track + very quiet 0.05 track) so fallback selects source_tracks.
        self.put_record("tracks", {"id": "t-silent", "name": "Silent", "kind": "audio", "role": "pad", "gain": 0.0, "pan": 0.0, "fx_chain": []})
        self.put_record("tracks", {"id": "t-quiet", "name": "Quiet", "kind": "audio", "role": "lead", "gain": 0.05, "pan": 0.0, "fx_chain": []})
        self.put_record("tracks", {"id": "t-mid", "name": "Mid", "kind": "audio", "role": "bass", "gain": 0.4, "pan": 0.0, "fx_chain": []})

        eval_fake = {
            "score": 50.0,
            "verdict": "needs_revision",
            "faults": [{"code": "clipping_true_peak", "severity": "high", "window_s": [0, 4], "detail": "", "suggested_fix": ""}],
            "metrics": {},
        }
        revise.plan_targeted_fixes(self.con, self.pid, eval_fake, "pop", "C", "major", 1)
        loaded = {t["id"]: t for t in main._load(self.con, self.pid)["tracks"]}
        self.assertEqual(loaded["t-silent"]["gain"], 0.0, "Zero-gain silent track must NEVER be raised")
        self.assertLess(loaded["t-quiet"]["gain"], 0.05, "Quiet 0.05 track must NEVER be clamped up to 0.15")
        self.assertAlmostEqual(loaded["t-quiet"]["gain"], round(0.05 * (10.0 ** (-2.0 / 20.0)), 4), places=4)
        self.assertLess(loaded["t-mid"]["gain"], 0.4)


class LoudnessAndFullSongTests(_ProjectFixture):
    def test_critic_loudness_gate_blocks_release_ready_on_minus_34_lufs(self):
        # Clean C-major chord scaled down to ~ -34 LUFS.
        left, right = _c_major_chord(amp=0.028, duration_s=1.0, sr=8000)
        wav_path = self.app / "data/quiet_34.wav"
        _write_stereo_wav(wav_path, left, right, sr=8000)

        report = critic.evaluate_audio(
            self.app,
            wav_path,
            root="C",
            scale="major",
            mode="deterministic",
            target_lufs=-14.0,
        )
        self.assertLess(report["metrics"]["integrated_lufs"], -30.0)
        fault_map = {f["code"]: f for f in report["faults"]}
        self.assertIn("loudness_out_of_target", fault_map)
        self.assertEqual(fault_map["loudness_out_of_target"]["severity"], "high")
        self.assertNotEqual(report["verdict"], "release_ready")
        self.assertLess(report["score"], 82.0)
        # Keep the 8 planted-fault classes unchanged for qualification harness compatibility.
        self.assertEqual(len(critic.FAULT_CLASSES), 8)

        # Verify plan_targeted_fixes handles loudness_out_of_target cleanly.
        fixes = revise.plan_targeted_fixes(self.con, self.pid, report, "pop", "C", "major", 1)
        self.assertTrue(any("loudness_stage" in f for f in fixes), fixes)
        m_track = master.find(main._load(self.con, self.pid)["tracks"])
        self.assertIsNotNone(m_track)
        self.assertEqual(m_track["target_lufs"], -14.0)
        self.assertIn("comp_pro", {s["type"] for s in m_track["fx_chain"]})
        self.assertEqual(m_track["fx_chain"][-1]["type"], "limiter_tp")

    def test_auto_produce_jazz_renders_at_commercial_target_lufs(self):
        res = revise.auto_produce(
            self.app,
            self.con,
            self.project,
            dict(
                project_id=self.pid,
                request_id="ap-jazz-lufs",
                expected_revision=1,
                genre="jazz",
                prompt="warm smoky jazz quartet",
                bpm=240,
                bars=4,
                seed=7,
                max_iterations=0,
                critic_mode="deterministic",
                sample_rate=44100,
                bit_depth=16,
            ),
        )
        meter = audio_meter.analyze_wav(self.app, {"wav_path": res["final_render_path"]})
        # Jazz pack target is -16.0 LUFS; must be staged near commercial loudness (NOT -34 LUFS!).
        self.assertGreater(meter["integrated_lufs"], -21.0, meter)
        self.assertLess(meter["integrated_lufs"], -11.0, meter)
        self.assertLessEqual(meter["true_peak_dbtp"], -0.95)

    def test_auto_produce_reference_target_lufs_passed_to_renderer(self):
        # Reference track around -12 LUFS; auto_produce must pass reference integrated_lufs into _render_candidate.
        ref_rel = "data/ref_loud.wav"
        rl, rr = _c_major_chord(amp=0.36, duration_s=0.6, sr=SR)
        _write_stereo_wav(self.app / ref_rel, rl, rr, sr=SR)
        ref_prof = master.analyze_reference_profile(self.app, ref_rel)
        expected_lufs = round(max(-24.0, min(-6.0, float(ref_prof["integrated_lufs"]))), 2)

        seen_targets: list[float | None] = []
        orig_render = revise._render_candidate

        def spy_render(*args, **kwargs):
            seen_targets.append(kwargs.get("target_lufs"))
            return orig_render(*args, **kwargs)

        with patch.object(revise, "_render_candidate", side_effect=spy_render):
            revise.auto_produce(
                self.app,
                self.con,
                self.project,
                dict(
                    project_id=self.pid,
                    request_id="ap-ref-lufs",
                    expected_revision=1,
                    genre="orchestral",
                    bpm=280,
                    bars=4,
                    max_iterations=0,
                    critic_mode="deterministic",
                    reference_wav_path=ref_rel,
                    sample_rate=44100,
                    bit_depth=16,
                ),
            )
        self.assertTrue(seen_targets)
        self.assertAlmostEqual(seen_targets[0], expected_lufs, places=2)

    def test_auto_produce_full_song_final_render_not_truncated(self):
        # 4 bars at 160 BPM = 6.0s; shrink MAX_PREVIEW_SECONDS to 2.0s to verify full-song final render!
        with patch.object(revise, "MAX_PREVIEW_SECONDS", 2.0):
            res_full = revise.auto_produce(
                self.app,
                self.con,
                self.project,
                dict(
                    project_id=self.pid,
                    request_id="ap-full-song",
                    expected_revision=1,
                    genre="jazz",
                    bpm=160,
                    bars=4,
                    seed=3,
                    max_iterations=0,
                    critic_mode="deterministic",
                    sample_rate=44100,
                    bit_depth=16,
                ),
            )
            meter_full = audio_meter.analyze_wav(self.app, {"wav_path": res_full["final_render_path"]})
            self.assertGreater(meter_full["duration_s"], 5.0, "Final render must be full song, not truncated to 2s preview")

            # Explicit preview_only=True keeps the bounded 2.0s preview.
            pid2 = "proj-preview-only"
            self.con.execute("INSERT INTO daw_projects VALUES (?,?,?,?,0,0)", (pid2, "Preview Only", 160, 1))
            res_prev = revise.auto_produce(
                self.app,
                self.con,
                {"id": pid2, "bpm": 160, "revision": 1},
                dict(
                    project_id=pid2,
                    request_id="ap-prev-only",
                    expected_revision=1,
                    genre="jazz",
                    bpm=160,
                    bars=4,
                    seed=3,
                    max_iterations=0,
                    critic_mode="deterministic",
                    sample_rate=44100,
                    bit_depth=16,
                    preview_only=True,
                ),
            )
            meter_prev = audio_meter.analyze_wav(self.app, {"wav_path": res_prev["final_render_path"]})
            self.assertAlmostEqual(meter_prev["duration_s"], 2.0, delta=0.15)


class UniversalGenreHonestyTests(_ProjectFixture):
    def test_unsupported_genres_refused_and_disco_funk_matched(self):
        proj = {"id": self.pid, "revision": 1, "bpm": 120, "tracks": [], "clips": []}

        # "disco funk" MUST match funk_soul cleanly across producer, composer, and revise.
        plan = producer.build_session_plan(self.app, proj, {"prompt": "disco funk groove", "bars": 8})
        self.assertEqual(plan["style"], "funk_soul")
        ap_funk = revise.auto_produce(
            self.app,
            self.con,
            self.project,
            dict(
                project_id=self.pid,
                request_id="ap-disco-funk",
                expected_revision=1,
                prompt="disco funk groove",
                bpm=240,
                bars=4,
                max_iterations=0,
                critic_mode="deterministic",
                sample_rate=44100,
                bit_depth=16,
            ),
        )
        self.assertEqual(ap_funk["genre"], "funk_soul")

        # Unsupported genres MUST be refused cleanly in producer.build_session_plan,
        # composer.commit_composition, AND revise.auto_produce (zero silent techno fallback!).
        unsupported_prompts = (
            "afrobeat groove",
            "reggaeton beat",
            "trance anthem",
            "disco anthem",
            "uk drill beat",
            "k-pop dance hit",
            "kpop idol track",
            "bluegrass banjo",
            "polka dance",
            "flamenco guitar",
            "gospel choir",
            "ska rhythm",
        )
        pid_u = "proj-unsup"
        self.con.execute("INSERT INTO daw_projects VALUES (?,?,?,?,0,0)", (pid_u, "Unsupported", 120, 1))
        proj_u = {"id": pid_u, "name": "Unsupported", "bpm": 120, "revision": 1, "tracks": [], "clips": []}
        for idx, bad_prompt in enumerate(unsupported_prompts):
            with self.subTest(prompt=bad_prompt):
                with self.assertRaises(producer.ProducerError) as perr:
                    producer.build_session_plan(self.app, proj_u, {"prompt": bad_prompt})
                self.assertEqual(perr.exception.code, "producer.unsupported_style")

                with self.assertRaises(composer.ComposerError) as cerr:
                    composer.commit_composition(
                        self.app,
                        self.con,
                        proj_u,
                        {"project_id": pid_u, "expected_revision": 1, "request_id": f"c-u-{idx}", "prompt": bad_prompt},
                    )
                self.assertEqual(cerr.exception.code, "composer.unsupported_style")

                with self.assertRaises(revise.ReviseError) as rerr:
                    revise.auto_produce(
                        self.app,
                        self.con,
                        proj_u,
                        {
                            "project_id": pid_u,
                            "expected_revision": 1,
                            "request_id": f"r-u-{idx}",
                            "prompt": bad_prompt,
                            "critic_mode": "deterministic",
                        },
                    )
                self.assertEqual(rerr.exception.code, "producer.unsupported_style")


class CriticNeuralAndWorkerTests(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory(dir=_off_c_temp())))
        (self.app / "data").mkdir(parents=True, exist_ok=True)
        left, right = _c_major_chord(amp=0.30, duration_s=0.6, sr=8000)
        self.wav = self.app / "data/clean.wav"
        _write_stereo_wav(self.wav, left, right, sr=8000)
        self.enterContext(patch.dict(os.environ, ROCKO_STATE_ROOT=str(self.app / "state"),
                                     AR_MODEL_ROOT=str(self.app / "models"), HF_HOME=str(self.app / "hub"),
                                     ROCKO_CLAP_MODEL=""))

    def test_omni_multi_window_slicing(self):
        self.assertEqual(critic._select_omni_windows(0.0), [])
        self.assertEqual(critic._select_omni_windows(24.0), [(0.0, 24.0)])
        self.assertEqual(critic._select_omni_windows(30.0), [(0.0, 30.0)])
        wins_120 = critic._select_omni_windows(120.0)
        self.assertEqual(len(wins_120), 3)
        self.assertEqual(wins_120[0], (0.0, 25.0))
        self.assertEqual(wins_120[1], (47.5, 72.5))
        self.assertEqual(wins_120[2], (95.0, 120.0))
        wins_45 = critic._select_omni_windows(45.0)
        self.assertEqual(len(wins_45), 3)
        self.assertEqual(wins_45[0], (0.0, 25.0))
        self.assertEqual(wins_45[-1], (20.0, 45.0))

    def test_omni_structured_json_bounded_adjustment_and_warnings(self):
        ears = dict.fromkeys(("clap", "audiobox_aesthetics", "omni_critic"), self.app)
        omni_json = json.dumps({
            "caption": "Punchy groove but vocal lead clashes harshly in chorus.",
            "musicality_1_10": 2.0,
            "confidence": 0.92,
            "defects": [
                {"code": "harsh_sibilance", "detail": "Piercing 6.5 kHz sibilance", "confidence": 0.90, "severity": "high"},
                {"code": "minor_drift", "detail": "Slight pocket lag", "confidence": 0.40, "severity": "low"},
            ],
        })
        with patch.object(worker, "ear_paths", return_value=ears), patch.object(worker, "run_isolated_python") as run:
            run.side_effect = [
                worker.WorkerError("worker.failed", "clap runtime missing"),
                dict(PQ=8.0, PC=7.0, CE=6.0, CU=7.0),
                {"raw_text": f"```json\n{omni_json}\n```", "windows_s": [[0.0, 25.0], [47.5, 72.5], [95.0, 120.0]]},
            ]
            rep = critic.evaluate_audio(self.app, self.wav, root="C", scale="major", prompt="jazz")

        # CLAP error must surface in warnings instead of being swallowed silently!
        self.assertTrue(any("clap:" in w and "clap runtime missing" in w for w in rep["warnings"]), rep["warnings"])
        self.assertEqual(rep["ears_mode"], "full_omni_critic")
        self.assertEqual(rep["neural"]["omni_critic"]["musicality_1_10"], 2.0)
        # Bounded adjustment strictly clamped to [-8, +8].
        self.assertGreaterEqual(rep["metrics"]["omni_adjustment"], -8.0)
        self.assertLessEqual(rep["metrics"]["omni_adjustment"], 8.0)
        self.assertEqual(rep["metrics"]["omni_adjustment"], -8.0)
        # High-confidence defect emitted as structured neural advisory fault; low-confidence defect ignored.
        fault_codes = {f["code"] for f in rep["faults"]}
        self.assertIn("neural_harsh_sibilance", fault_codes)
        self.assertNotIn("neural_minor_drift", fault_codes)

    def test_worker_status_songeval_honesty_and_legacy_pt_weights_only(self):
        packs = [{"pack_id": "ai-critic-aesthetics"}]
        with patch("instrument_packs.list_packs", return_value=packs), patch("worker.discover_gpus", return_value=[]):
            st = worker.worker_status(self.app)
        self.assertFalse(st["ear_details"]["songeval"]["ready"])
        self.assertFalse(st["ear_details"]["songeval"]["supported_in_critic"])
        self.assertTrue(st["ear_details"]["audiobox_aesthetics"]["ready"])
        self.assertTrue(st["ear_details"]["audiobox_aesthetics"]["supported_in_critic"])

        # Legacy Audiobox .pt checkpoint disables TORCH_FORCE_WEIGHTS_ONLY_LOAD; safetensors keeps it enabled.
        pt_dir = self.app / "data/pt_ckpt"
        pt_dir.mkdir(parents=True)
        (pt_dir / "checkpoint.pt").write_bytes(b"pt")
        st_dir = self.app / "data/st_ckpt"
        st_dir.mkdir(parents=True)
        (st_dir / "model.safetensors").write_bytes(b"st")
        self.assertTrue(critic._uses_legacy_pt("audiobox_aesthetics", pt_dir))
        self.assertFalse(critic._uses_legacy_pt("audiobox_aesthetics", st_dir))

        script = 'import json, os; print(json.dumps({"w": os.getenv("TORCH_FORCE_WEIGHTS_ONLY_LOAD")}))'
        with patch("worker.discover_gpus", return_value=[]):
            r_strict = worker.run_isolated_python(self.app, sys.executable, script, {}, weights_only_load=True)
            r_legacy = worker.run_isolated_python(self.app, sys.executable, script, {}, weights_only_load=False)
        self.assertEqual(r_strict["w"], "1")
        self.assertEqual(r_legacy["w"], "0")

    def test_persistent_loopback_worker_daemon_reuse_uuid_auth_and_fallback(self):
        mod_dir = self.app / "worker_mod"
        mod_dir.mkdir(parents=True)
        (mod_dir / "echo_worker.py").write_text(
            "import os\n"
            "COUNTER = 0\n"
            "def infer(value):\n"
            "    global COUNTER\n"
            "    COUNTER += 1\n"
            "    return {'value': value, 'calls': COUNTER, 'pid': os.getpid(), 'gpu': os.getenv('CUDA_VISIBLE_DEVICES', '')}\n",
            encoding="utf-8",
        )
        with patch("worker.discover_gpus", return_value=_DUAL_CARDS):
            try:
                info = worker.ensure_worker_daemon(
                    self.app,
                    sys.executable,
                    role="aux_12g",
                    daemon_name="test-echo",
                    src_dir=mod_dir,
                    allowed_modules=("echo_worker",),
                    idle_timeout_s=15.0,
                )
                self.assertEqual(info["uuid"], "GPU-3060-aux")
                r1 = worker.request_worker_daemon(
                    self.app,
                    sys.executable,
                    {"value": "first"},
                    role="aux_12g",
                    daemon_name="test-echo",
                    module="echo_worker",
                    func="infer",
                    src_dir=mod_dir,
                )
                r2 = worker.request_worker_daemon(
                    self.app,
                    sys.executable,
                    {"value": "second"},
                    role="aux_12g",
                    daemon_name="test-echo",
                    module="echo_worker",
                    func="infer",
                    src_dir=mod_dir,
                )
                # Same daemon PID & in-process counter proves persistent reuse!
                self.assertEqual(r1["pid"], r2["pid"])
                self.assertEqual(r1["calls"], 1)
                self.assertEqual(r2["calls"], 2)
                self.assertEqual(r1["gpu"], "GPU-3060-aux")

                # Unauthorized token is rejected by loopback daemon.
                bad = worker._daemon_exchange("127.0.0.1", info["port"], {"token": "wrong", "action": "ping"}, timeout_s=1.0)
                self.assertFalse(bad["ok"])
                self.assertEqual(bad["code"], "worker.unauthorized")
            finally:
                worker.stop_worker_daemon(self.app, role="aux_12g", daemon_name="test-echo")

            # Disabled daemon falls back cleanly to one-shot run_isolated_python.
            fallback_script = 'import json, sys; d = json.load(sys.stdin); print(json.dumps({"fallback": d["value"]}))'
            with patch.dict(os.environ, {"ROCKO_WORKER_DAEMON": "0"}):
                fb = worker.request_worker_daemon(
                    self.app,
                    sys.executable,
                    {"value": "ok"},
                    role="aux_12g",
                    daemon_name="test-echo",
                    module="echo_worker",
                    func="infer",
                    src_dir=mod_dir,
                    fallback_script=fallback_script,
                )
            self.assertEqual(fb, {"fallback": "ok"})

            # Short idle timeout exits daemon automatically without leaving zombies.
            short_info = worker.ensure_worker_daemon(
                self.app,
                sys.executable,
                role="aux_12g",
                daemon_name="test-idle",
                src_dir=mod_dir,
                allowed_modules=("echo_worker",),
                idle_timeout_s=0.35,
            )
            deadline = time.monotonic() + 3.0
            while worker._alive(short_info["pid"]) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(worker._alive(short_info["pid"]))

    def test_backends_and_separation_gpu_uuid_pinning_and_lease(self):
        # 1. backends._select_cuda_device pins primary_24g UUID (RTX 3090) via worker.assign_gpu_roles().
        env: dict[str, str] = {}
        with patch("worker.discover_gpus", return_value=_DUAL_CARDS):
            backends._select_cuda_device(env, role="primary_24g")
        self.assertEqual(env["CUDA_VISIBLE_DEVICES"], "GPU-3090-pri")
        self.assertEqual(env["CUDA_DEVICE_ORDER"], "PCI_BUS_ID")

        # 2. backends.ace_flash_render local GPU fallback acquires worker.gpu_lease(primary_24g, owner="ace_step")!
        con = self.enterContext(closing(db.connect(str(self.app / "data/gpu.db"))))
        con.execute("INSERT INTO daw_projects VALUES ('g','GPU',120,1,0,0)")
        wav_data = _wav_bytes()
        seen_ace: dict = {}

        def fake_ace_run(cmd, **kwargs):
            seen_ace["env"] = dict(kwargs["env"])
            seen_ace["active_leases"] = worker.worker_status(self.app)["active_leases"]
            Path(cmd[4]).write_bytes(wav_data)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("CUDA_")}
        with (
            patch.dict(os.environ, clean_env, clear=True),
            patch("worker.discover_gpus", return_value=_DUAL_CARDS),
            patch.object(backends, "_ace_candidate_urls", return_value=[]),
            patch.object(backends.ace_flash, "detect_runtime", return_value={}),
            patch.object(backends, "_detect_local_omni_ace_step", return_value=("python", "server")),
            patch.object(backends.subprocess, "run", side_effect=fake_ace_run),
        ):
            backends.ace_flash_render(con, {"id": "g", "bpm": 120}, {"prompt": "jazz piano"}, self.app)
        self.assertEqual(seen_ace["env"]["CUDA_VISIBLE_DEVICES"], "GPU-3090-pri")
        self.assertTrue(
            any(lease["owner"] == "ace_step" and lease["uuid"] == "GPU-3090-pri" for lease in seen_ace["active_leases"]),
            seen_ace["active_leases"],
        )

        # 3. separation.py pins Demucs to aux_12g UUID (RTX 3060) and runs cleanly EVEN WHILE primary_24g is leased!
        seen_demucs: dict = {}

        def fake_demucs(cmd, **kwargs):
            seen_demucs["env"] = dict(kwargs["env"])
            seen_demucs["active_leases"] = worker.worker_status(self.app)["active_leases"]
            out_dir = Path(cmd[cmd.index("-o") + 1]) / "htdemucs" / "clean"
            out_dir.mkdir(parents=True, exist_ok=True)
            for stem in ("vocals", "drums", "bass", "other"):
                (out_dir / f"{stem}.wav").write_bytes(wav_data)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            patch("worker.discover_gpus", return_value=_DUAL_CARDS),
            patch.object(separation, "_find_cli", return_value=str(self.app / "demucs")),
            patch.object(separation.subprocess, "run", side_effect=fake_demucs),
            worker.gpu_lease(self.app, role="primary_24g", owner="ace_step"),
        ):
            res = separation.separate_audio(
                self.app,
                con,
                {"id": "g", "bpm": 120},
                {"relative_path": "data/clean.wav", "quality_mode": "studio_htdemucs", "place_on_tracks": False},
            )
        self.assertEqual(res["separator_used"], "studio_htdemucs")
        self.assertEqual(seen_demucs["env"]["CUDA_VISIBLE_DEVICES"], "GPU-3060-aux")
        self.assertEqual(seen_demucs["env"]["CUDA_DEVICE_ORDER"], "PCI_BUS_ID")
        self.assertEqual({lease["uuid"] for lease in seen_demucs["active_leases"]}, {"GPU-3090-pri", "GPU-3060-aux"})


class ConnectedTakeLanesTests(_ProjectFixture):
    def test_generate_and_rank_takes_creates_muted_alt_take_lane_clips(self):
        proj = main._load(self.con, self.pid, sections=main.SECTIONS)
        res = producer.generate_and_rank_takes(
            self.app,
            self.con,
            proj,
            dict(
                project_id=self.pid,
                request_id="takes-v210",
                expected_revision=1,
                engine="synth_kit",
                num_takes=3,
                preset="techno_kick_4x4",
                prompt="punchy kick",
                bars=2,
                base_seed=101,
                start_tick=960,
            ),
        )
        group_id = res["take_group_id"]
        self.assertEqual(len(res["candidates"]), 3)
        self.assertEqual(len(res["alt_clip_ids"]), 2)

        loaded = main._load(self.con, self.pid, sections=main.SECTIONS)
        group_clips = [c for c in loaded["clips"] if c.get("take_group_id") == group_id]
        self.assertEqual(len(group_clips), 3)
        active_clips = [c for c in group_clips if not c.get("muted")]
        muted_clips = [c for c in group_clips if c.get("muted")]
        self.assertEqual(len(active_clips), 1)
        self.assertEqual(len(muted_clips), 2)
        win = active_clips[0]
        self.assertEqual(win["id"], res["active_clip_id"])
        self.assertEqual(win["start_tick"], 960)
        for alt in muted_clips:
            self.assertEqual(alt["track_id"], win["track_id"])
            self.assertEqual(alt["start_tick"], win["start_tick"])
            self.assertEqual(alt["length_ticks"], win["length_ticks"])
            self.assertTrue(alt["muted"])

        # promote_take by track_id still unambiguously promotes onto the active clip!
        second = res["candidates"][1]
        promoted = producer.promote_take(
            self.con,
            loaded,
            dict(
                project_id=self.pid,
                request_id="promote-by-track",
                expected_revision=loaded["revision"],
                track_id=res["track_id"],
                audio_ref_id=second["audio_ref_id"],
            ),
        )
        self.assertEqual(promoted["active_clip_id"], win["id"])
        self.assertEqual(promoted["audio_ref_id"], second["audio_ref_id"])


if __name__ == "__main__":
    unittest.main()
