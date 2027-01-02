"""Unified Optional Pack Catalog, Dynamic GPU/VRAM Tiering & Installer.

Pure Python 3.11+ stdlib only. Extends ``rocko-daw/rocko-packs.json`` and
``rocko-daw/src/instrument_packs.py`` for Wave 1+ apps with:
- Unified catalog schema (``license_code``, ``license_weights``, ``output_use``,
  ``territory_excluded``, ``tiers``, ``size_mb``, ``source``, ``provides``,
  ``runtime``, ``verify_files``)
- Storage priority: ``$AR_MODEL_ROOT/rocko-packs/<pack_id>`` ->
  ``/var/lib/agent-rocko/models/rocko-packs/<pack_id>`` (when present & off C:) ->
  ``<app_dir>/data/packs/<pack_id>``; strictly refuses ``C:`` and ``/mnt/c``
- Dynamic GPU discovery via ``nvidia-smi`` sorted desc by VRAM with CPU fallback
  and free-VRAM tiering (``cpu|8|12|16|24|48+``) — never hardcoded dual-GPU
- License gating (``accept_license=True`` + ``allow_non_commercial`` gate),
  3x disk budget enforcement, HTTPS-only + SHA-256 verification, atomic swap,
  ``.installed.json`` receipt verification on install/status/remove, and
  ``POSIX_FADV_DONTNEED`` eviction on large files (>= 4 MiB)
"""
from __future__ import annotations

import copy
import csv
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

try:
    from . import rocko_media
except ImportError:
    import rocko_media

__all__ = [
    "PackError",
    "RECEIPT_FILENAME",
    "TIER_MIN_VRAM_MB",
    "VRAM_TIERS",
    "checked_path",
    "discover_gpus",
    "license_badge",
    "load_catalog",
    "pack_install",
    "pack_list",
    "pack_remove",
    "pack_status",
    "pack_storage_root",
    "select_tier_for_pack",
    "vram_to_tier",
]

RECEIPT_FILENAME = ".installed.json"
_RECEIPT_MANAGERS = frozenset({"rocko-packs", "rocko-daw"})
_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_COMMIT40_RE = re.compile(r"^[0-9a-f]{40}\Z")
_GPU_UUID_RE = re.compile(r"^[A-Za-z0-9_-]+\Z")

VRAM_TIERS: tuple[str, ...] = ("cpu", "8", "12", "16", "24", "48+")
TIER_RANK: dict[str, int] = {t: i for i, t in enumerate(VRAM_TIERS)}
# Free VRAM (MiB) required at plan time to safely schedule a given tier.
TIER_MIN_VRAM_MB: dict[str, int] = {
    "cpu": 0,
    "8": 6144,
    "12": 10240,
    "16": 14336,
    "24": 20480,
    "48+": 45056,
}
# Requested GPU lease size (MiB) for job cards per tier.
# INVARIANT: TIER_LEASE_VRAM_MB[t] <= TIER_MIN_VRAM_MB[t] for every tier so a
# recommended job card NEVER asks the host for more VRAM than the selected GPU has free.
TIER_LEASE_VRAM_MB: dict[str, int] = {
    "cpu": 0,
    "8": 6144,
    "12": 10240,
    "16": 14336,
    "24": 20480,
    "48+": 45056,
}

_SYSTEM_MODELS_ROOT = Path("/var/lib/agent-rocko/models")


class PackError(RuntimeError):
    """Structured error raised by pack catalog, safety, and install operations."""

    def __init__(self, code: str, message: str, **extra: object) -> None:
        super().__init__(message)
        self.code = str(code)
        self.extra = dict(extra)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Path Safety & Storage Root
# ---------------------------------------------------------------------------


def checked_path(path: Path | str, *, label: str = "pack_path") -> Path:
    """Strictly validate pack path off C: and /mnt/c with no .., UNC, links, junctions, or reserved names."""
    try:
        return rocko_media.validate_safe_path(
            path, must_exist=False, check_hardlink=False, label=label
        )
    except rocko_media.MediaBusError as exc:
        code_map = {
            "media.c_drive_forbidden": "pack.c_drive_forbidden",
            "media.symlink_forbidden": "pack.symlink_forbidden",
            "media.junction_forbidden": "pack.symlink_forbidden",
        }
        raise PackError(code_map.get(exc.code, "pack.unsafe_path"), str(exc)) from exc


def pack_storage_root(
    app_dir: Path | str,
    *,
    pack_id: str | None = None,
    storage_root: Path | str | None = None,
) -> Path:
    """Resolve shared pack storage root, strictly refusing C: and /mnt/c.

    Order:
    1. Explicit ``storage_root`` override (if supplied)
    2. ``$AR_MODEL_ROOT/rocko-packs`` (refuses C: / /mnt/c if set!)
    3. ``/var/lib/agent-rocko/models/rocko-packs`` (when system model dir exists & off C:)
    4. ``<app_dir>/data/packs`` (refuses C: / /mnt/c)
    """
    # Always validate app_dir hygiene first so hostile C: / /mnt/c / traversal app_dir is refused.
    app_checked = checked_path(app_dir, label="app_dir")
    if storage_root is not None:
        base = checked_path(storage_root, label="storage_root")
    else:
        configured = os.environ.get("AR_MODEL_ROOT", "").strip()
        if configured:
            if rocko_media.is_c_drive_path(configured):
                raise PackError(
                    "pack.c_drive_forbidden",
                    "AR_MODEL_ROOT must not point to C: or /mnt/c",
                )
            base = checked_path(Path(configured) / "rocko-packs", label="AR_MODEL_ROOT")
        elif (
            os.name != "nt"
            and _SYSTEM_MODELS_ROOT.is_dir()
            and not rocko_media.is_c_drive_path(_SYSTEM_MODELS_ROOT)
        ):
            base = checked_path(_SYSTEM_MODELS_ROOT / "rocko-packs", label="system_models")
        else:
            base = checked_path(app_checked / "data" / "packs", label="pack_root")

    if pack_id is not None:
        try:
            clean_id = rocko_media.validate_safe_id(pack_id, "pack_id")
        except rocko_media.MediaBusError as exc:
            raise PackError("pack.invalid_id", str(exc)) from exc
        return checked_path(base / clean_id, label="pack_dir")
    return base


# ---------------------------------------------------------------------------
# Dynamic GPU Discovery & VRAM Tiering (Never Hardcoded Dual-GPU)
# ---------------------------------------------------------------------------


def vram_to_tier(free_vram_mb: int | float) -> str:
    """Map free GPU VRAM in MiB to dynamic tier ``cpu|8|12|16|24|48+``."""
    v = float(free_vram_mb) if math.isfinite(float(free_vram_mb)) else 0.0
    for tier in reversed(VRAM_TIERS):
        if tier == "cpu":
            continue
        if v >= TIER_MIN_VRAM_MB[tier]:
            return tier
    return "cpu"


def discover_gpus(*, timeout_s: float = 5.0) -> list[dict]:
    """Discover NVIDIA GPUs via nvidia-smi sorted descending by VRAM; empty list on CPU-only hosts."""
    if not shutil.which("nvidia-smi"):
        return []
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,uuid,name,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=max(1.0, float(timeout_s)),
            check=False,
            shell=False,
        )
        if proc.returncode != 0:
            return []
        cards: list[dict] = []
        for row in csv.reader(proc.stdout.splitlines(), skipinitialspace=True):
            if len(row) != 5:
                continue
            idx_s, gpu_uuid, name, total_s, free_s = (field.strip() for field in row)
            if not (
                idx_s.isdecimal()
                and total_s.isdecimal()
                and free_s.isdecimal()
                and _GPU_UUID_RE.fullmatch(gpu_uuid)
            ):
                continue
            total_mb = int(total_s)
            free_mb = int(free_s)
            cards.append(
                {
                    "index": int(idx_s),
                    "uuid": gpu_uuid,
                    "name": rocko_media.sanitize_text(name, 128),
                    "vram_total_mb": total_mb,
                    "vram_free_mb": free_mb,
                    "tier": vram_to_tier(free_mb),
                }
            )
        cards.sort(key=lambda c: (-c["vram_total_mb"], -c["vram_free_mb"], c["uuid"]))
        return cards
    except (OSError, subprocess.SubprocessError, ValueError, csv.Error):
        return []


def _normalize_tiers(raw_tiers: object, vram_gb: float = 0.0) -> list[str]:
    if isinstance(raw_tiers, dict):
        items = list(raw_tiers.keys())
    elif isinstance(raw_tiers, (list, tuple)):
        items = list(raw_tiers)
    elif isinstance(raw_tiers, str) and raw_tiers.strip():
        items = [raw_tiers.strip()]
    else:
        if vram_gb <= 0:
            return ["cpu"]
        inferred = vram_to_tier(int(vram_gb * 1024))
        return [inferred]

    out: list[str] = []
    for item in items:
        tok = str(item).strip().lower()
        if tok in ("not_local", "cloud", "catalog_only"):
            out.append("not_local")
        elif tok in TIER_RANK:
            if tok not in out:
                out.append(tok)
        elif tok.isdigit():
            t = vram_to_tier(int(tok) * 1024)
            if t not in out:
                out.append(t)
    return out or ["cpu"]


def select_tier_for_pack(spec: dict, gpus: list[dict] | None = None) -> dict:
    """Select the best runtime tier and build a job_card_hint from live free VRAM."""
    tiers = _normalize_tiers(spec.get("tiers"), float(spec.get("vram_gb") or 0.0))
    install_enabled = spec.get("install_enabled", True) is not False
    source = spec.get("source") if isinstance(spec.get("source"), dict) else {}
    if source.get("type") == "catalog_only" or source.get("install_enabled") is False:
        install_enabled = False

    if not install_enabled or tiers == ["not_local"]:
        return {
            "recommended_tier": "not_local",
            "runnable": False,
            "gpu_vram_mb": 0,
            "gpu_uuid": None,
            "parallel_capacity": 0,
            "reason": "Catalog-only pack; cannot run locally on this machine",
            "job_card_hint": None,
        }

    cards = discover_gpus() if gpus is None else list(gpus)
    # Sort dynamically by free VRAM descending for plan-time selection
    cards_by_free = sorted(
        cards,
        key=lambda c: (-int(c.get("vram_free_mb", 0)), -int(c.get("vram_total_mb", 0)), str(c.get("uuid", ""))),
    )

    valid_tiers = [t for t in tiers if t in TIER_RANK]
    if not valid_tiers:
        valid_tiers = ["cpu"]
    sorted_pack_tiers = sorted(valid_tiers, key=lambda t: TIER_RANK[t])
    min_gpu_tiers = [t for t in sorted_pack_tiers if t != "cpu"]

    best_tier: str | None = None
    chosen_gpu: dict | None = None
    parallel_capacity = 0

    if cards_by_free and min_gpu_tiers:
        top_free = int(cards_by_free[0].get("vram_free_mb", 0))
        top_tier = vram_to_tier(top_free)
        top_rank = TIER_RANK[top_tier]
        # Choose highest supported GPU tier that fits within top_free
        fitting = [t for t in min_gpu_tiers if TIER_RANK[t] <= top_rank]
        if fitting:
            best_tier = fitting[-1]
            chosen_gpu = cards_by_free[0]
            min_req_mb = TIER_MIN_VRAM_MB[min_gpu_tiers[0]]
            parallel_capacity = sum(1 for c in cards_by_free if int(c.get("vram_free_mb", 0)) >= min_req_mb)

    if best_tier is None:
        if "cpu" in sorted_pack_tiers:
            best_tier = "cpu"
            parallel_capacity = 1
            reason = "Selected CPU tier" if not cards_by_free else "No GPU with enough free VRAM; falling back to CPU"
        else:
            needed_tier = min_gpu_tiers[0]
            needed_mb = TIER_MIN_VRAM_MB[needed_tier]
            return {
                "recommended_tier": needed_tier,
                "runnable": False,
                "gpu_vram_mb": TIER_LEASE_VRAM_MB[needed_tier],
                "gpu_uuid": None,
                "parallel_capacity": 0,
                "reason": (
                    f"Requires >= {needed_mb} MiB free VRAM (tier {needed_tier}); "
                    f"detected {len(cards_by_free)} GPU(s)"
                ),
                "job_card_hint": {
                    "tool": "pack_manage",
                    "arguments": {"action": "status", "pack_id": spec["pack_id"]},
                    "gpu_vram_mb": TIER_LEASE_VRAM_MB[needed_tier],
                    "timeout_seconds": 600,
                },
            }
    else:
        reason = (
            f"Selected tier {best_tier} on {chosen_gpu.get('name', 'GPU')} "
            f"({chosen_gpu.get('vram_free_mb', 0)} MiB free)"
            if chosen_gpu
            else f"Selected tier {best_tier}"
        )

    lease_mb = 0 if best_tier == "cpu" else TIER_LEASE_VRAM_MB[best_tier]
    timeout_s = 300 if best_tier == "cpu" else 900
    return {
        "recommended_tier": best_tier,
        "runnable": True,
        "gpu_vram_mb": lease_mb,
        "gpu_uuid": chosen_gpu.get("uuid") if chosen_gpu else None,
        "parallel_capacity": parallel_capacity,
        "reason": reason,
        "job_card_hint": {
            "tool": spec.get("default_tool") or "pack_run",
            "arguments": {"pack_id": spec["pack_id"], "tier": best_tier},
            "gpu_vram_mb": lease_mb,
            "timeout_seconds": timeout_s,
        },
    }


# ---------------------------------------------------------------------------
# Catalog Loading & License Badges
# ---------------------------------------------------------------------------


def _derive_output_use(raw: dict) -> str:
    candidates: list[str] = []
    if raw.get("output_use") is not None:
        candidates.append(rocko_media.normalize_output_use(raw["output_use"]))
    if raw.get("commercial_safe") is False:
        candidates.append("noncommercial")
    for key in ("license", "license_code", "license_weights"):
        val = raw.get(key)
        if val is not None and str(val).strip():
            inferred = rocko_media.infer_source_output_use(str(val))
            if inferred is not None:
                candidates.append(inferred)
    if not candidates:
        return "unknown"
    return rocko_media.strictest_output_use(candidates)


def license_badge(spec: dict) -> str:
    """Build a human-readable license & territory badge for UI and pack_list."""
    use = rocko_media.normalize_output_use(spec.get("output_use"))
    code_lic = str(spec.get("license_code") or spec.get("license") or "UNVERIFIED").strip()
    weights_lic = str(spec.get("license_weights") or "").strip()
    lic_desc = f"{code_lic} / weights: {weights_lic}" if weights_lic and weights_lic != code_lic else code_lic

    prefix_map = {
        "commercial": "Commercial",
        "noncommercial": "Non-Commercial",
        "research": "Research Only",
        "unknown": "License Review Required",
    }
    badge = f"{prefix_map[use]} ({lic_desc})"
    if str(spec.get("license_review") or "").lower() == "pending" and use != "unknown":
        badge += " [review pending]"
    excluded = spec.get("territory_excluded") or []
    if excluded:
        badge += f" [excluded: {', '.join(str(x) for x in excluded)}]"
    return badge


def _normalize_pack_entry(raw: dict, *, host_app_id: str) -> dict:
    if not isinstance(raw, dict) or not raw.get("pack_id"):
        raise PackError("pack.bad_catalog", "Pack entry missing pack_id")
    pid = rocko_media.validate_safe_id(raw["pack_id"], "pack_id")
    entry = copy.deepcopy(raw)
    entry["pack_id"] = pid
    entry.setdefault("app_id", f"{host_app_id}-{pid}")
    entry.setdefault("protocol_version", 1)
    entry.setdefault("group", entry.get("category") or "general")
    entry.setdefault("name", pid)
    entry.setdefault("summary", "")
    entry.setdefault("license", entry.get("license_code") or "UNVERIFIED")
    entry.setdefault("license_code", entry.get("license") or "UNVERIFIED")
    entry.setdefault("license_weights", entry.get("license_code") or "UNVERIFIED")
    entry.setdefault("license_review", "pending")
    entry["output_use"] = _derive_output_use(entry)
    entry["commercial_safe"] = entry["output_use"] == "commercial"
    entry["territory_excluded"] = list(entry.get("territory_excluded") or [])
    entry["tiers"] = _normalize_tiers(entry.get("tiers"), float(entry.get("vram_gb") or 0.0))
    entry["size_mb"] = max(0, int(math.ceil(float(entry.get("size_mb") or 0))))
    entry["provides"] = list(entry.get("provides") or entry.get("capabilities") or [])
    entry.setdefault("capabilities", list(entry["provides"]))
    entry["runtime"] = copy.deepcopy(entry.get("runtime")) if isinstance(entry.get("runtime"), dict) else {
        "mode": "shared_env",
        "python_minor": entry.get("python_minor", 11),
    }
    entry["source"] = copy.deepcopy(entry.get("source")) if isinstance(entry.get("source"), dict) else {}
    entry["verify_files"] = list(entry.get("verify_files") or [])
    if "install_enabled" not in entry:
        entry["install_enabled"] = (
            entry["source"].get("type") != "catalog_only"
            and entry["source"].get("install_enabled", True) is not False
            and entry["tiers"] != ["not_local"]
        )
    return entry


def load_catalog(app_dir_or_manifest: Path | str) -> dict:
    """Load and normalize ``rocko-packs.json`` offline without creating any directories."""
    p = checked_path(app_dir_or_manifest, label="catalog")
    manifest_file = p if p.is_file() else p / "rocko-packs.json"
    if not manifest_file.is_file():
        raise PackError("pack.catalog_missing", f"No rocko-packs.json found at {manifest_file}")
    rocko_media.check_no_links_or_hardlinks(manifest_file, allow_missing=False, check_hardlink=True, label="catalog")
    try:
        raw = json.loads(manifest_file.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise PackError("pack.bad_catalog", f"Failed to parse rocko-packs.json: {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("packs"), list):
        raise PackError("pack.bad_catalog", "rocko-packs.json must be an object with a 'packs' list")
    host_app_id = str(raw.get("host_app_id") or "rocko-app")
    packs: dict[str, dict] = {}
    for item in raw["packs"]:
        norm = _normalize_pack_entry(item, host_app_id=host_app_id)
        packs[norm["pack_id"]] = norm
    return {
        "schema_version": int(raw.get("schema_version") or 1),
        "suite_id": str(raw.get("suite_id") or f"{host_app_id}-suite"),
        "host_app_id": host_app_id,
        "packs": packs,
    }


# ---------------------------------------------------------------------------
# File Walking, Receipts & Verification (Ported from rocko-daw/instrument_packs.py)
# ---------------------------------------------------------------------------


def _sha256_and_evict(path: Path) -> str:
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        rocko_media.evict_page_cache(stream.fileno())
    return digest


def _is_py_bytecode_rel(rel: str) -> bool:
    parts = rel.split("/")
    return len(parts) >= 2 and parts[0] in ("pylib", "venv") and ("__pycache__" in parts or rel.endswith(".pyc"))


def _walk_pack_files(root: Path):
    """Walk pack directory with strict symlink, junction, hardlink, and special-file rejection."""
    is_nt = os.name == "nt"
    jtag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)

    def _walk(folder: str, prefix: str):
        with os.scandir(folder) as it:
            for entry in it:
                name = entry.name
                if entry.is_symlink():
                    raise PackError("pack.symlink_forbidden", f"Symlink entry forbidden: {name}")
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode) or (is_nt and getattr(info, "st_reparse_tag", 0) == jtag):
                    raise PackError("pack.symlink_forbidden", f"Linked/junction entry forbidden: {name}")
                rel = f"{prefix}{name}" if prefix else name
                if stat.S_ISDIR(info.st_mode):
                    yield from _walk(entry.path, rel + "/")
                elif stat.S_ISREG(info.st_mode):
                    if info.st_nlink > 1:
                        raise PackError("pack.hardlink_forbidden", f"Hardlinked file forbidden: {rel}")
                    if rel != RECEIPT_FILENAME:
                        yield rel, Path(entry.path), info
                else:
                    raise PackError("pack.unsafe_path", f"Unexpected special entry in pack: {rel}")

    yield from _walk(str(root), "")


def _matches_verify_files(files_map: dict[str, dict], spec: dict) -> bool:
    reqs = spec.get("verify_files") or []
    if not reqs:
        return bool(files_map)
    return all(
        any(
            fnmatch.fnmatchcase(rel.lower(), pat.strip().lower())
            for pat in str(requirement).split("|")
            for rel, meta in files_map.items()
            if int(meta.get("size", 0)) > 0
        )
        for requirement in reqs
    )


def _read_receipt(pack_dir: Path, spec: dict) -> dict | None:
    rpath = checked_path(pack_dir / RECEIPT_FILENAME, label="receipt")
    if not rpath.is_file():
        return None
    rocko_media.check_no_links_or_hardlinks(rpath, allow_missing=False, check_hardlink=True, label="receipt")
    try:
        data = json.loads(rpath.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if (
        isinstance(data, dict)
        and data.get("pack_id") == spec["pack_id"]
        and data.get("manager") in _RECEIPT_MANAGERS
        and isinstance(data.get("files"), dict)
        and bool(data["files"])
    ):
        return data
    return None


def _verify_installed(pack_dir: Path, spec: dict, *, full_hash: bool = False) -> tuple[bool, dict | None, list[str]]:
    issues: list[str] = []
    if not pack_dir.is_dir():
        return False, None, ["not_installed"]
    checked_path(pack_dir, label="pack_dir")
    receipt = _read_receipt(pack_dir, spec)
    if not receipt:
        return False, None, ["missing_or_invalid_receipt"]

    files = receipt["files"]
    found: set[str] = set()
    try:
        for rel, fpath, info in _walk_pack_files(pack_dir):
            saved = files.get(rel)
            if saved is None:
                if _is_py_bytecode_rel(rel):
                    continue
                issues.append(f"unmanaged_file:{rel}")
                continue
            if not isinstance(saved, dict) or not _HEX64_RE.fullmatch(str(saved.get("sha256") or "")):
                issues.append(f"corrupt_receipt_entry:{rel}")
                continue
            if info.st_size != saved.get("size"):
                issues.append(f"size_mismatch:{rel}")
                continue
            if full_hash or info.st_mtime_ns != saved.get("mtime_ns"):
                if _sha256_and_evict(fpath) != saved["sha256"]:
                    issues.append(f"sha256_mismatch:{rel}")
                    continue
            found.add(rel)
    except PackError as exc:
        return False, receipt, [f"{exc.code}:{exc}"]

    missing = [m for m in (files.keys() - found) if not _is_py_bytecode_rel(m)]
    for m in sorted(missing):
        issues.append(f"missing_file:{m}")
    if not _matches_verify_files(files, spec):
        issues.append("verify_files_unmet")

    return len(issues) == 0, receipt, issues


def _assert_owned_for_mutation(pack_dir: Path, spec: dict) -> dict:
    """Verify receipt AND full SHA-256 of every file before overwrite or deletion."""
    ok, receipt, issues = _verify_installed(pack_dir, spec, full_hash=True)
    if not receipt:
        raise PackError(
            "pack.unmanaged",
            f"No valid Rocko installation receipt in {pack_dir}. Leaving directory intact.",
        )
    if not ok:
        raise PackError(
            "pack.unmanaged",
            f"Pack verification failed ({', '.join(issues[:5])}). Leaving directory intact.",
        )
    return receipt


# ---------------------------------------------------------------------------
# Public Catalog Inspection (Offline Read-Only)
# ---------------------------------------------------------------------------


def pack_list(
    app_dir: Path | str,
    *,
    catalog_path: Path | str | None = None,
    group: str | None = None,
    commercial_only: bool = False,
    installed_only: bool = False,
    gpus: list[dict] | None = None,
    storage_root: Path | str | None = None,
) -> dict:
    """Offline, read-only listing of packs with license badge, tier recommendation, and job card hint."""
    cat = load_catalog(catalog_path if catalog_path is not None else app_dir)
    root = pack_storage_root(app_dir, storage_root=storage_root)
    detected_gpus = discover_gpus() if gpus is None else list(gpus)

    out_packs: list[dict] = []
    for pid, spec in cat["packs"].items():
        if group and spec.get("group") != group:
            continue
        if commercial_only and spec["output_use"] != "commercial":
            continue
        pdir = root / pid
        installed = False
        receipt: dict | None = None
        if pdir.is_dir():
            try:
                installed, receipt, _issues = _verify_installed(pdir, spec, full_hash=False)
            except (PackError, OSError, ValueError):
                installed = False
        if installed_only and not installed:
            continue
        tier_info = select_tier_for_pack(spec, detected_gpus)
        status = "installed" if installed else ("missing" if spec["install_enabled"] else "catalog_only")
        out_packs.append(
            {
                **copy.deepcopy(spec),
                "license_badge": license_badge(spec),
                "installed": installed,
                "status": status,
                "installed_revision": receipt.get("revision") if receipt else None,
                "recommended_tier": tier_info["recommended_tier"],
                "runnable": tier_info["runnable"],
                "parallel_capacity": tier_info["parallel_capacity"],
                "job_card_hint": tier_info["job_card_hint"],
            }
        )

    return {
        "ok": True,
        "suite_id": cat["suite_id"],
        "host_app_id": cat["host_app_id"],
        "gpu_count": len(detected_gpus),
        "gpus": detected_gpus,
        "packs": out_packs,
    }


def pack_status(
    app_dir: Path | str,
    pack_id: str,
    *,
    catalog_path: Path | str | None = None,
    verify_hashes: bool = False,
    gpus: list[dict] | None = None,
    storage_root: Path | str | None = None,
) -> dict:
    """Offline, read-only status & receipt verification for one pack."""
    cat = load_catalog(catalog_path if catalog_path is not None else app_dir)
    if pack_id not in cat["packs"]:
        raise PackError("pack.unknown", f"Unknown pack_id {pack_id!r}")
    spec = cat["packs"][pack_id]
    pdir = pack_storage_root(app_dir, pack_id=pack_id, storage_root=storage_root)
    detected_gpus = discover_gpus() if gpus is None else list(gpus)
    tier_info = select_tier_for_pack(spec, detected_gpus)

    installed, receipt, issues = _verify_installed(pdir, spec, full_hash=verify_hashes)
    files_map = (receipt or {}).get("files") or {}
    total_bytes = sum(int(m.get("size", 0)) for m in files_map.values() if isinstance(m, dict))
    return {
        "ok": True,
        "pack_id": pack_id,
        "name": spec["name"],
        "installed": installed,
        "status": "installed" if installed else ("missing" if spec["install_enabled"] else "catalog_only"),
        "output_use": spec["output_use"],
        "license_badge": license_badge(spec),
        "territory_excluded": spec["territory_excluded"],
        "recommended_tier": tier_info["recommended_tier"],
        "runnable": tier_info["runnable"],
        "job_card_hint": tier_info["job_card_hint"],
        "revision": (receipt or {}).get("revision"),
        "installed_at": (receipt or {}).get("installed_at"),
        "file_count": len(files_map),
        "total_bytes": total_bytes,
        "issues": issues if not installed else [],
    }


# ---------------------------------------------------------------------------
# Safe HTTPS Download, Archive Extraction, Atomic Swap & Install/Remove
# ---------------------------------------------------------------------------


def _validate_https_url(url: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise PackError("pack.bad_url", "Download URL is empty")
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise PackError("pack.bad_url", "Pack downloads require HTTPS without embedded credentials")
    return url.strip()


class _StrictHttpsRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_https_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _https_open(url: str, timeout_s: float, *, start_byte: int = 0):
    clean = _validate_https_url(url)
    headers = {"Range": f"bytes={start_byte}-"} if start_byte > 0 else {}
    req = urllib.request.Request(clean, headers=headers)
    return urllib.request.build_opener(_StrictHttpsRedirect()).open(req, timeout=timeout_s)


def _download_verified(
    url: str,
    dest: Path,
    *,
    max_bytes: int,
    timeout_s: float,
    sha256: str,
) -> str:
    if not _HEX64_RE.fullmatch(str(sha256 or "")):
        raise PackError("pack.checksum", "HTTPS download requires a valid 64-hex SHA-256 pin")
    last_exc: Exception | None = None
    for attempt in range(4):
        pos = dest.stat().st_size if dest.is_file() else 0
        if pos > max_bytes:
            raise PackError("pack.too_large", "Download exceeds 3x pack budget")
        try:
            with _https_open(url, timeout_s, start_byte=pos) as stream:
                status = getattr(stream, "status", 200)
                if pos > 0 and status != 206:
                    pos = 0
                mode = "ab" if (pos > 0 and status == 206) else ("wb" if dest.exists() else "xb")
                with dest.open(mode) as out:
                    while chunk := stream.read(1024 * 1024):
                        if out.tell() + len(chunk) > max_bytes:
                            raise PackError("pack.too_large", "Download exceeds 3x pack budget")
                        out.write(chunk)
                    out.flush()
                    rocko_media.fsync_and_evict(out.fileno())
            last_exc = None
            break
        except PackError:
            raise
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and dest.is_file() and dest.stat().st_size > 0:
                last_exc = None
                break
            last_exc = exc
            if attempt >= 3 or (400 <= exc.code < 500 and exc.code != 429):
                raise PackError("pack.download_failed", f"HTTP {exc.code} downloading pack asset") from exc
        except OSError as exc:
            last_exc = exc
            if attempt >= 3:
                raise PackError("pack.download_failed", f"Download failed: {exc}") from exc
    if last_exc is not None:
        raise PackError("pack.download_failed", str(last_exc))

    actual = _sha256_and_evict(dest)
    if actual != sha256:
        raise PackError("pack.checksum", f"SHA-256 verification failed (expected {sha256}, got {actual})")
    return actual


def _safe_archive_rel(name: str) -> Path:
    clean = str(name or "").removesuffix("/")
    if not clean or "\\" in clean or ":" in clean or "\x00" in clean or clean.startswith("/"):
        raise PackError("pack.unsafe_path", f"Unsafe archive entry {name!r}")
    parts = clean.split("/")
    for part in parts:
        if part in ("", ".", "..") or part.endswith((" ", ".")) or rocko_media.is_reserved_windows_name(part):
            raise PackError("pack.unsafe_path", f"Unsafe archive path segment {part!r}")
    return Path(*parts)


def _extract_zip(archive: Path, dest: Path, budget: int) -> int:
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            sub = _safe_archive_rel(info.filename)
            if "__MACOSX" in sub.parts or sub.name.startswith("._"):
                continue
            mode = info.external_attr >> 16
            if stat.S_IFMT(mode) not in (0, stat.S_IFREG):
                raise PackError("pack.symlink_forbidden", f"Links/special files forbidden in zip: {info.filename}")
            budget -= info.file_size
            if budget < 0:
                raise PackError("pack.too_large", "Expanded zip archive exceeds 3x pack budget")
            out_path = dest / sub
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as inp, out_path.open("xb") as out:
                written = 0
                while chunk := inp.read(1024 * 1024):
                    written += len(chunk)
                    if written > info.file_size + 1024:
                        raise PackError("pack.too_large", "Zip entry expanded beyond declared size")
                    out.write(chunk)
                out.flush()
                rocko_media.fsync_and_evict(out.fileno())
            if mode & 0o111 and os.name != "nt":
                out_path.chmod(0o755)
    return budget


def _extract_tar(archive: Path, dest: Path, budget: int) -> int:
    with tarfile.open(archive, "r:*") as tf:
        for member in tf:
            if member.isdir():
                continue
            if member.issym() or member.islnk() or not member.isfile():
                raise PackError("pack.symlink_forbidden", f"Links/special files forbidden in tar: {member.name}")
            sub = _safe_archive_rel(member.name.lstrip("./"))
            budget -= member.size
            if budget < 0:
                raise PackError("pack.too_large", "Expanded tar archive exceeds 3x pack budget")
            out_path = dest / sub
            out_path.parent.mkdir(parents=True, exist_ok=True)
            stream = tf.extractfile(member)
            if stream is None:
                continue
            with stream, out_path.open("xb") as out:
                shutil.copyfileobj(stream, out, 1024 * 1024)
                out.flush()
                rocko_media.fsync_and_evict(out.fileno())
            if member.mode & 0o111 and os.name != "nt":
                out_path.chmod(0o755)
    return budget


def _extract_archive(archive: Path, dest: Path, budget: int) -> int:
    low = archive.name.lower()
    if low.endswith(".zip"):
        return _extract_zip(archive, dest, budget)
    if low.endswith((".tar", ".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2")):
        return _extract_tar(archive, dest, budget)
    raise PackError("pack.unsupported_archive", f"Unsupported archive format: {archive.name}")


def _swap_dir_with_backup(target: Path, staged: Path) -> None:
    """Atomically replace ``target`` with ``staged`` while preserving backup for rollback."""
    backup = target.parent / f".backup-{target.name}-{uuid.uuid4().hex[:10]}"
    moved_old = False
    try:
        if target.exists():
            os.replace(target, backup)
            moved_old = True
        os.replace(staged, target)
    except Exception:
        if moved_old and backup.exists() and not target.exists():
            try:
                os.replace(backup, target)
            except OSError:
                pass
        raise
    else:
        if moved_old and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)


def _populate_from_pin(pin: dict, source_json_path: Path | None, dest: Path, work: Path, budget: int, timeout_s: float) -> str:
    digest = pin.get("sha256")
    if not isinstance(digest, str) or not _HEX64_RE.fullmatch(digest):
        raise PackError("pack.checksum", "Pack source pin requires a 64-hex sha256")
    revision = str(pin.get("revision") or digest[:12])
    if pin.get("url"):
        url = _validate_https_url(str(pin["url"]))
        ext = ".zip"
        for suffix in (".tar.gz", ".tar.xz", ".tgz", ".txz", ".tar.bz2", ".zip"):
            if urllib.parse.urlsplit(url).path.lower().endswith(suffix):
                ext = suffix
                break
        arc = work / f"release{ext}"
        _download_verified(url, arc, max_bytes=budget, timeout_s=timeout_s, sha256=digest)
        remaining = max(0, budget - arc.stat().st_size)
        _extract_archive(arc, dest, remaining)
        arc.unlink(missing_ok=True)
        return revision
    # Local operator archive alongside _sources/<pack_id>.json or explicit archive_path
    arc_raw = pin.get("archive_path")
    if arc_raw is not None:
        arc = checked_path(arc_raw, label="archive_path")
    elif source_json_path is not None:
        arc = checked_path(source_json_path.with_suffix(".zip"), label="local_archive")
    else:
        raise PackError("pack.source_required", "Source pin must provide https url or local archive_path")
    rocko_media.check_no_links_or_hardlinks(arc, allow_missing=False, check_hardlink=True, label="archive")
    arc_size = arc.stat().st_size
    if arc_size > budget:
        raise PackError("pack.too_large", "Local archive exceeds 3x pack budget")
    if _sha256_and_evict(arc) != digest:
        raise PackError("pack.checksum", "Local archive SHA-256 verification failed")
    remaining = max(0, budget - arc_size)
    _extract_archive(arc, dest, remaining)
    return revision


def _populate_huggingface(spec: dict, dest: Path, budget: int, timeout_s: float) -> str:
    src = spec.get("source") or {}
    repo = str(src.get("repo") or "").strip()
    if not repo or "/" not in repo or ".." in repo:
        raise PackError("pack.bad_source", f"Invalid Hugging Face repo {repo!r}")
    api_url = f"https://huggingface.co/api/models/{repo}?blobs=true"
    with _https_open(api_url, timeout_s) as stream:
        meta = json.loads(stream.read(4 << 20).decode("utf-8"))
    commit = str(meta.get("sha") or "")
    if not _COMMIT40_RE.fullmatch(commit):
        raise PackError("pack.bad_source", "Invalid Hugging Face commit SHA")
    allowed_exts = (".safetensors", ".json", ".txt", ".model", ".yaml", ".md", ".onnx", ".bin", ".pt")
    for item in meta.get("siblings") or []:
        name = str(item.get("rfilename") or "")
        if not name.lower().endswith(allowed_exts):
            continue
        rel = _safe_archive_rel(name)
        out_path = dest / rel
        out_path.parent.mkdir(parents=True, exist_ok=True)
        lfs_sha = (item.get("lfs") or {}).get("sha256")
        if name.lower().endswith((".safetensors", ".onnx", ".bin", ".pt")) and not lfs_sha:
            raise PackError("pack.checksum", f"Publisher omitted SHA-256 for weight file {name}")
        url = f"https://huggingface.co/{repo}/resolve/{commit}/{urllib.parse.quote(name)}"
        if lfs_sha:
            _download_verified(url, out_path, max_bytes=budget, timeout_s=timeout_s, sha256=lfs_sha)
        else:
            with _https_open(url, timeout_s) as s, out_path.open("xb") as out:
                while chunk := s.read(1024 * 1024):
                    if out.tell() + len(chunk) > budget:
                        raise PackError("pack.too_large", "Hugging Face file exceeds 3x pack budget")
                    out.write(chunk)
                out.flush()
                rocko_media.fsync_and_evict(out.fileno())
        budget -= out_path.stat().st_size
        if budget < 0:
            raise PackError("pack.too_large", "Pack exceeded 3x disk budget")
    return commit


def pack_install(
    app_dir: Path | str,
    pack_id: str,
    *,
    accept_license: bool = False,
    allow_non_commercial: bool = False,
    catalog_path: Path | str | None = None,
    timeout_seconds: float = 300.0,
    storage_root: Path | str | None = None,
    source_override: dict | None = None,
) -> dict:
    """Install a verified optional pack with license gating, 3x disk budget, receipt, and atomic swap."""
    cat = load_catalog(catalog_path if catalog_path is not None else app_dir)
    if pack_id not in cat["packs"]:
        raise PackError("pack.unknown", f"Unknown pack_id {pack_id!r}")
    spec = cat["packs"][pack_id]

    if not spec["install_enabled"]:
        raise PackError("pack.install_disabled", f"Pack {pack_id!r} is catalog-only and cannot be installed locally")
    if accept_license is not True:
        raise PackError(
            "pack.license_required",
            f"Review license ({license_badge(spec)}) and set accept_license=True",
        )
    if spec["output_use"] != "commercial" and allow_non_commercial is not True:
        raise PackError(
            "pack.non_commercial_blocked",
            f"Pack {pack_id!r} has output_use={spec['output_use']!r}; set allow_non_commercial=True to install",
        )
    if not isinstance(timeout_seconds, (int, float)) or not math.isfinite(timeout_seconds) or not (0 < timeout_seconds <= 86400):
        raise PackError("pack.bad_timeout", "timeout_seconds must be in (0, 86400]")

    root = pack_storage_root(app_dir, storage_root=storage_root)
    target = pack_storage_root(app_dir, pack_id=pack_id, storage_root=storage_root)
    source_pin_path = checked_path(root / "_sources" / f"{pack_id}.json", label="source_pin")

    root.mkdir(parents=True, exist_ok=True)
    budget = max(1, int(spec["size_mb"])) * 3 * 1024 * 1024

    # Enforce 3x disk budget against actual free filesystem space.
    usage = shutil.disk_usage(root)
    if usage.free < budget:
        raise PackError(
            "pack.insufficient_disk",
            f"Need {budget} bytes (3x pack size) free on {root}, only {usage.free} bytes available",
        )

    if target.exists():
        _assert_owned_for_mutation(target, spec)

    try:
        with tempfile.TemporaryDirectory(dir=root, prefix=".stage-") as tmp:
            work = Path(tmp)
            dest = work / pack_id
            dest.mkdir()

            if isinstance(source_override, dict):
                revision = _populate_from_pin(source_override, None, dest, work, budget, float(timeout_seconds))
            elif source_pin_path.is_file():
                rocko_media.check_no_links_or_hardlinks(source_pin_path, allow_missing=False, check_hardlink=True, label="source_pin")
                pin = json.loads(source_pin_path.read_text("utf-8"))
                if not isinstance(pin, dict):
                    raise PackError("pack.bad_source", "Local source pin must be a JSON object")
                revision = _populate_from_pin(pin, source_pin_path, dest, work, budget, float(timeout_seconds))
            else:
                src = spec.get("source") or {}
                stype = str(src.get("type") or "").lower()
                if stype == "huggingface":
                    revision = _populate_huggingface(spec, dest, budget, float(timeout_seconds))
                elif src.get("url") and src.get("sha256"):
                    revision = _populate_from_pin(src, None, dest, work, budget, float(timeout_seconds))
                else:
                    raise PackError(
                        "pack.source_required",
                        f"No verified release source configured for {pack_id!r}. Supply {source_pin_path}",
                    )

            files_map: dict[str, dict] = {}
            total_bytes = 0
            for rel, fpath, info in _walk_pack_files(dest):
                digest = _sha256_and_evict(fpath)
                files_map[rel] = {
                    "size": info.st_size,
                    "mtime_ns": info.st_mtime_ns,
                    "sha256": digest,
                }
                total_bytes += info.st_size

            if not _matches_verify_files(files_map, spec):
                raise PackError("pack.incomplete", f"Installed pack {pack_id!r} failed verify_files check")

            receipt = {
                "manager": "rocko-packs",
                "pack_id": pack_id,
                "app_id": spec["app_id"],
                "license": spec["license"],
                "license_code": spec["license_code"],
                "license_weights": spec["license_weights"],
                "output_use": spec["output_use"],
                "revision": revision,
                "installed_at": _utc_now(),
                "files": files_map,
            }
            receipt_bytes = json.dumps(receipt, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
            with (dest / RECEIPT_FILENAME).open("xb") as out:
                out.write(receipt_bytes)
                out.flush()
                rocko_media.fsync_and_evict(out.fileno())

            if target.exists():
                _assert_owned_for_mutation(target, spec)
            _swap_dir_with_backup(target, dest)
    except PackError:
        raise
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        zipfile.BadZipFile,
        tarfile.TarError,
        subprocess.SubprocessError,
    ) as exc:
        raise PackError("pack.install_failed", str(exc)) from exc

    return {
        "ok": True,
        "pack_id": pack_id,
        "installed": True,
        "status": "installed",
        "files": len(files_map),
        "total_bytes": total_bytes,
        "output_use": spec["output_use"],
        "revision": revision,
    }


def pack_remove(
    app_dir: Path | str,
    pack_id: str,
    *,
    catalog_path: Path | str | None = None,
    storage_root: Path | str | None = None,
) -> dict:
    """Remove an installed pack ONLY after verifying .installed.json receipt and every file's SHA-256."""
    cat = load_catalog(catalog_path if catalog_path is not None else app_dir)
    if pack_id not in cat["packs"]:
        raise PackError("pack.unknown", f"Unknown pack_id {pack_id!r}")
    spec = cat["packs"][pack_id]
    target = pack_storage_root(app_dir, pack_id=pack_id, storage_root=storage_root)
    if not target.exists():
        return {"ok": True, "pack_id": pack_id, "installed": False, "removed": False, "status": "missing"}
    _assert_owned_for_mutation(target, spec)
    shutil.rmtree(target)
    return {"ok": True, "pack_id": pack_id, "installed": False, "removed": True, "status": "missing"}
