"""Regression tests for DAW-1 (mute/solo/gain), DAW-2 (drum map), and DAW-6 (shlex quoting)."""
from __future__ import annotations

import struct
import sys
import unittest
from tempfile import TemporaryDirectory
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import ace_flash
import midi_render


def _rms_wav(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        frames = wf.readframes(wf.getnframes())
    samples = struct.unpack("<" + "h" * (len(frames) // 2), frames)
    if not samples:
        return 0.0
    return (sum(s * s for s in samples) / len(samples)) ** 0.5


class AuditTests(unittest.TestCase):
    def setUp(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        self.tmp_path = tmp_path

    def test_daw1_mute_solo_and_gain_respected(self) -> None:
        tmp_path = self.tmp_path
        base_project = {
            "id": "p-daw1",
            "revision": 1,
            "bpm": 120,
            "tracks": [
                {"id": "t1", "name": "Lead", "kind": "midi", "voice": "synth", "order": 0, "mute": True, "solo": False, "gain": 0.9},
            ],
            "clips": [{"id": "c1", "track_id": "t1", "start_tick": 0, "length_ticks": 1920}],
            "notes": [{"id": "n1", "clip_id": "c1", "pitch": 60, "start_tick": 0, "length_ticks": 480, "velocity": 110}],
        }
        muted_out = midi_render.render_builtin(tmp_path, base_project)
        assert _rms_wav(tmp_path / muted_out["relative_path"]) == 0.0

        # Solo silences non-solo tracks
        solo_project = {
            **base_project,
            "revision": 2,
            "tracks": [
                {"id": "t1", "name": "Lead", "kind": "midi", "voice": "synth", "order": 0, "mute": False, "solo": False, "gain": 0.9},
                {"id": "t2", "name": "SilentSolo", "kind": "midi", "voice": "bass", "order": 1, "mute": False, "solo": True, "gain": 0.9},
            ],
        }
        solo_out = midi_render.render_builtin(tmp_path, solo_project)
        assert _rms_wav(tmp_path / solo_out["relative_path"]) == 0.0

        # Gain=0.0 silences track even when unmuted
        zero_gain = {
            **base_project,
            "revision": 3,
            "tracks": [
                {"id": "t1", "name": "Lead", "kind": "midi", "voice": "synth", "order": 0, "mute": False, "solo": False, "gain": 0.0},
            ],
        }
        zero_out = midi_render.render_builtin(tmp_path, zero_gain)
        assert _rms_wav(tmp_path / zero_out["relative_path"]) == 0.0


    def test_daw2_piano_roll_drum_notes_render_kick_and_snare(self) -> None:
        tmp_path = self.tmp_path
        proj = {
            "id": "p-daw2",
            "revision": 1,
            "bpm": 120,
            "tracks": [{"id": "td", "name": "Drums", "kind": "midi", "voice": "drums", "order": 0, "mute": False, "gain": 0.9}],
            "clips": [{"id": "cd", "track_id": "td", "start_tick": 0, "length_ticks": 1920}],
            "notes": [
                {"id": "nk", "clip_id": "cd", "pitch": 48, "start_tick": 0, "length_ticks": 120, "velocity": 110},
                {"id": "ns", "clip_id": "cd", "pitch": 50, "start_tick": 480, "length_ticks": 120, "velocity": 100},
            ],
        }
        out = midi_render.render_builtin(tmp_path, proj)
        assert _rms_wav(tmp_path / out["relative_path"]) > 500.0


    def test_daw6_ace_flash_cli_command_is_shell_safe(self) -> None:
        tmp_path = self.tmp_path
        plan = ace_flash.build_plan(
            {"id": "p1", "name": "Demo", "bpm": 128},
            {"description": "upbeat $(whoami) `id` synthwave"},
            tmp_path,
        )
        assert "'upbeat $(whoami) `id` synthwave'" in plan["cli_command"]
