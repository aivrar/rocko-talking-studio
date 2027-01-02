"""Multi-speaker FFmpeg layout compositor and hash-cached per-turn render pipeline."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import time
import uuid

import align
import engines
import rocko_ffmpeg
import rocko_media
import rocko_otio
import rocko_packs_core
import runner
import store
from store import Fail
import tts_bridge

LAYOUTS = ("single", "split", "pip", "over_shoulder", "cutaway")
ENGINES = ("auto", "compositor", "musetalk", "liveportrait", "hallo3")
IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})
VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".webm", ".avi"})

# Distinct accessible studio portrait accent colors (legal BT.709 range) for speakers without staged portraits.
_SPEAKER_PALETTE: tuple[tuple[str, str], ...] = (
    ("0x253B5E", "0x5B9BD5"),
    ("0x3B2D54", "0x9B7EDE"),
    ("0x1F4944", "0x4DB6AC"),
    ("0x523926", "0xE09F5A"),
    ("0x4F2A3E", "0xDF7A9B"),
    ("0x2E4330", "0x7BC47F"),
)


def _even(n: int, lo: int = 64, hi: int = 3840) -> int:
    clamped = max(lo, min(hi, int(n)))
    return clamped - (clamped % 2)


def _color_for_speaker(speaker_id: str) -> tuple[str, str]:
    idx = int(hashlib.sha256(speaker_id.encode("utf-8")).hexdigest()[:8], 16) % len(_SPEAKER_PALETTE)
    return _SPEAKER_PALETTE[idx]


def resolve_media_ref(
    app: Path,
    ref: str,
    *,
    bus_root: Path | None = None,
    workspace_root: Path | None = None,
    kind: str = "media",
    conn=None,
) -> tuple[Path | None, str, str, list[str], list[str]]:
    """Resolve inbox sha256:, Media Bus rmm:, or workspace relative path.

    Returns ``(path, sha256, output_use, license_sources, parent_bus_refs)`` while preserving
    persisted license provenance from ``talk_asset_licenses`` for imported inbox assets.
    """
    if not isinstance(ref, str) or not ref.strip():
        return None, "", "commercial", [], []
    cleaned = ref.strip()
    if cleaned.startswith("sha256:"):
        p, err = store.inbox(app, cleaned)
        if err or p is None:
            raise Fail("talk.not_found", f"{kind} ref {cleaned}: {err}")
        sha = cleaned[7:]
        lic = store.get_asset_license(conn, sha)
        if lic is not None:
            return p, sha, lic["output_use"], list(lic["license_sources"]), list(lic["parent_bus_refs"])
        return p, sha, "commercial", [], []
    if cleaned.startswith("rmm:"):
        if bus_root is None:
            raise Fail("talk.invalid_argument", f"Cannot resolve bus_ref {cleaned} without Media Bus root")
        res = rocko_media.resolve(bus_root, cleaned, verify_blobs=True, load_markers=False)
        items = res["items"]
        if not items:
            raise Fail("talk.not_found", f"Bus manifest {cleaned} has no items")
        chosen = items[0]
        if kind == "audio":
            audio_item = next(
                (i for i in items if str(i.get("ext") or "").lower() in tts_bridge.AUDIO_EXTS),
                None,
            )
            if audio_item is not None:
                chosen = audio_item
        elif kind == "portrait":
            vis_item = next(
                (
                    i
                    for i in items
                    if ("." + str(i.get("ext") or "").lower()) in (IMAGE_EXTS | VIDEO_EXTS)
                ),
                None,
            )
            if vis_item is not None:
                chosen = vis_item
        lic = res["manifest"].get("license") or {}
        return (
            chosen["resolved_path"],
            str(chosen["blob"]),
            rocko_media.normalize_output_use(lic.get("output_use")),
            list(lic.get("sources") or []),
            [res["bus_ref"]],
        )

    # Workspace relative path (strictly rejecting C:, /mnt/c, .., symlinks, reserved names)
    base = workspace_root if workspace_root is not None else app
    base_checked = rocko_media.validate_safe_path(base, must_exist=True, check_hardlink=False, label="workspace")
    if "\\" in cleaned or cleaned.startswith("/") or ":" in cleaned or ".." in cleaned.split("/"):
        raise Fail("talk.unsafe_path", f"{kind} path must be a safe forward-slash relative path")
    candidate = rocko_media.validate_safe_path(base_checked / cleaned, must_exist=True, check_hardlink=True, label=kind)
    if not candidate.resolve().is_relative_to(base_checked.resolve()):
        raise Fail("talk.unsafe_path", f"{kind} path escapes workspace root")
    sha = store.sha256_file(candidate)
    lic = store.get_asset_license(conn, sha)
    if lic is not None:
        return candidate, sha, lic["output_use"], list(lic["license_sources"]), list(lic["parent_bus_refs"])
    return candidate, sha, "commercial", [], []


def _resolve_speaker_portrait(
    app: Path,
    turn: dict,
    speaker: dict | None,
    *,
    bus_root: Path | None,
    workspace_root: Path | None,
    conn=None,
) -> tuple[Path | None, str, str, list[str], list[str]]:
    """Resolve portrait file AND merge license/parent provenance across both portrait_ref and portrait_bus_ref."""
    turn_ref = str(turn.get("portrait_ref") or "").strip()
    if turn_ref:
        return resolve_media_ref(app, turn_ref, bus_root=bus_root, workspace_root=workspace_root, kind="portrait", conn=conn)

    spk_ref = str((speaker or {}).get("portrait_ref") or "").strip()
    spk_bus = str((speaker or {}).get("portrait_bus_ref") or "").strip()
    primary_ref = spk_ref or spk_bus
    if not primary_ref:
        return None, "", "commercial", [], []

    path, sha, use, srcs, parents = resolve_media_ref(
        app, primary_ref, bus_root=bus_root, workspace_root=workspace_root, kind="portrait", conn=conn
    )
    # If speaker ALSO carries portrait_bus_ref, combine its strictest license and parent provenance!
    if spk_bus and spk_bus != primary_ref and bus_root is not None:
        try:
            _, _, b_use, b_srcs, b_parents = resolve_media_ref(
                app, spk_bus, bus_root=bus_root, workspace_root=workspace_root, kind="portrait", conn=conn
            )
            use = rocko_media.strictest_output_use([use, b_use])
            srcs = list(dict.fromkeys([*srcs, *b_srcs]))
            parents = list(dict.fromkeys([*parents, *b_parents]))
        except (Fail, rocko_media.MediaBusError):
            # Fail closed if recorded parent bus ref cannot be audited
            use = rocko_media.strictest_output_use([use, "unknown"])
            if spk_bus not in parents:
                parents.append(spk_bus)
    return path, sha, use, srcs, parents


def compute_turn_cache_key(
    *,
    speaker_id: str,
    portrait_hash: str,
    audio_hash: str,
    driving_hash: str,
    engine: str,
    engine_params: dict,
    layout: str,
    co_speaker_hashes: list[tuple[str, str]],
    cutaway_hash: str,
    width: int,
    height: int,
    fps_num: int,
    fps_den: int,
    duration_s: float,
) -> str:
    """Deterministic SHA-256 turn cache key — editing 1 turn invalidates ONLY that 1 turn."""
    payload = {
        "v": 3,
        "speaker_id": speaker_id,
        "portrait_hash": portrait_hash,
        "audio_hash": audio_hash,
        "driving_hash": driving_hash,
        "engine": engine,
        "params": engine_params,
        "layout": layout,
        "co_speakers": co_speaker_hashes if layout in ("split", "pip", "over_shoulder") else [],
        "cutaway_hash": cutaway_hash if layout == "cutaway" else "",
        "width": int(width),
        "height": int(height),
        "fps_num": int(fps_num),
        "fps_den": int(fps_den),
        "duration_s": round(float(duration_s), 3),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _input_args_for_visual(
    visual_path: Path | None,
    *,
    speaker_id: str,
    duration_s: float,
    fps_str: str,
    cell_w: int,
    cell_h: int,
) -> tuple[list[str], str]:
    """Return FFmpeg input flags and input filter preparation for a portrait image, video, or studio card."""
    w = _even(cell_w, 64, 3840)
    h = _even(cell_h, 64, 2160)
    if visual_path is not None and visual_path.is_file():
        suf = visual_path.suffix.lower()
        if suf in IMAGE_EXTS:
            return (
                ["-loop", "1", "-framerate", fps_str, "-t", f"{duration_s:.6f}", "-i", str(visual_path)],
                f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=0x1C2230,setsar=1,fps={fps_str}",
            )
        if suf in VIDEO_EXTS:
            return (
                ["-stream_loop", "-1", "-i", str(visual_path)],
                f"trim=0:{duration_s:.6f},setpts=PTS-STARTPTS,"
                f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=0x1C2230,setsar=1,fps={fps_str}",
            )
    bg, accent = _color_for_speaker(speaker_id or "speaker")
    head_r = _even(min(w, h) // 3, 24, 512)
    head_x = max(0, (w - head_r) // 2)
    head_y = max(8, int(h * 0.22))
    body_w = _even(int(w * 0.52), 32, max(32, w - 16))
    body_h = _even(int(h * 0.34), 24, max(24, h - head_y - head_r))
    body_x = max(0, (w - body_w) // 2)
    body_y = max(0, min(h - body_h - 4, head_y + head_r + 10))
    return (
        ["-f", "lavfi", "-i", f"color=c={bg}:s={w}x{h}:r={fps_str}:d={duration_s:.6f}"],
        f"drawbox=x={head_x}:y={head_y}:w={head_r}:h={head_r}:color={accent}@0.88:t=fill,"
        f"drawbox=x={body_x}:y={body_y}:w={body_w}:h={body_h}:color={accent}@0.68:t=fill,"
        f"drawbox=x=8:y=8:w=iw-16:h=ih-16:color=0x475569@0.45:t=2,setsar=1",
    )


def _choose_video_encoder(app: Path, *, prefer_gpu: bool) -> str:
    cache_path = runner.local_path(app, "data", "runtime", "cache", "ffmpeg_encoders.json")
    try:
        probed = rocko_ffmpeg.probe_encoders(cache_path=cache_path)
        return rocko_ffmpeg.choose_encoder("h264", prefer_gpu=prefer_gpu, probed=probed)
    except (rocko_ffmpeg.FFmpegError, OSError):
        return "libx264"


def _file_has_audio_stream(audio_path: Path | None) -> bool:
    if audio_path is None or not audio_path.is_file():
        return False
    try:
        pr = rocko_ffmpeg.probe_media(audio_path)
        return bool(pr.get("has_audio"))
    except (rocko_ffmpeg.FFmpegError, OSError):
        return False


def render_compositor_turn(
    app: Path,
    dest_path: Path,
    *,
    layout: str,
    width: int,
    height: int,
    fps_num: int,
    fps_den: int,
    duration_s: float,
    active_speaker_id: str,
    active_visual: Path | None,
    audio_path: Path | None,
    co_speaker_id: str = "",
    co_visual: Path | None = None,
    cutaway_visual: Path | None = None,
    prefer_gpu: bool = False,
    on_progress=None,
    timeout_s: float = 180.0,
) -> dict:
    """Render one multi-speaker turn MP4 with smooth motion, live waveform & legal BT.709 color/audio."""
    w = _even(width, 320, 3840)
    h = _even(height, 180, 2160)
    dur = max(0.4, float(duration_s))
    fps_str = f"{int(fps_num)}/{int(fps_den)}"
    enc = _choose_video_encoder(app, prefer_gpu=prefer_gpu)

    # Strictly bounded cell geometry for every layout (including 320x180!)
    pad_px = 12 if w <= 480 else 16
    bottom_band = 38 if h <= 240 else 44
    avail_h = _even(max(64, h - pad_px * 2 - bottom_band), 64, h)
    avail_w_2 = max(128, w - pad_px * 3)

    if layout == "split":
        cell_w = _even(avail_w_2 // 2, 64, w)
        co_w = _even(avail_w_2 - cell_w, 64, w)
        cell_h = co_h = avail_h
        active_pos = (pad_px, pad_px)
        co_pos = (pad_px * 2 + cell_w, pad_px)
    elif layout == "pip":
        cell_w = _even(w - pad_px * 2, 128, w)
        cell_h = avail_h
        active_pos = (pad_px, pad_px)
        co_w = _even(int(w * 0.28), 64, max(64, w // 2 - pad_px))
        co_h = _even(int(h * 0.28), 48, max(48, h // 2 - pad_px))
        co_pos = (max(pad_px, w - co_w - pad_px - 6), max(pad_px, h - co_h - bottom_band - pad_px))
    elif layout == "over_shoulder":
        cell_w = _even(int(avail_w_2 * 0.68), 64, max(64, avail_w_2 - 64))
        co_w = _even(avail_w_2 - cell_w, 64, avail_w_2)
        cell_h = co_h = avail_h
        active_pos = (pad_px, pad_px)
        co_pos = (pad_px * 2 + cell_w, pad_px)
    elif layout == "cutaway":
        co_w = _even(w - pad_px * 2, 128, w)
        co_h = avail_h
        co_pos = (pad_px, pad_px)
        cell_w = _even(int(w * 0.28), 64, max(64, w // 2 - pad_px))
        cell_h = _even(int(h * 0.28), 48, max(48, h // 2 - pad_px))
        active_pos = (max(pad_px, w - cell_w - pad_px - 6), max(pad_px, h - cell_h - bottom_band - pad_px))
    else:  # single
        cell_w = _even(w - pad_px * 2, 128, w)
        cell_h = avail_h
        active_pos = (pad_px, pad_px)
        co_w, co_h = 0, 0
        co_pos = (0, 0)

    argv: list[str] = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    # Input 0: Studio backdrop
    argv.extend(["-f", "lavfi", "-i", f"color=c=0x1C2333:s={w}x{h}:r={fps_str}:d={dur:.6f}"])

    # Input 1: Active speaker visual (overscaled +8% for smooth subtle studio breathing motion)
    overscan_w = _even(int(cell_w * 1.08), cell_w + 16, 4096)
    overscan_h = _even(int(cell_h * 1.08), cell_h + 16, 2304)
    act_in, act_vf = _input_args_for_visual(
        active_visual,
        speaker_id=active_speaker_id,
        duration_s=dur,
        fps_str=fps_str,
        cell_w=overscan_w,
        cell_h=overscan_h,
    )
    argv.extend(act_in)

    has_co = layout in ("split", "pip", "over_shoulder", "cutaway")
    co_idx = None
    co_vf = ""
    if has_co:
        co_idx = 2
        sec_vis = cutaway_visual if layout == "cutaway" else co_visual
        sec_id = (co_speaker_id or "co_speaker") if layout != "cutaway" else "cutaway_broll"
        co_in, co_vf = _input_args_for_visual(
            sec_vis,
            speaker_id=sec_id,
            duration_s=dur,
            fps_str=fps_str,
            cell_w=co_w,
            cell_h=co_h,
        )
        argv.extend(co_in)

    # Audio input: verify audio stream actually exists before mapping [{audio_idx}:a]!
    audio_idx = 3 if has_co else 2
    has_real_audio = _file_has_audio_stream(audio_path)
    if has_real_audio and audio_path is not None:
        argv.extend(["-i", str(audio_path)])
    else:
        argv.extend(["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={dur:.6f}"])

    # Progress indicator pill input
    pill_w = _even(max(32, w // 14), 32, 160)
    pill_h = 6
    pill_idx = audio_idx + 1
    argv.extend(["-f", "lavfi", "-i", f"color=c=0x60A5FA:s={pill_w}x{pill_h}:r={fps_str}:d={dur:.6f}"])

    # Clamp waveform width and x strictly inside [pad_px, w - pad_px]
    wave_max_w = _even(max(64, w - pad_px * 2), 64, w)
    wave_w = _even(min(wave_max_w, max(64, cell_w - 16)), 64, wave_max_w)
    wave_h = 22 if h <= 240 else 28
    wave_x = max(pad_px, min(w - pad_px - wave_w, active_pos[0] + max(0, (cell_w - wave_w) // 2)))
    wave_y = max(pad_px, min(h - wave_h - pill_h - 6, h - bottom_band + 4))

    fc_parts: list[str] = []
    fc_parts.append("[0:v]noise=alls=3:allf=u,gblur=sigma=1.2[backdrop]")

    pan_dx = max(4, (overscan_w - cell_w) // 2)
    pan_dy = max(4, (overscan_h - cell_h) // 2)
    fc_parts.append(
        f"[1:v]{act_vf},"
        f"crop=w={cell_w}:h={cell_h}:x='{pan_dx}*(0.5+0.45*sin(2*PI*t/3.0))':y='{pan_dy}*(0.5+0.35*cos(2*PI*t/4.0))',"
        f"noise=alls=2:allf=t+u,"
        f"drawbox=x=0:y=0:w=iw:h=ih:color=0x60A5FA@0.95:t=5[act]"
    )

    # Clean 48kHz stereo alignment per turn (master concat performs the single final loudnorm pass)
    if has_real_audio:
        fc_parts.append(
            f"[{audio_idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
            f"apad=whole_dur={dur:.6f},atrim=0:{dur:.6f},asetpts=PTS-STARTPTS,"
            f"asplit=2[a_out][a_wave]"
        )
    else:
        fc_parts.append(
            f"[{audio_idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
            f"atrim=0:{dur:.6f},asetpts=PTS-STARTPTS,asplit=2[a_out][a_wave]"
        )

    fc_parts.append(
        f"[a_wave]showwaves=s={wave_w}x{wave_h}:mode=cline:colors=0x60A5FA:rate={fps_str}:scale=sqrt,"
        f"format=rgba[wave]"
    )

    if has_co and co_idx is not None:
        if layout == "cutaway":
            fc_parts.append(f"[{co_idx}:v]{co_vf},noise=alls=2:allf=t+u,drawbox=x=0:y=0:w=iw:h=ih:color=0x334155@0.85:t=3[co]")
            fc_parts.append(f"[backdrop][co]overlay=x={co_pos[0]}:y={co_pos[1]}:shortest=1[bg1]")
            fc_parts.append(f"[bg1][act]overlay=x={active_pos[0]}:y={active_pos[1]}:shortest=1[bg2]")
        elif layout == "pip":
            fc_parts.append(
                f"[{co_idx}:v]{co_vf},eq=brightness=-0.06:saturation=0.80,noise=alls=2:allf=t+u,"
                f"drawbox=x=0:y=0:w=iw:h=ih:color=0x475569@0.9:t=3[co]"
            )
            fc_parts.append(f"[backdrop][act]overlay=x={active_pos[0]}:y={active_pos[1]}:shortest=1[bg1]")
            fc_parts.append(f"[bg1][co]overlay=x={co_pos[0]}:y={co_pos[1]}:shortest=1[bg2]")
        else:
            fc_parts.append(
                f"[{co_idx}:v]{co_vf},eq=brightness=-0.06:saturation=0.78,noise=alls=2:allf=t+u,"
                f"drawbox=x=0:y=0:w=iw:h=ih:color=0x334155@0.85:t=3[co]"
            )
            fc_parts.append(f"[backdrop][act]overlay=x={active_pos[0]}:y={active_pos[1]}:shortest=1[bg1]")
            fc_parts.append(f"[bg1][co]overlay=x={co_pos[0]}:y={co_pos[1]}:shortest=1[bg2]")
    else:
        fc_parts.append(f"[backdrop][act]overlay=x={active_pos[0]}:y={active_pos[1]}:shortest=1[bg2]")

    fc_parts.append(f"[bg2][wave]overlay=x={wave_x}:y={wave_y}:shortest=1[bg3]")
    fc_parts.append(
        f"[bg3][{pill_idx}:v]overlay=x='(W-w)*min(1,t/{dur:.6f})':y=H-{pill_h + 2}:shortest=1,"
        f"trim=0:{dur:.6f},setpts=PTS-STARTPTS,"
        f"limiter=min=20:max=232:planes=7,format=yuv420p[v_out]"
    )

    tmp = dest_path.parent / f".{dest_path.name}.{os.getpid()}.{time.time_ns()}.mp4"
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    enc_flags = (
        ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "20"]
        if enc == "h264_nvenc"
        else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "19"]
    )
    argv.extend(
        [
            "-filter_complex", ";".join(fc_parts),
            "-map", "[v_out]",
            "-map", "[a_out]",
            *enc_flags,
            "-pix_fmt", "yuv420p",
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
            "-colorspace", "bt709",
            "-r", fps_str,
            "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart",
            "-t", f"{dur:.6f}",
            str(tmp),
        ]
    )
    try:
        rocko_ffmpeg.run_ffmpeg(
            argv,
            timeout_s=timeout_s,
            on_progress=on_progress,
            output_path=tmp,
            total_duration_s=dur,
        )
        rocko_media.fsync_and_evict(tmp)
        os.replace(tmp, dest_path)
    finally:
        tmp.unlink(missing_ok=True)

    probe = rocko_ffmpeg.probe_media(dest_path)
    return {
        "path": dest_path,
        "sha256": store.sha256_file(dest_path),
        "bytes": dest_path.stat().st_size,
        "duration_s": round(float(probe.get("duration_s") or dur), 3),
        "width": int(probe.get("width") or w),
        "height": int(probe.get("height") or h),
        "encoder": enc,
    }


def concat_turn_clips(
    app: Path,
    turn_paths: list[Path],
    dest_path: Path,
    *,
    width: int,
    height: int,
    fps_num: int,
    fps_den: int,
    prefer_gpu: bool = False,
    on_progress=None,
    total_duration_s: float = 0.0,
    timeout_s: float = 300.0,
) -> dict:
    """Concatenate cached per-turn MP4s into one frame-accurate, -14 LUFS master MP4."""
    if not turn_paths:
        raise Fail("talk.not_ready", "Scene has no rendered turn clips to concatenate")
    w = _even(width, 320, 3840)
    h = _even(height, 180, 2160)
    fps_str = f"{int(fps_num)}/{int(fps_den)}"
    enc = _choose_video_encoder(app, prefer_gpu=prefer_gpu)

    argv: list[str] = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for p in turn_paths:
        checked = rocko_media.validate_safe_path(p, must_exist=True, check_hardlink=True, label="turn_clip")
        argv.extend(["-i", str(checked)])

    n = len(turn_paths)
    fc_parts: list[str] = []
    concat_in: list[str] = []
    for idx in range(n):
        fc_parts.append(
            f"[{idx}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=0x161B26,setsar=1,fps={fps_str},format=yuv420p[v{idx}]"
        )
        fc_parts.append(f"[{idx}:a]aformat=sample_rates=48000:channel_layouts=stereo[a{idx}]")
        concat_in.append(f"[v{idx}][a{idx}]")

    fc_parts.append(f"{''.join(concat_in)}concat=n={n}:v=1:a=1[vc][ac]")
    fc_parts.append("[vc]limiter=min=20:max=232:planes=7,format=yuv420p[v_final]")
    fc_parts.append("[ac]loudnorm=I=-14:TP=-1.5:LRA=11[a_final]")

    tmp = dest_path.parent / f".{dest_path.name}.{os.getpid()}.{time.time_ns()}.mp4"
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    enc_flags = (
        ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "19"]
        if enc == "h264_nvenc"
        else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]
    )
    argv.extend(
        [
            "-filter_complex", ";".join(fc_parts),
            "-map", "[v_final]",
            "-map", "[a_final]",
            *enc_flags,
            "-pix_fmt", "yuv420p",
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
            "-colorspace", "bt709",
            "-r", fps_str,
            "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart",
            str(tmp),
        ]
    )
    try:
        rocko_ffmpeg.run_ffmpeg(
            argv,
            timeout_s=timeout_s,
            on_progress=on_progress,
            output_path=tmp,
            total_duration_s=total_duration_s or None,
        )
        rocko_media.fsync_and_evict(tmp)
        os.replace(tmp, dest_path)
    finally:
        tmp.unlink(missing_ok=True)

    probe = rocko_ffmpeg.probe_media(dest_path)
    return {
        "path": dest_path,
        "sha256": store.sha256_file(dest_path),
        "bytes": dest_path.stat().st_size,
        "duration_s": round(float(probe.get("duration_s") or total_duration_s), 3),
        "width": int(probe.get("width") or w),
        "height": int(probe.get("height") or h),
        "encoder": enc,
        "probe": probe,
    }


def _select_co_speaker(scene: dict, turn: dict, speakers_by_id: dict[str, dict]) -> dict | None:
    active_id = turn.get("speaker_id") or ""
    co_id = turn.get("co_speaker_id") or ""
    if co_id and co_id in speakers_by_id and co_id != active_id:
        return speakers_by_id[co_id]
    for sid in scene.get("speaker_ids") or []:
        if sid != active_id and sid in speakers_by_id:
            return speakers_by_id[sid]
    for other_t in scene.get("turns") or []:
        osid = other_t.get("speaker_id") or ""
        if osid and osid != active_id and osid in speakers_by_id:
            return speakers_by_id[osid]
    return None


def _ensure_turn_audio(
    app: Path,
    turn: dict,
    speaker: dict | None,
    *,
    bus_root: Path | None,
    workspace_root: Path | None,
    conn=None,
    allow_synth_guide: bool = True,
    probe_existing_guide_only: bool = False,
) -> tuple[Path | None, str, float, str, list[str], list[str]]:
    """Resolve turn audio file or synthesize (or read-only probe) a deterministic offline guide WAV."""
    audio_ref = str(turn.get("audio_ref") or "").strip()
    if audio_ref:
        path, sha, use, srcs, parents = resolve_media_ref(
            app, audio_ref, bus_root=bus_root, workspace_root=workspace_root, kind="audio", conn=conn
        )
        dur = float(turn.get("duration_s") or 0.0)
        if path is not None:
            try:
                pr = rocko_ffmpeg.probe_media(path)
                if float(pr.get("duration_s") or 0.0) > 0:
                    dur = round(float(pr["duration_s"]), 3)
            except rocko_ffmpeg.FFmpegError:
                pass
        return path, sha, max(0.4, dur), use, srcs, parents

    if not allow_synth_guide and not probe_existing_guide_only:
        return None, "", max(0.8, float(turn.get("duration_s") or 1.5)), "commercial", [], []

    # Deterministic cached guide WAV keyed by (speaker_id, text, duration_s)
    text = str(turn.get("text") or "Speaking turn")
    req_dur = float(turn.get("duration_s") or 0.0)
    spk_id = str(turn.get("speaker_id") or "speaker")
    pitch = 145.0 + (int(hashlib.sha256(spk_id.encode("utf-8")).hexdigest()[:4], 16) % 95)
    guide_key = hashlib.sha256(
        json.dumps({"spk": spk_id, "text": text, "dur": round(req_dur, 3), "pitch": pitch}, sort_keys=True).encode("utf-8")
    ).hexdigest()[:24]
    guide_dir = runner.local_path(app, "data", "cache", "guides")
    guide_path = guide_dir / f"guide_{guide_key}.wav"

    if guide_path.is_file():
        rocko_media.check_no_links_or_hardlinks(guide_path, allow_missing=False, check_hardlink=True, label="guide_wav")
        dur = req_dur if req_dur > 0 else 1.5
        try:
            pr = rocko_ffmpeg.probe_media(guide_path)
            if float(pr.get("duration_s") or 0.0) > 0:
                dur = round(float(pr["duration_s"]), 3)
        except rocko_ffmpeg.FFmpegError:
            pass
        return guide_path, store.sha256_file(guide_path), dur, "commercial", ["MIT (rocko-talking-studio synth_guide)"], []

    if probe_existing_guide_only:
        return None, "", max(0.8, req_dur if req_dur > 0 else 1.5), "commercial", [], []

    guide_dir.mkdir(parents=True, exist_ok=True)
    info = tts_bridge.synthesize_guide_wav(
        guide_path, text, duration_s=req_dur if req_dur > 0 else None, pitch_hz=pitch
    )
    return guide_path, info["sha256"], info["duration_s"], "commercial", ["MIT (rocko-talking-studio synth_guide)"], []


def render_scene(
    c,
    app: Path,
    scene: dict,
    *,
    ctx: dict,
    bus_root: Path | None = None,
    workspace_root: Path | None = None,
    engine_override: str | None = None,
    layout_override: str | None = None,
    mode: str = "render",
    turn_ids: list[str] | None = None,
    force_rerender: bool = False,
    auto_synth_missing_audio: bool = True,
) -> dict:
    """Plan or render a multi-speaker scene with per-turn hash caching & parallel GPU job cards."""
    if mode not in ("plan", "render", "render_turns"):
        raise Fail("talk.invalid_argument", "mode must be plan, render, or render_turns")
    if mode == "render" and turn_ids:
        raise Fail(
            "talk.invalid_argument",
            "turn_ids cannot be combined with mode='render'; use mode='render_turns' to render a turn subset",
        )
    turns = list(scene.get("turns") or [])
    if not turns:
        raise Fail("talk.not_ready", "Scene has no turns to render")

    req_engine = str(engine_override or scene.get("engine") or "auto").strip().lower()
    if req_engine not in ENGINES:
        raise Fail("talk.invalid_argument", f"engine must be one of: {', '.join(ENGINES)}")
    scene_layout = str(layout_override or scene.get("layout") or "single").strip().lower()
    if scene_layout not in LAYOUTS:
        raise Fail("talk.invalid_argument", f"layout must be one of: {', '.join(LAYOUTS)}")

    width = _even(int(scene.get("width") or 1280), 320, 3840)
    height = _even(int(scene.get("height") or 720), 180, 2160)
    fps_num = int(scene.get("fps_num") or 25)
    fps_den = int(scene.get("fps_den") or 1)
    rr = rocko_otio.RationalRate(fps_num, fps_den)
    fps_int = max(1, min(60, int(round(rr.as_float()))))

    # Fetch ALL referenced speakers directly by ID (no 200-speaker truncation!)
    referenced_spk_ids: set[str] = set(scene.get("speaker_ids") or [])
    for t in turns:
        for k in ("speaker_id", "co_speaker_id"):
            val = str(t.get(k) or "").strip()
            if val:
                referenced_spk_ids.add(val)
    speakers_by_id = store.get_speakers_by_ids(c, referenced_spk_ids)

    target_set = set(turn_ids) if turn_ids else None
    cache_dir = runner.local_path(app, "data", "cache", "turns")
    if mode != "plan":
        cache_dir.mkdir(parents=True, exist_ok=True)

    # Resolve each turn's effective engine, media inputs, licenses, and cache key
    plan_turns: list[dict] = []
    cache_hits = 0
    cache_misses = 0
    for idx, turn in enumerate(turns):
        tid = str(turn.get("turn_id") or f"t{idx + 1}")
        if target_set is not None and tid not in target_set:
            continue
        spk_id = str(turn.get("speaker_id") or "")
        speaker = speakers_by_id.get(spk_id)
        t_layout = str(turn.get("layout_override") or scene_layout)
        if t_layout not in LAYOUTS:
            t_layout = scene_layout

        t_engine = str(turn.get("engine") or req_engine)
        if t_engine == "auto":
            _, mt_miss = runner.runtime(app)
            if not mt_miss and ctx.get("gpu_lease_id"):
                t_engine = "musetalk"
            else:
                t_engine = "compositor"

        portrait_path, portrait_sha, p_use, p_srcs, p_parents = _resolve_speaker_portrait(
            app, turn, speaker, bus_root=bus_root, workspace_root=workspace_root, conn=c
        )
        co_speaker = _select_co_speaker(scene, turn, speakers_by_id)
        if t_layout in ("split", "pip", "over_shoulder") and co_speaker is not None:
            co_path, co_sha, co_use, co_srcs, co_parents = _resolve_speaker_portrait(
                app, {}, co_speaker, bus_root=bus_root, workspace_root=workspace_root, conn=c
            )
        else:
            co_path, co_sha, co_use, co_srcs, co_parents = None, "", "commercial", [], []

        cutaway_ref = str(turn.get("cutaway_ref") or "").strip()
        if t_layout == "cutaway" and cutaway_ref:
            cut_path, cut_sha, cut_use, cut_srcs, cut_parents = resolve_media_ref(
                app, cutaway_ref, bus_root=bus_root, workspace_root=workspace_root, kind="portrait", conn=c
            )
        else:
            cut_path, cut_sha, cut_use, cut_srcs, cut_parents = None, "", "commercial", [], []

        driving_ref = str(turn.get("driving_ref") or "").strip()
        if driving_ref and t_engine in ("liveportrait", "combined"):
            drv_path, drv_sha, drv_use, drv_srcs, drv_parents = resolve_media_ref(
                app, driving_ref, bus_root=bus_root, workspace_root=workspace_root, kind="driving", conn=c
            )
        else:
            drv_path, drv_sha, drv_use, drv_srcs, drv_parents = None, "", "commercial", [], []

        audio_path, audio_sha, dur_s, a_use, a_srcs, a_parents = _ensure_turn_audio(
            app,
            turn,
            speaker,
            bus_root=bus_root,
            workspace_root=workspace_root,
            conn=c,
            allow_synth_guide=(auto_synth_missing_audio and mode != "plan"),
            probe_existing_guide_only=(auto_synth_missing_audio and mode == "plan"),
        )

        bbox_shift = int(turn.get("bbox_shift") if turn.get("bbox_shift") is not None else (speaker or {}).get("bbox_shift", 0))
        engine_params = {
            "bbox_shift": bbox_shift,
            "emotion": str(turn.get("emotion") or "neutral"),
            "framing": str(turn.get("framing") or "medium_closeup"),
            "motion": turn.get("motion") or {},
            "text_hash": hashlib.sha256(str(turn.get("text") or "").encode("utf-8")).hexdigest()[:16],
        }
        co_hashes = [(co_speaker["speaker_id"], co_sha)] if co_speaker else []
        cache_key = compute_turn_cache_key(
            speaker_id=spk_id,
            portrait_hash=portrait_sha,
            audio_hash=audio_sha,
            driving_hash=drv_sha,
            engine=t_engine,
            engine_params=engine_params,
            layout=t_layout,
            co_speaker_hashes=co_hashes,
            cutaway_hash=cut_sha,
            width=width,
            height=height,
            fps_num=fps_num,
            fps_den=fps_den,
            duration_s=dur_s,
        )

        cached_entry = None if force_rerender else store.get_turn_cache(c, cache_key)
        cache_hit = False
        cached_path: Path | None = None
        if cached_entry is not None:
            cand = app / cached_entry["relative_path"]
            try:
                rocko_media.check_no_links_or_hardlinks(cand, allow_missing=False, check_hardlink=True, label="turn_cache")
                if (
                    cand.is_file()
                    and cand.resolve().is_relative_to(cache_dir.resolve())
                    and cand.stat().st_size == int(cached_entry["bytes"])
                    and store.sha256_file(cand) == cached_entry["sha256"]
                ):
                    cache_hit = True
                    cached_path = cand
            except (rocko_media.MediaBusError, OSError):
                cache_hit = False

        if cache_hit:
            cache_hits += 1
        else:
            cache_misses += 1

        eng_use, eng_srcs = engines.engine_output_use(t_engine)
        turn_use = rocko_media.strictest_output_use([p_use, co_use, cut_use, drv_use, a_use, eng_use])
        turn_sources = list(dict.fromkeys([*p_srcs, *co_srcs, *cut_srcs, *drv_srcs, *a_srcs, *eng_srcs]))
        turn_parents = list(dict.fromkeys([*p_parents, *co_parents, *cut_parents, *drv_parents, *a_parents]))

        plan_turns.append(
            {
                "index": idx,
                "turn_id": tid,
                "turn": turn,
                "speaker": speaker,
                "speaker_id": spk_id,
                "speaker_name": (speaker or {}).get("name") or turn.get("speaker_name") or f"Speaker {idx + 1}",
                "co_speaker": co_speaker,
                "layout": t_layout,
                "engine": t_engine,
                "portrait_path": portrait_path,
                "co_path": co_path,
                "cutaway_path": cut_path,
                "driving_path": drv_path,
                "audio_path": audio_path,
                "duration_s": dur_s,
                "bbox_shift": bbox_shift,
                "cache_key": cache_key,
                "cache_hit": cache_hit,
                "cached_path": cached_path,
                "cached_entry": cached_entry,
                "output_use": turn_use,
                "license_sources": turn_sources,
                "parent_bus_refs": turn_parents,
            }
        )

    if mode == "plan":
        gpus = rocko_packs_core.discover_gpus()
        job_cards: list[dict] = []
        for idx, pt in enumerate(plan_turns):
            if pt["cache_hit"]:
                continue
            eng = pt["engine"]
            vram_mb = 0
            if eng == "musetalk":
                vram_mb = engines.musetalk.DEFAULT_VRAM_MB
            elif eng == "liveportrait":
                vram_mb = engines.liveportrait.DEFAULT_VRAM_MB
            elif eng == "hallo3":
                vram_mb = engines.hallo3.DEFAULT_VRAM_MB
            assigned_gpu = gpus[idx % len(gpus)] if (gpus and vram_mb > 0) else None
            job_cards.append(
                {
                    "turn_id": pt["turn_id"],
                    "tool": "scene_render",
                    "arguments": {
                        "scene_id": scene["scene_id"],
                        "mode": "render_turns",
                        "turn_ids": [pt["turn_id"]],
                        "engine": eng,
                        "layout": pt["layout"],
                    },
                    "gpu_vram_mb": vram_mb,
                    "suggested_gpu_uuid": assigned_gpu["uuid"] if assigned_gpu else None,
                    "timeout_seconds": 300 if vram_mb == 0 else 1800,
                }
            )
        return {
            "ok": True,
            "mode": "plan",
            "scene_id": scene["scene_id"],
            "layout": scene_layout,
            "engine": req_engine,
            "turn_count": len(plan_turns),
            "cache_hits": cache_hits,
            "cache_misses": cache_misses,
            "gpu_count": len(gpus),
            "parallel_capacity": max(1, len(gpus)) if job_cards else 0,
            "job_cards": job_cards,
            "turns": [
                {
                    "turn_id": pt["turn_id"],
                    "speaker_id": pt["speaker_id"],
                    "speaker_name": pt["speaker_name"],
                    "engine": pt["engine"],
                    "layout": pt["layout"],
                    "duration_s": pt["duration_s"],
                    "cache_key": pt["cache_key"][:16],
                    "cache_hit": pt["cache_hit"],
                    "output_use": pt["output_use"],
                }
                for pt in plan_turns
            ],
        }

    def _progress(pct: int, msg: str) -> None:
        cb = ctx.get("report_progress")
        if callable(cb):
            try:
                cb(pct, msg)
            except Exception:
                pass

    gpu_device = ctx.get("gpu_device")
    gpu_uuid = ctx.get("gpu_uuid")
    has_gpu_lease = bool(ctx.get("gpu_lease_id"))
    prefer_gpu_enc = has_gpu_lease and gpu_device not in (None, "", "cpu")

    rendered_turn_ids: list[str] = []
    cached_turn_ids: list[str] = []
    turn_results: list[dict] = []
    all_uses: list[str] = []
    all_sources: list[str] = []
    all_parents: list[str] = []
    cursor_s = 0.0
    all_word_markers: list[dict] = []
    all_turn_markers: list[dict] = []
    all_subtitles: list[dict] = []
    total_turns = max(1, len(plan_turns))

    for t_idx, pt in enumerate(plan_turns):
        tid = pt["turn_id"]
        ckey = pt["cache_key"]
        turn_dest = cache_dir / f"{ckey}.mp4"
        base_pct = int((t_idx / float(total_turns)) * 80)

        if pt["cache_hit"] and pt["cached_path"] is not None:
            store.touch_turn_cache(c, ckey)
            cached_turn_ids.append(tid)
            out_path = pt["cached_path"]
            entry = pt["cached_entry"]
            turn_dur = float(entry["duration_s"])
            turn_sha = str(entry["sha256"])
            turn_bytes = int(entry["bytes"])
            turn_w = int(entry["width"])
            turn_h = int(entry["height"])
            turn_enc = "cached"
        else:
            eng = pt["engine"]
            rid = f"turn_{tid}_{uuid.uuid4().hex[:8]}"
            _progress(base_pct + 2, f"Rendering turn {t_idx + 1}/{total_turns} ({pt['speaker_name']}, {eng})")

            def _turn_prog(snap, _b=base_pct, _idx=t_idx):
                if isinstance(snap, dict) and snap.get("ratio") is not None:
                    frac = float(snap["ratio"])
                    pct = min(85, _b + int(frac * (80.0 / total_turns)))
                    _progress(pct, f"Turn {_idx + 1}/{total_turns}: {snap.get('out_time_s', 0)}s")

            neural_vid: Path | None = None
            work_rid = app / "data" / "work" / rid
            try:
                if eng == "musetalk":
                    if not has_gpu_lease:
                        raise Fail("talk.gpu_required", "MuseTalk turn rendering requires a host GPU lease")
                    if pt["portrait_path"] is None or pt["audio_path"] is None:
                        raise Fail("talk.not_ready", f"Turn {tid} requires portrait and audio for MuseTalk")
                    neural_vid = engines.musetalk.render_turn(
                        app,
                        pt["portrait_path"],
                        pt["audio_path"],
                        bbox_shift=pt["bbox_shift"],
                        fps=fps_int,
                        rid=rid,
                        gpu_device=gpu_device,
                        gpu_uuid=gpu_uuid,
                        progress=lambda p, m, _b=base_pct: _progress(min(85, _b + int(p * 0.6 / total_turns)), m),
                    )
                elif eng == "liveportrait":
                    if not has_gpu_lease:
                        raise Fail("talk.gpu_required", "LivePortrait turn rendering requires a host GPU lease")
                    if pt["portrait_path"] is None or pt["driving_path"] is None:
                        raise Fail("talk.not_ready", f"Turn {tid} requires portrait and driving_ref for LivePortrait")
                    neural_vid = engines.liveportrait.render_turn(
                        app,
                        pt["portrait_path"],
                        pt["driving_path"],
                        motion=pt["turn"].get("motion"),
                        rid=rid,
                        gpu_device=gpu_device,
                        gpu_uuid=gpu_uuid,
                        progress=lambda p, m, _b=base_pct: _progress(min(85, _b + int(p * 0.6 / total_turns)), m),
                    )
                elif eng == "hallo3":
                    if not has_gpu_lease:
                        raise Fail("talk.gpu_required", "Hallo3 turn rendering requires a host GPU lease")
                    if pt["portrait_path"] is None or pt["audio_path"] is None:
                        raise Fail("talk.not_ready", f"Turn {tid} requires portrait and audio for Hallo3")
                    neural_vid = engines.hallo3.render_turn(
                        app,
                        pt["portrait_path"],
                        pt["audio_path"],
                        fps=fps_int,
                        rid=rid,
                        gpu_device=gpu_device,
                        gpu_uuid=gpu_uuid,
                        progress=lambda p, m, _b=base_pct: _progress(min(85, _b + int(p * 0.6 / total_turns)), m),
                    )

                comp = render_compositor_turn(
                    app,
                    turn_dest,
                    layout=pt["layout"],
                    width=width,
                    height=height,
                    fps_num=fps_num,
                    fps_den=fps_den,
                    duration_s=pt["duration_s"],
                    active_speaker_id=pt["speaker_id"] or tid,
                    active_visual=neural_vid if neural_vid is not None else pt["portrait_path"],
                    audio_path=pt["audio_path"],
                    co_speaker_id=(pt["co_speaker"] or {}).get("speaker_id", ""),
                    co_visual=pt["co_path"],
                    cutaway_visual=pt["cutaway_path"],
                    prefer_gpu=prefer_gpu_enc,
                    on_progress=_turn_prog,
                )
            finally:
                if work_rid.exists() and not work_rid.is_symlink():
                    shutil.rmtree(work_rid, ignore_errors=True)

            out_path = comp["path"]
            turn_dur = comp["duration_s"]
            turn_sha = comp["sha256"]
            turn_bytes = comp["bytes"]
            turn_w = comp["width"]
            turn_h = comp["height"]
            turn_enc = comp["encoder"]
            rel_turn = out_path.relative_to(app.resolve()).as_posix()
            store.put_turn_cache(
                c,
                {
                    "cache_key": ckey,
                    "scene_id": scene["scene_id"],
                    "turn_id": tid,
                    "speaker_id": pt["speaker_id"],
                    "engine": eng,
                    "relative_path": rel_turn,
                    "sha256": turn_sha,
                    "bytes": turn_bytes,
                    "duration_s": turn_dur,
                    "width": turn_w,
                    "height": turn_h,
                    "fps_num": fps_num,
                    "fps_den": fps_den,
                    "output_use": pt["output_use"],
                },
            )
            rendered_turn_ids.append(tid)

        aligned = align.align_turn_words(
            str(pt["turn"].get("text") or ""),
            turn_dur,
            turn_start_s=cursor_s,
            rate=rr,
            speaker_id=pt["speaker_id"],
            speaker_name=pt["speaker_name"],
            turn_id=tid,
            audio_path=pt["audio_path"],
            app_dir=app,
        )
        all_word_markers.extend(aligned["word_markers"])
        all_turn_markers.append(aligned["turn_marker"])
        all_subtitles.append(aligned["subtitle"])

        all_uses.append(pt["output_use"])
        for src_txt in pt["license_sources"]:
            if src_txt not in all_sources:
                all_sources.append(src_txt)
        for p_ref in pt["parent_bus_refs"]:
            if p_ref not in all_parents:
                all_parents.append(p_ref)

        rel_audio = (
            pt["audio_path"].relative_to(app.resolve()).as_posix()
            if (pt["audio_path"] is not None and pt["audio_path"].resolve().is_relative_to(app.resolve()))
            else ""
        )
        turn_results.append(
            {
                "turn_id": tid,
                "speaker_id": pt["speaker_id"],
                "speaker_name": pt["speaker_name"],
                "engine": pt["engine"],
                "layout": pt["layout"],
                "cache_key": ckey,
                "cache_hit": pt["cache_hit"],
                "relative_path": out_path.relative_to(app.resolve()).as_posix(),
                "audio_relative_path": rel_audio,
                "audio_ref": str(pt["turn"].get("audio_ref") or ""),
                "sha256": turn_sha,
                "bytes": turn_bytes,
                "start_s": round(cursor_s, 3),
                "end_s": round(cursor_s + turn_dur, 3),
                "duration_s": turn_dur,
                "width": turn_w,
                "height": turn_h,
                "encoder": turn_enc,
                "word_count": aligned["word_count"],
                "alignment_mode": aligned["alignment_mode"],
                "output_use": pt["output_use"],
            }
        )
        cursor_s += turn_dur

    resolved_use = rocko_media.strictest_output_use(all_uses) if all_uses else "commercial"

    if mode == "render_turns":
        with store.tx(c):
            store.bump(c, "scene_render_turns")
        _progress(100, "turns ready")
        return {
            "ok": True,
            "mode": "render_turns",
            "scene_id": scene["scene_id"],
            "cache_hits": cache_hits,
            "cache_misses": cache_misses,
            "rendered_turn_ids": rendered_turn_ids,
            "cached_turn_ids": cached_turn_ids,
            "output_use": resolved_use,
            "turns": turn_results,
        }

    outdir = runner.local_path(app, "data", "outputs")
    outdir.mkdir(parents=True, exist_ok=True)
    render_id = "scn_" + uuid.uuid4().hex[:12]
    dest = outdir / f"{render_id}.mp4"
    _progress(85, "Compositing master multi-speaker scene")
    master = concat_turn_clips(
        app,
        [app / tr["relative_path"] for tr in turn_results],
        dest,
        width=width,
        height=height,
        fps_num=fps_num,
        fps_den=fps_den,
        prefer_gpu=prefer_gpu_enc,
        total_duration_s=cursor_s,
    )
    rel_master = dest.relative_to(app.resolve()).as_posix()

    last_render = {
        "render_id": render_id,
        "relative_path": rel_master,
        "sha256": master["sha256"],
        "bytes": master["bytes"],
        "duration_s": master["duration_s"],
        "width": master["width"],
        "height": master["height"],
        "fps_num": fps_num,
        "fps_den": fps_den,
        "layout": scene_layout,
        "engine": req_engine,
        "encoder": master["encoder"],
        "output_use": resolved_use,
        "license_sources": all_sources,
        "parent_bus_refs": all_parents,
        "turns": turn_results,
        "word_markers": all_word_markers,
        "turn_markers": all_turn_markers,
        "subtitles": all_subtitles,
        "rendered_at": int(time.time()),
    }
    # Patch ONLY last_render atomically on the latest DB row so concurrent edits are never clobbered!
    saved_scene = store.patch_scene_metadata(c, scene["scene_id"], "last_render", last_render, bump_host=True)
    _progress(100, "scene rendered")

    return {
        "ok": True,
        "mode": "render",
        "scene_id": saved_scene["scene_id"],
        "scene_revision": saved_scene["revision"],
        "render_id": render_id,
        "relative_path": rel_master,
        "sha256": master["sha256"],
        "bytes": master["bytes"],
        "duration_s": master["duration_s"],
        "width": master["width"],
        "height": master["height"],
        "fps_num": fps_num,
        "fps_den": fps_den,
        "layout": scene_layout,
        "engine": req_engine,
        "encoder": master["encoder"],
        "output_use": resolved_use,
        "turn_count": len(turn_results),
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
        "rendered_turn_ids": rendered_turn_ids,
        "cached_turn_ids": cached_turn_ids,
        "word_marker_count": len(all_word_markers),
        "turn_marker_count": len(all_turn_markers),
        "turns": [
            {
                "turn_id": tr["turn_id"],
                "speaker_id": tr["speaker_id"],
                "speaker_name": tr["speaker_name"],
                "engine": tr["engine"],
                "layout": tr["layout"],
                "cache_hit": tr["cache_hit"],
                "duration_s": tr["duration_s"],
                "start_s": tr["start_s"],
                "end_s": tr["end_s"],
                "sha256": tr["sha256"],
                "bytes": tr["bytes"],
            }
            for tr in turn_results
        ],
    }
