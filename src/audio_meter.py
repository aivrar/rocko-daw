"""Streaming PCM and IEEE float loudness, with optional FFmpeg decoding."""
from __future__ import annotations

from contextlib import contextmanager
import math
from pathlib import Path
import re
import shutil
import struct
import subprocess
from typing import Any
import wave

import backends

MAX_WAV_BYTES = 4 * 1024 * 1024 * 1024
_WAV_BITS = {1: (8, 16, 24, 32), 3: (32, 64)}
_FLOAT32_MAX = 3.4028234663852886e38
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

    if any(_is_link(p) for p in (app_dir, *app_dir.absolute().parents)):
        raise AudioMeterError("audio_meter.symlink_forbidden", "DAW directory must not traverse symlinks")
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
            if (ws_cand.is_absolute() and not any(_is_link(p) for p in (ws_cand, *ws_cand.parents))
                    and ws_cand.is_dir()):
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
    if target.suffix.lower() not in (".wav", ".flac", ".mp3", ".ogg"):
        raise AudioMeterError("audio_meter.invalid_wav", "Expected a WAV, FLAC, MP3 or Ogg file")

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


class _WavReader:
    """Seekable little-endian RIFF audio. Never allocate from a chunk's declared size."""

    def __init__(self, stream):
        self.stream = stream
        size = stream.seek(0, 2)
        if not 12 <= size <= MAX_WAV_BYTES:
            raise wave.Error("WAV file size out of bounds")
        stream.seek(0)
        riff, length, kind = struct.unpack("<4sI4s", self._read(12))
        end = 8 + length
        if riff != b"RIFF" or kind != b"WAVE" or end > size:
            raise wave.Error("Invalid or truncated RIFF/WAVE header")
        self._stride = 0
        for _ in range(65536):  # Bound work even for a file full of empty chunks.
            if stream.tell() + 8 > end:
                break
            name, length = struct.unpack("<4sI", self._read(8))
            start = stream.tell()
            if start + length > end:
                raise wave.Error("WAV chunk exceeds RIFF bounds")
            if name == b"fmt ":
                self._read_format(length)
            elif name == b"data":
                if not self._stride or not length or length % self._stride:
                    raise wave.Error("Missing WAV format or incomplete audio frames")
                self.frames = length // self._stride
                self._offset, self._pos = start, 0
                return
            stream.seek(start + length + (length & 1))
        raise wave.Error("Missing WAV data or too many RIFF chunks")

    def _read_format(self, length: int) -> None:
        if self._stride or length < 16 or length == 17:
            raise wave.Error("Invalid WAV format chunk")
        fmt = self._read(min(length, 40))
        tag, channels, rate, byte_rate, stride, bits = struct.unpack_from("<HHIIHH", fmt)
        extra = struct.unpack_from("<H", fmt, 16)[0] if length >= 18 else 0
        if extra and extra + 18 > length:
            raise wave.Error("Truncated WAV format extension")
        if tag == 0xFFFE:
            # KSDATAFORMAT_SUBTYPE_PCM and IEEE_FLOAT differ only in Data1.
            if extra < 22 or fmt[28:40] != bytes.fromhex("00001000800000aa00389b71"):
                raise wave.Error("Invalid extensible WAV subtype")
            tag = struct.unpack_from("<I", fmt, 24)[0]
            valid = struct.unpack_from("<H", fmt, 18)[0]
            if valid > bits or (tag == 3 and valid not in (0, bits)):
                raise wave.Error("Invalid WAV valid bit count")
        if bits not in _WAV_BITS.get(tag, ()):
            raise wave.Error("Unsupported WAV encoding or sample width")
        if (not 1 <= channels <= 64 or not rate or stride != channels * (bits // 8)
                or byte_rate != rate * stride):
            raise wave.Error("Invalid WAV channel count, rate or block alignment")
        self.is_float = tag == 3
        self.channels, self.width, self.rate = channels, bits // 8, rate
        self._stride = stride

    def _read(self, size: int) -> bytes:
        data = self.stream.read(size)
        if len(data) != size:
            raise wave.Error("Truncated WAV payload")
        return data

    def setpos(self, frame: int) -> None:
        if not 0 <= frame <= self.frames:
            raise wave.Error("WAV position out of bounds")
        self.stream.seek(self._offset + frame * self._stride)
        self._pos = frame

    def readframes(self, count: int) -> bytes:
        count = max(0, min(count, self.frames - self._pos))
        data = self._read(count * self._stride)
        self._pos += count
        return data


@contextmanager
def open_wav(path: Path):
    """Open a bounded, seekable PCM or float WAV without an external decoder."""
    with Path(path).open("rb") as stream:
        yield _WavReader(stream)


def decode_float_samples(raw: bytes, width: int) -> list[float]:
    """Keep floating-point overs, but reject non-finite or unrepresentable DSP inputs."""
    samples = [x for x, in struct.iter_unpack("<f" if width == 4 else "<d", raw)]
    if not all(abs(x) <= _FLOAT32_MAX for x in samples):
        raise wave.Error("Invalid IEEE float WAV sample")
    return samples


def decode_float_stereo(raw: bytes, width: int, channels: int) -> tuple[list[float], list[float]]:
    samples = decode_float_samples(raw, width)
    if channels == 1:
        return samples, list(samples)
    return samples[::channels], samples[1::channels]


class _WavePipe:
    """Supply tell() so wave can skip metadata on a forward-only FFmpeg pipe."""

    def __init__(self, stream):
        self.stream = stream
        self.position = 0

    def read(self, size):
        data = self.stream.read(size)
        self.position += len(data)
        return data

    def tell(self):
        return self.position

    def seek(self, offset, whence=0):
        # wave falls back to discarding metadata bytes on OSError.
        raise OSError("Forward-only audio stream")


@contextmanager
def _pcm_reader(app_dir: Path, target: Path):
    """FFmpeg's streaming WAV header carries the native clock and channel count.

    Its frame count is a placeholder, so count the decoded frames through EOF.
    """
    if target.suffix.lower() == ".wav":
        with open_wav(target) as wav:
            yield wav, wav.frames
        return
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise AudioMeterError("audio_meter.ffmpeg_missing", "FFmpeg is required for compressed audio")
    backends.assert_off_c_drive(target, "meter input")
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe",
           "-f", target.suffix[1:].lower(), "-i", str(target), "-map", "0:a:0",
           "-map_metadata", "-1", "-c:a", "pcm_s24le", "-f", "wav", "pipe:1"]
    env = backends.runtime_tmp_env(app_dir, create_dirs=False)[0]
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=env) as proc:
        try:
            with wave.open(_WavePipe(proc.stdout), "rb") as wav:
                if wav.getsampwidth() != 3:
                    raise AudioMeterError("audio_meter.invalid_wav", "Expected decoded PCM24")
                yield wav, None
            if proc.stdout.read(1):
                raise AudioMeterError("audio_meter.too_large", "Decoded audio exceeds the PCM limit")
            if proc.wait(timeout=10):
                raise AudioMeterError("audio_meter.invalid_wav", "FFmpeg could not decode the full stream")
        except subprocess.TimeoutExpired as exc:
            raise AudioMeterError("audio_meter.invalid_wav", "FFmpeg timed out") from exc
        finally:
            if proc.poll() is None:
                proc.kill()


def _meter_verdict(
    peak_linear: float,
    peak_dbfs: float,
    rms_dbfs: float,
    crest_factor_db: float,
    headroom_db: float,
    clipping_count: int,
    true_peak_dbtp: float | None = None,
    integrated_lufs: float | None = None,
) -> tuple[str, str]:
    tp = peak_dbfs if true_peak_dbtp is None else true_peak_dbtp
    if tp > 0.0:
        return "clipping", f"True peak {tp:.2f} dBTP exceeds full scale. Reduce master gain."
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
    if tp > -1.0 or headroom_db < 1.0 or peak_dbfs > -1.0:
        return (
            "hot_master",
            f"Hot level ({tp:.2f} dBTP true peak, {headroom_db:.2f} dB sample headroom). "
            "Target at least 1.0 dB peak headroom before codec or 48 kHz mastering.",
        )
    if peak_dbfs < -18.0:
        return (
            "quiet",
            f"Low output level ({peak_dbfs:.2f} dBFS peak, {rms_dbfs:.2f} dBFS RMS). "
            "Raise mix gain toward -6.0..-1.5 dBFS peak.",
        )
    loudness = f", {integrated_lufs:.2f} LUFS" if integrated_lufs is not None else ""
    return (
        "healthy_headroom",
        f"Healthy mastering headroom ({peak_dbfs:.2f} dBFS peak, {rms_dbfs:.2f} dBFS RMS, "
        f"{crest_factor_db:.2f} dB crest factor{loudness}).",
    )


def _k_coefficients(rate: int) -> tuple:
    """BS.1770 shelf and RLB, bilinear prewarping with De Man's design parameters."""
    rate = max(rate, 4000)
    k = math.tan(math.pi * 1681.9744509555319 / rate)
    damping = k / 0.7071752369554193
    high = 10 ** (3.99984385397 / 20)
    mid = high ** 0.4996667741545416
    d = 1 + damping + k * k
    shelf = ((high + mid * damping + k * k) / d, 2 * (k * k - high) / d,
             (high - mid * damping + k * k) / d, 2 * (k * k - 1) / d,
             (1 - damping + k * k) / d)
    k = math.tan(math.pi * 38.13547087613982 / rate)
    damping = k / 0.5003270373253953
    d = 1 + damping + k * k
    # The reference RLB numerator is exactly (1, -2, 1).
    return (*shelf, 2 * (k * k - 1) / d, (1 - damping + k * k) / d)


def _phase(fraction: float) -> tuple[float, ...]:
    """DC-normalized, Blackman-windowed sinc between samples 7 and 8."""
    taps = []
    for i in range(16):
        x = math.pi * (i - 7 - fraction)
        window = 0.42 + 0.5 * math.cos(x / 8) + 0.08 * math.cos(x / 4)
        taps.append(window * math.sin(x) / x)
    return tuple(t / sum(taps) for t in taps)


_PHASES = tuple(_phase(f) for f in (0.25, 0.5, 0.75))


class _ProgramMeter:
    """Continuous per-channel filters and interpolation across arbitrary PCM reads."""

    def __init__(self, rate: int, channels: int):
        self.coeffs = _k_coefficients(rate)
        self.states = [(0.0,) * 4] * channels
        self.history = [[] for _ in range(channels)]
        self.hop = max(1, round(rate / 10))
        self.partial = 0
        self.energy = 0.0
        self.hops = []
        self.blocks = []
        self.short_term = []
        self.peak = self.ll = self.rr = self.lr = 0.0

    def _interpolate(self, ch, data, final):
        buf = (self.history[ch] or [data[0]] * 7) + data
        if final:
            buf.extend([data[-1]] * 7)
        quarter, half, three_quarters = _PHASES
        dot = math.sumprod
        peak = self.peak
        for i in range(len(buf) - 15):
            span = buf[i:i + 16]
            peak = max(peak, abs(dot(span, quarter)), abs(dot(span, half)),
                       abs(dot(span, three_quarters)))
        self.peak = peak
        self.history[ch] = buf[-15:]

    def add(self, samples, final):
        channels = len(self.states)
        frames = len(samples) // channels
        if channels >= 2:
            left, right = samples[::channels], samples[1::channels]
            self.ll += math.sumprod(left, left)
            self.rr += math.sumprod(right, right)
            self.lr += math.sumprod(left, right)

        b0, b1, b2, a1, a2, r1, r2 = self.coeffs
        # Conventional WAV order: L R C [LFE] Ls Rs. LFE is excluded from LUFS.
        energy = [0.0] * frames
        for ch in range(channels):
            data = samples[ch::channels]
            self._interpolate(ch, data, final)
            if channels >= 6 and ch == 3:
                continue
            weight = 1.41 if ch >= (2 if channels == 4 else 3) else 1.0
            s1, s2, h1, h2 = self.states[ch]
            for i, x in enumerate(data):
                y = b0 * x + s1
                s1, s2 = b1 * x - a1 * y + s2, b2 * x - a2 * y
                z = y + h1
                h1, h2 = h2 - 2 * y - r1 * z, y - r2 * z
                energy[i] += weight * z * z
            self.states[ch] = s1, s2, h1, h2

        # Each group of four consecutive 100 ms hops is one gating block.
        start = 0
        while start < frames:
            end = min(frames, start + self.hop - self.partial)
            self.energy += sum(energy[start:end])
            self.partial += end - start
            start = end
            if self.partial == self.hop:
                self.hops.append(self.energy)
                self.partial = 0
                self.energy = 0.0
                if len(self.hops) >= 4:
                    self.blocks.append(sum(self.hops[-4:]) / (4 * self.hop))
                if len(self.hops) == 30:
                    self.short_term.append(sum(self.hops) / (30 * self.hop))
                    self.hops.pop(0)

    def window_levels(self):
        """400 ms and 3 s maxima, plus EBU Tech 3342 gated short-term range."""
        preview = (sum(self.hops) + self.energy) / (len(self.hops) * self.hop + self.partial)
        short = self.short_term or [preview]

        def lufs(power):
            return round(max(-70.0, -0.691 + 10 * math.log10(max(1e-12, power))), 2)

        audible = [v for v in short if v >= 10 ** ((-70 + 0.691) / 10)]
        lra = 0.0
        if audible:
            threshold = sum(audible) / len(audible) * 0.01  # -20 LU relative gate
            gated = sorted(v for v in audible if v >= threshold)
            last = len(gated) - 1
            low, high = gated[int(0.10 * last + 0.5)], gated[int(0.95 * last + 0.5)]
            lra = round(10 * math.log10(high / low), 2)
        return dict(momentary_max_lufs=lufs(max(self.blocks, default=preview)),
                    short_term_max_lufs=lufs(max(short)), loudness_range_lu=lra)

    def integrated_lufs(self):
        # For short previews use the available programme as one block.
        blocks = self.blocks or [(sum(self.hops) + self.energy) /
                                 (len(self.hops) * self.hop + self.partial)]
        absolute = 10 ** ((-70 + 0.691) / 10)
        audible = [v for v in blocks if v > absolute]
        if not audible:
            return -70.0
        relative = sum(audible) / len(audible) * 0.1
        gated = [v for v in audible if v > relative]
        return round(-0.691 + 10 * math.log10(sum(gated) / len(gated)), 2)

    def correlation(self):
        if len(self.states) == 1:
            return 1.0
        norm = math.sqrt(self.ll * self.rr)
        return round(max(-1.0, min(1.0, self.lr / norm)), 6) if norm else 0.0


def analyze_wav(
    app_dir: Path,
    args: dict[str, Any],
    *,
    workspace_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Analyze bounded chunks of audio with continuous filters and true-peak history."""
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
        with _pcm_reader(app_dir, target) as (wf, nframes):
            if isinstance(wf, _WavReader):
                channels, sample_width, sample_rate = wf.channels, wf.width, wf.rate
                is_float = wf.is_float
            else:
                channels, sample_width, sample_rate = wf.getparams()[:3]
                is_float = False  # FFmpeg pipe is always PCM24.
            if sample_rate <= 0 or channels <= 0 or nframes == 0:
                raise AudioMeterError("audio_meter.invalid_wav", "WAV file contains zero audio frames")

            peak_linear = 0.0
            sum_sq = 0.0
            total_samples = 0
            clipping_count = 0
            frame_bytes = channels * sample_width

            if nframes is not None and nframes * frame_bytes > file_bytes:
                raise AudioMeterError("audio_meter.invalid_wav", "Declared PCM data exceeds file size")
            chunk_frames = min(CHUNK_FRAMES, max(1, 262144 // frame_bytes))
            meter = _ProgramMeter(sample_rate, channels)
            raw = wf.readframes(chunk_frames)
            while raw:
                usable = len(raw)
                if usable % frame_bytes:
                    raise AudioMeterError("audio_meter.invalid_wav", "Incomplete PCM frame")

                scale = 1.0 / (1 << (8 * sample_width - 1))
                if is_float:
                    samples = decode_float_samples(raw, sample_width)
                elif sample_width == 1:
                    samples = [(b - 128) * scale for b in raw]
                elif sample_width == 3:
                    samples = [int.from_bytes(raw[i:i + 3], "little", signed=True) * scale
                               for i in range(0, usable, 3)]
                else:
                    fmt = "h" if sample_width == 2 else "i"
                    samples = [s * scale for s in struct.unpack(f"<{usable // sample_width}{fmt}", raw)]
                for norm in samples:
                    av = abs(norm)
                    if av > peak_linear:
                        peak_linear = av
                    if av >= clip_linear or (sample_width == 1 and clip_dbfs_arg is None and norm == 127 / 128):
                        clipping_count += 1
                    sum_sq += norm * norm
                total_samples += len(samples)
                raw = wf.readframes(chunk_frames)
                meter.add(samples, not raw)
            if nframes is None:
                nframes = total_samples // channels
    except AudioMeterError:
        raise
    except (wave.Error, struct.error, OSError, EOFError, RuntimeError, ValueError, OverflowError) as exc:
        raise AudioMeterError("audio_meter.invalid_wav", f"Invalid WAV file: {exc}") from None

    if not total_samples or total_samples != nframes * channels:
        raise AudioMeterError("audio_meter.invalid_wav", "Truncated PCM data")

    true_peak = max(peak_linear, meter.peak)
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
    true_peak_dbtp = 20 * math.log10(max(SILENCE_LINEAR, true_peak))
    integrated_lufs = meter.integrated_lufs()
    verdict, verdict_detail = _meter_verdict(
        peak_linear,
        peak_dbfs,
        rms_dbfs,
        crest_factor_db,
        headroom_db,
        clipping_count,
        true_peak_dbtp,
        integrated_lufs,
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
        "true_peak_dbtp": round(true_peak_dbtp, 2),
        "integrated_lufs": integrated_lufs,
        **meter.window_levels(),
        "stereo_correlation": meter.correlation(),
        "rms_dbfs": rms_dbfs,
        "crest_factor_db": crest_factor_db,
        "headroom_db": headroom_db,
        "clipping_sample_count": clipping_count,
        "verdict": verdict,
        "verdict_detail": verdict_detail,
    }
