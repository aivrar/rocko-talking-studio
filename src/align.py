"""Word-level caption & Media Bus marker timing alignment + optional WhisperX pack adapter."""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
import struct
import subprocess
import sys
import wave

import rocko_media
import rocko_otio
import rocko_packs_core

_WORD_RE = re.compile(r"[A-Za-z0-9\u00C0-\u024F\u4E00-\u9FFF]+(?:['’-][A-Za-z0-9]+)*|[.,!?;:]")
_VOWEL_GROUP_RE = re.compile(r"[aeiouy]+", re.IGNORECASE)
_PUNCT_ONLY_RE = re.compile(r"^[.,!?;:]+$")

PACK_ID = "whisperx"


def _estimate_syllables(word: str) -> float:
    clean = re.sub(r"[^A-Za-z0-9\u4E00-\u9FFF]", "", word)
    if not clean:
        return 0.5
    cjk_count = sum(1 for ch in clean if "\u4e00" <= ch <= "\u9fff")
    if cjk_count > 0:
        return float(max(1, cjk_count))
    groups = _VOWEL_GROUP_RE.findall(clean)
    count = len(groups)
    if clean.lower().endswith("e") and count > 1:
        count -= 1
    return float(max(1, count))


def _wav_active_window(audio_path: Path | None, duration_s: float) -> tuple[float, float]:
    """Detect active speech window [start_s, end_s] inside a PCM WAV file using pure stdlib."""
    if audio_path is None or not audio_path.is_file() or audio_path.is_symlink():
        return 0.0, max(0.1, duration_s)
    if audio_path.suffix.lower() != ".wav":
        return 0.0, max(0.1, duration_s)
    try:
        with wave.open(str(audio_path), "rb") as wf:
            if wf.getcomptype() != "NONE":
                return 0.0, max(0.1, duration_s)
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            total = wf.getnframes()
            if ch < 1 or sr < 1 or sw != 2 or total <= 0:
                return 0.0, max(0.1, duration_s)
            actual_dur = total / float(sr)
            win_frames = max(1, int(sr * 0.02))  # 20ms windows
            threshold = 0.015 * 32768.0
            first_win = None
            last_win = None
            win_idx = 0
            while True:
                raw = wf.readframes(win_frames)
                if not raw:
                    break
                n_samples = len(raw) // 2
                if n_samples <= 0:
                    break
                samples = struct.unpack(f"<{n_samples}h", raw[: n_samples * 2])
                peak = max(abs(s) for s in samples)
                if peak >= threshold:
                    if first_win is None:
                        first_win = win_idx
                    last_win = win_idx
                win_idx += 1
            if first_win is None or last_win is None:
                return 0.0, max(0.1, actual_dur)
            start_s = max(0.0, first_win * 0.02)
            end_s = min(actual_dur, (last_win + 1) * 0.02)
            if end_s - start_s < 0.08:
                return 0.0, max(0.1, actual_dur)
            return start_s, end_s
    except (OSError, wave.Error, struct.error, ValueError):
        return 0.0, max(0.1, duration_s)


def _catalog_file(app: Path) -> Path:
    local = app / "rocko-packs.json"
    if local.is_file() and not local.is_symlink():
        return local
    return Path(__file__).resolve().parents[1] / "rocko-packs.json"


def _try_whisperx_align(
    app: Path,
    audio_path: Path | None,
    text: str,
    *,
    timeout_s: float = 60.0,
) -> list[dict] | None:
    """Invoke optional installed WhisperX pack adapter when present and verified."""
    if audio_path is None or not audio_path.is_file():
        return None
    try:
        st = rocko_packs_core.pack_status(app, PACK_ID, catalog_path=_catalog_file(app))
        if not st.get("installed"):
            return None
        pdir = rocko_packs_core.pack_storage_root(app, pack_id=PACK_ID)
        adapter = pdir / "align_words.py"
        if not adapter.is_file() or adapter.is_symlink():
            return None
        proc = subprocess.run(
            [sys.executable, str(adapter), "--audio", str(audio_path), "--text", text],
            capture_output=True,
            text=True,
            timeout=max(5.0, float(timeout_s)),
            check=False,
            shell=False,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout)
        words = data.get("words") if isinstance(data, dict) else data
        if not isinstance(words, list) or not words:
            return None
        cleaned: list[dict] = []
        for item in words:
            if not isinstance(item, dict):
                continue
            w = rocko_media.sanitize_text(item.get("word") or "", 64).strip()
            s = float(item.get("start_s", 0.0))
            e = float(item.get("end_s", s + 0.05))
            if w and math.isfinite(s) and math.isfinite(e) and e >= s >= 0.0:
                cleaned.append({"word": w, "start_s": round(s, 4), "end_s": round(max(e, s + 0.02), 4)})
        return cleaned or None
    except (rocko_packs_core.PackError, OSError, ValueError, TypeError, subprocess.SubprocessError):
        return None


def align_turn_words(
    text: str,
    duration_s: float,
    *,
    turn_start_s: float = 0.0,
    rate: rocko_otio.RationalRate = rocko_otio.RATE_25,
    speaker_id: str = "",
    speaker_name: str = "",
    turn_id: str = "",
    audio_path: Path | None = None,
    app_dir: Path | None = None,
    use_whisperx: bool = True,
) -> dict:
    """Align spoken words for a turn into exact rational Media Bus markers and subtitle cues."""
    clean_text = rocko_media.sanitize_text(text or "", 4000).strip()
    dur = max(0.1, float(duration_s))
    rr = rocko_otio.RationalRate.from_any(rate)
    rate_dict = rr.to_dict()

    # 1. Try optional WhisperX pack adapter first if installed.
    wx_words = (
        _try_whisperx_align(app_dir, audio_path, clean_text)
        if (use_whisperx and app_dir is not None and clean_text)
        else None
    )

    words_out: list[dict] = []
    if wx_words is not None:
        alignment_mode = "whisperx"
        for item in wx_words:
            abs_start = round(turn_start_s + min(dur, item["start_s"]), 4)
            abs_end = round(turn_start_s + min(dur, max(item["end_s"], item["start_s"] + 0.02)), 4)
            words_out.append({"word": item["word"], "start_s": abs_start, "end_s": abs_end})
    else:
        alignment_mode = "heuristic_syllable_vad"
        active_start, active_end = _wav_active_window(audio_path, dur)
        speech_span = max(0.08, active_end - active_start)
        raw_tokens = _WORD_RE.findall(clean_text)

        # Pair words with trailing punctuation pause weights
        weighted: list[tuple[str, float, float]] = []
        for tok in raw_tokens:
            if _PUNCT_ONLY_RE.fullmatch(tok):
                if weighted:
                    w, sw, pw = weighted[-1]
                    pause_w = 0.65 if tok in (".", "!", "?") else 0.35
                    weighted[-1] = (w, sw, pw + pause_w)
                continue
            weighted.append((tok, _estimate_syllables(tok), 0.0))

        if weighted:
            total_weight = sum(sw + pw for _, sw, pw in weighted)
            cursor = active_start
            for word, sw, pw in weighted:
                w_dur = speech_span * (sw / total_weight)
                p_dur = speech_span * (pw / total_weight)
                abs_start = round(turn_start_s + cursor, 4)
                abs_end = round(turn_start_s + min(dur, cursor + max(0.03, w_dur)), 4)
                words_out.append({"word": word, "start_s": abs_start, "end_s": abs_end})
                cursor += w_dur + p_dur

    # Convert to rocko-media-manifest v1 markers (rational frame ticks at scene rate)
    word_markers: list[dict] = []
    for item in words_out:
        tick = max(0, int(round(item["start_s"] * rr.as_float())))
        word_markers.append(
            {
                "t": {"value": tick, "rate": rate_dict},
                "kind": "word",
                "label": item["word"],
                "strength": 1.0,
                "speaker_id": speaker_id,
                "speaker": speaker_name,
                "turn_id": turn_id,
                "start_s": item["start_s"],
                "end_s": item["end_s"],
            }
        )

    turn_tick = max(0, int(round(turn_start_s * rr.as_float())))
    preview = clean_text[:60] + ("..." if len(clean_text) > 60 else "")
    turn_label = f"{speaker_name}: {preview}" if speaker_name and preview else (speaker_name or turn_id or "turn")
    turn_marker = {
        "t": {"value": turn_tick, "rate": rate_dict},
        "kind": "chapter",
        "label": rocko_media.sanitize_text(turn_label, 120),
        "strength": 1.0,
        "speaker_id": speaker_id,
        "speaker": speaker_name,
        "turn_id": turn_id,
        "start_s": round(turn_start_s, 4),
        "end_s": round(turn_start_s + dur, 4),
    }

    subtitle = {
        "turn_id": turn_id,
        "speaker_id": speaker_id,
        "speaker": speaker_name,
        "start_s": round(turn_start_s, 4),
        "end_s": round(turn_start_s + dur, 4),
        "text": clean_text,
    }
    wpm = round((len(words_out) / dur) * 60.0, 1) if words_out and dur > 0 else 0.0
    return {
        "alignment_mode": alignment_mode,
        "word_count": len(words_out),
        "caption_wpm": wpm,
        "words": words_out,
        "word_markers": word_markers,
        "turn_marker": turn_marker,
        "subtitle": subtitle,
    }


def format_srt(subtitles: list[dict]) -> str:
    """Format subtitle cue list as standard UTF-8 SubRip (.srt)."""
    def _ts(seconds: float) -> str:
        ms = max(0, int(round(seconds * 1000.0)))
        h = ms // 3_600_000
        m = (ms % 3_600_000) // 60_000
        s = (ms % 60_000) // 1000
        rem = ms % 1000
        return f"{h:02d}:{m:02d}:{s:02d},{rem:03d}"

    blocks: list[str] = []
    for idx, cue in enumerate(subtitles, start=1):
        txt = rocko_media.sanitize_text(cue.get("text") or "", 500).strip()
        if not txt:
            continue
        speaker = rocko_media.sanitize_text(cue.get("speaker") or "", 40).strip()
        line = f"{speaker}: {txt}" if speaker else txt
        blocks.append(f"{idx}\n{_ts(float(cue['start_s']))} --> {_ts(float(cue['end_s']))}\n{line}\n")
    return "\n".join(blocks)
