"""Offline model workers. The on-disk lease belongs to a device, not a CUDA ordinal."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import csv
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import threading
import time

import audio_analysis
import backends
import instrument_packs


class WorkerError(backends.BackendError):
    pass


_UNSET = object()
_DAEMON_LOCK = threading.Lock()
_DAEMON_ROLE_LOCKS: dict[str, threading.RLock] = {}
_DAEMON_PROCS: dict[int, subprocess.Popen] = {}
_DAEMON_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}\Z")
_ALLOWED_FUNC_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}\Z")
_DAEMON_MAX_LINE_BYTES = 4 * 1024 * 1024


def _role_lock(role: str) -> threading.RLock:
    with _DAEMON_LOCK:
        lock = _DAEMON_ROLE_LOCKS.get(role)
        if lock is None:
            lock = threading.RLock()
            _DAEMON_ROLE_LOCKS[role] = lock
        return lock

_DAEMON_SERVER = """
import contextlib, hmac, importlib, json, os, socket, sys
from pathlib import Path

cfg = json.load(sys.stdin)
token = str(cfg["token"])
idle_timeout_s = float(cfg["idle_timeout_s"])
ready_path = Path(cfg["ready_path"])
allowed_modules = set(cfg.get("allowed_modules") or ())
src_dir = str(cfg.get("src") or "")
if src_dir:
    sys.path.insert(0, src_dir)

def _offline_loopback_only(event, args):
    if event == "socket.getaddrinfo":
        host = args[0] if args else None
        if host not in (None, "", "127.0.0.1", "localhost", "::1"):
            raise PermissionError("Local loopback only")
    elif event == "socket.connect":
        addr = args[1] if len(args) > 1 else None
        host = addr[0] if isinstance(addr, tuple) and addr else None
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise PermissionError("Local loopback only")

sys.addaudithook(_offline_loopback_only)

srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", 0))
port = int(srv.getsockname()[1])
srv.listen(4)
srv.settimeout(idle_timeout_s)

tmp_ready = ready_path.with_suffix(".tmp")
tmp_ready.write_text(json.dumps({"port": port, "pid": os.getpid()}), encoding="utf-8")
tmp_ready.replace(ready_path)

with contextlib.redirect_stdout(sys.stderr):
    try:
        while True:
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                break
            except OSError:
                break
            should_stop = False
            with conn:
                conn.settimeout(15.0)
                buf = bytearray()
                try:
                    while len(buf) < 4 * 1024 * 1024:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        nl = chunk.find(b"\\n")
                        if nl != -1:
                            buf.extend(chunk[:nl])
                            break
                        buf.extend(chunk)
                except (TimeoutError, OSError):
                    continue
                if not buf:
                    continue
                try:
                    req = json.loads(buf.decode("utf-8"))
                    if not isinstance(req, dict):
                        raise ValueError("Request must be a JSON object")
                except Exception as exc:
                    reply = {"ok": False, "code": "worker.bad_request", "error": str(exc)}
                else:
                    if not hmac.compare_digest(str(req.get("token") or ""), token):
                        reply = {"ok": False, "code": "worker.unauthorized", "error": "Invalid daemon token"}
                    else:
                        action = req.get("action")
                        if action == "ping":
                            reply = {
                                "ok": True,
                                "pid": os.getpid(),
                                "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES", ""),
                            }
                        elif action == "shutdown":
                            reply = {"ok": True, "stopping": True, "pid": os.getpid()}
                            should_stop = True
                        elif action == "infer":
                            mod_name = str(req.get("module") or "")
                            func_name = str(req.get("func") or "")
                            payload = req.get("payload")
                            if mod_name not in allowed_modules or not func_name or func_name.startswith("__"):
                                reply = {"ok": False, "code": "worker.forbidden", "error": "Disallowed worker target"}
                            elif not isinstance(payload, dict):
                                reply = {"ok": False, "code": "worker.bad_request", "error": "payload must be an object"}
                            else:
                                try:
                                    mod = importlib.import_module(mod_name)
                                    fn = getattr(mod, func_name)
                                    out = fn(**payload)
                                    if not isinstance(out, dict):
                                        raise ValueError("Worker function must return a JSON object")
                                    json.dumps(out, allow_nan=False)
                                    reply = {"ok": True, "result": out, "pid": os.getpid()}
                                except Exception as exc:
                                    reply = {"ok": False, "code": "worker.failed", "error": f"{type(exc).__name__}: {exc}"}
                        else:
                            reply = {"ok": False, "code": "worker.bad_request", "error": f"Unknown action {action!r}"}
                try:
                    conn.sendall((json.dumps(reply, allow_nan=False) + "\\n").encode("utf-8"))
                except OSError:
                    pass
            if should_stop:
                break
    finally:
        srv.close()
"""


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


def canonical_device_uuid(device_id: object, gpus: list[dict] | None = None) -> str | None:
    """Resolve numeric CUDA_VISIBLE_DEVICES ordinals (e.g. '0') to real GPU UUIDs."""
    if device_id is None:
        return None
    raw = str(device_id).strip()
    if not raw:
        return None
    first = raw.split(",", 1)[0].strip()
    if not first:
        return None
    if first.isdecimal():
        idx = int(first)
        cards = discover_gpus() if gpus is None else gpus
        for card in cards:
            if int(card.get("index", -1)) == idx and card.get("uuid"):
                return str(card["uuid"])
    return first


def storage_root(app_dir: Path) -> Path:
    try:
        return instrument_packs.checked_path(Path(app_dir) / "data/runtime/.worker").absolute()
    except backends.BackendError as exc:
        raise WorkerError(exc.code, str(exc)) from exc


def _reap_daemons() -> None:
    with _DAEMON_LOCK:
        for pid, proc in list(_DAEMON_PROCS.items()):
            if proc.poll() is not None:
                _DAEMON_PROCS.pop(pid, None)


def _alive(pid):
    if type(pid) is not int or not 0 < pid <= 0x7fffffff:
        return False
    with _DAEMON_LOCK:
        tracked = _DAEMON_PROCS.get(pid)
    if tracked is not None:
        if tracked.poll() is not None:
            with _DAEMON_LOCK:
                _DAEMON_PROCS.pop(pid, None)
            return False
        return True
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


def _shutdown_daemon_info(info: dict, receipt_path: Path | None = None) -> bool:
    """Gracefully stop a live loopback daemon described by receipt `info`."""
    stopped = False
    pid = info.get("pid")
    if _alive(pid):
        try:
            _daemon_exchange(
                "127.0.0.1",
                int(info["port"]),
                {"token": str(info.get("token") or ""), "action": "shutdown"},
                timeout_s=1.0,
            )
            stopped = True
        except (OSError, ValueError, KeyError, WorkerError):
            pass
        deadline = time.monotonic() + 1.0
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        with _DAEMON_LOCK:
            tracked = _DAEMON_PROCS.pop(pid, None)
        if tracked is not None and tracked.poll() is None:
            try:
                if _alive(pid):
                    tracked.terminate()
                    stopped = True
                tracked.wait(timeout=1.0)
            except (OSError, subprocess.SubprocessError):
                pass
    _reap_daemons()
    if receipt_path is not None:
        receipt_path.unlink(missing_ok=True)
    return stopped


def stop_daemons_for_device(
    app_dir: Path,
    device_key: str,
    *,
    keep_daemon_name: str | None = None,
) -> int:
    """Stop active idle worker daemons pinned to `device_key` before another owner takes the GPU."""
    root = storage_root(app_dir)
    daemons_dir = instrument_packs.checked_path(root / "daemons")
    if not daemons_dir.is_dir():
        return 0
    stopped = 0
    for path in sorted(daemons_dir.glob("*.json")):
        if path.is_symlink():
            continue
        info = backends._read_json_receipt(path)
        if not isinstance(info, dict):
            continue
        rec_key = str(info.get("uuid") or "cpu")
        if rec_key != device_key:
            continue
        if keep_daemon_name is not None and str(info.get("daemon_name") or "") == keep_daemon_name:
            continue
        role_name = str(info.get("role") or "")
        ctx = _role_lock(role_name) if role_name in ("primary_24g", "aux_12g") else nullcontext()
        with ctx:
            # Re-read receipt inside role lock so we don't touch a newly replaced receipt.
            latest = backends._read_json_receipt(path)
            if not isinstance(latest, dict):
                continue
            if str(latest.get("uuid") or "cpu") != device_key:
                continue
            if keep_daemon_name is not None and str(latest.get("daemon_name") or "") == keep_daemon_name:
                continue
            if _shutdown_daemon_info(latest, path):
                stopped += 1
    return stopped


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
                        # Evict idle worker daemons pinned to this device for other owners so VRAM is free.
                        stop_daemons_for_device(app_dir, key, keep_daemon_name=str(owner))
                        yield info.copy()
                    finally:
                        path.unlink(missing_ok=True)
                    return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkerError("worker.lease_timeout", f"{role} ({key}) is busy")
        time.sleep(min(0.05, remaining))


@contextmanager
def gpu_lease(
    app_dir: Path,
    role: str = "primary_24g",
    owner: str = "critic",
    timeout_s: float = 30.0,
    *,
    device_uuid: object = _UNSET,
):
    _check(role, timeout_s)
    if device_uuid is _UNSET:
        uuid = assign_gpu_roles()["roles"][role]
    else:
        uuid = canonical_device_uuid(device_uuid)
    with _lease(app_dir, role, owner, timeout_s, uuid) as info:
        yield info


def _daemon_enabled() -> bool:
    raw = os.environ.get("ROCKO_WORKER_DAEMON", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _isolated_env(
    app: Path,
    devices: dict,
    role: str,
    *,
    weights_only_load: bool = True,
) -> tuple[dict[str, str], Path]:
    env, tmp = backends.runtime_tmp_env(app, create_dirs=False)
    instrument_packs.checked_path(tmp)
    tmp.mkdir(parents=True, exist_ok=True)
    for key in ("PIP_CACHE_DIR", "XDG_CACHE_HOME"):
        instrument_packs.checked_path(Path(env[key])).mkdir(parents=True, exist_ok=True)
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONPYCACHEPREFIX"):
        env.pop(key, None)
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME",
                "XDG_DATA_HOME", "XDG_RUNTIME_DIR", "HF_MODULES_CACHE", "HF_DATASETS_CACHE"):
        env[key] = str(tmp)
    env.update(
        devices["cuda_env"][role],
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        TRANSFORMERS_CACHE=env["HF_HUB_CACHE"],
        HF_HUB_DISABLE_TELEMETRY="1",
        TORCH_FORCE_WEIGHTS_ONLY_LOAD="1" if weights_only_load else "0",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
    )
    return env, tmp


def _daemon_exchange(host: str, port: int, payload: dict, timeout_s: float) -> dict:
    raw_req = (json.dumps(payload, allow_nan=False) + "\n").encode("utf-8")
    with socket.create_connection((host, int(port)), timeout=max(0.2, float(timeout_s))) as sock:
        sock.settimeout(max(0.2, float(timeout_s)))
        sock.sendall(raw_req)
        buf = bytearray()
        while len(buf) < _DAEMON_MAX_LINE_BYTES:
            chunk = sock.recv(65536)
            if not chunk:
                break
            nl = chunk.find(b"\n")
            if nl != -1:
                buf.extend(chunk[:nl])
                break
            buf.extend(chunk)
    if not buf:
        raise WorkerError("worker.daemon_unavailable", "Worker daemon closed connection without a response")
    reply = json.loads(buf.decode("utf-8"))
    if not isinstance(reply, dict):
        raise WorkerError("worker.daemon_unavailable", "Worker daemon returned a non-object response")
    return reply


def _ping_daemon(info: dict, timeout_s: float = 0.8) -> bool:
    if not isinstance(info, dict) or not _alive(info.get("pid")):
        return False
    host = str(info.get("host") or "127.0.0.1")
    port = info.get("port")
    token = str(info.get("token") or "")
    if host != "127.0.0.1" or type(port) is not int or not (1 <= port <= 65535) or not token:
        return False
    try:
        reply = _daemon_exchange(host, port, {"token": token, "action": "ping"}, timeout_s=timeout_s)
        return bool(reply.get("ok") and reply.get("pid") == info.get("pid"))
    except (OSError, ValueError, WorkerError):
        return False


def _daemon_paths(app: Path, daemon_name: str, role: str, device_key: str) -> tuple[Path, Path]:
    if not isinstance(daemon_name, str) or not _DAEMON_NAME_RE.fullmatch(daemon_name):
        raise WorkerError("worker.bad_daemon", f"Invalid daemon name {daemon_name!r}")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", device_key):
        raise WorkerError("worker.invalid_device", "Invalid GPU UUID")
    root = storage_root(app)
    daemons_dir = instrument_packs.checked_path(root / "daemons")
    receipt = instrument_packs.checked_path(daemons_dir / f"{daemon_name}-{role}-{device_key}.json")
    guard = instrument_packs.checked_path(daemons_dir / f"{daemon_name}-{role}-{device_key}.guard")
    return receipt, guard


def ensure_worker_daemon(
    app_dir: Path,
    python_exe: Path | str,
    *,
    role: str = "aux_12g",
    daemon_name: str = "critic",
    src_dir: Path | str | None = None,
    allowed_modules: tuple[str, ...] = ("critic",),
    idle_timeout_s: float = 300.0,
    startup_timeout_s: float = 15.0,
    weights_only_load: bool = True,
    devices: dict | None = None,
) -> dict:
    """Start or reuse a persistent UUID-pinned loopback Python worker daemon."""
    _check(role, startup_timeout_s)
    if not isinstance(idle_timeout_s, (int, float)) or not math.isfinite(idle_timeout_s) or idle_timeout_s <= 0:
        raise WorkerError("worker.bad_timeout", "idle_timeout_s must be a positive finite number")
    app = Path(app_dir)
    dev_info = assign_gpu_roles() if devices is None else devices
    uuid = dev_info["roles"][role]
    device_key = uuid or "cpu"
    receipt_path, guard_path = _daemon_paths(app, daemon_name, role, device_key)
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    src_str = str(Path(src_dir).resolve()) if src_dir is not None else str(Path(__file__).resolve().parent)
    modules_list = sorted({str(m).strip() for m in allowed_modules if str(m).strip()})
    py_str = str(python_exe)

    deadline = time.monotonic() + max(1.0, float(startup_timeout_s))
    with _role_lock(role):
        while True:
            with guard_path.open("a+b") as gfile:
                gfile.seek(0)
                if _try_guard(gfile):
                    existing = backends._read_json_receipt(receipt_path)
                    if (
                        existing
                        and existing.get("python_exe") == py_str
                        and existing.get("uuid") == uuid
                        and existing.get("role") == role
                        and bool(existing.get("weights_only_load", True)) == bool(weights_only_load)
                        and sorted(existing.get("allowed_modules") or ()) == modules_list
                        and _ping_daemon(existing)
                    ):
                        return existing
                    if existing:
                        # Cleanly shut down mismatched live daemon or unlink dead receipt.
                        _shutdown_daemon_info(existing, receipt_path)

                    env, tmp = _isolated_env(app, dev_info, role, weights_only_load=weights_only_load)
                    token = secrets.token_hex(32)
                    ready_path = tmp / f"daemon-ready-{daemon_name}-{os.getpid()}-{time.time_ns()}.json"
                    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
                    proc = None
                    try:
                        proc = subprocess.Popen(
                            [py_str, "-I", "-B", "-X", "utf8", "-c", _DAEMON_SERVER],
                            stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            env=env,
                            cwd=tmp,
                            close_fds=True,
                            creationflags=creationflags,
                        )
                        startup_cfg = {
                            "token": token,
                            "idle_timeout_s": float(idle_timeout_s),
                            "ready_path": str(ready_path),
                            "src": src_str,
                            "allowed_modules": modules_list,
                        }
                        assert proc.stdin is not None
                        proc.stdin.write(json.dumps(startup_cfg, allow_nan=False).encode("utf-8"))
                        proc.stdin.close()
                        ready_info = None
                        while time.monotonic() < deadline:
                            if ready_path.is_file():
                                try:
                                    ready_info = json.loads(ready_path.read_text(encoding="utf-8"))
                                except (OSError, ValueError):
                                    ready_info = None
                                if isinstance(ready_info, dict) and ready_info.get("port"):
                                    break
                            if proc.poll() is not None:
                                raise WorkerError(
                                    "worker.daemon_unavailable",
                                    f"Worker daemon exited prematurely with code {proc.returncode}",
                                )
                            time.sleep(0.02)
                        if not isinstance(ready_info, dict) or not ready_info.get("port"):
                            raise WorkerError("worker.daemon_unavailable", "Worker daemon timed out waiting for loopback bind")
                        info = {
                            "daemon_name": daemon_name,
                            "role": role,
                            "uuid": uuid,
                            "host": "127.0.0.1",
                            "port": int(ready_info["port"]),
                            "pid": int(ready_info.get("pid") or proc.pid),
                            "token": token,
                            "python_exe": py_str,
                            "allowed_modules": modules_list,
                            "weights_only_load": bool(weights_only_load),
                            "idle_timeout_s": float(idle_timeout_s),
                            "started_at": time.time(),
                        }
                        if not _ping_daemon(info, timeout_s=1.0):
                            raise WorkerError("worker.daemon_unavailable", "Worker daemon failed loopback ping handshake")
                        _reap_daemons()
                        with _DAEMON_LOCK:
                            _DAEMON_PROCS[info["pid"]] = proc
                        backends._write_json_atomic(receipt_path, info)
                        return info
                    except Exception as exc:
                        if proc is not None and proc.poll() is None:
                            try:
                                proc.terminate()
                                proc.wait(timeout=1.0)
                            except (OSError, subprocess.SubprocessError):
                                pass
                        if isinstance(exc, WorkerError):
                            raise
                        raise WorkerError("worker.daemon_unavailable", f"Failed to start worker daemon: {exc}") from exc
                    finally:
                        ready_path.unlink(missing_ok=True)
                        ready_path.with_suffix(".tmp").unlink(missing_ok=True)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WorkerError("worker.daemon_unavailable", f"Timed out acquiring daemon guard for {daemon_name}")
            time.sleep(min(0.05, remaining))


def stop_worker_daemon(
    app_dir: Path,
    *,
    role: str = "aux_12g",
    daemon_name: str = "critic",
    devices: dict | None = None,
) -> bool:
    """Gracefully stop an active persistent worker daemon and remove its receipt."""
    _check(role, 0)
    app = Path(app_dir)
    dev_info = assign_gpu_roles() if devices is None else devices
    uuid = dev_info["roles"][role]
    device_key = uuid or "cpu"
    receipt_path, _ = _daemon_paths(app, daemon_name, role, device_key)
    with _role_lock(role):
        info = backends._read_json_receipt(receipt_path)
        if not info:
            return False
        return _shutdown_daemon_info(info, receipt_path)


def request_worker_daemon(
    app_dir: Path,
    python_exe: Path | str,
    payload: dict,
    *,
    role: str = "aux_12g",
    daemon_name: str = "critic",
    module: str = "critic",
    func: str = "_infer",
    src_dir: Path | str | None = None,
    timeout_s: float = 180.0,
    idle_timeout_s: float = 300.0,
    exclusive_lease: bool = False,
    weights_only_load: bool = True,
    fallback_script: str | None = None,
) -> dict:
    """Invoke a worker function over the persistent UUID-pinned loopback daemon.

    Falls back cleanly to one-shot `run_isolated_python` when the daemon is disabled
    (`ROCKO_WORKER_DAEMON=0`) or unavailable and `fallback_script` is provided.
    Never strips `"src"` from the caller's payload used for fallback one-shot scripts.
    """
    _check(role, timeout_s)
    if not _ALLOWED_FUNC_RE.fullmatch(str(func or "")) or str(func).startswith("__"):
        raise WorkerError("worker.bad_request", f"Invalid worker function {func!r}")
    app = Path(app_dir)
    eff_src = src_dir if src_dir is not None else payload.get("src")
    daemon_payload = {k: v for k, v in payload.items() if k != "src"}
    if not _daemon_enabled():
        if fallback_script is not None:
            return _run_isolated_oneshot(
                app,
                python_exe,
                fallback_script,
                payload,
                role=role,
                timeout_s=timeout_s,
                exclusive_lease=exclusive_lease,
                weights_only_load=weights_only_load,
                owner=daemon_name,
            )
        raise WorkerError("worker.daemon_disabled", "Persistent worker daemon is disabled via ROCKO_WORKER_DAEMON")

    devices = assign_gpu_roles()
    lease = (
        _lease(app, role, daemon_name, timeout_s, devices["roles"][role])
        if exclusive_lease
        else nullcontext()
    )
    with lease:
        info = None
        try:
            with _role_lock(role):
                info = ensure_worker_daemon(
                    app,
                    python_exe,
                    role=role,
                    daemon_name=daemon_name,
                    src_dir=eff_src,
                    allowed_modules=(module,),
                    idle_timeout_s=idle_timeout_s,
                    startup_timeout_s=min(15.0, max(2.0, float(timeout_s))),
                    weights_only_load=weights_only_load,
                    devices=devices,
                )
                reply = _daemon_exchange(
                    "127.0.0.1",
                    int(info["port"]),
                    {
                        "token": str(info["token"]),
                        "action": "infer",
                        "module": module,
                        "func": func,
                        "payload": daemon_payload,
                    },
                    timeout_s=timeout_s,
                )
            if reply.get("ok") is True:
                result = reply.get("result")
                if not isinstance(result, dict):
                    raise WorkerError("worker.invalid_response", "Daemon returned non-dict result")
                json.dumps(result, allow_nan=False)
                return result
            code = str(reply.get("code") or "worker.failed")
            err = str(reply.get("error") or "Worker daemon request failed")
            if code in ("worker.failed", "worker.bad_request", "worker.forbidden"):
                raise WorkerError(code, err)
            raise WorkerError("worker.daemon_unavailable", err)
        except TimeoutError as exc:
            # Terminate the hung daemon before returning so VRAM is never double-allocated.
            if isinstance(info, dict):
                try:
                    stop_worker_daemon(app, role=role, daemon_name=daemon_name)
                except Exception:
                    pass
                pid = info.get("pid")
                if _alive(pid):
                    try:
                        import signal
                        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
                    except OSError:
                        pass
            raise WorkerError("worker.timeout", "Model worker daemon timed out") from exc
        except (OSError, ValueError, WorkerError) as exc:
            if isinstance(exc, WorkerError) and exc.code in ("worker.failed", "worker.bad_request", "worker.forbidden"):
                raise
            if fallback_script is not None:
                return _run_isolated_oneshot(
                    app,
                    python_exe,
                    fallback_script,
                    payload,
                    role=role,
                    timeout_s=timeout_s,
                    exclusive_lease=False,
                    weights_only_load=weights_only_load,
                    devices=devices,
                    owner=daemon_name,
                )
            if isinstance(exc, WorkerError):
                raise
            raise WorkerError("worker.daemon_unavailable", f"Worker daemon I/O failed: {exc}") from exc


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


def _omni_checkpoint_ready(checkpoint: Path | None) -> bool:
    """Return True only when config.json sits beside .safetensors or pytorch_model*.bin."""
    if checkpoint is None:
        return False
    try:
        if not checkpoint.is_dir():
            return False
        for cfg in sorted(checkpoint.rglob("config.json")):
            parent = cfg.parent
            if any(parent.glob("*.safetensors")) or any(parent.glob("pytorch_model*.bin")):
                return True
    except OSError:
        return False
    return False


def worker_status(app_dir: Path) -> dict:
    root = storage_root(app_dir)
    leases = instrument_packs.checked_path(root / "leases")
    active = []
    if leases.is_dir():
        for path in sorted(leases.glob("*.lock")):
            if not path.is_symlink() and (info := _active(path)):
                active.append(info)
    daemons_dir = instrument_packs.checked_path(root / "daemons")
    active_daemons = []
    if daemons_dir.is_dir():
        for path in sorted(daemons_dir.glob("*.json")):
            if not path.is_symlink() and (info := _active(path)):
                active_daemons.append({
                    k: info[k]
                    for k in ("daemon_name", "role", "uuid", "port", "pid", "started_at")
                    if k in info
                })
    paths = ear_paths(Path(app_dir))
    ears = {key: key in paths for key in ("audiobox_aesthetics", "songeval", "omni_critic", "clap")}
    omni_ready = ears["omni_critic"] and _omni_checkpoint_ready(paths.get("omni_critic"))
    omni_detail: dict[str, object] = {
        "installed": ears["omni_critic"],
        "ready": omni_ready,
        "supported_in_critic": True,
    }
    if ears["omni_critic"] and not omni_ready:
        omni_detail["reason"] = (
            "Omni critic requires Transformers config.json alongside .safetensors or pytorch_model.bin "
            "(GGUF-only checkpoints are not supported)."
        )
    ear_details = {
        "audiobox_aesthetics": {
            "installed": ears["audiobox_aesthetics"],
            "ready": ears["audiobox_aesthetics"],
            "supported_in_critic": True,
        },
        "songeval": {
            "installed": ears["songeval"],
            "ready": False,
            "supported_in_critic": False,
            "reason": "SongEval inference is not integrated into critic.py; use audiobox_aesthetics, clap, or omni_critic.",
        },
        "omni_critic": omni_detail,
        "clap": {
            "installed": ears["clap"],
            "ready": ears["clap"],
            "supported_in_critic": True,
        },
    }
    return dict(
        **assign_gpu_roles(),
        storage_root=str(root),
        active_leases=active,
        active_daemons=active_daemons,
        installed_ears=ears,
        ear_details=ear_details,
    )


def _run_isolated_oneshot(
    app: Path,
    python_exe: Path | str,
    script: str,
    payload: dict,
    *,
    role: str = "aux_12g",
    timeout_s: float = 180.0,
    exclusive_lease: bool = False,
    weights_only_load: bool = True,
    devices: dict | None = None,
    owner: str = "critic",
) -> dict:
    _check(role, timeout_s)
    storage_root(app)
    dev_info = assign_gpu_roles() if devices is None else devices
    env, tmp = _isolated_env(app, dev_info, role, weights_only_load=weights_only_load)
    lease = (
        _lease(app, role, owner, timeout_s, dev_info["roles"][role])
        if exclusive_lease
        else nullcontext()
    )
    try:
        with lease:
            proc = subprocess.run(
                [str(python_exe), "-I", "-B", "-X", "utf8", "-c", script],
                input=json.dumps(payload, allow_nan=False),
                encoding="utf-8",
                capture_output=True,
                env=env,
                cwd=tmp,
                timeout=timeout_s,
                check=True,
            )
        result = json.loads(proc.stdout)
        if not isinstance(result, dict):
            raise ValueError("Expected a JSON object")
        json.dumps(result, allow_nan=False)
        return result
    except subprocess.TimeoutExpired as exc:
        raise WorkerError("worker.timeout", "Model worker timed out") from exc
    except subprocess.CalledProcessError as exc:
        raise WorkerError(
            "worker.failed",
            f"Worker exited with code {exc.returncode}",
            stderr=(exc.stderr or "")[-512:],
        ) from exc
    except (OSError, ValueError, TypeError) as exc:
        raise WorkerError("worker.invalid_response", f"Worker I/O failed: {exc}") from exc


def run_isolated_python(
    app_dir: Path,
    python_exe: Path | str,
    script: str,
    payload: dict,
    *,
    role: str = "aux_12g",
    timeout_s: float = 180.0,
    exclusive_lease: bool = False,
    weights_only_load: bool = True,
    daemon_name: str | None = None,
    daemon_module: str | None = None,
    daemon_func: str | None = None,
    idle_timeout_s: float = 300.0,
) -> dict:
    """Run trusted worker code with JSON data. Pin and lease the same discovery snapshot.

    When `daemon_name`, `daemon_module`, and `daemon_func` are provided and the persistent
    loopback daemon is enabled, routes through `request_worker_daemon` to reuse loaded VRAM
    weights across repeated calls and falls back cleanly to a one-shot isolated subprocess.
    """
    app = Path(app_dir)
    if daemon_name and daemon_module and daemon_func and _daemon_enabled():
        return request_worker_daemon(
            app,
            python_exe,
            payload,
            role=role,
            daemon_name=daemon_name,
            module=daemon_module,
            func=daemon_func,
            src_dir=payload.get("src"),
            timeout_s=timeout_s,
            idle_timeout_s=idle_timeout_s,
            exclusive_lease=exclusive_lease,
            weights_only_load=weights_only_load,
            fallback_script=script,
        )
    return _run_isolated_oneshot(
        app,
        python_exe,
        script,
        payload,
        role=role,
        timeout_s=timeout_s,
        exclusive_lease=exclusive_lease,
        weights_only_load=weights_only_load,
        owner=daemon_name or "critic",
    )
