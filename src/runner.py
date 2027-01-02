"""Runs MuseTalk and manages isolated 1-click runtime installers under data/runtime."""
from __future__ import annotations

import argparse
import ctypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rocko_media  # noqa: E402
from store import Fail  # noqa: E402

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

POLL = 2.0
INSTALL_TIMEOUT_SECONDS = 1800
LOG_TAIL_LINES = 25
LOG_TAIL_LINE_CHARS = 200
MAX_LOG_TAIL_BYTES = 8192
STALE_TEMP_MAX_AGE_S = 86400.0
_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[@-Z\\-_]"
)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")

STEPS = [
    (
        "Click Install MuseTalk in Talking Engines (or call runtime_install with accept_license=true) "
        "to clone TMElyralab/MuseTalk into data/runtime/musetalk/repo "
        "and create data/runtime/musetalk/venv."
    ),
    (
        "Stage the MuseTalk model weights inside data/runtime/musetalk/repo/models "
        "(or legacy data/runtime/src/models). Weights are never auto-downloaded during render."
    ),
    "Rocko writes TTS audio and the avatar to data/inbox/<sha256>.<ext>; finished videos go to data/outputs.",
]

BACKENDS: dict[str, dict[str, str]] = {
    "musetalk": {
        "name": "MuseTalk",
        "repo_slug": "TMElyralab/MuseTalk",
        "repo_url": "https://github.com/TMElyralab/MuseTalk.git",
        "license": "MIT",
        "license_text": (
            "MuseTalk (https://github.com/TMElyralab/MuseTalk.git) source code is licensed under the MIT License. "
            "Required third-party model weights (SD-VAE, Whisper, DWPose, FaceParse, MuseTalk checkpoints) remain "
            "subject to their respective upstream licenses and must be staged locally under models/."
        ),
        "entrypoint": "scripts/inference.py",
        "requirements": "requirements.txt",
        "weights_dir": "models",
    },
    "liveportrait": {
        "name": "LivePortrait",
        "repo_slug": "KlingAIResearch/LivePortrait",
        "repo_url": "https://github.com/KlingAIResearch/LivePortrait.git",
        "license": "MIT (code) + upstream model weight terms",
        "license_text": (
            "LivePortrait (https://github.com/KlingAIResearch/LivePortrait.git) source code is licensed under the "
            "MIT License. Pretrained LivePortrait and InsightFace model weights are governed by their respective "
            "upstream model weight terms and licenses (including InsightFace research/non-commercial restrictions "
            "where applicable) and must be staged locally under pretrained_weights/."
        ),
        "entrypoint": "inference.py",
        "requirements": "requirements.txt",
        "weights_dir": "pretrained_weights",
    },
}

_TORCH_DISTS = frozenset({"torch", "torchvision", "torchaudio"})
_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_SPAWNED_PROCS: dict[int, subprocess.Popen] = {}


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_system_drive_path(path: Path | str) -> bool:
    """Return True if path points to Windows C: drive or WSL /mnt/c (before or after resolve)."""
    raw = str(path).strip()
    if not raw:
        return True
    norm = raw.replace("\\", "/").lower()
    if (
        norm.startswith("//?/c:")
        or norm.startswith("c:")
        or norm == "/mnt/c"
        or norm.startswith("/mnt/c/")
    ):
        return True
    try:
        p = Path(raw)
        if p.drive.upper() == "C:":
            return True
        res = p.resolve()
        if res.drive.upper() == "C:":
            return True
        res_norm = str(res).replace("\\", "/").lower()
        if (
            res_norm.startswith("//?/c:")
            or res_norm.startswith("c:")
            or res_norm == "/mnt/c"
            or res_norm.startswith("/mnt/c/")
        ):
            return True
    except OSError:
        return True
    return False


def assert_safe_workspace(db_path: Path | str) -> Path:
    """Validate workspace db_path is off C:/mnt/c, has no '..' traversal, and is not symlinked."""
    raw = str(db_path)
    if "\x00" in raw or ".." in raw.replace("\\", "/").split("/"):
        raise Fail("talk.unsafe_path", "Workspace path must not contain traversal segments")
    if is_system_drive_path(raw):
        raise Fail("talk.unsafe_path", "App storage must be located off the system C: drive")
    p = Path(raw)
    for node in (p, p.parent, p.parent.parent):
        if node.is_symlink():
            raise Fail("talk.unsafe_path", "Workspace path must not traverse symlinks")
    app = p.parent.parent.resolve()
    if is_system_drive_path(app):
        raise Fail("talk.unsafe_path", "App storage must be located off the system C: drive")
    return app


def validate_backend(backend: object, *, allow_all: bool = False) -> str:
    allowed = tuple(BACKENDS) + (("all",) if allow_all else ())
    if not isinstance(backend, str) or backend not in allowed:
        raise Fail(
            "talk.invalid_argument",
            "backend must be one of: " + ", ".join(allowed),
        )
    return backend


def local_path(app: Path, *parts: str) -> Path:
    """Resolve a path strictly inside app, rejecting C:/mnt/c, '..' traversal, and symlinks."""
    raw_app = str(app)
    if "\x00" in raw_app or ".." in raw_app.replace("\\", "/").split("/"):
        raise Fail("talk.unsafe_path", "App path must not contain traversal segments")
    if app.is_symlink() or is_system_drive_path(app):
        raise Fail("talk.unsafe_path", "Video jobs require local app storage off the system drive")
    base = app.resolve()
    if is_system_drive_path(base):
        raise Fail("talk.unsafe_path", "Video jobs require local app storage off the system drive")
    cur = base
    for part in parts:
        if (
            not isinstance(part, str)
            or not part
            or part in (".", "..")
            or "/" in part
            or "\\" in part
            or "\x00" in part
        ):
            raise Fail("talk.unsafe_path", "Path segment is invalid or attempts traversal")
        cur = cur / part
        if cur.is_symlink():
            raise Fail("talk.unsafe_path", "App runtime paths must not traverse symlinks")
    resolved = cur.resolve()
    if not resolved.is_relative_to(base) or is_system_drive_path(resolved):
        raise Fail("talk.unsafe_path", "Path escapes local app storage or targets the system drive")
    return cur


def _venv_python_in(venv_dir: Path) -> Path | None:
    if venv_dir.is_symlink() or is_system_drive_path(venv_dir):
        return None
    if not venv_dir.is_dir():
        return None
    for rel in (("bin", "python"), ("Scripts", "python.exe")):
        cand = venv_dir.joinpath(*rel)
        if cand.parent.is_symlink() or not cand.is_file():
            continue
        # Note: venv/bin/python is commonly a symlink to system python3 on Linux,
        # so check its resolved target is NOT on C:/mnt/c rather than rejecting python symlink itself.
        if is_system_drive_path(cand):
            continue
        return cand
    return None


def runtime_python(app: Path, backend: str | None = None) -> Path | None:
    """Locate the isolated venv python for a backend, falling back to legacy shared data/runtime/venv."""
    try:
        base = local_path(app, "data", "runtime")
    except Fail:
        return None
    candidates: list[Path] = []
    if backend in BACKENDS:
        try:
            candidates.append(local_path(app, "data", "runtime", backend, "venv"))
        except Fail:
            return None
    elif backend is None:
        for b in ("musetalk",):
            try:
                candidates.append(local_path(app, "data", "runtime", b, "venv"))
            except Fail:
                pass
    try:
        candidates.append(local_path(app, "data", "runtime", "venv"))
    except Fail:
        pass
    for venv in candidates:
        py = _venv_python_in(venv)
        if py is not None:
            return py
    _ = base
    return None


def musetalk_source(app: Path) -> Path:
    """Prefer 1-click installed data/runtime/musetalk/repo; fall back to legacy data/runtime/src."""
    base = app.resolve()
    new_root = base / "data" / "runtime" / "musetalk"
    new_repo = new_root / "repo"
    if (
        (new_repo / "scripts" / "inference.py").is_file()
        or new_repo.is_dir()
        or (new_root / "install.json").is_file()
    ):
        return new_repo
    return base / "data" / "runtime" / "src"


def runtime(app: Path):
    """Probe MuseTalk python venv, source entrypoint, and weights directory."""
    try:
        app_resolved = local_path(app)
    except Fail:
        return None, ["MuseTalk runtime must be in the app on a non-system drive"]
    py = runtime_python(app_resolved, backend="musetalk")
    source = musetalk_source(app_resolved)
    miss: list[str] = []
    if source.is_symlink() or is_system_drive_path(source) or not source.resolve().is_relative_to(app_resolved):
        return py, ["MuseTalk source must be inside the app on a non-system drive"]
    rel_src = source.relative_to(app_resolved).as_posix()
    if py is None:
        if rel_src.startswith("data/runtime/musetalk/"):
            miss.append("data/runtime/musetalk/venv python")
        else:
            miss.append("data/runtime/venv python")
    entry = source / "scripts" / "inference.py"
    if entry.is_symlink() or not entry.is_file() or not entry.resolve().is_relative_to(source.resolve()):
        miss.append(f"{rel_src}/scripts/inference.py")
    models_dir = source / "models"
    if models_dir.is_symlink() or not (models_dir.is_dir() and any(models_dir.iterdir())):
        miss.append(f"{rel_src}/models (weights)")
    return py, miss


def resolve_cuda_visible_devices(
    gpu_device: object = None,
    gpu_uuid: object = None,
    base_env: dict[str, str] | None = None,
) -> str | None:
    """Resolve CUDA_VISIBLE_DEVICES without EVER clobbering a host-leased GPU UUID with '0'."""
    source_env = os.environ if base_env is None else base_env
    raw_dev = "" if gpu_device in (None, "") else str(gpu_device).strip()
    if raw_dev.lower() == "cpu":
        return ""
    # 1. Explicit ctx["gpu_uuid"] always takes priority.
    if gpu_uuid not in (None, ""):
        val = str(gpu_uuid).strip()
        if val.lower().startswith("cuda:"):
            val = val[5:].strip()
        if val:
            return val
    # 2. Host-injected ROCKO_APP_GPU_UUID takes priority over logical cuda:0.
    host_uuid = str(source_env.get("ROCKO_APP_GPU_UUID") or "").strip()
    if host_uuid:
        return host_uuid
    # 3. Inherited CUDA_VISIBLE_DEVICES from the host GPU lease.
    inherited = str(source_env.get("CUDA_VISIBLE_DEVICES") or "").strip()
    cleaned = raw_dev[5:].strip() if raw_dev.lower().startswith("cuda:") else raw_dev
    if inherited:
        # Never overwrite an already-scoped host GPU lease with logical cuda:0 / 0!
        if not cleaned or cleaned == "0":
            return inherited
        if inherited.upper().startswith(("GPU-", "MIG-")) and cleaned.isdigit():
            return inherited
        if cleaned.upper().startswith(("GPU-", "MIG-")):
            return cleaned
        return cleaned
    return cleaned or None


def build_cmd(py, cfg, out, bbox, fps, *, source_dir=None):
    """Build explicit MuseTalk command validated against installed scripts/inference.py."""
    from engines import musetalk as _mt

    return _mt.build_cmd(py, cfg, out, bbox, fps, source_dir=source_dir)


_DEFAULT_BUILD_CMD = build_cmd


def _stop(p):
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


def _stop_group(p: subprocess.Popen) -> None:
    if p.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(p.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except Exception:
            pass
        _stop(p)
        return
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except OSError:
        try:
            p.terminate()
        except OSError:
            pass
    try:
        p.wait(5)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        try:
            p.kill()
        except OSError:
            pass
    try:
        p.wait(5)
    except Exception:
        pass


def run_engine(app, cmd, cwd, log_id, gpu_device, progress, label, timeout, *, gpu_uuid=None, total_duration_s=None):
    from engines import parse_engine_progress

    cache = local_path(app, "data", "runtime", "cache")
    logs = local_path(app, "data", "logs")
    for subdir in ("tmp", "hf", "torch", "pip", "xdg", "mpl", "cuda"):
        local_path(cache, subdir).mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    env = {
        k: os.environ[k]
        for k in ("PATH", "SYSTEMROOT", "CUDA_VISIBLE_DEVICES", "ROCKO_APP_GPU_UUID", "ROCKO_APP_GPU_DEVICE")
        if k in os.environ
    }
    c = str(cache)
    env.update(HOME=c, USERPROFILE=c, LOCALAPPDATA=c, APPDATA=c,
               TMPDIR=c + "/tmp", TEMP=c + "/tmp", TMP=c + "/tmp",
               HF_HOME=c + "/hf", TORCH_HOME=c + "/torch", PIP_CACHE_DIR=c + "/pip",
               XDG_CACHE_HOME=c + "/xdg", MPLCONFIGDIR=c + "/mpl", CUDA_CACHE_PATH=c + "/cuda",
               HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    resolved_cuda = resolve_cuda_visible_devices(gpu_device, gpu_uuid, base_env=os.environ)
    if resolved_cuda is not None:
        env["CUDA_VISIBLE_DEVICES"] = resolved_cuda
        if resolved_cuda.upper().startswith(("GPU-", "MIG-")):
            env["ROCKO_APP_GPU_UUID"] = resolved_cuda
            env["ROCKO_APP_GPU_DEVICE"] = "cuda:0"
    t0 = time.monotonic()
    popen_kwargs = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True
    log_path = local_path(logs, log_id + ".log")
    last_pct = 5
    last_stage = label + " running"
    read_offset = 0

    def _consume_log_progress() -> None:
        nonlocal last_pct, last_stage, read_offset
        if not log_path.is_file() or log_path.is_symlink():
            return
        try:
            with log_path.open("rb") as rfh:
                rfh.seek(read_offset)
                chunk = rfh.read(65536)
                if not chunk:
                    return
                read_offset += len(chunk)
        except OSError:
            return
        text = chunk.decode("utf-8", errors="replace")
        for raw_line in re.split(r"[\r\n]+", text):
            pct, stage = parse_engine_progress(raw_line, total_duration_s=total_duration_s)
            if pct is not None or stage is not None:
                if pct is not None and pct >= last_pct:
                    last_pct = min(99, pct)
                if stage:
                    last_stage = f"{label}: {sanitize_log_text(stage, max_bytes=120)}"
                progress(last_pct, last_stage)

    with log_path.open("wb") as log:
        try:
            p = subprocess.Popen(cmd, stdout=log, **popen_kwargs)
        except OSError as e:
            raise Fail("talk.spawn_failed", "could not start runtime: %s" % e.__class__.__name__)
        progress(last_pct, last_stage)
        try:
            while p.poll() is None:
                el = time.monotonic() - t0
                if el > timeout:
                    raise Fail("talk.timeout", "render exceeded %d s and was stopped" % timeout)
                _consume_log_progress()
                time.sleep(POLL)
            _consume_log_progress()
        finally:
            _stop_group(p)
    if p.returncode != 0:
        raise Fail("talk.render_failed", f"{label} exited with {p.returncode}; see data/logs/{log_id}.log")


def render(app, avatar, audio, bbox, fps, rid, gpu_device, progress, timeout=3500, *, gpu_uuid=None):
    app = local_path(app)
    py, miss = runtime(app)
    if miss:
        raise Fail("runtime.missing", "Runtime or weights missing: " + "; ".join(miss))
    source = musetalk_source(app)
    rel_parts = source.relative_to(app).parts
    source = local_path(app, *rel_parts)
    out = local_path(app, "data", "work", rid, "out")
    out.mkdir(parents=True, exist_ok=True)
    cfg = local_path(out.parent, "cfg.yaml")  # JSON is valid YAML
    cfg.write_text(json.dumps({"task_0": {"video_path": str(avatar), "audio_path": str(audio),
                                          "bbox_shift": bbox}}), encoding="utf-8")
    if build_cmd is _DEFAULT_BUILD_CMD:
        cmd = build_cmd(py, cfg, out, bbox, fps, source_dir=source)
    else:
        cmd = build_cmd(py, cfg, out, bbox, fps)
    run_engine(app, cmd, source, rid, gpu_device, progress, "MuseTalk", timeout, gpu_uuid=gpu_uuid)
    vids = sorted(
        (
            p for p in out.rglob("*.mp4")
            if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(out.resolve()) and p.stat().st_size
        ),
        key=lambda p: p.stat().st_mtime,
    )
    if not vids:
        raise Fail("talk.render_failed", "no mp4 produced; see data/logs/%s.log" % rid)
    return vids[-1]


# ---------------------------------------------------------------------------
# 1-Click Runtime Installer (MuseTalk & LivePortrait)
# ---------------------------------------------------------------------------

def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _read_json(path: Path) -> dict:
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def sanitize_log_text(text: object, *, max_bytes: int | None = None) -> str:
    """Strip ANSI escape sequences and control characters, optionally capping UTF-8 bytes."""
    cleaned = _CTRL_RE.sub("", _ANSI_RE.sub("", str(text or "")))
    if max_bytes is not None and max_bytes >= 0:
        raw = cleaned.encode("utf-8")
        if len(raw) > max_bytes:
            cleaned = raw[:max_bytes].decode("utf-8", errors="ignore")
    return cleaned


def _bound_log_tail(
    raw_lines: list[str],
    *,
    max_lines: int = LOG_TAIL_LINES,
    max_chars: int = LOG_TAIL_LINE_CHARS,
    max_bytes: int = MAX_LOG_TAIL_BYTES,
) -> list[str]:
    """Sanitize, clamp line length, and enforce a JSON UTF-8 byte ceiling on log_tail."""
    cleaned: list[str] = []
    for raw in raw_lines:
        # Collapse carriage-return progress updates (pip/tqdm) to the latest segment.
        parts = [seg for seg in str(raw or "").split("\r") if seg]
        if not parts:
            continue
        line = sanitize_log_text(parts[-1]).strip()
        if not line:
            continue
        if len(line) > max_chars:
            line = line[:max_chars]
        cleaned.append(line)
    tail = cleaned[-max_lines:]
    while tail and rocko_media.utf8_and_ascii_json_bytes(tail) > max_bytes:
        if len(tail) > 1:
            tail.pop(0)
        else:
            # Trim single oversized line until both UTF-8 and ASCII JSON encodings fit.
            cur = tail[0]
            while cur and rocko_media.utf8_and_ascii_json_bytes([cur]) > max_bytes:
                cur = cur[: max(0, len(cur) - 16)]
            tail = [cur] if cur else []
            break
    return tail


def _read_log_tail(
    log_path: Path,
    max_lines: int = LOG_TAIL_LINES,
    max_chars: int = LOG_TAIL_LINE_CHARS,
    max_bytes: int = MAX_LOG_TAIL_BYTES,
) -> list[str]:
    if not log_path.is_file() or log_path.is_symlink():
        return []
    try:
        size = log_path.stat().st_size
        with log_path.open("rb") as fh:
            if size > 32768:
                fh.seek(size - 32768)
            raw = fh.read()
    except OSError:
        return []
    text = raw.decode("utf-8", errors="replace")
    return _bound_log_tail(text.split("\n"), max_lines=max_lines, max_chars=max_chars, max_bytes=max_bytes)


def _pid_is_alive(pid: int | None) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    proc = _SPAWNED_PROCS.get(pid)
    if proc is not None:
        if proc.poll() is not None:
            _SPAWNED_PROCS.pop(pid, None)
            return False
        return True
    if os.name == "nt":
        try:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            ERROR_ACCESS_DENIED = 5
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            try:
                code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == STILL_ACTIVE
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            stat_txt = proc_stat.read_text(encoding="utf-8", errors="replace")
            after = stat_txt.rsplit(")", 1)[1].strip()
            state_char = after.split()[0] if after else ""
            if state_char in ("Z", "X", "x"):
                return False
        except (OSError, IndexError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def prune_stale_temp(
    app: Path,
    *,
    max_age_s: float = STALE_TEMP_MAX_AGE_S,
    active_work_ids: set[str] | None = None,
) -> int:
    """Best-effort cleanup of stale staging files and orphaned work directories older than max_age_s."""
    removed = 0
    cutoff = time.time() - max(60.0, float(max_age_s))
    active = active_work_ids or set()
    try:
        app_resolved = local_path(app)
    except Fail:
        return 0

    def _prune_children(folder: Path, *, skip_names: set[str] | None = None, only_tmp: bool = False) -> int:
        count = 0
        if not folder.is_dir() or folder.is_symlink() or is_system_drive_path(folder):
            return 0
        folder_res = folder.resolve()
        if not folder_res.is_relative_to(app_resolved):
            return 0
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return 0
        for entry in entries:
            name = entry.name
            if skip_names and name in skip_names:
                continue
            if only_tmp and not (name.startswith(".") and name.endswith(".tmp")):
                continue
            try:
                if entry.is_symlink():
                    continue
                st = entry.stat(follow_symlinks=False)
                if st.st_mtime >= cutoff:
                    continue
                target = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    _safe_rmtree_child(folder, target)
                    count += 1
                elif entry.is_file(follow_symlinks=False):
                    target_res = target.resolve()
                    if target_res.is_relative_to(folder_res) and not is_system_drive_path(target_res):
                        target.unlink(missing_ok=True)
                        count += 1
            except (Fail, OSError):
                continue
        return count

    try:
        removed += _prune_children(local_path(app_resolved, "data", "runtime", ".tmp"))
    except Fail:
        pass
    try:
        removed += _prune_children(local_path(app_resolved, "data", "work"), skip_names=active)
    except Fail:
        pass
    for backend in BACKENDS:
        try:
            bdir = local_path(app_resolved, "data", "runtime", backend)
            if not bdir.is_dir() or bdir.is_symlink():
                continue
            state_data = _read_json(bdir / "install_state.json")
            raw_pid = state_data.get("pid")
            pid = raw_pid if (isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0) else 0
            if state_data.get("state") == "installing" and pid > 0 and _pid_is_alive(pid):
                continue
            removed += _prune_children(bdir, only_tmp=True)
        except (Fail, OSError):
            continue
    return removed


def _backend_lock_path(app: Path, backend: str) -> Path:
    return local_path(app, "data", "runtime", ".locks", f"{backend}.lock")


def _with_state_lock(lock_path: Path, fn, *, timeout: float = 60.0):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise Fail("talk.unsafe_path", "Lock file must not be a symlink")
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
        else:
            import msvcrt

            deadline = time.monotonic() + max(1.0, float(timeout))
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise Fail("talk.conflict", "Timed out waiting for runtime state lock", status=409)
                    time.sleep(0.02)
        return fn()
    finally:
        if locked:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                else:
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(fd)


def _normalize_dist(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def filter_requirements_text(text: str, *, skip_torch: bool) -> tuple[str, list[str]]:
    """Filter duplicate torch/torchvision/torchaudio lines when CUDA torch is already available."""
    kept: list[str] = []
    skipped: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("-"):
            kept.append(raw_line)
            continue
        code_part = stripped.split("#", 1)[0].strip()
        m = _REQ_NAME_RE.match(code_part)
        if skip_torch and m is not None:
            dist = _normalize_dist(m.group(1))
            if dist in _TORCH_DISTS:
                skipped.append(code_part)
                continue
        kept.append(raw_line)
    out = "\n".join(kept) + ("\n" if kept else "")
    return out, skipped


def _has_installable_reqs(text: str) -> bool:
    for line in text.splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            return True
    return False


def _installer_env(tmp_root: Path) -> dict[str, str]:
    tmp_dir = tmp_root / "tmp"
    pip_dir = tmp_root / "pip"
    home_dir = tmp_root / "home"
    xdg_dir = tmp_root / "xdg"
    hf_dir = tmp_root / "hf"
    torch_dir = tmp_root / "torch"
    for d in (tmp_root, tmp_dir, pip_dir, home_dir, xdg_dir, hf_dir, torch_dir):
        if d.is_symlink() or is_system_drive_path(d):
            raise Fail("talk.unsafe_path", "Installer temp/cache directories must stay off the system drive")
        d.mkdir(parents=True, exist_ok=True)
    env = {
        k: os.environ[k]
        for k in ("PATH", "SYSTEMROOT", "CUDA_VISIBLE_DEVICES", "SSL_CERT_FILE", "SSL_CERT_DIR",
                  "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
        if k in os.environ
    }
    env.update(
        HOME=str(home_dir),
        USERPROFILE=str(home_dir),
        TMPDIR=str(tmp_dir),
        TEMP=str(tmp_dir),
        TMP=str(tmp_dir),
        PIP_CACHE_DIR=str(pip_dir),
        PIP_DISABLE_PIP_VERSION_CHECK="1",
        XDG_CACHE_HOME=str(xdg_dir),
        HF_HOME=str(hf_dir),
        TORCH_HOME=str(torch_dir),
        GIT_TERMINAL_PROMPT="0",
        PYTHONNOUSERSITE="1",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUNBUFFERED="1",
    )
    return env


def _probe_cuda_torch(venv_py: Path, env: dict[str, str]) -> bool:
    code = (
        "import sys, torch; "
        "cuda_ver = getattr(getattr(torch, 'version', None), 'cuda', None); "
        "ok = bool(torch.cuda.is_available() or cuda_ver); "
        "sys.exit(0 if ok else 1)"
    )
    try:
        res = subprocess.run(
            [str(venv_py), "-c", code],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _git_head_sha(repo_dir: Path, env: dict[str, str]) -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=15,
        )
        return res.stdout.strip() if res.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _safe_rmtree_child(parent: Path, child: Path) -> None:
    if not child.exists() and not child.is_symlink():
        return
    if child.is_symlink():
        raise Fail("talk.unsafe_path", f"Refusing to remove symlinked path: {child.name}")
    parent_res = parent.resolve()
    child_res = child.resolve()
    if child_res == parent_res or not child_res.is_relative_to(parent_res) or is_system_drive_path(child_res):
        raise Fail("talk.unsafe_path", "Target directory escapes allowed app runtime folder")
    shutil.rmtree(child)


def _weights_ready(app: Path, backend: str) -> bool:
    if backend == "musetalk":
        _, miss = runtime(app)
        return not any("(weights)" in m for m in miss)
    import portrait  # local import to avoid circular import at module load

    _, miss = portrait.runtime(app)
    return not any("pretrained_weights/" in m for m in miss)


def _receipt_verified(app: Path, backend: str) -> bool:
    spec = BACKENDS[backend]
    try:
        bdir = local_path(app, "data", "runtime", backend)
        receipt = _read_json(bdir / "install.json")
        if not receipt or receipt.get("backend") != backend:
            return False
        repo = local_path(app, "data", "runtime", backend, "repo")
        entry = repo.joinpath(*spec["entrypoint"].split("/"))
        venv = local_path(app, "data", "runtime", backend, "venv")
        py = _venv_python_in(venv)
        return (
            py is not None
            and entry.is_file()
            and not entry.is_symlink()
            and entry.resolve().is_relative_to(repo.resolve())
        )
    except Fail:
        return False


def backend_install_status(app: Path, backend: str) -> dict:
    """Inspect live install state, PID liveness, log tail, and installed path for one backend."""
    backend = validate_backend(backend)
    app = local_path(app)
    local_path(app, "data")
    local_path(app, "data", "runtime")
    bdir = local_path(app, "data", "runtime", backend)
    spec = BACKENDS[backend]
    state_path = bdir / "install_state.json"
    log_path = bdir / "install.log"
    state_data = _read_json(state_path)
    receipt = _read_json(bdir / "install.json")
    log_tail = _read_log_tail(log_path)
    if not log_tail and isinstance(state_data.get("log_tail"), list):
        log_tail = _bound_log_tail([str(x) for x in state_data["log_tail"]])

    raw_pid = state_data.get("pid")
    pid = raw_pid if (isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0) else 0
    pid_alive = _pid_is_alive(pid) if pid > 0 else False

    verified = _receipt_verified(app, backend)
    raw_state = state_data.get("state")
    phase = str(state_data.get("phase") or "idle")
    last_error = str(state_data.get("last_error") or state_data.get("error") or "")

    if raw_state == "installing":
        if pid_alive:
            state = "installing"
        elif verified:
            state = "ready"
            phase = "complete"
            last_error = ""
        else:
            state = "failed"
            phase = phase if phase not in ("", "idle") else "failed"
            if not last_error:
                last_error = "Installer process exited before completion; check install.log"
    elif raw_state == "ready":
        if verified:
            state = "ready"
        else:
            state = "not_installed"
            phase = "idle"
    elif raw_state == "failed":
        state = "failed"
    elif verified:
        state = "ready"
        phase = "complete"
    else:
        state = "not_installed"
        phase = "idle"

    installed_rel = f"data/runtime/{backend}" if (state == "ready" or verified) else ""
    weights_ok = _weights_ready(app, backend) if state == "ready" else False
    return {
        "backend": backend,
        "state": state,
        "phase": phase,
        "pid": pid,
        "pid_alive": pid_alive,
        "log_tail": log_tail,
        "installed_path": installed_rel,
        "repo_url": spec["repo_url"],
        "license": spec["license"],
        "license_text": spec["license_text"],
        "reuse_system_torch": bool(state_data.get("reuse_system_torch", receipt.get("reuse_system_torch", True))),
        "reused_cuda_torch": bool(state_data.get("reused_cuda_torch", receipt.get("reused_cuda_torch", False))),
        "weights_ready": weights_ok,
        "started_at": str(state_data.get("started_at") or receipt.get("installed_at") or ""),
        "updated_at": str(state_data.get("updated_at") or receipt.get("installed_at") or ""),
        "finished_at": str(state_data.get("finished_at") or receipt.get("installed_at") or ""),
        "last_error": sanitize_log_text(last_error, max_bytes=300),
    }


def install_status(app: Path, backend: str = "all") -> dict:
    backend = validate_backend(backend, allow_all=True)
    app = local_path(app)
    if backend == "all":
        return {
            "ok": True,
            "backend": "all",
            "backends": {name: backend_install_status(app, name) for name in BACKENDS},
        }
    return {"ok": True, **backend_install_status(app, backend)}


def _build_worker_cmd(app: Path, backend: str, reuse_system_torch: bool, run_id: str) -> list[str]:
    return [
        sys.executable,
        "-u",
        str(Path(__file__).resolve()),
        "--install-worker",
        "--app-dir",
        str(app),
        "--backend",
        backend,
        "--reuse-system-torch",
        "1" if reuse_system_torch else "0",
        "--run-id",
        run_id,
    ]


def require_license(backend: str, accept_license: object) -> dict[str, str]:
    backend = validate_backend(backend)
    if accept_license is not None and not isinstance(accept_license, bool):
        raise Fail("talk.invalid_argument", "accept_license must be a boolean")
    spec = BACKENDS[backend]
    if accept_license is not True:
        raise Fail(
            "license_required",
            (
                f"Explicit license acceptance (accept_license=true) is required "
                f"to install {spec['name']} from {spec['repo_url']}."
            ),
            backend=backend,
            repo_url=spec["repo_url"],
            license=spec["license"],
            license_text=spec["license_text"],
        )
    return spec


def start_install(
    app: Path,
    backend: str,
    *,
    accept_license: object = False,
    reuse_system_torch: object = True,
) -> dict:
    """Validate license & safety, then spawn the bounded background installer process."""
    backend = validate_backend(backend)
    if not isinstance(reuse_system_torch, bool):
        raise Fail("talk.invalid_argument", "reuse_system_torch must be a boolean")
    spec = require_license(backend, accept_license)

    app = local_path(app)
    local_path(app, "data").mkdir(parents=True, exist_ok=True)
    local_path(app, "data", "runtime").mkdir(parents=True, exist_ok=True)
    tmp_root = local_path(app, "data", "runtime", ".tmp")
    bdir = local_path(app, "data", "runtime", backend)
    lock_path = _backend_lock_path(app, backend)

    def _start_locked() -> dict:
        current = backend_install_status(app, backend)
        if current["state"] == "installing" and current["pid_alive"]:
            raise Fail(
                "talk.conflict",
                f"{spec['name']} install is already running (pid {current['pid']})",
                status=409,
            )

        bdir.mkdir(parents=True, exist_ok=True)
        prune_stale_temp(app)
        env = _installer_env(tmp_root)
        run_id = uuid.uuid4().hex[:16]
        started_at = _utc_now()
        state_path = local_path(app, "data", "runtime", backend, "install_state.json")
        log_path = local_path(app, "data", "runtime", backend, "install.log")
        receipt_path = local_path(app, "data", "runtime", backend, "install.json")

        initial_state = {
            "backend": backend,
            "run_id": run_id,
            "state": "installing",
            "phase": "starting",
            "pid": 0,
            "repo_url": spec["repo_url"],
            "reuse_system_torch": reuse_system_torch,
            "reused_cuda_torch": False,
            "installed_path": f"data/runtime/{backend}",
            "started_at": started_at,
            "updated_at": started_at,
            "finished_at": "",
            "last_error": "",
            "log_tail": [f"[{started_at}] Starting {spec['name']} installer..."],
        }

        if receipt_path.exists() and not receipt_path.is_symlink():
            receipt_path.unlink()
        log_path.write_text(f"[{started_at}] Starting {spec['name']} installer...\n", encoding="utf-8")

        cmd = _build_worker_cmd(app, backend, reuse_system_torch, run_id)
        popen_kwargs: dict = {
            "cwd": str(app),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
            )
        else:
            popen_kwargs["start_new_session"] = True

        try:
            with log_path.open("ab") as log_fh:
                proc = subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT, **popen_kwargs)
        except OSError as exc:
            now = _utc_now()
            failed_state = {
                **initial_state,
                "state": "failed",
                "phase": "starting",
                "updated_at": now,
                "finished_at": now,
                "last_error": f"Could not start installer: {exc.__class__.__name__}",
            }
            _atomic_write_json(state_path, failed_state)
            raise Fail("talk.spawn_failed", f"Could not start installer process: {exc.__class__.__name__}")

        _SPAWNED_PROCS[proc.pid] = proc
        now = _utc_now()
        existing = _read_json(state_path)
        child_advanced = (
            existing.get("run_id") == run_id
            and (
                (existing.get("pid") and existing.get("pid") != proc.pid)
                or existing.get("phase") not in ("", "starting", None)
            )
        )
        if not child_advanced:
            live_state = {
                **initial_state,
                "pid": proc.pid,
                "updated_at": now,
            }
            _atomic_write_json(state_path, live_state)

        return {
            "ok": True,
            "backend": backend,
            "state": "installing",
            "phase": "starting",
            "pid": proc.pid,
            "pid_alive": _pid_is_alive(proc.pid),
            "repo_url": spec["repo_url"],
            "reuse_system_torch": reuse_system_torch,
            "installed_path": f"data/runtime/{backend}",
            "started_at": started_at,
            "updated_at": now,
            "log_path": f"data/runtime/{backend}/install.log",
            "state_path": f"data/runtime/{backend}/install_state.json",
        }

    return _with_state_lock(lock_path, _start_locked)


def remove_runtime(app: Path, backend: str) -> dict:
    """Safely remove data/runtime/<backend> if no install is active."""
    backend = validate_backend(backend)
    app = local_path(app)
    runtime_root = local_path(app, "data", "runtime")
    bdir = local_path(app, "data", "runtime", backend)
    lock_path = _backend_lock_path(app, backend)

    def _remove_locked() -> dict:
        current = backend_install_status(app, backend)
        if current["state"] == "installing" and current["pid_alive"]:
            raise Fail(
                "talk.conflict",
                f"Cannot remove {backend} runtime while install is active (pid {current['pid']})",
                status=409,
            )
        existed = bdir.exists()
        if existed:
            _safe_rmtree_child(runtime_root, bdir)
        tmp_req = runtime_root / ".tmp" / f"{backend}_requirements_filtered.txt"
        if tmp_req.is_file() and not tmp_req.is_symlink():
            try:
                tmp_req.unlink()
            except OSError:
                pass
        return {
            "ok": True,
            "backend": backend,
            "removed": existed,
            "removed_path": f"data/runtime/{backend}",
        }

    return _with_state_lock(lock_path, _remove_locked)


def _run_logged_step(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log_path: Path,
    deadline: float,
    on_tick,
    label: str,
) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RuntimeError(f"{label} exceeded installer timeout")
    popen_kwargs: dict = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "errors": "replace",
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
    except OSError as exc:
        raise RuntimeError(f"{label} failed to start: {exc}") from exc

    last_flush = time.monotonic()
    timed_out = threading.Event()

    def _watchdog() -> None:
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                timed_out.set()
                _stop_group(proc)
                return
            time.sleep(0.2)

    watcher = threading.Thread(target=_watchdog, daemon=True)
    watcher.start()
    try:
        assert proc.stdout is not None
        with log_path.open("a", encoding="utf-8", errors="replace") as log_fh:
            log_fh.write(f"$ {' '.join(cmd)}\n")
            log_fh.flush()
            while True:
                line = proc.stdout.readline()
                if line:
                    log_fh.write(line)
                    log_fh.flush()
                    now = time.monotonic()
                    if now - last_flush >= 1.0:
                        on_tick()
                        last_flush = now
                elif proc.poll() is not None:
                    break
                elif timed_out.is_set():
                    break
                else:
                    time.sleep(0.05)
        rc = proc.wait()
    finally:
        _stop_group(proc)
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        watcher.join(timeout=1.0)

    if timed_out.is_set():
        raise RuntimeError(f"{label} exceeded installer timeout")
    if rc != 0:
        raise RuntimeError(f"{label} exited with code {rc}")


def run_install_worker(
    app: Path,
    backend: str,
    *,
    reuse_system_torch: bool = True,
    run_id: str = "",
    timeout_seconds: float = INSTALL_TIMEOUT_SECONDS,
) -> dict:
    """Execute the 4-phase bounded installer workflow and write atomic state + receipt."""
    backend = validate_backend(backend)
    app = local_path(app)
    spec = BACKENDS[backend]
    bdir = local_path(app, "data", "runtime", backend)
    bdir.mkdir(parents=True, exist_ok=True)
    tmp_root = local_path(app, "data", "runtime", ".tmp")
    env = _installer_env(tmp_root)

    state_path = local_path(app, "data", "runtime", backend, "install_state.json")
    log_path = local_path(app, "data", "runtime", backend, "install.log")
    lock_path = _backend_lock_path(app, backend)
    receipt_path = local_path(app, "data", "runtime", backend, "install.json")

    prev = _read_json(state_path)
    started_at = str(prev.get("started_at") or _utc_now())
    eff_run_id = run_id or str(prev.get("run_id") or uuid.uuid4().hex[:16])
    deadline = time.monotonic() + max(5.0, float(timeout_seconds))
    current_phase = "starting"
    reused_cuda = False
    skipped_pkgs: list[str] = []

    def append_log(msg: str) -> None:
        with log_path.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(f"[{_utc_now()}] {msg}\n")
            fh.flush()

    def write_state(state: str, phase: str, *, last_error: str = "", finished: bool = False) -> dict:
        now = _utc_now()
        payload = {
            "backend": backend,
            "run_id": eff_run_id,
            "state": state,
            "phase": phase,
            "pid": os.getpid(),
            "repo_url": spec["repo_url"],
            "reuse_system_torch": reuse_system_torch,
            "reused_cuda_torch": reused_cuda,
            "installed_path": f"data/runtime/{backend}",
            "started_at": started_at,
            "updated_at": now,
            "finished_at": now if finished else "",
            "last_error": sanitize_log_text(last_error, max_bytes=300),
            "log_tail": _read_log_tail(log_path),
        }
        _with_state_lock(lock_path, lambda: _atomic_write_json(state_path, payload))
        if finished:
            import store as _store

            _store.bump_existing_host_db(app / "data" / "app.sqlite3")
        return payload

    try:
        # Phase 1: Clone upstream repo (preserving user-staged weights across Reinstall!)
        current_phase = "cloning"
        append_log(f"Phase 1/4: Cloning {spec['repo_url']} into data/runtime/{backend}/repo")
        write_state("installing", current_phase)
        repo_dir = local_path(app, "data", "runtime", backend, "repo")
        preserved_weights: list[tuple[str, Path]] = []
        weights_backup_root = bdir / f".weights_backup_{eff_run_id}"
        for wname in ("models", "pretrained_weights"):
            wsrc = repo_dir / wname
            if wsrc.is_dir() and not wsrc.is_symlink() and any(wsrc.iterdir()):
                weights_backup_root.mkdir(parents=True, exist_ok=True)
                wdst = weights_backup_root / wname
                shutil.move(str(wsrc), str(wdst))
                preserved_weights.append((wname, wdst))
                append_log(f"Preserved user-staged {wname}/ across reinstall.")
        try:
            _safe_rmtree_child(bdir, repo_dir)
            _run_logged_step(
                ["git", "clone", "--depth", "1", spec["repo_url"], str(repo_dir)],
                cwd=bdir,
                env=env,
                log_path=log_path,
                deadline=deadline,
                on_tick=lambda: write_state("installing", current_phase),
                label="git clone",
            )
            for wname, wbak in preserved_weights:
                wdest = repo_dir / wname
                if wdest.is_symlink():
                    wdest.unlink()
                elif wdest.is_dir():
                    _safe_rmtree_child(repo_dir, wdest)
                elif wdest.exists():
                    wdest.unlink()
                shutil.move(str(wbak), str(wdest))
                append_log(f"Restored user-staged {wname}/ into freshly cloned repo.")
        except BaseException:
            # Restore preserved weights on clone failure so user never loses downloaded models!
            if preserved_weights:
                if repo_dir.is_symlink() or (repo_dir.exists() and not repo_dir.is_dir()):
                    repo_dir.unlink()
                repo_dir.mkdir(parents=True, exist_ok=True)
                for wname, wbak in preserved_weights:
                    if not wbak.exists():
                        continue
                    try:
                        wdest = repo_dir / wname
                        if wdest.is_symlink():
                            wdest.unlink()
                        elif wdest.is_dir():
                            _safe_rmtree_child(repo_dir, wdest)
                        elif wdest.exists():
                            wdest.unlink()
                        shutil.move(str(wbak), str(wdest))
                        append_log(f"Restored user-staged {wname}/ after clone failure.")
                    except OSError as restore_exc:
                        append_log(
                            f"WARNING: Could not restore {wname}/ "
                            f"(kept safely in {wbak.parent.name}): {restore_exc}"
                        )
            raise
        finally:
            if (
                weights_backup_root.exists()
                and not weights_backup_root.is_symlink()
                and weights_backup_root.is_dir()
                and not any(weights_backup_root.iterdir())
            ):
                try:
                    weights_backup_root.rmdir()
                except OSError:
                    pass

        # Phase 2: Create isolated venv
        current_phase = "creating_venv"
        venv_dir = local_path(app, "data", "runtime", backend, "venv")
        _safe_rmtree_child(bdir, venv_dir)
        venv_cmd = [sys.executable, "-m", "venv"]
        if reuse_system_torch:
            venv_cmd.append("--system-site-packages")
        venv_cmd.append(str(venv_dir))
        append_log(
            f"Phase 2/4: Creating venv at data/runtime/{backend}/venv "
            f"(reuse_system_torch={reuse_system_torch})"
        )
        write_state("installing", current_phase)
        _run_logged_step(
            venv_cmd,
            cwd=bdir,
            env=env,
            log_path=log_path,
            deadline=deadline,
            on_tick=lambda: write_state("installing", current_phase),
            label="venv creation",
        )
        venv_py = _venv_python_in(venv_dir)
        if venv_py is None:
            raise RuntimeError("Created venv is missing its python interpreter")

        # Phase 3: Install requirements.txt
        current_phase = "installing_requirements"
        append_log("Phase 3/4: Installing requirements with pip --no-cache-dir")
        write_state("installing", current_phase)
        req_file = repo_dir.joinpath(*spec["requirements"].split("/"))
        if req_file.is_file() and not req_file.is_symlink():
            if reuse_system_torch:
                reused_cuda = _probe_cuda_torch(venv_py, env)
                append_log(
                    "System CUDA PyTorch detected in venv; filtering duplicate torch packages."
                    if reused_cuda
                    else "System CUDA PyTorch not detected; installing full requirements."
                )
            raw_reqs = req_file.read_text(encoding="utf-8", errors="replace")
            filtered_reqs, skipped_pkgs = filter_requirements_text(raw_reqs, skip_torch=reused_cuda)
            if skipped_pkgs:
                append_log("Filtered already-available CUDA packages: " + ", ".join(skipped_pkgs))
            if _has_installable_reqs(filtered_reqs):
                staged_req = local_path(app, "data", "runtime", ".tmp", f"{backend}_requirements_filtered.txt")
                staged_req.write_text(filtered_reqs, encoding="utf-8")
                _run_logged_step(
                    [str(venv_py), "-m", "pip", "install", "--no-cache-dir", "-r", str(staged_req)],
                    cwd=repo_dir,
                    env=env,
                    log_path=log_path,
                    deadline=deadline,
                    on_tick=lambda: write_state("installing", current_phase),
                    label="pip install",
                )
            else:
                append_log("No additional pip requirements left after filtering system CUDA packages.")
        else:
            append_log(f"No {spec['requirements']} found in cloned repo; skipping pip step.")

        # Phase 4: Verify entrypoint & write atomic receipt
        current_phase = "verifying"
        append_log(f"Phase 4/4: Verifying entrypoint {spec['entrypoint']} and writing install.json")
        write_state("installing", current_phase)
        entry_path = repo_dir.joinpath(*spec["entrypoint"].split("/"))
        if (
            entry_path.is_symlink()
            or not entry_path.is_file()
            or not entry_path.resolve().is_relative_to(repo_dir.resolve())
        ):
            raise RuntimeError(f"Expected entrypoint missing after clone: {spec['entrypoint']}")

        finished_at = _utc_now()
        receipt = {
            "schema_version": 1,
            "backend": backend,
            "name": spec["name"],
            "repo_slug": spec["repo_slug"],
            "repo_url": spec["repo_url"],
            "license": spec["license"],
            "license_accepted": True,
            "reuse_system_torch": reuse_system_torch,
            "reused_cuda_torch": reused_cuda,
            "skipped_packages": skipped_pkgs,
            "repo_path": repo_dir.relative_to(app).as_posix(),
            "venv_path": venv_dir.relative_to(app).as_posix(),
            "python_path": venv_py.relative_to(app).as_posix(),
            "entrypoint_path": entry_path.relative_to(app).as_posix(),
            "git_commit": _git_head_sha(repo_dir, env),
            "installed_at": finished_at,
        }
        _with_state_lock(lock_path, lambda: _atomic_write_json(receipt_path, receipt))
        append_log(f"{spec['name']} runtime install completed and verified.")
        return write_state("ready", "complete", finished=True)
    except Exception as exc:
        msg = f"{exc.__class__.__name__}: {exc}"
        append_log(f"ERROR ({current_phase}): {msg}")
        return write_state("failed", current_phase, last_error=msg, finished=True)


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rocko Talking Studio isolated runtime installer worker")
    parser.add_argument("--install-worker", action="store_true", required=True)
    parser.add_argument("--app-dir", required=True)
    parser.add_argument("--backend", required=True)
    parser.add_argument("--reuse-system-torch", default="1")
    parser.add_argument("--run-id", default="")
    ns = parser.parse_args(argv)
    reuse = str(ns.reuse_system_torch).strip().lower() not in ("0", "false", "no")
    res = run_install_worker(Path(ns.app_dir), ns.backend, reuse_system_torch=reuse, run_id=ns.run_id)
    return 0 if res.get("state") == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
