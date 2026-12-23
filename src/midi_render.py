"""Optional offline FluidSynth MIDI-to-WAV renderer (fails closed when absent)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import subprocess


class RenderError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _find_soundfont(app_dir: Path) -> Path | None:
    env_sf = os.environ.get("ROCKO_DAW_SOUNDFONT", "").strip()
    if env_sf and Path(env_sf).is_file():
        return Path(env_sf)
    candidates = [
        app_dir / "data" / "soundfonts",
        Path("/usr/share/sounds/sf2"),
        Path("/usr/share/soundfonts"),
    ]
    for root in candidates:
        if root.is_dir():
            for ext in ("*.sf2", "*.sf3"):
                hits = sorted(root.glob(ext))
                if hits:
                    return hits[0]
    return None


def render(app_dir: Path, project_id: str, revision: int, midi_bytes: bytes) -> dict:
    fs = shutil.which("fluidsynth")
    if not fs:
        raise RenderError(
            "fluidsynth.absent",
            "FluidSynth CLI is not installed. Install optional fluidsynth + a .sf2 SoundFont to render WAV offline.",
        )
    sf = _find_soundfont(app_dir)
    if sf is None:
        raise RenderError(
            "fluidsynth.soundfont_missing",
            "No .sf2/.sf3 SoundFont found under data/soundfonts/ or /usr/share/sounds/sf2/.",
        )
    renders_dir = app_dir / "data" / "renders"
    renders_dir.mkdir(parents=True, exist_ok=True)
    mid_path = renders_dir / f"{project_id}-r{revision}.mid"
    wav_path = renders_dir / f"{project_id}-r{revision}.wav"
    mid_path.write_bytes(midi_bytes)
    try:
        proc = subprocess.run(
            [fs, "-ni", "-F", str(wav_path), "-r", "44100", str(sf), str(mid_path)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0 or not wav_path.is_file():
            raise RenderError(
                "fluidsynth.failed",
                f"FluidSynth failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()[:240]}",
            )
    finally:
        mid_path.unlink(missing_ok=True)
    digest = hashlib.sha256(wav_path.read_bytes()).hexdigest()
    return {
        "relative_path": wav_path.relative_to(app_dir).as_posix(),
        "sha256": digest,
        "bytes": wav_path.stat().st_size,
    }
