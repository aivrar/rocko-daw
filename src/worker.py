"""Offline model workers. The on-disk lease belongs to a device, not a CUDA ordinal."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import csv
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time

import audio_analysis
import backends
import instrument_packs


class WorkerError(backends.BackendError):
    pass


def _gpu_order(gpu):
    return -gpu["vram_total_mb"], gpu["uuid"]


def discover_gpus() -> list[dict]:
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,uuid,name,memory.total,memory.free",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if proc.returncode:
            return []
        cards = []
        for row in csv.reader(proc.stdout.splitlines(), skipinitialspace=True):
            if len(row) != 5:
                continue
            index, uuid, name, total, free = (field.strip() for field in row)
            if not (index.isdecimal() and total.isdecimal() and free.isdecimal()
                    and re.fullmatch(r"[a-zA-Z0-9_-]+", uuid)):
                continue
            cards.append(dict(index=int(index), uuid=uuid, name=name,
                              vram_total_mb=int(total), vram_free_mb=int(free)))
        return sorted(cards, key=_gpu_order)
    except (OSError, subprocess.SubprocessError, ValueError, csv.Error):
        return []


def assign_gpu_roles(gpus: list[dict] | None = None) -> dict:
    cards = sorted(discover_gpus() if gpus is None else gpus, key=_gpu_order)
    primary = cards[0]["uuid"] if cards else None
    roles = {"primary_24g": primary, "aux_12g": cards[1]["uuid"] if len(cards) > 1 else primary}
    # Hide inherited ordinals if the device query failed.
    env = {role: {"CUDA_DEVICE_ORDER": "PCI_BUS_ID", "CUDA_VISIBLE_DEVICES": uuid or ""}
           for role, uuid in roles.items()}
    return dict(gpu_count=len(cards), gpus=cards, roles=roles, cuda_env=env)


def storage_root(app_dir: Path) -> Path:
    try:
        return instrument_packs.checked_path(Path(app_dir) / "data/runtime/.worker").absolute()
    except backends.BackendError as exc:
        raise WorkerError(exc.code, str(exc)) from exc


def _alive(pid):
    if type(pid) is not int or not 0 < pid <= 0x7fffffff:
        return False
    if os.name == "nt":
        # os.kill(pid, 0) terminates processes on Windows.
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER
        try:
            return kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0) != 0
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _active(path):
    data = backends._read_json_receipt(path)
    return data if data and _alive(data.get("pid")) else None


def _try_guard(file):
    """Serialize stale-check/unlink/create. The OS releases this guard even after a crash."""
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except (PermissionError, BlockingIOError):
        return False


def _check(role, timeout_s):
    if role not in ("primary_24g", "aux_12g"):
        raise WorkerError("worker.bad_role", f"Unknown GPU role {role!r}")
    if not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s < 0:
        raise WorkerError("worker.bad_timeout", "Expected a finite nonnegative timeout")


@contextmanager
def _lease(app_dir, role, owner, timeout_s, uuid):
    root = storage_root(app_dir)
    key = uuid or "cpu"
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", key):
        raise WorkerError("worker.invalid_device", "Invalid GPU UUID")
    path = instrument_packs.checked_path(root / "leases" / f"{key}.lock")
    guard = instrument_packs.checked_path(root / f"{key}.guard")
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_s
    info = dict(role=role, owner=str(owner), pid=os.getpid(), uuid=uuid)
    while True:
        with guard.open("a+b") as file:
            file.seek(0)
            if _try_guard(file) and not _active(path):
                path.unlink(missing_ok=True)
                try:
                    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                except FileExistsError:
                    pass
                else:
                    try:
                        info["started_at"] = time.time()
                        with os.fdopen(fd, "w", encoding="utf-8") as out:
                            json.dump(info, out)
                        yield info.copy()
                    finally:
                        path.unlink(missing_ok=True)
                    return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkerError("worker.lease_timeout", f"{role} ({key}) is busy")
        time.sleep(min(0.05, remaining))


@contextmanager
def gpu_lease(app_dir: Path, role: str = "primary_24g", owner: str = "critic", timeout_s: float = 30.0):
    _check(role, timeout_s)
    with _lease(app_dir, role, owner, timeout_s, assign_gpu_roles()["roles"][role]) as info:
        yield info


def ear_paths(app_dir: Path) -> dict:
    """Only managed, verified packs and existing local CLAP checkpoints are eligible."""
    paths = {}
    try:
        root = instrument_packs.pack_storage_root(app_dir)
        for pack in instrument_packs.list_packs(app_dir, category="ai_critic", installed_only=True):
            pid = pack["pack_id"]
            if pid == "ai-critic-aesthetics":
                paths.update(audiobox_aesthetics=root / pid, songeval=root / pid)
            elif pid == "ai-critic-omni":
                paths["omni_critic"] = root / pid
    except (backends.BackendError, OSError, ValueError):
        pass
    try:
        checkpoint = audio_analysis._local_clap(app_dir)
        if checkpoint:
            paths["clap"] = checkpoint
    except (backends.BackendError, OSError, ValueError):
        pass
    return paths


def worker_status(app_dir: Path) -> dict:
    root = storage_root(app_dir)
    leases = instrument_packs.checked_path(root / "leases")
    active = []
    for path in sorted(leases.glob("*.lock")):
        if not path.is_symlink() and (info := _active(path)):
            active.append(info)
    paths = ear_paths(Path(app_dir))
    ears = {key: key in paths for key in ("audiobox_aesthetics", "songeval", "omni_critic", "clap")}
    return dict(**assign_gpu_roles(), storage_root=str(root), active_leases=active, installed_ears=ears)


def run_isolated_python(app_dir: Path, python_exe: Path | str, script: str, payload: dict, *,
                        role: str = "aux_12g", timeout_s: float = 180.0, exclusive_lease: bool = False) -> dict:
    """Run trusted worker code with JSON data. Pin and lease the same discovery snapshot."""
    _check(role, timeout_s)
    app = Path(app_dir)
    storage_root(app)
    devices = assign_gpu_roles()
    env, tmp = backends.runtime_tmp_env(app, create_dirs=False)
    instrument_packs.checked_path(tmp)
    for key in ("PIP_CACHE_DIR", "XDG_CACHE_HOME"):
        instrument_packs.checked_path(Path(env[key])).mkdir(parents=True, exist_ok=True)
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONPYCACHEPREFIX"):
        env.pop(key, None)
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME",
                "XDG_DATA_HOME", "XDG_RUNTIME_DIR", "HF_MODULES_CACHE", "HF_DATASETS_CACHE"):
        env[key] = str(tmp)
    env.update(devices["cuda_env"][role], HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
               TRANSFORMERS_CACHE=env["HF_HUB_CACHE"], HF_HUB_DISABLE_TELEMETRY="1",
               TORCH_FORCE_WEIGHTS_ONLY_LOAD="1", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
    lease = (_lease(app, role, "critic", timeout_s, devices["roles"][role])
             if exclusive_lease else nullcontext())
    try:
        with lease:
            proc = subprocess.run(
                [str(python_exe), "-I", "-B", "-X", "utf8", "-c", script],
                input=json.dumps(payload, allow_nan=False), encoding="utf-8", capture_output=True,
                env=env, cwd=tmp, timeout=timeout_s, check=True,
            )
        result = json.loads(proc.stdout)
        if not isinstance(result, dict):
            raise ValueError("Expected a JSON object")
        json.dumps(result, allow_nan=False)
        return result
    except subprocess.TimeoutExpired as exc:
        raise WorkerError("worker.timeout", "Model worker timed out") from exc
    except subprocess.CalledProcessError as exc:
        raise WorkerError("worker.failed", f"Worker exited with code {exc.returncode}",
                          stderr=(exc.stderr or "")[-512:]) from exc
    except (OSError, ValueError, TypeError) as exc:
        raise WorkerError("worker.invalid_response", f"Worker I/O failed: {exc}") from exc
