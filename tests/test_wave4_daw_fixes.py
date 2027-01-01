"""Wave 4 MIDI, Overtone, and atomic render regression tests for Rocko DAW v0.4.2."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import backends  # noqa: E402
import midi_io  # noqa: E402
import midi_render  # noqa: E402
from test_backend import call, make_context, mk  # noqa: E402


def _make_wav_bytes(sample_rate: int = 44100, channels: int = 2, frames: int = 2205) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        pcm = struct.pack("<" + "h" * (frames * channels), *([1000, -1000] * ((frames * channels) // 2)))
        wf.writeframes(pcm)
    return buf.getvalue()


class Wave4DawFixesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.app = self.tmp / "apps" / "rocko-daw"
        self.app.mkdir(parents=True)
        self.ctx = make_context(self.app)
        self.pid, self.rev = mk(self.ctx)
        self.enterContext(
            patch.dict(
                os.environ,
                {"ROCKO_STATE_ROOT": str(self.tmp), "ROCKO_DAW_SOUNDFONT": ""},
                clear=False,
            )
        )

    def test_version_bumped_to_0_5_0(self):
        manifest = json.loads((ROOT / "rocko-app.json").read_text(encoding="utf-8"))
        ver = tuple(int(x) for x in manifest["version"].split("."))
        self.assertGreaterEqual(ver, (0, 5, 0))

    # ------------------------------------------------------------------
    # Fix 1: midi_io.build() emits NoteOff before NoteOn at identical ticks
    # ------------------------------------------------------------------
    def test_adjacent_same_pitch_midi_roundtrip_regardless_of_note_order(self):
        # Supply adjacent same-pitch notes in REVERSE order (common when SQLite orders by id)
        project = {
            "id": "p-adj",
            "bpm": 120,
            "tracks": [{"id": "t1", "name": "Piano", "kind": "midi", "order": 0}],
            "clips": [{"id": "c1", "track_id": "t1", "start_tick": 0, "length_ticks": 1920}],
            "notes": [
                {"id": "n-3", "clip_id": "c1", "pitch": 60, "start_tick": 960, "length_ticks": 480, "velocity": 100},
                {"id": "n-2", "clip_id": "c1", "pitch": 60, "start_tick": 480, "length_ticks": 480, "velocity": 95},
                {"id": "n-1", "clip_id": "c1", "pitch": 60, "start_tick": 0, "length_ticks": 480, "velocity": 90},
            ],
        }
        smf = midi_io.build(project)
        parsed = midi_io.parse(smf)
        self.assertEqual(
            parsed,
            [
                {"pitch": 60, "start_tick": 0, "length_ticks": 480, "velocity": 90},
                {"pitch": 60, "start_tick": 480, "length_ticks": 480, "velocity": 95},
                {"pitch": 60, "start_tick": 960, "length_ticks": 480, "velocity": 100},
            ],
        )

        # Verify explicit _event_sort_key ordering: NoteOff (0) < Meta (1) < NoteOn (2) at same tick
        events = [
            (480, bytes([0x90, 60, 95])),
            (480, b"\xff\x03Test"),
            (480, bytes([0x80, 60, 0])),
        ]
        events.sort(key=midi_io._event_sort_key)
        self.assertEqual(events[0][1][0] & 0xF0, 0x80)
        self.assertEqual(events[1][1][0], 0xFF)
        self.assertEqual(events[2][1][0] & 0xF0, 0x90)

    # ------------------------------------------------------------------
    # Fix 2: Overtone invocation via venv_python -c & long-path / .exe safety
    # ------------------------------------------------------------------
    def test_overtone_enhance_prefers_venv_python_module_invocation_over_relocated_cli(self):
        rendered = call(self.ctx, "midi_render", project_id=self.pid, engine="builtin")
        self.assertTrue(rendered["ok"], rendered)
        rel_wav = rendered["relative_path"]

        # Seed an app_runtime overtone install containing BOTH a venv_python AND a cli_path (.exe)
        ot_dir = self.app / "data" / "runtime" / "overtone"
        scripts_dir = ot_dir / "venv" / "Scripts"
        scripts_dir.mkdir(parents=True)
        fake_py = scripts_dir / "python.exe"
        fake_cli = scripts_dir / "overtone.exe"
        fake_py.write_bytes(b"MZ\x00fake-python")
        fake_cli.write_bytes(b"MZ\x00broken-relocated-launcher")
        (ot_dir / "install.json").write_text(
            json.dumps({
                "schema_version": 1,
                "backend": "overtone",
                "venv_python": str(fake_py),
                "cli_path": str(fake_cli),
            }),
            encoding="utf-8",
        )

        seen_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            # Output staging path is positional arg after input path
            out_wav = Path(cmd[cmd.index("--model") - 1])
            out_wav.write_bytes(_make_wav_bytes(48000, 2, 2400))
            return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        with patch.object(backends.subprocess, "run", side_effect=fake_run):
            res = call(
                self.ctx,
                "overtone_enhance",
                project_id=self.pid,
                input_wav_path=rel_wav,
                model="small",
                steps=2,
            )

        self.assertTrue(res["ok"], res)
        self.assertEqual(len(seen_cmds), 1)
        cmd = seen_cmds[0]
        self.assertEqual(cmd[0], str(fake_py))
        self.assertEqual(cmd[1], "-c")
        self.assertIn("from overtone.cli import main", cmd[2])

    def test_install_overtone_handles_long_posix_shebang_and_preserves_windows_exe(self):
        # Create a deeply nested app path so final venv_python exceeds Linux 127-char shebang limit
        deep_app = self.tmp / ("long_segment_" * 9) / "rocko-daw"
        deep_app.mkdir(parents=True)
        exe_payload = b"MZ\x90\x00\x03\x00binary-pe-launcher-bytes"

        def fake_run(cmd, *, env=None, **kwargs):
            if "clone" in cmd:
                src_dir = Path(cmd[-1])
                src_dir.mkdir(parents=True, exist_ok=True)
                (src_dir / "pyproject.toml").write_text("[project]\nname='overtone'\n", encoding="utf-8")
            elif "-m" in cmd and "venv" in cmd:
                vdir = Path(cmd[-1])
                (vdir / "bin").mkdir(parents=True, exist_ok=True)
                (vdir / "Scripts").mkdir(parents=True, exist_ok=True)
                py_path = vdir / "bin" / "python"
                py_path.write_text("#!/bin/sh\n", encoding="utf-8")
                # POSIX script with staged shebang (>127 chars after relocation)
                (vdir / "bin" / "overtone").write_text(
                    f"#!{py_path}\nimport sys\nprint('hi')\n",
                    encoding="utf-8",
                )
                # Windows binary launcher must remain byte-for-byte untouched
                (vdir / "Scripts" / "overtone.exe").write_bytes(exe_payload)
            return type("P", (), {"returncode": 0, "stdout": "abc123", "stderr": ""})()

        with (
            patch.object(backends.shutil, "which", lambda name: "/usr/bin/git" if name == "git" else None),
            patch.object(backends.subprocess, "run", side_effect=fake_run),
        ):
            inst = backends._install_overtone(deep_app)

        self.assertTrue(inst["ready"])
        ot_dir = deep_app / "data" / "runtime" / "overtone"
        script_text = (ot_dir / "venv" / "bin" / "overtone").read_text(encoding="utf-8")
        # Must use #!/bin/sh trampoline instead of a >127-char #! line, and reference final path
        self.assertTrue(script_text.startswith("#!/bin/sh\n'''exec' "))
        self.assertIn(str(ot_dir / "venv" / "bin" / "python"), script_text)
        self.assertNotIn("overtone_staging_", script_text)
        # Binary .exe launcher untouched
        self.assertEqual((ot_dir / "venv" / "Scripts" / "overtone.exe").read_bytes(), exe_payload)

    # ------------------------------------------------------------------
    # Fix 3a: Atomic midi_render staging & symlink rejection
    # ------------------------------------------------------------------
    def test_midi_render_atomic_staging_and_symlink_rejection(self):
        project = {
            "id": "p-atomic",
            "revision": 3,
            "bpm": 120,
            "tracks": [{"id": "t1", "name": "Lead", "kind": "midi", "order": 0}],
            "clips": [{"id": "c1", "track_id": "t1", "start_tick": 0, "length_ticks": 960}],
            "notes": [{"id": "n1", "clip_id": "c1", "pitch": 60, "start_tick": 0, "length_ticks": 480, "velocity": 100}],
        }

        # 1. Reject symlinked renders dir (simulated cross-platform via _is_symlink_or_junction)
        renders_dir = self.app / "data" / "renders"
        with patch.object(midi_render, "_is_symlink_or_junction", side_effect=lambda p: p == renders_dir):
            with self.assertRaises(midi_render.RenderError) as exc_dir:
                midi_render.render_builtin(self.app, project)
        self.assertEqual(exc_dir.exception.code, "render.symlink_forbidden")

        # 2. Reject symlinked target .wav
        renders_dir.mkdir(parents=True, exist_ok=True)
        final_wav = renders_dir / "p-atomic-r3.wav"
        with patch.object(midi_render, "_is_symlink_or_junction", side_effect=lambda p: p == final_wav):
            with self.assertRaises(midi_render.RenderError) as exc_wav:
                midi_render.render_builtin(self.app, project)
        self.assertEqual(exc_wav.exception.code, "render.symlink_forbidden")

        # 3. Builtin render stages to unique temp file and atomically os.replace()s final_wav
        replace_calls: list[tuple[Path, Path]] = []
        real_replace = os.replace

        def spy_replace(src, dst):
            replace_calls.append((Path(src), Path(dst)))
            return real_replace(src, dst)

        with patch.object(midi_render.os, "replace", side_effect=spy_replace):
            res_builtin = midi_render.render_builtin(self.app, project)
        self.assertEqual(res_builtin["relative_path"], "data/renders/p-atomic-r3.wav")
        self.assertEqual(len(replace_calls), 1)
        src_p, dst_p = replace_calls[0]
        self.assertEqual(dst_p, final_wav)
        self.assertEqual(src_p.parent, renders_dir)
        self.assertNotEqual(src_p.name, final_wav.name)
        self.assertFalse(src_p.exists())
        self.assertTrue(final_wav.is_file())

        # 4. FluidSynth render uses unique temp .mid and .wav, cleans up temps, and preserves existing wav on failure
        sf = self.app / "data" / "soundfonts" / "test.sf2"
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_bytes(b"RIFF" + b"\x00" * 16)
        previous_bytes = final_wav.read_bytes()
        seen_fs_cmds: list[list[str]] = []

        def fake_fs_fail(cmd, **kwargs):
            seen_fs_cmds.append(list(cmd))
            # Write partial junk to temp wav then fail
            Path(cmd[cmd.index("-F") + 1]).write_bytes(b"PARTIAL")
            return type("P", (), {"returncode": 1, "stdout": "", "stderr": "synth err"})()

        with (
            patch.object(midi_render.shutil, "which", lambda n: "/usr/bin/fluidsynth" if n == "fluidsynth" else None),
            patch.object(midi_render, "_find_soundfont", return_value=sf),
            patch.object(midi_render.subprocess, "run", side_effect=fake_fs_fail),
        ):
            with self.assertRaises(midi_render.RenderError) as exc_fail:
                midi_render.render(self.app, "p-atomic", 3, midi_io.build(project), engine="fluidsynth")
        self.assertEqual(exc_fail.exception.code, "fluidsynth.failed")
        # Original final_wav MUST remain uncorrupted and temp files cleaned up!
        self.assertEqual(final_wav.read_bytes(), previous_bytes)
        cmd_fs = seen_fs_cmds[0]
        tmp_wav_arg = Path(cmd_fs[cmd_fs.index("-F") + 1])
        tmp_mid_arg = Path(cmd_fs[-1])
        self.assertNotEqual(tmp_wav_arg.name, "p-atomic-r3.wav")
        self.assertNotEqual(tmp_mid_arg.name, "p-atomic-r3.mid")
        self.assertFalse(tmp_wav_arg.exists())
        self.assertFalse(tmp_mid_arg.exists())

    # ------------------------------------------------------------------
    # Fix 3b: Windows os.access(..., X_OK) false positive in _detect_overtone_in_dir
    # ------------------------------------------------------------------
    def test_windows_overtone_detection_requires_executable_suffix_not_x_ok(self):
        pack_dir = self.tmp / "optional_ecosystem_packs" / "audio.overtone"
        pack_dir.mkdir(parents=True)

        # Non-executable payloads (.md, .txt, .bin, extensionless) MUST NOT be marked ready on Windows
        # even when os.access(..., os.X_OK) returns True (Windows CRT behavior!)
        for bad_name in ("README.md", "weights.bin", "overtone"):
            with self.subTest(bad_name=bad_name):
                p = pack_dir / bad_name
                p.write_text("not an executable\n", encoding="utf-8")
                (pack_dir / "install.json").write_text(
                    json.dumps({"schema_version": 1, "pack_id": "audio.overtone", "payload": bad_name}),
                    encoding="utf-8",
                )
                with (
                    patch.object(backends, "_is_windows", return_value=True),
                    patch.object(backends.os, "access", return_value=True),
                ):
                    hit = backends._detect_overtone_in_dir(pack_dir, "core_pack", require_pack_id="audio.overtone")
                self.assertIsNotNone(hit)
                self.assertFalse(hit["ready"], (bad_name, hit))
                self.assertEqual(hit["cli_path"], "")
                p.unlink()

        # Executable Windows suffixes (.exe, .cmd, .bat) MUST be accepted on Windows
        for good_name in ("overtone.exe", "overtone.cmd", "overtone.bat"):
            with self.subTest(good_name=good_name):
                p = pack_dir / good_name
                p.write_text("@echo off\r\n", encoding="utf-8")
                (pack_dir / "install.json").write_text(
                    json.dumps({"schema_version": 1, "pack_id": "audio.overtone", "payload": good_name}),
                    encoding="utf-8",
                )
                with (
                    patch.object(backends, "_is_windows", return_value=True),
                    patch.object(backends.os, "access", return_value=False),
                ):
                    hit = backends._detect_overtone_in_dir(pack_dir, "core_pack", require_pack_id="audio.overtone")
                self.assertIsNotNone(hit)
                self.assertTrue(hit["ready"], (good_name, hit))
                self.assertEqual(hit["cli_path"], str(p))
                p.unlink()


if __name__ == "__main__":
    unittest.main()
