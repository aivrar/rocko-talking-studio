"""Modular talking-head engine adapters and shared progress parser."""
from __future__ import annotations

from pathlib import Path
import re

from . import hallo3, liveportrait, musetalk

__all__ = [
    "ENGINE_NAMES",
    "engine_catalog_status",
    "engine_output_use",
    "hallo3",
    "liveportrait",
    "musetalk",
    "parse_engine_progress",
]

ENGINE_NAMES = ("compositor", "musetalk", "liveportrait", "hallo3")

_TQDM_PCT_RE = re.compile(r"(?:^|\s)(\d{1,3})%\|")
_PROGRESS_TAG_RE = re.compile(r"\[progress\s+(\d{1,3})%?(?:\s+([^\]]+))?\]", re.IGNORECASE)
_FRACTION_RE = re.compile(
    r"(?:frame|step|batch|clip|turn|it)\s*[:=#]?\s*(\d+)\s*/\s*(\d+)",
    re.IGNORECASE,
)
_FFMPEG_OUT_TIME_US_RE = re.compile(r"out_time_us\s*=\s*(\d+)")
_FFMPEG_TIME_RE = re.compile(r"time=(\d{2}):(\d{2}):(\d{2}(?:\.\d+)?)")
_STAGE_HINTS: tuple[tuple[str, str], ...] = (
    ("extracting audio", "extracting audio features"),
    ("audio feature", "extracting audio features"),
    ("preprocessing", "preprocessing portrait"),
    ("detecting face", "detecting face landmarks"),
    ("generating frames", "generating lip-sync frames"),
    ("inference", "running inference"),
    ("blending", "blending facial region"),
    ("combining", "muxing audio and video"),
    ("muxing", "muxing audio and video"),
    ("writing video", "encoding output video"),
)


def parse_engine_progress(
    line: str,
    *,
    total_duration_s: float | None = None,
) -> tuple[int | None, str | None]:
    """Parse genuine progress percentage (0..99) and optional stage message from engine output.

    Returns ``(None, None)`` when a line carries no progress signal — callers must NEVER
    invent fake percentages from elapsed wall-clock time.
    """
    if not isinstance(line, str) or not line.strip():
        return None, None
    clean = line.strip()

    m_tag = _PROGRESS_TAG_RE.search(clean)
    if m_tag:
        pct = max(0, min(99, int(m_tag.group(1))))
        msg = (m_tag.group(2) or "").strip() or None
        return pct, msg

    m_tqdm = _TQDM_PCT_RE.search(clean)
    if m_tqdm:
        pct = max(0, min(99, int(m_tqdm.group(1))))
        prefix = clean[: m_tqdm.start()].strip().rstrip(":").strip()
        msg = prefix[-80:] if prefix else None
        return pct, msg

    m_frac = _FRACTION_RE.search(clean)
    if m_frac:
        cur = int(m_frac.group(1))
        tot = int(m_frac.group(2))
        if tot > 0 and 0 <= cur <= tot:
            pct = max(1, min(99, int(round((cur / float(tot)) * 95.0))))
            return pct, f"{cur}/{tot}"

    if total_duration_s and total_duration_s > 0:
        m_us = _FFMPEG_OUT_TIME_US_RE.search(clean)
        if m_us:
            secs = int(m_us.group(1)) / 1_000_000.0
            pct = max(1, min(99, int(round((secs / float(total_duration_s)) * 98.0))))
            return pct, f"{secs:.2f}s / {total_duration_s:.2f}s"
        m_hms = _FFMPEG_TIME_RE.search(clean)
        if m_hms:
            secs = int(m_hms.group(1)) * 3600 + int(m_hms.group(2)) * 60 + float(m_hms.group(3))
            pct = max(1, min(99, int(round((secs / float(total_duration_s)) * 98.0))))
            return pct, f"{secs:.2f}s / {total_duration_s:.2f}s"

    low = clean.lower()
    for token, label in _STAGE_HINTS:
        if token in low:
            return None, label
    return None, None


def engine_output_use(engine_name: str) -> tuple[str, list[str]]:
    """Return ``(output_use, license_sources)`` for a talking engine."""
    name = str(engine_name or "compositor").strip().lower()
    if name in ("compositor", "auto", "ffmpeg"):
        return "commercial", ["MIT (rocko-talking-studio compositor)"]
    if name in ("musetalk", "musetalk-1.5"):
        return "commercial", ["MIT (TMElyralab/MuseTalk)"]
    if name in ("liveportrait", "combined"):
        return "noncommercial", ["MIT (LivePortrait code)", "InsightFace-Non-Commercial (weights)"]
    if name == "hallo3":
        return "unknown", ["UNVERIFIED (Hallo3 weights — review required)"]
    return "unknown", [f"UNVERIFIED ({name})"]


def engine_catalog_status(app: Path) -> dict[str, dict]:
    """Return honest availability, CLI verification, and license posture for all talking engines."""
    return {
        "compositor": {
            "engine": "compositor",
            "ready": True,
            "zero_pack": True,
            "cli_verified": True,
            "output_use": "commercial",
            "tier": "cpu",
            "summary": "Zero-pack FFmpeg multi-speaker layout compositor (single/split/pip/over_shoulder/cutaway).",
        },
        "musetalk": musetalk.status(app),
        "liveportrait": liveportrait.status(app),
        "hallo3": hallo3.status(app),
    }
