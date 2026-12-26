"""Runs MuseTalk inside the app-local venv (data/runtime). No shell, no downloads."""
import json
import os
import subprocess
import time
from store import Fail

POLL = 2.0
STEPS = [
    "Create the venv with Python 3.12 at data/runtime/venv (inside this app folder).",
    "Place the MuseTalk source in data/runtime/src (scripts/inference.py must exist).",
    "Use a provisioned venv with the MuseTalk requirements and GPU libraries.",
    "Copy the model weights into data/runtime/src/models by hand. This app never downloads weights.",
    "Rocko writes TTS audio and the avatar to data/inbox/<sha256>.<ext>; finished videos go to data/outputs.",
]


def runtime_python(app):
    venv = app / "data" / "runtime" / "venv"
    if venv.resolve() != venv or venv.drive.upper() == "C:":
        return None
    return next((p for p in (venv / "bin" / "python", venv / "Scripts" / "python.exe")
                 if p.is_file() and p.resolve().drive.upper() != "C:"), None)


def local_path(app, *parts):
    path = app.joinpath(*parts)
    if path.resolve() != path or path.drive.upper() == "C:":
        raise Fail("talk.unsafe_path", "Video jobs require local app storage off the system drive")
    return path


def runtime(app):
    app = app.resolve()
    rt = app / "data" / "runtime"
    py = runtime_python(app)
    miss = []
    if py is None:
        miss.append("data/runtime/venv python")
    if not (rt / "src" / "scripts" / "inference.py").is_file():
        miss.append("data/runtime/src/scripts/inference.py")
    m = rt / "src" / "models"
    if not (m.is_dir() and any(m.iterdir())):
        miss.append("data/runtime/src/models (weights)")
    return py, miss


def build_cmd(py, cfg, out, bbox, fps):
    # UNVERIFIED upstream call: MuseTalk flags may differ by version. Kept in this one function.
    return [str(py), "-m", "scripts.inference", "--inference_config", str(cfg), "--result_dir", str(out),
            "--bbox_shift", str(bbox), "--fps", str(fps)]


def _stop(p):
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


def run_engine(app, cmd, cwd, log_id, gpu_device, progress, label, timeout):
    cache = local_path(app, "data", "runtime", "cache")
    logs = local_path(app, "data", "logs")
    for subdir in ("tmp", "hf", "torch", "pip", "xdg", "mpl", "cuda"):
        local_path(cache, subdir).mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "CUDA_VISIBLE_DEVICES") if k in os.environ}
    c = str(cache)
    env.update(HOME=c, USERPROFILE=c, TMPDIR=c + "/tmp", TEMP=c + "/tmp", TMP=c + "/tmp",
               HF_HOME=c + "/hf", TORCH_HOME=c + "/torch", PIP_CACHE_DIR=c + "/pip",
               XDG_CACHE_HOME=c + "/xdg", MPLCONFIGDIR=c + "/mpl", CUDA_CACHE_PATH=c + "/cuda",
               HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    if gpu_device not in (None, ""):
        raw_dev = str(gpu_device).strip()
        cleaned = raw_dev[5:] if raw_dev.lower().startswith("cuda:") else raw_dev
        if cleaned:
            env["CUDA_VISIBLE_DEVICES"] = cleaned
    t0 = time.monotonic()
    with local_path(logs, log_id + ".log").open("wb") as log:
        try:
            p = subprocess.Popen(cmd, cwd=str(cwd), env=env,
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        except OSError as e:
            raise Fail("talk.spawn_failed", "could not start runtime: %s" % e.__class__.__name__)
        try:
            while p.poll() is None:
                el = time.monotonic() - t0
                if el > timeout:
                    raise Fail("talk.timeout", "render exceeded %d s and was stopped" % timeout)
                progress(min(90, 5 + int(el / 10)), label + " running")
                time.sleep(POLL)
        finally:
            _stop(p)
    if p.returncode != 0:
        raise Fail("talk.render_failed", f"{label} exited with {p.returncode}; see data/logs/{log_id}.log")


def render(app, avatar, audio, bbox, fps, rid, gpu_device, progress, timeout=3500):
    app = app.resolve()
    py, miss = runtime(app)
    if miss:
        raise Fail("runtime.missing", "Runtime or weights missing: " + "; ".join(miss))
    source = local_path(app, "data", "runtime", "src")
    out = local_path(app, "data", "work", rid, "out")
    out.mkdir(parents=True, exist_ok=True)
    cfg = local_path(out.parent, "cfg.yaml")  # JSON is valid YAML
    cfg.write_text(json.dumps({"task_0": {"video_path": str(avatar), "audio_path": str(audio),
                                          "bbox_shift": bbox}}), encoding="utf-8")
    run_engine(app, build_cmd(py, cfg, out, bbox, fps), source, rid, gpu_device, progress, "MuseTalk", timeout)
    vids = sorted(
        (p for p in out.rglob("*.mp4") if p.is_file() and p.resolve() == p and p.stat().st_size),
        key=lambda p: p.stat().st_mtime,
    )
    if not vids:
        raise Fail("talk.render_failed", "no mp4 produced; see data/logs/%s.log" % rid)
    return vids[-1]
