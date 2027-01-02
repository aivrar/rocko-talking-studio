"""MuseTalk 1.0 / 1.5 engine adapter with explicit CLI flag validation."""
from __future__ import annotations

from pathlib import Path
import re

import rocko_packs_core
import runner
from store import Fail

ENGINE = "musetalk"
PACK_ID = "musetalk-1.5"
OUTPUT_USE = "commercial"
DEFAULT_VRAM_MB = 6144

_ARG_FLAG_RE = re.compile(r"""add_argument\(\s*['"](--[A-Za-z0-9_-]+)['"]""")

_REQUIRED_BASE_FLAGS = ("--inference_config", "--result_dir")
_OPTIONAL_FLAGS = (
    "--bbox_shift",
    "--fps",
    "--version",
    "--unet_model_path",
    "--unet_config",
    "--whisper_dir",
    "--ffmpeg_path",
)


def _catalog_file(app: Path) -> Path:
    local = app / "rocko-packs.json"
    if local.is_file() and not local.is_symlink():
        return local
    return Path(__file__).resolve().parents[2] / "rocko-packs.json"


def _safe_pack_source(app: Path) -> Path | None:
    """Return verified MuseTalk pack directory if installed via rocko_packs_core."""
    try:
        st = rocko_packs_core.pack_status(app, PACK_ID, catalog_path=_catalog_file(app))
        if st.get("installed"):
            pdir = rocko_packs_core.pack_storage_root(app, pack_id=PACK_ID)
            if (pdir / "scripts" / "inference.py").is_file() and not (pdir / "scripts" / "inference.py").is_symlink():
                return pdir
            if (pdir / "repo" / "scripts" / "inference.py").is_file() and not (
                pdir / "repo" / "scripts" / "inference.py"
            ).is_symlink():
                return pdir / "repo"
    except (rocko_packs_core.PackError, OSError, ValueError):
        pass
    return None


def probe_musetalk_cli(source_dir: Path | None) -> dict:
    """Inspect installed MuseTalk ``scripts/inference.py`` to verify exact CLI flags without executing it."""
    if source_dir is None:
        return {
            "cli_verified": False,
            "detected_flags": [],
            "model_version": "unverified",
            "unet_path": "",
            "unet_config": "",
            "whisper_dir": "",
            "note": "MuseTalk source directory is not installed.",
        }
    try:
        src = Path(source_dir)
        entry = src / "scripts" / "inference.py"
        if entry.is_symlink() or not entry.is_file():
            return {
                "cli_verified": False,
                "detected_flags": [],
                "model_version": "unverified",
                "unet_path": "",
                "unet_config": "",
                "whisper_dir": "",
                "note": "scripts/inference.py not found.",
            }
        text = entry.read_text(encoding="utf-8", errors="replace")[:262_144]
    except OSError:
        return {
            "cli_verified": False,
            "detected_flags": [],
            "model_version": "unverified",
            "unet_path": "",
            "unet_config": "",
            "whisper_dir": "",
            "note": "Could not read scripts/inference.py.",
        }

    flags = sorted(set(_ARG_FLAG_RE.findall(text)))
    flag_set = set(flags)
    has_required = all(f in flag_set for f in _REQUIRED_BASE_FLAGS)

    # Detect MuseTalk v1.5 vs v1.0 checkpoints inside models/
    models = src / "models"
    v15_unet = models / "musetalkV15" / "unet.pth"
    v15_cfg = models / "musetalkV15" / "musetalk.json"
    v10_unet = models / "musetalk" / "pytorch_model.bin"
    v10_cfg = models / "musetalk" / "musetalk.json"
    whisper_dir = models / "whisper"

    model_version = "unverified"
    unet_path = ""
    unet_config = ""
    if v15_unet.is_file() and not v15_unet.is_symlink():
        model_version = "v15"
        unet_path = v15_unet.relative_to(src).as_posix()
        if v15_cfg.is_file() and not v15_cfg.is_symlink():
            unet_config = v15_cfg.relative_to(src).as_posix()
    elif v10_unet.is_file() and not v10_unet.is_symlink():
        model_version = "v1"
        unet_path = v10_unet.relative_to(src).as_posix()
        if v10_cfg.is_file() and not v10_cfg.is_symlink():
            unet_config = v10_cfg.relative_to(src).as_posix()
    elif models.is_dir() and not models.is_symlink() and any(models.iterdir()):
        model_version = "custom_staged"

    whisper_rel = (
        whisper_dir.relative_to(src).as_posix()
        if (whisper_dir.is_dir() and not whisper_dir.is_symlink())
        else ""
    )
    cli_verified = bool(has_required)
    note = (
        f"Verified {len(flags)} CLI flag(s) in scripts/inference.py (weights={model_version})."
        if cli_verified
        else "scripts/inference.py does not declare standard --inference_config/--result_dir flags; using safe base command."
    )
    return {
        "cli_verified": cli_verified,
        "detected_flags": flags,
        "model_version": model_version,
        "unet_path": unet_path,
        "unet_config": unet_config,
        "whisper_dir": whisper_rel,
        "note": note,
    }


def build_cmd(
    py: Path | str,
    cfg: Path | str,
    out: Path | str,
    bbox: int,
    fps: int,
    *,
    source_dir: Path | None = None,
) -> list[str]:
    """Build an explicit MuseTalk CLI argument vector validated against installed scripts/inference.py."""
    cmd = [
        str(py),
        "-m",
        "scripts.inference",
        "--inference_config",
        str(cfg),
        "--result_dir",
        str(out),
    ]
    probe = probe_musetalk_cli(source_dir) if source_dir is not None else None
    if probe is None or not probe["detected_flags"]:
        # Preserve standard base CLI flags when running without source inspection or against stub tests.
        cmd.extend(["--bbox_shift", str(bbox), "--fps", str(fps)])
        return cmd

    flags = set(probe["detected_flags"])
    if "--bbox_shift" in flags:
        cmd.extend(["--bbox_shift", str(bbox)])
    if "--fps" in flags:
        cmd.extend(["--fps", str(fps)])
    if probe["model_version"] in ("v15", "v1") and "--version" in flags:
        cmd.extend(["--version", probe["model_version"]])
    if probe["unet_path"] and "--unet_model_path" in flags:
        cmd.extend(["--unet_model_path", probe["unet_path"]])
    if probe["unet_config"] and "--unet_config" in flags:
        cmd.extend(["--unet_config", probe["unet_config"]])
    if probe["whisper_dir"] and "--whisper_dir" in flags:
        cmd.extend(["--whisper_dir", probe["whisper_dir"]])
    return cmd


def status(app: Path) -> dict:
    """Return MuseTalk runtime + CLI verification status."""
    py, missing = runner.runtime(app)
    pack_src = _safe_pack_source(app)
    source = pack_src if pack_src is not None else runner.musetalk_source(app)
    if pack_src is not None and missing:
        pack_py = runner._venv_python_in(pack_src / "venv") or py
        if pack_py is not None and (pack_src / "scripts" / "inference.py").is_file():
            models_dir = pack_src / "models"
            if models_dir.is_dir() and any(models_dir.iterdir()):
                py = pack_py
                missing = []
    cli_info = probe_musetalk_cli(source if source.is_dir() else None)
    return {
        "engine": ENGINE,
        "pack_id": PACK_ID,
        "ready": not missing,
        "missing": missing,
        "cli_verified": cli_info["cli_verified"],
        "detected_flags": cli_info["detected_flags"],
        "model_version": cli_info["model_version"],
        "note": cli_info["note"],
        "output_use": OUTPUT_USE,
        "tier": "8",
        "gpu_vram_mb": DEFAULT_VRAM_MB,
        "python_path": py.relative_to(app.resolve()).as_posix() if (py and py.resolve().is_relative_to(app.resolve())) else "",
    }


def render_turn(
    app: Path,
    portrait_path: Path,
    audio_path: Path,
    *,
    bbox_shift: int = 0,
    fps: int = 25,
    rid: str,
    gpu_device: str | None = None,
    gpu_uuid: str | None = None,
    progress=None,
    timeout: int = 1800,
) -> Path:
    """Run MuseTalk on one speaker turn while preserving the leased GPU UUID."""
    import json as _json

    cb = progress if callable(progress) else (lambda _p, _m: None)
    py, missing = runner.runtime(app)
    if not missing:
        return runner.render(
            app,
            portrait_path,
            audio_path,
            bbox_shift,
            fps,
            rid,
            gpu_device,
            cb,
            timeout=timeout,
            gpu_uuid=gpu_uuid,
        )
    pack_src = _safe_pack_source(app)
    pack_py = (runner._venv_python_in(pack_src / "venv") or py) if pack_src is not None else None
    if pack_src is not None and pack_py is not None and (pack_src / "models").is_dir():
        out = runner.local_path(app, "data", "work", rid, "out")
        out.mkdir(parents=True, exist_ok=True)
        cfg = runner.local_path(out.parent, "cfg.yaml")
        cfg.write_text(
            _json.dumps({"task_0": {"video_path": str(portrait_path), "audio_path": str(audio_path), "bbox_shift": bbox_shift}}),
            encoding="utf-8",
        )
        cmd = build_cmd(pack_py, cfg, out, bbox_shift, fps, source_dir=pack_src)
        runner.run_engine(app, cmd, pack_src, rid, gpu_device, cb, "MuseTalk", timeout, gpu_uuid=gpu_uuid)
        vids = sorted(
            (p for p in out.rglob("*.mp4") if p.is_file() and not p.is_symlink() and p.stat().st_size),
            key=lambda p: p.stat().st_mtime,
        )
        if not vids:
            raise Fail("talk.render_failed", f"MuseTalk pack produced no mp4; see data/logs/{rid}.log")
        return vids[-1]
    raise Fail("runtime.missing", "MuseTalk runtime or weights missing: " + "; ".join(missing))
