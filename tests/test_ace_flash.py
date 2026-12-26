import json
import sys
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
import main  # noqa: E402


def _ctx(tmp_path: Path, *, read_only: bool = False) -> dict:
    db_path = tmp_path / "data" / "app.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return {"db_path": str(db_path), "read_only": read_only}


class AceFlashTests(unittest.TestCase):
    def setUp(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        self.tmp_path = tmp_path

    def test_ace_flash_plan_gguf_and_pytorch_modes(self):
        tmp_path = self.tmp_path
        ctx = _ctx(tmp_path)
        created = main.invoke("project_create", {"name": "Midnight Synth", "bpm": 128}, ctx)
        assert created["ok"]
        pid = created["project_id"]

        # GGUF lightweight mode (works even when read_only=True!)
        r_gguf = main.invoke(
            "ace_flash_plan",
            {
                "project_id": pid,
                "description": "Analog synthwave driving bassline with crisp snare",
                "lyrics": "[Verse 1]\nNeon lights across the rain",
                "backend": "gguf",
                "quant": "flash-q4",
                "duration_seconds": 90,
            },
            _ctx(tmp_path, read_only=True),
        )
        assert r_gguf["ok"] is True
        assert r_gguf["pack_id"] == "ace-flash-gguf"
        assert r_gguf["backend"] == "gguf"
        assert "--model flash-q4" in r_gguf["cli_command"]
        assert "--lyrics-file" in r_gguf["cli_command"]
        plan = json.loads(r_gguf["plan_json"])
        assert plan["tempo_bpm"] == 128
        assert plan["license"] == "Apache-2.0"
        assert plan["variant"] == "flash-q4"
        assert plan["duration_seconds"] == 90

        # Full PyTorch/vLLM Studio mode with ABC score
        r_pt = main.invoke(
            "ace_flash_plan",
            {
                "project_id": pid,
                "description": "Acoustic folk ballad with fingerpicked guitar",
                "backend": "pytorch",
                "abc_score": "X:1\nK:C\nC D E F | G2 G2 |",
            },
            ctx,
        )
        assert r_pt["ok"] is True
        assert r_pt["pack_id"] == "ace-flash-studio"
        assert "torch>=2.14" in r_pt["install_note"]
        plan_pt = json.loads(r_pt["plan_json"])
        assert plan_pt["variant"] == "flash-bf16"
        assert "X:1" in plan_pt["abc_score"]


    def test_ace_flash_plan_rejects_bad_inputs(self):
        tmp_path = self.tmp_path
        ctx = _ctx(tmp_path)
        created = main.invoke("project_create", {"name": "Check", "bpm": 110}, ctx)
        pid = created["project_id"]

        r_empty = main.invoke("ace_flash_plan", {"project_id": pid, "description": "   "}, ctx)
        assert r_empty["ok"] is False and r_empty["error"]["code"] == "ace_flash.bad_field"

        r_bad_be = main.invoke(
            "ace_flash_plan", {"project_id": pid, "description": "Hi", "backend": "mlx"}, ctx
        )
        assert r_bad_be["ok"] is False and r_bad_be["error"]["code"] == "ace_flash.bad_field"

        r_missing = main.invoke("ace_flash_plan", {"project_id": "proj-missing", "description": "Hi"}, ctx)
        assert r_missing["ok"] is False and r_missing["error"]["code"] == "daw.not_found"


    def test_ace_flash_unique_filenames_and_gm_drum_channel(self):
        tmp_path = self.tmp_path
        import midi_io

        ctx = _ctx(tmp_path)
        pid = main.invoke("project_create", {"name": "Launch Window", "bpm": 118}, ctx)["project_id"]
        p1 = main.invoke("ace_flash_plan", {"project_id": pid, "description": "Driving 60s promo", "duration_seconds": 60}, ctx)
        p2 = main.invoke("ace_flash_plan", {"project_id": pid, "description": "Calm 160s narration bed", "duration_seconds": 160}, ctx)
        assert p1["ok"] and p2["ok"]
        assert p1["cli_command"] != p2["cli_command"]
        assert "60s_118bpm" in p1["cli_command"] and "160s_118bpm" in p2["cli_command"]

        smf = midi_io.build({
            "bpm": 118,
            "tracks": [
                {"id": "t-kick", "name": "Kick Drum", "kind": "midi", "voice": "drums", "order": 0},
                {"id": "t-bass", "name": "Analog Bass", "kind": "midi", "voice": "bass", "order": 1},
            ],
            "clips": [
                {"id": "c-kick", "track_id": "t-kick", "start_tick": 0, "length_ticks": 480},
                {"id": "c-bass", "track_id": "t-bass", "start_tick": 0, "length_ticks": 480},
            ],
            "notes": [
                {"id": "n1", "clip_id": "c-kick", "pitch": 36, "start_tick": 0, "length_ticks": 120, "velocity": 110},
                {"id": "n2", "clip_id": "c-bass", "pitch": 40, "start_tick": 0, "length_ticks": 240, "velocity": 95},
            ],
        })
        assert bytes([0x99, 36, 110]) in smf  # GM Channel 10 (0x99) for drums
        assert bytes([0x90, 40, 95]) in smf   # Channel 1 (0x90) for melodic bass
