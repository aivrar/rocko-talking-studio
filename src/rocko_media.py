"""Shared Media Bus (rocko-media-manifest v1), path hygiene, and cross-platform helpers.

Pure Python 3.11+ standard library only. Designed to be vendored byte-identical
into every Agent Rocko app's ``src/`` directory.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import sqlite3
import stat
import time
import uuid

__all__ = [
    "BUS_REF_PREFIX",
    "BUS_SUBPATH",
    "DEFAULT_EVICT_MIN_BYTES",
    "DEFAULT_GC_MIN_AGE_SECONDS",
    "LICENSE_LEVELS",
    "LICENSE_RANK",
    "MAX_INLINE_MARKERS",
    "MAX_MANIFEST_BYTES",
    "MediaBusError",
    "SCHEMA_NAME",
    "SCHEMA_VERSION",
    "TMP_STALE_AGE_SECONDS",
    "blob_path",
    "bump_host_state_revision",
    "bus_root_for_workspace",
    "check_no_links_or_hardlinks",
    "evict_page_cache",
    "fsync_and_evict",
    "gc",
    "infer_source_output_use",
    "is_c_drive_path",
    "is_junction",
    "is_reserved_windows_name",
    "list_manifests",
    "make_bus_ref",
    "manifest_path",
    "normalize_output_use",
    "parse_bus_ref",
    "pid_is_alive",
    "publish",
    "register_ref",
    "resolve",
    "sanitize_text",
    "stage_and_store_blob",
    "strictest_output_use",
    "unregister_ref",
    "utf8_and_ascii_json_bytes",
    "validate_safe_ext",
    "validate_safe_id",
    "validate_safe_path",
]

SCHEMA_NAME = "rocko-media-manifest"
SCHEMA_VERSION = 1
BUS_SUBPATH = ("rocko-media", "v1")
BUS_REF_PREFIX = "rmm:"

MAX_MANIFEST_BYTES = 1024 * 1024  # 1 MiB hard cap
MAX_INLINE_MARKERS = 4096
DEFAULT_EVICT_MIN_BYTES = 4 * 1024 * 1024  # 4 MiB
DEFAULT_GC_MIN_AGE_SECONDS = 7 * 86400
TMP_STALE_AGE_SECONDS = 24 * 3600

# Ordered from least restrictive (0) to most restrictive (3).
LICENSE_LEVELS = ("commercial", "noncommercial", "research", "unknown")
LICENSE_RANK: dict[str, int] = {lvl: idx for idx, lvl in enumerate(LICENSE_LEVELS)}

_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
_SAFE_EXT_RE = re.compile(r"^[a-z0-9]{1,16}\Z")
_RESERVED_WIN_RE = re.compile(
    r"^(?:CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|(?:COM|LPT)[0-9\u00b9\u00b2\u00b3])\Z",
    re.IGNORECASE,
)
_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[@-Z\\-_]"
)
_CTRL_SINGLE_RE = re.compile(r"[\x00-\x1f\x7f]")
_CTRL_MULTI_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)

_HOST_APP_STATE_DDL = """
CREATE TABLE IF NOT EXISTS app_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    state_json TEXT NOT NULL DEFAULT '{}',
    state_revision INTEGER NOT NULL DEFAULT 1,
    updated_at_ns INTEGER NOT NULL DEFAULT 0,
    last_actor_kind TEXT NOT NULL DEFAULT 'system',
    last_actor_id TEXT NOT NULL DEFAULT 'host',
    last_actor_label TEXT NOT NULL DEFAULT 'Host',
    last_tool TEXT NOT NULL DEFAULT ''
)
"""


class MediaBusError(RuntimeError):
    """Structured error raised by shared media bus and hygiene helpers."""

    def __init__(self, code: str, message: str, **extra: object) -> None:
        super().__init__(message)
        self.code = str(code)
        self.extra = dict(extra)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Text, JSON size, Process, Page-Cache & Host DB Helpers
# ---------------------------------------------------------------------------


def sanitize_text(val: object, max_len: int = 4096, *, keep_newlines: bool = False) -> str:
    """Strip ANSI escape sequences and control characters, bounding length."""
    if val is None:
        return ""
    text = str(val)
    text = _ANSI_RE.sub("", text)
    pattern = _CTRL_MULTI_RE if keep_newlines else _CTRL_SINGLE_RE
    text = pattern.sub("", text)
    if max_len >= 0 and len(text) > max_len:
        text = text[:max_len]
    return text


def utf8_and_ascii_json_bytes(obj: object) -> int:
    """Return max serialized byte length across ASCII-escaped and UTF-8 JSON."""
    ascii_bytes = len(
        json.dumps(obj, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("utf-8")
    )
    utf8_bytes = len(
        json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    )
    return max(ascii_bytes, utf8_bytes)


def pid_is_alive(pid: object) -> bool:
    """Cross-platform check for whether a PID is alive without using os.kill(pid, 0) on Windows."""
    if type(pid) is not int or not (0 < pid <= 0x7FFFFFFF):
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        process_query_limited_info = 0x1000
        still_active = 259
        error_access_denied = 5

        handle = kernel32.OpenProcess(process_query_limited_info, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == error_access_denied
        try:
            exit_code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok) and exit_code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def evict_page_cache(path_or_fd: Path | str | int | object, min_bytes: int = DEFAULT_EVICT_MIN_BYTES) -> bool:
    """Best-effort OS page-cache eviction (POSIX_FADV_DONTNEED) for read-only/advisory handles >= min_bytes."""
    fadvise = getattr(os, "posix_fadvise", None)
    dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
    if fadvise is None or dontneed is None:
        return False
    owns_fd = False
    fd: int | None = None
    try:
        if isinstance(path_or_fd, int) and not isinstance(path_or_fd, bool):
            fd = path_or_fd
        elif hasattr(path_or_fd, "fileno") and callable(path_or_fd.fileno):
            fd = int(path_or_fd.fileno())
        else:
            p = Path(os.fspath(path_or_fd))  # type: ignore[arg-type]
            if is_junction(p) or p.is_symlink():
                return False
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            fd = os.open(str(p), flags)
            owns_fd = True
        if os.fstat(fd).st_size < int(min_bytes):
            return False
        fadvise(fd, 0, 0, dontneed)
        return True
    except OSError:
        return False
    finally:
        if owns_fd and fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def fsync_and_evict(path_or_fd: Path | str | int | object, min_bytes: int = DEFAULT_EVICT_MIN_BYTES) -> bool:
    """Fsync a writable file or descriptor (propagating disk I/O errors) and evict page cache >= min_bytes.

    Returns True if OS page-cache eviction (POSIX_FADV_DONTNEED) was called, False otherwise.
    Disk/sync OSErrors from os.open or os.fsync are NEVER swallowed.
    """
    owns_fd = False
    fd: int | None = None
    try:
        if isinstance(path_or_fd, int) and not isinstance(path_or_fd, bool):
            fd = path_or_fd
        elif hasattr(path_or_fd, "fileno") and callable(path_or_fd.fileno):
            if hasattr(path_or_fd, "flush") and callable(path_or_fd.flush):
                path_or_fd.flush()
            fd = int(path_or_fd.fileno())
        else:
            p = Path(os.fspath(path_or_fd))  # type: ignore[arg-type]
            if is_junction(p) or p.is_symlink():
                raise MediaBusError("media.symlink_forbidden", "Cannot fsync symlink or junction")
            flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            fd = os.open(str(p), flags)
            owns_fd = True

        # Propagate os.fsync() errors (e.g. EIO, ENOSPC) cleanly; never swallow durability failures.
        os.fsync(fd)
        return evict_page_cache(fd, min_bytes=min_bytes)
    finally:
        if owns_fd and fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Strict Path Hygiene
# ---------------------------------------------------------------------------


def is_c_drive_path(path_or_str: Path | str) -> bool:
    """Return True if path targets Windows C: drive or WSL /mnt/c mount."""
    raw = str(path_or_str).strip()
    if not raw:
        return False
    low = raw.lower()
    if low.startswith("c:") or low.startswith("\\\\?\\c:") or low.startswith("//?/c:"):
        return True
    norm_slash = low.replace("\\", "/")
    if norm_slash == "/mnt/c" or norm_slash.startswith("/mnt/c/"):
        return True
    win = PureWindowsPath(raw)
    if win.drive.lower() == "c:":
        return True
    p = Path(raw)
    if p.drive.lower() == "c:":
        return True
    try:
        resolved = p.resolve(strict=False)
    except OSError:
        return True
    if resolved.drive.lower() == "c:":
        return True
    parts = resolved.parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1].lower() == "mnt" and parts[2].lower() == "c":
        return True
    return False


def is_reserved_windows_name(name: str) -> bool:
    """Return True if component is a Windows reserved device name."""
    if not name:
        return False
    stem = name.split(".", 1)[0].rstrip(" ")
    return bool(_RESERVED_WIN_RE.fullmatch(stem))


def is_junction(path: Path) -> bool:
    """Return True if path is a Windows junction / mount-point reparse point."""
    fn = getattr(path, "is_junction", None)
    if callable(fn):
        try:
            if fn():
                return True
        except OSError:
            pass
    if os.name == "nt":
        try:
            info = os.lstat(path)
            if getattr(info, "st_reparse_tag", 0) == _IO_REPARSE_TAG_MOUNT_POINT:
                return True
        except OSError:
            pass
    return False


def check_no_links_or_hardlinks(
    path: Path,
    *,
    allow_missing: bool = True,
    check_hardlink: bool = True,
    label: str = "path",
) -> None:
    """Reject symlinks, Windows junctions, and regular-file hardlinks (st_nlink > 1)."""
    if is_junction(path):
        raise MediaBusError("media.junction_forbidden", f"{label} must not be a Windows junction")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        if allow_missing:
            return
        raise MediaBusError("media.not_found", f"{label} does not exist") from None
    except OSError as exc:
        raise MediaBusError("media.stat_failed", f"Cannot inspect {label}: {exc}") from exc

    if stat.S_ISLNK(info.st_mode):
        raise MediaBusError("media.symlink_forbidden", f"{label} must not be a symlink")
    if os.name == "nt" and getattr(info, "st_reparse_tag", 0) == _IO_REPARSE_TAG_MOUNT_POINT:
        raise MediaBusError("media.junction_forbidden", f"{label} must not be a Windows junction")
    if check_hardlink and stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        raise MediaBusError("media.hardlink_forbidden", f"{label} must not be a hardlink (st_nlink={info.st_nlink})")


def validate_safe_path(
    path_or_str: Path | str,
    *,
    must_exist: bool = False,
    check_hardlink: bool = True,
    label: str = "path",
) -> Path:
    """Validate a local path against C:, /mnt/c, UNC, .., links, junctions, hardlinks, reserved names, NUL."""
    raw = os.fspath(path_or_str)
    if not isinstance(raw, str) or not raw.strip():
        raise MediaBusError("media.invalid_path", f"{label} must be a non-empty path")
    if "\x00" in raw:
        raise MediaBusError("media.null_byte", f"{label} contains a NUL byte")
    if raw != raw.strip():
        raise MediaBusError("media.invalid_path", f"{label} must not have leading or trailing whitespace")
    stripped = raw
    if stripped.startswith(("\\\\", "//")):
        raise MediaBusError("media.unc_forbidden", f"{label} must not be a UNC path")
    if is_c_drive_path(stripped):
        raise MediaBusError("media.c_drive_forbidden", f"{label} must not target C: or /mnt/c")

    # Reject raw traversal segments before Path normalizes them away.
    raw_segments = re.split(r"[\\/]+", stripped)
    for idx, seg in enumerate(raw_segments):
        if seg == "..":
            raise MediaBusError("media.traversal_forbidden", f"{label} must not contain '..' traversal")
        if idx == 0 and re.fullmatch(r"[A-Za-z]:", seg):
            if os.name != "nt":
                raise MediaBusError("media.invalid_path", f"{label} uses a Windows drive prefix on POSIX")
            continue
        if not seg or seg == ".":
            continue
        if ":" in seg:
            raise MediaBusError("media.invalid_path", f"{label} contains forbidden ':' segment")
        if seg.endswith((" ", ".")):
            raise MediaBusError("media.invalid_path", f"{label} has trailing dot or space in component")
        if is_reserved_windows_name(seg):
            raise MediaBusError("media.reserved_name", f"{label} uses Windows reserved name {seg!r}")

    win = PureWindowsPath(stripped)
    if win.drive and os.name == "nt" and not win.is_absolute():
        raise MediaBusError("media.invalid_path", f"{label} must not use a drive-relative path")

    p = Path(stripped).absolute()
    if is_c_drive_path(p):
        raise MediaBusError("media.c_drive_forbidden", f"{label} resolves to C: or /mnt/c")

    # Walk all existing ancestors and target without resolving symlinks.
    for ancestor in reversed(p.parents):
        if ancestor == ancestor.parent:
            continue
        check_no_links_or_hardlinks(ancestor, allow_missing=True, check_hardlink=False, label=label)
    check_no_links_or_hardlinks(p, allow_missing=not must_exist, check_hardlink=check_hardlink, label=label)

    # Verify resolved path is also off C:
    try:
        resolved = p.resolve(strict=must_exist)
    except OSError as exc:
        raise MediaBusError("media.invalid_path", f"Cannot resolve {label}: {exc}") from exc
    if is_c_drive_path(resolved):
        raise MediaBusError("media.c_drive_forbidden", f"{label} resolves to C: or /mnt/c")
    return p


def validate_safe_id(value: object, label: str = "id", max_len: int = 80) -> str:
    """Validate an identifier used in bus directories/refs."""
    if not isinstance(value, str) or not value:
        raise MediaBusError("media.invalid_id", f"{label} must be a non-empty string")
    if "\x00" in value or "/" in value or "\\" in value or ".." in value:
        raise MediaBusError("media.invalid_id", f"{label} contains forbidden characters")
    if len(value) > max_len or not _SAFE_ID_RE.fullmatch(value):
        raise MediaBusError("media.invalid_id", f"{label} must match safe identifier syntax")
    if value.endswith((" ", ".")) or is_reserved_windows_name(value):
        raise MediaBusError("media.invalid_id", f"{label} uses a reserved or ambiguous name")
    return value


def validate_safe_ext(ext: object) -> str:
    """Validate and normalize a lowercase media extension without leading dot."""
    if not isinstance(ext, str):
        raise MediaBusError("media.invalid_ext", "ext must be a string")
    clean = ext.strip().lstrip(".").lower()
    if not _SAFE_EXT_RE.fullmatch(clean):
        raise MediaBusError("media.invalid_ext", f"Unsafe file extension {ext!r}")
    if is_reserved_windows_name(clean):
        raise MediaBusError("media.invalid_ext", f"Reserved file extension {ext!r}")
    return clean


def _validate_hex64(value: object, label: str = "sha256") -> str:
    if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
        raise MediaBusError("media.invalid_hash", f"{label} must be 64 lowercase hex characters")
    return value


# ---------------------------------------------------------------------------
# Host SQLite State Revision Helper (NEVER touches other columns or journal_mode)
# ---------------------------------------------------------------------------


def bump_host_state_revision(db_path: Path | str) -> int:
    """Safely increment app_state.state_revision without altering other columns or journal_mode."""
    target = validate_safe_path(db_path, must_exist=False, check_hardlink=True, label="db_path")
    for suffix in ("-wal", "-shm", "-journal"):
        check_no_links_or_hardlinks(
            Path(str(target) + suffix),
            allow_missing=True,
            check_hardlink=True,
            label=f"db_path{suffix}",
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=30.0, isolation_level=None)
    try:
        # IMPORTANT: Do NOT execute PRAGMA journal_mode=... here; preserve host DB setting.
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("BEGIN IMMEDIATE")
        try:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='app_state'"
            ).fetchone()
            if has_table is None:
                conn.execute(_HOST_APP_STATE_DDL)
                conn.execute(
                    "INSERT INTO app_state (id, state_json, state_revision, updated_at_ns) "
                    "VALUES (1, '{}', 1, ?)",
                    (time.time_ns(),),
                )
                new_rev = 1
            else:
                row = conn.execute(
                    "SELECT state_revision FROM app_state WHERE id = 1"
                ).fetchone()
                if row is not None:
                    # Increment ONLY state_revision; leave every other host column untouched.
                    conn.execute(
                        "UPDATE app_state SET state_revision = state_revision + 1 WHERE id = 1"
                    )
                    updated = conn.execute(
                        "SELECT state_revision FROM app_state WHERE id = 1"
                    ).fetchone()
                    new_rev = int(updated[0])
                else:
                    cols_info = conn.execute("PRAGMA table_info(app_state)").fetchall()
                    insert_cols = ["id", "state_revision"]
                    insert_vals: list[object] = [1, 1]
                    now_ns = time.time_ns()
                    for cid, col_name, col_type, notnull, dflt_val, pk in cols_info:
                        if col_name in ("id", "state_revision"):
                            continue
                        if notnull and dflt_val is None:
                            insert_cols.append(col_name)
                            upper_t = (col_type or "").upper()
                            if col_name == "state_json":
                                insert_vals.append("{}")
                            elif col_name == "updated_at_ns":
                                insert_vals.append(now_ns)
                            elif "INT" in upper_t or "NUM" in upper_t or "REAL" in upper_t:
                                insert_vals.append(0)
                            else:
                                insert_vals.append("")
                    placeholders = ",".join("?" for _ in insert_cols)
                    col_list = ",".join(insert_cols)
                    conn.execute(
                        f"INSERT INTO app_state ({col_list}) VALUES ({placeholders})",
                        insert_vals,
                    )
                    new_rev = 1
            conn.execute("COMMIT")
            return new_rev
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Strict License Inheritance
# ---------------------------------------------------------------------------


def normalize_output_use(value: object) -> str:
    """Normalize a license output_use label into commercial|noncommercial|research|unknown."""
    if value is None:
        return "unknown"
    raw = str(value).strip().lower().replace("_", "-")
    if raw == "commercial":
        return "commercial"
    if raw in ("noncommercial", "non-commercial", "nc", "personal"):
        return "noncommercial"
    if raw in ("research", "academic", "research-only", "academic-only"):
        return "research"
    if raw in ("unknown", "unverified", "pending", ""):
        return "unknown"
    return "unknown"


_UNKNOWN_LICENSE_TOKENS = frozenset({
    "unknown",
    "unverified",
    "pending",
    "tbd",
    "proprietary",
    "restricted",
    "custom",
    "unconfirmed",
})
_UNKNOWN_LICENSE_PHRASES = (
    "all rights reserved",
    "limited use",
    "license review",
    "see license",
    "not specified",
)
_RESEARCH_LICENSE_TOKENS = frozenset({
    "research",
    "academic",
    "educational",
    "research-only",
    "academic-only",
})
_NONCOMMERCIAL_LICENSE_TOKENS = frozenset({
    "nc",
    "noncommercial",
    "non-commercial",
    "personal",
    "community",
    "coqui",
    "by-nc",
    "cc-by-nc",
    "cc-by-nc-sa",
    "cc-by-nc-nd",
    "by-nc-sa",
    "by-nc-nd",
    "flux-dev",
    "flux-non-commercial",
})
_NONCOMMERCIAL_LICENSE_PHRASES = (
    "non commercial",
    "not for commercial",
    "no commercial",
    "non-commercial",
    "cc by nc",
    "by nc",
    "personal use",
    "community license",
    "community licence",
)
_PERMISSIVE_LICENSE_TOKENS = frozenset({
    "mit",
    "apache",
    "apache-2",
    "apache-2.0",
    "bsd",
    "bsd-2",
    "bsd-2-clause",
    "bsd-3",
    "bsd-3-clause",
    "cc0",
    "cc0-1.0",
    "cc-by",
    "cc-by-3.0",
    "cc-by-4.0",
    "gpl",
    "gpl-2.0",
    "gpl-3.0",
    "lgpl",
    "lgpl-2.1",
    "lgpl-3.0",
    "mpl",
    "mpl-2.0",
    "ofl",
    "ofl-1.1",
    "isc",
    "unlicense",
    "zlib",
    "commercial",
    "public-domain",
})
_PERMISSIVE_PHRASES = (
    "public domain",
    "apache 2.0",
    "apache 2",
    "bsd 2 clause",
    "bsd 3 clause",
    "cc by 4.0",
    "cc by 3.0",
)


def infer_source_output_use(source: object) -> str | None:
    """Infer output_use restriction from a license source entry (dict or string).

    Normalizes separators, checks unknown/research/non-commercial/NC/community
    restrictions FIRST, matches permissive licenses as whole tokens ONLY, and
    returns ``"unknown"`` (never ``None``) for any non-empty unrecognized license.
    """
    if isinstance(source, dict):
        candidates: list[str] = []
        if source.get("output_use") is not None:
            candidates.append(normalize_output_use(source["output_use"]))
        if source.get("commercial_safe") is False:
            candidates.append("noncommercial")
        for key in ("license", "license_weights", "license_code", "name"):
            val = source.get(key)
            if val is not None and str(val).strip():
                inferred = infer_source_output_use(str(val))
                if inferred is not None:
                    candidates.append(inferred)
        if not candidates:
            return None
        return strictest_output_use(candidates)

    raw = str(source or "").strip()
    if not raw:
        return None

    low = raw.lower()
    # Normalize separators to spaces while preserving hyphenated SPDX tokens
    sep_norm = re.sub(r"[_/\\|,;:()\[\]{}]+", " ", low)
    spaced = re.sub(r"\s+", " ", sep_norm).strip()
    # Also build hyphen-free phrase form for multi-word checks (e.g. "non_commercial" -> "non commercial")
    phrase_norm = re.sub(r"[-]+", " ", spaced)
    phrase_norm = re.sub(r"\s+", " ", phrase_norm).strip()

    # Exact canonical tokens first
    if spaced in ("commercial", "noncommercial", "non-commercial", "research", "unknown"):
        return normalize_output_use(spaced)

    hyphen_tokens = set(re.findall(r"[a-z0-9]+(?:-[a-z0-9.]+)*", spaced))
    word_tokens = set(re.findall(r"[a-z0-9]+", spaced))
    all_tokens = hyphen_tokens | word_tokens

    # 1. Strictest: explicit unknown / unverified / proprietary / limited-use
    if (all_tokens & _UNKNOWN_LICENSE_TOKENS) or any(p in phrase_norm for p in _UNKNOWN_LICENSE_PHRASES):
        return "unknown"

    # 2. Research / academic restrictions
    if all_tokens & _RESEARCH_LICENSE_TOKENS:
        return "research"

    # 3. Negated commercial / non-commercial / NC / community / personal restrictions
    if (
        (all_tokens & _NONCOMMERCIAL_LICENSE_TOKENS)
        or any(p in phrase_norm for p in _NONCOMMERCIAL_LICENSE_PHRASES)
        or bool(re.search(r"\b(?:non|no|not)\s+(?:for\s+)?commercial\b", phrase_norm))
    ):
        return "noncommercial"

    # 4. Permissive licenses: WHOLE TOKENS ONLY (never substring matches like "Limited" -> "mit")
    if (hyphen_tokens & _PERMISSIVE_LICENSE_TOKENS) or (word_tokens & _PERMISSIVE_LICENSE_TOKENS):
        return "commercial"
    if any(p in phrase_norm for p in _PERMISSIVE_PHRASES):
        return "commercial"

    # 5. Fail closed: any non-empty unrecognized license string is "unknown", NEVER None!
    return "unknown"


def strictest_output_use(values: list[str] | tuple[str, ...] | set[str]) -> str:
    """Return the strictest output_use across all supplied levels."""
    clean = [normalize_output_use(v) for v in values if v is not None]
    if not clean:
        return "unknown"
    return max(clean, key=lambda lvl: LICENSE_RANK[lvl])


# ---------------------------------------------------------------------------
# Bus Paths, Refs & Atomic Blob Staging
# ---------------------------------------------------------------------------


def bus_root_for_workspace(workspace: Path | str) -> Path:
    """Return validated ``<workspace>/rocko-media/v1`` path."""
    ws = validate_safe_path(workspace, must_exist=False, check_hardlink=False, label="workspace")
    if ws.name == "v1" and ws.parent.name == "rocko-media":
        return ws
    return validate_safe_path(ws.joinpath(*BUS_SUBPATH), must_exist=False, check_hardlink=False, label="bus_root")


def _check_bus_root(bus_root: Path | str) -> Path:
    return validate_safe_path(bus_root, must_exist=False, check_hardlink=False, label="bus_root")


def make_bus_ref(manifest_hash: str) -> str:
    return f"{BUS_REF_PREFIX}{_validate_hex64(manifest_hash, 'manifest_hash')}"


def parse_bus_ref(bus_ref: object) -> str:
    if not isinstance(bus_ref, str) or not bus_ref.startswith(BUS_REF_PREFIX):
        raise MediaBusError("media.invalid_ref", f"Expected bus_ref starting with {BUS_REF_PREFIX!r}")
    digest = bus_ref[len(BUS_REF_PREFIX):]
    return _validate_hex64(digest, "bus_ref")


def blob_path(bus_root: Path | str, blob_hash: str, ext: str) -> Path:
    root = _check_bus_root(bus_root)
    digest = _validate_hex64(blob_hash, "blob")
    clean_ext = validate_safe_ext(ext)
    return root / "blobs" / digest[:2] / f"{digest}.{clean_ext}"


def manifest_path(bus_root: Path | str, manifest_hash: str) -> Path:
    root = _check_bus_root(bus_root)
    digest = _validate_hex64(manifest_hash, "manifest_hash")
    return root / "manifests" / f"{digest}.json"


def _ref_path(bus_root: Path, app_id: str, project_id: str) -> Path:
    aid = validate_safe_id(app_id, "app_id")
    pid = validate_safe_id(project_id, "project_id")
    return bus_root / "refs" / aid / f"{pid}.json"


def _hash_file_and_evict(path: Path) -> str:
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        evict_page_cache(stream.fileno())
    return digest


def _atomic_write_bytes(tmp_dir: Path, dest: Path, data: bytes) -> None:
    tmp_dir.mkdir(parents=True, exist_ok=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    check_no_links_or_hardlinks(dest.parent, allow_missing=False, check_hardlink=False, label="dest_dir")
    check_no_links_or_hardlinks(dest, allow_missing=True, check_hardlink=True, label="dest")
    part = tmp_dir / f"{uuid.uuid4().hex}.part"
    try:
        with part.open("xb") as out:
            out.write(data)
            out.flush()
            fsync_and_evict(out.fileno())
        os.replace(part, dest)
    finally:
        part.unlink(missing_ok=True)


def stage_and_store_blob(
    bus_root: Path | str,
    source: Path | str | bytes | bytearray,
    ext: str,
    *,
    job_id: str | None = None,
) -> dict:
    """Stage media into tmp/<job_id>/, fsync, SHA-256 hash, evict cache >= 4 MiB, replace into blobs/."""
    root = _check_bus_root(bus_root)
    clean_ext = validate_safe_ext(ext)
    jid = validate_safe_id(job_id, "job_id") if job_id else f"job-{uuid.uuid4().hex[:16]}"
    tmp_dir = root / "tmp" / jid
    tmp_dir.mkdir(parents=True, exist_ok=True)
    staged = tmp_dir / f"blob-{uuid.uuid4().hex}.part"

    hasher = hashlib.sha256()
    total_bytes = 0
    evicted = False

    try:
        if isinstance(source, (bytes, bytearray)):
            raw_bytes = bytes(source)
            hasher.update(raw_bytes)
            total_bytes = len(raw_bytes)
            with staged.open("xb") as out:
                out.write(raw_bytes)
                out.flush()
                evicted = fsync_and_evict(out.fileno())
        else:
            src_path = validate_safe_path(source, must_exist=True, check_hardlink=True, label="source")
            if not src_path.is_file():
                raise MediaBusError("media.not_a_file", f"Source must be a regular file: {src_path}")
            with src_path.open("rb") as inp, staged.open("xb") as out:
                while chunk := inp.read(1024 * 1024):
                    hasher.update(chunk)
                    out.write(chunk)
                    total_bytes += len(chunk)
                out.flush()
                evicted = fsync_and_evict(out.fileno())

        digest = hasher.hexdigest()
        target = blob_path(root, digest, clean_ext)
        target.parent.mkdir(parents=True, exist_ok=True)
        check_no_links_or_hardlinks(target.parent, allow_missing=False, check_hardlink=False, label="blobs_dir")

        deduplicated = False
        if target.exists():
            check_no_links_or_hardlinks(target, allow_missing=False, check_hardlink=True, label="blob")
            existing_hash = _hash_file_and_evict(target)
            if existing_hash == digest:
                staged.unlink(missing_ok=True)
                deduplicated = True
            else:
                os.replace(staged, target)
        else:
            os.replace(staged, target)

        return {
            "blob": digest,
            "ext": clean_ext,
            "bytes": total_bytes,
            "deduplicated": deduplicated,
            "evicted": evicted,
        }
    finally:
        staged.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Manifest Publish, Resolve, List, Refs & GC
# ---------------------------------------------------------------------------


def _canonical_json_bytes(obj: object) -> bytes:
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def _normalize_parent_hash(parent: object) -> str:
    if isinstance(parent, str):
        if parent.startswith(BUS_REF_PREFIX):
            return parse_bus_ref(parent)
        return _validate_hex64(parent, "parent_manifest")
    raise MediaBusError("media.invalid_parent", "Parent reference must be a 64-hex hash or rmm:<hash>")


def _read_manifest_file(path: Path, expected_hash: str | None = None) -> dict:
    check_no_links_or_hardlinks(path, allow_missing=False, check_hardlink=True, label="manifest")
    raw = path.read_bytes()
    if len(raw) > MAX_MANIFEST_BYTES:
        raise MediaBusError("media.manifest_too_large", "Manifest exceeds 1 MiB limit")
    if expected_hash is not None:
        actual = hashlib.sha256(raw).hexdigest()
        if actual != expected_hash:
            raise MediaBusError(
                "media.manifest_corrupt",
                f"Manifest SHA-256 mismatch (expected {expected_hash}, got {actual})",
            )
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise MediaBusError("media.manifest_invalid", f"Invalid manifest JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise MediaBusError("media.manifest_invalid", "Manifest root must be a JSON object")
    if doc.get("schema") != SCHEMA_NAME or doc.get("version") != SCHEMA_VERSION:
        raise MediaBusError(
            "media.schema_mismatch",
            f"Unsupported manifest schema {doc.get('schema')!r} v{doc.get('version')!r}",
        )
    return doc


def _try_file_lock(file_obj) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            file_obj.seek(0)
            msvcrt.locking(file_obj.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(file_obj.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except (PermissionError, BlockingIOError, OSError):
        return False


def _release_file_lock(file_obj) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            file_obj.seek(0)
            msvcrt.locking(file_obj.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(file_obj.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


class _ProjectRefLock:
    """Cross-platform per-project exclusive lock serializing ref read-modify-write."""

    def __init__(self, bus_root: Path, app_id: str, project_id: str, timeout_s: float = 10.0) -> None:
        self._lock_path = bus_root / "refs" / app_id / f".{project_id}.lock"
        self._timeout_s = max(0.2, float(timeout_s))
        self._file = None

    def __enter__(self) -> _ProjectRefLock:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        check_no_links_or_hardlinks(self._lock_path.parent, allow_missing=False, check_hardlink=False, label="refs_app_dir")
        check_no_links_or_hardlinks(self._lock_path, allow_missing=True, check_hardlink=True, label="ref_lock")
        f = self._lock_path.open("a+b")
        try:
            if os.fstat(f.fileno()).st_size == 0:
                f.write(b"\x00")
                f.flush()
            deadline = time.monotonic() + self._timeout_s
            while not _try_file_lock(f):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MediaBusError(
                        "media.ref_lock_timeout",
                        f"Timed out acquiring ref lock {self._lock_path.name}",
                    )
                time.sleep(min(0.02, remaining))
            self._file = f
            return self
        except BaseException:
            f.close()
            raise

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._file is not None:
            try:
                _release_file_lock(self._file)
            finally:
                self._file.close()
                self._file = None


def _read_ref_file_strict(rpath: Path) -> dict:
    """Read and strictly validate a project ref JSON file; raise on any corruption."""
    check_no_links_or_hardlinks(rpath, allow_missing=False, check_hardlink=True, label="ref")
    try:
        raw = rpath.read_text("utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise MediaBusError("media.ref_corrupt", f"Unreadable or corrupt ref file {rpath.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise MediaBusError("media.ref_corrupt", f"Ref file {rpath.name} root must be a JSON object")
    manifests = data.get("manifests")
    if not isinstance(manifests, list) or not all(isinstance(h, str) and _HEX64_RE.fullmatch(h) for h in manifests):
        raise MediaBusError("media.ref_corrupt", f"Ref file {rpath.name} contains invalid manifests list")
    latest = data.get("latest")
    if latest is not None and (not isinstance(latest, str) or not _HEX64_RE.fullmatch(latest)):
        raise MediaBusError("media.ref_corrupt", f"Ref file {rpath.name} contains invalid latest hash")
    return data


def register_ref(
    bus_root: Path | str,
    app_id: str,
    project_id: str,
    manifest_hash: str,
    *,
    extra: dict | None = None,
) -> dict:
    """Register a project's live reference under a per-project lock; never overwrites corrupt refs."""
    root = _check_bus_root(bus_root)
    aid = validate_safe_id(app_id, "app_id")
    pid = validate_safe_id(project_id, "project_id")
    mhash = _normalize_parent_hash(manifest_hash)
    mpath = manifest_path(root, mhash)
    if not mpath.is_file():
        raise MediaBusError("media.manifest_not_found", f"Manifest {mhash} does not exist on bus")

    rpath = _ref_path(root, aid, pid)
    with _ProjectRefLock(root, aid, pid):
        current: dict = {
            "schema": "rocko-media-ref",
            "version": 1,
            "app_id": aid,
            "project_id": pid,
            "manifests": [],
        }
        if rpath.exists():
            loaded = _read_ref_file_strict(rpath)
            current.update(loaded)

        manifests = list(current.get("manifests") or [])
        if mhash not in manifests:
            manifests.append(mhash)
        current["manifests"] = manifests
        current["latest"] = mhash
        current["updated_at"] = _utc_now()
        if isinstance(extra, dict):
            for k, v in extra.items():
                if k not in ("schema", "version", "app_id", "project_id", "manifests", "latest"):
                    current[k] = v

        tmp_dir = root / "tmp" / f"ref-{uuid.uuid4().hex[:12]}"
        try:
            _atomic_write_bytes(tmp_dir, rpath, _canonical_json_bytes(current))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    return {
        "ok": True,
        "app_id": aid,
        "project_id": pid,
        "bus_ref": make_bus_ref(mhash),
        "ref_count": len(manifests),
    }


def unregister_ref(
    bus_root: Path | str,
    app_id: str,
    project_id: str,
    manifest_hash: str | None = None,
) -> dict:
    """Remove one manifest reference (or all refs for a project) under a per-project lock."""
    root = _check_bus_root(bus_root)
    aid = validate_safe_id(app_id, "app_id")
    pid = validate_safe_id(project_id, "project_id")
    rpath = _ref_path(root, aid, pid)
    with _ProjectRefLock(root, aid, pid):
        if not rpath.exists():
            return {"ok": True, "app_id": aid, "project_id": pid, "ref_count": 0}
        check_no_links_or_hardlinks(rpath, allow_missing=False, check_hardlink=True, label="ref")
        if manifest_hash is None:
            rpath.unlink(missing_ok=True)
            return {"ok": True, "app_id": aid, "project_id": pid, "ref_count": 0}
        target_hash = _normalize_parent_hash(manifest_hash)
        loaded = _read_ref_file_strict(rpath)
        manifests = [h for h in loaded["manifests"] if h != target_hash]
        if not manifests:
            rpath.unlink(missing_ok=True)
            return {"ok": True, "app_id": aid, "project_id": pid, "ref_count": 0}
        loaded["manifests"] = manifests
        if loaded.get("latest") == target_hash:
            loaded["latest"] = manifests[-1]
        loaded["updated_at"] = _utc_now()
        tmp_dir = root / "tmp" / f"ref-{uuid.uuid4().hex[:12]}"
        try:
            _atomic_write_bytes(tmp_dir, rpath, _canonical_json_bytes(loaded))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return {"ok": True, "app_id": aid, "project_id": pid, "ref_count": len(manifests)}


def publish(
    bus_root: Path | str,
    app_id: str,
    app_version: str,
    project_id: str,
    revision: int,
    kind: str,
    title: str,
    items: list[dict],
    *,
    rate: dict | None = None,
    markers: list[dict] | None = None,
    timeline: dict | None = None,
    provenance: dict | None = None,
    license_info: dict | None = None,
    output_use: str | None = None,
    license_sources: list | None = None,
    quality: dict | None = None,
    extra: dict | None = None,
    job_id: str | None = None,
    register: bool = True,
) -> dict:
    """Publish immutable blobs + rocko-media-manifest v1 onto the shared media bus.

    Returns compact metadata containing ``bus_ref: "rmm:<sha256>"`` (no path keys).
    """
    root = _check_bus_root(bus_root)
    aid = validate_safe_id(app_id, "app_id")
    pid = validate_safe_id(project_id, "project_id")
    if type(revision) is not int or revision < 0:
        raise MediaBusError("media.invalid_revision", "revision must be a non-negative integer")
    if not isinstance(kind, str) or not kind.strip():
        raise MediaBusError("media.invalid_kind", "kind must be a non-empty string")
    if not isinstance(items, list):
        raise MediaBusError("media.invalid_items", "items must be a list")

    jid = validate_safe_id(job_id, "job_id") if job_id else f"pub-{uuid.uuid4().hex[:16]}"
    tmp_dir = root / "tmp" / jid
    tmp_dir.mkdir(parents=True, exist_ok=True)
    deduplicated_blobs = 0

    try:
        # 1. Stage / verify items
        stored_items: list[dict] = []
        for idx, raw_item in enumerate(items):
            if not isinstance(raw_item, dict):
                raise MediaBusError("media.invalid_item", f"items[{idx}] must be an object")
            item = copy.deepcopy(raw_item)
            source_path = item.pop("source_path", None)
            raw_data = item.pop("data", None)
            if source_path is not None and raw_data is not None:
                raise MediaBusError("media.invalid_item", f"items[{idx}] cannot set both source_path and data")

            if source_path is not None:
                src = validate_safe_path(source_path, must_exist=True, check_hardlink=True, label=f"items[{idx}]")
                ext = item.get("ext") or src.suffix.lstrip(".")
                staged = stage_and_store_blob(root, src, ext, job_id=jid)
                item["blob"] = staged["blob"]
                item["ext"] = staged["ext"]
                item["bytes"] = staged["bytes"]
                if staged["deduplicated"]:
                    deduplicated_blobs += 1
            elif raw_data is not None:
                if not isinstance(raw_data, (bytes, bytearray)):
                    raise MediaBusError("media.invalid_item", f"items[{idx}].data must be bytes")
                ext = item.get("ext") or "bin"
                staged = stage_and_store_blob(root, raw_data, ext, job_id=jid)
                item["blob"] = staged["blob"]
                item["ext"] = staged["ext"]
                item["bytes"] = staged["bytes"]
                if staged["deduplicated"]:
                    deduplicated_blobs += 1
            else:
                b_hash = _validate_hex64(item.get("blob"), f"items[{idx}].blob")
                b_ext = validate_safe_ext(item.get("ext"))
                b_path = blob_path(root, b_hash, b_ext)
                check_no_links_or_hardlinks(b_path, allow_missing=False, check_hardlink=True, label=f"items[{idx}]")
                item["blob"] = b_hash
                item["ext"] = b_ext
                item["bytes"] = b_path.stat().st_size

            item.setdefault("id", f"item-{idx}")
            item.setdefault("role", "media")
            stored_items.append(item)

        # 2. Optional timeline blob
        stored_timeline: dict | None = None
        if timeline is not None:
            if not isinstance(timeline, dict):
                raise MediaBusError("media.invalid_timeline", "timeline must be a dict")
            tl = copy.deepcopy(timeline)
            tl_src = tl.pop("source_path", None)
            tl_data = tl.pop("data", None)
            tl_fmt = str(tl.get("format") or "otio")
            tl_ext = validate_safe_ext(tl.get("ext") or tl_fmt)
            if tl_src is not None:
                staged_tl = stage_and_store_blob(root, tl_src, tl_ext, job_id=jid)
                tl["blob"] = staged_tl["blob"]
                tl["ext"] = staged_tl["ext"]
                tl["bytes"] = staged_tl["bytes"]
                if staged_tl["deduplicated"]:
                    deduplicated_blobs += 1
            elif tl_data is not None:
                data_bytes = tl_data.encode("utf-8") if isinstance(tl_data, str) else bytes(tl_data)
                staged_tl = stage_and_store_blob(root, data_bytes, tl_ext, job_id=jid)
                tl["blob"] = staged_tl["blob"]
                tl["ext"] = staged_tl["ext"]
                tl["bytes"] = staged_tl["bytes"]
                if staged_tl["deduplicated"]:
                    deduplicated_blobs += 1
            else:
                b_hash = _validate_hex64(tl.get("blob"), "timeline.blob")
                b_path = blob_path(root, b_hash, tl_ext)
                check_no_links_or_hardlinks(b_path, allow_missing=False, check_hardlink=True, label="timeline")
                tl["blob"] = b_hash
                tl["ext"] = tl_ext
            tl["format"] = tl_fmt
            stored_timeline = tl

        # 3. Provenance & strict license inheritance
        prov = copy.deepcopy(provenance) if isinstance(provenance, dict) else {}
        raw_parents = list(prov.get("parents") or [])
        norm_parents: list[str] = []
        parent_uses: list[str] = []
        merged_sources: list[object] = []

        for parent in raw_parents:
            phash = _normalize_parent_hash(parent)
            if phash not in norm_parents:
                norm_parents.append(phash)
            ppath = manifest_path(root, phash)
            if ppath.is_file():
                pdoc = _read_manifest_file(ppath, expected_hash=phash)
                plic = pdoc.get("license") or {}
                parent_uses.append(normalize_output_use(plic.get("output_use")))
                for src_entry in plic.get("sources") or []:
                    if src_entry not in merged_sources:
                        merged_sources.append(src_entry)
            else:
                # Fail closed if a declared parent cannot be audited.
                parent_uses.append("unknown")
        prov["parents"] = norm_parents

        lic_in = copy.deepcopy(license_info) if isinstance(license_info, dict) else {}
        own_sources = list(lic_in.get("sources") or [])
        if license_sources:
            own_sources.extend(license_sources)
        for src_entry in own_sources:
            if src_entry not in merged_sources:
                merged_sources.append(src_entry)

        candidate_uses: list[str] = []
        explicit_use = output_use if output_use is not None else lic_in.get("output_use")
        if explicit_use is not None:
            candidate_uses.append(normalize_output_use(explicit_use))
        candidate_uses.extend(parent_uses)
        for src_entry in merged_sources:
            inferred = infer_source_output_use(src_entry)
            if inferred is not None:
                candidate_uses.append(inferred)

        resolved_output_use = strictest_output_use(candidate_uses)
        lic_out = {**lic_in, "output_use": resolved_output_use, "sources": merged_sources}

        # 4. Quality optional report blob
        stored_quality: dict | None = None
        if quality is not None:
            if not isinstance(quality, dict):
                raise MediaBusError("media.invalid_quality", "quality must be a dict")
            q = copy.deepcopy(quality)
            q_data = q.pop("report_data", None)
            if q_data is not None:
                q_bytes = _canonical_json_bytes(q_data)
                staged_q = stage_and_store_blob(root, q_bytes, "json", job_id=jid)
                q["report"] = staged_q["blob"]
                q["report_ext"] = "json"
            elif q.get("report"):
                q["report"] = _validate_hex64(q["report"], "quality.report")
            stored_quality = q

        # 5. Build manifest + handle marker overflow (> 4096 markers or > 1 MiB manifest)
        marker_list = list(markers) if markers is not None else []
        manifest: dict = {
            "schema": SCHEMA_NAME,
            "version": SCHEMA_VERSION,
            "producer": {
                "app_id": aid,
                "app_version": sanitize_text(app_version, 64),
                "project_id": pid,
                "revision": revision,
            },
            "kind": sanitize_text(kind.strip(), 64),
            "title": sanitize_text(title, 256),
            "items": stored_items,
            "markers": marker_list,
            "provenance": prov,
            "license": lic_out,
        }
        if rate is not None:
            manifest["rate"] = copy.deepcopy(rate)
        if stored_timeline is not None:
            manifest["timeline"] = stored_timeline
        if stored_quality is not None:
            manifest["quality"] = stored_quality
        if isinstance(extra, dict):
            for k, v in extra.items():
                if k not in manifest:
                    manifest[k] = copy.deepcopy(v)

        markers_spilled = False
        encoded = _canonical_json_bytes(manifest)
        if len(marker_list) > MAX_INLINE_MARKERS or len(encoded) > MAX_MANIFEST_BYTES:
            if marker_list:
                sidecar_bytes = _canonical_json_bytes(marker_list)
                staged_sidecar = stage_and_store_blob(root, sidecar_bytes, "json", job_id=jid)
                manifest["markers"] = []
                manifest["markers_sidecar"] = {
                    "blob": staged_sidecar["blob"],
                    "ext": "json",
                    "count": len(marker_list),
                    "bytes": staged_sidecar["bytes"],
                }
                markers_spilled = True
                encoded = _canonical_json_bytes(manifest)

        if len(encoded) > MAX_MANIFEST_BYTES:
            raise MediaBusError(
                "media.manifest_too_large",
                f"Manifest is {len(encoded)} bytes, exceeding {MAX_MANIFEST_BYTES} byte limit",
            )

        manifest_hash = hashlib.sha256(encoded).hexdigest()
        mpath = manifest_path(root, manifest_hash)
        if mpath.exists():
            # Verify existing immutable manifest matches exact hash.
            _read_manifest_file(mpath, expected_hash=manifest_hash)
        else:
            _atomic_write_bytes(tmp_dir, mpath, encoded)

        if register:
            register_ref(root, aid, pid, manifest_hash)

        return {
            "ok": True,
            "bus_ref": make_bus_ref(manifest_hash),
            "manifest_hash": manifest_hash,
            "item_count": len(stored_items),
            "marker_count": len(marker_list),
            "markers_spilled": markers_spilled,
            "output_use": resolved_output_use,
            "deduplicated_blobs": deduplicated_blobs,
            "manifest_bytes": len(encoded),
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def resolve(
    bus_root: Path | str,
    bus_ref: str,
    *,
    verify_blobs: bool = False,
    load_markers: bool = False,
) -> dict:
    """Resolve a bus_ref ('rmm:<sha256>') into its validated manifest and local blob paths."""
    root = _check_bus_root(bus_root)
    mhash = parse_bus_ref(bus_ref)
    mpath = manifest_path(root, mhash)
    if not mpath.is_file():
        raise MediaBusError("media.manifest_not_found", f"Manifest not found for {bus_ref}")
    manifest = _read_manifest_file(mpath, expected_hash=mhash)

    resolved_items: list[dict] = []
    for item in manifest.get("items") or []:
        b_hash = _validate_hex64(item.get("blob"), "item.blob")
        b_ext = validate_safe_ext(item.get("ext"))
        b_path = blob_path(root, b_hash, b_ext)
        check_no_links_or_hardlinks(b_path, allow_missing=False, check_hardlink=True, label="blob")
        if verify_blobs:
            actual = _hash_file_and_evict(b_path)
            if actual != b_hash:
                raise MediaBusError("media.blob_corrupt", f"Blob {b_hash} checksum mismatch")
        resolved_items.append({**item, "resolved_path": b_path})

    timeline_path: Path | None = None
    tl = manifest.get("timeline")
    if isinstance(tl, dict) and tl.get("blob"):
        tl_ext = validate_safe_ext(tl.get("ext") or tl.get("format") or "otio")
        tl_hash = _validate_hex64(tl["blob"], "timeline.blob")
        tpath = blob_path(root, tl_hash, tl_ext)
        check_no_links_or_hardlinks(tpath, allow_missing=False, check_hardlink=True, label="timeline_blob")
        if verify_blobs and _hash_file_and_evict(tpath) != tl_hash:
            raise MediaBusError("media.blob_corrupt", f"Timeline blob {tl_hash} checksum mismatch")
        timeline_path = tpath

    markers = list(manifest.get("markers") or [])
    sidecar = manifest.get("markers_sidecar")
    if load_markers and isinstance(sidecar, dict) and sidecar.get("blob"):
        shash = _validate_hex64(sidecar["blob"], "markers_sidecar.blob")
        sext = validate_safe_ext(sidecar.get("ext") or "json")
        spath = blob_path(root, shash, sext)
        check_no_links_or_hardlinks(spath, allow_missing=False, check_hardlink=True, label="markers_sidecar")
        raw = spath.read_bytes()
        if verify_blobs and hashlib.sha256(raw).hexdigest() != shash:
            raise MediaBusError("media.blob_corrupt", f"Markers sidecar {shash} checksum mismatch")
        loaded_markers = json.loads(raw.decode("utf-8"))
        if isinstance(loaded_markers, list):
            markers = loaded_markers

    return {
        "bus_ref": make_bus_ref(mhash),
        "manifest_hash": mhash,
        "manifest": manifest,
        "items": resolved_items,
        "timeline_path": timeline_path,
        "markers": markers,
    }


def list_manifests(
    bus_root: Path | str,
    *,
    app_id: str | None = None,
    project_id: str | None = None,
    kind: str | None = None,
    output_use: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """List published manifests on the bus (returns bus_ref summaries, never file paths)."""
    root = _check_bus_root(bus_root)
    mdir = root / "manifests"
    if not mdir.is_dir():
        return {"ok": True, "manifests": [], "total": 0, "next_offset": 0}
    check_no_links_or_hardlinks(mdir, allow_missing=False, check_hardlink=False, label="manifests_dir")

    records: list[tuple[float, str, dict]] = []
    with os.scandir(mdir) as it:
        for entry in it:
            if not entry.name.endswith(".json"):
                continue
            stem = entry.name[:-5]
            if not _HEX64_RE.fullmatch(stem):
                continue
            epath = Path(entry.path)
            try:
                doc = _read_manifest_file(epath, expected_hash=stem)
                mtime = entry.stat(follow_symlinks=False).st_mtime
            except (MediaBusError, OSError):
                continue
            prod = doc.get("producer") or {}
            lic = doc.get("license") or {}
            if app_id is not None and prod.get("app_id") != app_id:
                continue
            if project_id is not None and prod.get("project_id") != project_id:
                continue
            if kind is not None and doc.get("kind") != kind:
                continue
            if output_use is not None and lic.get("output_use") != normalize_output_use(output_use):
                continue
            sidecar = doc.get("markers_sidecar") or {}
            marker_count = (
                int(sidecar.get("count", 0))
                if sidecar.get("blob")
                else len(doc.get("markers") or [])
            )
            summary = {
                "bus_ref": make_bus_ref(stem),
                "manifest_hash": stem,
                "producer": prod,
                "kind": doc.get("kind"),
                "title": doc.get("title"),
                "item_count": len(doc.get("items") or []),
                "marker_count": marker_count,
                "output_use": lic.get("output_use", "unknown"),
                "parents": list((doc.get("provenance") or {}).get("parents") or []),
            }
            records.append((mtime, stem, summary))

    records.sort(key=lambda r: (-r[0], r[1]))
    total = len(records)
    off = max(0, int(offset))
    lim = max(1, min(200, int(limit)))
    page = [r[2] for r in records[off : off + lim]]
    return {
        "ok": True,
        "manifests": page,
        "total": total,
        "next_offset": min(total, off + len(page)),
    }


def _collect_manifest_blobs(doc: dict) -> set[str]:
    blobs: set[str] = set()
    for item in doc.get("items") or []:
        if isinstance(item, dict) and isinstance(item.get("blob"), str) and _HEX64_RE.fullmatch(item["blob"]):
            blobs.add(item["blob"])
    tl = doc.get("timeline")
    if isinstance(tl, dict) and isinstance(tl.get("blob"), str) and _HEX64_RE.fullmatch(tl["blob"]):
        blobs.add(tl["blob"])
    sidecar = doc.get("markers_sidecar")
    if isinstance(sidecar, dict) and isinstance(sidecar.get("blob"), str) and _HEX64_RE.fullmatch(sidecar["blob"]):
        blobs.add(sidecar["blob"])
    qual = doc.get("quality")
    if isinstance(qual, dict) and isinstance(qual.get("report"), str) and _HEX64_RE.fullmatch(qual["report"]):
        blobs.add(qual["report"])
    return blobs


def gc(
    bus_root: Path | str,
    *,
    dry_run: bool = True,
    min_age_seconds: float = DEFAULT_GC_MIN_AGE_SECONDS,
    prune_tmp_age_seconds: float = TMP_STALE_AGE_SECONDS,
    now: float | None = None,
) -> dict:
    """Garbage-collect unreferenced manifests/blobs older than min_age_seconds (dry_run=True by default)."""
    root = _check_bus_root(bus_root)
    now_ts = float(time.time() if now is None else now)
    cutoff = now_ts - max(0.0, float(min_age_seconds))
    tmp_cutoff = now_ts - max(0.0, float(prune_tmp_age_seconds))

    # 1. Gather root manifest references from refs/<app_id>/<project>.json.
    # FAIL CLOSED: abort GC immediately on ANY corrupt or unreadable ref file!
    live_manifests: set[str] = set()
    refs_dir = root / "refs"
    if refs_dir.is_dir():
        check_no_links_or_hardlinks(refs_dir, allow_missing=False, check_hardlink=False, label="refs_dir")
        with os.scandir(refs_dir) as app_it:
            for app_entry in app_it:
                if not app_entry.is_dir(follow_symlinks=False):
                    continue
                check_no_links_or_hardlinks(Path(app_entry.path), allow_missing=False, check_hardlink=False, label="ref_app")
                with os.scandir(app_entry.path) as proj_it:
                    for proj_entry in proj_it:
                        if not proj_entry.name.endswith(".json"):
                            continue
                        ppath = Path(proj_entry.path)
                        try:
                            data = _read_ref_file_strict(ppath)
                        except MediaBusError as exc:
                            raise MediaBusError(
                                "media.gc_aborted_corrupt_ref",
                                f"GC aborted: unreadable or corrupt ref file {ppath}: {exc}",
                            ) from exc
                        for h in data["manifests"]:
                            live_manifests.add(h)
                        if data.get("latest"):
                            live_manifests.add(data["latest"])

    # 2. Transitively follow provenance.parents so ancestor manifests & blobs are preserved.
    # FAIL CLOSED: abort GC immediately on ANY missing, unreadable, or corrupt live manifest!
    live_blobs: set[str] = set()
    visited: set[str] = set()
    queue = list(live_manifests)
    while queue:
        mhash = queue.pop()
        if mhash in visited:
            continue
        visited.add(mhash)
        mpath = manifest_path(root, mhash)
        if not mpath.is_file():
            raise MediaBusError(
                "media.gc_aborted_corrupt_manifest",
                f"GC aborted: referenced live manifest {mhash} is missing from disk",
            )
        try:
            doc = _read_manifest_file(mpath, expected_hash=mhash)
        except (MediaBusError, OSError) as exc:
            raise MediaBusError(
                "media.gc_aborted_corrupt_manifest",
                f"GC aborted: live manifest {mhash} is corrupt or unreadable: {exc}",
            ) from exc
        live_blobs.update(_collect_manifest_blobs(doc))
        for parent in (doc.get("provenance") or {}).get("parents") or []:
            if isinstance(parent, str) and _HEX64_RE.fullmatch(parent) and parent not in visited:
                live_manifests.add(parent)
                queue.append(parent)

    # Also protect blobs belonging to unreferenced manifests that are TOO NEW to delete
    candidate_manifests: list[tuple[str, Path, int]] = []
    mdir = root / "manifests"
    if mdir.is_dir():
        check_no_links_or_hardlinks(mdir, allow_missing=False, check_hardlink=False, label="manifests_dir")
        with os.scandir(mdir) as m_it:
            for entry in m_it:
                if not entry.name.endswith(".json"):
                    continue
                stem = entry.name[:-5]
                if not _HEX64_RE.fullmatch(stem):
                    continue
                epath = Path(entry.path)
                info = entry.stat(follow_symlinks=False)
                if stem in live_manifests:
                    continue
                if info.st_mtime < cutoff:
                    candidate_manifests.append((stem, epath, info.st_size))
                else:
                    # Manifest is still within grace window; retain its blobs too, and abort if unreadable!
                    try:
                        doc = _read_manifest_file(epath, expected_hash=stem)
                    except (MediaBusError, OSError) as exc:
                        raise MediaBusError(
                            "media.gc_aborted_corrupt_manifest",
                            f"GC aborted: recent manifest {stem} is corrupt or unreadable: {exc}",
                        ) from exc
                    live_blobs.update(_collect_manifest_blobs(doc))

    # 3. Scan blobs/<aa>/<sha256>.<ext>
    candidate_blobs: list[tuple[str, Path, int]] = []
    kept_blobs = 0
    bdir = root / "blobs"
    if bdir.is_dir():
        check_no_links_or_hardlinks(bdir, allow_missing=False, check_hardlink=False, label="blobs_dir")
        with os.scandir(bdir) as b_it:
            for shard in b_it:
                if not shard.is_dir(follow_symlinks=False):
                    continue
                check_no_links_or_hardlinks(Path(shard.path), allow_missing=False, check_hardlink=False, label="blob_shard")
                with os.scandir(shard.path) as s_it:
                    for entry in s_it:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        bhash = entry.name.split(".", 1)[0]
                        if not _HEX64_RE.fullmatch(bhash):
                            continue
                        info = entry.stat(follow_symlinks=False)
                        if bhash in live_blobs:
                            kept_blobs += 1
                            continue
                        if info.st_mtime < cutoff:
                            candidate_blobs.append((bhash, Path(entry.path), info.st_size))
                        else:
                            kept_blobs += 1

    # 4. Scan stale tmp/<job_id>/
    stale_tmp: list[Path] = []
    tdir = root / "tmp"
    if tdir.is_dir():
        check_no_links_or_hardlinks(tdir, allow_missing=False, check_hardlink=False, label="tmp_dir")
        with os.scandir(tdir) as t_it:
            for entry in t_it:
                info = entry.stat(follow_symlinks=False)
                if info.st_mtime < tmp_cutoff:
                    stale_tmp.append(Path(entry.path))

    deleted_manifests = 0
    deleted_blobs = 0
    deleted_bytes = 0
    stale_tmp_removed = 0

    if not dry_run:
        for _stem, mpath, msize in candidate_manifests:
            check_no_links_or_hardlinks(mpath, allow_missing=True, check_hardlink=True, label="gc_manifest")
            if mpath.exists():
                mpath.unlink()
                deleted_manifests += 1
                deleted_bytes += msize
        for _bhash, bpath, bsize in candidate_blobs:
            check_no_links_or_hardlinks(bpath, allow_missing=True, check_hardlink=True, label="gc_blob")
            if bpath.exists():
                bpath.unlink()
                deleted_blobs += 1
                deleted_bytes += bsize
        for tp in stale_tmp:
            check_no_links_or_hardlinks(tp, allow_missing=True, check_hardlink=False, label="gc_tmp")
            if tp.is_dir():
                shutil.rmtree(tp, ignore_errors=True)
                stale_tmp_removed += 1
            elif tp.exists():
                tp.unlink(missing_ok=True)
                stale_tmp_removed += 1

    reclaimable_bytes = sum(x[2] for x in candidate_manifests) + sum(x[2] for x in candidate_blobs)
    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "kept_manifests": len(live_manifests),
        "kept_blobs": kept_blobs,
        "candidate_manifests": len(candidate_manifests),
        "candidate_blobs": len(candidate_blobs),
        "candidate_stale_tmp": len(stale_tmp),
        "reclaimable_bytes": reclaimable_bytes,
        "deleted_manifests": deleted_manifests,
        "deleted_blobs": deleted_blobs,
        "deleted_bytes": deleted_bytes,
        "stale_tmp_removed": stale_tmp_removed,
    }
