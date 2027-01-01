"""Tests for v0.4.0 1-click backend install/remove/status, Overtone 48 kHz mastering, and ACE-Step 1.5 live render."""
from __future__ import annotations

import base64
import hashlib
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
                    "ROCKO_GROOVA_URL": f"http://127.0.0.1:{self.closed_port}",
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
        self.assertEqual(names, ["fluidsynth", "overtone", "ace_step", "groova_music"])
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

        # 2. Valid RIFF+sfbk SoundFont with matching pinned SHA-256 installs cleanly under data/runtime/soundfonts/
        sf2_bytes = _make_sf2_bytes()
        sf2_sha = hashlib.sha256(sf2_bytes).hexdigest()

        def fake_good_download(url, dest, *, max_bytes, timeout_seconds):
            self.assertTrue(url.startswith("https://"))
            self.assertFalse(backends.is_c_drive_path(dest))
            dest.write_bytes(sf2_bytes)

        # 2a. Mismatched SHA-256 against pinned digest must be rejected (DAW-03)
        with patch.object(backends, "_download_file", side_effect=fake_good_download):
            mismatch = call(self.ctx, "backend_install", backend="fluidsynth", accept_license=True)
        self.assertFalse(mismatch["ok"])
        self.assertEqual(mismatch["error"]["code"], "fluidsynth.sha256_mismatch")
        self.assertFalse((self.app / "data" / "runtime" / "soundfonts" / "GeneralUser-GS.sf2").exists())

        with (
            patch.dict(backends.SOUNDFONT_PRESETS["generaluser_gs"], {"sha256": sf2_sha}),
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
        runner_body = (
            "import sys, struct, wave\n"
            "in_p, out_p = sys.argv[1], sys.argv[2]\n"
            "with wave.open(in_p, 'rb') as r:\n"
            "    assert r.getnframes() > 0\n"
            "with wave.open(out_p, 'wb') as w:\n"
            "    w.setnchannels(2)\n"
            "    w.setsampwidth(2)\n"
            "    w.setframerate(48000)\n"
            "    w.writeframes(struct.pack('<' + 'h' * 4800, *([900, -900] * 2400)))\n"
        )
        if os.name == "nt":
            runner_py = bin_dir / "overtone_runner.py"
            runner_py.write_text(runner_body, encoding="utf-8")
            cli = bin_dir / "overtone.cmd"
            cli.write_text(f'@"{sys.executable}" "{runner_py}" %*\r\n', encoding="utf-8")
            pack_receipt = {
                "schema_version": 1,
                "pack_id": "audio.overtone",
                "payload": "bin/overtone.cmd",
                "cli_path": str(cli),
            }
        else:
            cli = bin_dir / "overtone"
            cli.write_text(f"#!{sys.executable}\n{runner_body}", encoding="utf-8")
            cli.chmod(cli.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            pack_receipt = {"schema_version": 1, "pack_id": "audio.overtone", "payload": "bin/overtone"}
        (pack_dir / "install.json").write_text(json.dumps(pack_receipt), encoding="utf-8")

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
        self.assertTrue(out_file.name.startswith("cyber_master_48k-") and out_file.name.endswith(".wav"), out_file.name)
        self.assertIn(enh["sha256"][:12], out_file.name)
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
        try:
            link.symlink_to(outside)
        except OSError:
            if os.name != "nt":
                raise
        else:
            r_link = call(self.ctx, "overtone_enhance", project_id=self.pid, input_wav_path="data/renders/link.wav")
            self.assertFalse(r_link["ok"])
            self.assertEqual(r_link["error"]["code"], "backend.symlink_forbidden")

    def test_daw02_cli_argument_injection_and_model_flag_rejected(self):
        # Leading '-' on model must be rejected
        bad_model = call(
            self.ctx,
            "ace_flash_render",
            project_id=self.pid,
            prompt="chill lofi beat",
            model="--evil-flag",
        )
        self.assertFalse(bad_model["ok"])
        self.assertEqual(bad_model["error"]["code"], "backend.bad_field")

        # acemusic CLI invocation must place '--' before prompt even when prompt starts with '-'
        seen_cmds = []

        def fake_cli_run(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            out_idx = cmd.index("-o") + 1
            Path(cmd[out_idx]).write_bytes(_make_wav_bytes(48000, 2, 2400))

            class P:
                returncode = 0
                stdout = "ok"
                stderr = ""

            return P()

        with (
            patch.object(backends.ace_flash, "detect_runtime", lambda app: {"detected": True, "source": "path", "binary": "/usr/bin/acemusic"}),
            patch.object(backends.subprocess, "run", side_effect=fake_cli_run),
        ):
            res = call(
                self.ctx,
                "ace_flash_render",
                project_id=self.pid,
                prompt="--output=/tmp/escape.wav synthwave",
                model="flash-q4",
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(seen_cmds), 1)
        cmd = seen_cmds[0]
        sep_idx = cmd.index("--")
        self.assertEqual(cmd[sep_idx + 1], "--output=/tmp/escape.wav synthwave")
        self.assertLess(cmd.index("--model"), sep_idx)
        self.assertLess(cmd.index("-o"), sep_idx)

        # ace_flash_plan also places '--' before description
        plan_res = call(
            self.ctx,
            "ace_flash_plan",
            project_id=self.pid,
            description="--output=/tmp/evil.flac dark techno",
        )
        self.assertTrue(plan_res["ok"], plan_res)
        self.assertIn(" -- ", plan_res["cli_command"])

    def test_daw03_04_redirect_policies_and_loopback_deadline(self):
        # DAW-03: Strict HTTPS redirect handler blocks HTTP downgrade and non-allowlisted hosts
        handler = backends._StrictHttpsRedirectHandler()
        req = backends.urllib.request.Request("https://raw.githubusercontent.com/a/b.sf2")
        with self.assertRaises(backends.BackendError) as exc_http:
            handler.redirect_request(req, None, 302, "Found", {}, "http://raw.githubusercontent.com/a/b.sf2")
        self.assertEqual(exc_http.exception.code, "backend.unsafe_url")

        with self.assertRaises(backends.BackendError) as exc_host:
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/a/b.sf2")
        self.assertEqual(exc_host.exception.code, "backend.unsafe_url")

        # DAW-04: Loopback ACE-Step endpoints block 302 redirects (SSRF protection)
        class RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.end_headers()

            def do_POST(self):
                self.send_response(307)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.end_headers()

        srv = HTTPServer(("127.0.0.1", 0), RedirectHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            ok, msg = backends._probe_ace_http(url, timeout=1.0)
            self.assertFalse(ok)
            self.assertIn("redirect", msg.lower())

            with patch.dict(os.environ, {"ROCKO_ACE_URL": url}, clear=False):
                res = call(self.ctx, "ace_flash_render", project_id=self.pid, prompt="Ambient pad")
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"]["code"], "ace_step.redirect_forbidden")
        finally:
            srv.shutdown()
            srv.server_close()

        # DAW-04: Expired cumulative deadline raises ace_step.timeout immediately
        with self.assertRaises(backends.BackendError) as exc_to:
            backends._try_ace_http_render(
                f"http://127.0.0.1:{self.closed_port}",
                {"prompt": "test"},
                timeout_seconds=10,
                deadline=backends.time.monotonic() - 1.0,
            )
        self.assertEqual(exc_to.exception.code, "ace_step.timeout")

    def test_daw05_overtone_staging_atomic_rollback_and_symlink_scan(self):
        # Seed an existing live overtone install
        ot_dir = self.app / "data" / "runtime" / "overtone"
        (ot_dir / "bin").mkdir(parents=True)
        (ot_dir / "bin" / "overtone").write_text("#!/bin/sh\n", encoding="utf-8")
        sentinel = ot_dir / "sentinel.txt"
        sentinel.write_text("KEEP_ME", encoding="utf-8")
        (ot_dir / "install.json").write_text(
            json.dumps({"schema_version": 1, "backend": "overtone", "cli_path": str(ot_dir / "bin" / "overtone")}),
            encoding="utf-8",
        )

        # Force reinstall where pip install fails: live install + sentinel must remain intact!
        def failing_pip_run(cmd, *, env=None, **kwargs):
            if "clone" in cmd:
                src_dir = Path(cmd[-1])
                src_dir.mkdir(parents=True, exist_ok=True)
                (src_dir / "pyproject.toml").write_text("[project]\nname='overtone'\n", encoding="utf-8")
                return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            if "-m" in cmd and "venv" in cmd:
                vdir = Path(cmd[-1])
                (vdir / "bin").mkdir(parents=True, exist_ok=True)
                (vdir / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
                return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            if "-m" in cmd and "pip" in cmd:
                return type("P", (), {"returncode": 1, "stdout": "", "stderr": "network failure"})()
            return type("P", (), {"returncode": 0, "stdout": "abc123", "stderr": ""})()

        with (
            patch.object(backends.shutil, "which", lambda name: "/usr/bin/git" if name == "git" else None),
            patch.object(backends.subprocess, "run", side_effect=failing_pip_run),
        ):
            fail_res = call(self.ctx, "backend_install", backend="overtone", accept_license=True, force=True)
        self.assertFalse(fail_res["ok"])
        self.assertEqual(fail_res["error"]["code"], "overtone.install_failed")
        self.assertTrue(sentinel.is_file())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "KEEP_ME")
        # No leftover staging directories
        leftovers = list((self.app / "data" / "runtime").glob("overtone_staging_*"))
        self.assertEqual(leftovers, [])

    def test_daw06_12_midi_import_note_cap_and_clean_mit_license(self):
        # DAW-06: midi_import caps note count at MAX_IMPORT_NOTES
        tr_res = call(
            self.ctx,
            "project_edit",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="add-t1",
            edits=[{
                "op": "put",
                "section": "tracks",
                "id": "t-1",
                "record": json.dumps({"id": "t-1", "name": "Lead", "kind": "midi"}),
            }],
        )
        self.assertTrue(tr_res["ok"], tr_res)
        rev2 = tr_res["revision"]

        # Reject boolean expected_revision (DAW-07)
        bool_res = call(
            self.ctx,
            "midi_import",
            project_id=self.pid,
            track_id="t-1",
            request_id="bool-rev",
            expected_revision=True,
            offset=0,
            base64=base64.b64encode(b"MThd").decode(),
            done=True,
        )
        self.assertFalse(bool_res["ok"])
        self.assertEqual(bool_res["error"]["code"], "daw.bad_field")

        # Reject > MAX_IMPORT_NOTES notes cleanly with daw.too_large
        huge_notes = [
            {"pitch": 60, "start_tick": i * 10, "length_ticks": 10, "velocity": 80}
            for i in range(main.MAX_IMPORT_NOTES + 1)
        ]
        with patch.object(main.midi_io, "parse", return_value=huge_notes):
            too_many = call(
                self.ctx,
                "midi_import",
                project_id=self.pid,
                track_id="t-1",
                request_id="too-many-notes",
                expected_revision=rev2,
                offset=0,
                base64=base64.b64encode(b"MThd").decode(),
                done=True,
            )
        self.assertFalse(too_many["ok"])
        self.assertEqual(too_many["error"]["code"], "daw.too_large")

        # DAW-12: LICENSE must be pure MIT with no leaked scratch notes
        lic = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("MIT License", lic)
        self.assertNotIn("```", lic)
        self.assertNotIn("UNVERIFIED", lic)

    def test_groova_music_loopback_bridge_license_gate_ssrf_and_wav_import(self):
        # 1. Read-only blocks groova_render
        ro_ctx = {**self.ctx, "read_only": True}
        ro = call(ro_ctx, "groova_render", project_id=self.pid, prompt="Neon synthwave")
        self.assertFalse(ro["ok"])
        self.assertEqual(ro["error"]["code"], "daw.read_only")

        # 2. Without academic license acceptance, groova_render is refused
        unlic = call(self.ctx, "groova_render", project_id=self.pid, prompt="Neon synthwave")
        self.assertFalse(unlic["ok"])
        self.assertEqual(unlic["error"]["code"], "backend.license_required")

        # 3. Non-loopback ROCKO_GROOVA_URL is refused (SSRF protection)
        with patch.dict(os.environ, {"ROCKO_GROOVA_URL": "http://example.com:18420"}):
            ssrf = call(
                self.ctx,
                "groova_render",
                project_id=self.pid,
                prompt="Neon synthwave",
                accept_non_commercial_license=True,
            )
        self.assertFalse(ssrf["ok"])
        self.assertEqual(ssrf["error"]["code"], "ace_step.unsafe_url")

        # 4. Live local loopback server enforces strict /health identity, 48 kHz stereo contract, and bridge protocol
        wav48 = _make_wav_bytes(sample_rate=48000, channels=2, frames=4800)
        wav44_mono = _make_wav_bytes(sample_rate=44100, channels=1, frames=2204)
        seen_payloads: list[dict] = []
        mode = {"health": "ok", "render": "wav48"}

        class _GroovaHandler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_GET(self):
                if self.path == "/health":
                    if mode["health"] == "wrong_model":
                        doc = {"model": "ace_step", "status": "ok", "loaded": True}
                    elif mode["health"] == "unloaded":
                        doc = {"model": "groova_music", "status": "ok", "loaded": False}
                    else:
                        doc = {"model": "groova_music", "status": "ok", "loaded": True}
                    body = json.dumps(doc).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                if self.path == "/infer/groova_music":
                    n = int(self.headers.get("Content-Length", "0"))
                    seen_payloads.append(json.loads(self.rfile.read(n)))
                    if mode["render"] == "receipt_only":
                        body = json.dumps({"audio_file_receipt": {"size_bytes": 128, "sha256": "a" * 64}}).encode()
                    elif mode["render"] == "bad_rate":
                        body = json.dumps({"audio_base64": base64.b64encode(wav44_mono).decode("ascii")}).encode()
                    elif mode["render"] == "truncated_wav":
                        body = json.dumps({"audio_base64": base64.b64encode(wav48[:45]).decode("ascii")}).encode()
                    else:
                        body = json.dumps({"audio_base64": base64.b64encode(wav48).decode("ascii")}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        srv = HTTPServer(("127.0.0.1", 0), _GroovaHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with patch.dict(os.environ, {"ROCKO_GROOVA_URL": f"http://127.0.0.1:{port}"}):
                # Unrelated model or unloaded worker on /health must NOT mark ready=True
                mode["health"] = "wrong_model"
                st_wrong = call(self.ctx, "backend_status", backend="groova_music")["backends"][0]
                self.assertFalse(st_wrong["ready"])
                mode["health"] = "unloaded"
                st_unloaded = call(self.ctx, "backend_status", backend="groova_music")["backends"][0]
                self.assertFalse(st_unloaded["ready"])

                mode["health"] = "ok"
                inst = call(self.ctx, "backend_install", backend="groova_music", accept_license=True)
                self.assertTrue(inst["ok"], inst)
                self.assertTrue(inst["ready"])
                self.assertIn("Non-Commercial", inst["license"])

                # Receipt-only private worker response surfaces explicit bridge mismatch error
                mode["render"] = "receipt_only"
                bad_proto = call(self.ctx, "groova_render", project_id=self.pid, prompt="Dreamy 48k ambient synth")
                self.assertFalse(bad_proto["ok"])
                self.assertEqual(bad_proto["error"]["code"], "groova_music.bridge_protocol_mismatch")

                # Non-48kHz / mono WAV is rejected cleanly
                mode["render"] = "bad_rate"
                bad_fmt = call(self.ctx, "groova_render", project_id=self.pid, prompt="Dreamy 48k ambient synth")
                self.assertFalse(bad_fmt["ok"])
                self.assertEqual(bad_fmt["error"]["code"], "groova_music.invalid_audio_format")

                # Truncated 45-byte 48 kHz stereo WAV header is rejected cleanly (N6)
                mode["render"] = "truncated_wav"
                trunc = call(self.ctx, "groova_render", project_id=self.pid, prompt="Dreamy 48k ambient synth")
                self.assertFalse(trunc["ok"])
                self.assertEqual(trunc["error"]["code"], "audio.invalid_wav")

                # Valid 48 kHz stereo WAV imports cleanly into project
                mode["render"] = "wav48"
                rendered = call(
                    self.ctx,
                    "groova_render",
                    project_id=self.pid,
                    prompt="Dreamy 48k ambient synth",
                    lyrics="[Chorus]\nFloating lights",
                    cot=True,
                )
                self.assertTrue(rendered["ok"], rendered)
                self.assertEqual(rendered["sample_rate"], 48000)
                self.assertEqual(rendered["channels"], 2)
                self.assertEqual(rendered["track_id"], "t-groova-music")
                self.assertTrue((self.app / rendered["relative_path"]).is_file())
                self.assertEqual(
                    seen_payloads[-1],
                    {
                        "style_prompt": "Dreamy 48k ambient synth",
                        "lyrics": "[Chorus]\nFloating lights",
                        "cot": True,
                    },
                )

                rem = call(self.ctx, "backend_remove", backend="groova_music")
                self.assertTrue(rem["ok"], rem)
                self.assertTrue(rem["removed"])
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
