"""LivePortrait options, local runtime probe, and argument-vector adapter."""
from pathlib import Path

import runner
from store import Fail, REF, inbox

ENGINE = "liveportrait"
STEPS = [
    (
        "Click Install LivePortrait in Talking Engines (or call runtime_install with accept_license=true) "
        "to clone KlingAIResearch/LivePortrait into data/runtime/liveportrait/repo "
        "and create data/runtime/liveportrait/venv."
    ),
    "Stage the LivePortrait and InsightFace checkpoint files reported under missing inside pretrained_weights/.",
    "Legacy layout at data/runtime/liveportrait/inference.py with data/runtime/venv also remains supported.",
    "Use a still image and a driving video from data/inbox. Combined mode uses the session speech audio in MuseTalk.",
]
WEIGHTS = [
    *("liveportrait/base_models/" + name + ".pth" for name in (
        "appearance_feature_extractor", "motion_extractor", "spade_generator", "warping_module"
    )),
    "liveportrait/retargeting_models/stitching_retargeting_module.pth",
    "liveportrait/landmark.onnx",
    "insightface/models/buffalo_l/2d106det.onnx",
    "insightface/models/buffalo_l/det_10g.onnx",
]
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")
VIDEO_SUFFIXES = (".mp4", ".mov", ".avi", ".webm")
REGIONS = ("all", "pose", "exp", "eyes", "lip")


def liveportrait_source(app: Path) -> Path:
    """Prefer 1-click installed data/runtime/liveportrait/repo; fall back to legacy data/runtime/liveportrait."""
    base = app.resolve()
    root = base / "data" / "runtime" / "liveportrait"
    repo = root / "repo"
    if (repo / "inference.py").is_file() or repo.is_dir() or (root / "install.json").is_file():
        return repo
    return root


def runtime(app):
    try:
        app_resolved = runner.local_path(app)
        root = runner.local_path(app_resolved, "data", "runtime", "liveportrait")
    except Fail:
        return None, ["LivePortrait source and weights must be in the app on a non-system drive"]
    source = liveportrait_source(app_resolved)
    py = runner.runtime_python(app_resolved, backend="liveportrait")
    missing = []
    if source != root:
        try:
            source = runner.local_path(app_resolved, "data", "runtime", "liveportrait", "repo")
        except Fail:
            return py, ["LivePortrait source and weights must be in the app on a non-system drive"]
    if source.is_symlink() or runner.is_system_drive_path(source) or not source.resolve().is_relative_to(app_resolved):
        return py, ["LivePortrait source and weights must be in the app on a non-system drive"]
    if py is None:
        if source != root:
            missing.append("data/runtime/liveportrait/venv python")
        else:
            missing.append("data/runtime/venv python")
    for relative in ["inference.py", *("pretrained_weights/" + name for name in WEIGHTS)]:
        file = source / relative
        # Check presence only. Loading checkpoints belongs to an explicit GPU job.
        if (
            file.is_symlink()
            or not file.is_file()
            or not file.resolve().is_relative_to(source.resolve())
            or not file.stat().st_size
        ):
            missing.append(file.relative_to(app_resolved).as_posix())
    return py, missing


def status(app):
    py, missing = runtime(app)
    app_resolved = app.resolve()
    source = liveportrait_source(app_resolved)
    install_state = "not_installed"
    try:
        install_state = runner.backend_install_status(app_resolved, "liveportrait")["state"]
    except Fail:
        pass
    out = {
        "ready": not missing,
        "missing": missing,
        "steps": STEPS,
        "license": "MIT",
        "install_state": install_state,
    }
    if py is not None:
        out["python_path"] = py.relative_to(app_resolved).as_posix()
    if source.exists() and not source.is_symlink() and source.resolve().is_relative_to(app_resolved):
        out["source_path"] = source.relative_to(app_resolved).as_posix()
    return out


def engine(options, default=ENGINE):
    value = options.get("engine", default)
    if value not in ("musetalk", ENGINE, "combined"):
        raise Fail("talk.invalid_argument", "engine must be musetalk, liveportrait or combined")
    return value


def recipe(options):
    driving = options.get("driving_ref", "")
    if not isinstance(driving, str) or not REF.fullmatch(driving):
        raise Fail("talk.invalid_argument", "driving_ref must be '' or sha256:<64 hex>")
    supplied = options.get("motion", {})
    if not isinstance(supplied, dict) or supplied.keys() - {
        "region", "strength", "eye_retargeting", "lip_retargeting"
    }:
        raise Fail("talk.invalid_argument", "Invalid motion options")
    result = {
        "region": supplied.get("region", "all"),
        "strength": supplied.get("strength", 1),
        "eye_retargeting": supplied.get("eye_retargeting", False),
        "lip_retargeting": supplied.get("lip_retargeting", False),
    }
    if result["region"] not in REGIONS:
        raise Fail("talk.invalid_argument", "motion.region must be all, pose, exp, eyes or lip")
    strength = result["strength"]
    if type(strength) not in (float, int) or not 0 <= strength <= 2:
        raise Fail("talk.invalid_argument", "motion.strength must be 0..2")
    if type(result["eye_retargeting"]) is not bool or type(result["lip_retargeting"]) is not bool:
        raise Fail("talk.invalid_argument", "Retargeting options must be booleans")
    return driving, result


def media(app: Path, ref: str, label: str, extensions=()):
    if not ref:
        return None, label + " is not set"
    path, problem = inbox(app, ref)
    if problem:
        return None, f"{label}: {problem}"
    if extensions and path.suffix.lower() not in extensions:
        return None, f"{label} must use one of: {', '.join(extensions)}"
    return path, None


def render(app, avatar, driving, motion, rid, gpu_device, progress, timeout=3500, *, gpu_uuid=None):
    app = runner.local_path(app)
    py, missing = runtime(app)
    if missing:
        raise Fail("runtime.missing", "LivePortrait runtime or weights missing: " + "; ".join(missing))
    out = runner.local_path(app, "data", "work", rid, "liveportrait")
    out.mkdir(parents=True, exist_ok=True)
    source = liveportrait_source(app)
    source = runner.local_path(app, *source.relative_to(app).parts)
    cmd = [
        str(py), str(source / "inference.py"), "--source", str(avatar), "--driving", str(driving),
        "--output-dir", str(out), "--animation-region", motion["region"],
        "--driving-multiplier", str(motion["strength"]),
    ]
    if motion["eye_retargeting"]:
        cmd.append("--flag-eye-retargeting")
    if motion["lip_retargeting"]:
        cmd.append("--flag-lip-retargeting")

    runner.run_engine(
        app, cmd, source, rid + "-liveportrait", gpu_device, progress, "LivePortrait", timeout, gpu_uuid=gpu_uuid
    )
    # LivePortrait also writes a side-by-side comparison. The composed video is
    # the only stage output sent to MuseTalk or published.
    video = out / f"{avatar.stem}--{driving.stem}.mp4"
    if video.is_symlink() or not video.is_file() or not video.stat().st_size:
        raise Fail("talk.render_failed", f"LivePortrait produced no portrait MP4; see data/logs/{rid}-liveportrait.log")
    return video
