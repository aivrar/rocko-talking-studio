"""Safe FFmpeg / FFprobe engine for Agent Rocko Wave 1+ apps.

Pure Python 3.11+ stdlib only. Enforces:
- ``shell=False`` on every subprocess invocation
- ``-nostdin`` and strict ``-protocol_whitelist`` (``file,pipe`` by default)
- Cross-platform process-group teardown on timeout or cancellation
- Real tiny test encodes (256x144, 2 frames) for encoder verification
- Software Vulkan (``llvmpipe`` / ``swiftshader``) rejection
- Progress parsing via ``-progress pipe:1``
- ``fsync`` + ``POSIX_FADV_DONTNEED`` eviction on outputs >= 4 MiB
"""
from __future__ import annotations

from collections import deque
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import threading
import time

try:
    from . import rocko_media
except ImportError:
    import rocko_media

__all__ = [
    "ALLOWED_PROTOCOLS",
    "DEFAULT_PROTOCOL_WHITELIST",
    "ENCODER_SPECS",
    "FFmpegError",
    "KEY_FILTERS",
    "choose_encoder",
    "find_binary",
    "probe_encoders",
    "probe_media",
    "run_ffmpeg",
]

DEFAULT_PROTOCOL_WHITELIST = "file,pipe"
ALLOWED_PROTOCOLS = frozenset({"file", "pipe", "fd"})

# Encoders verified with real 256x144 2-frame test encodes.
# (256x144 satisfies NVENC's minimum frame dimensions on Turing/Ampere/Ada/Blackwell.)
ENCODER_SPECS: tuple[tuple[str, str, str, bool, bool], ...] = (
    # (encoder_name, codec_family, test_pix_fmt, is_gpu, supports_alpha)
    ("h264_nvenc", "h264", "yuv420p", True, False),
    ("hevc_nvenc", "hevc", "yuv420p", True, False),
    ("av1_nvenc", "av1", "yuv420p", True, False),
    ("libx264", "h264", "yuv420p", False, False),
    ("libx265", "hevc", "yuv420p", False, False),
    ("libsvtav1", "av1", "yuv420p", False, False),
    ("prores_ks", "prores", "yuv422p10le", False, True),
    ("prores", "prores", "yuv422p10le", False, False),
    ("ffv1", "ffv1", "yuv420p", False, True),
    ("libvpx-vp9", "vp9", "yuv420p", False, True),
)

KEY_FILTERS: dict[str, tuple[str, ...]] = {
    "libvmaf": ("libvmaf",),
    "libass": ("ass", "subtitles"),
    "lut3d": ("lut3d",),
    "xfade": ("xfade",),
    "libvidstab": ("vidstabdetect", "vidstabtransform"),
    "blackdetect": ("blackdetect",),
    "freezedetect": ("freezedetect",),
    "blurdetect": ("blurdetect",),
    "blockdetect": ("blockdetect",),
    "signalstats": ("signalstats",),
    "ebur128": ("ebur128",),
    "astats": ("astats",),
    "silencedetect": ("silencedetect",),
    "scdet": ("scdet",),
    "photosensitivity": ("photosensitivity",),
    "ssim": ("ssim",),
    "psnr": ("psnr",),
    "deflicker": ("deflicker",),
    "zscale": ("zscale",),
    "tonemap": ("tonemap",),
    "loudnorm": ("loudnorm",),
}

_CODEC_ALIASES: dict[str, str] = {
    "h264": "h264",
    "avc": "h264",
    "h.264": "h264",
    "mp4": "h264",
    "hevc": "hevc",
    "h265": "hevc",
    "h.265": "hevc",
    "av1": "av1",
    "prores": "prores",
    "prores422": "prores",
    "prores_422": "prores",
    "prores4444": "prores4444",
    "prores_4444": "prores4444",
    "ffv1": "ffv1",
    "lossless": "ffv1",
    "vp9": "vp9",
    "vp9_alpha": "vp9",
}

_HDR_TRANSFERS = frozenset({"smpte2084", "arib-std-b67", "smpte428"})
_ALPHA_PIX_FMT_RE = re.compile(r"(?:rgba|bgra|argb|abgr|yuva|gbrap|ya8|ya16|pal8|ayuv)", re.IGNORECASE)
_FILTER_LINE_RE = re.compile(r"^\s*[T.S][S.][C.]\s+([A-Za-z0-9_]+)\s+")
_SOFTWARE_VK_TOKENS = ("llvmpipe", "swiftshader", "lavapipe", "(software)", "cpu")


class FFmpegError(RuntimeError):
    """Structured error raised by safe FFmpeg/FFprobe operations."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        returncode: int | None = None,
        stderr_tail: str = "",
    ) -> None:
        super().__init__(message)
        self.code = str(code)
        self.returncode = returncode
        self.stderr_tail = rocko_media.sanitize_text(stderr_tail, 2000, keep_newlines=True)


def find_binary(name: str = "ffmpeg") -> str:
    """Resolve ffmpeg or ffprobe executable path without invoking a shell."""
    if name not in ("ffmpeg", "ffprobe"):
        raise FFmpegError("ffmpeg.invalid_binary", f"Unsupported binary name {name!r}")
    env_key = "ROCKO_FFMPEG_BIN" if name == "ffmpeg" else "ROCKO_FFPROBE_BIN"
    override = os.environ.get(env_key, "").strip()
    if override:
        if "\x00" in override:
            raise FFmpegError("ffmpeg.invalid_binary", f"{env_key} contains NUL byte")
        if Path(override).is_file():
            return override
    found = shutil.which(name)
    if not found:
        raise FFmpegError("ffmpeg.not_found", f"Could not find {name!r} in PATH")
    return found


def _validate_protocol_whitelist(whitelist: str) -> str:
    if not isinstance(whitelist, str) or not whitelist.strip():
        raise FFmpegError("ffmpeg.bad_whitelist", "protocol_whitelist must be non-empty")
    tokens = [t.strip().lower() for t in whitelist.split(",") if t.strip()]
    if not tokens:
        raise FFmpegError("ffmpeg.bad_whitelist", "protocol_whitelist must contain at least one protocol")
    for tok in tokens:
        if tok not in ALLOWED_PROTOCOLS:
            raise FFmpegError(
                "ffmpeg.unsafe_protocol",
                f"Protocol {tok!r} is not in allowed protocols {sorted(ALLOWED_PROTOCOLS)}",
            )
    return ",".join(dict.fromkeys(tokens))


def _popen_kwargs(*, cwd: Path | str | None = None, env: dict[str, str] | None = None) -> dict:
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "shell": False,
        "close_fds": True,
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if env is not None:
        kwargs["env"] = dict(env)
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    return kwargs


def _kill_process_group(proc: subprocess.Popen) -> None:
    """Terminate an FFmpeg process and its entire process group cleanly."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=1.0)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except (OSError, subprocess.TimeoutExpired):
            pass
        return

    # POSIX: process started with start_new_session=True => pgid == proc.pid
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def _parse_rational(raw: object) -> dict[str, int]:
    """Parse FFprobe rational strings like '30000/1001' into reduced {num, den}."""
    if not isinstance(raw, str) or not raw.strip():
        return {"num": 0, "den": 1}
    text = raw.strip()
    if "/" in text:
        left, right = text.split("/", 1)
        try:
            num = int(left)
            den = int(right)
        except ValueError:
            return {"num": 0, "den": 1}
    else:
        try:
            num = int(text)
            den = 1
        except ValueError:
            try:
                fval = float(text)
                if not math.isfinite(fval) or fval <= 0:
                    return {"num": 0, "den": 1}
                num = int(round(fval * 1000))
                den = 1000
            except ValueError:
                return {"num": 0, "den": 1}
    if den <= 0 or num < 0:
        return {"num": 0, "den": 1}
    if num == 0:
        return {"num": 0, "den": 1}
    g = math.gcd(num, den)
    return {"num": num // g, "den": den // g}


def _rational_to_float(r: dict[str, int]) -> float:
    den = r.get("den", 1)
    if den <= 0:
        return 0.0
    return float(r.get("num", 0)) / float(den)


def _safe_float(val: object, default: float = 0.0) -> float:
    try:
        f = float(val)  # type: ignore[arg-type]
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _safe_int(val: object, default: int = 0) -> int:
    try:
        return int(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _extract_rotation(vstream: dict) -> int:
    rot = 0
    tags = vstream.get("tags") or {}
    if "rotate" in tags:
        rot = _safe_int(tags.get("rotate"), 0)
    for sd in vstream.get("side_data_list") or []:
        if isinstance(sd, dict) and "rotation" in sd:
            rot = _safe_int(sd.get("rotation"), rot)
    # Normalize to 0, 90, 180, 270
    rot = (-rot) % 360 if rot < 0 else rot % 360
    if rot in (90, 180, 270):
        return rot
    return 0


def probe_media(path: Path | str, *, timeout_s: float = 30.0) -> dict:
    """Probe media file metadata safely via ffprobe (no shell, safe path hygiene)."""
    target = rocko_media.validate_safe_path(path, must_exist=True, check_hardlink=True, label="media_path")
    if not target.is_file():
        raise FFmpegError("ffmpeg.not_a_file", f"Media path is not a regular file: {target}")
    ffprobe = find_binary("ffprobe")
    cmd = [
        ffprobe,
        "-v", "error",
        "-protocol_whitelist", DEFAULT_PROTOCOL_WHITELIST,
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(target),
    ]
    proc = subprocess.Popen(cmd, **_popen_kwargs())
    try:
        stdout_b, stderr_b = proc.communicate(timeout=max(1.0, float(timeout_s)))
    except subprocess.TimeoutExpired as exc:
        _kill_process_group(proc)
        raise FFmpegError("ffmpeg.probe_timeout", f"ffprobe timed out after {timeout_s}s") from exc

    stderr_txt = stderr_b.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        raise FFmpegError(
            "ffmpeg.probe_failed",
            f"ffprobe failed with exit code {proc.returncode}",
            returncode=proc.returncode,
            stderr_tail=stderr_txt,
        )
    try:
        raw = json.loads(stdout_b.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise FFmpegError("ffmpeg.probe_parse", f"Invalid ffprobe JSON: {exc}", stderr_tail=stderr_txt) from exc

    fmt = raw.get("format") or {}
    streams = raw.get("streams") or []
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration_s = _safe_float(fmt.get("duration"), 0.0)
    if duration_s <= 0.0 and vstream:
        duration_s = _safe_float(vstream.get("duration"), 0.0)
    if duration_s <= 0.0 and astream:
        duration_s = _safe_float(astream.get("duration"), 0.0)

    has_video = vstream is not None
    width = _safe_int(vstream.get("width"), 0) if vstream else 0
    height = _safe_int(vstream.get("height"), 0) if vstream else 0
    rotation = _extract_rotation(vstream) if vstream else 0
    display_width, display_height = (height, width) if rotation in (90, 270) else (width, height)

    r_fps = _parse_rational(vstream.get("r_frame_rate")) if vstream else {"num": 0, "den": 1}
    avg_fps = _parse_rational(vstream.get("avg_frame_rate")) if vstream else {"num": 0, "den": 1}
    fps = r_fps if r_fps["num"] > 0 else avg_fps

    pix_fmt = str(vstream.get("pix_fmt") or "") if vstream else ""
    color_space = str(vstream.get("color_space") or "unknown") if vstream else "unknown"
    color_transfer = str(vstream.get("color_transfer") or "unknown") if vstream else "unknown"
    color_primaries = str(vstream.get("color_primaries") or "unknown") if vstream else "unknown"
    color_range = str(vstream.get("color_range") or "unknown") if vstream else "unknown"

    is_hdr = bool(
        color_transfer.lower() in _HDR_TRANSFERS
        or (color_primaries.lower() == "bt2020" and "10" in pix_fmt)
    )
    has_alpha = bool(pix_fmt and _ALPHA_PIX_FMT_RE.search(pix_fmt))
    nb_frames = _safe_int(vstream.get("nb_frames"), 0) if vstream else 0

    # VFR detection: compare r_frame_rate vs avg_frame_rate when video has > 1 frame.
    vfr_detected = False
    r_val = _rational_to_float(r_fps)
    avg_val = _rational_to_float(avg_fps)
    if has_video and duration_s > 0.25 and r_val > 0 and avg_val > 0:
        rel_diff = abs(r_val - avg_val) / max(r_val, avg_val)
        if rel_diff > 0.02 and (nb_frames == 0 or nb_frames > 2):
            vfr_detected = True

    has_audio = astream is not None
    sample_rate = _safe_int(astream.get("sample_rate"), 0) if astream else 0
    channels = _safe_int(astream.get("channels"), 0) if astream else 0
    channel_layout = str(astream.get("channel_layout") or "") if astream else ""

    v_start = _safe_float(vstream.get("start_time"), 0.0) if vstream else 0.0
    a_start = _safe_float(astream.get("start_time"), 0.0) if astream else 0.0
    stream_offset_s = round(a_start - v_start, 6) if (has_video and has_audio) else 0.0

    return {
        "duration_s": round(duration_s, 6),
        "format_name": str(fmt.get("format_name") or ""),
        "size_bytes": _safe_int(fmt.get("size"), target.stat().st_size),
        "bit_rate": _safe_int(fmt.get("bit_rate"), 0),
        "has_video": has_video,
        "video_codec": str(vstream.get("codec_name") or "") if vstream else "",
        "fps": fps,
        "avg_fps": avg_fps,
        "width": width,
        "height": height,
        "display_width": display_width,
        "display_height": display_height,
        "rotation": rotation,
        "pix_fmt": pix_fmt,
        "color_space": color_space,
        "color_transfer": color_transfer,
        "color_primaries": color_primaries,
        "color_range": color_range,
        "is_hdr": is_hdr,
        "has_alpha": has_alpha,
        "nb_frames": nb_frames,
        "vfr_detected": vfr_detected,
        "has_audio": has_audio,
        "audio_codec": str(astream.get("codec_name") or "") if astream else "",
        "sample_rate": sample_rate,
        "channels": channels,
        "channel_layout": channel_layout,
        "video_start_time_s": v_start,
        "audio_start_time_s": a_start,
        "stream_offset_s": stream_offset_s,
    }


def _quick_cmd(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
    proc = subprocess.Popen(cmd, **_popen_kwargs())
    try:
        out_b, err_b = proc.communicate(timeout=max(1.0, float(timeout_s)))
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        return -1, "", f"timed out after {timeout_s}s"
    return (
        int(proc.returncode or 0),
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


def _probe_vulkan(ffmpeg_bin: str, timeout_s: float) -> dict:
    """Verify Vulkan device is real hardware and NOT llvmpipe/software."""
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-v", "verbose",
        "-init_hw_device", "vulkan",
        "-f", "lavfi",
        "-i", "nullsrc=s=16x16:d=0.04",
        "-frames:v", "1",
        "-f", "null",
        "-",
    ]
    rc, _out, err = _quick_cmd(cmd, min(timeout_s, 10.0))
    device_name = ""
    is_software = False
    for line in err.splitlines():
        low = line.lower()
        if "using device:" in low:
            device_name = line.split("Using device:", 1)[-1].strip()
        elif "device 0 selected:" in low and not device_name:
            device_name = line.split("selected:", 1)[-1].strip()
        if any(tok in low for tok in _SOFTWARE_VK_TOKENS):
            if "vulkan" in low or "device" in low or "llvmpipe" in low or "swiftshader" in low:
                is_software = True
    if device_name and any(tok in device_name.lower() for tok in _SOFTWARE_VK_TOKENS):
        is_software = True
    usable_hw = rc == 0 and bool(device_name) and not is_software
    return {
        "available": usable_hw,
        "hardware": usable_hw,
        "is_software": is_software,
        "device": rocko_media.sanitize_text(device_name, 160),
    }


def probe_encoders(
    *,
    cache_path: Path | str | None = None,
    force_refresh: bool = False,
    timeout_s: float = 15.0,
) -> dict:
    """Run real tiny test encodes (256x144, 2 frames) + filter & Vulkan probes."""
    ffmpeg_bin = find_binary("ffmpeg")
    rc_v, out_v, _err_v = _quick_cmd([ffmpeg_bin, "-hide_banner", "-nostdin", "-version"], 5.0)
    version_line = (out_v.splitlines()[0].strip() if out_v else "unknown") if rc_v == 0 else "unknown"

    cpath: Path | None = None
    if cache_path is not None:
        cpath = rocko_media.validate_safe_path(cache_path, must_exist=False, check_hardlink=True, label="cache_path")
        if not force_refresh and cpath.is_file():
            try:
                cached = json.loads(cpath.read_text("utf-8"))
                if (
                    isinstance(cached, dict)
                    and cached.get("ffmpeg_version") == version_line
                    and cached.get("ffmpeg_path") == ffmpeg_bin
                    and isinstance(cached.get("encoders"), dict)
                    and isinstance(cached.get("filters"), dict)
                ):
                    return cached
            except (OSError, ValueError):
                pass

    # 1. Discover compiled filters
    _rc_f, out_f, _err_f = _quick_cmd([ffmpeg_bin, "-hide_banner", "-nostdin", "-filters"], 5.0)
    present_filters: set[str] = set()
    for line in out_f.splitlines():
        m = _FILTER_LINE_RE.match(line)
        if m:
            present_filters.add(m.group(1))
    filters_map = {
        key: all(req in present_filters for req in required)
        for key, required in KEY_FILTERS.items()
    }

    # 2. Real tiny test encodes (256x144, 2 frames) for every candidate encoder
    encoders_map: dict[str, dict] = {}
    working: list[str] = []
    for enc_name, family, pix_fmt, is_gpu, supports_alpha in ENCODER_SPECS:
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-nostdin",
            "-loglevel", "error",
            "-protocol_whitelist", DEFAULT_PROTOCOL_WHITELIST,
            "-f", "lavfi",
            "-i", "testsrc2=s=256x144:d=0.1:r=24",
            "-frames:v", "2",
            "-pix_fmt", pix_fmt,
            "-c:v", enc_name,
            "-f", "null",
            "-",
        ]
        rc, _out, err = _quick_cmd(cmd, timeout_s)
        ok = rc == 0
        if ok:
            working.append(enc_name)
        encoders_map[enc_name] = {
            "available": ok,
            "codec": family,
            "is_gpu": is_gpu,
            "supports_alpha": supports_alpha,
            "error": "" if ok else rocko_media.sanitize_text(err.strip(), 240),
        }

    # 3. Probe Vulkan (explicitly reject llvmpipe / software devices)
    vulkan_info = _probe_vulkan(ffmpeg_bin, timeout_s)

    result = {
        "ffmpeg_version": rocko_media.sanitize_text(version_line, 240),
        "ffmpeg_path": ffmpeg_bin,
        "encoders": encoders_map,
        "working_encoders": working,
        "filters": filters_map,
        "vulkan": vulkan_info,
        "probed_at": time.time(),
    }

    if cpath is not None:
        cpath.parent.mkdir(parents=True, exist_ok=True)
        tmp = cpath.with_name(f".{cpath.name}.{os.getpid()}.tmp")
        try:
            data = json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
            with tmp.open("wb") as out:
                out.write(data)
                out.flush()
                rocko_media.fsync_and_evict(out.fileno())
            os.replace(tmp, cpath)
        finally:
            tmp.unlink(missing_ok=True)

    return result


def choose_encoder(
    codec: str,
    *,
    prefer_gpu: bool = True,
    probed: dict | None = None,
    require_alpha: bool = False,
) -> str:
    """Deterministically select the best verified working encoder for ``codec``."""
    norm = _CODEC_ALIASES.get(str(codec or "").strip().lower())
    if not norm:
        raise FFmpegError("ffmpeg.unknown_codec", f"Unsupported codec family {codec!r}")

    info = probed if isinstance(probed, dict) else probe_encoders()
    encoders = info.get("encoders") or {}

    if norm == "h264":
        candidates = ["h264_nvenc", "libx264"] if prefer_gpu else ["libx264", "h264_nvenc"]
    elif norm == "hevc":
        candidates = ["hevc_nvenc", "libx265"] if prefer_gpu else ["libx265", "hevc_nvenc"]
    elif norm == "av1":
        candidates = ["av1_nvenc", "libsvtav1"] if prefer_gpu else ["libsvtav1", "av1_nvenc"]
    elif norm == "prores4444":
        candidates = ["prores_ks"]
    elif norm == "prores":
        candidates = ["prores_ks", "prores"]
    elif norm == "ffv1":
        candidates = ["ffv1"]
    elif norm == "vp9":
        candidates = ["libvpx-vp9"]
    else:
        candidates = []

    if require_alpha:
        candidates = [c for c in candidates if (encoders.get(c) or {}).get("supports_alpha")]

    for cand in candidates:
        if (encoders.get(cand) or {}).get("available"):
            return cand

    raise FFmpegError(
        "ffmpeg.no_encoder",
        f"No working encoder available for codec {codec!r} (require_alpha={require_alpha})",
    )


def _prepare_ffmpeg_argv(
    argv: list[str],
    *,
    protocol_whitelist: str,
    want_progress: bool,
) -> list[str]:
    if not isinstance(argv, (list, tuple)) or not argv:
        raise FFmpegError("ffmpeg.bad_argv", "argv must be a non-empty list of strings")
    args = [str(a) for a in argv]
    for a in args:
        if "\x00" in a:
            raise FFmpegError("ffmpeg.bad_argv", "FFmpeg argument contains NUL byte")

    first_name = Path(args[0]).stem.lower()
    if first_name == "ffmpeg":
        bin_path = find_binary("ffmpeg") if args[0] in ("ffmpeg", "ffmpeg.exe") else args[0]
        rest = args[1:]
    else:
        bin_path = find_binary("ffmpeg")
        rest = args

    wl = _validate_protocol_whitelist(protocol_whitelist)

    # Remove and validate EVERY caller-supplied -protocol_whitelist occurrence,
    # then inject ["-protocol_whitelist", wl] immediately before EVERY -i input
    # (in FFmpeg, -protocol_whitelist is a per-input option!).
    cleaned: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "-protocol_whitelist":
            if i + 1 >= len(rest):
                raise FFmpegError("ffmpeg.bad_whitelist", "Missing value after -protocol_whitelist")
            _validate_protocol_whitelist(rest[i + 1])
            i += 2
            continue
        cleaned.append(tok)
        i += 1

    protected: list[str] = []
    for tok in cleaned:
        if tok == "-i":
            protected.extend(["-protocol_whitelist", wl])
        protected.append(tok)

    prefix: list[str] = [bin_path]
    if "-nostdin" not in protected:
        prefix.append("-nostdin")
    if want_progress and "-progress" not in protected:
        prefix.extend(["-progress", "pipe:1", "-nostats"])

    return prefix + protected


def run_ffmpeg(
    argv: list[str],
    *,
    timeout_s: float = 300.0,
    on_progress=None,
    cancel_check=None,
    output_path: Path | str | None = None,
    protocol_whitelist: str = DEFAULT_PROTOCOL_WHITELIST,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    total_duration_s: float | None = None,
) -> dict:
    """Execute FFmpeg safely with process-group kill, progress parsing, and fsync/evict."""
    if not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0:
        raise FFmpegError("ffmpeg.bad_timeout", "timeout_s must be a positive finite number")

    out_path: Path | None = None
    if output_path is not None:
        out_path = rocko_media.validate_safe_path(
            output_path, must_exist=False, check_hardlink=True, label="output_path"
        )
        out_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = _prepare_ffmpeg_argv(
        argv,
        protocol_whitelist=protocol_whitelist,
        want_progress=on_progress is not None,
    )

    started = time.monotonic()
    deadline = started + float(timeout_s)
    proc = subprocess.Popen(cmd, **_popen_kwargs(cwd=cwd, env=env))

    stderr_chunks: deque[str] = deque()
    stderr_len = 0
    max_stderr_chars = 65536
    stdout_lines: list[str] = []
    last_progress: dict = {}

    def _read_stderr() -> None:
        nonlocal stderr_len
        assert proc.stderr is not None
        for raw_line in iter(proc.stderr.readline, b""):
            txt = raw_line.decode("utf-8", errors="replace")
            stderr_chunks.append(txt)
            stderr_len += len(txt)
            while stderr_len > max_stderr_chars and stderr_chunks:
                dropped = stderr_chunks.popleft()
                stderr_len -= len(dropped)

    def _read_stdout() -> None:
        assert proc.stdout is not None
        block: dict[str, str] = {}
        for raw_line in iter(proc.stdout.readline, b""):
            line = raw_line.decode("utf-8", errors="replace").strip()
            if on_progress is None:
                stdout_lines.append(line)
                continue
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            block[k] = v
            if k == "progress":
                out_us = _safe_int(block.get("out_time_us"), -1)
                if out_us < 0:
                    out_us = _safe_int(block.get("out_time_ms"), 0)
                out_s = max(0.0, out_us / 1_000_000.0)
                ratio = None
                if total_duration_s and total_duration_s > 0:
                    ratio = min(1.0, max(0.0, out_s / float(total_duration_s)))
                snap = {
                    "frame": _safe_int(block.get("frame"), 0),
                    "fps": _safe_float(block.get("fps"), 0.0),
                    "out_time_s": round(out_s, 4),
                    "speed": block.get("speed", ""),
                    "status": v,
                    "ratio": round(ratio, 4) if ratio is not None else None,
                }
                last_progress.clear()
                last_progress.update(snap)
                try:
                    on_progress(dict(snap))
                except Exception:
                    pass
                block.clear()

    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err.start()
    t_out.start()

    cancelled = False
    timed_out = False
    try:
        while proc.poll() is None:
            if cancel_check is not None and bool(cancel_check()):
                cancelled = True
                _kill_process_group(proc)
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_process_group(proc)
                break
            time.sleep(0.05)
    finally:
        if proc.poll() is None:
            _kill_process_group(proc)
        t_err.join(timeout=2.0)
        t_out.join(timeout=2.0)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    stderr_text = "".join(stderr_chunks)
    clean_stderr_tail = rocko_media.sanitize_text(stderr_text[-2000:], 2000, keep_newlines=True)
    elapsed_s = round(time.monotonic() - started, 4)

    if cancelled:
        raise FFmpegError(
            "ffmpeg.cancelled",
            f"FFmpeg job cancelled after {elapsed_s}s",
            returncode=proc.returncode,
            stderr_tail=clean_stderr_tail,
        )
    if timed_out:
        raise FFmpegError(
            "ffmpeg.timeout",
            f"FFmpeg timed out after {timeout_s}s",
            returncode=proc.returncode,
            stderr_tail=clean_stderr_tail,
        )
    if proc.returncode != 0:
        raise FFmpegError(
            "ffmpeg.failed",
            f"FFmpeg exited with status {proc.returncode}",
            returncode=proc.returncode,
            stderr_tail=clean_stderr_tail,
        )

    output_bytes = 0
    evicted = False
    if out_path is not None and out_path.is_file():
        rocko_media.check_no_links_or_hardlinks(out_path, allow_missing=False, check_hardlink=True, label="output_path")
        output_bytes = out_path.stat().st_size
        evicted = rocko_media.fsync_and_evict(out_path)

    return {
        "ok": True,
        "returncode": 0,
        "elapsed_s": elapsed_s,
        "output_bytes": output_bytes,
        "evicted": evicted,
        "progress": dict(last_progress),
        "stdout": "\n".join(stdout_lines) if on_progress is None else "",
        "stderr_tail": clean_stderr_tail,
    }
