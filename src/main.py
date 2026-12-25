"""Rocko Talking Studio backend: wraps TMElyralab/MuseTalk. Never prints."""
import shutil, sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner, store  # noqa: E402
from store import Fail  # noqa: E402


def app_dir(ctx):
    return Path(ctx["db_path"]).resolve().parent.parent


def need_write(ctx):
    if ctx.get("read_only"):
        raise Fail("talk.read_only", "app is in read-only mode")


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


def session_list(a, ctx):
    with _ro(ctx) as c:
        return {"ok": True, "sessions": store.list_sessions(c)}


def session_get(a, ctx):
    with _ro(ctx) as c:
        return {"ok": True, "session": store.get(c, _sid(a))}


def session_save(a, ctx):
    need_write(ctx)
    name = a.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
        raise Fail("talk.invalid_argument", "name must be 1..120 characters")
    for k in ("avatar_ref", "audio_ref"):
        if not isinstance(a.get(k), str) or not store.REF.match(a[k]):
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


def preflight(a, ctx):
    app = app_dir(ctx)
    with _ro(ctx) as c:
        s = store.get(c, _sid(a))
    _, miss = runner.runtime(app)
    issues = [{"level": "error", "message": "Missing: " + m} for m in miss] + input_issues(app, s)
    return {"ok": True, "ready": not any(i["level"] == "error" for i in issues), "issues": issues}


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
        rid = store.new_render(c, sid)

        def progress(p, m):
            try:
                ctx["report_progress"](p, m)
            except Exception:
                pass

        try:
            vid = runner.render(app, avatar, audio, s["bbox_shift"], s["fps"], rid, ctx.get("gpu_device"), progress)
            outdir = app / "data" / "outputs"
            outdir.mkdir(parents=True, exist_ok=True)
            dest = outdir / (rid + vid.suffix)
            shutil.move(str(vid), str(dest))
            sha, size = store.sha256_file(dest), dest.stat().st_size
            shutil.rmtree(app / "data" / "work" / rid, ignore_errors=True)
        except BaseException:
            store.finish(c, rid, sid, False)
            raise
        rel = dest.relative_to(app).as_posix()
        store.finish(c, rid, sid, True, rel, sha, size)
        progress(100, "done")
    return {"ok": True, "render_id": rid, "relative_path": rel, "sha256": sha, "bytes": size}


def render_list(a, ctx):
    with _ro(ctx) as c:
        return {"ok": True, "renders": store.list_renders(c)}


def runtime_status(a, ctx):
    _, miss = runner.runtime(app_dir(ctx))
    return {"ok": True, "ready": not miss, "missing": miss, "steps": runner.STEPS}


TOOLS = {f.__name__: f for f in (session_list, session_get, session_save, preflight,
                                 lipsync_render, render_list, runtime_status)}


def invoke(tool, arguments, context):
    try:
        fn = TOOLS.get(tool)
        if fn is None:
            raise Fail("talk.unknown_tool", "unknown tool: %s" % str(tool)[:60])
        return fn(arguments or {}, context)
    except Fail as e:
        return {"ok": False, "error": {"code": e.code, "message": e.message, **e.extra}}
    except Exception as e:
        return {"ok": False, "error": {"code": "talk.internal", "message": e.__class__.__name__ + ": " + str(e)[:300]}}
