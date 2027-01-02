"""LivePortrait engine adapter (MIT code + InsightFace non-commercial weights)."""
from __future__ import annotations

from pathlib import Path

import portrait
import rocko_packs_core
from store import Fail

ENGINE = "liveportrait"
PACK_ID = "liveportrait"
OUTPUT_USE = "noncommercial"
DEFAULT_VRAM_MB = 6144


def _catalog_file(app: Path) -> Path:
    local = app / "rocko-packs.json"
    if local.is_file() and not local.is_symlink():
        return local
    return Path(__file__).resolve().parents[2] / "rocko-packs.json"


def status(app: Path) -> dict:
    """Return LivePortrait availability, pack status, and honest non-commercial weight notice."""
    base = portrait.status(app)
    pack_installed = False
    try:
        pack_installed = bool(rocko_packs_core.pack_status(app, PACK_ID, catalog_path=_catalog_file(app)).get("installed"))
    except (rocko_packs_core.PackError, OSError, ValueError):
        pack_installed = False
    return {
        "engine": ENGINE,
        "pack_id": PACK_ID,
        "ready": bool(base["ready"]),
        "pack_installed": pack_installed,
        "missing": list(base.get("missing") or []),
        "cli_verified": bool(base["ready"]),
        "output_use": OUTPUT_USE,
        "license_note": "MIT code; InsightFace pretrained weights are non-commercial.",
        "tier": "8",
        "gpu_vram_mb": DEFAULT_VRAM_MB,
    }


def render_turn(
    app: Path,
    portrait_path: Path,
    driving_path: Path,
    *,
    motion: dict | None = None,
    rid: str,
    gpu_device: str | None = None,
    gpu_uuid: str | None = None,
    progress=None,
    timeout: int = 1800,
) -> Path:
    """Run LivePortrait expression transfer on one turn preserving leased GPU UUID."""
    cb = progress if callable(progress) else (lambda _p, _m: None)
    _, normalized_motion = portrait.recipe({"motion": motion or {}})
    _, missing = portrait.runtime(app)
    if missing:
        raise Fail("runtime.missing", "LivePortrait runtime or weights missing: " + "; ".join(missing))
    return portrait.render(
        app,
        portrait_path,
        driving_path,
        normalized_motion,
        rid,
        gpu_device,
        cb,
        timeout=timeout,
        gpu_uuid=gpu_uuid,
    )
