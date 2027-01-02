"""Multi-speaker scene/speaker orchestration, send_to_video Media Bus handoff, and neural critic hooks."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import uuid

import align
import compose
import rocko_critic
import rocko_media
import rocko_otio
import rocko_packs_core
import store
from store import Fail


def _catalog_file(app: Path) -> Path:
    local = app / "rocko-packs.json"
    if local.is_file() and not local.is_symlink():
        return local
    return Path(__file__).resolve().parents[1] / "rocko-packs.json"


# ---------------------------------------------------------------------------
# Speakers
# ---------------------------------------------------------------------------


def _clean_ref(raw: object, field: str) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise Fail("talk.invalid_argument", f"{field} must be a string")
    val = rocko_media.sanitize_text(raw, 240).strip()
    if not val:
        return ""
    if val.startswith("sha256:"):
        if not store.REF.fullmatch(val):
            raise Fail("talk.invalid_argument", f"{field} must be sha256:<64 hex>")
        return val
    if val.startswith("rmm:"):
        try:
            rocko_media.parse_bus_ref(val)
        except rocko_media.MediaBusError as exc:
            raise Fail("talk.invalid_argument", str(exc)) from exc
        return val
    if "\\" in val or val.startswith("/") or ":" in val or ".." in val.split("/"):
        raise Fail("talk.unsafe_path", f"{field} must be a safe forward-slash relative path")
    return val


def speaker_create_or_update(c, args: dict, *, update: bool = False) -> dict:
    sid = str(args.get("speaker_id") or "").strip() if update else ""
    if update and not sid:
        raise Fail("talk.invalid_argument", "speaker_id is required for update")
    existing = store.get_speaker(c, sid) if update else None

    raw_name = args.get("name", existing["name"] if existing else "")
    if not isinstance(raw_name, str) or not 1 <= len(raw_name.strip()) <= 80:
        raise Fail("talk.invalid_argument", "name must be 1..80 characters")
    name = rocko_media.sanitize_text(raw_name, 80).strip()

    portrait_ref = (
        _clean_ref(args["portrait_ref"], "portrait_ref")
        if "portrait_ref" in args
        else (existing["portrait_ref"] if existing else "")
    )
    portrait_bus_ref = (
        _clean_ref(args["portrait_bus_ref"], "portrait_bus_ref")
        if "portrait_bus_ref" in args
        else (existing["portrait_bus_ref"] if existing else "")
    )
    if portrait_bus_ref and not portrait_bus_ref.startswith("rmm:"):
        raise Fail("talk.invalid_argument", "portrait_bus_ref must start with rmm:")

    vp = dict(existing["voice_profile"]) if existing else {}
    if "voice_profile" in args:
        raw_vp = args["voice_profile"]
        if not isinstance(raw_vp, dict):
            raise Fail("talk.invalid_argument", "voice_profile must be an object")
        for k, v in raw_vp.items():
            if k in ("engine", "voice_id", "language", "style"):
                vp[k] = rocko_media.sanitize_text(v, 80)
            elif k == "sample_ref":
                vp[k] = _clean_ref(v, "voice_profile.sample_ref")
            elif k in ("speed", "pitch"):
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0.25 <= float(v) <= 4.0:
                    raise Fail("talk.invalid_argument", f"voice_profile.{k} must be 0.25..4.0")
                vp[k] = round(float(v), 3)

    if "consent_recorded" in args:
        if not isinstance(args["consent_recorded"], bool):
            raise Fail("talk.invalid_argument", "consent_recorded must be a boolean")
        consent_recorded = args["consent_recorded"]
    else:
        consent_recorded = existing["consent_recorded"] if existing else False

    consent_note = (
        rocko_media.sanitize_text(args["consent_note"], 240).strip()
        if "consent_note" in args
        else (existing["consent_note"] if existing else "")
    )
    bbox_shift = args.get("bbox_shift", existing["bbox_shift"] if existing else 0)
    if isinstance(bbox_shift, bool) or not isinstance(bbox_shift, int) or not -50 <= bbox_shift <= 50:
        raise Fail("talk.invalid_argument", "bbox_shift must be an integer -50..50")
    notes = (
        rocko_media.sanitize_text(args["notes"], 400).strip()
        if "notes" in args
        else (existing["notes"] if existing else "")
    )
    expected_rev = args.get("expected_revision")
    if expected_rev is not None:
        if isinstance(expected_rev, bool) or not isinstance(expected_rev, int) or expected_rev < 0:
            raise Fail("talk.invalid_argument", "expected_revision must be a non-negative integer")

    return store.save_speaker(
        c,
        {
            "speaker_id": sid,
            "name": name,
            "portrait_ref": portrait_ref,
            "portrait_bus_ref": portrait_bus_ref,
            "voice_profile": vp,
            "consent_recorded": consent_recorded,
            "consent_note": consent_note,
            "bbox_shift": bbox_shift,
            "notes": notes,
        },
        expected_revision=expected_rev,
    )


# ---------------------------------------------------------------------------
# Multi-Speaker Scenes & batch_plan -> Scene Conversion
# ---------------------------------------------------------------------------


def _normalize_turn(raw: dict, idx: int, *, default_speaker_id: str = "") -> dict:
    if not isinstance(raw, dict):
        raise Fail("talk.invalid_argument", f"turns[{idx}] must be an object")
    raw_tid = rocko_media.sanitize_text(raw.get("turn_id") or f"trn_{uuid.uuid4().hex[:8]}", 48).strip()
    try:
        tid = rocko_media.validate_safe_id(raw_tid, "turn_id", max_len=48)
    except rocko_media.MediaBusError as exc:
        raise Fail("talk.invalid_argument", str(exc)) from exc
    spk_id = rocko_media.sanitize_text(raw.get("speaker_id") or default_speaker_id, 64).strip()
    text = rocko_media.sanitize_text(raw.get("text") or "", 4000).strip()
    audio_ref = _clean_ref(raw.get("audio_ref", ""), "turn.audio_ref")
    portrait_ref = _clean_ref(raw.get("portrait_ref", ""), "turn.portrait_ref")
    driving_ref = _clean_ref(raw.get("driving_ref", ""), "turn.driving_ref")
    cutaway_ref = _clean_ref(raw.get("cutaway_ref", ""), "turn.cutaway_ref")
    co_speaker_id = rocko_media.sanitize_text(raw.get("co_speaker_id") or "", 64).strip()
    emotion = rocko_media.sanitize_text(raw.get("emotion") or "neutral", 32).strip().lower()
    framing = rocko_media.sanitize_text(raw.get("framing") or "medium_closeup", 32).strip().lower()
    layout_override = rocko_media.sanitize_text(raw.get("layout_override") or "", 32).strip().lower()
    if layout_override and layout_override not in compose.LAYOUTS:
        raise Fail("talk.invalid_argument", f"turn.layout_override must be one of: {', '.join(compose.LAYOUTS)}")
    engine = rocko_media.sanitize_text(raw.get("engine") or "", 32).strip().lower()
    if engine and engine not in compose.ENGINES:
        raise Fail("talk.invalid_argument", f"turn.engine must be one of: {', '.join(compose.ENGINES)}")
    dur = raw.get("duration_s", 0.0)
    if isinstance(dur, bool) or not isinstance(dur, (int, float)) or not 0.0 <= float(dur) <= 300.0:
        raise Fail("talk.invalid_argument", "turn.duration_s must be 0..300")
    bbox = raw.get("bbox_shift")
    if bbox is not None:
        if isinstance(bbox, bool) or not isinstance(bbox, int) or not -50 <= bbox <= 50:
            raise Fail("talk.invalid_argument", "turn.bbox_shift must be -50..50")
    return {
        "turn_id": tid,
        "speaker_id": spk_id,
        "speaker_name": rocko_media.sanitize_text(raw.get("speaker_name") or "", 80).strip(),
        "co_speaker_id": co_speaker_id,
        "text": text,
        "audio_ref": audio_ref,
        "portrait_ref": portrait_ref,
        "driving_ref": driving_ref,
        "cutaway_ref": cutaway_ref,
        "duration_s": round(float(dur), 3),
        "emotion": emotion,
        "framing": framing,
        "bbox_shift": bbox,
        "layout_override": layout_override,
        "engine": engine,
        "motion": raw.get("motion") if isinstance(raw.get("motion"), dict) else {},
    }


def _parse_rate(args: dict, existing: dict | None = None) -> tuple[int, int]:
    if "fps_num" in args or "fps_den" in args:
        num = args.get("fps_num", existing["fps_num"] if existing else 25)
        den = args.get("fps_den", existing["fps_den"] if existing else 1)
        if isinstance(num, bool) or isinstance(den, bool) or not isinstance(num, int) or not isinstance(den, int):
            raise Fail("talk.invalid_argument", "fps_num and fps_den must be integers")
        if not (1 <= num <= 120000 and 1 <= den <= 1001):
            raise Fail("talk.invalid_argument", "fps_num/fps_den out of supported range")
        rr = rocko_otio.RationalRate(num, den)
        return rr.num, rr.den
    if "fps" in args and args["fps"] is not None:
        fps = args["fps"]
        if isinstance(fps, bool) or not isinstance(fps, (int, float)) or not 1 <= float(fps) <= 60:
            raise Fail("talk.invalid_argument", "fps must be 1..60")
        rr = rocko_otio.RationalRate.from_any(fps)
        return rr.num, rr.den
    if existing:
        return int(existing["fps_num"]), int(existing["fps_den"])
    return 25, 1


def scene_create_or_update(c, args: dict, *, update: bool = False) -> dict:
    sid = str(args.get("scene_id") or "").strip() if update else ""
    if update and not sid:
        raise Fail("talk.invalid_argument", "scene_id is required for update")
    existing = store.get_scene(c, sid) if update else None

    raw_name = args.get("name", existing["name"] if existing else "")
    if not isinstance(raw_name, str) or not 1 <= len(raw_name.strip()) <= 120:
        raise Fail("talk.invalid_argument", "name must be 1..120 characters")
    name = rocko_media.sanitize_text(raw_name, 120).strip()

    layout = str(args.get("layout", existing["layout"] if existing else "single")).strip().lower()
    if layout not in compose.LAYOUTS:
        raise Fail("talk.invalid_argument", f"layout must be one of: {', '.join(compose.LAYOUTS)}")

    engine = str(args.get("engine", existing["engine"] if existing else "auto")).strip().lower()
    if engine not in compose.ENGINES:
        raise Fail("talk.invalid_argument", f"engine must be one of: {', '.join(compose.ENGINES)}")

    width = args.get("width", existing["width"] if existing else 1280)
    height = args.get("height", existing["height"] if existing else 720)
    if (
        isinstance(width, bool)
        or isinstance(height, bool)
        or not isinstance(width, int)
        or not isinstance(height, int)
        or not (320 <= width <= 3840 and 180 <= height <= 2160)
    ):
        raise Fail("talk.invalid_argument", "width must be 320..3840 and height 180..2160")
    width -= width % 2
    height -= height % 2

    fps_num, fps_den = _parse_rate(args, existing)

    speaker_ids = (
        [rocko_media.sanitize_text(x, 64).strip() for x in args["speaker_ids"] if str(x).strip()]
        if "speaker_ids" in args and isinstance(args["speaker_ids"], list)
        else list(existing["speaker_ids"] if existing else [])
    )

    if "turns" in args:
        if not isinstance(args["turns"], list) or len(args["turns"]) > 64:
            raise Fail("talk.invalid_argument", "turns must be a list of up to 64 turn objects")
        turns = [
            _normalize_turn(t, i, default_speaker_id=speaker_ids[0] if speaker_ids else "")
            for i, t in enumerate(args["turns"])
        ]
    else:
        turns = list(existing["turns"] if existing else [])

    for t in turns:
        if t["speaker_id"] and t["speaker_id"] not in speaker_ids:
            speaker_ids.append(t["speaker_id"])

    expected_rev = args.get("expected_revision")
    if expected_rev is not None:
        if isinstance(expected_rev, bool) or not isinstance(expected_rev, int) or expected_rev < 0:
            raise Fail("talk.invalid_argument", "expected_revision must be a non-negative integer")

    payload = {
        "scene_id": sid,
        "name": name,
        "layout": layout,
        "width": width,
        "height": height,
        "fps_num": fps_num,
        "fps_den": fps_den,
        "engine": engine,
        "speaker_ids": speaker_ids,
        "turns": turns,
        "source_plan_id": existing["source_plan_id"] if existing else str(args.get("source_plan_id") or ""),
        "last_render": existing["last_render"] if existing else {},
        "last_bus_ref": existing["last_bus_ref"] if existing else "",
        "last_quality": existing["last_quality"] if existing else {},
    }
    return store.save_scene(c, payload, expected_revision=expected_rev)


def scene_from_batch_plan(c, args: dict) -> dict:
    """Convert an existing batch_plan into an editable multi-speaker scene directly."""
    plan_id = str(args.get("plan_id") or "").strip()
    if not plan_id:
        raise Fail("talk.invalid_argument", "plan_id is required for from_batch_plan")
    plan = store.get_batch_plan(c, plan_id)
    shots = list(plan.get("shots") or [])
    if not shots:
        raise Fail("talk.invalid_argument", "batch plan contains no shots")

    layout = str(args.get("layout") or "split").strip().lower()
    if layout not in compose.LAYOUTS:
        raise Fail("talk.invalid_argument", f"layout must be one of: {', '.join(compose.LAYOUTS)}")
    engine = str(args.get("engine") or "auto").strip().lower()
    if engine not in compose.ENGINES:
        raise Fail("talk.invalid_argument", f"engine must be one of: {', '.join(compose.ENGINES)}")

    # Map each unique speaker label to an existing or newly created speaker record
    speaker_map: dict[str, dict] = {}
    speaker_ids: list[str] = []
    for shot in shots:
        label = rocko_media.sanitize_text(shot.get("speaker") or "Presenter", 80).strip() or "Presenter"
        key = label.lower()
        if key not in speaker_map:
            found = store.find_speaker_by_name(c, label)
            if found is None:
                found = store.save_speaker(
                    c,
                    {
                        "name": label,
                        "portrait_ref": "",
                        "portrait_bus_ref": "",
                        "voice_profile": {},
                        "consent_recorded": False,
                        "consent_note": "",
                        "bbox_shift": int(shot.get("bbox_shift") or 0),
                        "notes": f"Auto-created from batch plan {plan_id}",
                    },
                )
            speaker_map[key] = found
            speaker_ids.append(found["speaker_id"])

    if len(speaker_ids) < 2 and "layout" not in args:
        layout = "single"

    turns: list[dict] = []
    for idx, shot in enumerate(shots):
        label = rocko_media.sanitize_text(shot.get("speaker") or "Presenter", 80).strip() or "Presenter"
        spk = speaker_map[label.lower()]
        turns.append(
            _normalize_turn(
                {
                    "turn_id": f"trn_{idx + 1:02d}_{uuid.uuid4().hex[:6]}",
                    "speaker_id": spk["speaker_id"],
                    "speaker_name": spk["name"],
                    "text": shot.get("text", ""),
                    "duration_s": float(shot.get("estimated_duration_s") or 1.5),
                    "emotion": shot.get("emotion", "neutral"),
                    "framing": shot.get("framing", "medium_closeup"),
                    "bbox_shift": int(shot.get("bbox_shift") or 0),
                    "motion": {
                        "region": shot.get("motion_region", "all"),
                        "strength": float(shot.get("motion_strength", 0.9)),
                        "eye_retargeting": bool(shot.get("eye_retargeting", False)),
                        "lip_retargeting": bool(shot.get("lip_retargeting", False)),
                    },
                },
                idx,
            )
        )

    fps_val = int(plan.get("fps") or 25)
    scene_name = rocko_media.sanitize_text(args.get("name") or f"{plan.get('name', 'Scene')} (Multi-Speaker)", 120).strip()
    return store.save_scene(
        c,
        {
            "name": scene_name,
            "layout": layout,
            "width": int(args.get("width") or 1280),
            "height": int(args.get("height") or 720),
            "fps_num": fps_val,
            "fps_den": 1,
            "engine": engine,
            "speaker_ids": speaker_ids,
            "turns": turns,
            "source_plan_id": plan_id,
            "last_render": {},
            "last_bus_ref": "",
            "last_quality": {},
        },
    )


def scene_mutate_turn(c, args: dict, action: str) -> dict:
    sid = str(args.get("scene_id") or "").strip()
    if not sid:
        raise Fail("talk.invalid_argument", "scene_id is required")
    existing = store.get_scene(c, sid)
    expected_rev = args.get("expected_revision")
    if expected_rev is not None and expected_rev != existing["revision"]:
        raise Fail(
            "talk.revision_conflict",
            "scene changed since it was loaded",
            current_revision=existing["revision"],
        )

    turns = list(existing["turns"])
    speaker_ids = list(existing["speaker_ids"])

    if action == "add_turn":
        if len(turns) >= 64:
            raise Fail("talk.invalid_argument", "Scene supports at most 64 turns")
        raw_t = args.get("turn") if isinstance(args.get("turn"), dict) else args
        new_turn = _normalize_turn(raw_t, len(turns), default_speaker_id=speaker_ids[0] if speaker_ids else "")
        insert_at = args.get("index")
        if isinstance(insert_at, int) and not isinstance(insert_at, bool) and 0 <= insert_at <= len(turns):
            turns.insert(insert_at, new_turn)
        else:
            turns.append(new_turn)
        if new_turn["speaker_id"] and new_turn["speaker_id"] not in speaker_ids:
            speaker_ids.append(new_turn["speaker_id"])
    elif action == "update_turn":
        tid = str(args.get("turn_id") or (args.get("turn") or {}).get("turn_id") or "").strip()
        if not tid:
            raise Fail("talk.invalid_argument", "turn_id is required for update_turn")
        idx = next((i for i, t in enumerate(turns) if t["turn_id"] == tid), None)
        if idx is None:
            raise Fail("talk.not_found", f"turn not found: {tid}")
        patch_data = dict(args.get("turn") or {})
        for k in (
            "speaker_id", "speaker_name", "co_speaker_id", "text", "audio_ref",
            "portrait_ref", "driving_ref", "cutaway_ref", "duration_s",
            "emotion", "framing", "bbox_shift", "layout_override", "engine", "motion",
        ):
            if k in args and k not in patch_data:
                patch_data[k] = args[k]
        merged = {**turns[idx], **patch_data, "turn_id": tid}
        turns[idx] = _normalize_turn(merged, idx)
        if turns[idx]["speaker_id"] and turns[idx]["speaker_id"] not in speaker_ids:
            speaker_ids.append(turns[idx]["speaker_id"])
    elif action == "delete_turn":
        tid = str(args.get("turn_id") or "").strip()
        if not tid:
            raise Fail("talk.invalid_argument", "turn_id is required for delete_turn")
        new_turns = [t for t in turns if t["turn_id"] != tid]
        if len(new_turns) == len(turns):
            raise Fail("talk.not_found", f"turn not found: {tid}")
        turns = new_turns
    elif action == "reorder_turns":
        order = args.get("order")
        if not isinstance(order, list) or len(order) != len(turns):
            raise Fail("talk.invalid_argument", "order must contain every turn_id exactly once")
        by_id = {t["turn_id"]: t for t in turns}
        if set(order) != set(by_id):
            raise Fail("talk.invalid_argument", "order turn_ids do not match scene turns")
        turns = [by_id[tid] for tid in order]
    else:
        raise Fail("talk.invalid_argument", f"Unsupported turn mutation action: {action}")

    updated = {**existing, "speaker_ids": speaker_ids, "turns": turns}
    return store.save_scene(c, updated, expected_revision=expected_rev)


# ---------------------------------------------------------------------------
# send_to_video: ONE rocko-media-manifest v1 bundle with clips, voices, markers & OTIO
# ---------------------------------------------------------------------------


def send_scene_to_video(
    c,
    app: Path,
    bus_root: Path,
    scene: dict,
    *,
    app_version: str = "1.0.0",
    include_turns: bool = True,
    include_voices: bool = True,
    include_matte: bool = False,
    parent_bus_refs: list[str] | None = None,
    workspace_root: Path | None = None,
) -> dict:
    """Publish one rocko-media-manifest v1 bundle containing master, turns, voices, markers & OTIO."""
    last_render = scene.get("last_render") or {}
    master_rel = str(last_render.get("relative_path") or "").strip()
    if not master_rel:
        raise Fail("talk.not_ready", "Render the scene with scene_render before calling send_to_video")
    master_path = app / master_rel
    if not master_path.is_file() or master_path.is_symlink():
        raise Fail("talk.not_found", f"Rendered scene video missing on disk: {master_rel}")

    fps_num = int(last_render.get("fps_num") or scene.get("fps_num") or 25)
    fps_den = int(last_render.get("fps_den") or scene.get("fps_den") or 1)
    rr = rocko_otio.RationalRate(fps_num, fps_den)
    width = int(last_render.get("width") or scene.get("width") or 1280)
    height = int(last_render.get("height") or scene.get("height") or 720)
    master_dur = float(last_render.get("duration_s") or 0.0)
    master_frames = max(1, int(round(master_dur * rr.as_float())))

    items: list[dict] = [
        {
            "id": "scene_master",
            "role": "clip",
            "source_path": str(master_path),
            "ext": "mp4",
            "media_type": "video/mp4",
            "duration": {"value": master_frames, "rate": rr.to_dict()},
            "video": {"width": width, "height": height, "alpha": "none", "color": "bt709"},
            "audio": {"sample_rate": 48000, "channels": 2},
        }
    ]

    v_clips: list[dict] = []
    a_clips: list[dict] = []
    render_turns = list(last_render.get("turns") or [])

    for idx, tr in enumerate(render_turns):
        t_dur = max(0.1, float(tr.get("duration_s") or 1.0))
        t_frames = max(1, int(round(t_dur * rr.as_float())))
        t_rel = str(tr.get("relative_path") or "")
        t_path = app / t_rel if t_rel else None
        tid = str(tr.get("turn_id") or f"turn_{idx + 1}")
        spk_name = str(tr.get("speaker_name") or tr.get("speaker_id") or f"Speaker {idx + 1}")
        src_range = rocko_otio.TimeRange(rocko_otio.RationalTime(0, rr), rocko_otio.RationalTime(t_frames, rr))

        # Turn clip item + OTIO Video clip
        if include_turns and t_path is not None and t_path.is_file() and not t_path.is_symlink():
            t_sha = store.sha256_file(t_path)
            items.append(
                {
                    "id": f"turn_{idx + 1}_{tid}",
                    "role": "clip",
                    "source_path": str(t_path),
                    "ext": "mp4",
                    "media_type": "video/mp4",
                    "duration": {"value": t_frames, "rate": rr.to_dict()},
                    "video": {"width": int(tr.get("width") or width), "height": int(tr.get("height") or height), "alpha": "none", "color": "bt709"},
                    "audio": {"sample_rate": 48000, "channels": 2},
                    "speaker_id": tr.get("speaker_id", ""),
                    "speaker_name": spk_name,
                    "turn_id": tid,
                    "layout": tr.get("layout", scene["layout"]),
                }
            )
            rel_blob_url = f"blobs/{t_sha[:2]}/{t_sha}.mp4"
            v_ref = rocko_otio.make_external_reference(
                rel_blob_url,
                available_range=src_range,
                name=f"{spk_name} ({tid})",
                metadata={"rocko": {"blob": t_sha, "role": "clip", "speaker_id": tr.get("speaker_id", ""), "turn_id": tid}},
            )
        else:
            v_ref = rocko_otio.make_missing_reference(name=f"{spk_name} ({tid})", available_range=src_range)

        turn_word_markers = [
            rocko_otio.make_marker(
                str(m.get("label") or ""),
                rocko_otio.TimeRange(
                    rocko_otio.RationalTime(
                        max(0, int(round((float(m.get("start_s", 0.0)) - float(tr.get("start_s", 0.0))) * rr.as_float()))),
                        rr,
                    ),
                    rocko_otio.RationalTime(1, rr),
                ),
                color="CYAN",
                kind="word",
                strength=float(m.get("strength", 1.0)),
            )
            for m in (last_render.get("word_markers") or [])
            if m.get("turn_id") == tid
        ]
        v_clips.append(
            rocko_otio.make_clip(
                f"{spk_name} - Turn {idx + 1}",
                src_range,
                v_ref,
                markers=turn_word_markers[:128],
                metadata={
                    "rocko": {
                        "speaker_id": tr.get("speaker_id", ""),
                        "speaker_name": spk_name,
                        "turn_id": tid,
                        "layout": tr.get("layout", scene["layout"]),
                        "engine": tr.get("engine", scene["engine"]),
                    }
                },
            )
        )

        # Turn voice item + OTIO Audio clip (resolve in-app OR non-app workspace/bus audio_ref!)
        a_rel = str(tr.get("audio_relative_path") or "")
        a_path = app / a_rel if a_rel else None
        if (a_path is None or not a_path.is_file()) and tr.get("audio_ref"):
            try:
                resolved_a, _, _, _, _ = compose.resolve_media_ref(
                    app, str(tr["audio_ref"]), bus_root=bus_root, workspace_root=workspace_root, kind="audio", conn=c
                )
                a_path = resolved_a
            except (Fail, rocko_media.MediaBusError):
                a_path = None
        if include_voices and a_path is not None and a_path.is_file() and not a_path.is_symlink():
            a_ext = rocko_media.validate_safe_ext(a_path.suffix.lstrip(".") or "wav")
            a_sha = store.sha256_file(a_path)
            media_type = "audio/wav" if a_ext == "wav" else f"audio/{a_ext}"
            items.append(
                {
                    "id": f"voice_{idx + 1}_{tid}",
                    "role": "voice",
                    "source_path": str(a_path),
                    "ext": a_ext,
                    "media_type": media_type,
                    "duration": {"value": t_frames, "rate": rr.to_dict()},
                    "audio": {"sample_rate": 48000, "channels": 2},
                    "speaker_id": tr.get("speaker_id", ""),
                    "speaker_name": spk_name,
                    "turn_id": tid,
                }
            )
            a_ref = rocko_otio.make_external_reference(
                f"blobs/{a_sha[:2]}/{a_sha}.{a_ext}",
                available_range=src_range,
                name=f"Voice: {spk_name} ({tid})",
                metadata={"rocko": {"blob": a_sha, "role": "voice", "speaker_id": tr.get("speaker_id", ""), "turn_id": tid}},
            )
            a_clips.append(
                rocko_otio.make_clip(
                    f"Voice - {spk_name} #{idx + 1}",
                    src_range,
                    a_ref,
                    metadata={"rocko": {"speaker_id": tr.get("speaker_id", ""), "turn_id": tid}},
                )
            )

        # Optional matte file if attached on turn
        matte_rel = str(tr.get("matte_relative_path") or "")
        matte_path = app / matte_rel if (include_matte and matte_rel) else None
        if matte_path is not None and matte_path.is_file() and not matte_path.is_symlink():
            m_ext = rocko_media.validate_safe_ext(matte_path.suffix.lstrip(".") or "mp4")
            items.append(
                {
                    "id": f"matte_{idx + 1}_{tid}",
                    "role": "matte",
                    "source_path": str(matte_path),
                    "ext": m_ext,
                    "media_type": "video/mp4" if m_ext == "mp4" else f"video/{m_ext}",
                    "duration": {"value": t_frames, "rate": rr.to_dict()},
                    "speaker_id": tr.get("speaker_id", ""),
                    "turn_id": tid,
                }
            )

    # Combine speaker-turn chapter markers and word-level markers
    markers: list[dict] = []
    markers.extend(last_render.get("turn_markers") or [])
    markers.extend(last_render.get("word_markers") or [])

    # Build valid OTIO Timeline.1 document
    track_v = rocko_otio.make_track("V1 Talking", kind="Video", children=v_clips)
    tracks = [track_v]
    if a_clips:
        tracks.append(rocko_otio.make_track("A1 Voices", kind="Audio", children=a_clips))

    tl_doc = rocko_otio.make_timeline(
        scene["name"],
        rate=rr,
        tracks=tracks,
        metadata={
            "rocko": {
                "scene_id": scene["scene_id"],
                "layout": last_render.get("layout", scene["layout"]),
                "subtitles": last_render.get("subtitles") or [],
                "srt": align.format_srt(last_render.get("subtitles") or []),
            }
        },
    )
    otio_json = rocko_otio.dumps_otio(tl_doc, indent=None)

    # Collect ALL parents for strict license inheritance (including imported inbox asset parents & driving_ref!)
    parents: list[str] = list(parent_bus_refs or [])
    inherited_uses: list[str] = [str(last_render.get("output_use") or "commercial")]
    inherited_sources: list[str] = list(last_render.get("license_sources") or [])
    for p_ref in last_render.get("parent_bus_refs") or []:
        if isinstance(p_ref, str) and p_ref.startswith("rmm:") and p_ref not in parents:
            parents.append(p_ref)

    def _collect_ref_provenance(ref_val: str) -> None:
        if not ref_val:
            return
        if ref_val.startswith("rmm:"):
            if ref_val not in parents:
                parents.append(ref_val)
        elif ref_val.startswith("sha256:") and len(ref_val) == 71:
            lic_rec = store.get_asset_license(c, ref_val[7:])
            if lic_rec is not None:
                inherited_uses.append(lic_rec["output_use"])
                for s_item in lic_rec["license_sources"]:
                    if s_item not in inherited_sources:
                        inherited_sources.append(s_item)
                for p_item in lic_rec["parent_bus_refs"]:
                    if p_item not in parents:
                        parents.append(p_item)

    referenced_spks: set[str] = set(scene.get("speaker_ids") or [])
    for turn in scene.get("turns") or []:
        if turn.get("speaker_id"):
            referenced_spks.add(str(turn["speaker_id"]))
        for key in ("audio_ref", "portrait_ref", "cutaway_ref", "driving_ref"):
            _collect_ref_provenance(str(turn.get(key) or ""))
    for spk in store.get_speakers_by_ids(c, referenced_spks).values():
        for key in ("portrait_ref", "portrait_bus_ref"):
            _collect_ref_provenance(str(spk.get(key) or ""))
        vp_sample = str((spk.get("voice_profile") or {}).get("sample_ref") or "")
        _collect_ref_provenance(vp_sample)

    effective_use = rocko_media.strictest_output_use(inherited_uses)

    quality_payload = None
    last_q = scene.get("last_quality") or {}
    if last_q.get("verdict"):
        quality_payload = {
            "verdict": last_q["verdict"],
            "coverage": float(last_q.get("coverage") or 0.0),
            "report_data": last_q,
        }

    pub = rocko_media.publish(
        bus_root,
        app_id="rocko-talking-studio",
        app_version=app_version,
        project_id=scene["scene_id"],
        revision=int(scene["revision"]),
        kind="talking_scene",
        title=scene["name"],
        items=items,
        markers=markers,
        rate=rr.to_dict(),
        timeline={"format": "otio", "ext": "otio", "data": otio_json},
        provenance={
            "pack_id": str(last_render.get("engine") or scene["engine"]),
            "model": str(last_render.get("encoder") or "compositor"),
            "parents": parents,
        },
        output_use=effective_use,
        license_sources=inherited_sources,
        quality=quality_payload,
        extra={
            "talking": {
                "scene_id": scene["scene_id"],
                "layout": last_render.get("layout", scene["layout"]),
                "speaker_ids": scene.get("speaker_ids") or [],
                "turn_count": len(render_turns),
            }
        },
    )

    # Atomically patch ONLY last_bus_ref so concurrent edits are never clobbered!
    store.patch_scene_metadata(c, scene["scene_id"], "last_bus_ref", pub["bus_ref"], bump_host=True)

    return {
        "ok": True,
        "scene_id": scene["scene_id"],
        "bus_ref": pub["bus_ref"],
        "manifest_hash": pub["manifest_hash"],
        "item_count": pub["item_count"],
        "clip_count": sum(1 for i in items if i["role"] == "clip"),
        "voice_count": sum(1 for i in items if i["role"] == "voice"),
        "matte_count": sum(1 for i in items if i["role"] == "matte"),
        "marker_count": pub["marker_count"],
        "has_otio": True,
        "output_use": pub["output_use"],
        "deduplicated_blobs": pub["deduplicated_blobs"],
        "manifest_bytes": pub["manifest_bytes"],
    }


# ---------------------------------------------------------------------------
# Neural Critic Hooks (SyncNet & ArcFace) for quality_score
# ---------------------------------------------------------------------------


def _hook_env(app: Path, *, gpu_device: object = None, gpu_uuid: object = None) -> dict[str, str]:
    import os as _os
    import runner as _runner

    cache = _runner.local_path(app, "data", "runtime", "cache")
    for sub in ("tmp", "hf", "torch", "xdg", "cuda"):
        _runner.local_path(cache, sub).mkdir(parents=True, exist_ok=True)
    cstr = str(cache)
    env = {
        k: _os.environ[k]
        for k in ("PATH", "SYSTEMROOT", "CUDA_VISIBLE_DEVICES", "ROCKO_APP_GPU_UUID", "ROCKO_APP_GPU_DEVICE")
        if k in _os.environ
    }
    env.update(
        HOME=cstr,
        USERPROFILE=cstr,
        TMPDIR=cstr + "/tmp",
        TEMP=cstr + "/tmp",
        TMP=cstr + "/tmp",
        HF_HOME=cstr + "/hf",
        TORCH_HOME=cstr + "/torch",
        XDG_CACHE_HOME=cstr + "/xdg",
        CUDA_CACHE_PATH=cstr + "/cuda",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        PYTHONNOUSERSITE="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    resolved_cuda = _runner.resolve_cuda_visible_devices(gpu_device, gpu_uuid, base_env=_os.environ)
    if resolved_cuda is not None:
        env["CUDA_VISIBLE_DEVICES"] = resolved_cuda
        if resolved_cuda.upper().startswith(("GPU-", "MIG-")):
            env["ROCKO_APP_GPU_UUID"] = resolved_cuda
            env["ROCKO_APP_GPU_DEVICE"] = "cuda:0"
    return env


def _pack_hook_script(app: Path, pack_id: str, script_name: str) -> Path | None:
    try:
        st = rocko_packs_core.pack_status(app, pack_id, catalog_path=_catalog_file(app))
        if not st.get("installed"):
            return None
        pdir = rocko_packs_core.pack_storage_root(app, pack_id=pack_id)
        script = pdir / script_name
        if script.is_file() and not script.is_symlink() and script.resolve().is_relative_to(pdir.resolve()):
            return script
    except (rocko_packs_core.PackError, OSError, ValueError):
        pass
    return None


def _run_pack_hook(
    app: Path,
    pack_id: str,
    script_name: str,
    payload: dict,
    *,
    gpu_device: object = None,
    gpu_uuid: object = None,
    timeout_s: float = 90.0,
) -> dict | None:
    script = _pack_hook_script(app, pack_id, script_name)
    if script is None:
        return None
    try:
        proc = subprocess.run(
            [sys.executable, str(script)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=_hook_env(app, gpu_device=gpu_device, gpu_uuid=gpu_uuid),
            timeout=timeout_s,
            check=False,
            shell=False,
        )
        if proc.returncode != 0:
            return {"ok": False, "error": f"{pack_id} exited with code {proc.returncode}"}
        out = json.loads(proc.stdout)
        return out if isinstance(out, dict) else {"ok": False, "error": f"{pack_id} returned invalid JSON"}
    except (Fail, OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)[:200]}


def build_talking_neural_plugins(
    app: Path,
    *,
    reference_portrait: Path | None = None,
    gpu_device: object = None,
    gpu_uuid: object = None,
) -> dict:
    """Wire optional SyncNet (critic-sync) and ArcFace (critic-identity) plugins ONLY when runnable."""
    plugins: dict = {}
    if _pack_hook_script(app, "critic-sync", "score_sync.py") is not None:
        plugins["sync"] = lambda ctx: _run_pack_hook(
            app,
            "critic-sync",
            "score_sync.py",
            {"target": ctx["target"]},
            gpu_device=gpu_device,
            gpu_uuid=gpu_uuid,
        )
    if _pack_hook_script(app, "critic-identity", "score_identity.py") is not None:
        plugins["identity"] = lambda ctx: _run_pack_hook(
            app,
            "critic-identity",
            "score_identity.py",
            {
                "target": ctx["target"],
                "reference_portrait": str(reference_portrait) if reference_portrait is not None else "",
            },
            gpu_device=gpu_device,
            gpu_uuid=gpu_uuid,
        )
    return plugins


def score_talking_media(
    c,
    app: Path,
    args: dict,
    *,
    bus_root: Path | None = None,
    workspace_root: Path | None = None,
    read_only: bool = False,
    gpu_device: object = None,
    gpu_uuid: object = None,
) -> dict:
    """Run real 7-axis rocko_critic quality scoring (+ SyncNet/ArcFace hooks when installed)."""
    target_arg = str(args.get("target") or "").strip()
    scene_id = str(args.get("scene_id") or "").strip()
    turn_id = str(args.get("turn_id") or "").strip()
    render_id = str(args.get("render_id") or "").strip()
    profile = str(args.get("profile") or "web").strip().lower()
    if profile not in ("web", "broadcast", "draft"):
        raise Fail("talk.invalid_argument", "profile must be web, broadcast, or draft")

    axes = args.get("axes")
    if axes is not None:
        if not isinstance(axes, list) or any(a not in rocko_critic.ALL_AXES for a in axes):
            raise Fail("talk.invalid_argument", "axes must be a list of valid quality axis names")

    target_path: Path | None = None
    target_label = target_arg
    scene_obj: dict | None = None
    expected_dur = args.get("expected_duration_s")
    caption_wpm = args.get("caption_wpm")

    if scene_id:
        scene_obj = store.get_scene(c, scene_id)
        lr = scene_obj.get("last_render") or {}
        if turn_id:
            tr = next((t for t in (lr.get("turns") or []) if t.get("turn_id") == turn_id), None)
            if tr is None or not tr.get("relative_path"):
                raise Fail("talk.not_found", f"Rendered clip for turn '{turn_id}' not found in scene '{scene_id}'")
            target_path = app / tr["relative_path"]
            target_label = f"scene:{scene_id}/turn:{turn_id}"
            if expected_dur is None:
                expected_dur = tr.get("duration_s")
        else:
            rel = str(lr.get("relative_path") or "")
            if not rel:
                raise Fail("talk.not_ready", f"Scene '{scene_id}' has not been rendered yet")
            target_path = app / rel
            target_label = f"scene:{scene_id}"
            if expected_dur is None:
                expected_dur = lr.get("duration_s")
    elif render_id:
        rend = store.get_render(c, render_id)
        rel = str(rend.get("relative_path") or "")
        if not rel:
            raise Fail("talk.not_ready", f"Render '{render_id}' has no output file")
        target_path = app / rel
        target_label = f"render:{render_id}"
    elif target_arg:
        # Support scene_id / render_id passed directly as target too
        if target_arg.startswith("scn_"):
            try:
                scene_obj = store.get_scene(c, target_arg)
                rel = str((scene_obj.get("last_render") or {}).get("relative_path") or "")
                if rel:
                    target_path = app / rel
                    scene_id = target_arg
                    target_label = f"scene:{target_arg}"
            except Fail:
                pass
        if target_path is None:
            target_path, _, _, _, _ = compose.resolve_media_ref(
                app, target_arg, bus_root=bus_root, workspace_root=workspace_root, kind="target", conn=c
            )
    else:
        raise Fail("talk.invalid_argument", "Provide target, scene_id, or render_id")

    if target_path is None or not target_path.is_file():
        raise Fail("talk.not_found", f"Target media file not found: {target_label}")

    ref_portrait_path: Path | None = None
    ref_portrait_ref = str(args.get("reference_portrait_ref") or "").strip()
    if ref_portrait_ref:
        ref_portrait_path, _, _, _, _ = compose.resolve_media_ref(
            app, ref_portrait_ref, bus_root=bus_root, workspace_root=workspace_root, kind="portrait", conn=c
        )

    plugins = build_talking_neural_plugins(
        app, reference_portrait=ref_portrait_path, gpu_device=gpu_device, gpu_uuid=gpu_uuid
    )
    exempt = {}
    if isinstance(expected_dur, (int, float)) and not isinstance(expected_dur, bool) and expected_dur > 0:
        exempt["expected_duration_s"] = float(expected_dur)

    report = rocko_critic.quality_score(
        target_path,
        profile=profile,
        axes=axes,
        planned_exemptions=exempt or None,
        caption_wpm=float(caption_wpm) if isinstance(caption_wpm, (int, float)) and not isinstance(caption_wpm, bool) else None,
        neural_plugins=plugins or None,
    )

    # Compact per-axis view so response stays well under 35 KiB even on long videos
    compact_axes = []
    for ax in report.get("axes") or []:
        compact_m = {}
        raw_m = ax.get("metrics") or {}
        for k in (
            "duration_s", "decoded_frames", "black_intervals", "freeze_intervals",
            "blur_mean", "block_mean", "ssim", "psnr",
            "yavg_mean", "brng_frame_ratio", "clipped_frame_ratio",
            "lag1_ssim", "lag2_ssim", "sign_flip_ratio",
            "integrated_lufs", "true_peak_db", "stream_offset_s", "neural_sync",
            "scene_cut_count", "luma_flashes_per_sec", "semantic", "identity",
        ):
            if k in raw_m:
                compact_m[k] = raw_m[k]
        compact_axes.append(
            {
                "axis": ax["axis"],
                "status": ax["status"],
                "score": ax["score"],
                "reason": ax.get("reason", ""),
                "metrics": compact_m,
            }
        )

    report_id = ""
    if not read_only and c is not None:
        report_id = store.save_quality_report(
            c,
            target=target_label,
            report={"verdict": report["verdict"], "score": report["score"], "coverage": report["coverage"], "axes": compact_axes, "defects": report["defects"][:50]},
            scene_id=scene_id,
            turn_id=turn_id,
            bump_host=scene_obj is None,
        )
        if scene_obj is not None:
            # Atomically patch ONLY last_quality so concurrent scene edits are never clobbered!
            store.patch_scene_metadata(
                c,
                scene_obj["scene_id"],
                "last_quality",
                {
                    "report_id": report_id,
                    "verdict": report["verdict"],
                    "score": report["score"],
                    "coverage": report["coverage"],
                    "defect_count": len(report["defects"]),
                    "turn_id": turn_id,
                },
                bump_host=True,
            )

    probe = (report.get("metrics") or {}).get("probe") or {}
    ax_by_name = {a["axis"]: a for a in compact_axes}
    sync_m = (ax_by_name.get("audio_sync") or {}).get("metrics") or {}
    id_ax = ax_by_name.get("faithfulness_identity") or {}
    has_syncnet = isinstance(sync_m.get("neural_sync"), dict) and sync_m["neural_sync"].get("ok") is not False and not sync_m["neural_sync"].get("error")
    has_arcface = id_ax.get("status") == "measured" and isinstance((id_ax.get("metrics") or {}).get("identity"), dict)

    return {
        "ok": True,
        "report_ref": report_id,
        "target": target_label,
        "scene_id": scene_id,
        "turn_id": turn_id,
        "profile": profile,
        "verdict": report["verdict"],
        "score": report["score"],
        "coverage": report["coverage"],
        "has_syncnet": has_syncnet,
        "has_arcface": has_arcface,
        "axes": compact_axes,
        "defects": report["defects"][:50],
        "summary": {
            "duration_s": probe.get("duration_s", 0.0),
            "width": probe.get("width", 0),
            "height": probe.get("height", 0),
            "has_audio": bool(probe.get("has_audio")),
            "stream_offset_s": probe.get("stream_offset_s", 0.0),
            "defect_count": len(report["defects"]),
            "measured_axes": (report.get("metrics") or {}).get("measured_axes") or [],
            "unavailable_axes": (report.get("metrics") or {}).get("unavailable_axes") or [],
        },
    }
