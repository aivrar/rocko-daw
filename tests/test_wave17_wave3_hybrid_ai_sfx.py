"""Wave 3 Track 3C. Use tiny real WAVs and SQLite projects, with no ML dependencies."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import backends  # noqa: E402
import db  # noqa: E402
import separation  # noqa: E402
import sfx  # noqa: E402


def pcm24(n=1):
    output = io.BytesIO()
    with wave.open(output, "wb") as w:
        w.setparams((2, 3, 44100, 0, "NONE", ""))
        value = n * 65537
        w.writeframes((value.to_bytes(3, "little") + (-value).to_bytes(3, "little", signed=True)) * 256)
    return output.getvalue()


class Sandbox(unittest.TestCase):
    def setUp(self):
        temp = Path(r"E:\AgentRocko_tmp\temp") if os.name == "nt" else None
        self.app = Path(self.enterContext(tempfile.TemporaryDirectory(dir=temp)))


class Project(Sandbox):
    def setUp(self):
        super().setUp()
        self.models = self.app / "models"
        self.data = self.app / "data"
        self.data.mkdir()
        self.source = self.data / "source.wav"
        self.source.write_bytes(pcm24())
        self.proj = {"id": "p", "bpm": 120}
        self.con = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.con.close)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(db.SCHEMA_SQL)
        self.con.execute("INSERT INTO daw_projects VALUES('p','Test',120,1,0,0)")
        self.enterContext(patch.dict(os.environ, AR_MODEL_ROOT=str(self.models), TORCH_HOME="", HF_HOME="",
                                     ROCKO_STATE_ROOT=str(self.app / "state"), ROCKO_ACE_URL="",
                                     CUDA_VISIBLE_DEVICES="2"))
        for module in (separation, backends):
            self.enterContext(patch.object(module, "_SHARED_STATE", self.app / "shared"))
        self.which = self.enterContext(patch("shutil.which", return_value=None))

    def records(self, section):
        return {k: json.loads(v) for k, v in self.con.execute(
            "SELECT id,record_json FROM daw_records WHERE section=?", (section,))}


class SeparationTests(Project):
    four = ["vocals", "drums", "bass", "other"]
    six = ["vocals", "drums", "bass", "guitar", "piano", "other"]

    def setUp(self):
        super().setUp()
        self.which.side_effect = lambda exe: str(self.app / exe) if exe == "demucs" else None
        self.pack = self.models / "daw/ai-demucs-6s"

    def split(self, mode):
        return separation.separate_audio(self.app, self.con, self.proj,
                                         dict(relative_path="data/source.wav", quality_mode=mode))

    def demucs(self, cmd, **kwargs):
        model = cmd[cmd.index("-n") + 1]
        folder = Path(cmd[cmd.index("-o") + 1]) / model / "source"
        folder.mkdir(parents=True)
        for i, stem in enumerate(self.six if model == "htdemucs_6s" else self.four):
            (folder / (stem + ".wav")).write_bytes(pcm24(i + 1))
        return subprocess.CompletedProcess(cmd, 0)

    def test_detection_and_legacy_auto(self):
        engines = {item["mode"]: item for item in separation.detect_separators(self.app)}
        self.assertEqual(set(engines), set(separation.QUALITY_MODES) - {"auto"})
        for mode, stems in (("studio_htdemucs_6s", self.six), ("studio_htdemucs_ft", self.four),
                            ("studio_htdemucs", self.four)):
            self.assertTrue(engines[mode]["ready"])
            self.assertEqual(engines[mode]["stems"], stems)
        self.assertTrue(engines["instant_dsp"]["ready"])
        self.assertFalse(engines["premium_roformer"]["ready"])
        with patch.object(subprocess, "run", side_effect=self.demucs):
            self.assertEqual(self.split("auto")["separator_used"], "studio_htdemucs")

    def test_pack_cache_and_24_bit_six_track_publication(self):
        checkpoints = self.pack / "hub/checkpoints"
        checkpoints.mkdir(parents=True)
        (checkpoints / "5c90dfd2-34c22ccb.th").touch()
        self.assertEqual(separation._torch_home(self.app, {}), self.pack)
        with patch.object(subprocess, "run", side_effect=self.demucs) as run:
            result = self.split("studio_htdemucs_6s")
        self.assertEqual(Path(run.call_args.kwargs["env"]["TORCH_HOME"]), self.pack)
        self.assertEqual(run.call_args.args[0][1:3], ["-n", "htdemucs_6s"])
        self.assertIn("--int24", run.call_args.args[0])
        tracks, refs, clips = (self.records(k) for k in ("tracks", "audio_refs", "clips"))
        self.assertEqual([s["stem"] for s in result["stems"]], self.six)
        self.assertEqual(len({tr["color"] for tr in tracks.values()}), 6)
        self.assertEqual(tracks["t-stem-guitar"]["color"], "#fb923c")
        self.assertEqual(tracks["t-stem-piano"]["color"], "#c084fc")
        for i, stem in enumerate(result["stems"]):
            ref = refs[stem["audio_ref_id"]]
            self.assertEqual((ref["role"], ref["sample_width"]), (self.six[i], 3))
            self.assertEqual(tracks[stem["track_id"]]["role"], self.six[i])
            self.assertEqual(clips[stem["clip_id"]]["track_id"], stem["track_id"])
            self.assertEqual((self.app / stem["relative_path"]).read_bytes(), pcm24(i + 1))

    def test_pack_flat_safetensors_layout(self):
        folder = self.pack / "HTDemucs-6s"
        folder.mkdir(parents=True)
        (folder / "htdemucs_6s.yaml").write_text("models: ['5c90dfd2']", encoding="ascii")
        (folder / "5c90dfd2.safetensors").write_bytes(b"weights")

        home = separation._packed_hf_home(self.app, "htdemucs_6s", self.app / "work")
        repo = home / "hub/models--adefossez--HTDemucs-6s"
        snapshot = repo / "snapshots" / (repo / "refs/main").read_text(encoding="ascii")
        self.assertEqual((snapshot / "5c90dfd2.safetensors").read_bytes(), b"weights")
        self.assertTrue((snapshot / "htdemucs_6s.yaml").is_file())

    def test_ft_and_old_cli_retry(self):
        def legacy(cmd, **kwargs):
            if "--int24" in cmd:
                return subprocess.CompletedProcess(cmd, 2, stderr="unrecognized arguments: --int24")
            return self.demucs(cmd, **kwargs)

        with patch.object(subprocess, "run", side_effect=legacy) as run:
            result = self.split("studio_htdemucs_ft")
        self.assertEqual(run.call_count, 2)
        self.assertNotIn("--int24", run.call_args.args[0])
        self.assertEqual(run.call_args.args[0][1:3], ["-n", "htdemucs_ft"])
        self.assertEqual([s["stem"] for s in result["stems"]], self.four)
        with (patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stderr="OOM")) as run,
              self.assertRaises(separation.SeparationError)):
            self.split("studio_htdemucs_ft")
        run.assert_called_once()


class BackendTests(Project):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(backends, "_ace_candidate_urls", return_value=["http://127.0.0.1:9"]))
        self.omni = self.enterContext(patch.object(backends, "_detect_local_omni_ace_step", return_value=("", "")))

    def render(self, task="lego", track="guitar"):
        return backends.ace_flash_render(self.con, self.proj, dict(
            task_type=task, prompt="add texture", track_name=track, src_audio_path="data/source.wav"), self.app)

    def test_base_edit_payloads_and_service_only(self):
        with patch.object(backends, "_try_ace_http_render", return_value=(pcm24(), "local")) as post:
            self.assertEqual(self.render()["source"], "local_service")
            self.assertNotIn("checkpoint_path", post.call_args.args[1])
            folder = self.models / "daw/ai-ace-base/acestep-v15-base"
            folder.mkdir(parents=True)
            (folder / "model.safetensors").touch()
            for task, track in (("lego", "guitar"), ("extract", "vocals"), ("complete", "drums,bass")):
                self.render(task, track)
                data = post.call_args.args[1]
                self.assertEqual((data["task_type"], data["track_name"], data["model"]), (task, track, "ace-base"))
                self.assertEqual(Path(data["checkpoint_path"]), folder)
                self.assertEqual(base64.b64decode(data["init_audio_base64"]), pcm24())

    def test_missing_base_only_without_pack_and_service(self):
        with patch.object(backends, "_try_ace_http_render", return_value=(None, "")):
            with self.assertRaises(backends.BackendError) as caught:
                self.render()
            self.assertEqual(caught.exception.code, "ace.base_model_missing")
            self.assertIn('instrument_action(action="install_pack", pack_id="ai-ace-base", accept_license=true)',
                          str(caught.exception))
            folder = self.app / "shared/models/ace_step/models/ace-base"
            folder.mkdir(parents=True)
            (folder / "model.safetensors").touch()
            with self.assertRaises(backends.BackendError) as caught:
                self.render()
            self.assertEqual(caught.exception.code, "runtime_unavailable")
            self.omni.return_value = ("python", "server")

            def worker(cmd, **kwargs):
                compile(Path(cmd[1]).read_text("utf-8"), "runner", "exec")
                data = json.loads(Path(cmd[3]).read_text("utf-8"))
                self.assertEqual((data["model"], Path(data["checkpoint_path"])), ("ace-base", folder))
                Path(cmd[4]).write_bytes(pcm24())
                return subprocess.CompletedProcess(cmd, 0)

            with patch.object(subprocess, "run", side_effect=worker):
                self.assertEqual(self.render()["source"], "core_pack")

    def test_base_cli_requires_edit_support(self):
        folder = self.models / "daw/ai-ace-base"
        folder.mkdir(parents=True)
        (folder / "model.safetensors").touch()

        def cli(cmd, **kwargs):
            if "--help" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "--task-type --src-audio-path --track-name --checkpoint-path")
            self.assertEqual(cmd[cmd.index("--task-type") + 1], "extract")
            self.assertEqual(cmd[cmd.index("--track-name") + 1], "vocals")
            self.assertEqual(cmd[cmd.index("--model") + 1], "ace-base")
            self.assertEqual(Path(cmd[cmd.index("--checkpoint-path") + 1]), folder)
            self.assertEqual(Path(cmd[cmd.index("--src-audio-path") + 1]), self.source)
            Path(cmd[cmd.index("-o") + 1]).write_bytes(pcm24())
            return subprocess.CompletedProcess(cmd, 0)

        with (patch.object(backends, "_try_ace_http_render", return_value=(None, "")),
              patch.object(backends.ace_flash, "detect_runtime", return_value={"binary": str(self.app / "acemusic")})):
            with patch.object(subprocess, "run", side_effect=cli):
                self.assertEqual(self.render("extract", "vocals")["source"], "acemusic_cli")
            with (patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "--model")) as run,
                  self.assertRaises(backends.BackendError) as caught):
                self.render()
            self.assertEqual(caught.exception.code, "runtime_unavailable")
            run.assert_called_once()

    def test_whisper_cli_json_and_missing_runtime(self):
        with patch.object(subprocess, "run") as run:
            self.assertFalse(backends.align_vocals_lyrics(self.app, self.source)["available"])
            run.assert_not_called()
        self.which.return_value = str(self.app / "whisper")

        def cli(cmd, **kwargs):
            env = kwargs["env"]
            self.assertEqual(env["CUDA_VISIBLE_DEVICES"], "2")
            self.assertEqual(cmd[cmd.index("--language") + 1], "es")
            for key in ("TEMP", "TMP", "HF_HOME", "TORCH_HOME", "XDG_CACHE_HOME"):
                self.assertTrue(Path(env[key]).is_relative_to(self.app))
            folder = Path(cmd[cmd.index("--output_dir") + 1])
            data = dict(text="Luna azul", segments=[dict(start=.1, end=.6, text=" Luna azul")])
            (folder / "source.json").write_text(json.dumps(data), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0)

        with patch.object(subprocess, "run", side_effect=cli):
            result = backends.align_vocals_lyrics(self.app, self.source, "[Verse]\nLuna azul, luna", language="es")
        self.assertTrue(result["available"])
        self.assertEqual(result["segments"], [dict(start_s=.1, end_s=.6, text="Luna azul")])
        self.assertAlmostEqual(result["word_coverage"], 2 / 3)
        self.assertFalse(list((self.data / "runtime/.tmp").glob("whisper-*")))

    def test_whisper_python_json_and_timeout(self):
        python = self.data / "runtime/whisper/venv/Scripts/python.exe"
        python.parent.mkdir(parents=True)
        python.touch()
        data = dict(engine="faster-whisper", segments=[dict(start=0, end=1, text="Hello")])
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(data))) as run:
            result = backends.align_vocals_lyrics(self.app, self.source, "hello!")
            cmd = run.call_args.args[0]
            self.assertEqual(Path(cmd[0]), python)
            compile(cmd[cmd.index("-c") + 1], "whisper", "exec")
            self.assertEqual((result["engine"], result["text"], result["word_coverage"]), ("faster-whisper", "Hello", 1))
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("worker", 1)):
            self.assertFalse(backends.align_vocals_lyrics(self.app, self.source)["available"])

    def test_yue_unavailable_license_and_optional_worker(self):
        result = backends.yue_render(self.con, self.proj, {}, self.app)
        self.assertEqual(result["error"]["code"], "yue.runtime_unavailable")
        self.assertIn('instrument_action(action="install_pack", pack_id="ai-yue-vocals", accept_license=true)',
                      result["error"]["message"])
        pack = self.models / "daw/ai-yue-vocals"
        (pack / "venv/Scripts").mkdir(parents=True)
        (pack / "venv/Scripts/python.exe").touch()
        (pack / "yue_worker.py").touch()
        self.assertEqual(backends.yue_render(self.con, self.proj, {}, self.app)["code"], "yue.license_required")

        def worker(cmd, **kwargs):
            self.assertEqual(kwargs["env"]["CUDA_VISIBLE_DEVICES"], "2")
            Path(cmd[cmd.index("--wav") + 1]).write_bytes(pcm24())
            return subprocess.CompletedProcess(cmd, 0)

        args = dict(accept_non_commercial_license=True, lyrics="sing")
        with patch.object(subprocess, "run", side_effect=worker):
            result = backends.yue_render(self.con, self.proj, args, self.app)
        self.assertEqual(result["track_id"], "t-yue-vocals")
        self.assertEqual((self.app / result["relative_path"]).read_bytes(), pcm24())


class FoleyTests(Sandbox):
    def test_studio_pcm_seed_and_stereo(self):
        names = ("riser_cinematic", "impact_boom", "whoosh_sweep", "vinyl_crackle", "rain_ambience",
                 "room_tone", "tape_stop", "sub_drop", "reverse_swell", "crowd_swell", "metallic_scrape", "heart_pulse")
        hashes = set()
        for name in names:
            with self.subTest(preset=name):
                args = dict(preset=name, duration_s=.2, seed=7, sample_rate=48000, intensity=1)
                info = sfx.generate(self.app, "p", args)
                raw = (self.app / info["relative_path"]).read_bytes()
                self.assertEqual(info["bytes"], 44 + 9600 * 6)
                self.assertEqual(len(raw), info["bytes"])
                self.assertEqual((info["channels"], info["sample_width"], info["sample_rate"]), (2, 3, 48000))
                self.assertEqual(info["sha256"], hashlib.sha256(raw).hexdigest())
                hashes.add(info["sha256"])
                self.assertEqual(raw, sfx.synthesize(args)[2])
                self.assertNotEqual(raw, sfx.synthesize(dict(args, seed=8))[2])
                with wave.open(io.BytesIO(raw)) as wav:
                    self.assertEqual(wav.getparams()[:4], (2, 3, 48000, 9600))
                    pcm = wav.readframes(9600)
                samples = [int.from_bytes(pcm[i:i+3], "little", signed=True) for i in range(0, len(pcm), 3)]
                self.assertNotEqual(samples[::2], samples[1::2])
                self.assertTrue(0 < max(map(abs, samples)) < 2**23 - 1)
                self.assertEqual(samples[:2] + samples[-2:], [0] * 4)
        self.assertEqual(len(hashes), 12)

    def test_foley_options(self):
        args = dict(preset="room_tone", duration_s=.2, sample_rate=44100, intensity=.1)
        with wave.open(io.BytesIO(sfx.synthesize(args)[2])) as wav:
            self.assertEqual(wav.getparams()[:4], (2, 3, 44100, 8820))
        for bad in (dict(sample_rate=22050), dict(duration_s=16.1), dict(duration_s=.19),
                    dict(intensity=0), dict(intensity=1.1), dict(seed=True), dict(seed=-1)):
            with self.assertRaises(ValueError):
                sfx.synthesize({**args, **bad})

    def test_arcade_wavs_match_pre_wave3_bytes(self):
        # Full WAV hashes recorded before adding the studio path, with seed 42.
        expected = {
            "pickup": "50b3fe1f0a771d938a88d5a6f3c08f39ecad345eea7149f42160ceb2b227acc0",
            "laser": "3d6637622a679d7bb7f0b4cdcb8831a9b42cdaf16c98b0dd1b08a23262eb3d70",
            "explosion": "70be8017f24c051b0b9b5de1cd44226e62539b180bef2d59a39960c13b5d16a3",
            "powerup": "0792f247d35c27fee55b12c3153147fec39278360c034edb1981f00729798310",
            "hit": "b6e8bf938b0bda3fc37ce86ed836dc799d11dc46b36e6e0053b7dcaa987bdb54",
            "jump": "6565b839f6a412adbd39543006c21508fa74b21bfa7f974811195c58e5b3b7dd",
            "blip": "3a1819aa0338842be32388ef0157d29ebaf6e82e49aa6198f25a657ab522b019",
            "click": "3e002ff3574707428b00859a258589f013d18ed722097e3ac283183674f56ef5",
            "custom": "fdbe9fd42a9af18454be79702c8f17d6d6ef8beec8a07a3613f4972bfbe7b5c6",
        }
        for name, digest in expected.items():
            raw = sfx.synthesize(dict(preset=name, seed=42))[2]
            with wave.open(io.BytesIO(raw)) as wav:
                self.assertEqual(wav.getparams()[:3], (1, 2, 44100))
            self.assertEqual(hashlib.sha256(raw).hexdigest(), digest, name)


if __name__ == "__main__":
    unittest.main()
