"""Optional DAW assets. Listing is offline and never creates directories.

Composite releases can be supplied by the deployment under
<pack root>/_sources/<pack_id>.json as {"url":"https://...zip","sha256":"..."}
or {"sha256":"..."} beside <pack_id>.zip. These are trusted operator inputs,
never project, track or tool arguments. Archives contain paths relative to
the pack directory. Python workers use venv/{bin,Scripts}/python or the
stdlib interpreter. An optional wheels/ directory contains offline wheels.
"""
from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import ntpath
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import backends


class PackError(backends.BackendError):
    pass


def _pack(pid, name, category, size, vram, license, safe, summary, provides, strategy, urls, verify):
    return dict(pack_id=pid, name=name, category=category, size_mb=size, vram_gb=float(vram),
                license=license, commercial_safe=safe, summary=summary, provides=provides,
                install_strategy=strategy, urls=urls, verify_files=verify)


# Bundle URLs identify the component publishers. Platform-specific bundles
# require a release pin. Never treat a source page as an executable download.
PACK_CATALOG = {p["pack_id"]: p for p in (
    _pack("sfz-essentials", "SFZ Essentials", "instruments_sfz", 1500, 0, "CC0/CC-BY-3.0", True,
          "sfizz, 16-layer Salamander Grand Piano, Karoryfer/AVL acoustic drums and electric piano.",
          ["sfizz", "salamander_grand", "acoustic_drums", "electric_piano"], "sfz",
          ["https://github.com/sfztools/sfizz/releases",
           "https://github.com/sfzinstruments/SalamanderGrandPiano/archive/HEAD.zip",
           "https://github.com/sfzinstruments/virtuosity_drums/archive/HEAD.zip",
           "https://github.com/sfzinstruments/jlearman.jRhodes3c/archive/HEAD.zip"],
          ["*sfizz_render|*sfizz_render.exe|*sfizz_worker.py|*sfz_worker.py",
           "*salamander*.sfz", "*drum*.sfz|*virtuosity*.sfz", "*rhodes*.sfz|*electric*piano*.sfz"]),
    _pack("sfz-orchestral", "SFZ Orchestral", "instruments_sfz", 2400, 0, "CC0", True,
          "VSCO2 Community Edition / VCSL orchestra with strings, brass, woodwinds, timpani and harp.",
          ["strings", "brass", "woodwinds", "timpani", "harp"], "sfz",
          ["https://github.com/sgossner/VSCO-2-CE/archive/refs/tags/1.1.0.zip"], ["*.sfz"]),
    _pack("sfz-band-pro", "SFZ Band Pro", "instruments_sfz", 3500, 0,
          "CC-BY-NC-SA / Personal-Research", False,
          "Acoustic and DI electric guitars, upright and slap bass, solo brass, sax and choirs.",
          ["acoustic_guitar", "di_guitar", "upright_bass", "slap_bass", "solo_brass", "sax", "choirs"],
          "bundle", ["https://sfzinstruments.github.io/", "https://www.karoryfer.com/karoryfer-samples"],
          ["*guitar*.sfz", "*bass*.sfz", "*sax*.sfz", "*choir*.sfz"]),
    _pack("synth-surge-xt", "Surge XT", "synths_vst3", 320, 0, "GPL-3.0", True,
          "Wavetable, FM and analog synthesis with 2,800+ patches in an isolated worker.",
          ["surge_xt", "surgepy", "fxp"], "bundle",
          ["https://github.com/surge-synthesizer/surge/releases"],
          ["*surge-xt-cli*|*surgepy*|*worker.py", "*.fxp"]),
    _pack("vst3-studio-pack", "VST3 Studio Pack", "synths_vst3", 480, 0, "GPL-3.0/MIT", True,
          "Spotify pedalboard VST3 host, Dexed FM, NAM Neural Amp Modeler, Dragonfly Reverb and LSP.",
          ["pedalboard", "dexed", "nam", "dragonfly", "lsp"], "bundle",
          ["https://pypi.org/project/pedalboard/", "https://github.com/asb2m10/dexed/releases",
           "https://github.com/sdatkinson/NeuralAmpModelerPlugin/releases",
           "https://github.com/michaelwillis/dragonfly-reverb/releases", "https://lsp-plug.in/"],
          ["*pedalboard*|*worker.py", "*dexed*.vst3*", "*neural*amp*|*nam.vst3*", "*dragonfly*", "*lsp*"]),
    _pack("ir-convolution-pack", "Studio Convolution IRs", "studio_fx", 160, 0, "CC0/MIT", True,
          "EchoThief / OpenAIR hall, plate, chamber, spring and guitar cabinet impulse responses.",
          ["hall", "plate", "chamber", "spring", "guitar_cabinet"], "bundle",
          ["https://www.echothief.com/", "https://www.openair.hosted.york.ac.uk/"], ["*.wav"]),
    _pack("ai-basic-pitch", "Basic Pitch ONNX", "elastic_midi", 60, 0, "Apache-2.0", True,
          "Spotify Basic Pitch polyphonic audio-to-MIDI transcription with pitch bends.",
          ["basic_pitch", "audio_to_midi"], "venv", ["https://pypi.org/pypi/basic-pitch/0.4.0/json"],
          ["*nmp.onnx", "*python.exe|*/bin/python|*worker.py"]),
    _pack("ai-demucs-6s", "HTDemucs 6-Stem", "ai_stems", 1500, 4, "MIT", True,
          "HTDemucs vocals, drums, bass, guitar, piano and other stems plus htdemucs_ft.",
          ["htdemucs_6s", "htdemucs_ft"], "model",
          ["https://huggingface.co/adefossez/HTDemucs-6s", "https://huggingface.co/adefossez/HTDemucs-ft"],
          ["*6s/*.safetensors", "*ft/*.safetensors"]),
    _pack("ai-ace-base", "ACE-Step 1.5 Base", "ai_music", 5200, 8, "Apache-2.0", True,
          "Base checkpoint for in-context lego, extract and complete stems.",
          ["lego", "extract", "complete"], "model", ["https://huggingface.co/ACE-Music/acestep-v15-base"],
          ["*model.safetensors", "*config.json"]),
    _pack("ai-yue-vocals", "YuE Vocals", "ai_music", 9500, 16, "Apache-2.0 / Research", False,
          "YuE full-song singing vocal and lyric generation bridge.",
          ["yue", "vocals", "lyrics"], "model",
          ["https://huggingface.co/tensorbanana/YuE-s1-7B-anneal-en-icl-exl2",
           "https://huggingface.co/m-a-p/YuE-s2-1B-general"],
          ["*s1*/*.safetensors", "*s2*/*.safetensors"]),
    _pack("ai-critic-aesthetics", "Audiobox Aesthetics + SongEval", "ai_critic", 3000, 4,
          "CC-BY-4.0 + CC-BY-NC-SA", False,
          "Audiobox Aesthetics fidelity scoring (active in ai_critic); SongEval weights are staged/not active in ai_critic.",
          ["audiobox_aesthetics", "songeval"], "bundle",
          ["https://huggingface.co/facebook/audiobox-aesthetics", "https://github.com/ASLP-lab/SongEval"],
          ["*audiobox*/*|*audiobox*.pt", "*songeval*/*|*songeval*.pt"]),
    _pack("ai-critic-omni", "Omni Listening Critic", "ai_critic", 19000, 20,
          "Apache-2.0 / Model-License", True,
          "RTX 3090 audio-native listening via Qwen3-Omni-30B-A3B-Captioner or MiniCPM-o (Transformers safetensors).",
          ["omni", "audio_captioning", "listening_critic"], "model",
          ["https://huggingface.co/cyankiwi/Qwen3-Omni-30B-A3B-Captioner-AWQ-4bit"],
          ["*config.json", "*.safetensors|*pytorch_model*.bin"]),
)}

_RECEIPT = ".installed.json"
_WHEEL_SHA = "738adb503aae7fdfc7d1e1511aa0ce35052315f260a19531ef4c356708425db0"


def _entry(pack_id):
    if not isinstance(pack_id, str) or pack_id not in PACK_CATALOG:
        raise PackError("pack.unknown", f"Unknown pack_id {pack_id!r}")
    return PACK_CATALOG[pack_id]


def checked_path(path: Path) -> Path:
    """Check the lexical path before any mkdir, traversal or resolution."""
    path = Path(path)
    if ".." in path.parts or str(path).startswith(("\\\\", "//")):
        raise PackError("pack.unsafe_path", "Expected a local path without traversal")
    if backends.is_c_drive_path(path):
        raise PackError("pack.c_drive_forbidden", "Pack storage and prints must be off C: and /mnt/c")
    for part in (path, *path.absolute().parents):
        if part.is_symlink() or part.is_junction():
            raise PackError("pack.symlink_forbidden", "Pack and cache paths cannot traverse links")
    return path


def pack_storage_root(app_dir: Path) -> Path:
    configured = os.environ.get("AR_MODEL_ROOT", "").strip()
    system = Path("/var/lib/agent-rocko/models")
    if configured and not backends.is_c_drive_path(configured):
        root = Path(configured) / "daw"
    elif system.is_dir() and not backends.is_c_drive_path(system):
        root = system / "daw"
    else:
        root = Path(app_dir) / "data/runtime/packs"
    return checked_path(root)


_PAGE_CACHE_DROP_MIN_BYTES = 4 * 1024 * 1024


def _release_read_cache(path: Path) -> None:
    """Advise the OS to drop page-cache pages for large pack files (>= 4 MiB)."""
    fadvise = getattr(os, "posix_fadvise", None)
    dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
    if fadvise is None or dontneed is None:
        return
    try:
        if path.stat().st_size < _PAGE_CACHE_DROP_MIN_BYTES:
            return
        with path.open("rb") as stream:
            fadvise(stream.fileno(), 0, 0, dontneed)
    except OSError:
        pass


def _sha(path):
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    _release_read_cache(path)
    return digest


def _files(root):
    # Never descend into a junction, even if it points at another managed pack.
    def fail(exc):
        raise exc
    for parent, dirs, files in os.walk(root, onerror=fail, followlinks=False):
        for name in dirs + files:
            path = Path(parent) / name
            if path.is_symlink() or path.is_junction():
                raise PackError("pack.symlink_forbidden", f"Linked pack entry {name}")
        for name in files:
            path = Path(parent) / name
            if not path.is_file():
                raise PackError("pack.unsafe_path", f"Unexpected pack entry {name}")
            if path != root / _RECEIPT:
                yield path.relative_to(root).as_posix(), path


def _matches(files, spec):
    return all(any(fnmatch.fnmatchcase(f.lower(), pattern.lower())
                   for pattern in requirement.split("|") for f in files if files[f]["size"])
               for requirement in spec["verify_files"])


def _receipt(root, spec):
    path = checked_path(root / _RECEIPT)
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if (isinstance(data, dict) and data.get("pack_id") == spec["pack_id"]
            and data.get("manager") == "rocko-daw" and isinstance(data.get("files"), dict)
            and data["files"]):
        return data
    return None


def _live(root, spec):
    receipt = _receipt(root, spec)
    if not receipt:
        return False
    # Check actual entries and sizes. Rehash changed files instead of reading
    # multi-GB model weights on every catalog open.
    files = receipt["files"]
    found = set()
    for name, path in _files(root):
        if name not in files:
            return False
        info = path.stat()
        saved = files[name]
        if (info.st_size != saved["size"] or
                (info.st_mtime_ns != saved["mtime_ns"] and _sha(path) != saved["sha256"])):
            return False
        found.add(name)
    return found == files.keys() and _matches(files, spec)


def list_packs(app_dir, *, category=None, commercial_only=False, installed_only=False):
    root = pack_storage_root(app_dir)
    packs = []
    for pid, spec in PACK_CATALOG.items():
        if category and spec["category"] != category or commercial_only and not spec["commercial_safe"]:
            continue
        try:
            installed = _live(root / pid, spec)
        except (OSError, ValueError, TypeError, KeyError, PackError):
            installed = False
        if installed_only and not installed:
            continue
        bundle = spec["install_strategy"] == "bundle"
        pinned = (root / "_sources" / f"{pid}.json").is_file()
        packs.append(dict(copy.deepcopy(spec), installed=installed,
                          source="local_index" if pinned else "release" if bundle else "upstream",
                          status="installed" if installed else "missing"))
    return packs


def worker_env(work):
    """Keep caches, temporary wheels and worker profiles on pack/print storage."""
    base = str(checked_path(work).absolute())
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "PIP_"))}
    for key in ("TMP", "TEMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "HF_HOME", "TORCH_HOME",
                "NUMBA_CACHE_DIR", "MPLCONFIGDIR", "PIP_CACHE_DIR"):
        env[key] = base
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", PIP_CONFIG_FILE=os.devnull,
               PIP_DISABLE_PIP_VERSION_CHECK="1")
    return env


def _https(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise PackError("pack.bad_url", "Pack downloads require HTTPS without credentials")
    return url


class _Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, _https(newurl))


def _open(url, timeout):
    return urllib.request.build_opener(_Redirect()).open(_https(url), timeout=timeout)


def _open_range(url, timeout, start_byte):
    req = urllib.request.Request(_https(url), headers={"Range": f"bytes={start_byte}-"})
    return urllib.request.build_opener(_Redirect()).open(req, timeout=timeout)


def _metadata(url, timeout):
    with _open(url, timeout) as stream:
        return json.loads(stream.read(4 << 20))


def _download_file(url, dest, *, max_bytes, timeout_seconds, sha256=None):
    # Support HTTP Range resume on transient remote disconnects (e.g. multi-GB HF shards)
    # while preserving exact 2-arg _open(url, timeout), byte-budget, HTTPS-only redirect, and SHA-256 enforcement.
    last_exc = None
    for attempt in range(5):
        pos = dest.stat().st_size if dest.is_file() else 0
        if pos > max_bytes:
            raise PackError("pack.too_large", "Download exceeds pack budget")
        try:
            opener = _open_range(url, timeout_seconds, pos) if pos > 0 else _open(url, timeout_seconds)
            with opener as stream:
                status = getattr(stream, "status", 200)
                if pos > 0 and status != 206:
                    pos = 0
                mode = "ab" if (pos > 0 and status == 206) else ("wb" if dest.exists() else "xb")
                with dest.open(mode) as out:
                    while chunk := stream.read(1024 * 1024):
                        if out.tell() + len(chunk) > max_bytes:
                            raise PackError("pack.too_large", "Download exceeds pack budget")
                        out.write(chunk)
            last_exc = None
            break
        except PackError:
            raise
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and dest.is_file() and dest.stat().st_size > 0:
                last_exc = None
                break
            last_exc = exc
            if attempt >= 4 or (400 <= exc.code < 500 and exc.code != 429):
                raise
        except OSError as exc:
            last_exc = exc
            if attempt >= 4:
                raise
    if last_exc is not None:
        raise last_exc
    # Validate the persisted bytes too, including data-only archives for
    # which upstream supplies no digest. Executables require a publisher pin.
    actual = _sha(dest) if dest.is_file() else ""
    _release_read_cache(dest)
    expected = sha256 or actual
    if not dest.is_file() or not dest.stat().st_size or actual != expected:
        raise PackError("pack.checksum", "SHA-256 verification failed")
    return expected


def _relative(name):
    if (not name or "\\" in name or ":" in name or "\0" in name or
            any(part in ("", ".", "..") or part.endswith((" ", ".")) or
                ntpath.isreserved(part) for part in name.split("/"))):
        raise PackError("pack.unsafe_path", f"Unsafe pack entry {name!r}")
    return Path(name)


def _unzip(archive, dest, budget, *, samples_only=False):
    with zipfile.ZipFile(archive) as z:
        for info in z.infolist():
            sub = _relative(info.filename.removesuffix("/"))
            mode = info.external_attr >> 16
            if stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise PackError("pack.symlink_forbidden", "Links and special files are forbidden")
            if info.is_dir():
                continue
            budget -= info.file_size
            if budget < 0:
                raise PackError("pack.too_large", "Expanded archive exceeds pack budget")
            if samples_only and sub.suffix.lower() not in (
                ".sfz", ".sf2", ".inc", ".wav", ".flac", ".ogg", ".aif", ".aiff",
                ".txt", ".md", ".xml", ".png", ".jpg", ".pdf", ".rtf", ".license"
            ) and not sub.name.lower().startswith(("license", "copying")):
                continue
            path = dest / sub
            path.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as stream, path.open("xb") as out:
                shutil.copyfileobj(stream, out, 1024 * 1024)
            if not samples_only and mode & 0o111:
                path.chmod(0o755)
    return budget


def _python_install(dest, work, timeout, packages):
    def run(*cmd):
        proc = subprocess.run(cmd, cwd=work, env=worker_env(work), timeout=timeout,
                              capture_output=True, text=True, errors="replace", check=False)
        if proc.returncode:
            raise PackError("pack.venv_failed", (proc.stderr or proc.stdout or "venv failed")[-400:])

    venv = dest / "venv"
    run(sys.executable, "-I", "-B", "-m", "venv", "--copies", str(venv))
    # CPython on 64-bit Linux adds this compatibility link even with --copies.
    alias = venv / "lib64"
    if alias.is_symlink() and os.readlink(alias) == "lib":
        alias.unlink()
    python = backends._venv_python(venv)
    if not python:
        raise PackError("pack.venv_failed", "No interpreter in pack environment")
    pip = [str(python), "-I", "-B", "-m", "pip", "install", "--no-cache-dir", "--no-compile"]
    if packages:
        run(*pip, "--no-index", "--no-deps", *(str(p) for p in packages))
    else:
        # Basic Pitch's default dependency set can force TensorFlow. Install
        # the verified wheel separately and use only its ONNX inference path.
        run(*pip, "--no-deps", str(next(work.glob("basic_pitch-*.whl"))))
        run(*pip, "onnxruntime", "librosa", "mir_eval", "pretty_midi", "resampy",
            "scikit-learn", "scipy", "typing_extensions", "setuptools<81")
        run(str(python), "-I", "-B", "-c", "import onnxruntime, basic_pitch.inference")


def _models(spec, dest, timeout, budget):
    for url in spec["urls"]:
        repo = url.removeprefix("https://huggingface.co/")
        meta = _metadata(f"https://huggingface.co/api/models/{repo}?blobs=true", timeout)
        commit = meta["sha"]
        if not re.fullmatch("[0-9a-f]{40}", commit):
            raise PackError("pack.bad_source", "Invalid model revision")
        for item in meta["siblings"]:
            name = item["rfilename"]
            if "exl2" in repo and not name.startswith("4.0bpw/"):
                continue
            if not name.lower().endswith((".safetensors", ".json", ".txt", ".model", ".yaml", ".md", "silence_latent.pt")):
                continue
            path = dest / repo.split("/")[-1] / _relative(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            expected = item.get("lfs", {}).get("sha256")
            if name.endswith((".safetensors", ".pt")) and not expected:
                raise PackError("pack.checksum", "Publisher omitted model SHA-256")
            _download_file(f"{url}/resolve/{commit}/{urllib.parse.quote(name)}", path,
                           max_bytes=budget, timeout_seconds=timeout, sha256=expected)
            budget -= path.stat().st_size


def _release(repo, names, timeout):
    """Resolve only a publisher's named platform asset with a full SHA-256."""
    releases = _metadata(f"https://api.github.com/repos/{repo}/releases", timeout)
    for release in releases:
        if release.get("draft"):
            continue
        for asset in release["assets"]:
            digest = asset.get("digest") or ""
            if (any(fnmatch.fnmatchcase(asset["name"], name) for name in names)
                    and re.fullmatch("sha256:[a-f0-9]{64}", digest)):
                return dict(url=asset["browser_download_url"], sha256=digest[7:])
    return None


def _sfizz(dest, work, timeout):
    suffix = {"win32": "win64.zip", "darwin": "macos.tar.gz", "linux": "linux.tar.gz"}.get(sys.platform)
    pin = _release("sfztools/sfizz", ["sfizz-*-" + suffix], timeout) if suffix else None
    if not pin:
        raise PackError("pack.source_required", "No verified sfizz renderer for this platform. Supply an Essentials bundle.")
    archive = work / suffix
    budget = 256 << 20
    _download_file(pin["url"], archive, max_bytes=budget, timeout_seconds=timeout, sha256=pin["sha256"])
    folder = dest / "bin"
    folder.mkdir()

    def copy_member(name, size, stream):
        nonlocal budget
        budget -= size
        if budget < 0:
            raise PackError("pack.too_large", "sfizz archive exceeds pack budget")
        path = folder / _relative(name).name
        with stream, path.open("xb") as out:
            shutil.copyfileobj(stream, out, 1024 * 1024)
        if path.name == "sfizz_render":
            path.chmod(0o755)

    if suffix.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            for item in z.infolist():
                if item.filename.lower().endswith(("sfizz_render.exe", ".dll")):
                    if stat.S_ISLNK(item.external_attr >> 16):
                        raise PackError("pack.symlink_forbidden", "Linked sfizz binary")
                    copy_member(item.filename, item.file_size, z.open(item))
    else:
        with tarfile.open(archive, "r:gz") as tar:
            for item in tar:
                if item.isfile() and (item.name.endswith("sfizz_render") or
                                      re.search(r"\.(so(\.[0-9.]+)?|dylib)$", item.name)):
                    copy_member(item.name, item.size, tar.extractfile(item))
    if not any((folder / name).is_file() for name in ("sfizz_render", "sfizz_render.exe")):
        raise PackError("pack.incomplete", "sfizz release did not contain sfizz_render")


def _populate(spec, dest, work, source, timeout):
    budget = spec["size_mb"] * 3 * 1024**2
    strategy = spec["install_strategy"]
    if source.is_file() or strategy == "bundle":
        if source.is_file():
            pin = json.loads(source.read_text("utf-8"))
        else:
            pid = spec["pack_id"]
            system = platform.system().lower()
            arch = platform.machine().lower().replace("amd64", "x86_64")
            pin = _release("aivrar/rocko-daw", [f"{pid}-{system}-{arch}.zip", f"{pid}.zip"], timeout)
        if not isinstance(pin, dict):
            raise PackError("pack.source_required", f"No published bundle. Configure a verified release at {source}")
        digest = pin.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise PackError("pack.checksum", "Release requires a SHA-256 pin")
        if pin.get("url"):
            archive = work / "release.zip"
            _download_file(pin["url"], archive, max_bytes=budget, timeout_seconds=timeout, sha256=digest)
        else:
            archive = checked_path(source.with_suffix(".zip"))
            if archive.stat().st_size > budget or _sha(archive) != digest:
                raise PackError("pack.checksum", "Local archive SHA-256 verification failed")
        _unzip(archive, dest, budget)
        wheels = sorted((dest / "wheels").glob("*.whl"))
        if wheels:
            _python_install(dest, work, timeout, wheels)
            shutil.rmtree(dest / "wheels")
    elif strategy == "model":
        _models(spec, dest, timeout, budget)
    elif strategy == "venv":
        meta = _metadata(spec["urls"][0], timeout)
        url = next((u["url"] for u in meta["urls"] if u["digests"]["sha256"] == _WHEEL_SHA), None)
        if not url:
            raise PackError("pack.checksum", "Pinned Basic Pitch wheel unavailable")
        _download_file(url, work / "basic_pitch-0.4.0-py2.py3-none-any.whl",
                       max_bytes=budget, timeout_seconds=timeout, sha256=_WHEEL_SHA)
        _python_install(dest, work, timeout, [])
    elif strategy == "sfz":
        if spec["pack_id"] == "sfz-essentials":
            _sfizz(dest, work, timeout)
        for i, url in enumerate(spec["urls"]):
            if not url.endswith(".zip"):
                continue
            archive = work / f"{i}.zip"
            _download_file(url, archive, max_bytes=budget, timeout_seconds=timeout)
            budget = _unzip(archive, dest, budget, samples_only=True)
            archive.unlink()
    else:
        raise PackError("pack.source_required", f"Configure a verified {spec['name']} release at {source}")


def _owned(root, spec):
    receipt = _receipt(root, spec)
    if not receipt:
        raise PackError("pack.unmanaged", "No Rocko installation receipt. Leaving the directory intact.")
    for name, path in _files(root):
        expected = receipt["files"].get(name)
        if not isinstance(expected, dict) or _sha(path) != expected.get("sha256"):
            raise PackError("pack.unmanaged", f"Unmanaged or edited file {name}. Keeping the pack intact.")


def install_pack(app_dir, pack_id, *, accept_license=False, allow_non_commercial=True, timeout_seconds=300):
    spec = _entry(pack_id)
    if accept_license is not True:
        raise PackError("pack.license_required", "Review the pack license and set accept_license=True")
    if not spec["commercial_safe"] and allow_non_commercial is not True:
        raise PackError("pack.non_commercial", "Personal/research packs are disabled")
    if type(timeout_seconds) not in (int, float) or not 0 < timeout_seconds <= 86400:
        raise PackError("pack.bad_timeout", "Expected a positive timeout up to 86400 seconds")
    root = pack_storage_root(app_dir).absolute()
    target = checked_path(root / pack_id)
    source = checked_path(root / "_sources" / (pack_id + ".json"))
    try:
        root.mkdir(parents=True, exist_ok=True)
        if target.exists() and not _receipt(target, spec):
            raise PackError("pack.unmanaged", "Refusing to replace an unmanaged directory")
        with tempfile.TemporaryDirectory(dir=root, prefix=".stage-") as tmp:
            work = Path(tmp)
            dest = work / pack_id
            dest.mkdir()
            _populate(spec, dest, work, source, timeout_seconds)
            files = {}
            for name, path in _files(dest):
                info = path.stat()
                files[name] = dict(size=info.st_size, mtime_ns=info.st_mtime_ns, sha256=_sha(path))
            if not _matches(files, spec):
                raise PackError("pack.incomplete", f"Missing required assets for {pack_id}")
            receipt = dict(manager="rocko-daw", pack_id=pack_id, license=spec["license"],
                           installed_at=backends._utc_now(), files=files)
            (dest / _RECEIPT).write_text(json.dumps(receipt, sort_keys=True), "utf-8")
            if checked_path(target).exists():
                _owned(target, spec)
            backends._swap_dir_with_backup(target, dest)
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, tarfile.TarError,
            subprocess.SubprocessError) as exc:
        raise PackError("pack.install_failed", str(exc)) from exc
    return dict(ok=True, pack_id=pack_id, installed=True, status="installed", files=len(files))


def remove_pack(app_dir, pack_id):
    spec = _entry(pack_id)
    target = checked_path(pack_storage_root(app_dir) / pack_id)
    removed = target.exists()
    if removed:
        _owned(target, spec)
        shutil.rmtree(target)
    return dict(ok=True, pack_id=pack_id, installed=False, removed=removed, status="missing")
