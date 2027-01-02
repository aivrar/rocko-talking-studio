"""Pure Python stdlib audio WAV analyzer and script-to-shot batch planner for Rocko Talking Studio."""
from __future__ import annotations

import math
from pathlib import Path
import re
import struct
import wave

import runner
import store
from store import Fail

MAX_WAV_BYTES = 64 * 1024 * 1024
DEFAULT_SILENCE_THRESHOLD_DBFS = -45.0
MAX_SCRIPT_CHARS = 12_000
MAX_BATCH_SHOTS = 64
MAX_SHOT_TEXT_CHARS = 220

PROTECTED_SEGMENTS = frozenset({".git", ".venv", ".rocko", "__pycache__", "node_modules"})
WINDOWS_RESERVED = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

EMOTIONS = (
    "neutral",
    "warm",
    "happy",
    "excited",
    "serious",
    "curious",
    "empathetic",
    "confident",
    "calm",
    "surprised",
)
EMOTION_ALIASES = {
    "neutral": "neutral",
    "default": "neutral",
    "plain": "neutral",
    "warm": "warm",
    "friendly": "warm",
    "welcoming": "warm",
    "happy": "happy",
    "smile": "happy",
    "smiling": "happy",
    "joy": "happy",
    "cheerful": "happy",
    "upbeat": "happy",
    "excited": "excited",
    "energetic": "excited",
    "enthusiastic": "excited",
    "hype": "excited",
    "serious": "serious",
    "focused": "serious",
    "formal": "serious",
    "stern": "serious",
    "curious": "curious",
    "inquisitive": "curious",
    "questioning": "curious",
    "empathetic": "empathetic",
    "caring": "empathetic",
    "supportive": "empathetic",
    "confident": "confident",
    "bold": "confident",
    "assured": "confident",
    "assertive": "confident",
    "calm": "calm",
    "thoughtful": "calm",
    "gentle": "calm",
    "relaxed": "calm",
    "surprised": "surprised",
    "amazed": "surprised",
    "shocked": "surprised",
}
EMOTION_MOTION = {
    "neutral": {"region": "all", "strength": 0.85, "eye_retargeting": False, "lip_retargeting": False},
    "warm": {"region": "exp", "strength": 0.95, "eye_retargeting": True, "lip_retargeting": False},
    "happy": {"region": "exp", "strength": 1.05, "eye_retargeting": True, "lip_retargeting": False},
    "excited": {"region": "all", "strength": 1.25, "eye_retargeting": True, "lip_retargeting": False},
    "serious": {"region": "pose", "strength": 0.75, "eye_retargeting": False, "lip_retargeting": False},
    "curious": {"region": "eyes", "strength": 1.0, "eye_retargeting": True, "lip_retargeting": False},
    "empathetic": {"region": "exp", "strength": 0.8, "eye_retargeting": True, "lip_retargeting": False},
    "confident": {"region": "pose", "strength": 0.9, "eye_retargeting": False, "lip_retargeting": False},
    "calm": {"region": "exp", "strength": 0.7, "eye_retargeting": False, "lip_retargeting": False},
    "surprised": {"region": "all", "strength": 1.2, "eye_retargeting": True, "lip_retargeting": False},
}

FRAMING_PRESETS = {
    "extreme_closeup": {"bbox_shift": 6, "label": "Extreme Close-Up (Eyes & Mouth)"},
    "closeup": {"bbox_shift": 4, "label": "Close-Up (Full Face)"},
    "medium_closeup": {"bbox_shift": 0, "label": "Medium Close-Up (Head & Shoulders)"},
    "medium": {"bbox_shift": -4, "label": "Medium Shot (Upper Torso)"},
    "wide_bust": {"bbox_shift": -8, "label": "Wide Bust (Presenter Desk)"},
}
FRAMING_ALIASES = {
    "extreme_closeup": "extreme_closeup",
    "extreme-closeup": "extreme_closeup",
    "ecu": "extreme_closeup",
    "macro": "extreme_closeup",
    "closeup": "closeup",
    "close-up": "closeup",
    "close_up": "closeup",
    "close": "closeup",
    "cu": "closeup",
    "tight": "closeup",
    "medium_closeup": "medium_closeup",
    "medium-closeup": "medium_closeup",
    "mcu": "medium_closeup",
    "head_shoulders": "medium_closeup",
    "portrait": "medium_closeup",
    "medium": "medium",
    "ms": "medium",
    "mid": "medium",
    "wide_bust": "wide_bust",
    "wide-bust": "wide_bust",
    "wide": "wide_bust",
    "bust": "wide_bust",
}

_BRACKET_TAG_RE = re.compile(r"^\s*\[([^\]]{1,80})\]\s*")
_SPEAKER_RE = re.compile(r"^([A-Za-z][A-Za-z0-9 _.-]{0,31}?)(?:\s*\(([^)]{1,60})\))?\s*:\s+(.+)$")
_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*")


def _is_all_caps_speaker(name: str) -> bool:
    return any(ch.isalpha() for ch in name) and name == name.upper()


def _normalize_speaker_key(name: str) -> str:
    return re.sub(r"\s+", " ", name.strip()).lower()


def _strip_leading_bracket_tags(line: str, limit: int = 4) -> tuple[str, str | None, str | None]:
    emotion: str | None = None
    framing: str | None = None
    cur = line
    for _ in range(limit):
        m = _BRACKET_TAG_RE.match(cur)
        if not m:
            break
        emotion, framing = _apply_tag_tokens(m.group(1), emotion, framing)
        cur = cur[m.end() :].strip()
    return cur, emotion, framing


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def resolve_safe_workspace_root(app: Path, ctx: dict) -> tuple[Path, str]:
    """Resolve optional workspace root off C:/mnt/c, falling back to the app directory."""
    raw_ws = ctx.get("workspace_dir") or ctx.get("workspace_root") or ctx.get("workspace")
    if raw_ws is None or (isinstance(raw_ws, str) and not raw_ws.strip()):
        return runner.local_path(app), "workspace"
    if not isinstance(raw_ws, str):
        raise Fail("talk.unsafe_path", "Workspace directory must be a valid path string")
    cleaned = raw_ws.strip()
    if "\x00" in cleaned or ".." in cleaned.replace("\\", "/").split("/"):
        raise Fail("talk.unsafe_path", "Workspace directory must not contain traversal segments")
    if cleaned.replace("\\", "/").startswith("//") or runner.is_system_drive_path(cleaned):
        raise Fail("talk.unsafe_path", "Workspace directory must be located off the system C: drive")
    ws_path = Path(cleaned)
    if any(_is_link(p) for p in (*reversed(ws_path.parents), ws_path)):
        raise Fail("talk.unsafe_path", "Workspace directory must not be a symlink")
    ws_resolved = ws_path.resolve()
    if runner.is_system_drive_path(ws_resolved) or not ws_resolved.is_dir():
        raise Fail("talk.unsafe_path", "Workspace directory is unavailable or targets the system drive")
    return ws_resolved, "workspace"


def resolve_safe_relative_wav(base_dir: Path, raw_rel: object) -> tuple[Path, str]:
    """Strictly validate a relative forward-slash WAV path inside base_dir, rejecting C:, traversal, and symlinks."""
    if not isinstance(raw_rel, str) or not raw_rel.strip() or len(raw_rel) > 240:
        raise Fail("talk.invalid_argument", "relative_path must be a non-empty relative path up to 240 characters")
    rel = raw_rel.strip()
    if _CONTROL_RE.search(rel):
        raise Fail("talk.unsafe_path", "relative_path contains disallowed control characters")
    if (
        "\\" in rel
        or rel.startswith("/")
        or rel.startswith("~")
        or ":" in rel
        or rel.lower() == "/mnt/c"
        or rel.lower().startswith("/mnt/c/")
    ):
        raise Fail("talk.unsafe_path", "relative_path must be a forward-slash relative path off the system C: drive")
    parts = rel.split("/")
    for part in parts:
        if not part or part.endswith((".", " ")):
            raise Fail("talk.unsafe_path", "relative_path must not contain traversal or empty segments")
        low = part.lower()
        if low in PROTECTED_SEGMENTS or low == ".env" or low.startswith(".env."):
            raise Fail("talk.unsafe_path", f"relative_path cannot access protected path segment '{part}'")
        stem = part.split(".", 1)[0].rstrip().upper()
        if stem in WINDOWS_RESERVED:
            raise Fail("talk.unsafe_path", f"relative_path uses reserved filename '{part}'")

    base_res = base_dir.resolve()
    if base_dir.is_symlink() or runner.is_system_drive_path(base_res):
        raise Fail("talk.unsafe_path", "Base directory must be local and off the system C: drive")

    cur = base_res
    for part in parts:
        cur = cur / part
        if _is_link(cur):
            raise Fail("talk.unsafe_path", "WAV path must not traverse symlinks")
    resolved = cur.resolve()
    if not resolved.is_relative_to(base_res) or runner.is_system_drive_path(resolved):
        raise Fail("talk.unsafe_path", "WAV path escapes workspace or targets the system drive")
    if not resolved.is_file():
        raise Fail("talk.not_found", f"WAV file not found: {'/'.join(parts)}")
    if resolved.suffix.lower() != ".wav":
        raise Fail("talk.invalid_audio", "audio_inspect supports uncompressed PCM .wav files only")
    return resolved, "/".join(parts)


def _decode_chunk_samples(raw: bytes, sampwidth: int) -> tuple[list[int], float, int, int]:
    """Decode raw PCM bytes into signed centered integer samples with scale and clipping bounds."""
    if sampwidth == 1:
        count = len(raw)
        vals = [b - 128 for b in struct.unpack(f"<{count}B", raw)]
        return vals, 128.0, 127, -128
    if sampwidth == 2:
        count = len(raw) // 2
        vals = list(struct.unpack(f"<{count}h", raw[: count * 2]))
        return vals, 32768.0, 32767, -32768
    if sampwidth == 3:
        count = len(raw) // 3
        trimmed = raw[: count * 3]
        buf = bytearray(count * 4)
        mv = memoryview(trimmed)
        buf[1::4] = mv[0::3]
        buf[2::4] = mv[1::3]
        buf[3::4] = mv[2::3]
        vals = [v >> 8 for v in struct.unpack(f"<{count}i", buf)]
        return vals, 8388608.0, 8388607, -8388608
    if sampwidth == 4:
        count = len(raw) // 4
        vals = list(struct.unpack(f"<{count}i", raw[: count * 4]))
        return vals, 2147483648.0, 2147483647, -2147483648
    raise Fail("talk.invalid_audio", f"Unsupported WAV sample width: {sampwidth * 8}-bit")


def _validate_pcm_header(stream, size):
    # wave rounds bit depths up to bytes and accepts partial data chunks.
    riff, length, kind = struct.unpack("<4sI4s", stream.read(12))
    end = length + 8
    if riff != b"RIFF" or kind != b"WAVE" or end > size:
        raise Fail("talk.invalid_audio", "Invalid or truncated RIFF/WAVE file")
    frame_size = 0
    while stream.tell() + 8 <= end:
        tag, length = struct.unpack("<4sI", stream.read(8))
        stop = stream.tell() + length
        if stop > end:
            raise Fail("talk.invalid_audio", "Truncated WAV chunk")
        if tag == b"fmt ":
            if length < 16:
                raise Fail("talk.invalid_audio", "Incomplete WAV format")
            channels, frame_size, bits = struct.unpack("<2xH8xHH", stream.read(16))
            if bits not in (8, 16, 24, 32) or not channels or frame_size != channels * (bits // 8):
                raise Fail("talk.invalid_audio", "Invalid PCM bit depth or frame alignment")
        elif tag == b"data":
            if not frame_size or length % frame_size:
                raise Fail("talk.invalid_audio", "Incomplete WAV frame or missing format")
            stream.seek(0)
            return
        stream.seek(stop + (length & 1))
    raise Fail("talk.invalid_audio", "Missing WAV data")


def analyze_wav(
    wav_path: Path,
    *,
    source: str,
    source_label: str,
    silence_threshold_dbfs: float = DEFAULT_SILENCE_THRESHOLD_DBFS,
    fps: int = 25,
) -> dict:
    """Analyze a PCM WAV take using pure Python stdlib wave + struct and judge lip-sync readiness."""
    size = wav_path.stat().st_size
    if size <= 0:
        raise Fail("talk.invalid_audio", "WAV file is empty")
    if size > MAX_WAV_BYTES:
        raise Fail("talk.invalid_audio", f"WAV file exceeds {MAX_WAV_BYTES // (1024 * 1024)} MiB inspection limit")

    sha = store.sha256_file(wav_path)
    try:
        with wav_path.open("rb") as stream:
            _validate_pcm_header(stream, size)
            wf = wave.open(stream, "rb")
            comptype = wf.getcomptype()
            if comptype != "NONE":
                raise Fail("talk.invalid_audio", f"Unsupported compressed WAV format: {comptype}")
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            sample_rate = wf.getframerate()
            total_frames = wf.getnframes()
            if channels < 1 or sample_rate < 1 or sampwidth not in (1, 2, 3, 4):
                raise Fail("talk.invalid_audio", "WAV header has unsupported channels, sample rate, or bit depth")

            threshold_lin = 10.0 ** (silence_threshold_dbfs / 20.0)
            peak_abs = 0.0
            sum_sq = 0.0
            total_samples = 0
            clipping_count = 0
            first_active_frame: int | None = None
            last_active_frame: int | None = None

            frames_read = 0
            chunk_frames = max(1, 16_384 // channels)
            while True:
                raw = wf.readframes(chunk_frames)
                if not raw:
                    break
                vals, scale, clip_hi, clip_lo = _decode_chunk_samples(raw, sampwidth)
                n_frames = len(vals) // channels
                if n_frames <= 0:
                    break
                inv_scale = 1.0 / scale
                threshold_int = threshold_lin * scale

                if channels == 1:
                    for idx, v in enumerate(vals[:n_frames]):
                        if v >= clip_hi or v <= clip_lo:
                            clipping_count += 1
                        av = -v if v < 0 else v
                        nv = av * inv_scale
                        if nv > peak_abs:
                            peak_abs = nv
                        sum_sq += nv * nv
                        if av >= threshold_int:
                            fidx = frames_read + idx
                            if first_active_frame is None:
                                first_active_frame = fidx
                            last_active_frame = fidx
                    total_samples += n_frames
                else:
                    for idx in range(n_frames):
                        base = idx * channels
                        frame_peak = 0
                        for ch in range(channels):
                            v = vals[base + ch]
                            if v >= clip_hi or v <= clip_lo:
                                clipping_count += 1
                            av = -v if v < 0 else v
                            if av > frame_peak:
                                frame_peak = av
                            nv = av * inv_scale
                            sum_sq += nv * nv
                        nv_frame = frame_peak * inv_scale
                        if nv_frame > peak_abs:
                            peak_abs = nv_frame
                        if frame_peak >= threshold_int:
                            fidx = frames_read + idx
                            if first_active_frame is None:
                                first_active_frame = fidx
                            last_active_frame = fidx
                    total_samples += n_frames * channels
                frames_read += n_frames
    except Fail:
        raise
    except (wave.Error, EOFError, struct.error, OSError, RuntimeError) as exc:
        raise Fail("talk.invalid_audio", f"Could not parse WAV file: {exc}")

    if frames_read != total_frames:
        raise Fail("talk.invalid_audio", "Truncated PCM data")
    actual_frames = frames_read
    duration_s = round(actual_frames / float(sample_rate), 3) if actual_frames > 0 else 0.0
    bit_depth = sampwidth * 8
    rms = math.sqrt(sum_sq / total_samples) if total_samples > 0 else 0.0
    peak_dbfs = round(20.0 * math.log10(peak_abs), 2) if peak_abs > 1e-6 else -120.0
    rms_dbfs = round(20.0 * math.log10(rms), 2) if rms > 1e-6 else -120.0

    if actual_frames == 0:
        leading_silence_ms = 0
        trailing_silence_ms = 0
        speech_active_s = 0.0
    elif first_active_frame is None or last_active_frame is None:
        full_ms = int(round((actual_frames / float(sample_rate)) * 1000.0))
        leading_silence_ms = full_ms
        trailing_silence_ms = full_ms
        speech_active_s = 0.0
    else:
        leading_silence_ms = int(round((first_active_frame / float(sample_rate)) * 1000.0))
        trailing_silence_ms = int(round(((actual_frames - 1 - last_active_frame) / float(sample_rate)) * 1000.0))
        speech_active_s = round(((last_active_frame - first_active_frame + 1) / float(sample_rate)), 3)

    estimated_frames = int(round(duration_s * fps)) if duration_s > 0 else 0

    issues: list[dict[str, str]] = []
    recs: list[str] = []

    if actual_frames == 0 or duration_s < 0.25:
        issues.append({
            "level": "error",
            "message": "Audio take is shorter than 0.25 s; lip-sync needs audible speech.",
        })
        recs.append("Record or synthesize at least 0.25 s of speech audio.")
    if peak_dbfs <= -50.0 or rms_dbfs <= -55.0:
        issues.append({
            "level": "error",
            "message": f"Audio is near-silent (peak {peak_dbfs:.1f} dBFS, RMS {rms_dbfs:.1f} dBFS).",
        })
        recs.append("Normalize voice gain toward -20..-14 dBFS RMS with peak around -3..-1 dBFS.")
    if sample_rate < 8000:
        issues.append({
            "level": "error",
            "message": f"Sample rate {sample_rate} Hz is too low for clear phoneme extraction.",
        })
        recs.append("Resample narration to 16000 Hz or 24000 Hz mono 16-bit PCM WAV.")

    if clipping_count > 0:
        issues.append({
            "level": "warning",
            "message": f"Detected {clipping_count} clipped sample(s) hitting digital full scale.",
        })
        recs.append("Lower gain or apply a soft limiter at -1.0 dBFS to eliminate clipping.")
    elif peak_dbfs > -0.5 and peak_dbfs > -50.0:
        issues.append({"level": "warning", "message": f"Peak level is hot ({peak_dbfs:.2f} dBFS); minimal headroom."})
        recs.append("Leave 1 to 3 dB of peak headroom before lip-sync.")
    if -55.0 < rms_dbfs < -32.0:
        issues.append({"level": "warning", "message": f"Average speech loudness is quiet ({rms_dbfs:.1f} dBFS RMS)."})
        recs.append("Boost speech loudness toward -20..-14 dBFS RMS for crisp jaw articulation.")
    if channels > 1:
        issues.append({
            "level": "warning",
            "message": f"Take has {channels} channels; mono (1 ch) is ideal for MuseTalk.",
        })
        recs.append("Downmix to mono WAV before final render to avoid stereo phase imbalance.")
    if sample_rate >= 8000 and sample_rate not in (16000, 22050, 24000, 44100, 48000):
        issues.append({"level": "warning", "message": f"Non-standard sample rate ({sample_rate} Hz)."})
        recs.append("Use 16000 Hz, 24000 Hz, or 48000 Hz WAV for predictable frame alignment.")
    if bit_depth < 16:
        issues.append({
            "level": "warning",
            "message": f"Low bit depth ({bit_depth}-bit PCM); quantization noise may degrade lip-sync.",
        })
        recs.append("Export as 16-bit signed PCM WAV.")
    if (
        actual_frames > 0
        and first_active_frame is not None
        and (leading_silence_ms > 1500 or trailing_silence_ms > 1500)
    ):
        issues.append(
            {
                "level": "warning",
                "message": f"Long dead air detected (lead {leading_silence_ms} ms, trail {trailing_silence_ms} ms).",
            }
        )
        recs.append("Trim leading/trailing silence under 1500 ms to avoid idle mouth drift.")
    if duration_s > 300.0:
        issues.append({
            "level": "warning",
            "message": f"Take is {duration_s:.1f} s (> 5 min); long clips increase GPU memory pressure.",
        })
        recs.append("Split long narration into per-shot takes using batch_plan.")

    has_error = any(i["level"] == "error" for i in issues)
    has_warning = any(i["level"] == "warning" for i in issues)
    if has_error:
        verdict = "fail"
        ready = False
        summary = "Not ready for lip-sync — fix blocking audio issues before rendering."
    elif has_warning:
        verdict = "warning"
        ready = True
        summary = (
            f"Usable for lip-sync with {len(issues)} warning(s) "
            f"({duration_s:.2f}s · {sample_rate} Hz · {bit_depth}-bit)."
        )
    else:
        verdict = "ready"
        ready = True
        summary = (
            f"Lip-sync ready ({duration_s:.2f}s · {sample_rate} Hz · "
            f"{channels}ch · {bit_depth}-bit · peak {peak_dbfs:.1f} dBFS)."
        )
        recs.append("Audio levels, silence margins, and format look clean for MuseTalk & LivePortrait.")

    return {
        "ok": True,
        "source": source,
        "source_label": source_label,
        "sha256": sha,
        "bytes": size,
        "duration_s": duration_s,
        "speech_active_s": speech_active_s,
        "estimated_frames": estimated_frames,
        "fps": fps,
        "sample_rate": sample_rate,
        "channels": channels,
        "bit_depth": bit_depth,
        "total_frames": actual_frames,
        "peak_dbfs": peak_dbfs,
        "rms_dbfs": rms_dbfs,
        "leading_silence_ms": leading_silence_ms,
        "trailing_silence_ms": trailing_silence_ms,
        "clipping_count": clipping_count,
        "verdict": verdict,
        "ready_for_lipsync": ready,
        "summary": summary,
        "issues": issues[:20],
        "recommendations": recs[:12],
    }


def _apply_tag_tokens(raw_tags: str, emotion: str | None, framing: str | None) -> tuple[str | None, str | None]:
    for token in re.split(r"[,|/;+]+", raw_tags):
        key = token.strip().lower().replace(" ", "_")
        if not key:
            continue
        if key in EMOTION_ALIASES and emotion is None:
            emotion = EMOTION_ALIASES[key]
        elif key in FRAMING_ALIASES and framing is None:
            framing = FRAMING_ALIASES[key]
    return emotion, framing


def parse_script_to_shots(
    script: str,
    *,
    wpm: int = 150,
    fps: int = 25,
    default_framing: str = "medium_closeup",
    default_emotion: str = "neutral",
    pause_between_shots_s: float = 0.4,
) -> dict:
    """Parse a multi-line narration script into ordered talking-head shots with timing, emotion, and framing."""
    if not isinstance(script, str) or not script.strip():
        raise Fail("talk.invalid_argument", "script must be non-empty text")
    if len(script) > MAX_SCRIPT_CHARS:
        raise Fail("talk.invalid_argument", f"script must be at most {MAX_SCRIPT_CHARS} characters")
    if not isinstance(default_framing, str) or default_framing not in FRAMING_PRESETS:
        raise Fail("talk.invalid_argument", "default_framing must be one of: " + ", ".join(FRAMING_PRESETS))
    if not isinstance(default_emotion, str) or default_emotion not in EMOTION_MOTION:
        raise Fail("talk.invalid_argument", "default_emotion must be one of: " + ", ".join(EMOTIONS))

    raw_lines = [ln.strip() for ln in script.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if not raw_lines:
        raise Fail("talk.invalid_argument", "script contains no speakable lines")
    if len(raw_lines) > MAX_BATCH_SHOTS:
        raise Fail("talk.invalid_argument", f"script exceeds maximum of {MAX_BATCH_SHOTS} shots per batch plan")

    # Pass 1: count candidate speaker prefixes across lines so repeated speaker names are recognized
    speaker_counts: dict[str, int] = {}
    for raw in raw_lines:
        body, _, _ = _strip_leading_bracket_tags(raw, limit=4)
        sm = _SPEAKER_RE.match(body)
        if sm:
            cand = sm.group(1).strip()
            if not cand.lower().startswith(("http", "https", "sha256")):
                key = _normalize_speaker_key(cand)
                speaker_counts[key] = speaker_counts.get(key, 0) + 1

    shots: list[dict] = []
    cursor_s = 0.0
    total_words = 0

    for idx, raw in enumerate(raw_lines, start=1):
        # Extract any leading [tag] blocks (e.g. [happy] [closeup] or [excited|medium_closeup])
        line, emotion, framing = _strip_leading_bracket_tags(raw, limit=4)
        speaker = ""

        # Optional "SPEAKER (tags): spoken text" prefix — only treat Prefix: as a speaker label
        # when ALL-CAPS (e.g. HOST:), includes parenthetical tags (Jane (warm):), or repeats across lines.
        sm = _SPEAKER_RE.match(line)
        if sm:
            cand_speaker = sm.group(1).strip()
            paren_tags = (sm.group(2) or "").strip()
            norm_key = _normalize_speaker_key(cand_speaker)
            is_speaker_label = (
                not cand_speaker.lower().startswith(("http", "https", "sha256"))
                and (
                    _is_all_caps_speaker(cand_speaker)
                    or bool(paren_tags)
                    or speaker_counts.get(norm_key, 0) >= 2
                )
            )
            if is_speaker_label:
                speaker = cand_speaker[:32]
                if paren_tags:
                    emotion, framing = _apply_tag_tokens(paren_tags, emotion, framing)
                line = sm.group(3).strip()
                # Also extract trailing [tag] right after speaker prefix
                for _ in range(2):
                    m = _BRACKET_TAG_RE.match(line)
                    if not m:
                        break
                    emotion, framing = _apply_tag_tokens(m.group(1), emotion, framing)
                    line = line[m.end() :].strip()

        spoken_text = re.sub(r"\s+", " ", line).strip()
        if not spoken_text:
            continue

        if emotion is None:
            if spoken_text.endswith("?"):
                emotion = "curious"
            elif spoken_text.endswith("!"):
                emotion = "excited"
            else:
                emotion = default_emotion

        if framing is None:
            framing = default_framing

        words = _WORD_RE.findall(spoken_text)
        word_count = len(words) if words else max(1, len(spoken_text.split()))
        commas = spoken_text.count(",") + spoken_text.count(";")
        sentence_stops = max(0, spoken_text.count(".") + spoken_text.count("!") + spoken_text.count("?") - 1)
        pause_bonus_s = min(1.5, commas * 0.12 + sentence_stops * 0.25)
        est_duration_s = round(max(0.8, (word_count / float(wpm)) * 60.0 + pause_bonus_s), 2)
        est_frames = max(1, int(round(est_duration_s * fps)))

        start_s = round(cursor_s, 2)
        end_s = round(start_s + est_duration_s, 2)
        cursor_s = end_s + pause_between_shots_s
        total_words += word_count

        preset = FRAMING_PRESETS[framing]
        motion = dict(EMOTION_MOTION[emotion])

        shots.append(
            {
                "index": len(shots) + 1,
                "speaker": speaker,
                "text": spoken_text,
                "word_count": word_count,
                "emotion": emotion,
                "framing": framing,
                "bbox_shift": preset["bbox_shift"],
                "estimated_duration_s": est_duration_s,
                "estimated_frames": est_frames,
                "start_s": start_s,
                "end_s": end_s,
                "motion_region": motion["region"],
                "motion_strength": motion["strength"],
                "eye_retargeting": motion["eye_retargeting"],
                "lip_retargeting": motion["lip_retargeting"],
            }
        )

    if not shots:
        raise Fail("talk.invalid_argument", "script contains no speakable text after removing tags")

    total_duration_s = round(shots[-1]["end_s"], 2)
    total_frames = max(1, int(round(total_duration_s * fps)))
    return {
        "wpm": wpm,
        "fps": fps,
        "default_framing": default_framing,
        "pause_between_shots_s": round(float(pause_between_shots_s), 2),
        "shot_count": len(shots),
        "total_words": total_words,
        "total_duration_s": total_duration_s,
        "total_frames": total_frames,
        "shots": shots,
    }
