"""ACE Music V1 Flash song-plan builder and runtime probe for rocko-daw.

Supports both:
- `gguf` backend (`ace-flash-gguf` pack): lightweight C++ / audio.cpp GGUF
  (`flash-q4`, `flash-q8`, `flash-f16`) with zero PyTorch duplication.
- `pytorch` backend (`ace-flash-studio` pack): isolated runtime on E: for
  full PyTorch/vLLM features (ABC score/chord edits, retakes, LoRA) until
  Agent Rocko's shared Python graph upgrades to torch>=2.14 / transformers>=5.20.

Read-only planner: never downloads models or starts background servers.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil

UPSTREAM_REPO = "https://github.com/ACE-Music/ACE-Music-V1-Flash"
HF_MODEL_REPO = "ACE-Music/ACE-Music-V1-Flash"
BACKENDS = ("gguf", "pytorch")
QUANTS = ("flash-q4", "flash-q8", "flash-f16")
DEFAULT_API_URL = "http://127.0.0.1:23765"


class AceFlashError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def detect_runtime(app_folder: Path) -> dict:
    """Detect local acemusic binary without executing external downloads."""
    candidates = [
        app_folder / "data" / "runtime" / "ace-music-v1-flash" / "bin" / "acemusic",
        app_folder / "data" / "runtime" / "ace-music-v1-flash" / "Scripts" / "acemusic.exe",
    ]
    for cand in candidates:
        if cand.is_file():
            return {"detected": True, "source": "app_runtime", "binary": str(cand)}
    found = shutil.which("acemusic")
    if found:
        return {"detected": True, "source": "path", "binary": found}
    return {"detected": False, "source": "none", "binary": ""}


def build_plan(project: dict, args: dict, app_folder: Path) -> dict:
    description = str(args.get("description") or "").strip()
    if not 1 <= len(description) <= 1000:
        raise AceFlashError("ace_flash.bad_field", "description must be 1..1000 characters")

    backend = str(args.get("backend") or "gguf").strip().lower()
    if backend not in BACKENDS:
        raise AceFlashError("ace_flash.bad_field", f"backend must be one of {BACKENDS}")

    quant = str(args.get("quant") or "flash-q4").strip().lower()
    if quant not in QUANTS:
        raise AceFlashError("ace_flash.bad_field", f"quant must be one of {QUANTS}")

    lyrics = str(args.get("lyrics") or "").strip()
    if len(lyrics) > 8000:
        raise AceFlashError("ace_flash.bad_field", "lyrics exceeds 8000 characters")

    language = str(args.get("language") or "en").strip()[:24] or "en"
    key = str(args.get("key") or "C minor").strip()[:32] or "C minor"
    meter = str(args.get("meter") or "4/4").strip()[:16] or "4/4"
    abc_score = str(args.get("abc_score") or "").strip()
    if len(abc_score) > 8000:
        raise AceFlashError("ace_flash.bad_field", "abc_score exceeds 8000 characters")

    bpm = args.get("bpm", project.get("bpm", 120))
    if isinstance(bpm, bool) or not isinstance(bpm, int) or not 20 <= bpm <= 320:
        raise AceFlashError("ace_flash.bad_field", "bpm must be an integer 20..320")

    duration = args.get("duration_seconds", 60)
    if isinstance(duration, bool) or not isinstance(duration, int) or not 10 <= duration <= 360:
        raise AceFlashError("ace_flash.bad_field", "duration_seconds must be an integer 10..360")

    pack_id = "ace-flash-gguf" if backend == "gguf" else "ace-flash-studio"
    plan = {
        "schema": "acemusic.flash.plan.v1",
        "model": HF_MODEL_REPO,
        "upstream": UPSTREAM_REPO,
        "license": "Apache-2.0",
        "pack_id": pack_id,
        "backend": backend,
        "variant": quant if backend == "gguf" else "flash-bf16",
        "project_id": project["id"],
        "project_name": project["name"],
        "description": description,
        "lyrics": lyrics,
        "language": language,
        "tempo_bpm": bpm,
        "key": key,
        "meter": meter,
        "duration_seconds": duration,
        "abc_score": abc_score,
        "output_format": "flac",
        "service_url": DEFAULT_API_URL,
    }

    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in project["name"])[:48] or "track"
    variant = quant if backend == "gguf" else "flash"
    tag = hashlib.sha256(
        f"{description}|{lyrics}|{bpm}|{key}|{duration}|{variant}".encode("utf-8")
    ).hexdigest()[:8]
    out_file = f"data/renders/{safe_name}_{variant}_{duration}s_{bpm}bpm_{tag}.flac"
    cmd_parts = [
        "acemusic",
        "run",
        description,
        "--model",
        variant,
        "-o",
        out_file,
    ]
    if lyrics:
        cmd_parts.extend(["--lyrics-file", f"data/renders/{safe_name}_{tag}_lyrics.txt"])

    rt = detect_runtime(app_folder)
    storage_hint = str(app_folder / "data" / "runtime" / "ace-music-v1-flash")
    if backend == "gguf":
        install_note = (
            "Lightweight C++ / audio.cpp GGUF mode (zero PyTorch duplication, >=8 GB VRAM). "
            f"Store acemusic binary and GGUF weights under {storage_hint} (keep caches on E:, never C:)."
        )
    else:
        install_note = (
            "Full PyTorch/vLLM Studio mode requires torch>=2.14, transformers>=5.20, vllm>=0.34 "
            "(ahead of Agent Rocko's current shared Torch 2.13 / Transformers 5.15.1 graph). "
            f"Install in an isolated venv under {storage_hint} (keep caches on E:, never C:)."
        )

    return {
        "pack_id": pack_id,
        "backend": backend,
        "runtime_detected": bool(rt["detected"]),
        "runtime_binary": rt["binary"],
        "plan_json": json.dumps(plan, indent=2, sort_keys=True),
        "cli_command": " ".join(shlex.quote(part) for part in cmd_parts),
        "install_note": install_note,
        "storage_dir": os.fspath(storage_hint),
    }
