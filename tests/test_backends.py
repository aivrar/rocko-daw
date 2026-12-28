"""Tests for v0.4.0 1-click backend install/remove/status, Overtone 48 kHz mastering, and ACE-Step 1.5 live render."""
from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import socket
import stat
import struct
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import backends  # noqa: E402
import main  # noqa: E402
import midi_render  # noqa: E402
from test_backend import call, make_context, mk, records  # noqa: E402


def _make_wav_bytes(sample_rate: int = 44100, channels: int = 2, frames: int = 2205) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        pcm = struct.pack("<" + "h" * (frames * channels), *([1200, -1200] * ((frames * channels) // 2)))
        wf.writeframes(pcm)
    return buf.getvalue()


def _make_sf2_bytes(payload_size: int = 2048) -> bytes:
    body = b"sfbk" + b"LIST" + struct.pack("<I", payload_size) + (b"\x00" * payload_size)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class BackendsV04Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.app = self.tmp / "apps" / "rocko-daw"
        self.app.mkdir(parents=True)
        self.ctx = make_context(self.app)
        self.pid, self.rev = mk(self.ctx)
        self.closed_port = _unused_loopback_port()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "ROCKO_STATE_ROOT": str(self.tmp),
                    "ROCKO_ACE_URL": f"http://127.0.0.1:{self.closed_port}",
                    "ROCKO_OMNI_URL": "",
                    "ROCKO_DAW_SOUNDFONT": "",
                },
                clear=False,
            )
        )

    def test_backend_status_reports_all_three_and_supports_read_only(self):
        ro_ctx = {**self.ctx, "read_only": True}
        res = call(ro_ctx, "backend_status")
        self.assertTrue(res["ok"], res)
        names = [b["backend"] for b in res["backends"]]
        self.assertEqual(names, ["fluidsynth", "overtone", "ace_step"])
        for item in res["backends"]:
            self.assertIn("license", item)
            self.assertIn("installed", item)
            self.assertIn("ready", item)

        one = call(ro_ctx, "backend_status", backend="overtone")
        self.assertTrue(one["ok"], one)
        self.assertEqual([b["backend"] for b in one["backends"]], ["overtone"])

    def test_license_gate_and_read_only_guards(self):
        for bad_val in (None, False, "true", 1):
            kwargs = {"backend": "fluidsynth"}
            if bad_val is not None:
                kwargs["accept_license"] = bad_val
            res = call(self.ctx, "backend_install", **kwargs)
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"]["code"], "backend.license_required")

        ro_ctx = {**self.ctx, "read_only": True}
        for tool, args in (
            ("backend_install", {"backend": "fluidsynth", "accept_license": True}),
            ("backend_remove", {"backend": "fluidsynth"}),
            ("overtone_enhance", {"project_id": self.pid, "input_wav_path": "data/renders/x.wav"}),
            ("ace_flash_render", {"project_id": self.pid, "prompt": "synth groove"}),
        ):
            r = call(ro_ctx, tool, **args)
            self.assertFalse(r["ok"])
            self.assertEqual(r["error"]["code"], "daw.read_only")

    def test_fluidsynth_install_validates_sf2_and_auto_discovers_for_midi_render(self):
        # 1. Corrupt / non-RIFF download must fail and leave no SoundFont behind.
        def fake_bad_download(url, dest, *, max_bytes, timeout_seconds):
            dest.write_bytes(b"<html>404 Not Found</html>" * 100)

        with patch.object(backends, "_download_file", side_effect=fake_bad_download):
            bad = call(self.ctx, "backend_install", backend="fluidsynth", accept_license=True)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"]["code"], "fluidsynth.invalid_soundfont")
        self.assertFalse((self.app / "data" / "runtime" / "soundfonts" / "GeneralUser-GS.sf2").exists())

        # 2. Valid RIFF+sfbk SoundFont installs cleanly under data/runtime/soundfonts/
        sf2_bytes = _make_sf2_bytes()

        def fake_good_download(url, dest, *, max_bytes, timeout_seconds):
            self.assertTrue(url.startswith("https://"))
            self.assertFalse(backends.is_c_drive_path(dest))
            dest.write_bytes(sf2_bytes)

        with (
            patch.object(backends, "_download_file", side_effect=fake_good_download),
            patch.object(backends.shutil, "which", lambda name: "/usr/bin/fluidsynth" if name == "fluidsynth" else None),
        ):
            inst = call(self.ctx, "backend_install", backend="fluidsynth", accept_license=True)
        self.assertTrue(inst["ok"], inst)
        self.assertTrue(inst["installed"])
        self.assertTrue(inst["ready"])
        self.assertTrue(inst["managed"])
        sf_path = self.app / "data" / "runtime" / "soundfonts" / "GeneralUser-GS.sf2"
        self.assertTrue(sf_path.is_file())
        self.assertTrue((self.app / "data" / "runtime" / "soundfonts" / "install.json").is_file())

        # 3. midi_render._find_soundfont() immediately discovers data/runtime/soundfonts/*.sf2
        discovered = midi_render._find_soundfont(self.app)
        self.assertEqual(discovered, sf_path)

        # 4. midi_render(engine="fluidsynth") invokes FluidSynth with that discovered .sf2
        seen_cmd = []

        def fake_fs_run(cmd, **kwargs):
            seen_cmd.extend(cmd)
            out_wav = Path(cmd[cmd.index("-F") + 1])
            out_wav.write_bytes(_make_wav_bytes(44100, 2, 1102))

            class P:
                returncode = 0
                stdout = ""
                stderr = ""

            return P()

        with (
            patch.object(midi_render.shutil, "which", lambda name: "/usr/bin/fluidsynth" if name == "fluidsynth" else None),
            patch.object(midi_render.subprocess, "run", side_effect=fake_fs_run),
        ):
            rendered = call(self.ctx, "midi_render", project_id=self.pid, engine="fluidsynth")
        self.assertTrue(rendered["ok"], rendered)
        self.assertEqual(rendered["engine"], "fluidsynth")
        self.assertIn(str(sf_path), seen_cmd)

        # 5. backend_remove cleanly removes managed SoundFont runtime
        rem = call(self.ctx, "backend_remove", backend="fluidsynth")
        self.assertTrue(rem["ok"], rem)
        self.assertTrue(rem["removed"])
        self.assertFalse((self.app / "data" / "runtime" / "soundfonts").exists())

    def test_overtone_detects_core_pack_and_enhances_real_project_wav(self):
        # Create a real project WAV via builtin midi_render first.
        rendered = call(self.ctx, "midi_render", project_id=self.pid, engine="builtin")
        self.assertTrue(rendered["ok"], rendered)
        rel_wav = rendered["relative_path"]

        # Without Overtone installed, overtone_enhance must fail honestly (no fake audio!).
        with patch.object(backends.shutil, "which", lambda name: None):
            missing = call(self.ctx, "overtone_enhance", project_id=self.pid, input_wav_path=rel_wav)
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error"]["code"], "overtone.runtime_unavailable")

        # Install a Core optional ecosystem pack at <ROCKO_STATE_ROOT>/optional_ecosystem_packs/audio.overtone
        pack_dir = self.tmp / "optional_ecosystem_packs" / "audio.overtone"
        bin_dir = pack_dir / "bin"
        bin_dir.mkdir(parents=True)
        cli = bin_dir / "overtone"
        cli.write_text(
            f"#!{sys.executable}\n"
            "import sys, struct, wave\n"
            "in_p, out_p = sys.argv[1], sys.argv[2]\n"
            "with wave.open(in_p, 'rb') as r:\n"
            "    assert r.getnframes() > 0\n"
            "with wave.open(out_p, 'wb') as w:\n"
            "    w.setnchannels(2)\n"
            "    w.setsampwidth(2)\n"
            "    w.setframerate(48000)\n"
            "    w.writeframes(struct.pack('<' + 'h' * 4800, *([900, -900] * 2400)))\n",
            encoding="utf-8",
        )
        cli.chmod(cli.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        (pack_dir / "install.json").write_text(
            json.dumps({"schema_version": 1, "pack_id": "audio.overtone", "payload": "bin/overtone"}),
            encoding="utf-8",
        )

        # Auto-detection must discover Core pack via ROCKO_STATE_ROOT and via default parent.parent.parent!
        for env_override in ({"ROCKO_STATE_ROOT": str(self.tmp)}, {"ROCKO_STATE_ROOT": ""}):
            with patch.dict(os.environ, env_override, clear=False):
                st = call(self.ctx, "backend_status", backend="overtone")
                self.assertTrue(st["ok"], st)
                ot = st["backends"][0]
                self.assertTrue(ot["installed"])
                self.assertTrue(ot["ready"])
                self.assertEqual(ot["source"], "core_pack")
                self.assertFalse(ot["managed"])

        # backend_install reuses Core pack without cloning.
        reused = call(self.ctx, "backend_install", backend="overtone", accept_license=True)
        self.assertTrue(reused["ok"], reused)
        self.assertTrue(reused["reused"])
        self.assertEqual(reused["source"], "core_pack")

        # backend_remove never deletes Core pack!
        rem = call(self.ctx, "backend_remove", backend="overtone")
        self.assertTrue(rem["ok"], rem)
        self.assertFalse(rem["removed"])
        self.assertTrue(rem["still_available"])
        self.assertTrue(pack_dir.is_dir())

        # Live overtone_enhance produces real 48 kHz stereo WAV and registers audio_ref in project!
        enh = call(
            self.ctx,
            "overtone_enhance",
            project_id=self.pid,
            input_wav_path=rel_wav,
            output_name="cyber_master_48k",
            model="small",
            steps=2,
        )
        self.assertTrue(enh["ok"], enh)
        self.assertEqual(enh["sample_rate"], 48000)
        self.assertEqual(enh["channels"], 2)
        self.assertEqual(enh["source"], "core_pack")
        out_file = self.app / enh["relative_path"]
        self.assertTrue(out_file.is_file())
        self.assertEqual(out_file.name, "cyber_master_48k.wav")
        refs = records(self.ctx, self.pid, "audio_refs")
        self.assertTrue(any(r["id"] == enh["audio_ref_id"] and r["sample_rate"] == 48000 for r in refs))

    def test_overtone_local_install_uses_runtime_tmp_and_isolated_venv(self):
        calls = []

        def fake_run(cmd, *, env=None, **kwargs):
            calls.append((list(cmd), dict(env or {})))
            tmp_prefix = str((self.app / "data" / "runtime" / ".tmp").resolve())
            self.assertTrue(env["TMPDIR"].startswith(tmp_prefix))
            self.assertTrue(env["TEMP"].startswith(tmp_prefix))
            self.assertTrue(env["PIP_CACHE_DIR"].startswith(tmp_prefix))
            if "clone" in cmd:
                src_dir = Path(cmd[-1])
                src_dir.mkdir(parents=True, exist_ok=True)
                (src_dir / "pyproject.toml").write_text("[project]\nname='overtone'\n", encoding="utf-8")
            elif "-m" in cmd and "venv" in cmd:
                self.assertIn("--system-site-packages", cmd)
                venv_dir = Path(cmd[-1])
                (venv_dir / "bin").mkdir(parents=True, exist_ok=True)
                (venv_dir / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
                (venv_dir / "bin" / "overtone").write_text("#!/bin/sh\n", encoding="utf-8")

            class P:
                returncode = 0
                stdout = "deadbeef1234567890"
                stderr = ""

            return P()

        with (
            patch.object(backends.shutil, "which", lambda name: "/usr/bin/git" if name == "git" else None),
            patch.object(backends.subprocess, "run", side_effect=fake_run),
        ):
            inst = call(self.ctx, "backend_install", backend="overtone", accept_license=True)
        self.assertTrue(inst["ok"], inst)
        self.assertTrue(inst["installed"])
        self.assertTrue(inst["ready"])
        self.assertTrue(inst["managed"])
        self.assertEqual(inst["source"], "app_runtime")
        self.assertTrue((self.app / "data" / "runtime" / "overtone" / "install.json").is_file())
        self.assertGreaterEqual(len(calls), 4)

        rem = call(self.ctx, "backend_remove", backend="overtone")
        self.assertTrue(rem["ok"], rem)
        self.assertTrue(rem["removed"])
        self.assertFalse((self.app / "data" / "runtime" / "overtone").exists())

    def test_ace_flash_render_live_local_http_service_and_project_import(self):
        received = {}
        wav_bytes = _make_wav_bytes(48000, 2, 4800)

        class MockAceHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if self.path == "/ace_step/state":
                    body = json.dumps({"model_loaded": True, "model_variant": "ace-1.5"}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                if self.path == "/infer/ace_generate":
                    n = int(self.headers.get("Content-Length", "0"))
                    received["body"] = json.loads(self.rfile.read(n).decode("utf-8"))
                    resp = json.dumps({"audio_base64": base64.b64encode(wav_bytes).decode()}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                else:
                    self.send_response(404)
                    self.end_headers()

        srv = HTTPServer(("127.0.0.1", 0), MockAceHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            with patch.dict(os.environ, {"ROCKO_ACE_URL": url}, clear=False):
                st = call(self.ctx, "backend_status", backend="ace_step")
                self.assertTrue(st["ok"], st)
                self.assertTrue(st["backends"][0]["ready"])
                self.assertEqual(st["backends"][0]["source"], "local_service")

                inst = call(self.ctx, "backend_install", backend="ace_step", accept_license=True)
                self.assertTrue(inst["ok"], inst)
                self.assertTrue(inst["ready"])

                res = call(
                    self.ctx,
                    "ace_flash_render",
                    project_id=self.pid,
                    prompt="Neon synthwave groove with analog bass",
                    duration_seconds=12,
                    bpm=128,
                    seed=42,
                )
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["source"], "local_service")
                self.assertEqual(res["sample_rate"], 48000)
                self.assertEqual(res["bpm"], 128)
                self.assertEqual(received["body"]["prompt"], "Neon synthwave groove with analog bass")
                self.assertEqual(received["body"]["duration_seconds"], 12)
                self.assertEqual(received["body"]["bpm"], 128)
                self.assertEqual(received["body"]["seed"], 42)

                out_path = self.app / res["relative_path"]
                self.assertTrue(out_path.is_file())
                self.assertEqual(out_path.read_bytes(), wav_bytes)

                # Imported directly into project audio_refs, tracks, and clips!
                refs = records(self.ctx, self.pid, "audio_refs")
                tracks = records(self.ctx, self.pid, "tracks")
                clips = records(self.ctx, self.pid, "clips")
                self.assertTrue(any(r["id"] == res["audio_ref_id"] for r in refs))
                self.assertTrue(any(tr["id"] == "t-ace-step" and tr["kind"] == "audio" for tr in tracks))
                self.assertTrue(any(c["id"] == res["clip_id"] and c["audio_ref_id"] == res["audio_ref_id"] for c in clips))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_ace_flash_render_unavailable_and_rejects_non_loopback(self):
        with patch.object(backends.ace_flash, "detect_runtime", lambda app: {"detected": False, "source": "none", "binary": ""}):
            res = call(self.ctx, "ace_flash_render", project_id=self.pid, prompt="Ambient pad")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "runtime_unavailable")
        # Project revision must remain untouched when runtime is unavailable.
        meta = call(self.ctx, "project_read", project_id=self.pid, section="meta")
        self.assertEqual(meta["revision"], self.rev)

        # Reject non-loopback SSRF URLs.
        with patch.dict(os.environ, {"ROCKO_ACE_URL": "http://192.168.1.99:23765"}, clear=False):
            bad_url = call(self.ctx, "ace_flash_render", project_id=self.pid, prompt="Ambient pad")
        self.assertFalse(bad_url["ok"])
        self.assertEqual(bad_url["error"]["code"], "ace_step.unsafe_url")

    def test_c_drive_symlink_and_traversal_rejections(self):
        # C: drive checks (Windows + WSL /mnt/c)
        for bad_c in ("C:\\Temp\\foo.wav", "c:/Users/test/a.wav", "/mnt/c/Users/test/a.wav", "/mnt/c"):
            self.assertTrue(backends.is_c_drive_path(bad_c), bad_c)
        for good in ("/tmp/rocko-daw/data", "/mnt/e/AgentRocko_apps/rocko-daw", "E:\\AgentRocko_apps\\rocko-daw"):
            self.assertFalse(backends.is_c_drive_path(good), good)

        with self.assertRaises(backends.BackendError) as exc_c:
            backends.backend_install(Path("/mnt/c/rocko-daw"), "fluidsynth", accept_license=True)
        self.assertEqual(exc_c.exception.code, "backend.c_drive_forbidden")

        # Traversal & outside-data rejection in overtone_enhance
        for bad_path, expected_code in (
            ("C:\\Windows\\win.ini", "backend.c_drive_forbidden"),
            ("/mnt/c/Users/evil.wav", "backend.c_drive_forbidden"),
            ("data/renders/../../etc/passwd", "backend.invalid_path"),
            ("../escape.wav", "backend.invalid_path"),
            ("src/main.py", "backend.path_outside_root"),
        ):
            r = call(self.ctx, "overtone_enhance", project_id=self.pid, input_wav_path=bad_path)
            self.assertFalse(r["ok"], (bad_path, r))
            self.assertEqual(r["error"]["code"], expected_code, (bad_path, r))

        # Symlink inside data/ pointing outside must be rejected
        outside = self.tmp / "secret.wav"
        outside.write_bytes(_make_wav_bytes())
        renders = self.app / "data" / "renders"
        renders.mkdir(parents=True, exist_ok=True)
        link = renders / "link.wav"
        link.symlink_to(outside)
        r_link = call(self.ctx, "overtone_enhance", project_id=self.pid, input_wav_path="data/renders/link.wav")
        self.assertFalse(r_link["ok"])
        self.assertEqual(r_link["error"]["code"], "backend.symlink_forbidden")


if __name__ == "__main__":
    unittest.main()
