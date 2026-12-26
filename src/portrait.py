"""LivePortrait options, local runtime probe, and argument-vector adapter."""
from pathlib import Path

import runner
from store import Fail, REF, inbox

ENGINE = "liveportrait"
STEPS = [
    "Use the existing data/runtime/venv for both GPU engines.",
    "Place the MIT LivePortrait source at data/runtime/liveportrait with inference.py at its root.",
    "Provide the LivePortrait and InsightFace checkpoint files reported under missing.",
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


def runtime(app):
    source = app / "data" / "runtime" / "liveportrait"
    py = runner.runtime_python(app)
    missing = []
    if source.resolve() != source or source.drive.upper() == "C:":
        return py, ["LivePortrait source and weights must be in the app on a non-system drive"]
    if py is None:
        missing.append("data/runtime/venv python")
    for relative in ["inference.py", *("pretrained_weights/" + name for name in WEIGHTS)]:
        file = source / relative
        # Check presence only. Loading checkpoints belongs to an explicit GPU job.
        if not file.is_file() or not file.resolve().is_relative_to(source) or not file.stat().st_size:
            missing.append(file.relative_to(app).as_posix())
    return py, missing


def status(app):
    _, missing = runtime(app)
    return {"ready": not missing, "missing": missing, "steps": STEPS, "license": "MIT"}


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


def render(app, avatar, driving, motion, rid, gpu_device, progress, timeout=3500):
    app = app.resolve()
    py, missing = runtime(app)
    if missing:
        raise Fail("runtime.missing", "LivePortrait runtime or weights missing: " + "; ".join(missing))
    out = runner.local_path(app, "data", "work", rid, "liveportrait")
    out.mkdir(parents=True, exist_ok=True)
    source = app / "data" / "runtime" / "liveportrait"
    cmd = [
        str(py), str(source / "inference.py"), "--source", str(avatar), "--driving", str(driving),
        "--output-dir", str(out), "--animation-region", motion["region"],
        "--driving-multiplier", str(motion["strength"]),
    ]
    if motion["eye_retargeting"]:
        cmd.append("--flag-eye-retargeting")
    if motion["lip_retargeting"]:
        cmd.append("--flag-lip-retargeting")

    runner.run_engine(app, cmd, source, rid + "-liveportrait", gpu_device, progress, "LivePortrait", timeout)
    # LivePortrait also writes a side-by-side comparison. The composed video is
    # the only stage output sent to MuseTalk or published.
    video = out / f"{avatar.stem}--{driving.stem}.mp4"
    if video.is_symlink() or not video.is_file() or not video.stat().st_size:
        raise Fail("talk.render_failed", f"LivePortrait produced no portrait MP4; see data/logs/{rid}-liveportrait.log")
    return video
