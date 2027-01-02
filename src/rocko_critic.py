"""7-Axis Automated Video/Image Quality Critic, Comparator, Repair Planner & Qualification Suite.

Pure Python 3.11+ stdlib + ``rocko_ffmpeg`` + ``rocko_media``. Implements all 7 axes:
1. Integrity: ffprobe, full decode, ``blackdetect``, ``freezedetect`` (hard fail)
2. Sharpness / Compression: ``blurdetect`` (Sobel/Laplacian fallback), ``blockdetect``,
   SSIM/PSNR vs mezzanine reference, optional ``libvmaf``, optional DOVER/Q-Align hook
3. Exposure / Color: ``signalstats=stat=brng`` (YLOW/YHIGH/YAVG/SATMAX/BRNG)
4. Temporal Stability: lag-1 & lag-2 frame SSIM + luma-delta sign-change flicker detector
   + optional DINOv2 neural hook
5. Audio / Sync: ``ebur128`` (-14 LUFS +/-1, TP <= -1 dBTP), ``astats``, ``silencedetect``,
   A/V stream offset <= 1 frame + optional SyncNet neural hook
6. Pacing / Safety: ``scdet`` cuts vs bus beats (+/-2 frames), shot lengths, caption WPM,
   ``photosensitivity`` + WCAG rapid luminance flash detector (hard fail!)
7. Faithfulness / Identity: reports ``unavailable`` honestly on CPU without neural packs;
   wires clean plugin hooks for SigLIP 2 / VLM / ArcFace packs

Honesty invariant: without neural packs covering Axis 7, the highest verdict is
``"technical_pass"`` — NEVER ``"pass"``.
"""
from __future__ import annotations

import math
from pathlib import Path
import re
import subprocess
import tempfile

try:
    from . import rocko_ffmpeg, rocko_media
except ImportError:
    import rocko_ffmpeg
    import rocko_media

__all__ = [
    "ALL_AXES",
    "AXIS_WEIGHTS",
    "CriticError",
    "REPAIR_CATALOG",
    "quality_compare",
    "quality_score",
    "repair_plan",
    "run_planted_fault_qualification",
]

ALL_AXES: tuple[str, ...] = (
    "integrity",
    "sharpness_compression",
    "exposure_color",
    "temporal_stability",
    "audio_sync",
    "pacing_safety",
    "faithfulness_identity",
)

AXIS_WEIGHTS: dict[str, float] = {
    "integrity": 0.25,
    "sharpness_compression": 0.15,
    "exposure_color": 0.15,
    "temporal_stability": 0.15,
    "audio_sync": 0.10,
    "pacing_safety": 0.10,
    "faithfulness_identity": 0.10,
}

PROFILES: dict[str, dict] = {
    "web": {
        "target_lufs": -14.0,
        "lufs_tolerance": 1.0,
        "max_true_peak_db": -1.0,
        "blur_warn": 11.0,
        "blur_error": 14.0,
        "block_error": 28.0,
        "ssim_min": 0.95,
        "vmaf_min": 90.0,
        "brng_pixel_limit": 0.01,
        "brng_frame_ratio_limit": 0.10,
        "clip_frame_ratio_limit": 0.10,
        "max_caption_wpm": 220.0,
    },
    "broadcast": {
        "target_lufs": -23.0,
        "lufs_tolerance": 1.0,
        "max_true_peak_db": -1.0,
        "blur_warn": 10.5,
        "blur_error": 13.5,
        "block_error": 25.0,
        "ssim_min": 0.96,
        "vmaf_min": 92.0,
        "brng_pixel_limit": 0.01,
        "brng_frame_ratio_limit": 0.05,
        "clip_frame_ratio_limit": 0.05,
        "max_caption_wpm": 190.0,
    },
    "draft": {
        "target_lufs": -14.0,
        "lufs_tolerance": 2.0,
        "max_true_peak_db": -0.5,
        "blur_warn": 13.0,
        "blur_error": 17.0,
        "block_error": 34.0,
        "ssim_min": 0.92,
        "vmaf_min": 85.0,
        "brng_pixel_limit": 0.02,
        "brng_frame_ratio_limit": 0.15,
        "clip_frame_ratio_limit": 0.15,
        "max_caption_wpm": 240.0,
    },
}

REPAIR_CATALOG: dict[str, dict] = {
    "decode_error": {
        "first": {"action": "remux_or_reencode", "summary": "Re-encode source segment cleanly to intra-friendly mezzanine", "tool": "render_run", "gpu_vram_mb": 0},
        "fallback": {"action": "regenerate_span", "summary": "Regenerate corrupted clip span from source prompt/assets", "tool": "generate_shot", "gpu_vram_mb": 8192},
    },
    "duration_mismatch": {
        "first": {"action": "retrim_timeline", "summary": "Re-trim clip boundaries to exact rational frame duration", "tool": "clip_effects", "gpu_vram_mb": 0},
        "fallback": {"action": "regenerate_span", "summary": "Regenerate span with explicit target frame count", "tool": "generate_shot", "gpu_vram_mb": 8192},
    },
    "black_dropout": {
        "first": {"action": "retrim_extend_neighbor", "summary": "Re-trim black dropout frames and extend neighboring shot", "tool": "clip_effects", "gpu_vram_mb": 0},
        "fallback": {"action": "regenerate_span", "summary": "Regenerate black dropout span", "tool": "generate_shot", "gpu_vram_mb": 8192},
    },
    "freeze_frame": {
        "first": {"action": "retrim_extend_neighbor", "summary": "Trim frozen hold frames and extend neighboring clip or add transition", "tool": "clip_effects", "gpu_vram_mb": 0},
        "fallback": {"action": "regenerate_span", "summary": "Regenerate frozen span with motion guidance", "tool": "generate_shot", "gpu_vram_mb": 8192},
    },
    "blur": {
        "first": {"action": "reselect_seed", "summary": "Reselect sharpest seed candidate (never just apply sharpening filter)", "tool": "generate_shot", "gpu_vram_mb": 8192},
        "fallback": {"action": "seedvr2_restore", "summary": "Run SeedVR2 neural detail restoration (never plain unsharp mask)", "tool": "pack_run", "gpu_vram_mb": 14000},
    },
    "blocking": {
        "first": {"action": "lower_cq_reencode", "summary": "Re-encode at lower CQ / higher bitrate", "tool": "render_run", "gpu_vram_mb": 0},
        "fallback": {"action": "switch_encoder", "summary": "Switch encoder to higher-efficiency profile (HEVC / libx264 slow)", "tool": "render_run", "gpu_vram_mb": 0},
    },
    "encode_loss": {
        "first": {"action": "lower_cq", "summary": "Lower CRF/CQ target and re-encode from mezzanine", "tool": "render_run", "gpu_vram_mb": 0},
        "fallback": {"action": "switch_encoder", "summary": "Switch encoder family or use 2-pass target bitrate", "tool": "render_run", "gpu_vram_mb": 0},
    },
    "vmaf_low": {
        "first": {"action": "lower_cq", "summary": "Lower CRF/CQ target to achieve VMAF >= 90", "tool": "render_run", "gpu_vram_mb": 0},
        "fallback": {"action": "switch_encoder", "summary": "Switch from fast GPU preset to high-quality CPU/NVENC HQ preset", "tool": "render_run", "gpu_vram_mb": 0},
    },
    "reference_compare_failed": {
        "first": {"action": "verify_reference_alignment", "summary": "Match candidate resolution/format with mezzanine reference and re-run SSIM", "tool": "render_run", "gpu_vram_mb": 0},
        "fallback": {"action": "reencode_from_mezzanine", "summary": "Re-encode candidate cleanly from mezzanine master", "tool": "render_run", "gpu_vram_mb": 0},
    },
    "exposure_clipping": {
        "first": {"action": "grade_keyframes", "summary": "Apply highlight/shadow roll-off grade keyframes and broadcast limiter", "tool": "clip_effects", "gpu_vram_mb": 0},
        "fallback": {"action": "regenerate_span", "summary": "Regenerate overexposed/underexposed span with balanced exposure prompt", "tool": "generate_shot", "gpu_vram_mb": 8192},
    },
    "broadcast_range_exceeded": {
        "first": {"action": "grade_limiter", "summary": "Apply legal-range color grade / limiter (BT.709 16-235)", "tool": "clip_effects", "gpu_vram_mb": 0},
        "fallback": {"action": "regenerate_span", "summary": "Regenerate span without clipped highlights/saturation", "tool": "generate_shot", "gpu_vram_mb": 8192},
    },
    "flicker": {
        "first": {"action": "apply_deflicker", "summary": "Apply FFmpeg temporal deflicker pass over affected range", "tool": "clip_effects", "gpu_vram_mb": 0},
        "fallback": {"action": "lower_denoise_or_rife_regenerate", "summary": "Lower denoise strength, apply RIFE stabilization, or regenerate segment", "tool": "generate_shot", "gpu_vram_mb": 8192},
    },
    "audio_loudness": {
        "first": {"action": "two_pass_loudnorm", "summary": "Run two-pass EBU R128 loudnorm to -14 LUFS / -1 dBTP", "tool": "render_run", "gpu_vram_mb": 0},
        "fallback": {"action": "daw_remix", "summary": "Request updated stem mix from Rocko DAW at target loudness", "tool": "media_bus", "gpu_vram_mb": 0},
    },
    "audio_true_peak": {
        "first": {"action": "two_pass_loudnorm", "summary": "Run two-pass loudnorm with true-peak ceiling <= -1.0 dBTP", "tool": "render_run", "gpu_vram_mb": 0},
        "fallback": {"action": "daw_remix", "summary": "Request headless true-peak-safe bounce from Rocko DAW", "tool": "media_bus", "gpu_vram_mb": 0},
    },
    "audio_clipping": {
        "first": {"action": "two_pass_loudnorm", "summary": "Reduce gain and run two-pass true-peak limiter", "tool": "render_run", "gpu_vram_mb": 0},
        "fallback": {"action": "daw_remix", "summary": "Request unclipped master bounce from Rocko DAW", "tool": "media_bus", "gpu_vram_mb": 0},
    },
    "audio_silence": {
        "first": {"action": "fill_room_tone_or_trim", "summary": "Trim unintended dead silence or bridge with room tone / score bed", "tool": "clip_effects", "gpu_vram_mb": 0},
        "fallback": {"action": "daw_remix", "summary": "Re-export continuous audio bed from Rocko DAW", "tool": "media_bus", "gpu_vram_mb": 0},
    },
    "av_sync_offset": {
        "first": {"action": "shift_audio", "summary": "Apply stream audio time shift (-itsoffset) to align within 1 frame", "tool": "clip_effects", "gpu_vram_mb": 0},
        "fallback": {"action": "rerun_talking_engine", "summary": "Re-render talking turn with adjusted sync / bbox_shift", "tool": "scene_render", "gpu_vram_mb": 8192},
    },
    "lip_sync_offset": {
        "first": {"action": "shift_audio", "summary": "Shift audio track to minimize SyncNet lip-sync offset", "tool": "clip_effects", "gpu_vram_mb": 0},
        "fallback": {"action": "rerun_musetalk_bbox", "summary": "Re-run MuseTalk with adjusted bbox_shift parameter", "tool": "scene_render", "gpu_vram_mb": 8192},
    },
    "off_beat_cut": {
        "first": {"action": "nudge_cut_to_beat", "summary": "Move scene cut up to +/-6 frames onto nearest bus beat marker", "tool": "clip_effects", "gpu_vram_mb": 0},
        "fallback": {"action": "retime_clip", "summary": "Retime clip speed within +/-4% to align cut with beat grid", "tool": "clip_effects", "gpu_vram_mb": 0},
    },
    "caption_wpm_high": {
        "first": {"action": "split_captions", "summary": "Condense or split subtitle cues to stay below WPM ceiling", "tool": "clip_effects", "gpu_vram_mb": 0},
        "fallback": {"action": "slow_pacing", "summary": "Extend shot duration to allow readable caption pacing", "tool": "clip_effects", "gpu_vram_mb": 0},
    },
    "flash_risk": {
        "first": {"action": "photosensitivity_filter_or_reedit", "summary": "Apply FFmpeg photosensitivity mitigation or cut strobe segment (HARD FAIL safety fix)", "tool": "render_run", "gpu_vram_mb": 0},
        "fallback": {"action": "regenerate_span", "summary": "Regenerate segment without rapid high-contrast luminance flashes", "tool": "generate_shot", "gpu_vram_mb": 8192},
    },
    "identity_drift": {
        "first": {"action": "stronger_reference", "summary": "Increase identity reference conditioning weight (IP-Adapter / PuLID / ArcFace)", "tool": "generate_shot", "gpu_vram_mb": 16000},
        "fallback": {"action": "regenerate_from_good_frame", "summary": "Regenerate continuation anchored from the last verified high-identity frame", "tool": "generate_shot", "gpu_vram_mb": 16000},
    },
    "semantic_mismatch": {
        "first": {"action": "reselect_seed", "summary": "Generate additional seeds with tighter prompt adherence", "tool": "generate_shot", "gpu_vram_mb": 16000},
        "fallback": {"action": "regenerate_span", "summary": "Regenerate shot with stronger control conditioning", "tool": "generate_shot", "gpu_vram_mb": 16000},
    },
}

_BLACK_RE = re.compile(
    r"black_start:(?P<start>[0-9.]+)\s+black_end:(?P<end>[0-9.]+)\s+black_duration:(?P<dur>[0-9.]+)"
)
_FREEZE_START_RE = re.compile(r"freeze_start:\s*(?P<start>[0-9.]+)")
_FREEZE_END_RE = re.compile(r"freeze_end:\s*(?P<end>[0-9.]+)")
_FREEZE_DUR_RE = re.compile(r"freeze_duration:\s*(?P<dur>[0-9.]+)")
_SILENCE_START_RE = re.compile(r"silence_start:\s*(?P<start>[0-9.-]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*(?P<end>[0-9.]+)\s*\|\s*silence_duration:\s*(?P<dur>[0-9.]+)")
_SSIM_RE = re.compile(r"\[Parsed_ssim_(?P<idx>\d+)[^\]]*\]\s+SSIM\s+.*?All:(?P<all>[0-9.]+)")
_SSIM_ANY_RE = re.compile(r"SSIM\s+.*?All:(?P<all>[0-9.]+)")
_PSNR_RE = re.compile(r"PSNR\s+.*?average:(?P<avg>[0-9.inf]+)", re.IGNORECASE)
_VMAF_RE = re.compile(r"VMAF score:\s*(?P<score>[0-9.]+)", re.IGNORECASE)
_FRAME_HDR_RE = re.compile(r"^frame:(?P<frame>\d+)\s+pts:(?P<pts>-?\d+)\s+pts_time:(?P<pts_time>[0-9.eE+-]+)")
_DECODE_ERR_RE = re.compile(
    r"(?:Invalid data found|corrupt|Error while decoding|moov atom not found|Invalid NAL unit|Failed to decode)",
    re.IGNORECASE,
)


class CriticError(RuntimeError):
    """Structured error raised by the quality critic."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = str(code)


def _defect(
    code: str,
    axis: str,
    severity: str,
    start_frame: int,
    end_frame: int,
    value: float,
    limit: float,
    confidence: float,
    message: str,
) -> dict:
    return {
        "code": str(code),
        "axis": str(axis),
        "severity": str(severity),
        "start_frame": max(0, int(start_frame)),
        "end_frame": max(max(0, int(start_frame)), int(end_frame)),
        "value": round(float(value), 4),
        "limit": round(float(limit), 4),
        "confidence": round(min(1.0, max(0.0, float(confidence))), 4),
        "message": rocko_media.sanitize_text(message, 256),
    }


def _is_exempt(start_s: float, end_s: float, ranges: list | None, tolerance_s: float = 0.05) -> bool:
    if not ranges:
        return False
    for r in ranges:
        if isinstance(r, (list, tuple)) and len(r) == 2:
            rs, re_ = float(r[0]), float(r[1])
        elif isinstance(r, dict):
            rs, re_ = float(r.get("start_s", 0.0)), float(r.get("end_s", 0.0))
        else:
            continue
        if start_s >= rs - tolerance_s and end_s <= re_ + tolerance_s:
            return True
    return False


def _fps_float(probe: dict) -> float:
    fps_d = probe.get("fps") or {}
    num = int(fps_d.get("num") or 0)
    den = int(fps_d.get("den") or 1)
    if num > 0 and den > 0:
        return num / den
    return 24.0


def _parse_metadata_frames(stdout_text: str) -> list[dict]:
    frames: list[dict] = []
    cur: dict | None = None
    for raw in stdout_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _FRAME_HDR_RE.match(line)
        if m:
            cur = {
                "frame": int(m.group("frame")),
                "pts_time": float(m.group("pts_time")),
            }
            frames.append(cur)
            continue
        if cur is not None and "=" in line and line.startswith("lavfi."):
            k, v = line.split("=", 1)
            try:
                cur[k.strip()] = float(v.strip())
            except ValueError:
                cur[k.strip()] = v.strip()
    return frames


def _parse_intervals_from_stderr(stderr_text: str, duration_s: float) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    blacks: list[tuple[float, float, float]] = []
    for m in _BLACK_RE.finditer(stderr_text):
        blacks.append((float(m.group("start")), float(m.group("end")), float(m.group("dur"))))

    freezes: list[tuple[float, float, float]] = []
    open_start: float | None = None
    for line in stderr_text.splitlines():
        ms = _FREEZE_START_RE.search(line)
        if ms:
            open_start = float(ms.group("start"))
            continue
        me = _FREEZE_END_RE.search(line)
        if me and open_start is not None:
            end_t = float(me.group("end"))
            freezes.append((open_start, end_t, max(0.0, end_t - open_start)))
            open_start = None
    if open_start is not None and duration_s > open_start:
        freezes.append((open_start, duration_s, duration_s - open_start))
    return blacks, freezes


def _run_ffmpeg_capture(argv: list[str], timeout_s: float = 120.0) -> tuple[int, str, str]:
    """Run safe FFmpeg command returning (rc, stdout, stderr) without raising on nonzero."""
    cmd = rocko_ffmpeg._prepare_ffmpeg_argv(
        argv,
        protocol_whitelist=rocko_ffmpeg.DEFAULT_PROTOCOL_WHITELIST,
        want_progress=False,
    )
    proc = subprocess.Popen(cmd, **rocko_ffmpeg._popen_kwargs())
    try:
        out_b, err_b = proc.communicate(timeout=max(5.0, float(timeout_s)))
    except subprocess.TimeoutExpired as exc:
        rocko_ffmpeg._kill_process_group(proc)
        raise CriticError("critic.timeout", f"Critic FFmpeg pass timed out after {timeout_s}s") from exc
    return (
        int(proc.returncode or 0),
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


def _available_filters() -> set[str]:
    ffmpeg_bin = rocko_ffmpeg.find_binary("ffmpeg")
    rc, out, _err = rocko_ffmpeg._quick_cmd([ffmpeg_bin, "-hide_banner", "-nostdin", "-filters"], 5.0)
    if rc != 0:
        return set()
    names: set[str] = set()
    for line in out.splitlines():
        m = rocko_ffmpeg._FILTER_LINE_RE.match(line)
        if m:
            names.add(m.group(1))
    return names


_STILL_IMAGE_CODECS = frozenset({
    "png", "mjpeg", "webp", "bmp", "tiff", "qoi", "ppm", "pgm", "pbm", "pam",
    "exr", "jp2", "jpeg2000", "jpegls", "avif", "heic",
})
_STILL_FORMATS = frozenset({
    "image2", "png_pipe", "mjpeg_pipe", "webp_pipe", "bmp_pipe", "tiff_pipe", "jpeg_pipe",
})


def _is_confirmed_still(probe: dict) -> bool:
    """Return True ONLY when media is positively confirmed to be a 1-frame still image.

    Unknown-duration video streams (duration_s == 0, nb_frames == 0) MUST return False
    so all temporal filters run and duration is derived from decoded PTS.
    """
    if probe.get("has_audio"):
        return False
    nb_frames = int(probe.get("nb_frames") or 0)
    if nb_frames == 1:
        return True
    if nb_frames > 1:
        return False
    codec = str(probe.get("video_codec") or "").lower()
    fmt_tokens = {t.strip().lower() for t in str(probe.get("format_name") or "").split(",") if t.strip()}
    return codec in _STILL_IMAGE_CODECS and bool(fmt_tokens & _STILL_FORMATS)


def _extract_valid_score(res: dict | None) -> float | None:
    """Extract a valid finite numeric score in [0.0, 1.0] from a neural hook result, else None."""
    if not isinstance(res, dict):
        return None
    if res.get("error") or res.get("ok") is False:
        return None
    val = res.get("score")
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fval = float(val)
    if not math.isfinite(fval) or not (0.0 <= fval <= 1.0):
        return None
    return fval


def _analyze_video_single_pass(
    target: Path,
    probe: dict,
    filters_avail: set[str],
    *,
    timeout_s: float = 120.0,
) -> dict:
    """One 640px decode pass feeding Integrity, Sharpness, Exposure, Temporal, and Pacing/Safety."""
    fps = _fps_float(probe)
    dur = float(probe.get("duration_s") or 0.0)
    nb_frames = int(probe.get("nb_frames") or 0)
    confirmed_still = _is_confirmed_still(probe)

    has_blur = "blurdetect" in filters_avail
    has_block = "blockdetect" in filters_avail
    has_signal = "signalstats" in filters_avail
    has_black = "blackdetect" in filters_avail
    has_freeze = "freezedetect" in filters_avail
    has_scdet = "scdet" in filters_avail
    has_photo = "photosensitivity" in filters_avail
    has_ssim = "ssim" in filters_avail

    scale_prefix = "scale='min(640,iw)':-2:flags=bilinear,format=yuv420p"
    meta_chain: list[str] = []
    if has_blur:
        meta_chain.append("blurdetect")
    if has_block:
        meta_chain.append("blockdetect")
    if has_signal:
        meta_chain.append("signalstats=stat=brng")
    if has_black and not confirmed_still:
        meta_chain.append("blackdetect=d=0.1:pix_th=0.10")
    if has_freeze and not confirmed_still:
        meta_chain.append("freezedetect=n=0.003:d=0.5")
    if has_scdet and not confirmed_still:
        meta_chain.append("scdet=t=10")
    if has_photo and not confirmed_still:
        meta_chain.append("photosensitivity=bypass=1")
    meta_chain.append("metadata=mode=print:file=-")

    # Run lag-1/lag-2 SSIM unless positively still or known to have < 5 frames.
    want_lag_ssim = (not confirmed_still) and has_ssim and (nb_frames == 0 or nb_frames >= 5)
    if want_lag_ssim:
        fc = (
            f"[0:v]{scale_prefix},split=5[m][a][b][c][d];"
            f"[m]{','.join(meta_chain)}[mout];"
            "[a]trim=start_frame=1,setpts=PTS-STARTPTS[a1];"
            "[b]trim=start_frame=0,setpts=PTS-STARTPTS[b0];"
            "[a1][b0]ssim=shortest=1[s1];"
            "[c]trim=start_frame=2,setpts=PTS-STARTPTS[c2];"
            "[d]trim=start_frame=0,setpts=PTS-STARTPTS[d0];"
            "[c2][d0]ssim=shortest=1[s2]"
        )
        cmd = [
            "ffmpeg", "-hide_banner", "-v", "info",
            "-i", str(target),
            "-filter_complex", fc,
            "-map", "[mout]", "-f", "null", "-",
            "-map", "[s1]", "-f", "null", "-",
            "-map", "[s2]", "-f", "null", "-",
        ]
    else:
        vf = f"{scale_prefix},{','.join(meta_chain)}"
        cmd = [
            "ffmpeg", "-hide_banner", "-v", "info",
            "-i", str(target),
            "-an", "-vf", vf,
            "-f", "null", "-",
        ]

    rc, stdout_txt, stderr_txt = _run_ffmpeg_capture(cmd, timeout_s=timeout_s)
    frames = _parse_metadata_frames(stdout_txt)

    # Derive effective duration from last decoded PTS when container duration is missing/unknown!
    effective_dur = dur
    if effective_dur <= 0.0 and frames:
        last_pts = float(frames[-1].get("pts_time") or 0.0)
        frame_step = 1.0 / max(1.0, fps)
        effective_dur = max(last_pts + frame_step, len(frames) * frame_step)

    blacks, freezes = _parse_intervals_from_stderr(stderr_txt, effective_dur)

    # Fallback edge-sharpness pass if blurdetect is absent
    edge_mean = None
    if not has_blur and rc == 0 and has_signal:
        edge_cmd = [
            "ffmpeg", "-hide_banner", "-v", "info",
            "-i", str(target), "-an",
            "-vf", f"{scale_prefix},convolution=0 -1 0 -1 4 -1 0 -1 0:0 -1 0 -1 4 -1 0 -1 0:0 -1 0 -1 4 -1 0 -1 0:0 -1 0 -1 4 -1 0 -1 0,signalstats,metadata=mode=print:file=-",
            "-f", "null", "-",
        ]
        erc, eout, _eerr = _run_ffmpeg_capture(edge_cmd, timeout_s=timeout_s)
        if erc == 0:
            eframes = _parse_metadata_frames(eout)
            ey = [f["lavfi.signalstats.YAVG"] for f in eframes if isinstance(f.get("lavfi.signalstats.YAVG"), float)]
            if ey:
                edge_mean = sum(ey) / len(ey)

    # Extract lag-1 & lag-2 SSIM ordered by filter node index in filter_complex
    ssim_matches = sorted(
        ((int(m.group("idx")), float(m.group("all"))) for m in _SSIM_RE.finditer(stderr_txt)),
        key=lambda x: x[0],
    )
    lag1_ssim = ssim_matches[0][1] if len(ssim_matches) >= 1 else None
    lag2_ssim = ssim_matches[1][1] if len(ssim_matches) >= 2 else None

    # Only expect metadata=mode=print lines when at least one metadata-attaching filter ran;
    # otherwise fall back to FFmpeg's decoded frame counter in stderr.
    has_meta_emitter = has_blur or has_block or has_signal or has_scdet or has_photo
    stderr_frame_matches = re.findall(r"frame=\s*(\d+)", stderr_txt)
    decoded_frame_count = len(frames) if has_meta_emitter else (
        int(stderr_frame_matches[-1]) if stderr_frame_matches else len(frames)
    )
    is_still = confirmed_still or (decoded_frame_count <= 1 and not probe.get("has_audio"))
    decode_errors = bool(_DECODE_ERR_RE.search(stderr_txt)) or rc != 0 or decoded_frame_count == 0
    return {
        "returncode": rc,
        "decode_errors": decode_errors,
        "is_still": is_still,
        "effective_duration_s": round(effective_dur, 6),
        "frame_count": decoded_frame_count,
        "frames": frames,
        "blacks": blacks,
        "freezes": freezes,
        "lag1_ssim": lag1_ssim,
        "lag2_ssim": lag2_ssim,
        "edge_mean_fallback": edge_mean,
        "has_blurdetect": has_blur,
        "has_blockdetect": has_block,
        "has_signalstats": has_signal,
        "has_blackdetect": has_black,
        "has_freezedetect": has_freeze,
        "has_scdet": has_scdet,
        "has_photosensitivity": has_photo,
        "has_ssim": has_ssim,
        "stderr_tail": rocko_media.sanitize_text(stderr_txt[-1200:], 1200, keep_newlines=True),
    }


def _analyze_reference_compare(
    target: Path,
    reference: Path,
    filters_avail: set[str],
    *,
    timeout_s: float = 120.0,
) -> dict:
    """Measure SSIM, PSNR, and optional libvmaf against mezzanine reference."""
    if "ssim" not in filters_avail:
        return {"ok": False, "ssim": None, "psnr": None, "vmaf": None, "error": "ssim filter unavailable"}
    ref_path = rocko_media.validate_safe_path(reference, must_exist=True, check_hardlink=True, label="reference_path")
    fc = "[0:v]format=yuv420p,split=2[a1][a2];[1:v]format=yuv420p,split=2[b1][b2];[a1][b1]ssim=shortest=1[s];[a2][b2]psnr=shortest=1[p]"
    cmd = [
        "ffmpeg", "-hide_banner", "-v", "info",
        "-i", str(target),
        "-i", str(ref_path),
        "-filter_complex", fc,
        "-map", "[s]", "-f", "null", "-",
        "-map", "[p]", "-f", "null", "-",
    ]
    rc, _out, err = _run_ffmpeg_capture(cmd, timeout_s=timeout_s)
    ssim_val = None
    psnr_val = None
    if rc == 0:
        ms = _SSIM_ANY_RE.search(err)
        if ms:
            ssim_val = float(ms.group("all"))
        mp = _PSNR_RE.search(err)
        if mp:
            raw_p = mp.group("avg").lower()
            psnr_val = 100.0 if raw_p == "inf" else float(raw_p)

    vmaf_val = None
    if "libvmaf" in filters_avail:
        vcmd = [
            "ffmpeg", "-hide_banner", "-v", "info",
            "-i", str(target),
            "-i", str(ref_path),
            "-lavfi", "libvmaf=shortest=1",
            "-f", "null", "-",
        ]
        vrc, _vout, verr = _run_ffmpeg_capture(vcmd, timeout_s=timeout_s)
        if vrc == 0:
            mv = _VMAF_RE.search(verr)
            if mv:
                vmaf_val = float(mv.group("score"))

    ok = (rc == 0) and (ssim_val is not None)
    err_msg = "" if ok else rocko_media.sanitize_text(err[-400:] or f"rc={rc}, missing SSIM output", 400)
    return {"ok": ok, "ssim": ssim_val, "psnr": psnr_val, "vmaf": vmaf_val, "error": err_msg}


def _analyze_audio(
    target: Path,
    duration_s: float,
    filters_avail: set[str] | None = None,
    *,
    timeout_s: float = 120.0,
) -> dict:
    """Measure EBU R128 loudness & true peak, astats, and silencedetect in one audio pass."""
    if filters_avail is not None and "ebur128" not in filters_avail:
        return {"ok": True, "missing_filter": "ebur128", "integrated_lufs": None, "true_peak_db": None, "silences": []}
    cmd = [
        "ffmpeg", "-hide_banner", "-v", "info",
        "-i", str(target),
        "-vn",
        "-af", "ebur128=peak=true,astats=metadata=1:reset=0,silencedetect=n=-50dB:d=0.5",
        "-f", "null", "-",
    ]
    rc, _out, err = _run_ffmpeg_capture(cmd, timeout_s=timeout_s)
    if rc != 0 or _DECODE_ERR_RE.search(err):
        return {"ok": False, "error": rocko_media.sanitize_text(err[-600:], 600)}

    integrated_lufs: float | None = None
    true_peak_db: float | None = None
    lra_lu: float | None = None

    in_summary = False
    section = ""
    for line in err.splitlines():
        if "Summary:" in line:
            in_summary = True
            section = ""
            continue
        if in_summary:
            stripped = line.strip()
            if stripped.startswith("Integrated loudness:"):
                section = "integrated"
            elif stripped.startswith("Loudness range:"):
                section = "lra"
            elif stripped.startswith("True peak:"):
                section = "peak"
            elif section == "integrated" and stripped.startswith("I:"):
                m = re.search(r"(-?[0-9]+(?:\.[0-9]+)?)\s*LUFS", stripped)
                if m:
                    integrated_lufs = float(m.group(1))
            elif section == "lra" and stripped.startswith("LRA:"):
                m = re.search(r"(-?[0-9]+(?:\.[0-9]+)?)\s*LU", stripped)
                if m:
                    lra_lu = float(m.group(1))
            elif section == "peak" and stripped.startswith("Peak:"):
                m = re.search(r"(-?[0-9]+(?:\.[0-9]+)?)\s*dBFS", stripped)
                if m:
                    true_peak_db = float(m.group(1))

    # Parse Overall astats block
    overall_peak_db: float | None = None
    overall_rms_db: float | None = None
    overall_dc: float | None = None
    overall_flat: float | None = None
    in_overall = False
    for line in err.splitlines():
        if "] Overall" in line:
            in_overall = True
            continue
        if in_overall:
            if "Peak level dB:" in line:
                m = re.search(r"(-?[0-9]+(?:\.[0-9]+)?|-inf)", line.split("Peak level dB:", 1)[1])
                if m and m.group(1) != "-inf":
                    overall_peak_db = float(m.group(1))
            elif "RMS level dB:" in line:
                m = re.search(r"(-?[0-9]+(?:\.[0-9]+)?|-inf)", line.split("RMS level dB:", 1)[1])
                if m and m.group(1) != "-inf":
                    overall_rms_db = float(m.group(1))
            elif "DC offset:" in line:
                m = re.search(r"(-?[0-9]+(?:\.[0-9]+)?)", line.split("DC offset:", 1)[1])
                if m:
                    overall_dc = float(m.group(1))
            elif "Flat factor:" in line:
                m = re.search(r"(-?[0-9]+(?:\.[0-9]+)?)", line.split("Flat factor:", 1)[1])
                if m:
                    overall_flat = float(m.group(1))

    silences: list[tuple[float, float, float]] = []
    open_s: float | None = None
    for line in err.splitlines():
        ms = _SILENCE_START_RE.search(line)
        if ms:
            open_s = max(0.0, float(ms.group("start")))
            continue
        me = _SILENCE_END_RE.search(line)
        if me:
            end_s = float(me.group("end"))
            dur_s = float(me.group("dur"))
            start_s = open_s if open_s is not None else max(0.0, end_s - dur_s)
            silences.append((start_s, end_s, dur_s))
            open_s = None
    if open_s is not None and duration_s > open_s:
        silences.append((open_s, duration_s, duration_s - open_s))

    return {
        "ok": True,
        "integrated_lufs": integrated_lufs,
        "true_peak_db": true_peak_db,
        "lra_lu": lra_lu,
        "astats_peak_db": overall_peak_db,
        "astats_rms_db": overall_rms_db,
        "astats_dc_offset": overall_dc,
        "astats_flat_factor": overall_flat,
        "silences": silences,
    }


def _detect_luma_flashes(frames: list[dict], fps: float) -> tuple[int, list[tuple[int, int]]]:
    """WCAG 2.3.1-inspired luminance flash counter: >= 3 opposing large luma jumps in any 1.0s window."""
    if len(frames) < 4:
        return 0, []
    yavgs = [
        (f["frame"], float(f.get("pts_time", f["frame"] / max(1.0, fps))), float(f["lavfi.signalstats.YAVG"]))
        for f in frames
        if isinstance(f.get("lavfi.signalstats.YAVG"), float)
    ]
    if len(yavgs) < 4:
        return 0, []

    # Opposing transitions of >= 44 luma units (~20% of 16..235 range)
    flash_events: list[tuple[float, int]] = []
    last_dir = 0
    for i in range(1, len(yavgs)):
        delta = yavgs[i][2] - yavgs[i - 1][2]
        if abs(delta) >= 44.0:
            direction = 1 if delta > 0 else -1
            if last_dir != 0 and direction != last_dir:
                flash_events.append((yavgs[i][1], yavgs[i][0]))
            last_dir = direction

    # Sliding 1.0-second window count of opposing flash reversals (2 reversals = 1 full up-down flash,
    # 6 reversals = 3 flashes/sec; also flag >= 5 rapid opposing jumps >= 44 luma in 1s).
    max_flashes_per_sec = 0
    risky_windows: list[tuple[int, int]] = []
    left = 0
    for right in range(len(flash_events)):
        while flash_events[right][0] - flash_events[left][0] > 1.0:
            left += 1
        # Each pair of opposing reversals is 1 general flash
        reversals = right - left + 1
        flashes = (reversals + 1) // 2
        if flashes > max_flashes_per_sec:
            max_flashes_per_sec = flashes
        if flashes >= 3:
            sf = flash_events[left][1]
            ef = flash_events[right][1]
            if not risky_windows or sf > risky_windows[-1][1] + int(fps):
                risky_windows.append((sf, ef))
            else:
                risky_windows[-1] = (risky_windows[-1][0], ef)
    return max_flashes_per_sec, risky_windows


def _detect_luma_flicker(frames: list[dict]) -> dict:
    """Detect rapid alternating luminance flicker via luma-delta sign changes."""
    yavgs = [
        (f["frame"], float(f["lavfi.signalstats.YAVG"]))
        for f in frames
        if isinstance(f.get("lavfi.signalstats.YAVG"), float)
    ]
    if len(yavgs) < 6:
        return {"sign_flip_ratio": 0.0, "mean_oscillation": 0.0, "flip_count": 0, "start_frame": 0, "end_frame": 0}

    deltas = [(yavgs[i][0], yavgs[i][1] - yavgs[i - 1][1]) for i in range(1, len(yavgs))]
    flips = 0
    osc_mags: list[float] = []
    first_flip = 0
    last_flip = 0
    for i in range(1, len(deltas)):
        d_prev = deltas[i - 1][1]
        d_cur = deltas[i][1]
        if abs(d_prev) >= 6.0 and abs(d_cur) >= 6.0 and (d_prev * d_cur < 0):
            flips += 1
            osc_mags.append(0.5 * (abs(d_prev) + abs(d_cur)))
            if first_flip == 0:
                first_flip = deltas[i - 1][0]
            last_flip = deltas[i][0]

    total_pairs = max(1, len(deltas) - 1)
    ratio = flips / total_pairs
    mean_osc = (sum(osc_mags) / len(osc_mags)) if osc_mags else 0.0
    return {
        "sign_flip_ratio": round(ratio, 4),
        "mean_oscillation": round(mean_osc, 4),
        "flip_count": flips,
        "start_frame": first_flip,
        "end_frame": last_flip,
    }


def _invoke_neural_hook(hooks: dict | None, name: str, context: dict) -> dict | None:
    if not isinstance(hooks, dict):
        return None
    fn = hooks.get(name)
    if not callable(fn):
        return None
    res = fn(context)
    return res if isinstance(res, dict) else None


def quality_score(
    target: Path | str,
    *,
    profile: str = "web",
    axes: list[str] | tuple[str, ...] | None = None,
    planned_exemptions: dict | None = None,
    reference_path: Path | str | None = None,
    beat_times_s: list[float] | None = None,
    caption_wpm: float | None = None,
    neural_plugins: dict | None = None,
    timeout_s: float = 120.0,
) -> dict:
    """Evaluate media across all 7 quality axes with honest coverage & technical_pass ceiling."""
    target_path = rocko_media.validate_safe_path(target, must_exist=True, check_hardlink=True, label="target")
    if not target_path.is_file():
        raise CriticError("critic.not_a_file", f"Target is not a regular file: {target_path}")

    cfg = PROFILES.get(str(profile or "web").lower(), PROFILES["web"])
    selected_axes = set(ALL_AXES) if axes is None else {a for a in axes if a in ALL_AXES}
    exempt = planned_exemptions if isinstance(planned_exemptions, dict) else {}
    ref_path = reference_path or exempt.get("reference_path")
    beats = beat_times_s if beat_times_s is not None else exempt.get("beat_times_s")
    cap_wpm = caption_wpm if caption_wpm is not None else exempt.get("caption_wpm")

    defects: list[dict] = []
    axis_reports: dict[str, dict] = {}
    metrics: dict = {}

    # Probe container & stream metadata first
    try:
        probe = rocko_ffmpeg.probe_media(target_path, timeout_s=min(30.0, timeout_s))
    except rocko_ffmpeg.FFmpegError as exc:
        defects.append(
            _defect("decode_error", "integrity", "hard_fail", 0, 0, 1.0, 0.0, 1.0, f"ffprobe failed: {exc}")
        )
        for ax in ALL_AXES:
            axis_reports[ax] = {
                "axis": ax,
                "status": "measured" if ax == "integrity" else "unavailable",
                "score": 0.0 if ax == "integrity" else None,
                "reason": "Container failed ffprobe" if ax != "integrity" else "Probe error",
                "metrics": {},
            }
        return {
            "verdict": "reject",
            "score": 0.0,
            "coverage": round(1.0 / 7.0, 4),
            "profile": profile,
            "axes": [axis_reports[a] for a in ALL_AXES],
            "defects": defects,
            "metrics": {"probe_error": str(exc)},
        }

    metrics["probe"] = probe
    fps = _fps_float(probe)
    dur = float(probe.get("duration_s") or 0.0)
    filters_avail = _available_filters()

    # Single-pass video analysis if video stream exists
    video_info: dict | None = None
    if probe.get("has_video") and (
        selected_axes & {"integrity", "sharpness_compression", "exposure_color", "temporal_stability", "pacing_safety"}
    ):
        video_info = _analyze_video_single_pass(target_path, probe, filters_avail, timeout_s=timeout_s)
        if dur <= 0.0 and video_info.get("effective_duration_s", 0.0) > 0.0:
            dur = float(video_info["effective_duration_s"])

    # ------------------------------------------------------------------
    # Axis 1: Integrity
    # ------------------------------------------------------------------
    if "integrity" in selected_axes:
        int_score = 1.0
        int_metrics: dict = {"duration_s": dur, "has_video": probe["has_video"], "has_audio": probe["has_audio"]}
        missing_int_filters: list[str] = []
        if video_info is not None:
            int_metrics["decoded_frames"] = video_info["frame_count"]
            int_metrics["black_intervals"] = len(video_info["blacks"])
            int_metrics["freeze_intervals"] = len(video_info["freezes"])
            if video_info["decode_errors"]:
                int_score = 0.0
                defects.append(
                    _defect(
                        "decode_error", "integrity", "hard_fail", 0, max(0, video_info["frame_count"] - 1),
                        1.0, 0.0, 1.0, f"Video decode error (rc={video_info['returncode']})",
                    )
                )
            else:
                if not video_info["is_still"]:
                    if not video_info.get("has_blackdetect"):
                        missing_int_filters.append("blackdetect")
                    if not video_info.get("has_freezedetect"):
                        missing_int_filters.append("freezedetect")
                # Expected duration check (> 1 frame tolerance)
                exp_dur = exempt.get("expected_duration_s")
                if isinstance(exp_dur, (int, float)) and exp_dur > 0:
                    frame_tol = 1.0 / max(1.0, fps)
                    diff_s = abs(dur - float(exp_dur))
                    int_metrics["duration_diff_s"] = round(diff_s, 4)
                    if diff_s > frame_tol * 1.05:
                        int_score = min(int_score, 0.2)
                        defects.append(
                            _defect(
                                "duration_mismatch", "integrity", "hard_fail", 0, max(0, video_info["frame_count"] - 1),
                                diff_s, frame_tol, 0.98,
                                f"Duration {dur:.3f}s differs from expected {exp_dur:.3f}s by {diff_s:.3f}s (>1 frame)",
                            )
                        )
                # Unplanned black >= 0.1s
                for bs, be, bdur in video_info["blacks"]:
                    if bdur >= 0.1 and not _is_exempt(bs, be, exempt.get("black_ranges")):
                        int_score = min(int_score, 0.1)
                        defects.append(
                            _defect(
                                "black_dropout", "integrity", "hard_fail",
                                int(round(bs * fps)), int(round(be * fps)),
                                bdur, 0.1, 0.98,
                                f"Unplanned black dropout {bdur:.2f}s ({bs:.2f}s-{be:.2f}s)",
                            )
                        )
                # Unplanned freeze >= 0.5s
                if not video_info["is_still"]:
                    for fs, fe, fdur in video_info["freezes"]:
                        if fdur >= 0.5 and not _is_exempt(fs, fe, exempt.get("freeze_ranges")):
                            int_score = min(int_score, 0.1)
                            defects.append(
                                _defect(
                                    "freeze_frame", "integrity", "hard_fail",
                                    int(round(fs * fps)), int(round(fe * fps)),
                                    fdur, 0.5, 0.95,
                                    f"Unplanned freeze frame {fdur:.2f}s ({fs:.2f}s-{fe:.2f}s)",
                                )
                            )
        elif not probe.get("has_audio"):
            int_score = 0.0
            defects.append(_defect("decode_error", "integrity", "hard_fail", 0, 0, 1.0, 0.0, 1.0, "No video or audio streams"))

        if missing_int_filters and not any(d["axis"] == "integrity" and d["severity"] == "hard_fail" for d in defects):
            axis_reports["integrity"] = {
                "axis": "integrity",
                "status": "unavailable",
                "score": None,
                "reason": f"Missing required integrity filter(s): {', '.join(missing_int_filters)}",
                "metrics": int_metrics,
            }
        else:
            axis_reports["integrity"] = {
                "axis": "integrity",
                "status": "measured",
                "score": round(int_score, 4),
                "metrics": int_metrics,
            }
    else:
        axis_reports["integrity"] = {"axis": "integrity", "status": "unavailable", "score": None, "reason": "Not requested", "metrics": {}}

    # ------------------------------------------------------------------
    # Axis 2: Sharpness & Compression
    # ------------------------------------------------------------------
    if "sharpness_compression" in selected_axes and video_info is not None and video_info["frames"]:
        frames = video_info["frames"]
        blurs = [float(f["lavfi.blur"]) for f in frames if isinstance(f.get("lavfi.blur"), float)]
        blocks = [float(f["lavfi.block"]) for f in frames if isinstance(f.get("lavfi.block"), float)]
        sharp_score = 1.0
        sharp_metrics: dict = {}
        has_sharp_signal = False

        if blurs:
            has_sharp_signal = True
            blur_mean = sum(blurs) / len(blurs)
            blur_p90 = sorted(blurs)[min(len(blurs) - 1, int(0.9 * len(blurs)))]
            sharp_metrics["blur_mean"] = round(blur_mean, 4)
            sharp_metrics["blur_p90"] = round(blur_p90, 4)
            if blur_mean >= cfg["blur_error"]:
                sharp_score = min(sharp_score, max(0.15, 1.0 - (blur_mean - cfg["blur_warn"]) / 25.0))
                defects.append(
                    _defect(
                        "blur", "sharpness_compression", "error", 0, len(frames) - 1,
                        blur_mean, cfg["blur_error"], 0.92,
                        f"Excessive blur detected (mean={blur_mean:.2f}, limit={cfg['blur_error']})",
                    )
                )
            elif blur_mean >= cfg["blur_warn"]:
                sharp_score = min(sharp_score, 0.80)
                defects.append(
                    _defect(
                        "blur", "sharpness_compression", "warning", 0, len(frames) - 1,
                        blur_mean, cfg["blur_warn"], 0.80,
                        f"Soft focus / mild blur (mean={blur_mean:.2f})",
                    )
                )
        elif video_info.get("edge_mean_fallback") is not None:
            has_sharp_signal = True
            em = float(video_info["edge_mean_fallback"])
            sharp_metrics["laplacian_edge_mean"] = round(em, 4)
            if em < 2.0:
                sharp_score = min(sharp_score, 0.45)
                defects.append(
                    _defect("blur", "sharpness_compression", "error", 0, len(frames) - 1, em, 2.0, 0.85, f"Low Laplacian edge energy ({em:.2f})")
                )

        if blocks:
            has_sharp_signal = True
            block_mean = sum(blocks) / len(blocks)
            sharp_metrics["block_mean"] = round(block_mean, 4)
            if block_mean >= cfg["block_error"]:
                sharp_score = min(sharp_score, 0.55)
                defects.append(
                    _defect(
                        "blocking", "sharpness_compression", "error", 0, len(frames) - 1,
                        block_mean, cfg["block_error"], 0.85,
                        f"Compression blocking detected (mean={block_mean:.2f})",
                    )
                )

        if ref_path is not None:
            has_sharp_signal = True
            ref_m = _analyze_reference_compare(target_path, Path(ref_path), filters_avail, timeout_s=timeout_s)
            sharp_metrics["reference"] = ref_m
            if ref_m.get("ssim") is None:
                # Explicit failure when a requested reference comparison produces no SSIM!
                sharp_score = 0.0
                defects.append(
                    _defect(
                        "reference_compare_failed", "sharpness_compression", "error", 0, len(frames) - 1,
                        0.0, cfg["ssim_min"], 1.0,
                        f"Reference comparison produced no SSIM: {ref_m.get('error') or 'unknown failure'}",
                    )
                )
            elif ref_m["ssim"] < cfg["ssim_min"]:
                sharp_score = min(sharp_score, max(0.2, float(ref_m["ssim"])))
                defects.append(
                    _defect(
                        "encode_loss", "sharpness_compression", "error", 0, len(frames) - 1,
                        ref_m["ssim"], cfg["ssim_min"], 0.98,
                        f"SSIM vs reference {ref_m['ssim']:.4f} below {cfg['ssim_min']}",
                    )
                )
            if ref_m.get("vmaf") is not None and ref_m["vmaf"] < cfg["vmaf_min"]:
                sharp_score = min(sharp_score, max(0.2, float(ref_m["vmaf"]) / 100.0))
                defects.append(
                    _defect(
                        "vmaf_low", "sharpness_compression", "error", 0, len(frames) - 1,
                        ref_m["vmaf"], cfg["vmaf_min"], 0.98,
                        f"VMAF vs reference {ref_m['vmaf']:.2f} below {cfg['vmaf_min']}",
                    )
                )

        # Optional neural DOVER / Q-Align hook (accept ONLY valid finite score in [0, 1])
        aes_res = _invoke_neural_hook(neural_plugins, "aesthetic", {"target": str(target_path), "probe": probe})
        aes_s = _extract_valid_score(aes_res)
        if aes_s is not None:
            has_sharp_signal = True
            sharp_metrics["neural_aesthetic"] = aes_res
            sharp_score = 0.6 * sharp_score + 0.4 * aes_s
        elif aes_res is not None:
            sharp_metrics["neural_aesthetic_error"] = aes_res

        if not has_sharp_signal:
            axis_reports["sharpness_compression"] = {
                "axis": "sharpness_compression",
                "status": "unavailable",
                "score": None,
                "reason": "Missing required sharpness/compression detector filters (blurdetect/blockdetect/signalstats)",
                "metrics": sharp_metrics,
            }
        else:
            axis_reports["sharpness_compression"] = {
                "axis": "sharpness_compression",
                "status": "measured",
                "score": round(sharp_score, 4),
                "metrics": sharp_metrics,
            }
    else:
        axis_reports["sharpness_compression"] = {
            "axis": "sharpness_compression",
            "status": "unavailable",
            "score": None,
            "reason": "No video frames decoded" if "sharpness_compression" in selected_axes else "Not requested",
            "metrics": {},
        }

    # ------------------------------------------------------------------
    # Axis 3: Exposure & Color
    # ------------------------------------------------------------------
    if "exposure_color" in selected_axes and video_info is not None and video_info["frames"]:
        frames = video_info["frames"]
        brngs = [float(f["lavfi.signalstats.BRNG"]) for f in frames if isinstance(f.get("lavfi.signalstats.BRNG"), float)]
        yhighs = [float(f["lavfi.signalstats.YHIGH"]) for f in frames if isinstance(f.get("lavfi.signalstats.YHIGH"), float)]
        ylows = [float(f["lavfi.signalstats.YLOW"]) for f in frames if isinstance(f.get("lavfi.signalstats.YLOW"), float)]
        yavgs = [float(f["lavfi.signalstats.YAVG"]) for f in frames if isinstance(f.get("lavfi.signalstats.YAVG"), float)]
        satmaxs = [float(f["lavfi.signalstats.SATMAX"]) for f in frames if isinstance(f.get("lavfi.signalstats.SATMAX"), float)]

        if not video_info.get("has_signalstats") or not yavgs or not brngs:
            axis_reports["exposure_color"] = {
                "axis": "exposure_color",
                "status": "unavailable",
                "score": None,
                "reason": "Missing required signalstats detector output",
                "metrics": {},
            }
        else:
            exp_score = 1.0
            n_sig = len(yavgs)
            brng_over_frames = sum(1 for b in brngs if b > cfg["brng_pixel_limit"])
            brng_ratio = brng_over_frames / len(brngs)

            # Clipped frame: highlights pinned near ceiling (>=248) or shadows crushed (<=8) with extreme YAVG or high BRNG
            clipped_frames = 0
            for f in frames:
                yh = f.get("lavfi.signalstats.YHIGH")
                yl = f.get("lavfi.signalstats.YLOW")
                ya = f.get("lavfi.signalstats.YAVG")
                br = f.get("lavfi.signalstats.BRNG", 0.0)
                if isinstance(yh, float) and isinstance(yl, float) and isinstance(ya, float):
                    if (yh >= 248.0 and (ya >= 190.0 or (isinstance(br, float) and br > 0.05))) or (
                        yl <= 8.0 and ya <= 26.0
                    ):
                        clipped_frames += 1
            clip_ratio = clipped_frames / n_sig

            exp_metrics = {
                "yavg_mean": round(sum(yavgs) / n_sig, 3),
                "ylow_min": round(min(ylows), 3) if ylows else None,
                "yhigh_max": round(max(yhighs), 3) if yhighs else None,
                "satmax_max": round(max(satmaxs), 3) if satmaxs else None,
                "brng_max": round(max(brngs), 4),
                "brng_over_frame_ratio": round(brng_ratio, 4),
                "clipped_frame_ratio": round(clip_ratio, 4),
            }

            if clip_ratio > cfg["clip_frame_ratio_limit"]:
                exp_score = min(exp_score, max(0.2, 1.0 - clip_ratio * 0.8))
                defects.append(
                    _defect(
                        "exposure_clipping", "exposure_color", "error", 0, len(frames) - 1,
                        clip_ratio, cfg["clip_frame_ratio_limit"], 0.94,
                        f"Clipped highlights/shadows on {clip_ratio * 100:.1f}% of frames (limit {cfg['clip_frame_ratio_limit'] * 100:.0f}%)",
                    )
                )
            is_full_range_web = (str(profile).lower() != "broadcast" and str(probe.get("color_range") or "").lower() == "pc")
            if (not is_full_range_web) and brng_ratio > cfg["brng_frame_ratio_limit"]:
                exp_score = min(exp_score, max(0.35, 1.0 - brng_ratio * 0.6))
                defects.append(
                    _defect(
                        "broadcast_range_exceeded", "exposure_color", "error", 0, len(frames) - 1,
                        brng_ratio, cfg["brng_frame_ratio_limit"], 0.92,
                        f"Out-of-range pixels (>1%) on {brng_ratio * 100:.1f}% of frames",
                    )
                )

            axis_reports["exposure_color"] = {
                "axis": "exposure_color",
                "status": "measured",
                "score": round(exp_score, 4),
                "metrics": exp_metrics,
            }
    else:
        axis_reports["exposure_color"] = {
            "axis": "exposure_color",
            "status": "unavailable",
            "score": None,
            "reason": "No video frames decoded" if "exposure_color" in selected_axes else "Not requested",
            "metrics": {},
        }

    # ------------------------------------------------------------------
    # Axis 4: Temporal Stability
    # ------------------------------------------------------------------
    if "temporal_stability" in selected_axes and video_info is not None and not video_info["is_still"] and len(video_info["frames"]) >= 4:
        lag1 = video_info.get("lag1_ssim")
        lag2 = video_info.get("lag2_ssim")
        has_yavg_series = sum(
            1 for f in video_info["frames"] if isinstance(f.get("lavfi.signalstats.YAVG"), float)
        ) >= 6
        if (lag1 is None or lag2 is None) and not has_yavg_series:
            axis_reports["temporal_stability"] = {
                "axis": "temporal_stability",
                "status": "unavailable",
                "score": None,
                "reason": "Missing required temporal stability detectors (ssim / signalstats)",
                "metrics": {},
            }
        else:
            flick = _detect_luma_flicker(video_info["frames"])
            temp_score = 1.0
            temp_metrics = {
                "lag1_ssim": round(lag1, 4) if lag1 is not None else None,
                "lag2_ssim": round(lag2, 4) if lag2 is not None else None,
                "lag_gap": round(lag2 - lag1, 4) if (lag1 is not None and lag2 is not None) else None,
                **flick,
            }

            ssim_flicker = (lag1 is not None and lag2 is not None and (lag2 - lag1) >= 0.04)
            luma_flicker = (flick["sign_flip_ratio"] >= 0.25 and flick["mean_oscillation"] >= 8.0 and flick["flip_count"] >= 4)

            if ssim_flicker or luma_flicker:
                gap = (lag2 - lag1) if (lag1 is not None and lag2 is not None) else 0.0
                severity_mag = max(gap * 4.0, flick["sign_flip_ratio"] * 0.8)
                temp_score = min(temp_score, max(0.2, 1.0 - min(0.8, severity_mag)))
                defects.append(
                    _defect(
                        "flicker", "temporal_stability", "error",
                        flick["start_frame"], max(flick["end_frame"], len(video_info["frames"]) - 1),
                        gap if ssim_flicker else flick["sign_flip_ratio"],
                        0.04 if ssim_flicker else 0.25,
                        0.95 if (ssim_flicker and luma_flicker) else 0.88,
                        f"Temporal flicker detected (lag1={lag1}, lag2={lag2}, sign_flip_ratio={flick['sign_flip_ratio']})",
                    )
                )

            # Optional DINOv2 subject similarity hook (valid finite score in [0, 1] only)
            dino_res = _invoke_neural_hook(neural_plugins, "temporal", {"target": str(target_path), "probe": probe})
            ds = _extract_valid_score(dino_res)
            if ds is not None:
                temp_metrics["neural_temporal"] = dino_res
                temp_score = 0.6 * temp_score + 0.4 * ds
            elif dino_res is not None:
                temp_metrics["neural_temporal_error"] = dino_res

            axis_reports["temporal_stability"] = {
                "axis": "temporal_stability",
                "status": "measured",
                "score": round(temp_score, 4),
                "metrics": temp_metrics,
            }
    else:
        axis_reports["temporal_stability"] = {
            "axis": "temporal_stability",
            "status": "unavailable",
            "score": None,
            "reason": "Requires multi-frame video" if "temporal_stability" in selected_axes else "Not requested",
            "metrics": {},
        }

    # ------------------------------------------------------------------
    # Axis 5: Audio & Sync
    # ------------------------------------------------------------------
    if "audio_sync" in selected_axes and probe.get("has_audio"):
        audio_m = _analyze_audio(target_path, dur, filters_avail, timeout_s=timeout_s)
        aud_score = 1.0
        if not audio_m.get("ok"):
            aud_score = 0.0
            defects.append(_defect("decode_error", "audio_sync", "hard_fail", 0, 0, 1.0, 0.0, 0.95, f"Audio decode failed: {audio_m.get('error', '')}"))
            axis_reports["audio_sync"] = {
                "axis": "audio_sync",
                "status": "measured",
                "score": 0.0,
                "metrics": audio_m,
            }
        elif audio_m.get("missing_filter") or audio_m.get("integrated_lufs") is None:
            axis_reports["audio_sync"] = {
                "axis": "audio_sync",
                "status": "unavailable",
                "score": None,
                "reason": f"Missing required audio loudness measurement ({audio_m.get('missing_filter') or 'ebur128 produced no summary'})",
                "metrics": audio_m,
            }
        else:
            lufs = audio_m.get("integrated_lufs")
            tp = audio_m.get("true_peak_db")
            target_lufs = cfg["target_lufs"]
            lufs_tol = cfg["lufs_tolerance"]
            max_tp = cfg["max_true_peak_db"]

            if lufs is not None and abs(lufs - target_lufs) > lufs_tol:
                err_db = abs(lufs - target_lufs)
                aud_score = min(aud_score, max(0.25, 1.0 - (err_db - lufs_tol) / 12.0))
                defects.append(
                    _defect(
                        "audio_loudness", "audio_sync", "error", 0, max(0, int(round(dur * fps))),
                        lufs, target_lufs, 0.96,
                        f"Integrated loudness {lufs:.1f} LUFS outside {target_lufs:.1f} +/- {lufs_tol:.1f} LUFS",
                    )
                )
            if tp is not None and tp > max_tp:
                aud_score = min(aud_score, max(0.2, 1.0 - (tp - max_tp) / 4.0))
                code = "audio_clipping" if tp >= -0.1 else "audio_true_peak"
                defects.append(
                    _defect(
                        code, "audio_sync", "error", 0, max(0, int(round(dur * fps))),
                        tp, max_tp, 0.97,
                        f"True peak {tp:.2f} dBTP exceeds ceiling {max_tp:.1f} dBTP",
                    )
                )
            # Check unintended silence spans (> 0.5s)
            for ss, se, sdur in audio_m.get("silences") or []:
                if sdur >= 0.5 and not _is_exempt(ss, se, exempt.get("silence_ranges")):
                    aud_score = min(aud_score, 0.72)
                    defects.append(
                        _defect(
                            "audio_silence", "audio_sync", "warning",
                            int(round(ss * fps)), int(round(se * fps)),
                            sdur, 0.5, 0.85,
                            f"Unplanned audio silence {sdur:.2f}s ({ss:.2f}s-{se:.2f}s)",
                        )
                    )
            # Stream A/V start-time offset (> 1 frame)
            offset_s = float(probe.get("stream_offset_s") or 0.0)
            audio_m["stream_offset_s"] = offset_s
            frame_dur_s = 1.0 / max(1.0, fps)
            if probe.get("has_video") and abs(offset_s) > frame_dur_s * 1.05:
                aud_score = min(aud_score, 0.5)
                defects.append(
                    _defect(
                        "av_sync_offset", "audio_sync", "error", 0, 0,
                        abs(offset_s), frame_dur_s, 0.95,
                        f"A/V stream offset {offset_s:.4f}s exceeds 1 frame ({frame_dur_s:.4f}s)",
                    )
                )

            # Optional SyncNet lip-sync neural hook
            sync_res = _invoke_neural_hook(neural_plugins, "sync", {"target": str(target_path), "probe": probe})
            if sync_res and not sync_res.get("error") and sync_res.get("ok") is not False:
                audio_m["neural_sync"] = sync_res
                off_f = sync_res.get("offset_frames")
                if not isinstance(off_f, bool) and isinstance(off_f, (int, float)) and math.isfinite(off_f) and abs(off_f) > 2:
                    aud_score = min(aud_score, 0.45)
                    defects.append(
                        _defect(
                            "lip_sync_offset", "audio_sync", "error", 0, max(0, int(round(dur * fps))),
                            abs(float(off_f)), 2.0,
                            float(sync_res.get("confidence", 0.85)),
                            f"SyncNet lip-sync offset {off_f} frames",
                        )
                    )

            axis_reports["audio_sync"] = {
                "axis": "audio_sync",
                "status": "measured",
                "score": round(aud_score, 4),
                "metrics": audio_m,
            }
    else:
        axis_reports["audio_sync"] = {
            "axis": "audio_sync",
            "status": "unavailable",
            "score": None,
            "reason": "No audio stream" if "audio_sync" in selected_axes else "Not requested",
            "metrics": {},
        }

    # ------------------------------------------------------------------
    # Axis 6: Pacing & Safety
    # ------------------------------------------------------------------
    if "pacing_safety" in selected_axes and video_info is not None and not video_info["is_still"] and video_info["frames"]:
        frames = video_info["frames"]
        has_flash_detector = bool(video_info.get("has_photosensitivity")) or (
            sum(1 for f in frames if isinstance(f.get("lavfi.signalstats.YAVG"), float)) >= 4
        )
        if not video_info.get("has_scdet") or not has_flash_detector:
            axis_reports["pacing_safety"] = {
                "axis": "pacing_safety",
                "status": "unavailable",
                "score": None,
                "reason": "Missing required pacing/safety filters (scdet / photosensitivity / signalstats)",
                "metrics": {},
            }
        else:
            pace_score = 1.0

            # Scene cuts from scdet
            cut_frames: list[tuple[int, float]] = []
            for f in frames:
                sc = f.get("lavfi.scd.score")
                if isinstance(sc, float) and sc >= 12.0 and f["frame"] > 0:
                    if not cut_frames or f["frame"] - cut_frames[-1][0] >= max(2, int(fps * 0.2)):
                        cut_frames.append((f["frame"], float(f.get("pts_time", f["frame"] / fps))))

            shot_bounds = [0.0] + [t for _, t in cut_frames] + [dur]
            shot_lengths = [round(shot_bounds[i + 1] - shot_bounds[i], 3) for i in range(len(shot_bounds) - 1) if shot_bounds[i + 1] > shot_bounds[i]]

            # Beat alignment check (+/- 2 frames tolerance)
            off_beat_cuts = 0
            beat_tol_s = 2.0 / max(1.0, fps)
            if beats and cut_frames:
                beat_list = [float(b) for b in beats]
                for cf, ct in cut_frames:
                    nearest = min(abs(ct - b) for b in beat_list)
                    if nearest > beat_tol_s:
                        off_beat_cuts += 1
                        pace_score = min(pace_score, 0.78)
                        defects.append(
                            _defect(
                                "off_beat_cut", "pacing_safety", "warning", cf, cf,
                                nearest, beat_tol_s, 0.90,
                                f"Scene cut at {ct:.3f}s is {nearest * 1000:.0f}ms off nearest beat (limit +/-2 frames)",
                            )
                        )

            # Caption WPM check
            if isinstance(cap_wpm, (int, float)) and cap_wpm > cfg["max_caption_wpm"]:
                pace_score = min(pace_score, 0.75)
                defects.append(
                    _defect(
                        "caption_wpm_high", "pacing_safety", "warning", 0, len(frames) - 1,
                        float(cap_wpm), cfg["max_caption_wpm"], 0.95,
                        f"Caption speed {cap_wpm:.0f} WPM exceeds {cfg['max_caption_wpm']:.0f} WPM limit",
                    )
                )

            # Photosensitivity & WCAG luminance flash risk (HARD FAIL!)
            photo_factors = [
                float(f["lavfi.photosensitivity.factor"])
                for f in frames
                if isinstance(f.get("lavfi.photosensitivity.factor"), float)
            ]
            photo_badness = [
                float(f["lavfi.photosensitivity.badness"])
                for f in frames
                if isinstance(f.get("lavfi.photosensitivity.badness"), float)
            ]
            min_factor = min(photo_factors) if photo_factors else 1.0
            max_badness = max(photo_badness) if photo_badness else 0.0
            luma_flashes_ps, flash_windows = _detect_luma_flashes(frames, fps)

            photo_triggered = (min_factor < 0.75) or (max_badness >= 6.0 and luma_flashes_ps >= 2)
            if photo_triggered or luma_flashes_ps >= 3:
                pace_score = 0.0
                sf, ef = flash_windows[0] if flash_windows else (0, len(frames) - 1)
                defects.append(
                    _defect(
                        "flash_risk", "pacing_safety", "hard_fail", sf, ef,
                        float(max(luma_flashes_ps, max_badness)), 3.0, 0.98,
                        f"Photosensitive flash risk detected ({luma_flashes_ps} flashes/s, photo_factor={min_factor:.3f}, badness={max_badness:.2f})",
                    )
                )

            pace_metrics = {
                "scene_cut_count": len(cut_frames),
                "shot_lengths_s": shot_lengths[:50],
                "off_beat_cuts": off_beat_cuts,
                "caption_wpm": cap_wpm,
                "photosensitivity_min_factor": round(min_factor, 4),
                "photosensitivity_max_badness": round(max_badness, 4),
                "luma_flashes_per_sec": luma_flashes_ps,
            }

            vlm_pace = _invoke_neural_hook(neural_plugins, "pacing", {"target": str(target_path), "probe": probe})
            if vlm_pace and not vlm_pace.get("error") and vlm_pace.get("ok") is not False:
                pace_metrics["neural_pacing"] = vlm_pace

            axis_reports["pacing_safety"] = {
                "axis": "pacing_safety",
                "status": "measured",
                "score": round(pace_score, 4),
                "metrics": pace_metrics,
            }
    else:
        axis_reports["pacing_safety"] = {
            "axis": "pacing_safety",
            "status": "unavailable",
            "score": None,
            "reason": "Requires multi-frame video" if "pacing_safety" in selected_axes else "Not requested",
            "metrics": {},
        }

    # ------------------------------------------------------------------
    # Axis 7: Faithfulness & Identity (Measured ONLY on valid finite neural score)
    # ------------------------------------------------------------------
    sem_res = _invoke_neural_hook(neural_plugins, "semantic", {"target": str(target_path), "probe": probe}) if "faithfulness_identity" in selected_axes else None
    id_res = _invoke_neural_hook(neural_plugins, "identity", {"target": str(target_path), "probe": probe}) if "faithfulness_identity" in selected_axes else None

    sub_scores: list[float] = []
    f_metrics: dict = {}
    hook_errors: list[str] = []
    if "faithfulness_identity" in selected_axes:
        if sem_res is not None:
            f_metrics["semantic"] = sem_res
            s = _extract_valid_score(sem_res)
            if s is not None:
                sub_scores.append(s)
                if s < 0.65:
                    defects.append(_defect("semantic_mismatch", "faithfulness_identity", "error", 0, 0, s, 0.65, 0.85, "Prompt/semantic faithfulness below threshold"))
            else:
                hook_errors.append(f"semantic:{sem_res.get('error') or 'invalid_score'}")
        if id_res is not None:
            f_metrics["identity"] = id_res
            s = _extract_valid_score(id_res)
            if s is not None:
                sub_scores.append(s)
                if s < 0.70:
                    defects.append(_defect("identity_drift", "faithfulness_identity", "error", 0, 0, s, 0.70, 0.88, "Identity consistency below threshold"))
            else:
                hook_errors.append(f"identity:{id_res.get('error') or 'invalid_score'}")

    if sub_scores:
        ax7_score = sum(sub_scores) / len(sub_scores)
        axis_reports["faithfulness_identity"] = {
            "axis": "faithfulness_identity",
            "status": "measured",
            "score": round(ax7_score, 4),
            "metrics": f_metrics,
        }
    else:
        reason = (
            f"Neural critic hook failed or returned no valid score ({', '.join(hook_errors)})"
            if hook_errors
            else "Neural critic packs (SigLIP 2 / VLM / ArcFace) are unavailable in CPU-only mode"
        )
        axis_reports["faithfulness_identity"] = {
            "axis": "faithfulness_identity",
            "status": "unavailable",
            "score": None,
            "reason": reason,
            "metrics": f_metrics,
        }

    # ------------------------------------------------------------------
    # Aggregate Score, Honest Coverage & Strict Verdict Gating
    # ------------------------------------------------------------------
    applicable_axes: set[str] = {"integrity", "faithfulness_identity"}
    if probe.get("has_video"):
        applicable_axes.update({"sharpness_compression", "exposure_color"})
        is_multi_frame = (video_info is not None and not video_info["is_still"]) or (
            video_info is None and not _is_confirmed_still(probe)
        )
        if is_multi_frame:
            applicable_axes.update({"temporal_stability", "pacing_safety"})
    if probe.get("has_audio"):
        applicable_axes.add("audio_sync")

    measured = [axis_reports[a] for a in ALL_AXES if axis_reports[a]["status"] == "measured" and axis_reports[a]["score"] is not None]
    coverage = round(len(measured) / float(len(ALL_AXES)), 4)
    if measured:
        total_w = sum(AXIS_WEIGHTS[a["axis"]] for a in measured)
        overall_score = sum(float(a["score"]) * AXIS_WEIGHTS[a["axis"]] for a in measured) / total_w
    else:
        overall_score = 0.0

    has_hard_fail = any(d["severity"] == "hard_fail" for d in defects)
    has_error = any(d["severity"] == "error" for d in defects)
    integrity_measured = axis_reports["integrity"]["status"] == "measured"
    cpu_applicable = applicable_axes - {"faithfulness_identity"}
    all_cpu_applicable_measured = all(axis_reports[a]["status"] == "measured" for a in cpu_applicable)
    all_applicable_measured = all(axis_reports[a]["status"] == "measured" for a in applicable_axes)
    has_neural_faithfulness = axis_reports["faithfulness_identity"]["status"] == "measured"

    if has_hard_fail:
        verdict = "reject"
    elif has_error:
        verdict = "repair"
    elif not measured or not integrity_measured or not all_cpu_applicable_measured:
        # Never certify pass or technical_pass if integrity or any applicable CPU gate was skipped/unavailable!
        verdict = "incomplete"
    elif overall_score < 0.75:
        verdict = "repair"
    elif all_applicable_measured:
        verdict = "pass"
    else:
        # Honesty rule: without neural packs covering Axis 7, best verdict is NEVER "pass".
        verdict = "technical_pass"

    metrics["applicable_axes"] = sorted(applicable_axes)
    metrics["measured_axes"] = [a["axis"] for a in measured]
    metrics["unavailable_axes"] = [a for a in ALL_AXES if axis_reports[a]["status"] != "measured"]
    metrics["has_neural_packs"] = has_neural_faithfulness

    return {
        "verdict": verdict,
        "score": round(overall_score, 4),
        "coverage": coverage,
        "profile": profile,
        "axes": [axis_reports[a] for a in ALL_AXES],
        "defects": defects,
        "metrics": metrics,
    }


# ---------------------------------------------------------------------------
# Quality Comparator & Repair Planner
# ---------------------------------------------------------------------------


def _axes_by_name(report: dict) -> dict[str, dict]:
    return {a["axis"]: a for a in (report.get("axes") or []) if isinstance(a, dict) and "axis" in a}


def _hard_fail_count(report: dict) -> int:
    return sum(1 for d in (report.get("defects") or []) if d.get("severity") == "hard_fail")


def _hard_fail_codes(report: dict) -> set[str]:
    return {
        str(d.get("code") or "unknown")
        for d in (report.get("defects") or [])
        if d.get("severity") == "hard_fail"
    }


def quality_compare(
    report_a: dict,
    report_b: dict,
    *,
    min_margin: float = 0.03,
    max_axis_regression: float = 0.05,
) -> dict:
    """Compare candidate B against baseline A using strict blueprint acceptance gates."""
    score_a = float(report_a.get("score") or 0.0)
    score_b = float(report_b.get("score") or 0.0)
    margin = round(score_b - score_a, 4)

    hf_a = _hard_fail_count(report_a)
    hf_b = _hard_fail_count(report_b)
    hf_codes_a = _hard_fail_codes(report_a)
    hf_codes_b = _hard_fail_codes(report_b)
    added_hf_b = sorted(hf_codes_b - hf_codes_a)
    added_hf_a = sorted(hf_codes_a - hf_codes_b)

    # Introducing ANY new hard-fail defect code (even if count stays equal) is a hard-fail regression!
    new_hard_fail_b = bool(added_hf_b) or (hf_b > hf_a)
    new_hard_fail_a = bool(added_hf_a) or (hf_a > hf_b)

    ax_a = _axes_by_name(report_a)
    ax_b = _axes_by_name(report_b)

    regressions_b: list[dict] = []
    regressions_a: list[dict] = []
    for name in ALL_AXES:
        ea = ax_a.get(name) or {}
        eb = ax_b.get(name) or {}
        ma = ea.get("status") == "measured" and ea.get("score") is not None
        mb = eb.get("status") == "measured" and eb.get("score") is not None
        if ma and not mb:
            regressions_b.append({"axis": name, "reason": "became_unavailable", "from": float(ea["score"]), "to": None, "drop": None})
        elif mb and not ma:
            regressions_a.append({"axis": name, "reason": "became_unavailable", "from": float(eb["score"]), "to": None, "drop": None})
        elif ma and mb:
            sa = float(ea["score"])
            sb = float(eb["score"])
            if sa - sb > max_axis_regression:
                regressions_b.append({"axis": name, "reason": "score_drop", "from": sa, "to": sb, "drop": round(sa - sb, 4)})
            if sb - sa > max_axis_regression:
                regressions_a.append({"axis": name, "reason": "score_drop", "from": sb, "to": sa, "drop": round(sb - sa, 4)})

    b_wins = (
        not new_hard_fail_b
        and not regressions_b
        and ((hf_a > 0 and hf_b == 0) or margin >= min_margin)
    )
    a_wins = (
        not new_hard_fail_a
        and not regressions_a
        and ((hf_b > 0 and hf_a == 0) or (-margin) >= min_margin)
    )

    if b_wins and not a_wins:
        winner = "b"
    elif a_wins and not b_wins:
        winner = "a"
    else:
        winner = "tie"

    return {
        "winner": winner,
        "margin": margin,
        "accepted_b": winner == "b",
        "hard_fails_a": hf_a,
        "hard_fails_b": hf_b,
        "new_hard_fail_codes_in_b": added_hf_b,
        "regressions": regressions_b if winner != "a" else regressions_a,
        "regressions_in_b": regressions_b,
    }


def repair_plan(report: dict, budget: dict | None = None) -> dict:
    """Map every defect in a critic report to first/fallback repair actions and job cards."""
    b = dict(budget) if isinstance(budget, dict) else {}
    max_rounds = int(b.get("max_rounds", 3))
    current_round = int(b.get("round", 0))
    no_gain_rounds = int(b.get("no_gain_rounds", 0))
    max_gpu_seconds = float(b.get("max_gpu_seconds", 600.0))
    used_gpu_seconds = float(b.get("used_gpu_seconds", 0.0))
    prev_defects = set(b.get("prev_defect_codes") or ())
    prev_actions = set(b.get("prev_actions") or ())

    verdict = str(report.get("verdict") or "repair")
    defects = list(report.get("defects") or [])

    if verdict in ("pass", "technical_pass") and not defects:
        return {
            "should_stop": True,
            "stop_reason": verdict,
            "actions": [],
            "job_cards": [],
        }
    if current_round >= max_rounds:
        return {"should_stop": True, "stop_reason": "max_rounds_reached", "actions": [], "job_cards": []}
    if no_gain_rounds >= 2:
        return {"should_stop": True, "stop_reason": "no_gain_two_rounds", "actions": [], "job_cards": []}
    if used_gpu_seconds >= max_gpu_seconds and max_gpu_seconds > 0:
        return {"should_stop": True, "stop_reason": "gpu_budget_spent", "actions": [], "job_cards": []}

    # Prioritize hard_fail -> error -> warning
    sev_order = {"hard_fail": 0, "error": 1, "warning": 2}
    ordered_defects = sorted(defects, key=lambda d: (sev_order.get(d.get("severity", "warning"), 3), d.get("start_frame", 0)))

    actions: list[dict] = []
    job_cards: list[dict] = []
    seen_codes: set[str] = set()
    repeated_same_all = bool(ordered_defects)

    for defect in ordered_defects:
        code = str(defect.get("code") or "unknown")
        if code in seen_codes:
            continue
        seen_codes.add(code)
        entry = REPAIR_CATALOG.get(
            code,
            {
                "first": {"action": "manual_review", "summary": f"Inspect defect {code}", "tool": "clip_effects", "gpu_vram_mb": 0},
                "fallback": {"action": "regenerate_span", "summary": f"Regenerate span for {code}", "tool": "generate_shot", "gpu_vram_mb": 8192},
            },
        )
        # Escalate to fallback if the same defect persisted after the first repair
        use_fallback = code in prev_defects and entry["first"]["action"] in prev_actions
        chosen = entry["fallback"] if use_fallback else entry["first"]
        if not (code in prev_defects and chosen["action"] in prev_actions):
            repeated_same_all = False

        # Respect remaining GPU budget for GPU job cards
        gpu_vram = int(chosen.get("gpu_vram_mb", 0))
        if gpu_vram > 0 and max_gpu_seconds - used_gpu_seconds <= 0:
            continue

        actions.append(
            {
                "defect_code": code,
                "axis": defect.get("axis"),
                "severity": defect.get("severity"),
                "stage": "fallback" if use_fallback else "first",
                "action": chosen["action"],
                "summary": chosen["summary"],
                "first_repair": entry["first"]["action"],
                "fallback_repair": entry["fallback"]["action"],
                "start_frame": defect.get("start_frame", 0),
                "end_frame": defect.get("end_frame", 0),
            }
        )
        job_cards.append(
            {
                "tool": chosen["tool"],
                "arguments": {
                    "repair_action": chosen["action"],
                    "defect_code": code,
                    "start_frame": defect.get("start_frame", 0),
                    "end_frame": defect.get("end_frame", 0),
                },
                "gpu_vram_mb": gpu_vram,
                "timeout_seconds": 300 if gpu_vram == 0 else 600,
            }
        )

    if repeated_same_all and prev_defects:
        return {
            "should_stop": True,
            "stop_reason": "same_defect_after_same_repair",
            "actions": actions,
            "job_cards": [],
        }

    return {
        "should_stop": False,
        "stop_reason": None,
        "actions": actions,
        "job_cards": job_cards,
    }


# ---------------------------------------------------------------------------
# Real FFmpeg Planted-Fault Qualification Harness
# ---------------------------------------------------------------------------


def _gen_clip(out_path: Path, vf_expr: str, af_expr: str, *, duration_s: float = 3.0) -> None:
    """Generate a tiny 320x180 24fps H.264/AAC clip with calibrated video & audio filters."""
    rocko_ffmpeg.run_ffmpeg(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"testsrc2=s=320x180:d={duration_s}:r=24",
            "-f", "lavfi", "-i", f"sine=f=440:d={duration_s}:r=48000",
            "-vf", vf_expr,
            "-af", af_expr,
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-shortest",
            str(out_path),
        ],
        timeout_s=60.0,
        output_path=out_path,
    )


def run_planted_fault_qualification(tmp_dir: Path | str) -> dict:
    """Generate real synthetic FFmpeg test clips with planted faults and measure recall & false-alarm rate."""
    base = rocko_media.validate_safe_path(tmp_dir, must_exist=False, check_hardlink=False, label="tmp_dir")
    base.mkdir(parents=True, exist_ok=True)

    # Calibrated -14 LUFS clean stereo audio (~ +7.8 dB over FFmpeg sine's -21.8 LUFS)
    clean_audio = "aformat=channel_layouts=stereo,volume=7.8dB"

    with tempfile.TemporaryDirectory(dir=base, prefix="critic-qual-") as work_s:
        work = Path(work_s)

        # 1. Clean baseline clips (3 distinct legal-range mastered scenes -> tests false-alarm <= 0.05)
        legal_clean = "eq=saturation=0.80,limiter=min=20:max=232:planes=7,format=yuv420p"
        clean_specs = [
            ("clean_testsrc2", legal_clean, clean_audio),
            ("clean_warm_grade", "eq=saturation=0.82:gamma=1.03,limiter=min=20:max=232:planes=7,format=yuv420p", clean_audio),
            ("clean_cool_crop", "crop=304:172:8:4,scale=320:180,eq=saturation=0.78,limiter=min=20:max=232:planes=7,format=yuv420p", clean_audio),
        ]
        clean_results: list[dict] = []
        false_alarms = 0
        for name, vf, af in clean_specs:
            p = work / f"{name}.mp4"
            _gen_clip(p, vf, af, duration_s=3.0)
            rep = quality_score(p, profile="web")
            alarm = rep["verdict"] != "technical_pass" or bool(rep["defects"])
            if alarm:
                false_alarms += 1
            clean_results.append(
                {
                    "name": name,
                    "verdict": rep["verdict"],
                    "score": rep["score"],
                    "defects": [d["code"] for d in rep["defects"]],
                    "false_alarm": alarm,
                }
            )

        # 2. Planted fault clips (7 distinct fault families, starting from clean legal-range base)
        fault_specs: list[tuple[str, set[str], bool, str, str]] = [
            (
                "black_dropout",
                {"black_dropout"},
                True,
                f"{legal_clean},drawbox=x=0:y=0:w=iw:h=ih:color=black@1.0:t=fill:enable='between(t,1.0,1.4)'",
                clean_audio,
            ),
            (
                "freeze_frame",
                {"freeze_frame"},
                True,
                legal_clean,
                clean_audio,
            ),
            (
                "severe_blur",
                {"blur"},
                False,
                f"{legal_clean},gblur=sigma=12",
                clean_audio,
            ),
            (
                "exposure_clipping",
                {"exposure_clipping", "broadcast_range_exceeded"},
                False,
                "eq=brightness=0.85:contrast=2.5",
                clean_audio,
            ),
            (
                "flicker",
                {"flicker"},
                False,
                # Moderate alternating brightness every frame (+22 / -22 luma):
                # causes strong lag-1 < lag-2 SSIM + sign flips without crossing WCAG flash ceiling
                f"{legal_clean},geq=lum='clip(lum(X,Y)+if(mod(N,2),22,-22),20,230)':cb='cb(X,Y)':cr='cr(X,Y)'",
                clean_audio,
            ),
            (
                "loud_clipping_audio",
                {"audio_loudness", "audio_true_peak", "audio_clipping"},
                False,
                legal_clean,
                "aformat=channel_layouts=stereo,volume=22dB",
            ),
            (
                "rapid_flash",
                {"flash_risk"},
                True,
                # High-contrast alternating white/black strobe at 6 Hz (12 transitions/sec)
                "geq=lum='if(mod(floor(N/2),2),235,16)':cb='128':cr='128'",
                clean_audio,
            ),
        ]

        per_fault: dict[str, dict] = {}
        detected_count = 0

        for fname, expected_codes, expect_hard_fail, vf, af in fault_specs:
            p = work / f"fault_{fname}.mp4"
            if fname == "freeze_frame":
                # Build real 1.0s freeze in middle: 1s live + 1s static hold + 1s live
                rocko_ffmpeg.run_ffmpeg(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc2=s=320x180:d=1.0:r=24",
                        "-f", "lavfi", "-i", "testsrc2=s=320x180:d=1.0:r=24",
                        "-f", "lavfi", "-i", "sine=f=440:d=3.0:r=48000",
                        "-filter_complex",
                        f"[0:v]{legal_clean},split=2[v1][vhold];"
                        "[vhold]trim=start_frame=20:end_frame=21,loop=loop=24:size=1:start=0,setpts=PTS-STARTPTS[vh];"
                        f"[1:v]{legal_clean}[v2];"
                        "[v1][vh][v2]concat=n=3:v=1:a=0[vout]",
                        "-map", "[vout]", "-map", "2:a",
                        "-af", clean_audio,
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", "128k",
                        "-shortest",
                        str(p),
                    ],
                    timeout_s=60.0,
                    output_path=p,
                )
            else:
                _gen_clip(p, vf, af, duration_s=3.0)

            rep = quality_score(p, profile="web")
            found_codes = {d["code"] for d in rep["defects"]}
            hit = bool(found_codes & expected_codes) and (
                (not expect_hard_fail) or rep["verdict"] == "reject"
            )
            if hit:
                detected_count += 1
            per_fault[fname] = {
                "expected_any": sorted(expected_codes),
                "found": sorted(found_codes),
                "verdict": rep["verdict"],
                "score": rep["score"],
                "expect_hard_fail": expect_hard_fail,
                "detected": hit,
            }

    clean_count = len(clean_specs)
    planted_count = len(fault_specs)
    recall = detected_count / float(planted_count)
    false_alarm_rate = false_alarms / float(clean_count)
    qualified = recall >= 0.90 and false_alarm_rate <= 0.05

    return {
        "qualified": qualified,
        "recall": round(recall, 4),
        "false_alarm_rate": round(false_alarm_rate, 4),
        "clean_count": clean_count,
        "false_alarms": false_alarms,
        "planted_count": planted_count,
        "detected_count": detected_count,
        "clean_results": clean_results,
        "per_fault": per_fault,
    }
