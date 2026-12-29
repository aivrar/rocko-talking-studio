"""Rocko Talking Studio backend: plans and runs MuseTalk and LivePortrait. Never prints."""
import json
import os
import shutil
import sys
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import portrait, runner, store  # noqa: E402
from store import Fail  # noqa: E402


def app_dir(ctx):
    return runner.assert_safe_workspace(ctx["db_path"])


def need_write(ctx):
    if ctx.get("read_only"):
        raise Fail("talk.read_only", "app is in read-only mode")
    runner.assert_safe_workspace(ctx["db_path"])


def _sid(a):
    s = a.get("session_id")
    if not isinstance(s, str) or not 0 < len(s) <= 64:
        raise Fail("talk.invalid_argument", "session_id must be a non-empty string")
    return s


def _int(a, k, lo, hi):
    v = a.get(k)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise Fail("talk.invalid_argument", "%s must be an integer %d..%d" % (k, lo, hi))
    return v


def _ro(ctx):
    return closing(store.connect(ctx["db_path"], read_only=True))


def input_issues(app, s):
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


def _list_page(a, ctx, key, load):
    offset = a.get("offset", 0)
    if type(offset) is not int or not 0 <= offset <= 200:
        raise Fail("talk.invalid_argument", "offset must be an integer 0..200")
    with _ro(ctx) as c:
        rows = load(c, offset)
    items = []
    result = {"ok": True, key: items}
    remaining = 35000 - len(json.dumps(result))
    for row in rows:
        remaining -= len(json.dumps(row)) + 2
        if remaining < 0:
            result["next_offset"] = offset + len(items)
            break
        items.append(row)
    return result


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
    with closing(store.connect(ctx["db_path"])) as c:
        sid, rev = store.save(c, a)
    return {"ok": True, "session_id": sid, "revision": rev}


def _issue(message):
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


def _publish(c, app, sid, ctx, render_video):
    def progress(p, m):
        try:
            ctx["report_progress"](p, m)
        except Exception:
            pass

    outdir = runner.local_path(app, "data", "outputs")
    runner.local_path(app, "data", "work")
    outdir.mkdir(parents=True, exist_ok=True)
    rid = store.new_render(c, sid, pid=os.getpid())
    dest = outdir / (rid + ".mp4")
    moved = False
    try:
        vid = render_video(rid, progress)
        sha, size = store.sha256_file(vid), vid.stat().st_size
        if not size:
            raise Fail("talk.render_failed", "Engine produced an empty video")
        vid.replace(dest)
        moved = True
        rel = dest.relative_to(app).as_posix()
        store.finish(c, rid, sid, True, rel, sha, size)
    except BaseException:
        if moved:
            dest.unlink(missing_ok=True)
        store.finish(c, rid, sid, False)
        raise
    finally:
        shutil.rmtree(app / "data" / "work" / rid, ignore_errors=True)
    progress(100, "done")
    return {"ok": True, "render_id": rid, "relative_path": rel, "sha256": sha, "bytes": size}


def lipsync_render(a, ctx):
    need_write(ctx)
    app, sid = app_dir(ctx), _sid(a)
    with closing(store.connect(ctx["db_path"])) as c:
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
            return runner.render(app, avatar, audio, s["bbox_shift"], s["fps"], rid, ctx.get("gpu_device"), progress)

        return _publish(c, app, sid, ctx, render_video)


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
        if engine == "combined":
            vid = portrait.render(app, avatar, driving, motion, rid, gpu, lambda p, m: progress(p // 2, m))
            remaining = max(1, 3500 - int(time.monotonic() - start))
            return runner.render(app, vid, audio, s["bbox_shift"], s["fps"], rid, gpu,
                                 lambda p, m: progress(50 + p // 2, m), timeout=remaining)
        return portrait.render(app, avatar, driving, motion, rid, gpu, progress)

    with closing(store.connect(ctx["db_path"])) as c:
        return {"engine": engine, **_publish(c, app, sid, ctx, render_video)}


def render_list(a, ctx):
    if not ctx.get("read_only"):
        try:
            with closing(store.connect(ctx["db_path"])) as c:
                store.reconcile_stale_renders(c, runner._pid_is_alive)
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
    with closing(store.connect(ctx["db_path"])) as c:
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
    with closing(store.connect(ctx["db_path"])) as c:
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


TOOLS = {f.__name__: f for f in (
    session_list, session_get, session_save, preflight,
    lipsync_render, render_list, runtime_status, portrait_animate,
    runtime_install, runtime_install_status, runtime_remove,
)}


def invoke(tool, arguments, context):
    try:
        fn = TOOLS.get(tool)
        if fn is None:
            raise Fail("talk.unknown_tool", "unknown tool: %s" % str(tool)[:60])
        result = fn(arguments or {}, context)
        if len(json.dumps(result)) >= 36000:
            raise Fail("talk.response_too_large", "Response exceeds the size limit")
        return result
    except Fail as e:
        return {"ok": False, "error": {"code": e.code, "message": e.message[:300], **e.extra}}
    except Exception as e:
        return {"ok": False, "error": {"code": "talk.internal", "message": e.__class__.__name__ + ": " + str(e)[:300]}}
