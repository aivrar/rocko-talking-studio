"""Pure-stdlib OpenTimelineIO (.otio) reader, writer, and exact rational timebase engine.

Zero third-party dependencies (Python 3.11+ stdlib only). Supports:
- ``Timeline.1``, ``Stack.1``, ``Track.1``, ``Clip.2``, ``Gap.1``, ``Transition.1``,
  ``ExternalReference.1``, ``MissingReference.1``, ``LinearTimeWarp.1``, ``Marker.2``,
  ``RationalTime.1``, ``TimeRange.1``
- ``metadata.rocko`` for keyframes, grade, LUTs, ducking, exact rational rates, and bus refs
- Exact ``fractions.Fraction`` / integer frame math so 23.976 (24000/1001) and
  29.97 (30000/1001) have ZERO drift over multi-hour timelines
- Strict import security rejecting absolute paths, ``..``, ``C:``, ``/mnt/c``, UNC,
  URL schemes (``http://``, ``file://``, etc.), and reserved Windows names on
  ``target_url``, cleanly replacing unsafe references with ``MissingReference.1``
  marked for relink
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import re
import uuid

try:
    from . import rocko_media
except ImportError:
    import rocko_media

__all__ = [
    "MAX_OTIO_BYTES",
    "MAX_OTIO_DEPTH",
    "OTIOError",
    "RATE_23_976",
    "RATE_24",
    "RATE_25",
    "RATE_29_97",
    "RATE_30",
    "RATE_48",
    "RATE_48000",
    "RATE_50",
    "RATE_59_94",
    "RATE_60",
    "RationalRate",
    "RationalTime",
    "TimeRange",
    "collect_relink_references",
    "compute_clip_timeline_ranges",
    "compute_track_duration",
    "dumps_otio",
    "is_safe_target_url",
    "loads_otio",
    "make_clip",
    "make_external_reference",
    "make_gap",
    "make_linear_time_warp",
    "make_marker",
    "make_missing_reference",
    "make_stack",
    "make_timeline",
    "make_track",
    "make_transition",
    "read_otio",
    "sanitize_otio",
    "write_otio",
]

MAX_OTIO_BYTES = 32 * 1024 * 1024  # 32 MiB DoS cap
MAX_OTIO_DEPTH = 32

_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_KNOWN_NTSC_RATES: tuple[tuple[float, tuple[int, int]], ...] = (
    (24000.0 / 1001.0, (24000, 1001)),
    (30000.0 / 1001.0, (30000, 1001)),
    (60000.0 / 1001.0, (60000, 1001)),
    (120000.0 / 1001.0, (120000, 1001)),
)


class OTIOError(ValueError):
    """Structured error raised on invalid or unsafe OTIO documents."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = str(code)


# ---------------------------------------------------------------------------
# Exact Rational Timebase Arithmetic (Zero Drift Over Hours)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RationalRate:
    """Exact positive rational frame/sample rate ``num / den``."""

    num: int
    den: int = 1

    def __post_init__(self) -> None:
        if type(self.num) is not int or type(self.den) is not int:
            raise OTIOError("otio.bad_rate", "RationalRate num and den must be integers")
        if self.num <= 0 or self.den <= 0:
            raise OTIOError("otio.bad_rate", "RationalRate num and den must be positive")
        g = math.gcd(self.num, self.den)
        if g > 1:
            object.__setattr__(self, "num", self.num // g)
            object.__setattr__(self, "den", self.den // g)

    def as_fraction(self) -> Fraction:
        return Fraction(self.num, self.den)

    def as_float(self) -> float:
        return self.num / self.den

    def to_dict(self) -> dict[str, int]:
        return {"num": self.num, "den": self.den}

    @classmethod
    def from_any(cls, val: object) -> RationalRate:
        if isinstance(val, cls):
            return val
        if isinstance(val, Fraction):
            if val <= 0:
                raise OTIOError("otio.bad_rate", "Rate must be positive")
            return cls(val.numerator, val.denominator)
        if isinstance(val, dict):
            return cls(int(val["num"]), int(val.get("den", 1)))
        if isinstance(val, str):
            text = val.strip()
            if "/" in text:
                a, b = text.split("/", 1)
                return cls(int(a), int(b))
            val = float(text)
        if isinstance(val, int) and not isinstance(val, bool):
            return cls(val, 1)
        if isinstance(val, float):
            if not math.isfinite(val) or val <= 0:
                raise OTIOError("otio.bad_rate", f"Invalid float rate {val!r}")
            # Snap known NTSC drop-frame / pulldown rates cleanly
            for approx, (n, d) in _KNOWN_NTSC_RATES:
                if abs(val - approx) <= 0.005:
                    return cls(n, d)
            nearest = round(val)
            if abs(val - nearest) <= 1e-6 and nearest > 0:
                return cls(int(nearest), 1)
            frac = Fraction(val).limit_denominator(100000)
            return cls(frac.numerator, frac.denominator)
        raise OTIOError("otio.bad_rate", f"Unsupported rate value {val!r}")


RATE_23_976 = RationalRate(24000, 1001)
RATE_24 = RationalRate(24, 1)
RATE_25 = RationalRate(25, 1)
RATE_29_97 = RationalRate(30000, 1001)
RATE_30 = RationalRate(30, 1)
RATE_48 = RationalRate(48, 1)
RATE_50 = RationalRate(50, 1)
RATE_59_94 = RationalRate(60000, 1001)
RATE_60 = RationalRate(60, 1)
RATE_48000 = RationalRate(48000, 1)


@dataclass(frozen=True)
class RationalTime:
    """Exact rational time represented as ``value`` ticks at ``rate`` ticks/second."""

    value: int | Fraction
    rate: RationalRate

    def __post_init__(self) -> None:
        if isinstance(self.value, bool):
            raise OTIOError("otio.bad_time", "RationalTime value cannot be bool")
        if isinstance(self.value, float):
            if not math.isfinite(self.value):
                raise OTIOError("otio.bad_time", "RationalTime value must be finite")
            nearest = round(self.value)
            if abs(self.value - nearest) <= 1e-9:
                object.__setattr__(self, "value", int(nearest))
            else:
                object.__setattr__(self, "value", Fraction(self.value).limit_denominator(1_000_000))
        elif isinstance(self.value, Fraction):
            if self.value.denominator == 1:
                object.__setattr__(self, "value", int(self.value.numerator))
        elif not isinstance(self.value, int):
            raise OTIOError("otio.bad_time", f"Unsupported RationalTime value {self.value!r}")
        if not isinstance(self.rate, RationalRate):
            object.__setattr__(self, "rate", RationalRate.from_any(self.rate))

    def to_seconds_fraction(self) -> Fraction:
        return Fraction(self.value) / self.rate.as_fraction()

    def to_seconds(self) -> float:
        return float(self.to_seconds_fraction())

    def rescaled_to(self, new_rate: RationalRate) -> RationalTime:
        nr = RationalRate.from_any(new_rate)
        if nr == self.rate:
            return self
        new_val = self.to_seconds_fraction() * nr.as_fraction()
        return RationalTime(new_val, nr)

    def rescaled_frames(self, new_rate: RationalRate, *, rounding: str = "nearest") -> int:
        rt = self.rescaled_to(new_rate)
        f = Fraction(rt.value)
        if rounding == "floor":
            return math.floor(f)
        if rounding == "ceil":
            return math.ceil(f)
        return int(round(f))

    def __add__(self, other: RationalTime) -> RationalTime:
        if not isinstance(other, RationalTime):
            return NotImplemented
        if self.rate == other.rate:
            return RationalTime(self.value + other.value, self.rate)
        other_scaled = other.rescaled_to(self.rate)
        return RationalTime(self.value + other_scaled.value, self.rate)

    def __sub__(self, other: RationalTime) -> RationalTime:
        if not isinstance(other, RationalTime):
            return NotImplemented
        if self.rate == other.rate:
            return RationalTime(self.value - other.value, self.rate)
        other_scaled = other.rescaled_to(self.rate)
        return RationalTime(self.value - other_scaled.value, self.rate)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, RationalTime):
            return NotImplemented
        return self.to_seconds_fraction() == other.to_seconds_fraction()

    def __lt__(self, other: RationalTime) -> bool:
        if not isinstance(other, RationalTime):
            return NotImplemented
        return self.to_seconds_fraction() < other.to_seconds_fraction()

    def __le__(self, other: RationalTime) -> bool:
        if not isinstance(other, RationalTime):
            return NotImplemented
        return self.to_seconds_fraction() <= other.to_seconds_fraction()

    def to_otio(self) -> dict:
        val = int(self.value) if isinstance(self.value, int) else float(self.value)
        return {
            "OTIO_SCHEMA": "RationalTime.1",
            "rate": self.rate.as_float(),
            "value": float(val),
        }

    @classmethod
    def from_otio(cls, data: dict, *, rational_rate: RationalRate | None = None) -> RationalTime:
        if not isinstance(data, dict) or data.get("OTIO_SCHEMA") != "RationalTime.1":
            raise OTIOError("otio.bad_schema", "Expected RationalTime.1")
        rate = rational_rate if rational_rate is not None else RationalRate.from_any(data["rate"])
        raw_val = data["value"]
        if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
            return cls(raw_val, rate)
        raise OTIOError("otio.bad_time", f"Invalid RationalTime value {raw_val!r}")


@dataclass(frozen=True)
class TimeRange:
    """Exact rational half-open time range ``[start_time, start_time + duration)``."""

    start_time: RationalTime
    duration: RationalTime

    def end_time_exclusive(self) -> RationalTime:
        return self.start_time + self.duration

    def to_otio(self) -> dict:
        return {
            "OTIO_SCHEMA": "TimeRange.1",
            "start_time": self.start_time.to_otio(),
            "duration": self.duration.to_otio(),
        }

    @classmethod
    def from_otio(cls, data: dict, *, rational_rate: RationalRate | None = None) -> TimeRange:
        if not isinstance(data, dict) or data.get("OTIO_SCHEMA") != "TimeRange.1":
            raise OTIOError("otio.bad_schema", "Expected TimeRange.1")
        st = RationalTime.from_otio(data["start_time"], rational_rate=rational_rate)
        dur = RationalTime.from_otio(data["duration"], rational_rate=rational_rate)
        return cls(st, dur)


# ---------------------------------------------------------------------------
# Strict target_url Security Validation
# ---------------------------------------------------------------------------


def is_safe_target_url(target_url: object) -> tuple[bool, str | None]:
    """Validate an OTIO ExternalReference.1 target_url.

    Accepts ONLY clean forward-slash relative paths without traversal, URL schemes,
    drive letters, C:, /mnt/c, UNC paths, NUL bytes, or Windows reserved names.
    """
    if not isinstance(target_url, str) or not target_url.strip():
        return False, "empty_or_non_string"
    if target_url != target_url.strip():
        return False, "leading_or_trailing_whitespace"
    raw = target_url
    if "\x00" in raw:
        return False, "null_byte"
    if raw.startswith(("\\\\", "//")):
        return False, "unc_path"
    if raw.startswith("/"):
        low = raw.lower()
        if low == "/mnt/c" or low.startswith("/mnt/c/"):
            return False, "mnt_c_path"
        return False, "absolute_posix_path"
    if _WIN_DRIVE_RE.match(raw):
        if raw[0].lower() == "c":
            return False, "c_drive_path"
        return False, "windows_drive_path"
    if _URL_SCHEME_RE.match(raw):
        return False, "url_scheme_forbidden"
    if "\\" in raw:
        return False, "backslash_forbidden"
    if ":" in raw:
        return False, "colon_forbidden"

    segments = raw.split("/")
    for seg in segments:
        if seg in ("", ".", ".."):
            return False, "path_traversal_or_empty_segment"
        if seg.endswith((" ", ".")):
            return False, "trailing_dot_or_space"
        if rocko_media.is_reserved_windows_name(seg):
            return False, "reserved_windows_name"
    return True, None


# ---------------------------------------------------------------------------
# OTIO Schema Constructors
# ---------------------------------------------------------------------------


def _merge_rocko_meta(metadata: dict | None, rocko: dict | None) -> dict:
    meta = copy.deepcopy(metadata) if isinstance(metadata, dict) else {}
    if rocko:
        existing = meta.get("rocko")
        merged = copy.deepcopy(existing) if isinstance(existing, dict) else {}
        merged.update(copy.deepcopy(rocko))
        meta["rocko"] = merged
    return meta


def make_external_reference(
    target_url: str,
    *,
    available_range: TimeRange | None = None,
    name: str = "",
    bus_ref: str | None = None,
    metadata: dict | None = None,
) -> dict:
    """Build ExternalReference.1 after validating target_url safety."""
    ok, reason = is_safe_target_url(target_url)
    if not ok:
        raise OTIOError("otio.unsafe_target_url", f"Unsafe target_url {target_url!r}: {reason}")
    rocko: dict = {}
    if bus_ref is not None:
        rocko_media.parse_bus_ref(bus_ref)
        rocko["bus_ref"] = bus_ref
    if available_range is not None:
        rocko["rate_rational"] = available_range.duration.rate.to_dict()
    return {
        "OTIO_SCHEMA": "ExternalReference.1",
        "name": rocko_media.sanitize_text(name, 256),
        "target_url": target_url.strip(),
        "available_range": available_range.to_otio() if available_range is not None else None,
        "available_image_bounds": None,
        "metadata": _merge_rocko_meta(metadata, rocko),
    }


def make_missing_reference(
    *,
    name: str = "",
    available_range: TimeRange | None = None,
    relink_reason: str | None = None,
    original_hint: str | None = None,
    metadata: dict | None = None,
) -> dict:
    """Build MissingReference.1 (also used when an unsafe target_url is quarantined for relink)."""
    rocko: dict = {}
    if relink_reason:
        rocko["relink"] = {
            "needs_relink": True,
            "reason": str(relink_reason),
            "original_redacted": rocko_media.sanitize_text(original_hint or "", 160),
        }
    return {
        "OTIO_SCHEMA": "MissingReference.1",
        "name": rocko_media.sanitize_text(name, 256),
        "available_range": available_range.to_otio() if available_range is not None else None,
        "available_image_bounds": None,
        "metadata": _merge_rocko_meta(metadata, rocko),
    }


def make_linear_time_warp(
    time_scalar: float,
    *,
    name: str = "Speed",
    metadata: dict | None = None,
) -> dict:
    if not isinstance(time_scalar, (int, float)) or not math.isfinite(time_scalar) or time_scalar == 0:
        raise OTIOError("otio.bad_time_scalar", "time_scalar must be a finite non-zero number")
    return {
        "OTIO_SCHEMA": "LinearTimeWarp.1",
        "name": rocko_media.sanitize_text(name, 128),
        "effect_name": "LinearTimeWarp",
        "time_scalar": float(time_scalar),
        "metadata": copy.deepcopy(metadata) if isinstance(metadata, dict) else {},
    }


def make_marker(
    name: str,
    marked_range: TimeRange,
    *,
    color: str = "GREEN",
    comment: str = "",
    kind: str | None = None,
    strength: float | None = None,
    metadata: dict | None = None,
) -> dict:
    rocko: dict = {"rate_rational": marked_range.start_time.rate.to_dict()}
    if kind is not None:
        rocko["kind"] = rocko_media.sanitize_text(kind, 64)
    if strength is not None:
        rocko["strength"] = float(strength)
    return {
        "OTIO_SCHEMA": "Marker.2",
        "name": rocko_media.sanitize_text(name, 256),
        "marked_range": marked_range.to_otio(),
        "color": rocko_media.sanitize_text(color, 32).upper() or "GREEN",
        "comment": rocko_media.sanitize_text(comment, 1024),
        "metadata": _merge_rocko_meta(metadata, rocko),
    }


def make_clip(
    name: str,
    source_range: TimeRange,
    media_reference: dict | None = None,
    *,
    effects: list[dict] | None = None,
    markers: list[dict] | None = None,
    enabled: bool = True,
    keyframes: dict | None = None,
    grade: dict | None = None,
    lut: str | None = None,
    ducking: dict | None = None,
    bus_ref: str | None = None,
    metadata: dict | None = None,
) -> dict:
    """Build OTIO ``Clip.2`` with ``media_references`` and ``metadata.rocko``."""
    ref = copy.deepcopy(media_reference) if media_reference is not None else make_missing_reference(name=name)
    rocko: dict = {
        "rate_rational": source_range.duration.rate.to_dict(),
        "source_range_exact": {
            "start": int(source_range.start_time.value)
            if isinstance(source_range.start_time.value, int)
            else str(source_range.start_time.value),
            "start_rate": source_range.start_time.rate.to_dict(),
            "duration": int(source_range.duration.value)
            if isinstance(source_range.duration.value, int)
            else str(source_range.duration.value),
            "duration_rate": source_range.duration.rate.to_dict(),
        },
    }
    if keyframes is not None:
        rocko["keyframes"] = keyframes
    if grade is not None:
        rocko["grade"] = grade
    if lut is not None:
        rocko["lut"] = lut
    if ducking is not None:
        rocko["ducking"] = ducking
    if bus_ref is not None:
        rocko_media.parse_bus_ref(bus_ref)
        rocko["bus_ref"] = bus_ref

    return {
        "OTIO_SCHEMA": "Clip.2",
        "name": rocko_media.sanitize_text(name, 256),
        "source_range": source_range.to_otio(),
        "effects": copy.deepcopy(effects) if effects else [],
        "markers": copy.deepcopy(markers) if markers else [],
        "enabled": bool(enabled),
        "active_media_reference_key": "DEFAULT_MEDIA",
        "media_references": {"DEFAULT_MEDIA": ref},
        "metadata": _merge_rocko_meta(metadata, rocko),
    }


def make_gap(
    source_range: TimeRange,
    *,
    name: str = "",
    effects: list[dict] | None = None,
    markers: list[dict] | None = None,
    enabled: bool = True,
    metadata: dict | None = None,
) -> dict:
    rocko = {
        "rate_rational": source_range.duration.rate.to_dict(),
        "source_range_exact": {
            "start": int(source_range.start_time.value)
            if isinstance(source_range.start_time.value, int)
            else str(source_range.start_time.value),
            "start_rate": source_range.start_time.rate.to_dict(),
            "duration": int(source_range.duration.value)
            if isinstance(source_range.duration.value, int)
            else str(source_range.duration.value),
            "duration_rate": source_range.duration.rate.to_dict(),
        },
    }
    return {
        "OTIO_SCHEMA": "Gap.1",
        "name": rocko_media.sanitize_text(name, 256),
        "source_range": source_range.to_otio(),
        "effects": copy.deepcopy(effects) if effects else [],
        "markers": copy.deepcopy(markers) if markers else [],
        "enabled": bool(enabled),
        "metadata": _merge_rocko_meta(metadata, rocko),
    }


def make_transition(
    in_offset: RationalTime,
    out_offset: RationalTime,
    *,
    transition_type: str = "SMPTE_Dissolve",
    name: str = "",
    metadata: dict | None = None,
) -> dict:
    rocko = {
        "in_rate_rational": in_offset.rate.to_dict(),
        "out_rate_rational": out_offset.rate.to_dict(),
    }
    return {
        "OTIO_SCHEMA": "Transition.1",
        "name": rocko_media.sanitize_text(name, 256),
        "transition_type": rocko_media.sanitize_text(transition_type, 64) or "SMPTE_Dissolve",
        "in_offset": in_offset.to_otio(),
        "out_offset": out_offset.to_otio(),
        "metadata": _merge_rocko_meta(metadata, rocko),
    }


def make_track(
    name: str,
    *,
    kind: str = "Video",
    children: list[dict] | None = None,
    source_range: TimeRange | None = None,
    effects: list[dict] | None = None,
    markers: list[dict] | None = None,
    enabled: bool = True,
    ducking: dict | None = None,
    metadata: dict | None = None,
) -> dict:
    if kind not in ("Video", "Audio"):
        raise OTIOError("otio.bad_track_kind", f"Track kind must be 'Video' or 'Audio', got {kind!r}")
    rocko: dict = {}
    if ducking is not None:
        rocko["ducking"] = ducking
    return {
        "OTIO_SCHEMA": "Track.1",
        "name": rocko_media.sanitize_text(name, 256),
        "kind": kind,
        "source_range": source_range.to_otio() if source_range is not None else None,
        "effects": copy.deepcopy(effects) if effects else [],
        "markers": copy.deepcopy(markers) if markers else [],
        "enabled": bool(enabled),
        "children": copy.deepcopy(children) if children else [],
        "metadata": _merge_rocko_meta(metadata, rocko),
    }


def make_stack(
    *,
    name: str = "tracks",
    children: list[dict] | None = None,
    source_range: TimeRange | None = None,
    effects: list[dict] | None = None,
    markers: list[dict] | None = None,
    enabled: bool = True,
    metadata: dict | None = None,
) -> dict:
    return {
        "OTIO_SCHEMA": "Stack.1",
        "name": rocko_media.sanitize_text(name, 256),
        "source_range": source_range.to_otio() if source_range is not None else None,
        "effects": copy.deepcopy(effects) if effects else [],
        "markers": copy.deepcopy(markers) if markers else [],
        "enabled": bool(enabled),
        "children": copy.deepcopy(children) if children else [],
        "metadata": copy.deepcopy(metadata) if isinstance(metadata, dict) else {},
    }


def make_timeline(
    name: str,
    *,
    rate: RationalRate = RATE_24,
    global_start_time: RationalTime | None = None,
    tracks: list[dict] | None = None,
    bus_ref: str | None = None,
    metadata: dict | None = None,
) -> dict:
    """Build OTIO ``Timeline.1`` with ``Stack.1`` tracks and exact rational rate in ``metadata.rocko``."""
    rr = RationalRate.from_any(rate)
    gst = global_start_time if global_start_time is not None else RationalTime(0, rr)
    rocko: dict = {"rate_rational": rr.to_dict()}
    if bus_ref is not None:
        rocko_media.parse_bus_ref(bus_ref)
        rocko["bus_ref"] = bus_ref
    return {
        "OTIO_SCHEMA": "Timeline.1",
        "name": rocko_media.sanitize_text(name, 256),
        "global_start_time": gst.to_otio(),
        "tracks": make_stack(name="tracks", children=tracks or []),
        "metadata": _merge_rocko_meta(metadata, rocko),
    }


# ---------------------------------------------------------------------------
# Import Sanitization, Reader & Writer
# ---------------------------------------------------------------------------


def _check_depth(obj: object, depth: int = 0) -> None:
    if depth > MAX_OTIO_DEPTH:
        raise OTIOError("otio.too_deep", f"OTIO nesting exceeds limit ({MAX_OTIO_DEPTH})")
    if isinstance(obj, dict):
        for v in obj.values():
            _check_depth(v, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _check_depth(item, depth + 1)


def _quarantine_ref(
    ref: dict | object,
    path_hint: str,
    reason: str,
    original_hint: object,
    relink_items: list[dict],
) -> dict:
    redacted = rocko_media.sanitize_text(original_hint, 160)
    orig_name = rocko_media.sanitize_text(ref.get("name") or "", 256) if isinstance(ref, dict) else ""
    orig_schema = rocko_media.sanitize_text(ref.get("OTIO_SCHEMA") or "", 64) if isinstance(ref, dict) else type(ref).__name__
    relink_items.append(
        {
            "location": path_hint,
            "name": orig_name[:128],
            "reason": reason,
            "original_schema": orig_schema,
            "original_redacted": redacted,
        }
    )
    avail = copy.deepcopy(ref.get("available_range")) if isinstance(ref, dict) else None
    bounds = copy.deepcopy(ref.get("available_image_bounds")) if isinstance(ref, dict) else None
    raw_meta = ref.get("metadata") if isinstance(ref, dict) else None
    out_meta = copy.deepcopy(raw_meta) if isinstance(raw_meta, dict) else {}
    rocko_sub = out_meta.get("rocko") if isinstance(out_meta.get("rocko"), dict) else {}
    rocko_sub["relink"] = {
        "needs_relink": True,
        "reason": reason,
        "original_schema": orig_schema,
        "original_redacted": redacted,
    }
    out_meta["rocko"] = rocko_sub
    return {
        "OTIO_SCHEMA": "MissingReference.1",
        "name": orig_name,
        "available_range": avail,
        "available_image_bounds": bounds,
        "metadata": out_meta,
    }


def _sanitize_media_ref(ref: object, path_hint: str, relink_items: list[dict]) -> dict:
    """Allow ONLY validated ExternalReference.1 and MissingReference.1; quarantine everything else."""
    if not isinstance(ref, dict):
        return _quarantine_ref(ref, path_hint, "non_dict_media_reference", repr(ref), relink_items)
    schema = ref.get("OTIO_SCHEMA")
    if schema == "MissingReference.1":
        return copy.deepcopy(ref)
    if schema == "ExternalReference.1":
        raw_url = ref.get("target_url")
        ok, reason = is_safe_target_url(raw_url)
        if not ok:
            return _quarantine_ref(ref, path_hint, str(reason), raw_url, relink_items)
        clean = copy.deepcopy(ref)
        clean["target_url"] = str(raw_url)
        return clean
    # Quarantine EVERY other reference schema (ImageSequenceReference.1, GeneratorReference.1, unknown, etc.)
    hint = (
        ref.get("target_url_base")
        or ref.get("target_url")
        or ref.get("name_prefix")
        or schema
        or "unknown"
    )
    return _quarantine_ref(ref, path_hint, f"unsupported_reference_schema:{schema}", hint, relink_items)


def _sanitize_node(node: object, location: str, relink_items: list[dict]) -> object:
    if not isinstance(node, dict):
        return node
    out = copy.deepcopy(node)
    schema = out.get("OTIO_SCHEMA")
    if isinstance(schema, str) and schema.endswith("Reference.1") and schema != "MissingReference.1":
        return _sanitize_media_ref(out, location, relink_items)
    if schema in ("Clip.2", "Clip.1"):
        clip_name = rocko_media.sanitize_text(out.get("name") or "clip", 64)
        if isinstance(out.get("media_references"), dict):
            sanitized_refs = {}
            for key, mref in out["media_references"].items():
                sanitized_refs[key] = _sanitize_media_ref(
                    mref, f"{location}/{clip_name}[{key}]", relink_items
                )
            out["media_references"] = sanitized_refs
        if "media_reference" in out and out["media_reference"] is not None:
            out["media_reference"] = _sanitize_media_ref(
                out["media_reference"], f"{location}/{clip_name}", relink_items
            )
    if isinstance(out.get("tracks"), dict):
        out["tracks"] = _sanitize_node(out["tracks"], f"{location}/tracks", relink_items)
    if isinstance(out.get("children"), list):
        out["children"] = [
            _sanitize_node(child, f"{location}/children[{idx}]", relink_items)
            for idx, child in enumerate(out["children"])
        ]
    return out


def sanitize_otio(doc: dict) -> tuple[dict, list[dict]]:
    """Sanitize a parsed OTIO dict, quarantining unsafe ExternalReference target_urls for relink."""
    if not isinstance(doc, dict) or doc.get("OTIO_SCHEMA") != "Timeline.1":
        raise OTIOError("otio.bad_schema", "Root OTIO document must be a Timeline.1 object")
    _check_depth(doc)
    relink_items: list[dict] = []
    clean = _sanitize_node(doc, "timeline", relink_items)
    assert isinstance(clean, dict)
    if relink_items:
        meta = clean.setdefault("metadata", {})
        if not isinstance(meta, dict):
            meta = {}
            clean["metadata"] = meta
        rocko = meta.setdefault("rocko", {})
        if not isinstance(rocko, dict):
            rocko = {}
            meta["rocko"] = rocko
        rocko["relink_required"] = relink_items
    return clean, relink_items


def collect_relink_references(doc: dict) -> list[dict]:
    """Return all references inside a timeline that are marked as needing relink."""
    found: list[dict] = []

    def _walk(node: object, loc: str) -> None:
        if not isinstance(node, dict):
            return
        schema = node.get("OTIO_SCHEMA")
        if schema == "MissingReference.1":
            relink = ((node.get("metadata") or {}).get("rocko") or {}).get("relink")
            if isinstance(relink, dict) and relink.get("needs_relink"):
                found.append({"location": loc, "name": node.get("name", ""), **relink})
        if isinstance(node.get("media_references"), dict):
            for k, v in node["media_references"].items():
                _walk(v, f"{loc}[{k}]")
        if isinstance(node.get("media_reference"), dict):
            _walk(node["media_reference"], loc)
        if isinstance(node.get("tracks"), dict):
            _walk(node["tracks"], f"{loc}/tracks")
        if isinstance(node.get("children"), list):
            for i, c in enumerate(node["children"]):
                _walk(c, f"{loc}/children[{i}]")

    _walk(doc, "timeline")
    return found


def dumps_otio(timeline: dict, *, indent: int | None = 2) -> str:
    """Serialize a validated OTIO Timeline.1 dict to deterministic JSON."""
    if not isinstance(timeline, dict) or timeline.get("OTIO_SCHEMA") != "Timeline.1":
        raise OTIOError("otio.bad_schema", "Expected Timeline.1 object")
    _check_depth(timeline)
    text = json.dumps(timeline, ensure_ascii=False, allow_nan=False, indent=indent, sort_keys=False)
    if len(text.encode("utf-8")) > MAX_OTIO_BYTES:
        raise OTIOError("otio.too_large", "Serialized OTIO exceeds size limit")
    return text


def loads_otio(text: str | bytes) -> dict:
    """Parse and strictly sanitize an OTIO JSON string/bytes."""
    raw_bytes = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    if len(raw_bytes) > MAX_OTIO_BYTES:
        raise OTIOError("otio.too_large", f"OTIO input exceeds {MAX_OTIO_BYTES} byte limit")
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise OTIOError("otio.invalid_json", f"Failed to parse OTIO JSON: {exc}") from exc
    clean, _relink = sanitize_otio(parsed)
    return clean


def read_otio(path: Path | str) -> dict:
    """Read and strictly sanitize an .otio file from disk."""
    target = rocko_media.validate_safe_path(path, must_exist=True, check_hardlink=True, label="otio_path")
    size = target.stat().st_size
    if size > MAX_OTIO_BYTES:
        raise OTIOError("otio.too_large", f"OTIO file exceeds {MAX_OTIO_BYTES} byte limit")
    return loads_otio(target.read_bytes())


def write_otio(path: Path | str, timeline: dict, *, indent: int | None = 2) -> Path:
    """Atomically write an .otio timeline to disk (off C:, fsynced)."""
    target = rocko_media.validate_safe_path(path, must_exist=False, check_hardlink=True, label="otio_path")
    payload = dumps_otio(timeline, indent=indent).encode("utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:10]}.tmp")
    try:
        with tmp.open("xb") as out:
            out.write(payload)
            out.flush()
            rocko_media.fsync_and_evict(out.fileno())
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return target


# ---------------------------------------------------------------------------
# Exact Rational Track Timing Calculations
# ---------------------------------------------------------------------------


def _exact_matches_live(exact_tr: TimeRange, live_sr: dict) -> bool:
    """Return True iff metadata.rocko.source_range_exact matches the live OTIO source_range."""
    try:
        live_st = live_sr["start_time"]
        live_du = live_sr["duration"]
        st_val = float(live_st["value"])
        st_rate = float(live_st["rate"])
        du_val = float(live_du["value"])
        du_rate = float(live_du["rate"])
    except (KeyError, TypeError, ValueError):
        return False
    if not all(math.isfinite(x) for x in (st_val, st_rate, du_val, du_rate)):
        return False
    return (
        abs(float(exact_tr.start_time.value) - st_val) <= 1e-4
        and abs(exact_tr.start_time.rate.as_float() - st_rate) <= 1e-3
        and abs(float(exact_tr.duration.value) - du_val) <= 1e-4
        and abs(exact_tr.duration.rate.as_float() - du_rate) <= 1e-3
    )


def _item_source_range(item: dict) -> TimeRange | None:
    sr = item.get("source_range")
    if sr is None:
        return None
    if not isinstance(sr, dict) or sr.get("OTIO_SCHEMA") != "TimeRange.1":
        raise OTIOError("otio.bad_schema", f"Invalid source_range on {item.get('name')!r}")

    rocko = (item.get("metadata") or {}).get("rocko") or {}
    exact = rocko.get("source_range_exact")
    if isinstance(exact, dict):
        st_rate_raw = exact.get("start_rate") or exact.get("rate")
        du_rate_raw = exact.get("duration_rate") or exact.get("rate")
        if isinstance(st_rate_raw, dict) and isinstance(du_rate_raw, dict):
            try:
                st_rr = RationalRate.from_any(st_rate_raw)
                du_rr = RationalRate.from_any(du_rate_raw)
                st_raw = exact.get("start", 0)
                du_raw = exact.get("duration", 0)
                st_val = Fraction(st_raw) if isinstance(st_raw, str) else int(st_raw)
                du_val = Fraction(du_raw) if isinstance(du_raw, str) else int(du_raw)
                candidate = TimeRange(RationalTime(st_val, st_rr), RationalTime(du_val, du_rr))
                # Use exact metadata ONLY when it still agrees with the live source_range!
                if _exact_matches_live(candidate, sr):
                    return candidate
            except (OTIOError, ValueError, TypeError):
                pass

    # Parse directly from live TimeRange.1 (handles external edits and mixed start/duration rates!)
    return TimeRange.from_otio(sr)


def _active_media_reference(clip: dict) -> dict | None:
    refs = clip.get("media_references")
    if isinstance(refs, dict):
        key = clip.get("active_media_reference_key") or "DEFAULT_MEDIA"
        ref = refs.get(key)
        if isinstance(ref, dict):
            return ref
    single = clip.get("media_reference")
    return single if isinstance(single, dict) else None


def _compute_item_range(item: dict, timeline_rate: RationalRate, *, depth: int = 0) -> TimeRange:
    """Resolve an item's effective TimeRange (source_range -> available_range -> nested Stack/Track)."""
    if depth > MAX_OTIO_DEPTH:
        raise OTIOError("otio.too_deep", "Nested composition depth exceeded")
    sr = _item_source_range(item)
    if sr is not None:
        return sr

    schema = item.get("OTIO_SCHEMA")
    if schema in ("Clip.2", "Clip.1"):
        ref = _active_media_reference(item)
        if isinstance(ref, dict) and isinstance(ref.get("available_range"), dict):
            return TimeRange.from_otio(ref["available_range"])
        raise OTIOError(
            "otio.missing_duration",
            f"Clip {item.get('name')!r} has null source_range and no available_range on its active media reference",
        )

    if schema == "Stack.1":
        children = item.get("children") or []
        max_dur = RationalTime(0, timeline_rate)
        for child in children:
            if not isinstance(child, dict) or child.get("OTIO_SCHEMA") == "Transition.1":
                continue
            cr = _compute_item_range(child, timeline_rate, depth=depth + 1)
            cdur = cr.duration.rescaled_to(timeline_rate)
            if max_dur < cdur:
                max_dur = cdur
        return TimeRange(RationalTime(0, timeline_rate), max_dur)

    if schema == "Track.1":
        tdur = compute_track_duration(item, timeline_rate=timeline_rate)
        return TimeRange(RationalTime(0, timeline_rate), tdur)

    raise OTIOError(
        "otio.missing_duration",
        f"Item {schema!r} ({item.get('name')!r}) has null source_range and no computable duration",
    )


def compute_clip_timeline_ranges(
    track: dict,
    *,
    timeline_rate: RationalRate = RATE_24,
) -> list[dict]:
    """Compute exact zero-drift timeline start/end RationalTimes for all items in a Track.1."""
    if not isinstance(track, dict) or track.get("OTIO_SCHEMA") != "Track.1":
        raise OTIOError("otio.bad_schema", "Expected Track.1")
    rr = RationalRate.from_any(timeline_rate)
    cursor = RationalTime(0, rr)
    results: list[dict] = []
    for idx, child in enumerate(track.get("children") or []):
        if not isinstance(child, dict):
            raise OTIOError("otio.bad_schema", f"Track child[{idx}] must be an object")
        schema = child.get("OTIO_SCHEMA")
        if schema == "Transition.1":
            # Transitions overlap neighboring clips and do not advance cursor.
            continue
        sr = _compute_item_range(child, rr)
        dur = sr.duration.rescaled_to(rr)
        start = cursor
        end = start + dur
        results.append(
            {
                "index": idx,
                "schema": schema,
                "name": child.get("name", ""),
                "timeline_start": start,
                "timeline_end": end,
                "duration": dur,
                "source_range": sr,
            }
        )
        cursor = end
    return results


def compute_track_duration(track: dict, *, timeline_rate: RationalRate = RATE_24) -> RationalTime:
    """Compute exact total duration of a Track.1 in rational frames with zero drift."""
    rr = RationalRate.from_any(timeline_rate)
    ranges = compute_clip_timeline_ranges(track, timeline_rate=rr)
    if not ranges:
        return RationalTime(0, rr)
    return ranges[-1]["timeline_end"]
