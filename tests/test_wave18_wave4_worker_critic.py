"""Wave 4A. Actual PCM, SQLite and isolated child processes, no model downloads."""
import json
import math
import os
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import backends  # noqa: E402
import critic  # noqa: E402
import db  # noqa: E402
import sample_prep  # noqa: E402
import worker  # noqa: E402


_CARDS = [
    dict(index=0, uuid="GPU-small", name="RTX 3060", vram_total_mb=12288, vram_free_mb=11000),
    dict(index=1, uuid="GPU-big", name="RTX 3090", vram_total_mb=24576, vram_free_mb=5000),
]


class PortableApp(unittest.TestCase):
    def setUp(self):
        temp = Path(r"E:\AgentRocko_tmp\temp") if os.name == "nt" else None
        self.app = Path(self.enterContext(tempfile.TemporaryDirectory(dir=temp)))
        self.data = self.app / "data"
        self.data.mkdir()
        self.enterContext(patch.dict(os.environ, ROCKO_STATE_ROOT=str(self.app / "state"),
                                     AR_MODEL_ROOT=str(self.app / "models"), HF_HOME=str(self.app / "hub"),
                                     ROCKO_CLAP_MODEL="", CUDA_VISIBLE_DEVICES="7"))


class WorkerTests(PortableApp):
    def test_gpu_csv_and_fallbacks(self):
        csv = ("0, GPU-small, RTX 3060, 12288, 11000\n"
               "unavailable\n1, GPU-big, RTX 3090, 24576, 5000\n3, GPU-n, X, N/A, 42\n")
        with patch("worker.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, csv)
            self.assertEqual(worker.discover_gpus(), _CARDS[::-1])
            self.assertEqual(run.call_args.args[0],
                             ["nvidia-smi", "--query-gpu=index,uuid,name,memory.total,memory.free",
                              "--format=csv,noheader,nounits"])
            run.return_value.stdout = csv.splitlines()[0]
            single = worker.assign_gpu_roles()
            self.assertEqual(single["gpu_count"], 1)
            self.assertEqual(set(single["roles"].values()), {"GPU-small"})
            run.return_value.returncode = 1
            self.assertEqual(worker.discover_gpus(), [])
            for failure in (FileNotFoundError(), subprocess.TimeoutExpired("nvidia-smi", 5)):
                run.side_effect = failure
                info = worker.assign_gpu_roles()
                self.assertEqual(info["gpus"], [])
                self.assertEqual(set(info["roles"].values()), {None})

    def test_assignment_ignores_index_and_free_vram(self):
        info = worker.assign_gpu_roles(_CARDS)
        self.assertEqual(info["roles"], {"primary_24g": "GPU-big", "aux_12g": "GPU-small"})
        self.assertEqual(info["cuda_env"]["primary_24g"],
                         {"CUDA_VISIBLE_DEVICES": "GPU-big", "CUDA_DEVICE_ORDER": "PCI_BUS_ID"})
        self.assertEqual(info["cuda_env"]["aux_12g"]["CUDA_VISIBLE_DEVICES"], "GPU-small")
        tied = [dict(card, vram_total_mb=24000) for card in _CARDS]
        self.assertEqual(worker.assign_gpu_roles(tied)["roles"],
                         worker.assign_gpu_roles([dict(c, index=1 - c["index"]) for c in tied[::-1]])["roles"])

    @patch("worker.discover_gpus", return_value=_CARDS[:1])
    def test_alias_contention_status_cleanup_and_stale_pid(self, discover):
        status = worker.worker_status(self.app)
        root = Path(status["storage_root"])
        self.assertFalse(root.exists())
        self.assertEqual(status["active_leases"], [])
        self.assertEqual(set(status["installed_ears"]), {"audiobox_aesthetics", "songeval", "omni_critic", "clap"})
        self.assertFalse(backends.is_c_drive_path(root))
        with worker.gpu_lease(self.app, owner="ace_step"):
            path, = (root / "leases").glob("*.lock")
            active, = worker.worker_status(self.app)["active_leases"]
            self.assertEqual(active["pid"], os.getpid())
            self.assertEqual(active["owner"], "ace_step")
            for role in ("primary_24g", "aux_12g"):
                with self.assertRaises(worker.WorkerError) as caught:
                    with worker.gpu_lease(self.app, role=role, timeout_s=0.01):
                        self.fail("Contender entered an active lease")
                self.assertEqual(caught.exception.code, "worker.lease_timeout")
        self.assertFalse(path.exists())
        path.write_text('{"pid": 2147483647}', "utf-8")
        self.assertEqual(worker.worker_status(self.app)["active_leases"], [])
        self.assertTrue(path.is_file(), "status must not reap locks")
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with worker.gpu_lease(self.app, timeout_s=0):
                self.assertEqual(json.loads(path.read_text())["pid"], os.getpid())
                raise RuntimeError("rollback")
        self.assertFalse(path.exists())
        with self.assertRaises(worker.WorkerError):
            with worker.gpu_lease(self.app, role="../wrong"):
                self.fail("Invalid role allowed")

    @patch("worker.discover_gpus", return_value=_CARDS)
    def test_two_cards_and_isolated_json_child(self, discover):
        script = """
import json, sys, os
print(json.dumps(dict(answer=json.load(sys.stdin)["question"], uuid=os.getenv("CUDA_VISIBLE_DEVICES"),
                      tmp=os.getenv("TEMP"), cache=os.getenv("HF_HOME"), home=os.getenv("HOME"))))
"""
        with worker.gpu_lease(self.app, owner="ace_step"):
            reply = worker.run_isolated_python(self.app, sys.executable, script, {"question": "sí"},
                                                exclusive_lease=True)
            self.assertEqual((reply["answer"], reply["uuid"]), ("sí", "GPU-small"))
            for key in ("tmp", "cache", "home"):
                self.assertTrue(Path(reply[key]).is_relative_to(self.data / "runtime"))
        self.assertEqual(os.environ["CUDA_VISIBLE_DEVICES"], "7")
        for invalid in ("print('[]')", "raise SystemExit(2)"):
            with self.assertRaises(worker.WorkerError):
                worker.run_isolated_python(self.app, sys.executable, invalid, {}, exclusive_lease=True)
            self.assertEqual(worker.worker_status(self.app)["active_leases"], [])

    def test_installed_ears_from_verified_packs_and_local_model(self):
        clap = self.data / "models/clap"
        clap.mkdir(parents=True)
        (clap / "model.pt").touch()
        packs = [{"pack_id": "ai-critic-aesthetics"}, {"pack_id": "ai-critic-omni"}]
        with patch("instrument_packs.list_packs", return_value=packs), patch("worker.discover_gpus", return_value=[]):
            status = worker.worker_status(self.app)
            self.assertTrue(all(status["installed_ears"].values()))
            self.assertFalse((self.data / "runtime").exists())


def tone(freq, gain=0.15, *, rate=8000, seconds=0.5):
    return [gain * math.sin(math.tau * freq * i / rate) for i in range(round(seconds * rate))]


def mix(*parts):
    return list(map(sum, zip(*parts)))


class CriticTests(PortableApp):
    def setUp(self):
        super().setUp()
        self.base = mix(tone(110, 0.13), tone(659.255), tone(987.767, 0.05))
        self.clean = self.write("clean", self.base, mix(self.base, tone(1318.51, 0.04)))

    def write(self, name, left, right=None, rate=8000):
        path = self.data / f"{name}.wav"
        raw = sample_prep._stereo_pcm16(left, left if right is None else right, len(left))
        with wave.open(str(path), "wb") as wav:
            wav.setparams((2, 2, rate, 0, "NONE", ""))
            wav.writeframes(raw)
        return path

    def evaluate(self, path, **kwargs):
        return critic.evaluate_audio(self.app, path, mode="deterministic", root="C", scale="major", **kwargs)

    def test_clean_and_exact_schema(self):
        report = self.evaluate(self.clean, genre="jazz")
        self.assertEqual(report["faults"], [])
        self.assertEqual(report["verdict"], "release_ready")
        self.assertGreaterEqual(report["score"], 82)
        self.assertEqual(report["neural"], {})
        self.assertEqual(set(report["axes"]),
                         {"technical", "tonal_balance", "tuning_harmony", "stereo_mono", "dynamics_form"})
        metrics = report["metrics"]
        self.assertGreater(metrics["in_key_ratio"], 0.95)
        self.assertEqual(metrics["target_lufs"], -16.0)
        self.assertEqual(set(metrics["bands"]), {"sub", "bass", "low_mid", "mid", "presence", "air"})
        self.assertAlmostEqual(sum(metrics["bands"].values()), 1, places=5)
        json.dumps(report, allow_nan=False)

    def test_eight_independent_plants(self):
        negative = [-x for x in self.base]
        attack = tone(523.251, rate=4000)
        gap = attack + [0.0] * 6000 + attack
        repeat = attack * 24
        click = [0.0] * 60 + [0.83] + [0.0] * 50 + self.base
        cases = {
            "clipping_true_peak": self.write("hot", [6 * x for x in self.base]),
            "out_of_key_clash": self.write("flat", mix(self.base, tone(622.254, 0.32))),
            "phase_inversion_mono_loss": self.write("inverted", self.base, negative),
            "muddy_lowmid_buildup": self.write("mud", mix(self.base, tone(261.626, 0.33))),
            "harsh_resonant_spike": self.write("spike", mix(self.base, tone(3500, 0.19))),
            "dead_silence_dropout": self.write("gap", gap, rate=4000),
            "monotonous_static_loop": self.write("loop", repeat, rate=4000),
            "boundary_click_dc_offset": self.write("click", click),
        }
        self.assertEqual(set(cases), set(critic.FAULT_CLASSES))
        for code, path in cases.items():
            with self.subTest(code=code):
                report = self.evaluate(path)
                fault = {f["code"]: f for f in report["faults"]}[code]
                self.assertIn(fault["severity"], ("high", "medium", "low"))
                self.assertTrue(fault["suggested_fix"] and fault["detail"])
                self.assertEqual(len(fault["window_s"]), 2)
                self.assertLess(fault["window_s"][0], fault["window_s"][1])
                self.assertLess(report["score"], 100)
                if code == "boundary_click_dc_offset":
                    self.assertEqual(report["metrics"]["click_events"], 1)

    def test_internal_only_and_seam_lookaround(self):
        edges = [0.0] * 6800
        lead = tone(659, rate=4000)
        trimmed = self.evaluate(self.write("edges", edges + lead + edges, rate=4000))
        self.assertFalse(trimmed["metrics"]["silence_dropouts"])
        wave_data = lead * 7 + [0.0] * 6100 + lead
        gapped = self.evaluate(self.write("cross", wave_data, rate=4000))
        self.assertEqual(gapped["metrics"]["silence_dropouts"], 1)
        seam = lead * 7 + [0.0] * 2000 + [0.8] + [0.0] * 50 + lead
        self.assertEqual(self.evaluate(self.write("seam", seam, rate=4000))["metrics"]["click_events"], 1)
        dc = self.evaluate(self.write("dc", [x - 0.06 for x in self.base]))
        self.assertLess(dc["metrics"]["dc_offset"], -0.025)
        self.assertIn("boundary_click_dc_offset", [f["code"] for f in dc["faults"]])

    def test_low_end_cancellation_and_no_key_for_noise_or_silence(self):
        mid = tone(659.255, 0.26)
        path = self.write("bass", mix(mid, tone(90, 0.10)), mix(mid, tone(90, -0.10)))
        result = self.evaluate(path)
        self.assertGreater(result["metrics"]["stereo_correlation"], 0.6)
        self.assertLess(result["metrics"]["low_end_correlation"], -0.9)
        self.assertIn("phase_inversion_mono_loss", [f["code"] for f in result["faults"]])
        rng = random.Random(12)
        noise = self.write("noise", [rng.uniform(-0.1, 0.1) for _ in range(4000)])
        self.assertIsNone(self.evaluate(noise)["metrics"]["in_key_ratio"])
        silent = self.evaluate(self.write("mute", [0.0] * 2000))
        self.assertIsNone(silent["metrics"]["in_key_ratio"])
        self.assertEqual(silent["verdict"], "reject")
        self.assertEqual(silent["metrics"]["silence_dropouts"], 0)

    def test_gain_neutral_ab_and_clipping(self):
        clean = self.evaluate(self.clean, target_lufs=-10)
        quiet = self.evaluate(self.write("quiet", [x / 3 for x in self.base]), target_lufs=-10)
        loud = self.evaluate(self.write("louder", [6 * x for x in self.base]), target_lufs=-10)
        self.assertLess(quiet["score"], clean["score"])
        self.assertEqual(critic.compare_ab(quiet, clean)["winner"], "tie")
        downgrade = critic.compare_ab(clean, loud)
        self.assertFalse(downgrade["keep_b"])
        self.assertIn("clipping_true_peak", downgrade["new_faults"])
        upgrade = critic.compare_ab(loud, clean)
        self.assertEqual(upgrade["winner"], "B")
        self.assertTrue(upgrade["keep_b"])
        self.assertIn("clipping_true_peak", upgrade["resolved_faults"])
        self.assertGreater(upgrade["delta_score"], 0)

    def test_no_numpy_matches_accelerated_path(self):
        path = self.write("third", mix(self.base, tone(739.989, 0.23)), mix(self.base, tone(739.989, 0.21)))
        expected = self.evaluate(path)
        with patch.object(critic, "_np", None), patch.object(sample_prep, "_np", None):
            self.assertEqual(self.evaluate(path), expected)

    def test_unsafe_or_broken_paths(self):
        (self.data / "broken.wav").write_bytes(b"bad" * 180)
        for path in (r"C:\mix.wav", "/mnt/c/mix.wav", "../data/clean.wav", "data/broken.wav", "missing.wav"):
            with self.subTest(path=path), self.assertRaises(critic.CriticError):
                self.evaluate(path)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FLAC decoding requires FFmpeg")
    def test_flac_and_read_only_skip_neural(self):
        flac = self.clean.with_suffix(".flac")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(self.clean), str(flac)],
                       env=backends.runtime_tmp_env(self.app, create_dirs=False)[0], check=True)
        with patch.object(worker, "ear_paths", side_effect=AssertionError):
            report = critic.evaluate_audio(self.app, flac, read_only=True)
        self.assertEqual(report["ears_mode"], "deterministic")
        self.assertEqual(report["metrics"]["integrated_lufs"], self.evaluate(self.clean)["metrics"]["integrated_lufs"])
        self.assertFalse((self.data / "runtime").exists())

    def test_neural_dispatch_and_fallback(self):
        ears = dict.fromkeys(("clap", "audiobox_aesthetics", "omni_critic"), self.app)
        with patch.object(worker, "ear_paths", return_value=ears), patch.object(worker, "run_isolated_python") as run:
            run.side_effect = [{"similarity": 0.5}, dict(PQ=8, PC=6, CE=4, CU=9), {"caption": "Clear mix"}]
            result = critic.evaluate_audio(self.app, self.clean, prompt="jazz")
            self.assertEqual(result["ears_mode"], "full_omni_critic")
            self.assertEqual(result["neural"]["audiobox_aesthetics"]["PQ"], 8)
            self.assertEqual(result["neural"]["clap"], 0.75)
            self.assertEqual([call.kwargs["role"] for call in run.call_args_list],
                             ["aux_12g", "aux_12g", "primary_24g"])
            self.assertTrue(run.call_args.kwargs["exclusive_lease"])
            run.side_effect = worker.WorkerError("worker.failed", "unavailable")
            self.assertEqual(critic.evaluate_audio(self.app, self.clean, prompt="jazz")["ears_mode"], "deterministic")

    @patch("worker.discover_gpus", return_value=[])
    def test_status_evaluate_compare_and_project_scope(self, discover):
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        con.executescript(db.SCHEMA_SQL)
        producer = dict(genre="pop", musical_brief=dict(root="C", scale="major"))
        con.executemany("INSERT INTO daw_records VALUES (?,?,?,?)", [
            ("p", "meta", "producer", json.dumps(producer)),
            ("p", "audio_refs", "a", json.dumps(dict(relative_path="data/clean.wav"))),
        ])

        def action(name, **args):
            return critic.critic_action(self.app, con, None, dict(action=name, mode="deterministic", **args))

        self.assertEqual(action("status")["fault_classes"], list(critic.FAULT_CLASSES))
        report = action("evaluate", project_id="p", audio_ref_id="a")
        self.assertEqual(report["metrics"]["target_lufs"], -10.5)
        self.assertGreater(report["metrics"]["in_key_ratio"], 0.95)
        with self.assertRaises(critic.CriticError):
            action("evaluate", project_id="other", audio_ref_id="a")
        bad = self.write("bad", [x * 6 for x in self.base])
        self.assertEqual(action("compare_ab", relative_path_a="data/clean.wav", wav_path_b=bad)["winner"], "A")

    def test_qualification_scorecard(self):
        with patch.object(critic, "run_qualification_harness", wraps=critic.run_qualification_harness) as harness:
            result = critic.critic_action(self.app, None, None, {"action": "qualify"})
            harness.assert_called_once_with(self.app, pairs_per_fault=3)
        self.assertTrue(result["qualified"], result)
        self.assertGreaterEqual(result["overall_recall"], 0.85)
        self.assertLess(result["false_alarm_rate"], 0.10)
        self.assertEqual((result["faulted_count"], result["clean_count"]), (24, 8))
        for code in critic.FAULT_CLASSES:
            self.assertGreaterEqual(result["per_class"][code]["recall"], 0.8)
        self.assertFalse(list(self.data.rglob("qualify-*")))
        for invalid in (0, True, 201, 1.5):
            with self.assertRaises(critic.CriticError):
                critic.run_qualification_harness(self.app, pairs_per_fault=invalid)


if __name__ == "__main__":
    unittest.main()
