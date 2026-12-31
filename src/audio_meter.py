"""Pure-Python stdlib PCM WAV loudness & mastering headroom analyzer for Rocko DAW."""
from __future__ import annotations

import math
from pathlib import Path
import re
import struct
from typing import Any
import wave

import backends

MAX_WAV_BYTES = 128 * 1024 * 1024
CHUNK_FRAMES = 32_768
SILENCE_DBFS = -120.0
SILENCE_LINEAR = 1e-6


class AudioMeterError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _assert_contained_no_symlinks(root: Path, target: Path, label: str = "wav_path") -> Path:
    if _is_link(root):
        raise AudioMeterError("audio_meter.symlink_forbidden", f"{label} root must not be a symlink")
    root_abs = root.resolve()
    if backends.is_c_drive_path(root_abs):
        raise AudioMeterError("audio_meter.c_drive_forbidden", "Allowed root must not reside on C:")
    try:
        rel = target.relative_to(root)
        cur = root
    except ValueError:
        try:
            rel = target.relative_to(root_abs)
            cur = root_abs
        except ValueError:
            raise AudioMeterError("audio_meter.path_outside_root", f"{label} escapes allowed directory")
    for part in rel.parts:
        if part in ("", ".", ".."):
            raise AudioMeterError("audio_meter.invalid_path", f"{label} contains forbidden traversal segment")
        cur = cur / part
        if _is_link(cur):
            raise AudioMeterError("audio_meter.symlink_forbidden", f"{label} must not traverse symlinks")
    resolved = target.resolve(strict=False)
    try:
        resolved.relative_to(root_abs)
    except ValueError:
        raise AudioMeterError("audio_meter.path_outside_root", f"{label} resolves outside allowed directory")
    if backends.is_c_drive_path(resolved):
        raise AudioMeterError("audio_meter.c_drive_forbidden", f"{label} must not target C:")
    return resolved


def resolve_meter_wav_path(
    app_dir: Path,
    raw_path: Any,
    *,
    workspace_dir: Path | str | None = None,
) -> tuple[Path, str]:
    """Strictly contain wav_path inside app_dir/data/ (or optional off-C: workspace_dir)."""
    if not isinstance(raw_path, str) or not raw_path.strip() or _has_control_chars(raw_path):
        raise AudioMeterError("audio_meter.invalid_path", "wav_path must be a non-empty printable string")
    cleaned = raw_path.strip()
    # Reject device/UNC names and alternate streams before any filesystem lookup.
    normalized = cleaned.replace("\\", "/")
    if normalized.startswith("//") or ":" in re.sub(r"^[A-Za-z]:/", "", normalized):
        raise AudioMeterError("audio_meter.invalid_path", "Expected a local WAV file path")
    if re.match(r"(?i)^(?:c:|/mnt/+c(?:/|$))", normalized):
        raise AudioMeterError(
            "audio_meter.c_drive_forbidden",
            "wav_path must not target C: or /mnt/c; keep audio files on portable storage",
        )
    raw_segments = re.split(r"[\\/]+", cleaned)
    if any(seg.rstrip(" ") == ".." for seg in raw_segments):
        raise AudioMeterError("audio_meter.invalid_path", "wav_path must not contain '..' traversal")

    app_root = app_dir.resolve()
    if backends.is_c_drive_path(app_root):
        raise AudioMeterError("audio_meter.c_drive_forbidden", "DAW app directory must reside off C:")
    data_root = app_root / "data"
    if _is_link(data_root):
        raise AudioMeterError("audio_meter.symlink_forbidden", "data directory must not be a symlink")

    ws_root: Path | None = None
    if workspace_dir is not None and str(workspace_dir).strip():
        ws_str = str(workspace_dir).strip()
        if not backends.is_c_drive_path(ws_str):
            ws_cand = Path(ws_str)
            if ws_cand.is_absolute() and not _is_link(ws_cand) and ws_cand.is_dir():
                ws_res = ws_cand.resolve()
                if not backends.is_c_drive_path(ws_res):
                    ws_root = ws_res

    cand_raw = Path(cleaned)
    if cand_raw.is_absolute():
        target: Path | None = None
        last_err: AudioMeterError | None = None
        for allowed in ([data_root, ws_root] if ws_root is not None else [data_root]):
            try:
                target = _assert_contained_no_symlinks(allowed, cand_raw, "wav_path")
                break
            except AudioMeterError as exc:
                if exc.code == "audio_meter.symlink_forbidden":
                    raise
                last_err = exc
        if target is None:
            raise last_err or AudioMeterError(
                "audio_meter.path_outside_root",
                "wav_path must reside inside DAW data/ or the active workspace off C:",
            )
    else:
        if ":" in cleaned:
            raise AudioMeterError("audio_meter.invalid_path", "Relative wav_path must not contain ':'")
        posix_rel = cleaned.replace("\\", "/")
        parts = [seg for seg in posix_rel.split("/") if seg and seg != "."]
        if not parts:
            raise AudioMeterError("audio_meter.invalid_path", "wav_path is empty")
        if parts[0].lower() == "data":
            target = _assert_contained_no_symlinks(app_root, app_root.joinpath(*parts), "wav_path")
            target = _assert_contained_no_symlinks(data_root, target, "wav_path")
        else:
            data_cand = _assert_contained_no_symlinks(data_root, data_root.joinpath(*parts), "wav_path")
            if data_cand.exists() or ws_root is None:
                target = data_cand
            else:
                target = _assert_contained_no_symlinks(ws_root, ws_root.joinpath(*parts), "wav_path")

    if not target.is_file():
        raise AudioMeterError("audio_meter.not_found", f"WAV file not found: {cleaned}")
    if target.suffix.lower() != ".wav":
        raise AudioMeterError("audio_meter.invalid_wav", "audio_meter requires a .wav PCM file")

    size = target.stat().st_size
    if size <= 44:
        raise AudioMeterError("audio_meter.invalid_wav", "WAV file is empty or truncated")
    if size > MAX_WAV_BYTES:
        raise AudioMeterError(
            "audio_meter.too_large",
            f"WAV file exceeds {MAX_WAV_BYTES // (1024 * 1024)} MiB analysis limit",
        )

    try:
        display_path = target.relative_to(app_root).as_posix()
    except ValueError:
        if ws_root is not None:
            try:
                display_path = target.relative_to(ws_root).as_posix()
            except ValueError:
                display_path = target.as_posix()
        else:
            display_path = target.as_posix()

    return target, display_path


def _meter_verdict(
    peak_linear: float,
    peak_dbfs: float,
    rms_dbfs: float,
    crest_factor_db: float,
    headroom_db: float,
    clipping_count: int,
) -> tuple[str, str]:
    if peak_linear <= SILENCE_LINEAR:
        return (
            "silent",
            "Digital silence detected (-120.0 dBFS). Check track mute/solo routing and note events.",
        )
    if clipping_count > 0 or peak_dbfs >= -0.05:
        return (
            "clipping",
            f"Digital clipping detected ({clipping_count} clipped samples, peak {peak_dbfs:.2f} dBFS). "
            "Reduce master gain by at least 1.5 dB before mastering.",
        )
    if peak_dbfs > -1.0:
        return (
            "hot_master",
            f"Hot level ({peak_dbfs:.2f} dBFS peak, {headroom_db:.2f} dB headroom). "
            "Target at least 1.0 dB peak headroom before codec or 48 kHz mastering.",
        )
    if peak_dbfs < -18.0:
        return (
            "quiet",
            f"Low output level ({peak_dbfs:.2f} dBFS peak, {rms_dbfs:.2f} dBFS RMS). "
            "Raise mix gain toward -6.0..-1.5 dBFS peak.",
        )
    return (
        "healthy_headroom",
        f"Healthy mastering headroom ({peak_dbfs:.2f} dBFS peak, {rms_dbfs:.2f} dBFS RMS, "
        f"{crest_factor_db:.2f} dB crest factor).",
    )


def analyze_wav(
    app_dir: Path,
    args: dict[str, Any],
    *,
    workspace_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Analyze a PCM WAV file using pure Python stdlib wave + struct."""
    target, display_path = resolve_meter_wav_path(
        app_dir,
        args.get("wav_path"),
        workspace_dir=workspace_dir,
    )

    clip_dbfs_arg = args.get("clip_threshold_dbfs")
    if clip_dbfs_arg is not None:
        if (
            isinstance(clip_dbfs_arg, bool)
            or not isinstance(clip_dbfs_arg, (int, float))
            or not (-6.0 <= clip_dbfs_arg <= 0.0)
        ):
            raise AudioMeterError(
                "audio_meter.bad_field",
                "clip_threshold_dbfs must be a number in -6..0",
            )
        clip_linear = 10.0 ** (float(clip_dbfs_arg) / 20.0)
    else:
        clip_linear = 0.9999

    file_bytes = int(target.stat().st_size)

    try:
        with wave.open(str(target), "rb") as wf:
            if wf.getcomptype() != "NONE":
                raise AudioMeterError(
                    "audio_meter.invalid_wav",
                    f"Unsupported compressed WAV codec: {wf.getcomptype()}",
                )
            sample_rate = int(wf.getframerate())
            channels = int(wf.getnchannels())
            sample_width = int(wf.getsampwidth())
            nframes = int(wf.getnframes())
            if sample_rate <= 0 or channels <= 0 or nframes <= 0:
                raise AudioMeterError("audio_meter.invalid_wav", "WAV file contains zero audio frames")
            if sample_width not in (1, 2, 3, 4):
                raise AudioMeterError(
                    "audio_meter.invalid_wav",
                    f"Unsupported PCM sample width: {sample_width} bytes",
                )

            peak_linear = 0.0
            sum_sq = 0.0
            total_samples = 0
            clipping_count = 0
            frame_bytes = channels * sample_width

            if nframes * frame_bytes > file_bytes:
                raise AudioMeterError("audio_meter.invalid_wav", "Declared PCM data exceeds file size")
            chunk_frames = min(CHUNK_FRAMES, max(1, 262144 // frame_bytes))
            while True:
                raw = wf.readframes(chunk_frames)
                if not raw:
                    break
                usable = len(raw)
                if usable % frame_bytes:
                    raise AudioMeterError("audio_meter.invalid_wav", "Incomplete PCM frame")

                if sample_width == 2:
                    count = usable // 2
                    samples = struct.unpack(f"<{count}h", raw)
                    inv = 1.0 / 32768.0
                    for s in samples:
                        norm = s * inv
                        av = -norm if norm < 0.0 else norm
                        if av > peak_linear:
                            peak_linear = av
                        if av >= clip_linear:
                            clipping_count += 1
                        sum_sq += norm * norm
                    total_samples += count
                elif sample_width == 1:
                    inv = 1.0 / 128.0
                    is_default_clip = clip_dbfs_arg is None
                    for b in raw:
                        norm = (b - 128) * inv
                        av = -norm if norm < 0.0 else norm
                        if av > peak_linear:
                            peak_linear = av
                        if (is_default_clip and (b == 0 or b == 255)) or av >= clip_linear:
                            clipping_count += 1
                        sum_sq += norm * norm
                    total_samples += usable
                elif sample_width == 3:
                    count = usable // 3
                    inv = 1.0 / 8388608.0
                    mv = memoryview(raw)
                    for offset in range(0, usable, 3):
                        val = mv[offset] | (mv[offset + 1] << 8) | (mv[offset + 2] << 16)
                        if val & 0x800000:
                            val -= 0x1000000
                        norm = val * inv
                        av = -norm if norm < 0.0 else norm
                        if av > peak_linear:
                            peak_linear = av
                        if av >= clip_linear:
                            clipping_count += 1
                        sum_sq += norm * norm
                    total_samples += count
                else:  # 32-bit signed PCM
                    count = usable // 4
                    samples = struct.unpack(f"<{count}i", raw)
                    inv = 1.0 / 2147483648.0
                    for s in samples:
                        norm = s * inv
                        av = -norm if norm < 0.0 else norm
                        if av > peak_linear:
                            peak_linear = av
                        if av >= clip_linear:
                            clipping_count += 1
                        sum_sq += norm * norm
                    total_samples += count
    except AudioMeterError:
        raise
    except (wave.Error, struct.error, OSError, EOFError, RuntimeError, ValueError, OverflowError) as exc:
        raise AudioMeterError("audio_meter.invalid_wav", f"Invalid PCM WAV file: {exc}") from None

    if total_samples != nframes * channels:
        raise AudioMeterError("audio_meter.invalid_wav", "Truncated PCM data")

    peak_linear = min(1.0, peak_linear)
    rms_linear = math.sqrt(sum_sq / total_samples)
    peak_dbfs = round(20.0 * math.log10(peak_linear), 2) if peak_linear > SILENCE_LINEAR else SILENCE_DBFS
    rms_dbfs = round(20.0 * math.log10(rms_linear), 2) if rms_linear > SILENCE_LINEAR else SILENCE_DBFS
    crest_factor_db = (
        round(max(0.0, peak_dbfs - rms_dbfs), 2)
        if (peak_linear > SILENCE_LINEAR and rms_linear > SILENCE_LINEAR)
        else 0.0
    )
    headroom_db = round(max(0.0, -peak_dbfs), 2)
    duration_s = round(nframes / float(sample_rate), 3)
    verdict, verdict_detail = _meter_verdict(
        peak_linear,
        peak_dbfs,
        rms_dbfs,
        crest_factor_db,
        headroom_db,
        clipping_count,
    )

    return {
        "path": display_path,
        "bytes": file_bytes,
        "sample_rate": sample_rate,
        "channels": channels,
        "sample_width": sample_width,
        "bit_depth": sample_width * 8,
        "frames": nframes,
        "duration_s": duration_s,
        "peak_linear": round(peak_linear, 6),
        "peak_dbfs": peak_dbfs,
        "rms_dbfs": rms_dbfs,
        "crest_factor_db": crest_factor_db,
        "headroom_db": headroom_db,
        "clipping_sample_count": clipping_count,
        "verdict": verdict,
        "verdict_detail": verdict_detail,
    }
