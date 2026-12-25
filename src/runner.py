"""Runs MuseTalk inside the app-local venv (data/runtime). No shell, no downloads."""
import json, os, subprocess, time
from pathlib import Path
from store import Fail

POLL = 2.0
STEPS = [
    "Create the venv with Python 3.12 at data/runtime/venv (inside this app folder).",
    "Place the MuseTalk source in data/runtime/src (scripts/inference.py must exist).",
    "Install the MuseTalk requirements into that venv after you approve them.",
    "Copy the model weights into data/runtime/src/models by hand. This app never downloads weights.",
    "Rocko writes TTS audio and the avatar to data/inbox/<sha256>.<ext>; finished videos go to data/outputs.",
]


def runtime(app):
    rt = app / "data" / "runtime"
    py = next((p for p in (rt / "venv" / "bin" / "python", rt / "venv" / "Scripts" / "python.exe")
               if p.is_file()), None)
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


def render(app, avatar, audio, bbox, fps, rid, gpu_device, progress, timeout=3500):
    py, miss = runtime(app)
    if miss:
        raise Fail("runtime.missing", "Runtime or weights missing: " + "; ".join(miss))
    rt = app / "data" / "runtime"
    cache, logs = rt / "cache", app / "data" / "logs"
    work = app / "data" / "work" / rid
    out = work / "out"
    for d in (out, logs, cache / "tmp"):
        d.mkdir(parents=True, exist_ok=True)
    cfg = work / "cfg.yaml"  # JSON is valid YAML
    cfg.write_text(json.dumps({"task_0": {"video_path": str(avatar), "audio_path": str(audio),
                                          "bbox_shift": bbox}}), encoding="utf-8")
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "CUDA_VISIBLE_DEVICES") if k in os.environ}
    c = str(cache)
    env.update(HOME=c, USERPROFILE=c, TMPDIR=c + "/tmp", TEMP=c + "/tmp", TMP=c + "/tmp",
               HF_HOME=c + "/hf", TORCH_HOME=c + "/torch", PIP_CACHE_DIR=c + "/pip",
               HF_HUB_OFFLINE="1", PYTHONNOUSERSITE="1")
    if gpu_device not in (None, ""):
        raw_dev = str(gpu_device).strip()
        cleaned = raw_dev[5:] if raw_dev.lower().startswith("cuda:") else raw_dev
        if cleaned:
            env["CUDA_VISIBLE_DEVICES"] = cleaned
    t0 = time.monotonic()
    with (logs / (rid + ".log")).open("wb") as log:
        try:
            p = subprocess.Popen(build_cmd(py, cfg, out, bbox, fps), cwd=str(rt / "src"), env=env,
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        except OSError as e:
            raise Fail("talk.spawn_failed", "could not start runtime: %s" % e.__class__.__name__)
        try:
            while p.poll() is None:
                el = time.monotonic() - t0
                if el > timeout:
                    raise Fail("talk.timeout", "render exceeded %d s and was stopped" % timeout)
                progress(min(90, 5 + int(el / 10)), "MuseTalk running")
                time.sleep(POLL)
        finally:
            _stop(p)
    if p.returncode != 0:
        raise Fail("talk.render_failed", "MuseTalk exited with %s; see data/logs/%s.log" % (p.returncode, rid))
    vids = sorted(out.rglob("*.mp4"), key=lambda x: x.stat().st_mtime)
    if not vids:
        raise Fail("talk.render_failed", "no mp4 produced; see data/logs/%s.log" % rid)
    return vids[-1]
