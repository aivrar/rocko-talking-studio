"""Hallo3 24 GB+ VRAM portrait talking engine adapter."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import rocko_packs_core
import runner
from store import Fail

ENGINE = "hallo3"
PACK_ID = "hallo3"
OUTPUT_USE = "unknown"
DEFAULT_VRAM_MB = 20480


def _catalog_file(app: Path) -> Path:
    local = app / "rocko-packs.json"
    if local.is_file() and not local.is_symlink():
        return local
    return Path(__file__).resolve().parents[2] / "rocko-packs.json"


def _find_hallo3_root(app: Path) -> Path | None:
    try:
        st = rocko_packs_core.pack_status(app, PACK_ID, catalog_path=_catalog_file(app))
        if st.get("installed"):
            return rocko_packs_core.pack_storage_root(app, pack_id=PACK_ID)
    except (rocko_packs_core.PackError, OSError, ValueError):
        pass
    try:
        local = runner.local_path(app, "data", "runtime", "hallo3", "repo")
        if local.is_dir():
            return local
    except Fail:
        pass
    return None


def _find_entrypoint(root: Path) -> Path | None:
    for rel in (("scripts", "inference.py"), ("inference.py",)):
        cand = root.joinpath(*rel)
        if cand.is_file() and not cand.is_symlink() and cand.resolve().is_relative_to(root.resolve()):
            return cand
    return None


def _has_weights(root: Path) -> bool:
    for sub in ("pretrained_models", "weights", "checkpoints", "."):
        folder = root / sub
        if not folder.is_dir() or folder.is_symlink():
            continue
        for pat in ("*.safetensors", "*.pth", "*.bin"):
            for p in folder.rglob(pat):
                if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(root.resolve()) and p.stat().st_size > 0:
                    return True
    return False


def _probe_cli_flags(entry: Path | None) -> list[str]:
    if entry is None or not entry.is_file() or entry.is_symlink():
        return []
    import re as _re
    try:
        text = entry.read_text(encoding="utf-8", errors="replace")[:262_144]
    except OSError:
        return []
    return sorted(set(_re.findall(r"""add_argument\(\s*['"](--[A-Za-z0-9_-]+)['"]""", text)))


def _hallo3_python(app: Path, root: Path) -> Path:
    for cand_venv in (root / "venv", app / "data" / "runtime" / "hallo3" / "venv"):
        py = runner._venv_python_in(cand_venv)
        if py is not None:
            return py
    return runner.runtime_python(app, backend=None) or Path(sys.executable)


def status(app: Path) -> dict:
    """Probe Hallo3 pack/runtime availability without auto-downloading."""
    root = _find_hallo3_root(app)
    missing: list[str] = []
    entry: Path | None = None
    flags: list[str] = []
    if root is None:
        missing.append("pack hallo3 (or data/runtime/hallo3/repo)")
    else:
        entry = _find_entrypoint(root)
        if entry is None:
            missing.append("hallo3 scripts/inference.py (or inference.py)")
        else:
            flags = _probe_cli_flags(entry)
        if not _has_weights(root):
            missing.append("hallo3 pretrained checkpoints")
    cli_verified = "--config" in flags and "--output_dir" in flags
    return {
        "engine": ENGINE,
        "pack_id": PACK_ID,
        "ready": not missing,
        "missing": missing,
        "cli_verified": cli_verified,
        "detected_flags": flags,
        "output_use": OUTPUT_USE,
        "license_note": "Review upstream Hallo3 model license terms before commercial use.",
        "tier": "24",
        "gpu_vram_mb": DEFAULT_VRAM_MB,
    }


def build_cmd(
    py: Path | str,
    entry: Path,
    cfg: Path,
    out_dir: Path,
) -> list[str]:
    return [
        str(py),
        str(entry),
        "--config",
        str(cfg),
        "--output_dir",
        str(out_dir),
    ]


def render_turn(
    app: Path,
    portrait_path: Path,
    audio_path: Path,
    *,
    fps: int = 25,
    rid: str,
    gpu_device: str | None = None,
    gpu_uuid: str | None = None,
    progress=None,
    timeout: int = 2400,
) -> Path:
    """Execute Hallo3 on one turn with strict leased GPU UUID preservation."""
    cb = progress if callable(progress) else (lambda _p, _m: None)
    st = status(app)
    if not st["ready"]:
        raise Fail("runtime.missing", "Hallo3 pack or weights missing: " + "; ".join(st["missing"]))
    root = _find_hallo3_root(app)
    assert root is not None
    entry = _find_entrypoint(root)
    assert entry is not None

    out = runner.local_path(app, "data", "work", rid, "hallo3")
    out.mkdir(parents=True, exist_ok=True)
    cfg = runner.local_path(out.parent, "hallo3_cfg.json")
    cfg.write_text(
        json.dumps(
            {
                "source_image": str(portrait_path),
                "driving_audio": str(audio_path),
                "fps": int(fps),
                "output_dir": str(out),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    py = _hallo3_python(app, root)
    cmd = build_cmd(py, entry, cfg, out)
    runner.run_engine(
        app,
        cmd,
        root,
        rid + "-hallo3",
        gpu_device,
        cb,
        "Hallo3",
        timeout,
        gpu_uuid=gpu_uuid,
    )
    vids = sorted(
        (
            p
            for p in out.rglob("*.mp4")
            if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(out.resolve()) and p.stat().st_size
        ),
        key=lambda p: p.stat().st_mtime,
    )
    if not vids:
        raise Fail("talk.render_failed", f"Hallo3 produced no MP4; see data/logs/{rid}-hallo3.log")
    return vids[-1]
