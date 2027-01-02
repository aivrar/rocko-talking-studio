"""Rocko Talking Studio v1.0.0 backend: multi-speaker talking scenes, lip-sync, critic & Media Bus. Never prints."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import compose  # noqa: E402
import engines  # noqa: E402
import portrait  # noqa: E402
import rocko_critic  # noqa: E402
import rocko_ffmpeg  # noqa: E402
import rocko_media  # noqa: E402
import rocko_otio  # noqa: E402
import rocko_packs_core  # noqa: E402
import runner  # noqa: E402
import scenes  # noqa: E402
import store  # noqa: E402
from store import Fail  # noqa: E402
import studio_tools  # noqa: E402
import tts_bridge  # noqa: E402

APP_VERSION = "1.0.0"
APP_ROOT = Path(__file__).resolve().parents[1]
MAX_RESPONSE_BYTES = 35000
SAFE_LIST_BYTES = 33000


def _json_bytes(obj) -> int:
    """Measure maximum serialized byte length across ASCII and UTF-8 JSON (compact & default)."""
    compact_max = rocko_media.utf8_and_ascii_json_bytes(obj)
    default_ascii = len(json.dumps(obj, ensure_ascii=True, allow_nan=False).encode("utf-8"))
    default_utf8 = len(json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    return max(compact_max, default_ascii, default_utf8)


_C1_CTRL_RE = re.compile(r"[\x80-\x9f]")


def _sanitize_value(val, *, key: str = ""):
    if isinstance(val, str):
        keep_nl = key in ("script", "srt", "notes", "consent_note")
        cleaned = rocko_media.sanitize_text(val, max_len=len(val), keep_newlines=keep_nl)
        return _C1_CTRL_RE.sub("", cleaned)
    if isinstance(val, list):
        return [_sanitize_value(x, key=key) for x in val]
    if isinstance(val, dict):
        return {str(k): _sanitize_value(v, key=str(k)) for k, v in val.items()}
    return val


def _db_path(ctx: dict) -> str:
    if ctx.get("db_path"):
        return str(ctx["db_path"])
    if ctx.get("data_dir"):
        return str(Path(ctx["data_dir"]) / "app.sqlite3")
    env_db = os.environ.get("ROCKO_APP_DB_PATH", "").strip()
    if env_db:
        return env_db
    raise Fail("talk.unsafe_path", "Missing database path")


def is_read_only(ctx: dict) -> bool:
    return bool(ctx.get("read_only")) or os.environ.get("ROCKO_APP_READ_ONLY", "0") == "1"


def app_dir(ctx: dict) -> Path:
    return runner.assert_safe_workspace(_db_path(ctx))


def need_write(ctx: dict) -> None:
    if is_read_only(ctx):
        raise Fail("talk.read_only", "app is in read-only mode")
    runner.assert_safe_workspace(_db_path(ctx))


def _resolve_workspace_root(app: Path, ctx: dict) -> Path | None:
    raw_ws = ctx.get("workspace_dir") or ctx.get("workspace_root") or ctx.get("workspace")
    if not isinstance(raw_ws, str) or not raw_ws.strip():
        return None
    ws, _ = studio_tools.resolve_safe_workspace_root(app, ctx)
    return ws


def _resolve_bus_root(app: Path, ctx: dict) -> Path:
    allowed = ctx.get("allowed_roots")
    if isinstance(allowed, (list, tuple)):
        for entry in allowed:
            try:
                cand = rocko_media.validate_safe_path(entry, must_exist=False, check_hardlink=False, label="allowed_root")
                if cand.name.casefold() == "workspaces":
                    return rocko_media.bus_root_for_workspace(cand)
            except (rocko_media.MediaBusError, OSError, ValueError):
                continue
    raw_ws = ctx.get("workspace_dir") or ctx.get("workspace_root") or ctx.get("workspace")
    if isinstance(raw_ws, str) and raw_ws.strip():
        ws = rocko_media.validate_safe_path(raw_ws.strip(), must_exist=False, check_hardlink=False, label="workspace")
        return rocko_media.bus_root_for_workspace(ws)
    return rocko_media.bus_root_for_workspace(app / "data")


def _catalog_path(app: Path) -> Path:
    local_cat = app / "rocko-packs.json"
    if local_cat.is_file() and not local_cat.is_symlink():
        return local_cat
    return APP_ROOT / "rocko-packs.json"


def _sid(a: dict) -> str:
    s = a.get("session_id")
    if not isinstance(s, str) or not 0 < len(s) <= 64:
        raise Fail("talk.invalid_argument", "session_id must be a non-empty string")
    return s


def _int(a: dict, k: str, lo: int, hi: int) -> int:
    v = a.get(k)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise Fail("talk.invalid_argument", "%s must be an integer %d..%d" % (k, lo, hi))
    return v


def _ro(ctx: dict):
    return closing(store.connect(_db_path(ctx), read_only=True))


def input_issues(app: Path, s: dict) -> list[dict]:
    out = []
    for key, label in (("avatar_ref", "Avatar"), ("audio_ref", "Audio")):
        if not s[key]:
            out.append({"level": "error", "message": label + " is not set"})
            continue
        _, bad = store.inbox(app, s[key])
        if bad:
            out.append({"level": "error", "message": "%s: %s" % (label, bad)})
    if not s["script"].strip():
        out.append({"level": "warning", "message": "Script is empty; the audio file is used as is"})
    return out


def _list_page(a: dict, ctx: dict, key: str, load) -> dict:
    offset = a.get("offset", 0)
    if type(offset) is not int or not 0 <= offset <= 200:
        raise Fail("talk.invalid_argument", "offset must be an integer 0..200")
    with _ro(ctx) as c:
        rows = load(c, offset)
    items = []
    result: dict = {"ok": True, key: items}
    for row in rows:
        items.append(row)
        if _json_bytes(result) > SAFE_LIST_BYTES:
            items.pop()
            result["next_offset"] = offset + len(items)
            break
    return result


# ---------------------------------------------------------------------------
# Existing 13 Tools (100% Backwards-Compatible + Wave 1 Fixes)
# ---------------------------------------------------------------------------


def session_list(a, ctx):
    return _list_page(a, ctx, "sessions", store.list_sessions)


def session_get(a, ctx):
    with _ro(ctx) as c:
        return {"ok": True, "session": store.get(c, _sid(a))}


def session_save(a, ctx):
    need_write(ctx)
    name = a.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
        raise Fail("talk.invalid_argument", "name must be 1..120 characters")
    for k in ("avatar_ref", "audio_ref"):
        if not isinstance(a.get(k), str) or not store.REF.fullmatch(a[k]):
            raise Fail("talk.invalid_argument", k + " must be '' or sha256:<64 hex>")
    if not isinstance(a.get("script"), str) or len(a["script"]) > 5000:
        raise Fail("talk.invalid_argument", "script must be text up to 5000 characters")
    _int(a, "bbox_shift", -50, 50)
    _int(a, "fps", 1, 60)
    if a.get("session_id") is not None:
        _sid(a)
    if a.get("expected_revision") is not None:
        _int(a, "expected_revision", 0, 2**31)
    cleaned = {
        **a,
        "name": rocko_media.sanitize_text(name, 120).strip(),
        "script": rocko_media.sanitize_text(a["script"], 5000, keep_newlines=True),
    }
    with closing(store.connect(_db_path(ctx))) as c:
        sid, rev = store.save(c, cleaned)
    return {"ok": True, "session_id": sid, "revision": rev}


def _issue(message: str) -> dict:
    return {"level": "error", "message": message}


def _portrait_inputs(app, session, engine, driving_ref, live):
    avatar, avatar_problem = portrait.media(app, session["avatar_ref"], "Still portrait", portrait.IMAGE_SUFFIXES)
    driving, driving_problem = portrait.media(app, driving_ref, "Driving video", portrait.VIDEO_SUFFIXES)
    issues = [_issue("Missing: " + missing) for missing in live["missing"]]
    issues.extend(_issue(problem) for problem in (avatar_problem, driving_problem) if problem)
    audio = None
    if engine == "combined":
        _, missing = runner.runtime(app)
        issues.extend(_issue("Missing: " + item) for item in missing)
        audio, problem = portrait.media(app, session["audio_ref"], "Speech audio")
        if problem:
            issues.append(_issue(problem))
    return avatar, driving, audio, issues


def preflight(a, ctx):
    app = app_dir(ctx)
    engine = portrait.engine(a, "musetalk")
    with _ro(ctx) as c:
        s = store.get(c, _sid(a))
    live = portrait.status(app)
    if engine == "musetalk":
        _, miss = runner.runtime(app)
        issues = [_issue("Missing: " + m) for m in miss] + input_issues(app, s)
    else:
        driving_ref, _ = portrait.recipe(a)
        _, _, _, issues = _portrait_inputs(app, s, engine, driving_ref, live)
    return {"ok": True, "ready": not any(i["level"] == "error" for i in issues),
            "issues": issues, "liveportrait": live}


def _publish(c, app, sid, ctx, render_video, *, engine="musetalk", output_use="commercial", license_sources=None):
    def progress(p, m):
        try:
            ctx["report_progress"](p, m)
        except Exception:
            pass

    outdir = runner.local_path(app, "data", "outputs")
    runner.local_path(app, "data", "work")
    outdir.mkdir(parents=True, exist_ok=True)
    rid = store.new_render(
        c, sid, pid=os.getpid(), engine=engine, output_use=output_use, license_sources=license_sources
    )
    dest = outdir / (rid + ".mp4")
    moved = False
    try:
        vid = render_video(rid, progress)
        sha, size = store.sha256_file(vid), vid.stat().st_size
        if not size:
            raise Fail("talk.render_failed", "Engine produced an empty video")
        vid.replace(dest)
        moved = True
        # Wave 1 invariant: fsync + POSIX_FADV_DONTNEED eviction on EVERY final published MP4!
        store.fsync_and_evict(dest)
        rel = dest.relative_to(app).as_posix()
        store.finish(c, rid, sid, True, rel, sha, size)
    except BaseException:
        if moved:
            dest.unlink(missing_ok=True)
        store.finish(c, rid, sid, False)
        raise
    finally:
        work_rid = app / "data" / "work" / rid
        if work_rid.exists() and not work_rid.is_symlink():
            shutil.rmtree(work_rid, ignore_errors=True)
    progress(100, "done")
    return {"ok": True, "render_id": rid, "relative_path": rel, "sha256": sha, "bytes": size}


def _call_render(fn, *args, gpu_uuid=None, **kwargs):
    if gpu_uuid not in (None, ""):
        return fn(*args, gpu_uuid=gpu_uuid, **kwargs)
    return fn(*args, **kwargs)


def lipsync_render(a, ctx):
    need_write(ctx)
    app, sid = app_dir(ctx), _sid(a)
    with closing(store.connect(_db_path(ctx))) as c:
        s = store.get(c, sid)
        _, miss = runner.runtime(app)
        if miss:
            raise Fail("runtime.missing", "Runtime or weights missing: " + "; ".join(miss))
        errs = [i["message"] for i in input_issues(app, s) if i["level"] == "error"]
        if errs:
            raise Fail("talk.not_ready", "; ".join(errs))
        if not ctx.get("gpu_lease_id"):
            raise Fail("talk.gpu_required", "no GPU lease; run lipsync_render as a GPU job")
        avatar, _ = store.inbox(app, s["avatar_ref"])
        audio, _ = store.inbox(app, s["audio_ref"])

        def render_video(rid, progress):
            return _call_render(
                runner.render, app, avatar, audio, s["bbox_shift"], s["fps"], rid,
                ctx.get("gpu_device"), progress, gpu_uuid=ctx.get("gpu_uuid"),
            )

        return _publish(
            c, app, sid, ctx, render_video,
            engine="musetalk", output_use="commercial", license_sources=["MIT (TMElyralab/MuseTalk)"],
        )


def portrait_animate(a, ctx):
    app, sid = app_dir(ctx), _sid(a)
    engine = portrait.engine(a)
    if engine == "musetalk":
        raise Fail("talk.invalid_argument", "Use lipsync_render for MuseTalk-only jobs")
    driving_ref, motion = portrait.recipe(a)
    mode = a.get("mode", "plan")
    if mode not in ("plan", "render"):
        raise Fail("talk.invalid_argument", "mode must be plan or render")
    if mode == "render":
        need_write(ctx)

    with _ro(ctx) as c:
        s = store.get(c, sid)
    live = portrait.status(app)
    avatar, driving, audio, issues = _portrait_inputs(app, s, engine, driving_ref, live)
    stages = [portrait.ENGINE]
    plan = {"session_id": sid, "revision": s["revision"], "avatar_ref": s["avatar_ref"],
            "driving_ref": driving_ref, "motion": motion, "stages": stages}
    if engine == "combined":
        stages.append("musetalk")
        plan.update(audio_ref=s["audio_ref"], fps=s["fps"], bbox_shift=s["bbox_shift"])
    if mode == "plan":
        return {"ok": True, "engine": engine, "ready": not issues, "issues": issues, "plan": plan}
    if issues:
        if any(i["message"].startswith("Missing: ") for i in issues):
            raise Fail("runtime.missing", "Check preflight for missing runtime files")
        raise Fail("talk.not_ready", "; ".join(i["message"] for i in issues))
    if not ctx.get("gpu_lease_id"):
        raise Fail("talk.gpu_required", "no GPU lease; run portrait_animate as a GPU job")

    def render_video(rid, progress):
        start = time.monotonic()
        gpu = ctx.get("gpu_device")
        gpu_uuid = ctx.get("gpu_uuid")
        if engine == "combined":
            vid = _call_render(
                portrait.render, app, avatar, driving, motion, rid, gpu,
                lambda p, m: progress(p // 2, m), gpu_uuid=gpu_uuid,
            )
            remaining = max(1, 3500 - int(time.monotonic() - start))
            return _call_render(
                runner.render, app, vid, audio, s["bbox_shift"], s["fps"], rid, gpu,
                lambda p, m: progress(50 + p // 2, m), timeout=remaining, gpu_uuid=gpu_uuid,
            )
        return _call_render(portrait.render, app, avatar, driving, motion, rid, gpu, progress, gpu_uuid=gpu_uuid)

    with closing(store.connect(_db_path(ctx))) as c:
        eng_use, eng_srcs = engines.engine_output_use(engine)
        return {
            "engine": engine,
            **_publish(
                c, app, sid, ctx, render_video,
                engine=engine, output_use=eng_use, license_sources=eng_srcs,
            ),
        }


def render_list(a, ctx):
    if not is_read_only(ctx):
        try:
            with closing(store.connect(_db_path(ctx))) as c:
                store.reconcile_stale_renders(c, runner._pid_is_alive)
                active_ids = store.active_render_ids(c)
            runner.prune_stale_temp(app_dir(ctx), active_work_ids=active_ids)
        except Exception:
            pass
    return _list_page(a, ctx, "renders", store.list_renders)


def runtime_status(a, ctx):
    app = app_dir(ctx)
    py, miss = runner.runtime(app)
    source = runner.musetalk_source(app)
    install_state = "not_installed"
    try:
        install_state = runner.backend_install_status(app, "musetalk")["state"]
    except Fail:
        pass
    out = {
        "ok": True,
        "ready": not miss,
        "missing": miss,
        "steps": runner.STEPS,
        "install_state": install_state,
        "liveportrait": portrait.status(app),
    }
    if py is not None:
        out["python_path"] = py.relative_to(app).as_posix()
    if source.exists() and not source.is_symlink() and source.resolve().is_relative_to(app):
        out["source_path"] = source.relative_to(app).as_posix()
    return out


def runtime_install(a, ctx):
    need_write(ctx)
    app = app_dir(ctx)
    backend = runner.validate_backend(a.get("backend"))
    accept_license = a.get("accept_license", False)
    reuse_system_torch = a.get("reuse_system_torch", True)
    if not isinstance(reuse_system_torch, bool):
        raise Fail("talk.invalid_argument", "reuse_system_torch must be a boolean")
    runner.require_license(backend, accept_license)
    with closing(store.connect(_db_path(ctx))) as c:
        store.reconcile_stale_renders(c, runner._pid_is_alive)
        if store.has_active_renders(c):
            raise Fail(
                "talk.conflict",
                f"Cannot install {backend} runtime while a render job is active",
                status=409,
            )
        result = runner.start_install(
            app,
            backend,
            accept_license=accept_license,
            reuse_system_torch=reuse_system_torch,
        )
        with store.tx(c):
            store.bump(c, f"runtime_install:{backend}")
    return result


def runtime_install_status(a, ctx):
    app = app_dir(ctx)
    backend = a.get("backend", "all")
    return runner.install_status(app, backend)


def runtime_remove(a, ctx):
    need_write(ctx)
    app = app_dir(ctx)
    backend = runner.validate_backend(a.get("backend"))
    with closing(store.connect(_db_path(ctx))) as c:
        store.reconcile_stale_renders(c, runner._pid_is_alive)
        if store.has_active_renders(c):
            raise Fail(
                "talk.conflict",
                f"Cannot remove {backend} runtime while a render job is active",
                status=409,
            )
        result = runner.remove_runtime(app, backend)
        with store.tx(c):
            store.bump(c, f"runtime_remove:{backend}")
    return result


def audio_inspect(a, ctx):
    app = app_dir(ctx)
    audio_ref = a.get("audio_ref", "")
    relative_path = a.get("relative_path", "")
    session_id = a.get("session_id", "")

    if not isinstance(audio_ref, str) or not isinstance(relative_path, str) or not isinstance(session_id, str):
        raise Fail("talk.invalid_argument", "audio_ref, relative_path, and session_id must be strings")

    audio_ref = audio_ref.strip()
    relative_path = relative_path.strip()
    session_id = session_id.strip()

    chosen = sum(bool(x) for x in (audio_ref, relative_path, session_id))
    if chosen == 0:
        raise Fail("talk.invalid_argument", "Provide one of audio_ref, relative_path, or session_id")
    if chosen > 1:
        raise Fail("talk.invalid_argument", "Provide only one of audio_ref, relative_path, or session_id")

    thresh = a.get("silence_threshold_dbfs", studio_tools.DEFAULT_SILENCE_THRESHOLD_DBFS)
    if isinstance(thresh, bool) or not isinstance(thresh, (int, float)) or not -80.0 <= thresh <= -10.0:
        raise Fail("talk.invalid_argument", "silence_threshold_dbfs must be a number -80..-10")

    fps = a.get("fps")
    if fps is not None:
        fps = _int(a, "fps", 1, 60)

    if session_id:
        with _ro(ctx) as c:
            s = store.get(c, _sid({"session_id": session_id}))
        if not s["audio_ref"]:
            raise Fail("talk.not_ready", "Session audio_ref is not set")
        audio_ref = s["audio_ref"]
        if fps is None:
            fps = int(s["fps"])

    if fps is None:
        fps = 25

    if audio_ref:
        if not store.REF.fullmatch(audio_ref) or not audio_ref:
            raise Fail("talk.invalid_argument", "audio_ref must be sha256:<64 hex>")
        wav_path, problem = store.inbox(app, audio_ref)
        if problem or wav_path is None:
            raise Fail("talk.not_found", f"Audio inbox lookup failed: {problem}")
        if wav_path.suffix.lower() != ".wav":
            raise Fail("talk.invalid_audio", "audio_inspect supports uncompressed PCM .wav files only")
        return studio_tools.analyze_wav(
            wav_path,
            source="inbox",
            source_label=audio_ref,
            silence_threshold_dbfs=float(thresh),
            fps=fps,
        )

    ws_root, source_kind = studio_tools.resolve_safe_workspace_root(app, ctx)
    wav_path, norm_rel = studio_tools.resolve_safe_relative_wav(ws_root, relative_path)
    return studio_tools.analyze_wav(
        wav_path,
        source=source_kind,
        source_label=norm_rel,
        silence_threshold_dbfs=float(thresh),
        fps=fps,
    )


def _batch_response(result: dict) -> dict:
    # Keep every shot and its timing; trim returned previews accounting for BOTH UTF-8 and ASCII JSON bytes.
    if _json_bytes(result) > SAFE_LIST_BYTES:
        shots = result["plan"]["shots"]
        if not shots:
            return result
        texts = [shot.pop("text") for shot in shots]
        for shot in shots:
            shot["text"] = ""
        base_bytes = _json_bytes(result)
        budget = max(0, (SAFE_LIST_BYTES - base_bytes) // len(shots))
        for shot, text in zip(shots, texts):
            if budget < 12:
                shot["text"] = ""
                continue
            if _json_bytes(text) - 2 <= budget:
                shot["text"] = text
                continue
            remaining = budget - 8  # escaped ellipsis (\u2026 = 6 bytes + quotes)
            truncated = ""
            for i, char in enumerate(text):
                cbytes = _json_bytes(char) - 2
                remaining -= cbytes
                if remaining < 0:
                    truncated = text[:i] + "…"
                    break
            else:
                truncated = text
            shot["text"] = truncated
    return result


def batch_plan(a, ctx):
    app_dir(ctx)
    action = a.get("action", "create")
    if action not in ("create", "list", "get", "delete"):
        raise Fail("talk.invalid_argument", "action must be create, list, get, or delete")

    if action == "list":
        offset = a.get("offset", 0)
        if type(offset) is not int or not 0 <= offset <= 200:
            raise Fail("talk.invalid_argument", "offset must be an integer 0..200")
        session_id = a.get("session_id", "")
        if not isinstance(session_id, str) or len(session_id) > 64:
            raise Fail("talk.invalid_argument", "session_id must be text up to 64 characters")
        with _ro(ctx) as c:
            rows = store.list_batch_plans(c, offset, session_id=session_id.strip())
        items = []
        result: dict = {"ok": True, "action": "list", "plans": items}
        for row in rows:
            items.append(row)
            if _json_bytes(result) > SAFE_LIST_BYTES:
                items.pop()
                result["next_offset"] = offset + len(items)
                break
        return result

    if action == "get":
        pid = a.get("plan_id")
        if not isinstance(pid, str) or not 0 < len(pid) <= 64:
            raise Fail("talk.invalid_argument", "plan_id must be a non-empty string")
        with _ro(ctx) as c:
            plan = store.get_batch_plan(c, pid)
        return _batch_response({"ok": True, "action": "get", "plan_id": pid, "plan": plan})

    if action == "delete":
        need_write(ctx)
        pid = a.get("plan_id")
        if not isinstance(pid, str) or not 0 < len(pid) <= 64:
            raise Fail("talk.invalid_argument", "plan_id must be a non-empty string")
        with closing(store.connect(_db_path(ctx))) as c:
            deleted = store.delete_batch_plan(c, pid)
        return {"ok": True, "action": "delete", "plan_id": pid, "deleted": deleted}

    # action == "create"
    need_write(ctx)
    session_id = a.get("session_id", "")
    if session_id is None:
        session_id = ""
    if not isinstance(session_id, str) or len(session_id) > 64:
        raise Fail("talk.invalid_argument", "session_id must be text up to 64 characters")
    session_id = session_id.strip()

    expected_revision = a.get("expected_revision")
    if expected_revision is not None:
        expected_revision = _int(a, "expected_revision", 0, 2**31)

    wpm = _int(a, "wpm", 80, 260) if a.get("wpm") is not None else 150
    fps = _int(a, "fps", 1, 60) if a.get("fps") is not None else None
    default_framing = a.get("default_framing", "medium_closeup")
    default_emotion = a.get("default_emotion", "neutral")
    pause_s = a.get("pause_between_shots_s", 0.4)
    if isinstance(pause_s, bool) or not isinstance(pause_s, (int, float)) or not 0.0 <= pause_s <= 5.0:
        raise Fail("talk.invalid_argument", "pause_between_shots_s must be a number 0..5")

    sync_to_session = a.get("sync_to_session", False)
    if not isinstance(sync_to_session, bool):
        raise Fail("talk.invalid_argument", "sync_to_session must be a boolean")
    if not session_id and (sync_to_session or expected_revision is not None):
        raise Fail("talk.invalid_argument", "Session sync and revision checks require a session_id")

    script = a.get("script")
    raw_name = a.get("name", "")
    if not isinstance(raw_name, str) or len(raw_name) > 120:
        raise Fail("talk.invalid_argument", "name must be text up to 120 characters")

    with closing(store.connect(_db_path(ctx))) as c:
        sess = store.get(c, session_id) if session_id else None
        if script is None:
            if sess is None:
                raise Fail("talk.invalid_argument", "Provide script or a session_id with a saved script")
            script = sess["script"]
        if fps is None:
            fps = int(sess["fps"]) if sess is not None else 25
        plan_name = rocko_media.sanitize_text(raw_name, 120).strip() or (
            f"{sess['name']} Batch" if sess is not None else "Talking-Head Batch Plan"
        )
        plan_name = plan_name[:120]

        parsed = studio_tools.parse_script_to_shots(
            rocko_media.sanitize_text(script, studio_tools.MAX_SCRIPT_CHARS, keep_newlines=True),
            wpm=wpm,
            fps=fps,
            default_framing=default_framing,
            default_emotion=default_emotion,
            pause_between_shots_s=float(pause_s),
        )
        stored, session_rev = store.save_batch_plan(
            c,
            parsed,
            name=plan_name,
            session_id=session_id,
            expected_revision=expected_revision,
            sync_script=script if (sync_to_session and session_id) else None,
        )

    out = {
        "ok": True,
        "action": "create",
        "plan_id": stored["id"],
        "session_id": session_id,
        "plan": stored,
    }
    if session_rev is not None:
        out["session_revision"] = session_rev
    return _batch_response(out)


# ---------------------------------------------------------------------------
# New v1.0.0 Pro Tools (9 New Tools -> 22 Total)
# ---------------------------------------------------------------------------


def speaker_manage(a, ctx):
    app_dir(ctx)
    action = a.get("action")
    if action not in ("create", "update", "get", "list", "delete"):
        raise Fail("talk.invalid_argument", "action must be create, update, get, list, or delete")

    if action == "list":
        res = _list_page(a, ctx, "speakers", store.list_speakers)
        res["action"] = "list"
        return res

    if action == "get":
        sid = str(a.get("speaker_id") or "").strip()
        if not sid:
            raise Fail("talk.invalid_argument", "speaker_id is required")
        with _ro(ctx) as c:
            return {"ok": True, "action": "get", "speaker": store.get_speaker(c, sid)}

    need_write(ctx)
    with closing(store.connect(_db_path(ctx))) as c:
        if action == "delete":
            sid = str(a.get("speaker_id") or "").strip()
            if not sid:
                raise Fail("talk.invalid_argument", "speaker_id is required")
            deleted = store.delete_speaker(c, sid)
            return {"ok": True, "action": "delete", "speaker_id": sid, "deleted": deleted}
        spk = scenes.speaker_create_or_update(c, a, update=(action == "update"))
    return {"ok": True, "action": action, "speaker_id": spk["speaker_id"], "revision": spk["revision"], "speaker": spk}


def _trim_scene_response(out: dict) -> dict:
    """Keep scene responses strictly under SAFE_LIST_BYTES across UTF-8 & ASCII encodings."""
    if _json_bytes(out) <= SAFE_LIST_BYTES:
        return out
    scn = out.get("scene")
    if isinstance(scn, dict):
        lr = scn.get("last_render")
        if isinstance(lr, dict):
            lr.pop("word_markers", None)
            lr.pop("subtitles", None)
            if _json_bytes(out) > SAFE_LIST_BYTES:
                lr.pop("turn_markers", None)
            if _json_bytes(out) > SAFE_LIST_BYTES and isinstance(lr.get("turns"), list):
                lr["turns"] = [
                    {"turn_id": t.get("turn_id", ""), "cache_hit": bool(t.get("cache_hit")), "duration_s": t.get("duration_s", 0.0)}
                    for t in lr["turns"]
                ]
        if _json_bytes(out) > SAFE_LIST_BYTES and isinstance(scn.get("turns"), list):
            turns = scn["turns"]
            for t in turns:
                t["text"] = ""
            base = _json_bytes(out)
            if base > SAFE_LIST_BYTES:
                scn["turns"] = turns[: max(1, len(turns) // 2)]
                while scn["turns"] and _json_bytes(out) > SAFE_LIST_BYTES:
                    scn["turns"].pop()
    return out


def _trim_render_response(out: dict) -> dict:
    """Keep scene_render responses strictly under SAFE_LIST_BYTES even on 64-turn CJK scenes."""
    if _json_bytes(out) <= SAFE_LIST_BYTES:
        return out
    if isinstance(out.get("turns"), list):
        out["turns"] = [
            {
                "turn_id": t.get("turn_id", ""),
                "speaker_id": t.get("speaker_id", ""),
                "cache_hit": bool(t.get("cache_hit")),
                "duration_s": t.get("duration_s", 0.0),
            }
            for t in out["turns"]
        ]
    while isinstance(out.get("turns"), list) and out["turns"] and _json_bytes(out) > SAFE_LIST_BYTES:
        out["turns"].pop()
    while isinstance(out.get("job_cards"), list) and out["job_cards"] and _json_bytes(out) > SAFE_LIST_BYTES:
        out["job_cards"].pop()
    return out


def _trim_quality_response(out: dict) -> dict:
    """Keep quality_score responses strictly under SAFE_LIST_BYTES on worst-case CJK defects."""
    if _json_bytes(out) <= SAFE_LIST_BYTES:
        return out
    defects = out.get("defects")
    if isinstance(defects, list):
        for d in defects:
            if isinstance(d, dict) and isinstance(d.get("message"), str) and len(d["message"]) > 96:
                d["message"] = d["message"][:96]
        while defects and _json_bytes(out) > SAFE_LIST_BYTES:
            defects.pop()
    return out


def scene_manage(a, ctx):
    app_dir(ctx)
    action = a.get("action")
    valid = (
        "create", "update", "get", "list", "delete",
        "from_batch_plan", "add_turn", "update_turn", "delete_turn", "reorder_turns",
    )
    if action not in valid:
        raise Fail("talk.invalid_argument", "action must be one of: " + ", ".join(valid))

    if action == "list":
        res = _list_page(a, ctx, "scenes", store.list_scenes)
        res["action"] = "list"
        return res

    if action == "get":
        sid = str(a.get("scene_id") or "").strip()
        if not sid:
            raise Fail("talk.invalid_argument", "scene_id is required")
        with _ro(ctx) as c:
            scn = store.get_scene(c, sid)
        return _trim_scene_response({"ok": True, "action": "get", "scene_id": sid, "scene": scn})

    need_write(ctx)
    with closing(store.connect(_db_path(ctx))) as c:
        if action == "delete":
            sid = str(a.get("scene_id") or "").strip()
            if not sid:
                raise Fail("talk.invalid_argument", "scene_id is required")
            deleted = store.delete_scene(c, sid)
            return {"ok": True, "action": "delete", "scene_id": sid, "deleted": deleted}
        if action == "from_batch_plan":
            scn = scenes.scene_from_batch_plan(c, a)
        elif action in ("create", "update"):
            scn = scenes.scene_create_or_update(c, a, update=(action == "update"))
        else:
            scn = scenes.scene_mutate_turn(c, a, action)
    return _trim_scene_response({
        "ok": True,
        "action": action,
        "scene_id": scn["scene_id"],
        "revision": scn["revision"],
        "scene": scn,
    })


def voice_generate(a, ctx):
    app = app_dir(ctx)
    mode = str(a.get("mode") or "core_tts_handoff").strip().lower()
    if mode not in ("bus_import", "core_tts_handoff", "pack_plan", "synth_guide"):
        raise Fail("talk.invalid_argument", "mode must be bus_import, core_tts_handoff, pack_plan, or synth_guide")

    voice_clone = a.get("voice_clone", False)
    if not isinstance(voice_clone, bool):
        raise Fail("talk.invalid_argument", "voice_clone must be a boolean")
    reference_audio_ref = str(a.get("reference_audio_ref") or "").strip()
    speaker_id = str(a.get("speaker_id") or "").strip()
    scene_id = str(a.get("scene_id") or "").strip()
    turn_id = str(a.get("turn_id") or "").strip()
    text = rocko_media.sanitize_text(a.get("text") or "", 4000).strip()

    speaker = None
    if speaker_id:
        with _ro(ctx) as c:
            speaker = store.get_speaker(c, speaker_id)

    # STRICT VOICE CLONING CONSENT GATE across ALL modes (including speaker.voice_profile.sample_ref!)
    tts_bridge.enforce_voice_clone_consent(
        speaker,
        voice_clone=voice_clone,
        reference_audio_ref=reference_audio_ref,
        check_profile_sample=(mode in ("core_tts_handoff", "pack_plan")),
    )

    if mode == "core_tts_handoff":
        if not text:
            raise Fail("talk.invalid_argument", "text is required for core_tts_handoff")
        res = tts_bridge.build_core_tts_handoff(
            text=text,
            speaker=speaker,
            core_engine=str(a.get("core_engine") or "chatterbox"),
            voice_clone=voice_clone,
            reference_audio_ref=reference_audio_ref,
        )
        return {"ok": True, **res}

    if mode == "pack_plan":
        if not text:
            raise Fail("talk.invalid_argument", "text is required for pack_plan")
        pack_id = str(a.get("pack_id") or "cosyvoice").strip()
        res = tts_bridge.plan_tts_pack(
            app,
            pack_id,
            text=text,
            speaker=speaker,
            voice_clone=voice_clone,
            reference_audio_ref=reference_audio_ref,
            catalog_path=_catalog_path(app),
        )
        return {"ok": True, **res}

    # Mutating voice modes: bus_import & synth_guide
    need_write(ctx)
    if mode == "bus_import":
        bus_ref = str(a.get("bus_ref") or "").strip()
        if not bus_ref:
            raise Fail("talk.invalid_argument", "bus_ref is required for bus_import")
        bus_root = _resolve_bus_root(app, ctx)
        imported = tts_bridge.import_bus_audio(app, bus_root, bus_ref, item_id=a.get("item_id"))
        audio_ref = imported["audio_ref"]
        out_payload = {"ok": True, "mode": "bus_import", **imported}
    else:  # synth_guide
        if not text:
            raise Fail("talk.invalid_argument", "text is required for synth_guide")
        pitch = a.get("pitch_hz", 165.0)
        if isinstance(pitch, bool) or not isinstance(pitch, (int, float)) or not 85.0 <= float(pitch) <= 320.0:
            raise Fail("talk.invalid_argument", "pitch_hz must be 85..320")
        dur = a.get("duration_s")
        if dur is not None and (isinstance(dur, bool) or not isinstance(dur, (int, float)) or not 0.5 <= float(dur) <= 120.0):
            raise Fail("talk.invalid_argument", "duration_s must be 0.5..120")
        wpm = _int(a, "wpm", 80, 260) if a.get("wpm") is not None else 150
        voices_dir = runner.local_path(app, "data", "voices")
        voices_dir.mkdir(parents=True, exist_ok=True)
        tmp_wav = voices_dir / f"guide_{os.getpid()}_{time.time_ns()}.wav"
        try:
            synth = tts_bridge.synthesize_guide_wav(
                tmp_wav, text, duration_s=float(dur) if dur is not None else None, pitch_hz=float(pitch), wpm=wpm
            )
            staged = tts_bridge.stage_file_into_inbox(app, synth["path"], ext="wav")
        finally:
            tmp_wav.unlink(missing_ok=True)
        audio_ref = staged["ref"]
        out_payload = {
            "ok": True,
            "mode": "synth_guide",
            "audio_ref": audio_ref,
            "sha256": staged["sha256"],
            "bytes": staged["bytes"],
            "duration_s": synth["duration_s"],
            "sample_rate": synth["sample_rate"],
            "channels": synth["channels"],
            "source_kind": "synth_guide",
            "output_use": "commercial",
        }

    # Persist asset license provenance & optionally attach staged audio to turn
    with closing(store.connect(_db_path(ctx))) as c:
        if mode == "bus_import":
            store.record_asset_license(
                c,
                out_payload["sha256"],
                output_use=out_payload["output_use"],
                parent_bus_refs=[out_payload["parent_bus_ref"]],
                license_sources=out_payload.get("license_sources") or [],
            )
        if scene_id and turn_id:
            scn = scenes.scene_mutate_turn(
                c,
                {
                    "scene_id": scene_id,
                    "turn_id": turn_id,
                    "audio_ref": audio_ref,
                    "duration_s": out_payload.get("duration_s", 0.0),
                },
                "update_turn",
            )
            out_payload["scene_id"] = scn["scene_id"]
            out_payload["turn_id"] = turn_id
            out_payload["scene_revision"] = scn["revision"]
        else:
            with store.tx(c):
                store.bump(c, f"voice_generate:{mode}")
    return out_payload


def scene_render(a, ctx):
    app = app_dir(ctx)
    mode = str(a.get("mode") or "render").strip().lower()
    if mode not in ("plan", "render", "render_turns"):
        raise Fail("talk.invalid_argument", "mode must be plan, render, or render_turns")
    if mode != "plan":
        need_write(ctx)

    scene_id = str(a.get("scene_id") or "").strip()
    if not scene_id:
        raise Fail("talk.invalid_argument", "scene_id is required")

    turn_ids = a.get("turn_ids")
    if turn_ids is not None:
        if not isinstance(turn_ids, list) or any(not isinstance(x, str) or not x.strip() for x in turn_ids):
            raise Fail("talk.invalid_argument", "turn_ids must be an array of turn_id strings")

    force_rerender = a.get("force_rerender", False)
    if not isinstance(force_rerender, bool):
        raise Fail("talk.invalid_argument", "force_rerender must be a boolean")
    auto_synth = a.get("auto_synth_missing_audio", True)
    if not isinstance(auto_synth, bool):
        raise Fail("talk.invalid_argument", "auto_synth_missing_audio must be a boolean")

    bus_root = _resolve_bus_root(app, ctx)
    ws_root = _resolve_workspace_root(app, ctx)
    ro = mode == "plan"
    with closing(store.connect(_db_path(ctx), read_only=ro)) as c:
        scene = store.get_scene(c, scene_id)
        return _trim_render_response(
            compose.render_scene(
                c,
                app,
                scene,
                ctx=ctx,
                bus_root=bus_root,
                workspace_root=ws_root,
                engine_override=a.get("engine"),
                layout_override=a.get("layout"),
                mode=mode,
                turn_ids=turn_ids,
                force_rerender=force_rerender,
                auto_synth_missing_audio=auto_synth,
            )
        )


def quality_score(a, ctx):
    app = app_dir(ctx)
    save_report = a.get("save_report", True)
    if not isinstance(save_report, bool):
        raise Fail("talk.invalid_argument", "save_report must be a boolean")
    if save_report:
        need_write(ctx)
    bus_root = _resolve_bus_root(app, ctx)
    ws_root = _resolve_workspace_root(app, ctx)
    ro = is_read_only(ctx) or not save_report
    with closing(store.connect(_db_path(ctx), read_only=ro)) as c:
        return _trim_quality_response(
            scenes.score_talking_media(
                c,
                app,
                a,
                bus_root=bus_root,
                workspace_root=ws_root,
                read_only=ro,
                gpu_device=ctx.get("gpu_device"),
                gpu_uuid=ctx.get("gpu_uuid"),
            )
        )


def send_to_video(a, ctx):
    need_write(ctx)
    app = app_dir(ctx)
    scene_id = str(a.get("scene_id") or "").strip()
    if not scene_id:
        raise Fail("talk.invalid_argument", "scene_id is required")
    include_turns = a.get("include_turns", True)
    include_voices = a.get("include_voices", True)
    include_matte = a.get("include_matte", False)
    for flag_name, flag_val in (
        ("include_turns", include_turns),
        ("include_voices", include_voices),
        ("include_matte", include_matte),
    ):
        if not isinstance(flag_val, bool):
            raise Fail("talk.invalid_argument", f"{flag_name} must be a boolean")
    parents = a.get("parent_bus_refs")
    if parents is not None:
        if not isinstance(parents, list) or any(not isinstance(p, str) for p in parents):
            raise Fail("talk.invalid_argument", "parent_bus_refs must be a list of rmm:<hex> strings")
    bus_root = _resolve_bus_root(app, ctx)
    ws_root = _resolve_workspace_root(app, ctx)
    with closing(store.connect(_db_path(ctx))) as c:
        scene = store.get_scene(c, scene_id)
        return scenes.send_scene_to_video(
            c,
            app,
            bus_root,
            scene,
            app_version=APP_VERSION,
            include_turns=include_turns,
            include_voices=include_voices,
            include_matte=include_matte,
            parent_bus_refs=parents,
            workspace_root=ws_root,
        )


def pack_list(a, ctx):
    app = app_dir(ctx)
    group = a.get("group")
    if group is not None and not isinstance(group, str):
        raise Fail("talk.invalid_argument", "group must be a string")
    commercial_only = a.get("commercial_only", False)
    installed_only = a.get("installed_only", False)
    if not isinstance(commercial_only, bool) or not isinstance(installed_only, bool):
        raise Fail("talk.invalid_argument", "commercial_only and installed_only must be booleans")

    res = rocko_packs_core.pack_list(
        app,
        catalog_path=_catalog_path(app),
        group=group.strip() if isinstance(group, str) and group.strip() else None,
        commercial_only=commercial_only,
        installed_only=installed_only,
    )
    # Surface legacy 1-click runtime readiness alongside rocko-packs entries
    mt_ready = not runner.runtime(app)[1]
    lp_ready = not portrait.runtime(app)[1]
    for p in res.get("packs") or []:
        if p.get("pack_id") == "musetalk-1.5" and mt_ready:
            p["legacy_runtime_ready"] = True
        elif p.get("pack_id") == "liveportrait" and lp_ready:
            p["legacy_runtime_ready"] = True
    res["engines"] = engines.engine_catalog_status(app)
    return res


def pack_manage(a, ctx):
    app = app_dir(ctx)
    action = str(a.get("action") or "").strip().lower()
    if action not in ("status", "install", "remove"):
        raise Fail("talk.invalid_argument", "action must be status, install, or remove")
    pack_id = str(a.get("pack_id") or "").strip()
    if not pack_id:
        raise Fail("talk.invalid_argument", "pack_id is required")

    cat = _catalog_path(app)
    if action == "status":
        verify_hashes = a.get("verify_hashes", False)
        if not isinstance(verify_hashes, bool):
            raise Fail("talk.invalid_argument", "verify_hashes must be a boolean")
        st = rocko_packs_core.pack_status(app, pack_id, catalog_path=cat, verify_hashes=verify_hashes)
        # Ensure strict output_schema compliance (omit None optional fields / normalize strings)
        cleaned = {k: v for k, v in st.items() if v is not None}
        cleaned.setdefault("revision", "")
        cleaned.setdefault("installed_at", "")
        return cleaned

    need_write(ctx)
    if action == "install":
        accept_license = a.get("accept_license", False)
        allow_nc = a.get("allow_non_commercial", False)
        if not isinstance(accept_license, bool) or not isinstance(allow_nc, bool):
            raise Fail("talk.invalid_argument", "accept_license and allow_non_commercial must be booleans")
        timeout_s = a.get("timeout_seconds", 300.0)
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not 5 <= float(timeout_s) <= 86400:
            raise Fail("talk.invalid_argument", "timeout_seconds must be 5..86400")
        out = rocko_packs_core.pack_install(
            app,
            pack_id,
            accept_license=accept_license,
            allow_non_commercial=allow_nc,
            catalog_path=cat,
            timeout_seconds=float(timeout_s),
        )
    else:  # remove
        out = rocko_packs_core.pack_remove(app, pack_id, catalog_path=cat)

    with closing(store.connect(_db_path(ctx))) as c:
        with store.tx(c):
            store.bump(c, f"pack_{action}:{pack_id}")
    return out


def media_bus(a, ctx):
    app = app_dir(ctx)
    action = str(a.get("action") or "").strip().lower()
    if action not in ("publish", "import", "list", "gc"):
        raise Fail("talk.invalid_argument", "action must be publish, import, list, or gc")
    bus_root = _resolve_bus_root(app, ctx)

    if action == "list":
        limit = _int(a, "limit", 1, 100) if a.get("limit") is not None else 50
        offset = _int(a, "offset", 0, 2**31) if a.get("offset") is not None else 0
        res = rocko_media.list_manifests(
            bus_root,
            app_id=a.get("app_id"),
            project_id=a.get("scene_id") or a.get("project_id"),
            kind=a.get("kind"),
            output_use=a.get("output_use"),
            limit=limit,
            offset=offset,
        )
        # Bound manifests page strictly within SAFE_LIST_BYTES
        manifests = list(res.get("manifests") or [])
        bounded_list = []
        out: dict = {"ok": True, "action": "list", "manifests": bounded_list, "total": res["total"]}
        for item in manifests:
            bounded_list.append(item)
            if _json_bytes(out) > SAFE_LIST_BYTES:
                bounded_list.pop()
                break
        if offset + len(bounded_list) < res["total"]:
            out["next_offset"] = offset + len(bounded_list)
        return out

    if action == "gc":
        dry_run = a.get("dry_run", True)
        if not isinstance(dry_run, bool):
            raise Fail("talk.invalid_argument", "dry_run must be a boolean")
        if not dry_run:
            need_write(ctx)
        min_age = a.get("min_age_seconds", rocko_media.DEFAULT_GC_MIN_AGE_SECONDS)
        if isinstance(min_age, bool) or not isinstance(min_age, (int, float)) or float(min_age) < 0:
            raise Fail("talk.invalid_argument", "min_age_seconds must be >= 0")
        gc_res = rocko_media.gc(bus_root, dry_run=dry_run, min_age_seconds=float(min_age))
        return {"ok": True, "action": "gc", "gc": gc_res}

    need_write(ctx)
    if action == "publish":
        scene_id = str(a.get("scene_id") or "").strip()
        render_id = str(a.get("render_id") or "").strip()
        if scene_id:
            ws_root = _resolve_workspace_root(app, ctx)
            with closing(store.connect(_db_path(ctx))) as c:
                scn = store.get_scene(c, scene_id)
                res = scenes.send_scene_to_video(
                    c, app, bus_root, scn, app_version=APP_VERSION, workspace_root=ws_root
                )
                return {**res, "action": "publish"}
        if render_id:
            with closing(store.connect(_db_path(ctx))) as c:
                rend = store.get_render(c, render_id)
                rel = str(rend.get("relative_path") or "")
                if not rel:
                    raise Fail("talk.not_ready", f"Render {render_id} has no output file")
                fpath = app / rel
                rocko_media.check_no_links_or_hardlinks(fpath, allow_missing=False, check_hardlink=True, label="render_output")
                if not fpath.is_file() or not fpath.resolve().is_relative_to(app.resolve()):
                    raise Fail("talk.unsafe_path", f"Render output invalid or outside app storage: {rel}")
                eff_use = rocko_media.strictest_output_use(
                    [rend.get("output_use") or "commercial", a.get("output_use") or "commercial"]
                )
                merged_sources = list(dict.fromkeys([*(rend.get("license_sources") or []), *(a.get("license_sources") or [])]))
                pub = rocko_media.publish(
                    bus_root,
                    app_id="rocko-talking-studio",
                    app_version=APP_VERSION,
                    project_id=str(rend.get("session_id") or render_id),
                    revision=1,
                    kind=str(a.get("kind") or "talking_clip"),
                    title=str(a.get("title") or f"Talking Render {render_id}"),
                    items=[{"id": render_id, "role": "clip", "source_path": str(fpath), "ext": "mp4", "media_type": "video/mp4"}],
                    output_use=eff_use,
                    license_sources=merged_sources,
                )
                with store.tx(c):
                    store.bump(c, "media_bus_publish")
                return {
                    "ok": True,
                    "action": "publish",
                    "bus_ref": pub["bus_ref"],
                    "manifest_hash": pub["manifest_hash"],
                    "item_count": pub["item_count"],
                    "marker_count": pub["marker_count"],
                    "markers_spilled": bool(pub.get("markers_spilled")),
                    "output_use": pub["output_use"],
                    "deduplicated_blobs": pub["deduplicated_blobs"],
                    "manifest_bytes": pub["manifest_bytes"],
                }
        raise Fail("talk.invalid_argument", "media_bus publish requires scene_id or render_id")

    # action == "import"
    bus_ref = str(a.get("bus_ref") or "").strip()
    if not bus_ref:
        raise Fail("talk.invalid_argument", "bus_ref is required for media_bus import")
    resolved = rocko_media.resolve(bus_root, bus_ref, verify_blobs=True, load_markers=False)
    items = resolved["items"]
    if not items:
        raise Fail("talk.not_found", f"Bus manifest {bus_ref} contains no items")

    item_id = a.get("item_id")
    if item_id:
        chosen = next((i for i in items if i.get("id") == item_id), None)
        if chosen is None:
            raise Fail("talk.not_found", f"Item '{item_id}' not found in bus manifest {bus_ref}")
    else:
        chosen = items[0]

    chosen_ext = rocko_media.validate_safe_ext(chosen.get("ext") or "bin")
    is_audio = chosen_ext in tts_bridge.AUDIO_EXTS
    is_visual = ("." + chosen_ext) in (compose.IMAGE_EXTS | compose.VIDEO_EXTS)

    speaker_id = str(a.get("speaker_id") or "").strip()
    scene_id = str(a.get("scene_id") or "").strip()
    turn_id = str(a.get("turn_id") or "").strip()
    attach_as = str(a.get("attach_as") or "auto").strip().lower()
    if attach_as == "audio" and not is_audio:
        raise Fail("talk.invalid_argument", f"Cannot attach non-audio item (.{chosen_ext}) as audio")
    if attach_as in ("portrait", "cutaway") and not is_visual:
        raise Fail("talk.invalid_argument", f"Cannot attach non-visual item (.{chosen_ext}) as {attach_as}")

    staged = tts_bridge.stage_file_into_inbox(app, chosen["resolved_path"], ext=chosen_ext)
    lic = resolved["manifest"].get("license") or {}
    out_use = rocko_media.normalize_output_use(lic.get("output_use"))
    lic_sources = list(lic.get("sources") or [])

    with closing(store.connect(_db_path(ctx))) as c:
        # Persist strict asset license & parent bus ref keyed by SHA-256!
        store.record_asset_license(
            c,
            staged["sha256"],
            output_use=out_use,
            parent_bus_refs=[resolved["bus_ref"]],
            license_sources=lic_sources,
        )
        if speaker_id:
            spk = store.get_speaker(c, speaker_id)
            if attach_as == "portrait" or (attach_as == "auto" and is_visual):
                store.save_speaker(c, {**spk, "portrait_ref": staged["ref"], "portrait_bus_ref": bus_ref})
            elif attach_as == "audio" or (attach_as == "auto" and is_audio):
                vp = dict(spk.get("voice_profile") or {})
                vp["sample_ref"] = staged["ref"]
                store.save_speaker(c, {**spk, "voice_profile": vp})
            else:
                raise Fail("talk.invalid_argument", f"Cannot attach .{chosen_ext} to speaker")
        elif scene_id and turn_id:
            if attach_as in ("audio", "portrait", "cutaway"):
                field = {"audio": "audio_ref", "portrait": "portrait_ref", "cutaway": "cutaway_ref"}[attach_as]
            elif is_audio:
                field = "audio_ref"
            elif is_visual:
                field = "portrait_ref"
            else:
                raise Fail("talk.invalid_argument", f"Cannot attach .{chosen_ext} to scene turn")
            scenes.scene_mutate_turn(c, {"scene_id": scene_id, "turn_id": turn_id, field: staged["ref"]}, "update_turn")
        else:
            with store.tx(c):
                store.bump(c, "media_bus_import")

    return {
        "ok": True,
        "action": "import",
        "bus_ref": resolved["bus_ref"],
        "item_id": chosen.get("id", ""),
        "role": chosen.get("role", ""),
        "inbox_ref": staged["ref"],
        "sha256": staged["sha256"],
        "ext": staged["ext"],
        "bytes": staged["bytes"],
        "output_use": out_use,
        "marker_count": len(resolved.get("markers") or []),
    }


TOOLS = {
    f.__name__: f
    for f in (
        # Existing 13 tools
        session_list,
        session_get,
        session_save,
        preflight,
        lipsync_render,
        render_list,
        runtime_status,
        portrait_animate,
        runtime_install,
        runtime_install_status,
        runtime_remove,
        audio_inspect,
        batch_plan,
        # New 9 tools (22 total)
        speaker_manage,
        scene_manage,
        voice_generate,
        scene_render,
        quality_score,
        send_to_video,
        pack_list,
        pack_manage,
        media_bus,
    )
}


def invoke(tool, arguments, context):
    try:
        fn = TOOLS.get(tool)
        if fn is None:
            raise Fail("talk.unknown_tool", "unknown tool: %s" % str(tool)[:60])
        result = fn(arguments or {}, context or {})
        result = _sanitize_value(result)
        if _json_bytes(result) > MAX_RESPONSE_BYTES:
            raise Fail("talk.response_too_large", "Response exceeds the 35,000 byte limit")
        return result
    except Fail as e:
        msg = runner.sanitize_log_text(e.message, max_bytes=300)
        extra = _sanitize_value(e.extra)
        return {"ok": False, "error": {"code": e.code, "message": msg, **extra}}
    except (
        rocko_media.MediaBusError,
        rocko_packs_core.PackError,
        rocko_ffmpeg.FFmpegError,
        rocko_otio.OTIOError,
        rocko_critic.CriticError,
    ) as e:
        msg = runner.sanitize_log_text(str(e), max_bytes=300)
        return {"ok": False, "error": {"code": getattr(e, "code", "talk.error"), "message": msg}}
    except Exception as e:
        msg = runner.sanitize_log_text(e.__class__.__name__ + ": " + str(e), max_bytes=300)
        return {"ok": False, "error": {"code": "talk.internal", "message": msg}}
