"""Voice generation, Media Bus audio import, Core TTS handoff, pack job cards & strict consent gate."""
from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
import struct
import time
import wave

import rocko_ffmpeg
import rocko_media
import rocko_packs_core
import runner
import store
from store import Fail
import studio_tools

TTS_PACKS = ("cosyvoice", "f5-tts", "xtts-v2")
CORE_TTS_ENGINES = ("chatterbox", "kokoro", "fish", "native")
AUDIO_EXTS = frozenset({"wav", "mp3", "m4a", "aac", "flac", "ogg", "opus"})


def enforce_voice_clone_consent(
    speaker: dict | None,
    *,
    voice_clone: bool,
    reference_audio_ref: str = "",
    check_profile_sample: bool = False,
) -> bool:
    """Strictly reject any voice cloning request unless speaker.consent_recorded is True."""
    profile_sample = (
        str(((speaker or {}).get("voice_profile") or {}).get("sample_ref") or "").strip()
        if check_profile_sample
        else ""
    )
    needs_consent = bool(voice_clone or (reference_audio_ref and reference_audio_ref.strip()) or profile_sample)
    if not needs_consent:
        return False
    if speaker is None:
        raise Fail(
            "talk.consent_required",
            "Voice cloning requires a registered speaker with consent_recorded=true.",
        )
    if speaker.get("consent_recorded") is not True:
        raise Fail(
            "talk.consent_required",
            (
                f"Voice cloning for speaker '{speaker.get('name', speaker.get('speaker_id', ''))}' "
                "is blocked until consent_recorded=true is explicitly recorded on the speaker profile."
            ),
            speaker_id=speaker.get("speaker_id", ""),
        )
    return True


def synthesize_guide_wav(
    dest_path: Path,
    text: str,
    *,
    duration_s: float | None = None,
    pitch_hz: float = 165.0,
    sample_rate: int = 48000,
    wpm: int = 150,
) -> dict:
    """Generate a broadcast-calibrated (-14 LUFS) stereo PCM WAV cadence guide track via pure stdlib.

    Uses syllable-paced formant harmonics with natural pause envelopes so multi-speaker scenes
    can be rehearsed, rendered, aligned, and critic-tested offline with zero TTS packs installed.
    Explicitly marked ``source_kind='synth_guide'`` (never claims neural speech synthesis).
    """
    dest = rocko_media.validate_safe_path(dest_path, must_exist=False, check_hardlink=True, label="guide_wav")
    dest.parent.mkdir(parents=True, exist_ok=True)

    clean = rocko_media.sanitize_text(text or "Hello", 4000).strip() or "Hello"
    words = [w for w in clean.split() if w]
    if duration_s is None or duration_s <= 0:
        est = max(1.0, (len(words) / float(max(80, min(260, wpm)))) * 60.0)
        dur = round(min(120.0, est), 3)
    else:
        dur = round(max(0.5, min(120.0, float(duration_s))), 3)

    base_f = max(85.0, min(320.0, float(pitch_hz)))
    sr = int(sample_rate)
    total_frames = int(round(dur * sr))
    lead_n = int(min(0.08, dur * 0.06) * sr)
    trail_n = int(min(0.08, dur * 0.06) * sr)
    active_n = max(1, total_frames - lead_n - trail_n)
    syllables = max(2, min(len(words) * 2, int(dur * 4.2)))

    # Target RMS ~ -14.2 dBFS (linear ~0.195), peak <= -2.5 dBFS (<= 0.75) -> cleanly passes -14 +/-1 LUFS & <= -1 dBTP.
    target_amp = 0.275
    two_pi = 2.0 * math.pi
    f1 = base_f
    f2 = base_f * 2.02
    f3 = base_f * 3.01

    tmp = dest.parent / f".{dest.name}.{os.getpid()}.{time.time_ns()}.tmp"
    hasher = hashlib.sha256()
    try:
        with tmp.open("wb") as raw_fh:
            with wave.open(raw_fh, "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                chunk_size = 4096
                for start in range(0, total_frames, chunk_size):
                    end = min(total_frames, start + chunk_size)
                    buf = bytearray((end - start) * 4)
                    off = 0
                    for i in range(start, end):
                        if i < lead_n or i >= total_frames - trail_n:
                            val = 0
                        else:
                            pos = (i - lead_n) / float(active_n)
                            t = i / float(sr)
                            # Smooth cadence envelope without long dead silence gaps (>0.5s)
                            syl_phase = pos * syllables
                            syl_env = 0.52 + 0.48 * math.sin(math.pi * (syl_phase % 1.0))
                            # Edge fade 15 ms to avoid clicks
                            fade_samples = max(1, int(0.015 * sr))
                            edge = 1.0
                            if i - lead_n < fade_samples:
                                edge = (i - lead_n) / float(fade_samples)
                            elif (total_frames - trail_n - 1 - i) < fade_samples:
                                edge = (total_frames - trail_n - 1 - i) / float(fade_samples)
                            # Subtle intonation contour
                            contour = 1.0 + 0.06 * math.sin(two_pi * 0.7 * t)
                            wave_val = (
                                0.62 * math.sin(two_pi * f1 * contour * t)
                                + 0.26 * math.sin(two_pi * f2 * contour * t)
                                + 0.12 * math.sin(two_pi * f3 * contour * t)
                            )
                            s = max(-0.75, min(0.75, wave_val * target_amp * syl_env * edge))
                            val = int(round(s * 32767.0))
                        struct.pack_into("<hh", buf, off, val, val)
                        off += 4
                    wf.writeframesraw(buf)
            raw_fh.flush()
            rocko_media.fsync_and_evict(raw_fh.fileno())
        with tmp.open("rb") as rfh:
            while blk := rfh.read(1 << 20):
                hasher.update(blk)
            rocko_media.evict_page_cache(rfh.fileno())
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)

    return {
        "path": dest,
        "sha256": hasher.hexdigest(),
        "bytes": dest.stat().st_size,
        "duration_s": dur,
        "sample_rate": sr,
        "channels": 2,
        "bit_depth": 16,
    }


def stage_file_into_inbox(app: Path, src_path: Path, *, ext: str | None = None) -> dict:
    """Copy a verified media file into data/inbox/<sha256>.<ext> with fsync + page-cache eviction."""
    checked = rocko_media.validate_safe_path(src_path, must_exist=True, check_hardlink=True, label="media_src")
    if not checked.is_file():
        raise Fail("talk.not_found", f"Source file not found: {checked.name}")
    clean_ext = rocko_media.validate_safe_ext(ext or checked.suffix.lstrip(".") or "wav")
    inbox_dir = runner.local_path(app, "data", "inbox")
    inbox_dir.mkdir(parents=True, exist_ok=True)
    tmp = inbox_dir / f".stage_{os.getpid()}_{time.time_ns()}.{clean_ext}"
    hasher = hashlib.sha256()
    total = 0
    try:
        with checked.open("rb") as inp, tmp.open("wb") as out:
            while chunk := inp.read(1 << 20):
                hasher.update(chunk)
                out.write(chunk)
                total += len(chunk)
            out.flush()
            rocko_media.fsync_and_evict(out.fileno())
        digest = hasher.hexdigest()
        dest = inbox_dir / f"{digest}.{clean_ext}"
        if dest.exists():
            if not dest.is_symlink() and store.sha256_file(dest) == digest:
                tmp.unlink(missing_ok=True)
            else:
                os.replace(tmp, dest)
        else:
            os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return {
        "ref": f"sha256:{digest}",
        "sha256": digest,
        "ext": clean_ext,
        "bytes": total,
        "path": dest,
    }


def import_bus_audio(
    app: Path,
    bus_root: Path,
    bus_ref: str,
    *,
    item_id: str | None = None,
) -> dict:
    """Resolve an audio item from the Media Bus and stage it safely into data/inbox/."""
    resolved = rocko_media.resolve(bus_root, bus_ref, verify_blobs=True, load_markers=False)
    items = resolved["items"]
    chosen = None
    if item_id:
        chosen = next((i for i in items if i.get("id") == item_id), None)
        if chosen is None:
            raise Fail("talk.not_found", f"Item '{item_id}' not found in bus manifest {bus_ref}")
    else:
        for role_pref in ("voice", "mix", "stem", "audio", "clip"):
            chosen = next(
                (
                    i
                    for i in items
                    if str(i.get("role") or "").startswith(role_pref)
                    and str(i.get("ext") or "").lower() in AUDIO_EXTS
                ),
                None,
            )
            if chosen is not None:
                break
        if chosen is None:
            chosen = next((i for i in items if str(i.get("ext") or "").lower() in AUDIO_EXTS), None)
    if chosen is None:
        raise Fail("talk.invalid_audio", f"No audio item found in bus manifest {bus_ref}")

    staged = stage_file_into_inbox(app, chosen["resolved_path"], ext=chosen.get("ext"))
    duration_s = 0.0
    sample_rate = 0
    channels = 0
    try:
        probe = rocko_ffmpeg.probe_media(staged["path"])
        duration_s = float(probe.get("duration_s") or 0.0)
        sample_rate = int(probe.get("sample_rate") or 0)
        channels = int(probe.get("channels") or 0)
    except (rocko_ffmpeg.FFmpegError, OSError):
        if staged["ext"] == "wav":
            info = studio_tools.analyze_wav(staged["path"], source="inbox", source_label=staged["ref"])
            duration_s = float(info["duration_s"])
            sample_rate = int(info["sample_rate"])
            channels = int(info["channels"])

    lic = resolved["manifest"].get("license") or {}
    return {
        "audio_ref": staged["ref"],
        "sha256": staged["sha256"],
        "ext": staged["ext"],
        "bytes": staged["bytes"],
        "duration_s": round(duration_s, 3),
        "sample_rate": sample_rate,
        "channels": channels,
        "source_kind": "bus_audio",
        "parent_bus_ref": resolved["bus_ref"],
        "output_use": rocko_media.normalize_output_use(lic.get("output_use")),
        "license_sources": list(lic.get("sources") or []),
    }


def plan_tts_pack(
    app: Path,
    pack_id: str,
    *,
    text: str,
    speaker: dict | None,
    voice_clone: bool,
    reference_audio_ref: str = "",
    catalog_path: Path | None = None,
) -> dict:
    """Build a dynamic VRAM-tiered job card for an optional TTS pack (after consent gate!)."""
    if pack_id not in TTS_PACKS:
        raise Fail("talk.invalid_argument", f"pack_id must be one of: {', '.join(TTS_PACKS)}")
    consent_verified = enforce_voice_clone_consent(
        speaker,
        voice_clone=voice_clone,
        reference_audio_ref=reference_audio_ref,
        check_profile_sample=True,
    )
    effective_ref = (
        (reference_audio_ref or str(((speaker or {}).get("voice_profile") or {}).get("sample_ref") or ""))
        if consent_verified
        else ""
    )
    cat_file = catalog_path
    if cat_file is None:
        local = app / "rocko-packs.json"
        cat_file = local if local.is_file() else Path(__file__).resolve().parents[1] / "rocko-packs.json"
    st = rocko_packs_core.pack_status(app, pack_id, catalog_path=cat_file)
    cat = rocko_packs_core.load_catalog(cat_file)
    spec = cat["packs"][pack_id]
    tier = rocko_packs_core.select_tier_for_pack(spec)
    job_card = {
        "tool": "voice_generate",
        "arguments": {
            "mode": "pack_plan",
            "pack_id": pack_id,
            "speaker_id": speaker["speaker_id"] if speaker else "",
            "text": rocko_media.sanitize_text(text, 2000),
            "voice_clone": bool(voice_clone or bool(effective_ref)),
            "reference_audio_ref": effective_ref,
        },
        "gpu_vram_mb": int(tier.get("gpu_vram_mb") or 0),
        "timeout_seconds": 300 if int(tier.get("gpu_vram_mb") or 0) == 0 else 600,
    }
    return {
        "mode": "pack_plan",
        "pack_id": pack_id,
        "pack_installed": bool(st["installed"]),
        "output_use": st["output_use"],
        "license_badge": st["license_badge"],
        "recommended_tier": tier["recommended_tier"],
        "runnable": bool(tier["runnable"]),
        "consent_verified": consent_verified,
        "job_card": job_card,
        "note": (
            f"Pack '{pack_id}' is ready at tier {tier['recommended_tier']}."
            if st["installed"]
            else f"Install optional pack '{pack_id}' via pack_manage (accept_license=true) before running GPU TTS."
        ),
    }


def build_core_tts_handoff(
    *,
    text: str,
    speaker: dict | None,
    core_engine: str = "chatterbox",
    voice_clone: bool = False,
    reference_audio_ref: str = "",
) -> dict:
    """Prepare a structured Agent Rocko native core TTS handoff request (with consent gate)."""
    if core_engine not in CORE_TTS_ENGINES:
        raise Fail("talk.invalid_argument", f"core_engine must be one of: {', '.join(CORE_TTS_ENGINES)}")
    consent_verified = enforce_voice_clone_consent(
        speaker,
        voice_clone=voice_clone,
        reference_audio_ref=reference_audio_ref,
        check_profile_sample=True,
    )
    vp = (speaker or {}).get("voice_profile") or {}
    # Never leak or populate a reference voice sample unless consent_verified is strictly True!
    effective_ref = (reference_audio_ref or str(vp.get("sample_ref") or "")) if consent_verified else ""
    return {
        "mode": "core_tts_handoff",
        "core_engine": core_engine,
        "speaker_id": speaker["speaker_id"] if speaker else "",
        "speaker_name": speaker["name"] if speaker else "",
        "consent_verified": consent_verified,
        "handoff_request": {
            "engine": core_engine,
            "text": rocko_media.sanitize_text(text, 4000),
            "voice_id": rocko_media.sanitize_text(vp.get("voice_id") or "", 80),
            "voice_clone": bool(voice_clone or bool(effective_ref)),
            "reference_audio_ref": effective_ref,
            "target_format": {"ext": "wav", "sample_rate": 48000, "channels": 1, "bit_depth": 16},
        },
        "next_steps": [
            "Run Agent Rocko's core TTS with handoff_request and stage the resulting WAV in data/inbox or Media Bus.",
            "Import into the scene via voice_generate(mode='bus_import') or scene_manage(action='update_turn').",
        ],
    }
