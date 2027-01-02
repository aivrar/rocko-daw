"""Real 1-click backend management and live execution for Rocko DAW v0.4.2.

Manages three opt-in audio backends strictly off the C: drive under data/runtime/:
1. `fluidsynth` (LGPL-2.1 + open GM SoundFont `.sf2`)
2. `overtone` (`fakerybakery/overtone`, Apache-2.0 — 48 kHz stereo mastering)
3. `ace_step` (ACE-Step 1.5 native local loopback / `acemusic` CLI bridge)
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timezone
try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows host fallback
    _fcntl = None  # type: ignore[assignment]
import hashlib
import hmac
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave

import ace_flash
import db
import midi_render

BACKEND_IDS = ("fluidsynth", "overtone", "ace_step", "groova_music")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_ACE_URL = ace_flash.DEFAULT_API_URL
DEFAULT_GROOVA_URL = "http://127.0.0.1:18420"
GROOVA_REPO_URL = "https://huggingface.co/inclusionAI/GroovaMusic"
GROOVA_LICENSE = "GroovaMusic Academic Research License (Non-Commercial Only)"
OVERTONE_REPO_URL = "https://github.com/fakerybakery/overtone.git"

MAX_SOUNDFONT_BYTES = 300 * 1024 * 1024
MIN_SOUNDFONT_BYTES = 1024
MAX_RECEIPT_BYTES = 16 * 1024
MAX_ACE_RESPONSE_BYTES = 128 * 1024 * 1024

ALLOWED_SOUNDFONT_HOSTS = frozenset({
    "raw.githubusercontent.com",
    "objects.githubusercontent.com",
    "github.com",
    "release-assets.githubusercontent.com",
    "ftp.osuosl.org",
})

SOUNDFONT_PRESETS: dict[str, dict[str, str]] = {
    "generaluser_gs": {
        "name": "GeneralUser GS",
        "filename": "GeneralUser-GS.sf2",
        "url": "https://raw.githubusercontent.com/mrbumpy409/GeneralUser-GS/main/GeneralUser-GS.sf2",
        "sha256": "9575028c7a1f589f5770fccc8cff2734566af40cd26ed836944e9a5152688cfe",
        "license": "GeneralUser GS License v2.0",
    },
    "timgm6mb": {
        "name": "TimGM6mb",
        "filename": "TimGM6mb.sf2",
        "url": "https://raw.githubusercontent.com/craffel/pretty-midi/main/pretty_midi/TimGM6mb.sf2",
        "sha256": "82475b91a76de15cb28a104707d3247ba932e228bada3f47bba63c6b31aaf7a1",
        "license": "GPL-2.0",
    },
    "musescore_general": {
        "name": "MuseScore General",
        "filename": "MuseScore_General.sf2",
        "url": "https://ftp.osuosl.org/pub/musescore/soundfont/MuseScore_General/MuseScore_General.sf2",
        "sha256": "ee51d2c4b1525e70f19a45909c4fd7a2e26d91d115fa89dbf5a6bc413d8b9bf3",
        "license": "MIT",
    },
}

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


def _validate_https_download_url(raw_url: str) -> str:
    """Enforce HTTPS-only downloads against the SoundFont host allowlist with no downgrade."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise BackendError("backend.unsafe_url", "Download URL is empty")
    parsed = urllib.parse.urlparse(raw_url.strip())
    if parsed.scheme != "https":
        raise BackendError(
            "backend.unsafe_url",
            f"Download URL must use https:// (got {parsed.scheme or 'none'})",
        )
    if parsed.username or parsed.password:
        raise BackendError("backend.unsafe_url", "Download URL must not contain credentials")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_SOUNDFONT_HOSTS:
        raise BackendError(
            "backend.unsafe_url",
            f"Download host {host!r} is not in the SoundFont allowlist",
        )
    return raw_url.strip()


class _StrictHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_https_download_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise BackendError(
            "ace_step.redirect_forbidden",
            f"ACE-Step loopback endpoint attempted forbidden HTTP {code} redirect",
        )


_SOUNDFONT_OPENER = urllib.request.build_opener(_StrictHttpsRedirectHandler())
_LOOPBACK_OPENER = urllib.request.build_opener(_NoRedirectHandler())


class BackendError(RuntimeError):
    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_c_drive_path(path_or_str: Path | str) -> bool:
    """Return True if path targets Windows C: drive or WSL /mnt/c mount."""
    raw = str(path_or_str).strip()
    if not raw:
        return False
    low = raw.lower()
    if low.startswith("c:"):
        return True
    norm_slash = low.replace("\\", "/")
    if norm_slash == "/mnt/c" or norm_slash.startswith("/mnt/c/"):
        return True
    p = Path(path_or_str)
    if p.drive.upper() == "C:":
        return True
    try:
        resolved = p.resolve(strict=False)
    except OSError:
        return True
    if resolved.drive.upper() == "C:":
        return True
    parts = resolved.parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1].lower() == "mnt" and parts[2].lower() == "c":
        return True
    return False


def assert_off_c_drive(path_or_str: Path | str, label: str = "path") -> None:
    if is_c_drive_path(path_or_str):
        raise BackendError(
            "backend.c_drive_forbidden",
            f"{label} must not be placed on the C: drive; keep Rocko DAW runtimes and outputs on portable storage",
        )


def _assert_no_symlinks(root: Path, target: Path, label: str = "path") -> None:
    """Ensure no component between root and target (inclusive) is a symlink and target stays within root."""
    root_abs = root.resolve()
    if root.is_symlink():
        raise BackendError("backend.symlink_forbidden", f"{label} root must not be a symlink")
    # Walk relative parts without calling resolve() first so symlink segments are caught directly.
    try:
        rel = target.relative_to(root)
    except ValueError:
        try:
            rel = target.relative_to(root_abs)
            cur = root_abs
        except ValueError:
            raise BackendError("backend.path_outside_root", f"{label} escapes allowed directory")
    else:
        cur = root
    for part in rel.parts:
        if part in ("", ".", ".."):
            raise BackendError("backend.invalid_path", f"{label} contains forbidden traversal segment")
        cur = cur / part
        if cur.is_symlink():
            raise BackendError("backend.symlink_forbidden", f"{label} must not traverse symlinks")
    resolved_target = target.resolve(strict=False)
    try:
        resolved_target.relative_to(root_abs)
    except ValueError:
        raise BackendError("backend.path_outside_root", f"{label} resolves outside allowed directory")
    assert_off_c_drive(resolved_target, label)


def _safe_rel_inside(base_dir: Path, rel_str: str, label: str = "path") -> Path:
    if not isinstance(rel_str, str) or not rel_str.strip() or "\x00" in rel_str:
        raise BackendError("backend.invalid_path", f"{label} must be a non-empty relative path")
    if is_c_drive_path(rel_str) or ":" in rel_str or "\\" in rel_str:
        raise BackendError("backend.invalid_path", f"{label} must use forward-slash relative paths off C:")
    p = PurePosixPath(rel_str)
    if p.is_absolute() or not p.parts or any(part in ("", ".", "..") for part in p.parts):
        raise BackendError("backend.invalid_path", f"{label} contains invalid traversal segments")
    target = base_dir.joinpath(*p.parts)
    _assert_no_symlinks(base_dir, target, label)
    return target


def resolve_project_audio_path(app_dir: Path, raw_path: str) -> Path:
    """Strictly contain an input audio path inside app_dir/data/ (no C:, no .., no symlinks)."""
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        raise BackendError("backend.invalid_path", "input_wav_path is required")
    cleaned = raw_path.strip()
    assert_off_c_drive(cleaned, "input_wav_path")

    # Reject raw traversal segments before any Path normalization.
    raw_segments = re.split(r"[\\/]+", cleaned)
    if any(seg == ".." for seg in raw_segments):
        raise BackendError("backend.invalid_path", "input_wav_path must not contain '..' traversal")

    app_root = app_dir.resolve()
    assert_off_c_drive(app_root, "app_dir")
    data_root = app_root / "data"
    if data_root.is_symlink():
        raise BackendError("backend.symlink_forbidden", "data directory must not be a symlink")

    cand_raw = Path(cleaned)
    if cand_raw.is_absolute():
        target = cand_raw
        _assert_no_symlinks(data_root, target, "input_wav_path")
    else:
        if ":" in cleaned:
            raise BackendError("backend.invalid_path", "Relative input_wav_path must not contain ':'")
        posix_rel = cleaned.replace("\\", "/")
        parts = [seg for seg in posix_rel.split("/") if seg and seg != "."]
        if not parts:
            raise BackendError("backend.invalid_path", "input_wav_path is empty")
        target = app_root.joinpath(*parts)
        _assert_no_symlinks(app_root, target, "input_wav_path")
        # Must reside inside app_dir/data/
        try:
            target.resolve(strict=False).relative_to(data_root.resolve())
        except ValueError:
            raise BackendError(
                "backend.path_outside_root",
                "input_wav_path must reside inside the DAW data/ directory",
            )
        _assert_no_symlinks(data_root, target, "input_wav_path")

    if not target.is_file():
        raise BackendError("backend.not_found", f"Audio file not found: {cleaned}")
    if target.suffix.lower() not in (".wav", ".flac"):
        raise BackendError("backend.bad_field", "input_wav_path must be a .wav or .flac file")
    if target.suffix.lower() == ".wav":
        inspect_wav_file(target)
    return target


def validate_loopback_url(raw_url: str) -> str:
    """Allow only local loopback HTTP URLs (prevents SSRF)."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise BackendError("ace_step.unsafe_url", "ACE-Step service URL is empty")
    text = raw_url.strip().rstrip("/")
    if any(ch.isspace() or ord(ch) < 32 for ch in text):
        raise BackendError("ace_step.unsafe_url", "ACE-Step service URL contains control/whitespace characters")
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme != "http":
        raise BackendError("ace_step.unsafe_url", "ACE-Step service URL must use http:// on loopback")
    if parsed.username or parsed.password:
        raise BackendError("ace_step.unsafe_url", "ACE-Step service URL must not contain credentials")
    host = (parsed.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise BackendError(
            "ace_step.unsafe_url",
            f"ACE-Step service URL host {host!r} is not loopback (allowed: 127.0.0.1, localhost, ::1)",
        )
    try:
        port = parsed.port
    except ValueError:
        raise BackendError("ace_step.unsafe_url", "ACE-Step service URL has an invalid port") from None
    if port is not None and not (1 <= port <= 65535):
        raise BackendError("ace_step.unsafe_url", "ACE-Step service URL port out of range")
    return text


def resolve_state_root(app_dir: Path) -> Path:
    data_dir = app_dir.resolve() / "data"
    env_root = os.environ.get("ROCKO_STATE_ROOT", "").strip()
    if env_root:
        return Path(env_root)
    return data_dir.parent.parent.parent


def _runtime_dir(app_dir: Path) -> Path:
    app_root = app_dir.resolve()
    assert_off_c_drive(app_root, "app_dir")
    rt = app_root / "data" / "runtime"
    if (app_root / "data").is_symlink() or rt.is_symlink():
        raise BackendError("backend.symlink_forbidden", "data/runtime must not be a symlink")
    return rt


def _resolve_shared_hf_home() -> tuple[Path | None, Path | None]:
    """Derive shared off-C: HF_HOME (and optional TORCH_HOME) from AR_MODEL_ROOT or existing HF_HOME."""
    ar_model_root = os.environ.get("AR_MODEL_ROOT", "").strip()
    if ar_model_root and not is_c_drive_path(ar_model_root) and ".." not in ar_model_root.replace("\\", "/").split("/"):
        root_path = Path(ar_model_root)
        if root_path.is_absolute() and not root_path.is_symlink():
            hf_dir = root_path / "hub"
            torch_dir = root_path / "torch"
            if not hf_dir.is_symlink() and not is_c_drive_path(hf_dir):
                safe_torch = torch_dir if (not torch_dir.is_symlink() and not is_c_drive_path(torch_dir)) else None
                return hf_dir, safe_torch

    existing_hf = os.environ.get("HF_HOME", "").strip()
    if existing_hf and not is_c_drive_path(existing_hf) and ".." not in existing_hf.replace("\\", "/").split("/"):
        hf_path = Path(existing_hf)
        if hf_path.is_absolute() and not hf_path.is_symlink():
            return hf_path, None
    return None, None


def runtime_tmp_env(
    app_dir: Path, *, extra_cache_dir: Path | None = None, create_dirs: bool = True,
) -> tuple[dict[str, str], Path]:
    """Return a clean subprocess env with TMP/TEMP/TMPDIR/PIP_CACHE_DIR strictly inside data/runtime/.tmp."""
    rt = _runtime_dir(app_dir)
    tmp_dir = rt / ".tmp"
    pip_cache = tmp_dir / "pip-cache"
    cache = extra_cache_dir if extra_cache_dir is not None else tmp_dir / "xdg-cache"
    for path in (pip_cache, cache):
        _assert_no_symlinks(app_dir.resolve(), path, "runtime cache")
        _assert_no_symlinks(rt, path, "runtime cache")
        if create_dirs:
            path.mkdir(parents=True, exist_ok=True)

    shared_hf, shared_torch = _resolve_shared_hf_home() if create_dirs else (None, None)

    def shared_or_local(shared: Path | None, fallback: Path) -> Path:
        if shared is not None:
            try:
                shared.mkdir(parents=True, exist_ok=True)
                return shared
            except OSError:
                pass
        return fallback

    hf_home = shared_or_local(shared_hf, cache)
    torch_home = shared_or_local(shared_torch, cache / "torch")
    paths = {
        "TMPDIR": tmp_dir, "TEMP": tmp_dir, "TMP": tmp_dir,
        "PIP_CACHE_DIR": pip_cache, "XDG_CACHE_HOME": cache,
        "TORCH_HOME": torch_home, "HF_HOME": hf_home,
        "HF_HUB_CACHE": hf_home / "hub", "HUGGINGFACE_HUB_CACHE": hf_home / "hub",
        "HF_XET_CACHE": hf_home / "xet",
        "TORCH_EXTENSIONS_DIR": tmp_dir / "torch-extensions", "TRITON_CACHE_DIR": tmp_dir / "triton",
        "CUDA_CACHE_PATH": tmp_dir / "cuda", "NUMBA_CACHE_DIR": tmp_dir / "numba",
        "MPLCONFIGDIR": tmp_dir / "mpl", "TORCHINDUCTOR_CACHE_DIR": tmp_dir / "inductor",
    }
    env = dict(os.environ)
    for key in ("PIP_TARGET", "PIP_PREFIX", "PIP_USER", "PIP_ROOT", "PYTHONUSERBASE", "CONDA_PREFIX", "FFREPORT"):
        env.pop(key, None)
    # Disable user and machine pip config files as well as any inherited override.
    env["PIP_CONFIG_FILE"] = os.devnull
    for key, path in paths.items():
        assert_off_c_drive(path, key)
        env[key] = str(path)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    return env, tmp_dir


def _read_json_receipt(path: Path) -> dict | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        raw = path.read_bytes()
        if len(raw) > MAX_RECEIPT_BYTES:
            return None
        doc = json.loads(raw.decode("utf-8"))
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def _write_json_atomic(path: Path, payload: dict) -> None:
    assert_off_c_drive(path, "receipt path")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp") as fh:
            tmp_path = Path(fh.name)
            fh.write((json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"))
        tmp_path.replace(path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def validate_sf2_file(path: Path) -> dict:
    """Validate SoundFont 2 RIFF/sfbk header, chunk size sanity, and SHA-256."""
    if not path.is_file() or path.is_symlink():
        raise BackendError("fluidsynth.invalid_soundfont", "SoundFont file is missing or is a symlink")
    size = path.stat().st_size
    if size < MIN_SOUNDFONT_BYTES or size > MAX_SOUNDFONT_BYTES:
        raise BackendError(
            "fluidsynth.invalid_soundfont",
            f"SoundFont size {size} bytes is outside valid bounds ({MIN_SOUNDFONT_BYTES}..{MAX_SOUNDFONT_BYTES})",
        )
    h = hashlib.sha256()
    with path.open("rb") as fh:
        header = fh.read(12)
        if len(header) < 12 or header[:4] != b"RIFF" or header[8:12] != b"sfbk":
            raise BackendError(
                "fluidsynth.invalid_soundfont",
                "Downloaded file failed RIFF/sfbk SoundFont header verification",
            )
        riff_size = int.from_bytes(header[4:8], "little")
        if riff_size < 4 or abs((riff_size + 8) - size) > 16:
            raise BackendError(
                "fluidsynth.invalid_soundfont",
                f"SoundFont RIFF chunk size mismatch (header={riff_size + 8}, actual={size})",
            )
        h.update(header)
        while True:
            chunk = fh.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return {"bytes": size, "sha256": h.hexdigest(), "riff_size": riff_size}


def _parse_wav_fmt_fallback(path: Path) -> tuple[int, int, int, int] | None:
    """Parse RIFF/WAVE fmt and data chunks for PCM/IEEE-float/extensible WAV files."""
    with path.open("rb") as fh:
        head = fh.read(12)
        if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            return None
        channels = sample_rate = bits_per_sample = data_bytes = 0
        while True:
            chunk_hdr = fh.read(8)
            if len(chunk_hdr) < 8:
                break
            cid = chunk_hdr[:4]
            csize = int.from_bytes(chunk_hdr[4:8], "little")
            if cid == b"fmt " and csize >= 16:
                fmt = fh.read(min(csize, 64))
                if len(fmt) >= 16:
                    channels = int.from_bytes(fmt[2:4], "little")
                    sample_rate = int.from_bytes(fmt[4:8], "little")
                    bits_per_sample = int.from_bytes(fmt[14:16], "little")
                rem = csize - len(fmt)
                if rem > 0:
                    fh.seek(rem, os.SEEK_CUR)
            elif cid == b"data":
                data_bytes = csize
                break
            else:
                fh.seek(csize, os.SEEK_CUR)
            if csize & 1:
                fh.seek(1, os.SEEK_CUR)
    sample_width = max(1, bits_per_sample // 8)
    frame_bytes = max(1, channels * sample_width)
    if sample_rate <= 0 or channels <= 0 or bits_per_sample <= 0 or data_bytes <= 0:
        return None
    return sample_rate, channels, sample_width, data_bytes // frame_bytes


def inspect_wav_file(path: Path) -> dict:
    """Verify RIFF/WAVE header, readable PCM parameters, non-zero frames, and SHA-256."""
    if not path.is_file() or path.is_symlink():
        raise BackendError("audio.invalid_wav", "WAV file is missing or is a symlink")
    size = path.stat().st_size
    if size <= 44:
        raise BackendError("audio.invalid_wav", "WAV file is empty or truncated")
    with path.open("rb") as fh:
        hdr = fh.read(12)
    if len(hdr) < 12 or hdr[:4] != b"RIFF" or hdr[8:12] != b"WAVE":
        raise BackendError("audio.invalid_wav", "Audio file failed RIFF/WAVE header verification")
    try:
        with wave.open(str(path), "rb") as wf:
            sample_rate = int(wf.getframerate())
            channels = int(wf.getnchannels())
            sample_width = int(wf.getsampwidth())
            nframes = int(wf.getnframes())
            if sample_rate <= 0 or channels <= 0 or sample_width <= 0 or nframes <= 0:
                raise BackendError("audio.invalid_wav", "WAV file contains zero audio frames")
            expected_frame_bytes = channels * sample_width
            remaining = nframes
            while remaining > 0:
                chunk_frames = min(remaining, 65536)
                pcm = wf.readframes(chunk_frames)
                if len(pcm) != chunk_frames * expected_frame_bytes:
                    raise BackendError("audio.invalid_wav", "WAV file PCM payload is truncated")
                remaining -= chunk_frames
    except BackendError:
        raise
    except wave.Error as exc:
        parsed = _parse_wav_fmt_fallback(path)
        if parsed is None:
            raise BackendError("audio.invalid_wav", f"Invalid WAV container: {exc}") from None
        sample_rate, channels, sample_width, nframes = parsed
        expected_min = 44 + nframes * channels * sample_width
        if size < expected_min:
            raise BackendError("audio.invalid_wav", "WAV file PCM payload is truncated")
    if sample_rate <= 0 or channels <= 0 or nframes <= 0:
        raise BackendError("audio.invalid_wav", "WAV file contains zero audio frames")
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return {
        "bytes": size,
        "sha256": h.hexdigest(),
        "sample_rate": sample_rate,
        "channels": channels,
        "sample_width": sample_width,
        "nframes": nframes,
        "duration_s": round(nframes / float(sample_rate), 3),
    }


def _venv_bin(venv_dir: Path, name: str) -> Path | None:
    candidates = [
        venv_dir / "bin" / name,
        venv_dir / "Scripts" / f"{name}.exe",
        venv_dir / "Scripts" / name,
    ]
    for cand in candidates:
        if cand.is_file() and not cand.is_symlink():
            return cand
    return None


def _venv_python(venv_dir: Path) -> Path | None:
    candidates = [
        venv_dir / "bin" / "python",
        venv_dir / "bin" / "python3",
        venv_dir / "Scripts" / "python.exe",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


@contextmanager
def _backend_lock(app_dir: Path, backend: str):
    """Acquire a cross-process per-backend exclusive lock (POSIX fcntl / Windows msvcrt)."""
    rt = _runtime_dir(app_dir)
    locks_dir = rt / "_locks"
    _assert_no_symlinks(rt, locks_dir, "backend locks dir")
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_path = locks_dir / f"{backend}.lock"
    if lock_path.is_symlink():
        raise BackendError("backend.symlink_forbidden", f"Lock path {lock_path} must not be a symlink")
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if _fcntl is not None:
            _fcntl.flock(fd, _fcntl.LOCK_EX)
            try:
                yield lock_path
            finally:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
        else:
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            try:
                yield lock_path
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


def _scan_tree_no_symlinks(root: Path, label: str = "cloned repository") -> None:
    """Reject any symbolic links anywhere under root."""
    if root.is_symlink():
        raise BackendError("backend.symlink_forbidden", f"{label} root must not be a symlink")
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        cur_path = Path(current)
        for name in (*dirnames, *filenames):
            entry = cur_path / name
            if entry.is_symlink():
                raise BackendError(
                    "backend.symlink_forbidden",
                    f"{label} contains forbidden symbolic link: {entry.relative_to(root).as_posix()}",
                )


def _swap_dir_with_backup(target_dir: Path, staged_dir: Path) -> None:
    """Atomically replace target_dir with staged_dir, restoring backup on swap failure."""
    backup_dir: Path | None = None
    if target_dir.exists():
        backup_dir = target_dir.parent / f"{target_dir.name}_backup_{os.getpid()}_{time.time_ns()}"
        target_dir.rename(backup_dir)
    try:
        staged_dir.rename(target_dir)
    except Exception:
        if backup_dir is not None and backup_dir.exists() and not target_dir.exists():
            backup_dir.rename(target_dir)
        raise
    else:
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)


def _probe_ace_http(base_url: str, timeout: float = 1.2) -> tuple[bool, str]:
    """Quick read-only probe of a local loopback ACE-Step / Omni service (no redirects)."""
    try:
        clean = validate_loopback_url(base_url)
    except BackendError as exc:
        return False, str(exc)
    deadline = time.monotonic() + max(0.5, float(timeout) * 2.0)
    for path in ("/ace_step/state", "/health", "/v1/models", "/"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, f"Probe timed out at {clean}"
        req = urllib.request.Request(
            f"{clean}{path}",
            method="GET",
            headers={"User-Agent": "rocko-daw/0.4.4", "Accept": "application/json"},
        )
        try:
            with _LOOPBACK_OPENER.open(req, timeout=min(timeout, remaining)) as resp:
                if 200 <= resp.status < 300:
                    return True, f"HTTP {resp.status} at {clean}{path}"
        except BackendError as exc:
            return False, str(exc)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return False, f"HTTP {exc.code} at {clean}{path}"
            continue
        except (urllib.error.URLError, TimeoutError, OSError):
            return False, f"Unreachable at {clean}"
    return False, f"No ACE-Step endpoint responded at {clean}"


def detect_fluidsynth(app_dir: Path) -> dict:
    app_root = app_dir.resolve()
    sf_dir = app_root / "data" / "runtime" / "soundfonts"
    receipt = _read_json_receipt(sf_dir / "install.json")
    fs_bin = shutil.which("fluidsynth") or ""

    managed_sf: Path | None = None
    if receipt and isinstance(receipt.get("soundfont_file"), str):
        try:
            cand = _safe_rel_inside(sf_dir, receipt["soundfont_file"], "soundfont_file")
            if cand.is_file():
                validate_sf2_file(cand)
                managed_sf = cand
        except BackendError:
            managed_sf = None
    if managed_sf is None and sf_dir.is_dir() and not sf_dir.is_symlink():
        for cand in sorted(sf_dir.glob("*.sf2")):
            if not cand.is_symlink() and cand.is_file():
                try:
                    validate_sf2_file(cand)
                    managed_sf = cand
                    break
                except BackendError:
                    continue

    discovered_sf = managed_sf or midi_render._find_soundfont(app_root)
    managed = managed_sf is not None and receipt is not None
    if managed_sf is not None:
        source = "app_runtime"
    elif discovered_sf is not None:
        source = "system_path"
    else:
        source = "none"

    installed = discovered_sf is not None
    ready = bool(fs_bin and discovered_sf is not None)
    if ready:
        details = f"FluidSynth CLI and SoundFont ready ({discovered_sf.name})."
    elif discovered_sf is not None and not fs_bin:
        details = (
            f"SoundFont ready ({discovered_sf.name}), but 'fluidsynth' CLI is not on PATH. "
            "Install fluidsynth (e.g. apt install fluidsynth) or use midi_render engine='auto'/'builtin'."
        )
    elif fs_bin and discovered_sf is None:
        details = "FluidSynth CLI detected, but no GM SoundFont (.sf2) is installed yet. Click Install to download one."
    else:
        details = "Not installed. Click Install to download an open GM SoundFont (.sf2) into data/runtime/soundfonts/."

    return {
        "backend": "fluidsynth",
        "name": "FluidSynth + GM SoundFont",
        "license": str((receipt or {}).get("license") or "LGPL-2.1 + GeneralUser GS v2.0"),
        "upstream_url": str((receipt or {}).get("soundfont_url") or SOUNDFONT_PRESETS["generaluser_gs"]["url"]),
        "installed": installed,
        "ready": ready,
        "source": source,
        "managed": managed,
        "install_dir": str(sf_dir),
        "binary_path": fs_bin,
        "soundfont_path": str(discovered_sf) if discovered_sf else "",
        "service_url": "",
        "version": str((receipt or {}).get("preset") or ""),
        "details": details,
    }


def _is_windows() -> bool:
    return os.name == "nt"


def _detect_overtone_in_dir(base_dir: Path, source: str, *, require_pack_id: str | None = None) -> dict | None:
    if is_c_drive_path(base_dir) or not base_dir.is_dir() or base_dir.is_symlink():
        return None
    receipt = _read_json_receipt(base_dir / "install.json")
    if receipt is None:
        return None
    if require_pack_id is not None:
        if receipt.get("pack_id") != require_pack_id or receipt.get("schema_version") != 1:
            return None
        payload = receipt.get("payload")
        if not isinstance(payload, str):
            return None
        try:
            payload_path = _safe_rel_inside(base_dir, payload, "core pack payload")
        except BackendError:
            return None
        if not payload_path.is_file() or payload_path.stat().st_size == 0:
            return None
    else:
        payload_path = None

    cli_path: Path | None = None
    py_path: Path | None = None

    for key in ("cli_path",):
        val = receipt.get(key)
        if isinstance(val, str) and val.strip():
            cand = Path(val)
            if not is_c_drive_path(cand) and cand.is_file() and not cand.is_symlink():
                try:
                    cand.resolve().relative_to(base_dir.resolve())
                    cli_path = cand
                except ValueError:
                    pass

    for key in ("venv_python",):
        val = receipt.get(key)
        if isinstance(val, str) and val.strip():
            cand = Path(val)
            if not is_c_drive_path(cand) and cand.is_file():
                try:
                    cand.parent.resolve().relative_to(base_dir.resolve())
                    py_path = cand
                except ValueError:
                    pass

    for venv_name in (".venv", "venv"):
        vdir = base_dir / venv_name
        if vdir.is_dir() and not vdir.is_symlink():
            if cli_path is None:
                cli_path = _venv_bin(vdir, "overtone")
            if py_path is None:
                py_path = _venv_python(vdir)

    if cli_path is None:
        is_win = _is_windows()
        fallback_rels = (
            ("Scripts/overtone.exe", "bin/overtone.exe", "bin/overtone.cmd", "bin/overtone.bat", "overtone.exe", "overtone.cmd", "overtone.bat")
            if is_win
            else ("bin/overtone", "Scripts/overtone.exe", "overtone")
        )
        for rel in fallback_rels:
            cand = base_dir / rel
            if cand.is_file() and not cand.is_symlink():
                cli_path = cand
                break

    if cli_path is None and payload_path is not None:
        if _is_windows():
            if payload_path.suffix.lower() in (".exe", ".cmd", ".bat"):
                cli_path = payload_path
        elif payload_path.name.lower() in ("overtone", "overtone.exe") or os.access(payload_path, os.X_OK):
            cli_path = payload_path

    ready = bool(cli_path or py_path)
    binary_str = str(cli_path or py_path or "")
    commit = str(receipt.get("commit") or "")
    details = (
        f"Overtone 48 kHz ready via {source.replace('_', ' ')} ({binary_str})."
        if ready
        else f"Overtone receipt detected via {source.replace('_', ' ')}, but no runnable CLI/venv python was found."
    )
    return {
        "backend": "overtone",
        "name": "Overtone 48 kHz Mastering",
        "license": "Apache-2.0",
        "upstream_url": OVERTONE_REPO_URL,
        "installed": True,
        "ready": ready,
        "source": source,
        "managed": source == "app_runtime",
        "install_dir": str(base_dir),
        "binary_path": binary_str,
        "venv_python": str(py_path) if py_path else "",
        "cli_path": str(cli_path) if cli_path else "",
        "soundfont_path": "",
        "service_url": "",
        "version": commit[:12] if commit else str(receipt.get("version") or "0.1.0"),
        "details": details,
    }


def detect_overtone(app_dir: Path) -> dict:
    app_root = app_dir.resolve()
    state_root = resolve_state_root(app_root)
    core_pack_dir = state_root / "optional_ecosystem_packs" / "audio.overtone"
    core_hit = _detect_overtone_in_dir(core_pack_dir, "core_pack", require_pack_id="audio.overtone")
    if core_hit is not None:
        return core_hit

    local_dir = app_root / "data" / "runtime" / "overtone"
    local_hit = _detect_overtone_in_dir(local_dir, "app_runtime")
    if local_hit is not None:
        return local_hit

    sys_bin = shutil.which("overtone") or ""
    if sys_bin:
        return {
            "backend": "overtone",
            "name": "Overtone 48 kHz Mastering",
            "license": "Apache-2.0",
            "upstream_url": OVERTONE_REPO_URL,
            "installed": True,
            "ready": True,
            "source": "system_path",
            "managed": False,
            "install_dir": str(local_dir),
            "binary_path": sys_bin,
            "venv_python": "",
            "cli_path": sys_bin,
            "soundfont_path": "",
            "service_url": "",
            "version": "system",
            "details": f"Overtone CLI detected on PATH ({sys_bin}).",
        }

    return {
        "backend": "overtone",
        "name": "Overtone 48 kHz Mastering",
        "license": "Apache-2.0",
        "upstream_url": OVERTONE_REPO_URL,
        "installed": False,
        "ready": False,
        "source": "none",
        "managed": False,
        "install_dir": str(local_dir),
        "binary_path": "",
        "venv_python": "",
        "cli_path": "",
        "soundfont_path": "",
        "service_url": "",
        "version": "",
        "details": "Not installed. Click Install to clone fakerybakery/overtone (Apache-2.0) into an isolated venv under data/runtime/overtone/.",
    }


def _ace_candidate_urls(app_dir: Path) -> list[str]:
    urls: list[str] = []
    env_ace = os.environ.get("ROCKO_ACE_URL", "").strip()
    if env_ace:
        urls.append(env_ace)
    receipt = _read_json_receipt(app_dir.resolve() / "data" / "runtime" / "ace_step" / "install.json")
    if receipt and isinstance(receipt.get("service_url"), str) and receipt["service_url"].strip():
        urls.append(receipt["service_url"].strip())
    env_omni = os.environ.get("ROCKO_OMNI_URL", "").strip()
    if env_omni:
        urls.append(env_omni)
    urls.append(DEFAULT_ACE_URL)
    deduped: list[str] = []
    for u in urls:
        clean = u.rstrip("/")
        if clean not in deduped:
            deduped.append(clean)
    return deduped


def _detect_local_omni_ace_step(state_root: Path) -> tuple[str, str]:
    """Detect Agent Rocko's installed Omni ACE-Step 1.5 GPU runtime (read-only, off C:)."""
    try:
        sel_file = state_root / "components" / "runtime" / ".python-env" / "selected.json"
        omni_srv = Path("/opt/app/engines/omni/server/ace_step_loaders.py")
        ckpt_dir = state_root / "models" / "ace_step" / "checkpoints"
        if not (sel_file.is_file() and omni_srv.is_file() and ckpt_dir.is_dir()):
            return "", ""
        sel = json.loads(sel_file.read_text(encoding="utf-8"))
        env_id = str(sel.get("environment") or "").strip()
        if not env_id or "/" in env_id or "\\" in env_id or ".." in env_id:
            return "", ""
        py_bin = state_root / "components" / "runtime" / ".python-env" / env_id / "bin" / "python"
        if not py_bin.is_file() or is_c_drive_path(py_bin):
            return "", ""
        return str(py_bin), str(omni_srv.parent)
    except Exception:
        return "", ""


def detect_ace_step(app_dir: Path, *, probe_network: bool = True) -> dict:
    app_root = app_dir.resolve()
    state_root = resolve_state_root(app_root)
    ace_dir = app_root / "data" / "runtime" / "ace_step"
    receipt = _read_json_receipt(ace_dir / "install.json")
    rt_cli = ace_flash.detect_runtime(app_root)
    cli_bin = str(rt_cli.get("binary") or "")
    omni_py, omni_srv_dir = _detect_local_omni_ace_step(state_root)

    live_url = ""
    probe_note = ""
    candidates = _ace_candidate_urls(app_root)
    primary_url = candidates[0] if candidates else DEFAULT_ACE_URL
    if probe_network:
        for cand in candidates:
            ok, msg = _probe_ace_http(cand, timeout=0.8)
            if ok:
                live_url = cand.rstrip("/")
                probe_note = msg
                break
            if not probe_note:
                probe_note = msg

    managed = receipt is not None
    if live_url:
        source = "local_service"
    elif cli_bin:
        source = "app_runtime" if rt_cli.get("source") == "app_runtime" else "system_path"
    elif omni_py:
        source = "core_pack"
    elif managed:
        source = "app_runtime"
    else:
        source = "none"

    ready = bool(live_url or cli_bin or omni_py)
    installed = bool(ready or managed)
    if live_url:
        details = f"Native ACE-Step local service live ({probe_note})."
    elif cli_bin:
        details = f"Local acemusic CLI ready ({cli_bin})."
    elif omni_py:
        details = f"ACE-Step 1.5 + 5Hz LM ready via Agent Rocko Omni local GPU runtime ({omni_srv_dir})."
    elif managed:
        details = (
            f"Bridge configured for {primary_url}, but no ACE-Step service is currently running ({probe_note}). "
            "Start Agent Rocko's native ACE-Step 1.5 worker or set ROCKO_ACE_URL."
        )
    else:
        details = (
            f"No live ACE-Step service detected ({probe_note or primary_url}) and no acemusic CLI installed. "
            "Click Install to register the native bridge or start Agent Rocko's ACE-Step 1.5 worker."
        )

    return {
        "backend": "ace_step",
        "name": "ACE-Step 1.5 Native Bridge",
        "license": "Apache-2.0",
        "upstream_url": f"https://huggingface.co/{ace_flash.HF_MODEL_REPO}",
        "installed": installed,
        "ready": ready,
        "source": source,
        "managed": managed,
        "install_dir": str(ace_dir),
        "binary_path": cli_bin or omni_py,
        "soundfont_path": "",
        "service_url": live_url or primary_url,
        "version": "1.5" if ready else "",
        "details": details,
    }


def _public_status_entry(entry: dict) -> dict:
    keys = (
        "backend",
        "name",
        "license",
        "upstream_url",
        "installed",
        "ready",
        "source",
        "managed",
        "install_dir",
        "binary_path",
        "soundfont_path",
        "service_url",
        "version",
        "details",
    )
    return {k: entry.get(k, "") for k in keys}


def backend_status(app_dir: Path, backend: str | None = None) -> dict:
    app_root = app_dir.resolve()
    data_dir = app_root / "data"
    state_root = resolve_state_root(app_root)
    if backend is not None:
        if backend not in BACKEND_IDS:
            raise BackendError("backend.bad_field", f"backend must be one of {BACKEND_IDS}")
        targets = (backend,)
    else:
        targets = BACKEND_IDS

    detectors = {
        "fluidsynth": detect_fluidsynth,
        "overtone": detect_overtone,
        "ace_step": detect_ace_step,
        "groova_music": detect_groova_music,
    }
    items = [_public_status_entry(detectors[name](app_root)) for name in targets]
    return {
        "data_dir": str(data_dir),
        "runtime_dir": str(data_dir / "runtime"),
        "state_root": str(state_root),
        "backends": items,
    }


def _download_file(url: str, dest: Path, *, max_bytes: int, timeout_seconds: int) -> None:
    clean_url = _validate_https_download_url(url)
    req = urllib.request.Request(clean_url, headers={"User-Agent": "rocko-daw/0.4.4"})
    total = 0
    try:
        with _SOUNDFONT_OPENER.open(req, timeout=timeout_seconds) as resp:
            _validate_https_download_url(resp.geturl())
            with dest.open("wb") as out:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise BackendError(
                            "fluidsynth.download_too_large",
                            f"Download exceeded maximum allowed size ({max_bytes} bytes)",
                        )
                    out.write(chunk)
    except BackendError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise BackendError("fluidsynth.download_failed", f"Failed to download SoundFont: {exc}") from None


def _install_fluidsynth(
    app_dir: Path,
    *,
    preset: str = "generaluser_gs",
    force: bool = False,
    timeout_seconds: int = 300,
) -> dict:
    if preset not in SOUNDFONT_PRESETS:
        raise BackendError(
            "backend.bad_field",
            f"soundfont_preset must be one of {sorted(SOUNDFONT_PRESETS)}",
        )
    spec = SOUNDFONT_PRESETS[preset]
    rt = _runtime_dir(app_dir)
    sf_dir = rt / "soundfonts"
    sf_dir.mkdir(parents=True, exist_ok=True)
    _assert_no_symlinks(rt, sf_dir, "soundfonts dir")

    fs_bin = shutil.which("fluidsynth") or ""
    target_sf = sf_dir / spec["filename"]
    receipt_path = sf_dir / "install.json"

    expected_sha = spec.get("sha256", "")
    if not force and target_sf.is_file() and not target_sf.is_symlink() and receipt_path.is_file():
        try:
            info = validate_sf2_file(target_sf)
            if not expected_sha or not hmac.compare_digest(info["sha256"].lower(), expected_sha.lower()):
                raise BackendError("fluidsynth.sha256_mismatch", "Cached SoundFont failed SHA-256 verification")
            st = detect_fluidsynth(app_dir)
            return {
                "backend": "fluidsynth",
                "installed": True,
                "already_installed": True,
                "reused": True,
                "ready": st["ready"],
                "managed": True,
                "source": "app_runtime",
                "install_dir": str(sf_dir),
                "binary_path": fs_bin,
                "soundfont_path": str(target_sf),
                "sha256": info["sha256"],
                "bytes": info["bytes"],
                "license": f"LGPL-2.1 + {spec['license']}",
                "details": st["details"],
            }
        except BackendError:
            pass

    _, tmp_dir = runtime_tmp_env(app_dir)
    staging = None
    try:
        with tempfile.NamedTemporaryFile(dir=tmp_dir, delete=False, suffix=".sf2.part") as fh:
            staging = Path(fh.name)
        _download_file(spec["url"], staging, max_bytes=MAX_SOUNDFONT_BYTES, timeout_seconds=timeout_seconds)
        info = validate_sf2_file(staging)
        if not expected_sha or not hmac.compare_digest(info["sha256"].lower(), expected_sha.lower()):
            raise BackendError(
                "fluidsynth.sha256_mismatch",
                f"Downloaded SoundFont {spec['filename']} failed pinned SHA-256 verification",
            )
        staging.replace(target_sf)
        staging = None
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)

    receipt = {
        "schema_version": 1,
        "backend": "fluidsynth",
        "preset": preset,
        "soundfont_name": spec["name"],
        "soundfont_file": spec["filename"],
        "soundfont_url": spec["url"],
        "license": f"LGPL-2.1 + {spec['license']}",
        "bytes": info["bytes"],
        "sha256": info["sha256"],
        "cli_binary": fs_bin,
        "installed_at": _utc_now(),
    }
    _write_json_atomic(receipt_path, receipt)
    st = detect_fluidsynth(app_dir)
    return {
        "backend": "fluidsynth",
        "installed": True,
        "already_installed": False,
        "reused": False,
        "ready": st["ready"],
        "managed": True,
        "source": "app_runtime",
        "install_dir": str(sf_dir),
        "binary_path": fs_bin,
        "soundfont_path": str(target_sf),
        "sha256": info["sha256"],
        "bytes": info["bytes"],
        "license": receipt["license"],
        "details": st["details"],
    }


def _install_overtone(app_dir: Path, *, force: bool = False, timeout_seconds: int = 420) -> dict:
    current = detect_overtone(app_dir)
    if not force and current["ready"] and current["source"] in ("core_pack", "app_runtime"):
        return {
            "backend": "overtone",
            "installed": True,
            "already_installed": True,
            "reused": current["source"] == "core_pack",
            "ready": True,
            "managed": current["managed"],
            "source": current["source"],
            "install_dir": current["install_dir"],
            "binary_path": current["binary_path"],
            "soundfont_path": "",
            "sha256": "",
            "bytes": 0,
            "license": "Apache-2.0",
            "details": current["details"],
        }

    rt = _runtime_dir(app_dir)
    rt.mkdir(parents=True, exist_ok=True)
    ot_dir = rt / "overtone"
    if ot_dir.is_symlink():
        raise BackendError("backend.symlink_forbidden", "overtone dir must not be a symlink")

    git_bin = shutil.which("git")
    if not git_bin:
        raise BackendError("overtone.git_missing", "git CLI is required to install fakerybakery/overtone")

    staging_dir = rt / f"overtone_staging_{os.getpid()}_{time.time_ns()}"
    staged_src = staging_dir / "src"
    staged_venv = staging_dir / "venv"
    staged_cache = staging_dir / "cache"

    try:
        staging_dir.mkdir(parents=True, exist_ok=False)
        env, tmp_dir = runtime_tmp_env(app_dir, extra_cache_dir=staged_cache)
        env["GIT_TERMINAL_PROMPT"] = "0"
        pip_cache = tmp_dir / "pip-cache"

        clone = subprocess.run(
            [git_bin, "clone", "-c", "core.symlinks=false", "--depth", "1", OVERTONE_REPO_URL, str(staged_src)],
            env=env,
            capture_output=True,
            text=True,
            timeout=min(timeout_seconds, 180),
            check=False,
        )
        if clone.returncode != 0:
            raise BackendError(
                "overtone.clone_failed",
                f"git clone failed ({clone.returncode}): {(clone.stderr or clone.stdout).strip()[:240]}",
            )

        commit = ""
        rev_proc = subprocess.run(
            [git_bin, "-C", str(staged_src), "rev-parse", "HEAD"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if rev_proc.returncode == 0:
            commit = rev_proc.stdout.strip()[:40]

        _scan_tree_no_symlinks(staged_src, "overtone repository")

        # Note: --system-site-packages is intentionally retained so Overtone can reuse
        # preinstalled GPU PyTorch/CUDA wheels without duplicating multi-GB binaries.
        mk_venv = subprocess.run(
            [sys.executable, "-m", "venv", "--system-site-packages", str(staged_venv)],
            env=env,
            capture_output=True,
            text=True,
            timeout=min(timeout_seconds, 120),
            check=False,
        )
        if mk_venv.returncode != 0:
            raise BackendError(
                "overtone.venv_failed",
                f"venv creation failed ({mk_venv.returncode}): {(mk_venv.stderr or mk_venv.stdout).strip()[:240]}",
            )
        staged_py = _venv_python(staged_venv)
        if staged_py is None:
            raise BackendError("overtone.venv_failed", "Isolated venv Python executable was not created")

        pip_run = subprocess.run(
            [str(staged_py), "-m", "pip", "install", "--cache-dir", str(pip_cache), "--prefer-binary", str(staged_src)],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        if pip_run.returncode != 0:
            raise BackendError(
                "overtone.install_failed",
                f"pip install overtone failed ({pip_run.returncode}): {(pip_run.stderr or pip_run.stdout).strip()[:260]}",
            )

        verify = subprocess.run(
            [str(staged_py), "-c", "import overtone; print(getattr(overtone, '__file__', 'ok'))"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if verify.returncode != 0:
            raise BackendError(
                "overtone.verify_failed",
                f"Overtone import check failed ({verify.returncode}): {(verify.stderr or verify.stdout).strip()[:240]}",
            )

        # Rewrite POSIX text console script shebangs/trampolines from staging path to final path
        # (never mutates binary Windows .exe launchers; overtone_enhance invokes venv_python directly).
        final_src = ot_dir / "src"
        final_venv = ot_dir / "venv"
        staged_py_rel = staged_py.relative_to(staging_dir)
        final_py = ot_dir / staged_py_rel
        staged_cli = _venv_bin(staged_venv, "overtone")
        final_cli = (ot_dir / staged_cli.relative_to(staging_dir)) if staged_cli is not None else None
        old_py_bytes = str(staged_py).encode("utf-8")
        new_py_bytes = str(final_py).encode("utf-8")
        old_shebang = b"#!" + old_py_bytes
        new_shebang = b"#!" + new_py_bytes
        quoted_final = str(final_py).replace("'", "'\\''")
        sh_trampoline = f"#!/bin/sh\n'''exec' '{quoted_final}' \"$0\" \"$@\"\n' '''".encode("utf-8")
        use_trampoline = len(new_shebang) > 125 or any(ch.isspace() for ch in str(final_py))
        for script_dir in (staged_venv / "bin", staged_venv / "Scripts"):
            if script_dir.is_dir():
                for item in script_dir.iterdir():
                    if item.is_file() and not item.is_symlink() and item.suffix.lower() != ".exe":
                        try:
                            raw = item.read_bytes()
                            if b"\x00" in raw or old_py_bytes not in raw:
                                continue
                            if raw.startswith(old_shebang):
                                rest = raw[len(old_shebang):]
                                prefix = sh_trampoline if use_trampoline else new_shebang
                                item.write_bytes(prefix + rest)
                            elif raw.startswith(b"#!/bin/sh"):
                                item.write_bytes(raw.replace(old_py_bytes, new_py_bytes, 1))
                        except OSError:
                            pass

        receipt = {
            "schema_version": 1,
            "backend": "overtone",
            "license": "Apache-2.0",
            "upstream_url": OVERTONE_REPO_URL,
            "src_dir": str(final_src),
            "venv_dir": str(final_venv),
            "venv_python": str(final_py),
            "cli_path": str(final_cli) if final_cli else "",
            "commit": commit,
            "verified": True,
            "installed_at": _utc_now(),
        }
        _write_json_atomic(staging_dir / "install.json", receipt)
        _swap_dir_with_backup(ot_dir, staging_dir)
    finally:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)

    st = detect_overtone(app_dir)
    return {
        "backend": "overtone",
        "installed": True,
        "already_installed": False,
        "reused": False,
        "ready": st["ready"],
        "managed": True,
        "source": "app_runtime",
        "install_dir": str(ot_dir),
        "binary_path": st["binary_path"],
        "soundfont_path": "",
        "sha256": commit,
        "bytes": 0,
        "license": "Apache-2.0",
        "details": st["details"],
    }


def _groova_candidate_urls(app_dir: Path) -> list[str]:
    urls: list[str] = []
    env_groova = os.environ.get("ROCKO_GROOVA_URL", "").strip()
    if env_groova:
        urls.append(env_groova)
    receipt = _read_json_receipt(app_dir.resolve() / "data" / "runtime" / "groova_music" / "install.json")
    if receipt and isinstance(receipt.get("service_url"), str) and receipt["service_url"].strip():
        urls.append(receipt["service_url"].strip())
    urls.append(DEFAULT_GROOVA_URL)
    deduped: list[str] = []
    for u in urls:
        clean = u.rstrip("/")
        if clean not in deduped:
            deduped.append(clean)
    return deduped


def _groova_headers(*, json_body: bool = False) -> dict[str, str]:
    headers = {
        "User-Agent": "rocko-daw/0.4.5",
        "Accept": "application/json, audio/wav" if json_body else "application/json",
    }
    if json_body:
        headers["Content-Type"] = "application/json"
    return headers


def _probe_groova_http(base_url: str, timeout: float = 1.2) -> tuple[bool, str]:
    try:
        clean = validate_loopback_url(base_url)
    except BackendError as exc:
        return False, str(exc)
    req = urllib.request.Request(
        f"{clean}/health",
        method="GET",
        headers=_groova_headers(json_body=False),
    )
    try:
        with _LOOPBACK_OPENER.open(req, timeout=max(0.3, float(timeout))) as resp:
            if not (200 <= resp.status < 300):
                return False, f"HTTP {resp.status} at {clean}/health"
            raw = resp.read(64 * 1024)
            try:
                doc = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return False, f"Non-JSON health response at {clean}/health"
            if not isinstance(doc, dict):
                return False, f"Unexpected health payload at {clean}/health"
            identity = doc.get("model") or doc.get("engine_id")
            if identity != "groova_music":
                return False, f"Service at {clean}/health is {identity!r}, not 'groova_music'"
            if doc.get("status") not in ("ok", "ready", "idle"):
                return False, f"GroovaMusic service status is {doc.get('status')!r}"
            if doc.get("loaded") is not True:
                return False, f"GroovaMusic service at {clean}/health is running but weights are not loaded"
            return True, f"HTTP {resp.status} groova_music loaded at {clean}/health"
    except BackendError as exc:
        return False, str(exc)
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code} at {clean}/health"
    except (urllib.error.URLError, TimeoutError, OSError):
        return False, f"Unreachable at {clean}"


def detect_groova_music(app_dir: Path, *, probe_network: bool = True) -> dict:
    app_root = app_dir.resolve()
    gm_dir = app_root / "data" / "runtime" / "groova_music"
    receipt = _read_json_receipt(gm_dir / "install.json")
    candidates = _groova_candidate_urls(app_root)
    primary_url = candidates[0] if candidates else DEFAULT_GROOVA_URL

    live_url = ""
    probe_note = ""
    if probe_network:
        for cand in candidates:
            ok, msg = _probe_groova_http(cand, timeout=0.8)
            if ok:
                live_url = cand.rstrip("/")
                probe_note = msg
                break
            if not probe_note:
                probe_note = msg

    managed = receipt is not None
    if live_url:
        source = "local_service"
    elif managed:
        source = "app_runtime"
    else:
        source = "none"

    ready = bool(live_url)
    installed = bool(ready or managed)
    if live_url:
        details = f"External GroovaMusic 48 kHz HTTP bridge live ({probe_note}). Non-commercial academic research license."
    elif managed:
        details = (
            f"External GroovaMusic HTTP bridge configured for {primary_url}, but no compatible bridge is listening ({probe_note}). "
            "Start a local GroovaMusic HTTP bridge returning 48 kHz stereo WAV/audio_base64 and set ROCKO_GROOVA_URL "
            "(Agent Rocko's private omni.groova-music worker is invoked through Core omni.generate)."
        )
    else:
        details = (
            f"Opt-in external GroovaMusic 48 kHz HTTP bridge ({GROOVA_LICENSE}). "
            "No weights are bundled; run backend_install(backend='groova_music', accept_license=True) to register ROCKO_GROOVA_URL."
        )

    return {
        "backend": "groova_music",
        "name": "GroovaMusic 48 kHz Bridge (Non-Commercial)",
        "license": GROOVA_LICENSE,
        "upstream_url": GROOVA_REPO_URL,
        "installed": installed,
        "ready": ready,
        "source": source,
        "managed": managed,
        "install_dir": str(gm_dir),
        "binary_path": "",
        "soundfont_path": "",
        "service_url": live_url or primary_url,
        "version": "producer-48k" if ready else "",
        "details": details,
    }


def _install_groova_music(app_dir: Path, *, force: bool = False) -> dict:
    rt = _runtime_dir(app_dir)
    gm_dir = rt / "groova_music"
    gm_dir.mkdir(parents=True, exist_ok=True)
    _assert_no_symlinks(rt, gm_dir, "groova_music dir")

    raw_url = os.environ.get("ROCKO_GROOVA_URL", "").strip() or DEFAULT_GROOVA_URL
    service_url = validate_loopback_url(raw_url)
    st_before = detect_groova_music(app_dir, probe_network=True)
    already = bool(st_before["managed"] and not force)

    receipt = {
        "schema_version": 1,
        "backend": "groova_music",
        "license": GROOVA_LICENSE,
        "license_accepted": True,
        "non_commercial_only": True,
        "service_url": service_url,
        "bridge_configured": True,
        "installed_at": _utc_now(),
    }
    _write_json_atomic(gm_dir / "install.json", receipt)
    st = detect_groova_music(app_dir, probe_network=True)
    return {
        "backend": "groova_music",
        "installed": True,
        "already_installed": already,
        "reused": bool(st["ready"]),
        "ready": st["ready"],
        "managed": True,
        "source": st["source"],
        "install_dir": str(gm_dir),
        "binary_path": "",
        "soundfont_path": "",
        "sha256": "",
        "bytes": 0,
        "license": GROOVA_LICENSE,
        "details": st["details"],
    }


def _install_ace_step(app_dir: Path, *, force: bool = False) -> dict:
    rt = _runtime_dir(app_dir)
    ace_dir = rt / "ace_step"
    ace_dir.mkdir(parents=True, exist_ok=True)
    _assert_no_symlinks(rt, ace_dir, "ace_step dir")

    raw_url = os.environ.get("ROCKO_ACE_URL", "").strip() or DEFAULT_ACE_URL
    service_url = validate_loopback_url(raw_url)
    st_before = detect_ace_step(app_dir, probe_network=True)
    already = bool(st_before["managed"] and not force)

    receipt = {
        "schema_version": 1,
        "backend": "ace_step",
        "license": "Apache-2.0",
        "service_url": service_url,
        "cli_binary": st_before["binary_path"],
        "bridge_configured": True,
        "installed_at": _utc_now(),
    }
    _write_json_atomic(ace_dir / "install.json", receipt)
    st = detect_ace_step(app_dir, probe_network=True)
    return {
        "backend": "ace_step",
        "installed": True,
        "already_installed": already,
        "reused": bool(st["ready"]),
        "ready": st["ready"],
        "managed": True,
        "source": st["source"],
        "install_dir": str(ace_dir),
        "binary_path": st["binary_path"],
        "soundfont_path": "",
        "sha256": "",
        "bytes": 0,
        "license": "Apache-2.0",
        "details": st["details"],
    }


def backend_install(
    app_dir: Path,
    backend: str,
    *,
    accept_license: object = False,
    force: bool = False,
    soundfont_preset: str = "generaluser_gs",
    timeout_seconds: int = 300,
) -> dict:
    if backend not in BACKEND_IDS:
        raise BackendError("backend.bad_field", f"backend must be one of {BACKEND_IDS}")
    if accept_license is not True:
        raise BackendError(
            "backend.license_required",
            f"Explicit accept_license=true is required before installing backend {backend!r}",
        )
    if type(force) is not bool:
        raise BackendError("backend.bad_field", "force must be a boolean")
    if type(timeout_seconds) is not int or not (10 <= timeout_seconds <= 600):
        raise BackendError("backend.bad_field", "timeout_seconds must be an integer 10..600")
    assert_off_c_drive(app_dir, "app_dir")

    with _backend_lock(app_dir, backend):
        if backend == "fluidsynth":
            return _install_fluidsynth(
                app_dir, preset=soundfont_preset, force=force, timeout_seconds=timeout_seconds
            )
        if backend == "overtone":
            return _install_overtone(app_dir, force=force, timeout_seconds=timeout_seconds)
        if backend == "groova_music":
            return _install_groova_music(app_dir, force=force)
        return _install_ace_step(app_dir, force=force)


def backend_remove(app_dir: Path, backend: str) -> dict:
    if backend not in BACKEND_IDS:
        raise BackendError("backend.bad_field", f"backend must be one of {BACKEND_IDS}")
    rt = _runtime_dir(app_dir)
    sub_map = {
        "fluidsynth": "soundfonts",
        "overtone": "overtone",
        "ace_step": "ace_step",
        "groova_music": "groova_music",
    }
    with _backend_lock(app_dir, backend):
        target = rt / sub_map[backend]
        if target.is_symlink():
            raise BackendError("backend.symlink_forbidden", f"Managed runtime path {target} must not be a symlink")
        if not target.exists():
            after = backend_status(app_dir, backend)["backends"][0]
            return {
                "backend": backend,
                "removed": False,
                "removed_path": "",
                "still_available": bool(after["installed"]),
                "source_after": after["source"],
                "details": (
                    f"No app-managed {backend} runtime exists under data/runtime/. "
                    + (f"Still available via {after['source']}." if after["installed"] else "")
                ).strip(),
            }

        _assert_no_symlinks(rt, target, f"{backend} runtime dir")
        shutil.rmtree(target)
        after = backend_status(app_dir, backend)["backends"][0]
        return {
            "backend": backend,
            "removed": True,
            "removed_path": str(target),
            "still_available": bool(after["installed"]),
            "source_after": after["source"],
            "details": (
                f"Removed app-managed {backend} runtime."
                + (f" External {after['source']} installation remains untouched." if after["installed"] else "")
            ),
        }


def _sanitize_output_stem(raw: str | None, fallback: str) -> str:
    if raw is None or not str(raw).strip():
        return fallback
    val = str(raw).strip()
    if val.lower().endswith(".wav"):
        val = val[:-4]
    if not _SAFE_NAME_RE.fullmatch(val) or ".." in val or "/" in val or "\\" in val:
        raise BackendError(
            "backend.bad_field",
            "output_name must be 1..80 safe filename characters (alphanumeric, '.', '_', '-')",
        )
    return val


def overtone_enhance(con: sqlite3.Connection, project: dict, args: dict, app_dir: Path) -> dict:
    """Run installed Overtone CLI/venv module on a real project WAV and register the 48 kHz output."""
    pid = str(project["id"])
    app_root = app_dir.resolve()
    assert_off_c_drive(app_root, "app_dir")

    raw_input = args.get("input_wav_path")
    in_path = resolve_project_audio_path(app_root, str(raw_input or ""))

    model = str(args.get("model") or "base").strip().lower()
    if model not in ("base", "small"):
        raise BackendError("backend.bad_field", "model must be 'base' or 'small'")
    steps = args.get("steps", 2)
    if type(steps) is not int or not (1 <= steps <= 16):
        raise BackendError("backend.bad_field", "steps must be an integer 1..16")
    fp16 = args.get("fp16", False)
    if type(fp16) is not bool:
        raise BackendError("backend.bad_field", "fp16 must be a boolean")
    timeout_s = args.get("timeout_seconds", 240)
    if type(timeout_s) is not int or not (10 <= timeout_s <= 600):
        raise BackendError("backend.bad_field", "timeout_seconds must be an integer 10..600")

    default_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{in_path.stem}_overtone48k")[:72] or "overtone48k"
    out_stem = _sanitize_output_stem(args.get("output_name"), default_stem)

    ot = detect_overtone(app_root)
    if not ot["ready"]:
        raise BackendError(
            "overtone.runtime_unavailable",
            "Overtone is not installed. Run backend_install(backend='overtone', accept_license=True) "
            "or install Agent Rocko's optional audio.overtone pack first.",
        )

    project_key = hashlib.sha256(pid.encode("utf-8")).hexdigest()[:16]
    out_dir = app_root / "data" / "outputs" / "mastered" / project_key
    _assert_no_symlinks(app_root / "data", out_dir, "mastered output dir")
    out_dir.mkdir(parents=True, exist_ok=True)

    cache_dir = _runtime_dir(app_root) / "overtone" / "cache"
    env, tmp_dir = runtime_tmp_env(app_root, extra_cache_dir=cache_dir)

    cli_path = ot.get("cli_path") or ""
    venv_py = ot.get("venv_python") or ""
    staging = tmp_dir / f"overtone-{os.getpid()}-{time.time_ns()}.wav"

    if venv_py:
        cmd = [
            venv_py,
            "-c",
            "import sys; from overtone.cli import main; sys.exit(main())",
            str(in_path),
            str(staging),
            "--model",
            model,
            "--steps",
            str(steps),
        ]
    elif cli_path:
        cmd = [cli_path, str(in_path), str(staging), "--model", model, "--steps", str(steps)]
    else:
        raise BackendError("overtone.runtime_unavailable", "Overtone executable not found")
    if fp16:
        cmd.append("--fp16")

    try:
        try:
            proc = subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise BackendError(
                "overtone.timeout",
                f"Overtone mastering timed out after {timeout_s}s",
            ) from None
        if proc.returncode != 0 or not staging.is_file():
            msg = (proc.stderr or proc.stdout).strip()[:260]
            raise BackendError(
                "overtone.enhance_failed",
                f"Overtone failed (exit={proc.returncode}): {msg or 'no output WAV produced'}",
            )
        wav_info = inspect_wav_file(staging)
        out_path = out_dir / f"{out_stem}-{wav_info['sha256'][:12]}.wav"
        with _backend_lock(app_root, "overtone-publish"):
            _assert_no_symlinks(out_dir, out_path, "mastered WAV")
            if out_path.exists():
                with out_path.open("rb") as existing:
                    if hashlib.file_digest(existing, "sha256").hexdigest() != wav_info["sha256"]:
                        raise BackendError("overtone.output_conflict", "Existing mastered file has different content")
            else:
                staging.replace(out_path)
    finally:
        staging.unlink(missing_ok=True)

    rel_out = out_path.relative_to(app_root).as_posix()
    rel_in = in_path.relative_to(app_root).as_posix()
    aref_id = f"aref-ot-{wav_info['sha256'][:10]}"
    now = time.time_ns()
    with db.tx(con):
        row = con.execute("SELECT revision FROM daw_projects WHERE id=?", (pid,)).fetchone()
        if row is None:
            raise BackendError("daw.not_found", f"Project {pid!r} not found")
        new_rev = int(row["revision"]) + 1
        rec = {
            "id": aref_id,
            "name": f"{out_stem}.wav",
            "relative_path": rel_out,
            "input_path": rel_in,
            "sha256": wav_info["sha256"],
            "bytes": wav_info["bytes"],
            "sample_rate": wav_info["sample_rate"],
            "channels": wav_info["channels"],
            "sample_width": wav_info["sample_width"],
            "duration_s": wav_info["duration_s"],
            "source": "overtone",
            "model": model,
            "steps": steps,
        }
        con.execute(
            "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
            (pid, "audio_refs", aref_id, json.dumps(rec, separators=(",", ":"))),
        )
        con.execute(
            "UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?",
            (new_rev, now, pid),
        )
        db.bump(con, "overtone_enhance", now)

    return {
        "project_id": pid,
        "audio_ref_id": aref_id,
        "revision": new_rev,
        "relative_path": rel_out,
        "sha256": wav_info["sha256"],
        "bytes": wav_info["bytes"],
        "sample_rate": wav_info["sample_rate"],
        "channels": wav_info["channels"],
        "sample_width": wav_info["sample_width"],
        "duration_s": wav_info["duration_s"],
        "model": model,
        "source": ot["source"],
    }


def _extract_audio_bytes_from_http(resp, raw_body: bytes) -> bytes:
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "audio/wav" in ctype or "audio/x-wav" in ctype or raw_body[:4] == b"RIFF":
        return raw_body
    try:
        doc = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BackendError("ace_step.render_failed", f"ACE-Step returned non-WAV, non-JSON payload: {exc}") from None
    if not isinstance(doc, dict):
        raise BackendError("ace_step.render_failed", "ACE-Step returned unexpected JSON root")
    if doc.get("ok") is False:
        err = doc.get("error")
        msg = err.get("message") if isinstance(err, dict) else str(err or "ACE-Step returned failure")
        raise BackendError("ace_step.render_failed", str(msg)[:240])
    b64 = doc.get("audio_base64")
    if not b64 and isinstance(doc.get("result"), dict):
        b64 = doc["result"].get("audio_base64")
    if not b64 and isinstance(doc.get("audios"), list) and doc["audios"]:
        first = doc["audios"][0]
        if isinstance(first, dict):
            b64 = first.get("audio_base64")
    if not isinstance(b64, str) or not b64.strip():
        raise BackendError(
            "ace_step.render_failed",
            "ACE-Step response contained no audio_base64 or WAV payload",
        )
    try:
        return base64.b64decode(b64, validate=True)
    except Exception:
        raise BackendError("ace_step.render_failed", "ACE-Step returned invalid base64 audio") from None


ACE_TASKS = ("text2music", "cover", "repaint", "lego", "extract", "complete")
_ACE_BASE_TASKS = frozenset({"lego", "extract", "complete"})  # Only ACE-Step base checkpoints support these.
_ACE_TRACKS = ("vocals", "backing_vocals", "drums", "bass", "guitar", "keyboard",
               "percussion", "strings", "synth", "fx", "brass", "woodwinds")
_ACE_METERS = {"2/4": "2", "3/4": "3", "4/4": "4", "6/8": "6"}
_ACE_KEY_RE = re.compile(r"[A-Ga-g](?:#|b|♯|♭)?(?: ?(?:major|minor|maj|min|m))?\Z")
_ACE_CFG_SCALE = 4.0
MAX_ACE_SOURCE_BYTES = 128 * 1024 * 1024
_SHARED_STATE = Path("/var/lib/agent-rocko")
_ACE_BASE_INSTALL = 'instrument_action(action="install_pack", pack_id="ai-ace-base", accept_license=true)'


def _ace_base_checkpoint(app: Path) -> tuple[str, Path | None]:
    """Look for real weights in the DAW pack and the two Omni installation layouts."""
    import instrument_packs

    roots = []
    try:
        roots.append(instrument_packs.pack_storage_root(app) / "ai-ace-base")
    except (BackendError, OSError):
        pass
    roots.append(_SHARED_STATE / "models/daw/ai-ace-base")
    models = os.environ.get("AR_MODEL_ROOT", "").strip()
    for root in (Path(models) if models else None, resolve_state_root(app) / "models", _SHARED_STATE / "models"):
        if root:
            roots.append(root / "ace_step")
    for root in dict.fromkeys(roots):
        try:
            if not instrument_packs.checked_path(root).is_dir():
                continue
            for model in ("ace-base", "ace-xl-base"):
                name = model.replace("ace-", "acestep-v15-")
                dirs = [root / sub / key for sub in ("", "models", "checkpoints") for key in (name, model)]
                if root.name == "ai-ace-base" and model == "ace-base":
                    dirs.append(root)
                for folder in dirs:
                    if not instrument_packs.checked_path(folder).is_dir():
                        continue
                    for weights in folder.glob("*.safetensors"):
                        if instrument_packs.checked_path(weights).is_file():
                            return model, folder.absolute()
        except (BackendError, OSError):
            continue
    # A loopback service can own its own checkpoint outside this process's filesystem.
    return "ace-base", None


def _ace_base_missing() -> BackendError:
    return BackendError("ace.base_model_missing",
                        f"No ACE-Step base checkpoint or compatible local service. Install with {_ACE_BASE_INSTALL}")


def _ace_cli_edit_args(binary, env, deadline, options, source):
    """Only use a CLI for edits if its run command advertises the required switches."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    try:
        help_result = subprocess.run([binary, "run", "--help"], env=env, capture_output=True, text=True,
                                     timeout=min(5, remaining), check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    switches = set(re.findall(r"--[\w-]+", help_result.stdout or ""))
    if help_result.returncode or not {"--task-type", "--src-audio-path", "--track-name"} <= switches:
        return None
    args = ["--task-type", options["task_type"], "--src-audio-path", str(source), "--track-name", options["track_name"]]
    if "--checkpoint-path" in switches:
        args.extend(["--checkpoint-path", options["checkpoint_path"]])
    if "--cfg-scale" in switches and "cfg_scale" in options:
        args.extend(["--cfg-scale", str(options["cfg_scale"])])
    return args


def _ace_seconds(args: dict, name: str) -> float | None:
    value = args.get(name)
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 <= value <= 600:
        raise BackendError("backend.bad_field", f"{name} must be a number 0..600")
    return float(value)


def _ace_options(con: sqlite3.Connection, pid: str, args: dict, app_root: Path) -> tuple[dict, Path | None]:
    """Validate the musical and audio-editing options shared by every ACE-Step route."""
    task = args.get("task_type") or "text2music"
    if task not in ACE_TASKS:
        raise BackendError("backend.bad_field", f"task_type must be one of {', '.join(ACE_TASKS)}")
    options: dict = {"task_type": task}

    cfg_scale = args.get("cfg_scale")
    if cfg_scale is not None:
        if type(cfg_scale) not in (int, float) or not 0 <= cfg_scale <= 20:
            raise BackendError("backend.bad_field", "cfg_scale must be a number 0..20")
        options["cfg_scale"] = float(cfg_scale)
    elif task not in _ACE_BASE_TASKS:
        options["cfg_scale"] = _ACE_CFG_SCALE

    key = args.get("key")
    if key is not None:
        key = key.strip() if isinstance(key, str) else ""
        if not _ACE_KEY_RE.match(key):
            raise BackendError("backend.bad_field", "key must look like 'F minor', 'C# major' or 'Am'")
        options.update(key=key, keyscale=key)
    meter = args.get("time_signature")
    if meter is not None:
        meter = next((name for name, beats in _ACE_METERS.items() if str(meter).strip() in (name, beats)), None)
        if meter is None:
            raise BackendError("backend.bad_field", f"time_signature must be one of {', '.join(_ACE_METERS)}")
        options.update(time_signature=meter, timesignature=_ACE_METERS[meter])

    ref_id, raw_path = args.get("source_audio_ref_id"), args.get("src_audio_path")
    source = None
    if ref_id is not None and raw_path is not None:
        raise BackendError("backend.bad_field", "Provide source_audio_ref_id or src_audio_path, not both")
    if ref_id is not None:
        row = con.execute("SELECT record_json FROM daw_records WHERE project_id=? AND section='audio_refs' AND id=?",
                          (pid, str(ref_id))).fetchone()
        if row is None:
            raise BackendError("backend.not_found", f"Audio ref {str(ref_id)[:80]!r} not found in this project")
        raw_path = json.loads(row[0]).get("relative_path") or ""
    if raw_path is not None:
        source = resolve_project_audio_path(app_root, raw_path)
        if source.stat().st_size > MAX_ACE_SOURCE_BYTES:
            raise BackendError("backend.bad_field", "Source audio exceeds the 128 MiB limit")
    if (source is None) != (task == "text2music"):
        raise BackendError("backend.bad_field", "text2music takes no source audio" if source is not None else
                           f"task_type {task!r} requires source_audio_ref_id or src_audio_path")

    start, end = _ace_seconds(args, "repaint_start_s"), _ace_seconds(args, "repaint_end_s")
    if task == "repaint":
        start = start or 0.0
        if end is None or end <= start:
            raise BackendError("backend.bad_field", "repaint requires repaint_end_s greater than repaint_start_s")
        # The Omni worker reads mask_*_s; upstream ACE-Step servers read repaint_*.
        options.update(repaint_start=start, repaint_end=end, repaint_start_s=start, repaint_end_s=end,
                       mask_start_s=start, mask_end_s=end)
    elif start is not None or end is not None:
        raise BackendError("backend.bad_field", "repaint_start_s and repaint_end_s require task_type 'repaint'")

    names = args.get("track_name")
    if task in _ACE_BASE_TASKS:
        tracks = [item.strip().lower() for item in names.split(",")] if isinstance(names, str) else []
        if not tracks or any(item not in _ACE_TRACKS for item in tracks) or (task != "complete" and len(tracks) > 1):
            count = "one or more comma-separated names" if task == "complete" else "one name"
            raise BackendError("backend.bad_field", f"{task} requires track_name with {count} from {', '.join(_ACE_TRACKS)}")
        options["track_name"] = ",".join(tracks)
    elif names is not None:
        raise BackendError("backend.bad_field", "track_name requires task_type lego, extract or complete")
    return options, source


def _best_cuda_device() -> str | None:
    """Return the nvidia-smi index of the GPU with the most memory (an RTX 3090 wins a tie)."""
    binary = shutil.which("nvidia-smi")
    if not binary:
        return None
    try:
        proc = subprocess.run([binary, "--query-gpu=index,memory.total,name", "--format=csv,noheader,nounits"],
                              capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    gpus = []
    for line in (proc.stdout or "").splitlines():
        parts = [item.strip() for item in line.split(",", 2)]
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            gpus.append((int(parts[1]), "3090" in parts[2], -int(parts[0])))
    return str(-max(gpus)[2]) if proc.returncode == 0 and gpus else None


def _assign_local_gpu_roles() -> dict:
    import worker

    if (
        getattr(worker.assign_gpu_roles, "__module__", "") != "worker"
        or getattr(worker.discover_gpus, "__module__", "") != "worker"
    ):
        return worker.assign_gpu_roles()
    if not shutil.which("nvidia-smi"):
        return worker.assign_gpu_roles([])
    return worker.assign_gpu_roles()


def _select_cuda_device(
    env: dict[str, str],
    *,
    role: str = "primary_24g",
    devices: dict | None = None,
    resolve_lease_key: bool = True,
) -> dict:
    """Pin CUDA_VISIBLE_DEVICES by GPU UUID via worker.assign_gpu_roles() (preserving explicit overrides)."""
    explicit = env.get("CUDA_VISIBLE_DEVICES")
    if explicit:
        if devices is not None:
            return devices
        first_tok = explicit.split(",", 1)[0].strip()
        resolved: str | None = first_tok or None
        if resolve_lease_key and first_tok.isdecimal():
            import worker

            dev_info = _assign_local_gpu_roles()
            resolved = worker.canonical_device_uuid(explicit, gpus=dev_info.get("gpus"))
        safe_key = resolved if (resolved and re.fullmatch(r"[a-zA-Z0-9_-]+", resolved)) else None
        return {"roles": {role: safe_key}, "cuda_env": {role: {"CUDA_VISIBLE_DEVICES": explicit}}}
    dev_info = _assign_local_gpu_roles() if devices is None else devices
    role_uuid = (dev_info.get("roles") or {}).get(role)
    if role_uuid:
        env.update(dev_info["cuda_env"][role])
        return dev_info
    device = _best_cuda_device()
    env["CUDA_VISIBLE_DEVICES"] = device or "0"
    if device is not None:
        # nvidia-smi numbers GPUs by PCI bus. CUDA's own default order is fastest first.
        env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    return dev_info


def _selected_ml_environments(app: Path, shared: Path):
    for state in dict.fromkeys((resolve_state_root(app), shared)):
        root = state / "components/runtime/.python-env"
        if is_c_drive_path(root):
            continue
        receipt = _read_json_receipt(root / "selected.json") or {}
        name = receipt.get("environment")
        if isinstance(name, str) and re.fullmatch(r"[\w.-]+", name) and name not in (".", ".."):
            yield root / name


def _vocal_worker_env(app: Path):
    env, tmp = runtime_tmp_env(app)
    for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONPYCACHEPREFIX"):
        env.pop(key, None)
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        env[key] = str(tmp)
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", TRANSFORMERS_CACHE=env["HF_HUB_CACHE"],
               HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    _select_cuda_device(env, resolve_lease_key=False)
    return env, tmp


_WHISPER_RUNNER = """\
import json, sys
audio, language, model, cache = sys.argv[1:]
try:
    import faster_whisper
except ImportError:
    import whisper
    loaded = whisper.load_model(model, download_root=cache)
    try:
        result = loaded.transcribe(audio, language=language, verbose=None, word_timestamps=True)
    except TypeError:
        result = loaded.transcribe(audio, language=language, verbose=None)
    result['engine'] = 'whisper'
else:
    recognizer = faster_whisper.WhisperModel(model, local_files_only=True)
    try:
        segments, _ = recognizer.transcribe(audio, language=language, word_timestamps=True)
    except TypeError:
        segments, _ = recognizer.transcribe(audio, language=language)
    seg_rows = []
    for s in segments:
        row = {'start': s.start, 'end': s.end, 'text': s.text}
        if getattr(s, 'words', None):
            row['words'] = [
                {'word': str(w.word), 'start': float(w.start), 'end': float(w.end)}
                for w in s.words if getattr(w, 'word', None) is not None
            ]
        seg_rows.append(row)
    result = {'engine': 'faster-whisper', 'segments': seg_rows}
print(json.dumps(result, ensure_ascii=True))
"""


def _whisper_runtimes(app: Path):
    runtime = app / "data/runtime"
    roots = [runtime / sub for sub in ("whisper/venv", "whisper/.venv", "whisper", "faster-whisper/venv",
                                       "faster-whisper", "venv", ".venv", "")]
    roots.extend(_selected_ml_environments(app, _SHARED_STATE))
    roots = [root for root in roots if not is_c_drive_path(root) and root.is_dir()]
    clis = [_venv_bin(root, "whisper") for root in roots]
    clis.append(shutil.which("whisper"))
    for cli in dict.fromkeys(str(path) for path in clis if path):
        if not is_c_drive_path(cli):
            yield "whisper-cli", cli
    for root in roots:
        python = _venv_python(root)
        if python and not is_c_drive_path(python):
            yield "whisper", str(python)


def _whisper_model(app, env):
    cache = Path(env["XDG_CACHE_HOME"]) / "whisper"
    _assert_no_symlinks(app, cache, "Whisper cache")
    names = ("base", "small", "medium", "tiny", "large-v3", "turbo")
    for folder in (Path(env["HF_HOME"]).parent / "whisper", app / "data/runtime/whisper/models", cache):
        if is_c_drive_path(folder):
            continue
        for model in names:
            weights = folder / f"{model}.pt"
            if weights.is_file() and not is_c_drive_path(weights):
                return model, folder
    for model in names:
        repo = Path(env["HF_HUB_CACHE"]) / f"models--Systran--faster-whisper-{model}"
        if not is_c_drive_path(repo) and repo.is_dir():
            return model, cache
    return "base", cache


def _extract_whisper_words(raw_segments: list[dict], parsed_segments: list[dict]) -> list[tuple[str, str, float, float]]:
    """Return ordered (norm_word, raw_word, start_s, end_s) tuples from Whisper segments/words."""
    timed: list[tuple[str, str, float, float]] = []
    for raw_item, seg in zip(raw_segments, parsed_segments):
        seg_start = float(seg["start_s"])
        seg_end = float(seg["end_s"])
        raw_words = raw_item.get("words") if isinstance(raw_item, dict) else None
        used_explicit = False
        if isinstance(raw_words, list) and raw_words:
            for entry in raw_words:
                if not isinstance(entry, dict):
                    continue
                token_text = str(entry.get("word", entry.get("text", "")) or "")
                toks = re.findall(r"[^\W_]+", token_text)
                if not toks:
                    continue
                ws = entry.get("start", entry.get("start_s", seg_start))
                we = entry.get("end", entry.get("end_s", seg_end))
                try:
                    w_start = float(ws)
                    w_end = float(we)
                except (TypeError, ValueError):
                    w_start, w_end = seg_start, seg_end
                if not (0.0 <= w_start <= w_end < math.inf):
                    w_start, w_end = seg_start, seg_end
                span = max(0.0, w_end - w_start)
                k = len(toks)
                for idx, tok in enumerate(toks):
                    ts = w_start + span * (idx / k)
                    te = w_start + span * ((idx + 1) / k)
                    timed.append((tok.casefold(), tok, ts, te))
                used_explicit = True
        if not used_explicit:
            toks = re.findall(r"[^\W_]+", seg["text"])
            if not toks:
                continue
            weights = [max(1, len(t)) for t in toks]
            total_w = float(sum(weights))
            span = max(0.0, seg_end - seg_start)
            acc = 0.0
            for tok, wt in zip(toks, weights):
                ts = seg_start + span * (acc / total_w)
                acc += wt
                te = seg_start + span * (acc / total_w)
                timed.append((tok.casefold(), tok, ts, te))
    return timed


def _monotone_lcs_align(
    lyric_words: list[tuple[int, str, str]],
    whisper_words: list[tuple[str, str, float, float]],
) -> dict[int, int]:
    """Deterministic monotone LCS word-to-word alignment mapping lyric_idx -> whisper_idx."""
    m, n = len(lyric_words), len(whisper_words)
    if m == 0 or n == 0:
        return {}
    if m * n <= 2_000_000:
        dp = [[0] * (n + 1) for _ in range(m + 1)]
        for i in range(m - 1, -1, -1):
            lw = lyric_words[i][2]
            row_i = dp[i]
            row_next = dp[i + 1]
            for j in range(n - 1, -1, -1):
                if lw == whisper_words[j][0]:
                    row_i[j] = 1 + row_next[j + 1]
                else:
                    a = row_next[j]
                    b = row_i[j + 1]
                    row_i[j] = a if a >= b else b
        mapping: dict[int, int] = {}
        i = j = 0
        while i < m and j < n:
            if lyric_words[i][2] == whisper_words[j][0] and dp[i][j] == 1 + dp[i + 1][j + 1]:
                mapping[i] = j
                i += 1
                j += 1
            elif dp[i + 1][j] >= dp[i][j + 1]:
                i += 1
            else:
                j += 1
        return mapping

    # Bounded greedy monotone fallback for extraordinarily long texts.
    mapping = {}
    j = 0
    for i, (_, _, lw) in enumerate(lyric_words):
        for k in range(j, min(n, j + 128)):
            if whisper_words[k][0] == lw:
                mapping[i] = k
                j = k + 1
                break
    return mapping


def _alignment_result(data: dict, engine: str, lyrics: str) -> dict:
    raw_segments = list(data.get("segments", []))
    segments = []
    for item in raw_segments:
        start = float(item.get("start", item.get("start_s")))
        end = float(item.get("end", item.get("end_s")))
        if not 0 <= start <= end < math.inf:
            raise ValueError("Invalid Whisper segment times")
        segments.append({"start_s": start, "end_s": end, "text": item["text"].strip()})
    text = (data.get("text") or " ".join(s["text"] for s in segments)).strip()
    if not text and not segments and "text" not in data and "segments" not in data:
        raise ValueError("Missing Whisper transcript")

    whisper_words = _extract_whisper_words(raw_segments, segments)
    if not whisper_words and text:
        toks = re.findall(r"[^\W_]+", text)
        whisper_words = [(t.casefold(), t, 0.0, 0.0) for t in toks]

    parsed_lines: list[tuple[int, str, list[tuple[str, str]]]] = []
    lyric_words: list[tuple[int, str, str]] = []
    for raw_line in str(lyrics or "").splitlines():
        cleaned = re.sub(r"\[[^\]]*\]", "", raw_line).strip()
        toks = re.findall(r"[^\W_]+", cleaned)
        if not toks:
            continue
        line_idx = len(parsed_lines)
        word_pairs = [(tok, tok.casefold()) for tok in toks]
        parsed_lines.append((line_idx, cleaned, word_pairs))
        for raw_tok, norm_tok in word_pairs:
            lyric_words.append((line_idx, raw_tok, norm_tok))

    mapping = _monotone_lcs_align(lyric_words, whisper_words)
    aligned_words: list[dict] = []
    line_stats: dict[int, dict] = {
        idx: {"text": ltext, "matched": 0, "total": len(wpairs), "start_s": None, "end_s": None}
        for idx, ltext, wpairs in parsed_lines
    }
    for i, (line_idx, raw_tok, _norm_tok) in enumerate(lyric_words):
        j = mapping.get(i)
        if j is not None:
            _, _, ws, we = whisper_words[j]
            ws_r, we_r = round(ws, 4), round(we, 4)
            aligned_words.append({
                "word": raw_tok,
                "line_index": line_idx,
                "matched": True,
                "start_s": ws_r,
                "end_s": we_r,
            })
            st = line_stats[line_idx]
            st["matched"] += 1
            st["start_s"] = ws_r if st["start_s"] is None else min(st["start_s"], ws_r)
            st["end_s"] = we_r if st["end_s"] is None else max(st["end_s"], we_r)
        else:
            aligned_words.append({
                "word": raw_tok,
                "line_index": line_idx,
                "matched": False,
                "start_s": None,
                "end_s": None,
            })

    aligned_lines = [
        {
            "line_index": idx,
            "text": st["text"],
            "matched": st["matched"] > 0,
            "matched_words": st["matched"],
            "total_words": st["total"],
            "coverage": round(st["matched"] / max(1, st["total"]), 4),
            "start_s": st["start_s"],
            "end_s": st["end_s"],
        }
        for idx, st in sorted(line_stats.items())
    ]

    if lyric_words:
        coverage = len(mapping) / len(lyric_words)
    else:
        coverage = float(bool(whisper_words))

    return {
        "available": True,
        "engine": data.get("engine") or engine,
        "text": text,
        "segments": segments,
        "word_coverage": coverage,
        "coverage": coverage,
        "aligned_words": aligned_words,
        "aligned_lines": aligned_lines,
        "alignment_method": "whisper_monotone_lcs",
        "details": "Local Whisper transcription with monotone LCS lyric alignment",
    }


def align_vocals_lyrics(app_dir: Path, wav_path: Path, lyrics: str = "", *,
                        language: str = "en", timeout_seconds: int = 120) -> dict:
    """Return timed vocal phrases and monotone LCS lyric alignment without loading ML in the DAW."""
    unavailable = {
        "available": False,
        "engine": "",
        "text": "",
        "segments": [],
        "word_coverage": 0.0,
        "coverage": 0.0,
        "aligned_words": [],
        "aligned_lines": [],
        "alignment_method": "whisper_monotone_lcs",
        "details": "No local Whisper CLI or Python Whisper environment found off C:.",
    }
    try:
        assert_off_c_drive(app_dir, "app_dir")
        assert_off_c_drive(wav_path, "vocal WAV")
        app, audio = Path(app_dir).resolve(), Path(wav_path).resolve()
        if not audio.is_file():
            return {**unavailable, "details": "Vocal WAV not found."}
        deadline = time.monotonic() + timeout_seconds
        runtimes = list(_whisper_runtimes(app))
        if not runtimes:
            return unavailable
        env, tmp = _vocal_worker_env(app)
        model, cache = _whisper_model(app, env)
        for engine, binary in runtimes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Whisper alignment timed out")
            with tempfile.TemporaryDirectory(prefix="whisper-", dir=tmp) as work:
                if engine == "whisper-cli":
                    cmd = [binary, str(audio), "--language", language, "--model", model, "--model_dir", str(cache),
                           "--output_format", "json", "--output_dir", work, "--verbose", "False"]
                else:
                    cmd = [binary, "-I", "-B", "-c", _WHISPER_RUNNER, str(audio), language, model, str(cache)]
                try:
                    proc = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True,
                                          encoding="utf-8", errors="replace", timeout=remaining, check=False)
                    if proc.returncode:
                        unavailable["details"] = (proc.stderr or "Whisper worker failed").strip()[-300:]
                        continue
                    output = Path(work) / (audio.stem + ".json")
                    _assert_no_symlinks(Path(work), output, "Whisper transcript")
                    raw = output.read_text("utf-8") if output.is_file() else proc.stdout
                    return _alignment_result(json.loads(raw), engine, lyrics)
                except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                    unavailable["details"] = f"Whisper failed: {str(exc)[:240]}"
    except subprocess.TimeoutExpired:
        unavailable["details"] = "Whisper alignment timed out."
    except (BackendError, OSError, subprocess.SubprocessError) as exc:
        unavailable["details"] = f"Whisper unavailable: {str(exc)[:240]}"
    return unavailable


_OMNI_RUNNER = """\
import base64, json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import ace_step_loaders as asl, config
cfg = json.loads(Path(sys.argv[2]).read_text(encoding='utf-8'))
task = cfg.get('task_type') or 'text2music'
model = 'ace-1.5'
if task in ('lego', 'extract', 'complete'):
    if cfg.get('checkpoint_path'):
        model = cfg['model']
        # This registry is private to the worker. Leave the shared install untouched.
        config.ACE_STEP_MODELS[model]['weights_dir'] = cfg['checkpoint_path']
    else:
        model = next((m for m in ('ace-base', 'ace-xl-base') if config.is_ace_step_model_installed(m)), None)
        if model is None:
            sys.exit('ace.base_model_missing')
st = asl._AceStepState()
asl.load_model(st, model, bf16=True, cpu_offload=False)
lm_id = next((c for c in ('ace-lm-1.7b','ace-lm-4b','ace-lm-0.6b') if config.ace_step_lm_available_path(c)), None)
if lm_id: asl.load_lm(st, lm_id, lm_device='cuda:0')
req = {'prompt': cfg['prompt'], 'lyrics': cfg.get('lyrics') or '[Instrumental]',
       'duration_s': float(cfg['duration_s']), 'bpm': int(cfg['bpm']), 'timesignature': cfg.get('timesignature') or '4',
       'thinking': bool(lm_id), 'use_cot_metas': False, 'use_cot_caption': False, 'use_cot_language': False}
if model == 'ace-1.5': req['steps'] = 8
for name in ('seed', 'cfg_scale', 'keyscale', 'mask_start_s', 'mask_end_s', 'track_name'):
    if cfg.get(name) is not None: req[name] = cfg[name]
if cfg.get('src_audio_path'):
    req['init_audio_base64'] = base64.b64encode(Path(cfg['src_audio_path']).read_bytes()).decode('ascii')
infer = {'text2music': asl.infer_generate, 'cover': asl.infer_cover, 'repaint': asl.infer_repaint,
         'lego': asl.infer_lego, 'extract': asl.infer_extract, 'complete': asl.infer_complete}[task]
res = infer(st, req)
Path(sys.argv[3]).write_bytes(base64.b64decode(res['audio_base64']))
"""


def _try_ace_http_render(
    base_url: str,
    payload: dict,
    *,
    timeout_seconds: int,
    deadline: float | None = None,
) -> tuple[bytes | None, str]:
    clean = validate_loopback_url(base_url)
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    end_time = deadline if deadline is not None else (time.monotonic() + timeout_seconds)
    # /infer/ace_generate is text-only, so an edit must never fall back to it.
    task = payload.get("task_type", "text2music")
    task_route = "/infer/ace_generate" if task == "text2music" else f"/infer/ace_{task}"
    for route in (task_route, "/generate"):
        remaining = end_time - time.monotonic()
        if remaining <= 0:
            raise BackendError("ace_step.timeout", f"ACE-Step render timed out after {timeout_seconds}s")
        endpoint = f"{clean}{route}"
        req = urllib.request.Request(
            endpoint,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, audio/wav",
                "User-Agent": "rocko-daw/0.4.4",
            },
        )
        try:
            with _LOOPBACK_OPENER.open(req, timeout=remaining) as resp:
                raw = resp.read(MAX_ACE_RESPONSE_BYTES + 1)
                if len(raw) > MAX_ACE_RESPONSE_BYTES:
                    raise BackendError("ace_step.render_failed", "ACE-Step audio response exceeds 128 MiB limit")
                return _extract_audio_bytes_from_http(resp, raw), endpoint
        except BackendError:
            raise
        except urllib.error.HTTPError as exc:
            if exc.code == 404 or (task in _ACE_BASE_TASKS and exc.code in (405, 501)):
                continue
            detail = ""
            try:
                detail = exc.read(512).decode("utf-8", errors="replace").strip()
            except OSError:
                pass
            if exc.code in (502, 503):
                raise BackendError(
                    "runtime_unavailable",
                    f"ACE-Step service at {endpoint} is not loaded (HTTP {exc.code}): {detail[:180]}",
                ) from None
            raise BackendError(
                "ace_step.render_failed",
                f"ACE-Step service returned HTTP {exc.code} at {endpoint}: {detail[:180]}",
            ) from None
        except TimeoutError:
            if time.monotonic() >= end_time:
                raise BackendError("ace_step.timeout", f"ACE-Step render timed out after {timeout_seconds}s") from None
            return None, endpoint
        except (urllib.error.URLError, OSError):
            if time.monotonic() >= end_time:
                raise BackendError("ace_step.timeout", f"ACE-Step render timed out after {timeout_seconds}s") from None
            return None, endpoint
    return None, f"{clean}{task_route}"


def ace_flash_render(con: sqlite3.Connection, project: dict, args: dict, app_dir: Path, *,
                     created_files: set[Path] | None = None, deadline: float | None = None) -> dict:
    """Submit real generation to local native ACE-Step / Omni service or acemusic CLI and import WAV."""
    pid = str(project["id"])
    app_root = app_dir.resolve()
    assert_off_c_drive(app_root, "app_dir")

    prompt = str(args.get("prompt") or "").strip()
    if not 1 <= len(prompt) <= 1000:
        raise BackendError("backend.bad_field", "prompt must be 1..1000 characters")
    lyrics = str(args.get("lyrics") or "").strip()
    if len(lyrics) > 8000:
        raise BackendError("backend.bad_field", "lyrics exceeds 8000 characters")
    start_tick = args.get("start_tick", 0)
    if type(start_tick) is not int or not 0 <= start_tick <= 48_000_000:
        raise BackendError("backend.bad_field", "start_tick must be an integer 0..48000000")
    options, source_audio = _ace_options(con, pid, args, app_root)
    default_duration = 30
    if source_audio is not None and source_audio.suffix.lower() == ".wav":
        default_duration = max(5, min(360, math.ceil(inspect_wav_file(source_audio)["duration_s"])))
    duration = args.get("duration_seconds", default_duration)
    if type(duration) is not int or not (5 <= duration <= 360):
        raise BackendError("backend.bad_field", "duration_seconds must be an integer 5..360")
    bpm = args.get("bpm", int(project.get("bpm") or 120))
    if type(bpm) is not int or not (20 <= bpm <= 320):
        raise BackendError("backend.bad_field", "bpm must be an integer 20..320")
    seed = args.get("seed")
    if seed is not None and (type(seed) is not int or not (0 <= seed <= 2**32 - 1)):
        raise BackendError("backend.bad_field", "seed must be an unsigned 32-bit integer")
    model = str(args.get("model") or "flash-q4").strip()
    if not _MODEL_RE.fullmatch(model):
        raise BackendError(
            "backend.bad_field",
            "model must start with an alphanumeric character and contain 1..64 safe characters (A-Z, a-z, 0-9, '.', '_', '-')",
        )
    base_task = options["task_type"] in _ACE_BASE_TASKS
    checkpoint = None
    if base_task:
        model, checkpoint = _ace_base_checkpoint(app_root)
        if checkpoint is not None:
            options["checkpoint_path"] = str(checkpoint)
    timeout_s = args.get("timeout_seconds", 180)
    if type(timeout_s) is not int or not (10 <= timeout_s <= 600):
        raise BackendError("backend.bad_field", "timeout_seconds must be an integer 10..600")

    # Validate explicit ROCKO_ACE_URL immediately so unsafe URLs fail fast.
    env_ace = os.environ.get("ROCKO_ACE_URL", "").strip()
    if env_ace:
        validate_loopback_url(env_ace)

    env, tmp_dir = runtime_tmp_env(app_root)
    env.update(PYTHONDONTWRITEBYTECODE="1", TRANSFORMERS_CACHE=env["HF_HUB_CACHE"])
    staging = tmp_dir / f"ace-{os.getpid()}-{time.time_ns()}.wav"
    lyrics_tmp = None
    source_used = ""
    endpoint_used = ""

    payload: dict = {
        "prompt": prompt,
        "duration": duration,
        "duration_seconds": duration,
        "duration_s": duration,  # The field the Omni worker reads; it renders 60 s without it.
        "bpm": bpm,
        "model": model,
        **options,
    }
    if lyrics:
        payload["lyrics"] = lyrics
    if seed is not None:
        payload["seed"] = seed
    if source_audio is not None:
        payload.update(src_audio_path=str(source_audio),
                       init_audio_base64=base64.b64encode(source_audio.read_bytes()).decode("ascii"))

    render_limit = time.monotonic() + timeout_s
    deadline = min(deadline, render_limit) if deadline is not None else render_limit
    try:
        # 1. Try local loopback native ACE-Step / Omni service endpoints within a single cumulative deadline
        for cand_url in _ace_candidate_urls(app_root):
            if time.monotonic() >= deadline:
                raise BackendError("ace_step.timeout", f"ACE-Step render timed out after {timeout_s}s")
            try:
                audio_bytes, ep = _try_ace_http_render(
                    cand_url, payload, timeout_seconds=timeout_s, deadline=deadline
                )
            except BackendError as exc:
                # A text-only server must not mask another endpoint or an installed base worker.
                if base_task and (exc.code in ("runtime_unavailable", "ace.base_model_missing") or
                                  (exc.code == "ace_step.render_failed" and re.search(
                                      r"base checkpoint|base model|unsupported task|not supported|ace-base", str(exc), re.I))):
                    continue
                raise
            if audio_bytes is not None:
                staging.write_bytes(audio_bytes)
                source_used = "local_service"
                endpoint_used = ep
                break

        # 2. Never send an edit to a text-only acemusic build.
        if not source_used and (source_audio is None or checkpoint is not None):
            # The CLI has no key or meter switches, so they go in the caption.
            cli_prompt = ", ".join([prompt, *(options[name] for name in ("key", "time_signature") if name in options)])
            rt_cli = ace_flash.detect_runtime(app_root)
            cli_bin = str(rt_cli.get("binary") or "")
            if cli_bin and not is_c_drive_path(cli_bin):
                edit_args = _ace_cli_edit_args(cli_bin, env, deadline, options, source_audio) if base_task else []
            else:
                edit_args = None
            if edit_args is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BackendError("ace_step.timeout", f"acemusic timed out after {timeout_s}s")
                cmd = [cli_bin, "run", "--model", model, "-o", str(staging), *edit_args]
                cli_devices = None
                if base_task:
                    cli_devices = _select_cuda_device(env, role="primary_24g")
                if lyrics:
                    lyrics_tmp = tmp_dir / f"ace-lyrics-{os.getpid()}-{time.time_ns()}.txt"
                    lyrics_tmp.write_text(lyrics, encoding="utf-8")
                    cmd.extend(["--lyrics-file", str(lyrics_tmp)])
                flags = {"--bpm": bpm, "--duration": duration}
                if seed is not None:
                    flags["--seed"] = seed
                # Older CLI builds reject some of these switches. Retry only explicit option errors.
                if base_task:
                    import worker
                    lease_ctx = worker.gpu_lease(
                        app_root,
                        "primary_24g",
                        owner="ace_step",
                        timeout_s=max(1.0, remaining),
                        device_uuid=(cli_devices or {}).get("roles", {}).get("primary_24g"),
                    )
                else:
                    from contextlib import nullcontext
                    lease_ctx = nullcontext()
                with lease_ctx:
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise BackendError("ace_step.timeout", f"acemusic timed out after {timeout_s}s")
                        switches = [item for key, value in flags.items() for item in (key, str(value))]
                        try:
                            proc = subprocess.run(
                                [*cmd, *switches, "--", cli_prompt],
                                env=env,
                                capture_output=True,
                                text=True,
                                timeout=remaining,
                                check=False,
                            )
                        except subprocess.TimeoutExpired:
                            raise BackendError("ace_step.timeout", f"acemusic timed out after {timeout_s}s") from None
                        if proc.returncode == 0 or staging.exists():
                            break
                        error = (proc.stderr or proc.stdout or "").lower()
                        rejected = next((k for k in flags if k in error), None)
                        if not rejected or not re.search(r"unknown|unrecognized|no such option|unexpected argument", error):
                            break
                        del flags[rejected]
                if proc.returncode != 0 or not staging.is_file():
                    msg = (proc.stderr or proc.stdout).strip()[:240]
                    raise BackendError(
                        "ace_step.render_failed",
                        f"acemusic CLI failed (exit={proc.returncode}): {msg or 'no WAV produced'}",
                    )
                source_used = "acemusic_cli"
                endpoint_used = cli_bin

        # 3. Fall back to Agent Rocko's installed Omni local GPU ACE-Step 1.5 runtime
        if not source_used:
            omni_py, omni_srv_dir = _detect_local_omni_ace_step(resolve_state_root(app_root))
            if omni_py and omni_srv_dir:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BackendError("ace_step.timeout", f"ACE-Step render timed out after {timeout_s}s")
                runner_py = tmp_dir / f"ace-omni-run-{os.getpid()}-{time.time_ns()}.py"
                req_json = tmp_dir / f"ace-omni-req-{os.getpid()}-{time.time_ns()}.json"
                request = {**options, "model": model, "prompt": prompt, "lyrics": lyrics,
                           "duration_s": duration, "bpm": bpm, "seed": seed}
                if source_audio is not None:
                    request["src_audio_path"] = str(source_audio)
                try:
                    import worker

                    runner_py.write_text(_OMNI_RUNNER, encoding="utf-8")
                    req_json.write_text(json.dumps(request), encoding="utf-8")
                    gpu_env = dict(env)
                    gpu_devices = _select_cuda_device(gpu_env, role="primary_24g")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise BackendError("ace_step.timeout", "ACE-Step render deadline reached")
                    with worker.gpu_lease(
                        app_root,
                        "primary_24g",
                        owner="ace_step",
                        timeout_s=max(1.0, remaining),
                        device_uuid=(gpu_devices.get("roles") or {}).get("primary_24g"),
                    ):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise BackendError("ace_step.timeout", "ACE-Step render deadline reached")
                        proc = subprocess.run(
                            [omni_py, str(runner_py), omni_srv_dir, str(req_json), str(staging)],
                            env=gpu_env,
                            capture_output=True,
                            text=True,
                            timeout=remaining,
                            check=False,
                        )
                except subprocess.TimeoutExpired:
                    raise BackendError("ace_step.timeout", f"ACE-Step local GPU render timed out after {timeout_s}s") from None
                finally:
                    runner_py.unlink(missing_ok=True)
                    req_json.unlink(missing_ok=True)
                if proc.returncode != 0 or not staging.is_file():
                    msg = (proc.stderr or proc.stdout).strip()[-240:]
                    if base_task and checkpoint is None and "ace.base_model_missing" in msg:
                        raise _ace_base_missing()
                    raise BackendError(
                        "ace_step.render_failed",
                        f"ACE-Step local GPU failed (exit={proc.returncode}): {msg or 'no WAV produced'}",
                    )
                source_used = "core_pack"
                endpoint_used = omni_py

        if not source_used:
            if base_task and checkpoint is None:
                raise _ace_base_missing()
            if base_task:
                raise BackendError("runtime_unavailable", "ACE-Step base weights found. Start the local ACE-Step worker.")
            raise BackendError(
                "runtime_unavailable",
                "ACE-Step 1.5 local service is not loaded/reachable and no acemusic CLI is installed. "
                "Start Agent Rocko's native ACE-Step 1.5 worker (or set ROCKO_ACE_URL to a local loopback endpoint).",
            )

        if time.monotonic() >= deadline:
            raise BackendError("ace_step.timeout", "ACE-Step render deadline reached")
        wav_info = inspect_wav_file(staging)
        project_key = hashlib.sha256(pid.encode("utf-8")).hexdigest()[:16]
        out_dir = app_root / "data" / "outputs" / "ace_step" / project_key
        _assert_no_symlinks(app_root / "data", out_dir, "ace_step output dir")
        out_dir.mkdir(parents=True, exist_ok=True)
        safe_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", prompt)[:36].strip("_") or "clip"
        out_path = out_dir / f"ace-{safe_slug}-{wav_info['sha256'][:10]}.wav"
        return _publish_ai_wav(con, pid, app_root, staging, out_path, wav_info, start_tick, bpm,
                               prompt, seed, source_used, endpoint_used, created_files)
    finally:
        staging.unlink(missing_ok=True)
        if lyrics_tmp is not None:
            lyrics_tmp.unlink(missing_ok=True)


_YUE_INSTALL = 'instrument_action(action="install_pack", pack_id="ai-yue-vocals", accept_license=true)'


def yue_render(con, proj, args, app_dir) -> dict:
    """Bridge an optional YuE worker. A weights-only installation cannot synthesize vocals."""
    import instrument_packs

    def failure(message, code="yue.runtime_unavailable"):
        return {"ok": False, "available": False, "code": code, "details": message,
                "error": {"code": code, "message": message}}

    app = Path(app_dir).resolve()
    try:
        assert_off_c_drive(app, "app_dir")
        pack = instrument_packs.checked_path(instrument_packs.pack_storage_root(app) / "ai-yue-vocals").absolute()
        if not pack.is_dir():
            return failure(f"YuE Vocals is not installed. Install with {_YUE_INSTALL}")
        if (args.get("accept_non_commercial_license") is not True or args.get("research_mode", True) is not True
                or args.get("commercial_only")):
            return failure("YuE requires non-commercial research mode and accept_non_commercial_license=true.",
                           "yue.license_required")
        runtime = app / "data/runtime/yue"
        script = next((p for p in (pack / "yue_worker.py", pack / "worker.py", runtime / "yue_worker.py")
                       if instrument_packs.checked_path(p).is_file()), None)
        python = _venv_python(pack / "venv") or _venv_python(runtime / "venv")
        if not script or not python or is_c_drive_path(python):
            return failure(f"YuE needs a local yue_worker.py and Python environment. Check {_YUE_INSTALL}")
        prompt = str(args.get("prompt") or "").strip()
        lyrics = str(args.get("lyrics") or "").strip()
        bpm, start = args.get("bpm", proj.get("bpm", 120)), args.get("start_tick", 0)
        seed, timeout = args.get("seed"), args.get("timeout_seconds", 300)
        if (not 1 <= len(lyrics) <= 24000 or len(prompt) > 1000
                or type(bpm) is not int or not 20 <= bpm <= 320
                or type(start) is not int or not 0 <= start <= 48_000_000
                or type(timeout) is not int or not 1 <= timeout <= 600
                or seed is not None and (type(seed) is not int or not 0 <= seed < 2**32)):
            return failure("Provide lyrics and valid YuE render options.", "backend.bad_field")
        env, tmp = _vocal_worker_env(app)
        with tempfile.TemporaryDirectory(prefix="yue-", dir=tmp) as work:
            request, staging = Path(work) / "request.json", Path(work) / "vocals.wav"
            request.write_text(json.dumps(dict(model_dir=str(pack), prompt=prompt, lyrics=lyrics,
                                               bpm=bpm, seed=seed, research_mode=True)), encoding="utf-8")
            proc = subprocess.run([str(python), "-B", str(script), "--request", str(request), "--wav", str(staging)],
                                  capture_output=True, cwd=work, env=env, timeout=timeout, check=False)
            if proc.returncode:
                return failure(f"YuE worker exited {proc.returncode}.", "yue.render_failed")
            info = inspect_wav_file(staging)
            pid = str(proj["id"])
            project_key = hashlib.sha256(pid.encode()).hexdigest()[:16]
            out = app / "data/outputs/yue" / project_key / f"vocals-{info['sha256'][:10]}.wav"
            _assert_no_symlinks(app, out, "YuE audio")
            out.parent.mkdir(parents=True, exist_ok=True)
            result = _publish_ai_wav(con, pid, app, staging, out, info, start, bpm, prompt, seed,
                                     "yue", str(script), None)
            return {"ok": True, "available": True, **result}
    except subprocess.TimeoutExpired:
        return failure("YuE worker timed out.", "yue.timeout")
    except BackendError as exc:
        return failure(str(exc), exc.code)
    except OSError as exc:
        return failure(f"YuE worker unavailable: {exc}")


def _publish_ai_wav(con, pid, app_root, staging, out_path, wav_info, start_tick, bpm,
                    prompt, seed, source_used, endpoint_used, created_files):
    yue = source_used == "yue"
    engine, label = ("yue", "YuE Vocals") if yue else ("ace", "ACE-Step")
    rel_out = out_path.relative_to(app_root).as_posix()
    tag = wav_info["sha256"][:10]
    aref_id = f"aref-{engine}-{tag}"
    track_id = "t-yue-vocals" if yue else "t-ace-step"
    clip_id = f"clip-{engine}-{uuid.uuid4().hex}"
    clip_ticks = max(1920, int(round(wav_info["duration_s"] * (bpm / 60.0) * 480.0)))
    now = time.time_ns()

    with db.tx(con) as rollback:
        _assert_no_symlinks(app_root, out_path, f"{label} WAV")
        if out_path.exists():
            with out_path.open("rb") as existing:
                if hashlib.file_digest(existing, "sha256").hexdigest() != wav_info["sha256"]:
                    raise BackendError("yue.hash_mismatch" if yue else "ace_step.hash_mismatch",
                                       f"Existing {label} WAV has changed")
        else:
            staging.replace(out_path)
            rollback.callback(out_path.unlink, missing_ok=True)
            if created_files is not None:
                created_files.add(out_path)
                rollback.callback(created_files.discard, out_path)
        row = con.execute("SELECT revision FROM daw_projects WHERE id=?", (pid,)).fetchone()
        if row is None:
            raise BackendError("daw.not_found", f"Project {pid!r} not found")
        new_rev = int(row["revision"]) + 1
        has_track = con.execute(
            "SELECT 1 FROM daw_records WHERE project_id=? AND section='tracks' AND id=?",
            (pid, track_id),
        ).fetchone()
        if has_track is None:
            tr_count = con.execute(
                "SELECT COUNT(*) FROM daw_records WHERE project_id=? AND section='tracks'",
                (pid,),
            ).fetchone()[0]
            tr_rec = {
                "id": track_id,
                "name": f"{label} Audio",
                "kind": "audio",
                "voice": "audio",
                "color": "#a855f7",
                "order": int(tr_count),
                "gain": 0.9,
                "pan": 0,
                "mute": False,
                "solo": False,
            }
            con.execute(
                "INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                (pid, "tracks", track_id, json.dumps(tr_rec, separators=(",", ":"))),
            )
        clip_rec = {
            "id": clip_id,
            "track_id": track_id,
            "start_tick": start_tick,
            "length_ticks": clip_ticks,
            "name": f"{label} ({bpm} BPM)",
            "audio_ref_id": aref_id,
            "relative_path": rel_out,
        }
        aref_rec = {
            "id": aref_id,
            "name": out_path.name,
            "relative_path": rel_out,
            "sha256": wav_info["sha256"],
            "bytes": wav_info["bytes"],
            "sample_rate": wav_info["sample_rate"],
            "channels": wav_info["channels"],
            "sample_width": wav_info["sample_width"],
            "duration_s": wav_info["duration_s"],
            "bpm": bpm,
            "prompt": prompt,
            "source": source_used,
            "endpoint": endpoint_used,
        }
        try:
            import sample_prep as _sp
            aref_rec["peaks"] = _sp.compute_wav_peaks(out_path, num_bins=128)
        except Exception:
            pass
        if seed is not None:
            aref_rec["seed"] = seed
        con.execute(
            "INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
            (pid, "clips", clip_id, json.dumps(clip_rec, separators=(",", ":"))),
        )
        con.execute(
            "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
            (pid, "audio_refs", aref_id, json.dumps(aref_rec, separators=(",", ":"))),
        )
        con.execute(
            "UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?",
            (new_rev, now, pid),
        )
        db.bump(con, "yue_render" if yue else "ace_flash_render", now)

    return {
        "project_id": pid,
        "audio_ref_id": aref_id,
        "track_id": track_id,
        "clip_id": clip_id,
        "start_tick": start_tick,
        "revision": new_rev,
        "relative_path": rel_out,
        "sha256": wav_info["sha256"],
        "bytes": wav_info["bytes"],
        "sample_rate": wav_info["sample_rate"],
        "channels": wav_info["channels"],
        "sample_width": wav_info["sample_width"],
        "duration_s": wav_info["duration_s"],
        "bpm": bpm,
        "source": source_used,
        "endpoint": endpoint_used,
    }


def _try_groova_http_render(
    base_url: str,
    payload: dict,
    *,
    timeout_seconds: int,
    deadline: float | None = None,
) -> tuple[bytes | None, str]:
    clean = validate_loopback_url(base_url)
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    end_time = deadline if deadline is not None else (time.monotonic() + timeout_seconds)
    for route in ("/infer/groova_music", "/generate"):
        remaining = end_time - time.monotonic()
        if remaining <= 0:
            raise BackendError("groova_music.timeout", f"GroovaMusic render timed out after {timeout_seconds}s")
        endpoint = f"{clean}{route}"
        req = urllib.request.Request(
            endpoint,
            data=body,
            method="POST",
            headers=_groova_headers(json_body=True),
        )
        try:
            with _LOOPBACK_OPENER.open(req, timeout=max(0.5, remaining)) as resp:
                raw = resp.read(MAX_ACE_RESPONSE_BYTES + 1)
                if len(raw) > MAX_ACE_RESPONSE_BYTES:
                    raise BackendError("groova_music.render_failed", "GroovaMusic audio response exceeds 128 MiB limit")
                if raw[:4] != b"RIFF":
                    try:
                        parsed_doc = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        parsed_doc = None
                    if isinstance(parsed_doc, dict) and "audio_file_receipt" in parsed_doc and not parsed_doc.get("audio_base64"):
                        raise BackendError(
                            "groova_music.bridge_protocol_mismatch",
                            "Endpoint returned a private worker audio_file_receipt instead of inline WAV/audio_base64; "
                            "point ROCKO_GROOVA_URL to a GroovaMusic HTTP bridge or invoke via Agent Rocko omni.generate.",
                        )
                return _extract_audio_bytes_from_http(resp, raw), endpoint
        except BackendError:
            raise
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                continue
            detail = ""
            try:
                detail = exc.read(512).decode("utf-8", errors="replace").strip()
            except OSError:
                pass
            if exc.code in (502, 503):
                raise BackendError(
                    "runtime_unavailable",
                    f"GroovaMusic service at {endpoint} is not loaded (HTTP {exc.code}): {detail[:180]}",
                ) from None
            raise BackendError(
                "groova_music.render_failed",
                f"GroovaMusic service returned HTTP {exc.code} at {endpoint}: {detail[:180]}",
            ) from None
        except (TimeoutError, urllib.error.URLError, OSError):
            if time.monotonic() >= end_time:
                raise BackendError("groova_music.timeout", f"GroovaMusic render timed out after {timeout_seconds}s") from None
            return None, endpoint
    return None, f"{clean}/infer/groova_music"


def groova_render(con: sqlite3.Connection, project: dict, args: dict, app_dir: Path) -> dict:
    """Submit a 48 kHz stereo song render to a local loopback GroovaMusic bridge and import WAV."""
    pid = str(project["id"])
    app_root = app_dir.resolve()
    assert_off_c_drive(app_root, "app_dir")

    prompt = str(args.get("prompt") or "").strip()
    if not 1 <= len(prompt) <= 8192:
        raise BackendError("backend.bad_field", "prompt must be 1..8192 characters")
    lyrics = str(args.get("lyrics") or "").strip()
    if len(lyrics) > 24000:
        raise BackendError("backend.bad_field", "lyrics exceeds 24000 characters")
    cot = args.get("cot", True)
    if type(cot) is not bool:
        raise BackendError("backend.bad_field", "cot must be a boolean")
    timeout_s = args.get("timeout_seconds", 240)
    if type(timeout_s) is not int or not (10 <= timeout_s <= 600):
        raise BackendError("backend.bad_field", "timeout_seconds must be an integer 10..600")

    receipt = _read_json_receipt(app_root / "data" / "runtime" / "groova_music" / "install.json")
    accepted_via_arg = args.get("accept_non_commercial_license") is True
    accepted_via_receipt = bool(receipt and receipt.get("license_accepted") is True)
    if not (accepted_via_arg or accepted_via_receipt):
        raise BackendError(
            "backend.license_required",
            "GroovaMusic is licensed for non-commercial academic research only; "
            "run backend_install(backend='groova_music', accept_license=True) or pass accept_non_commercial_license=true.",
        )

    env_groova = os.environ.get("ROCKO_GROOVA_URL", "").strip()
    if env_groova:
        validate_loopback_url(env_groova)

    _, tmp_dir = runtime_tmp_env(app_root)
    staging = tmp_dir / f"groova-{os.getpid()}-{time.time_ns()}.wav"
    endpoint_used = ""
    payload: dict = {
        "style_prompt": prompt,
        "lyrics": lyrics,
        "cot": cot,
    }

    deadline = time.monotonic() + timeout_s
    try:
        audio_bytes: bytes | None = None
        for cand_url in _groova_candidate_urls(app_root):
            if time.monotonic() >= deadline:
                raise BackendError("groova_music.timeout", f"GroovaMusic render timed out after {timeout_s}s")
            audio_bytes, ep = _try_groova_http_render(
                cand_url, payload, timeout_seconds=timeout_s, deadline=deadline
            )
            if audio_bytes is not None:
                endpoint_used = ep
                break
        if audio_bytes is None:
            raise BackendError(
                "runtime_unavailable",
                "External GroovaMusic HTTP bridge is not listening on loopback. "
                "Start a local GroovaMusic HTTP bridge returning 48 kHz stereo WAV/audio_base64 and set ROCKO_GROOVA_URL "
                "(or invoke Agent Rocko's private omni.groova-music worker via Core omni.generate).",
            )
        staging.write_bytes(audio_bytes)
        wav_info = inspect_wav_file(staging)
        if wav_info["sample_rate"] != 48000 or wav_info["channels"] != 2:
            raise BackendError(
                "groova_music.invalid_audio_format",
                f"GroovaMusic output must be 48000 Hz stereo WAV (got {wav_info['sample_rate']} Hz, {wav_info['channels']} ch)",
            )
        project_key = hashlib.sha256(pid.encode("utf-8")).hexdigest()[:16]
        out_dir = app_root / "data" / "outputs" / "groova_music" / project_key
        out_dir.mkdir(parents=True, exist_ok=True)
        _assert_no_symlinks(app_root / "data", out_dir, "groova_music output dir")
        safe_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", prompt)[:36].strip("_") or "song"
        out_path = out_dir / f"groova-{safe_slug}-{wav_info['sha256'][:10]}.wav"
        if out_path.is_symlink():
            raise BackendError("backend.symlink_forbidden", "Output WAV path must not be a symlink")
        staging.replace(out_path)
    finally:
        staging.unlink(missing_ok=True)

    rel_out = out_path.relative_to(app_root).as_posix()
    tag = wav_info["sha256"][:10]
    aref_id = f"aref-gm-{tag}"
    track_id = "t-groova-music"
    clip_id = f"clip-gm-{tag}"
    bpm = int(project.get("bpm") or 120)
    clip_ticks = max(1920, int(round(wav_info["duration_s"] * (bpm / 60.0) * 480.0)))
    now = time.time_ns()

    with db.tx(con):
        row = con.execute("SELECT revision FROM daw_projects WHERE id=?", (pid,)).fetchone()
        if row is None:
            raise BackendError("daw.not_found", f"Project {pid!r} not found")
        new_rev = int(row["revision"]) + 1
        has_track = con.execute(
            "SELECT 1 FROM daw_records WHERE project_id=? AND section='tracks' AND id=?",
            (pid, track_id),
        ).fetchone()
        if has_track is None:
            tr_count = con.execute(
                "SELECT COUNT(*) FROM daw_records WHERE project_id=? AND section='tracks'",
                (pid,),
            ).fetchone()[0]
            tr_rec = {
                "id": track_id,
                "name": "GroovaMusic 48 kHz",
                "kind": "audio",
                "voice": "audio",
                "color": "#06b6d4",
                "order": int(tr_count),
                "gain": 0.9,
                "pan": 0,
                "mute": False,
                "solo": False,
            }
            con.execute(
                "INSERT INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                (pid, "tracks", track_id, json.dumps(tr_rec, separators=(",", ":"))),
            )
        clip_rec = {
            "id": clip_id,
            "track_id": track_id,
            "start_tick": 0,
            "length_ticks": clip_ticks,
            "name": f"GroovaMusic ({wav_info['sample_rate']} Hz)",
            "audio_ref_id": aref_id,
            "relative_path": rel_out,
        }
        aref_rec = {
            "id": aref_id,
            "name": out_path.name,
            "relative_path": rel_out,
            "sha256": wav_info["sha256"],
            "bytes": wav_info["bytes"],
            "sample_rate": wav_info["sample_rate"],
            "channels": wav_info["channels"],
            "sample_width": wav_info["sample_width"],
            "duration_s": wav_info["duration_s"],
            "prompt": prompt,
            "cot": cot,
            "source": "local_service",
            "endpoint": endpoint_used,
            "license": GROOVA_LICENSE,
        }
        con.execute(
            "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
            (pid, "clips", clip_id, json.dumps(clip_rec, separators=(",", ":"))),
        )
        con.execute(
            "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
            (pid, "audio_refs", aref_id, json.dumps(aref_rec, separators=(",", ":"))),
        )
        con.execute(
            "UPDATE daw_projects SET revision=?, updated_at_ns=? WHERE id=?",
            (new_rev, now, pid),
        )
        db.bump(con, "groova_render", now)

    return {
        "project_id": pid,
        "audio_ref_id": aref_id,
        "track_id": track_id,
        "clip_id": clip_id,
        "revision": new_rev,
        "relative_path": rel_out,
        "sha256": wav_info["sha256"],
        "bytes": wav_info["bytes"],
        "sample_rate": wav_info["sample_rate"],
        "channels": wav_info["channels"],
        "sample_width": wav_info["sample_width"],
        "duration_s": wav_info["duration_s"],
        "source": "local_service",
        "endpoint": endpoint_used,
        "license": GROOVA_LICENSE,
    }
