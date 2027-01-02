import hashlib
import sqlite3
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import main  # noqa: E402
import runner  # noqa: E402


def make_environment(tmp_path):
    app = tmp_path / "app"
    (app / "data").mkdir(parents=True)
    db = app / "data" / "app.db"
    c = sqlite3.connect(db)
    c.executescript(
        "CREATE TABLE app_state(id INTEGER PRIMARY KEY,state_json TEXT,state_revision INTEGER,updated_at_ns INTEGER);"
        "INSERT INTO app_state VALUES(1,'{}',0,0);CREATE TABLE app_activity(id INTEGER PRIMARY KEY);"
        "CREATE TABLE app_jobs(id INTEGER PRIMARY KEY);")
    c.commit()
    c.close()
    return app, db


def call(env, tool, args=None, **kw):
    ctx = {"app_id": "rocko-talking-studio", "db_path": str(env[1]), "read_only": False, "job_id": None,
           "gpu_device": "0", "gpu_lease_id": None, "report_progress": lambda p, m: None}
    ctx.update(kw)
    return main.invoke(tool, args or {}, ctx)


def put(env, data, ext="wav"):
    h = hashlib.sha256(data).hexdigest()
    d = env[0] / "data" / "inbox"
    d.mkdir(parents=True, exist_ok=True)
    (d / (h + "." + ext)).write_bytes(data)
    return "sha256:" + h


def save(env, **kw):
    a = dict(name="n", avatar_ref="", audio_ref="", script="hi", bbox_shift=0, fps=25)
    a.update(kw)
    return call(env, "session_save", a)


def state_rev(env):
    c = sqlite3.connect(env[1])
    r = c.execute("SELECT state_revision,state_json FROM app_state WHERE id=1").fetchone()
    c.close()
    return r


def fake_runtime(app, test, code):
    rt = app / "data" / "runtime"
    (rt / "venv" / "bin").mkdir(parents=True)
    (rt / "venv" / "bin" / "python").write_text("")
    (rt / "src" / "scripts").mkdir(parents=True)
    (rt / "src" / "scripts" / "inference.py").write_text("")
    (rt / "src" / "models").mkdir()
    (rt / "src" / "models" / "w.bin").write_text("x")
    test.enterContext(
        patch.object(runner, "build_cmd", lambda py, cfg, out, b, f: [sys.executable, "-c", code, str(out)])
    )
    test.enterContext(patch.object(runner, "POLL", 0.05))


OK_CODE = (
    "import sys,pathlib;p=pathlib.Path(sys.argv[1]);"
    "p.mkdir(parents=True,exist_ok=True);(p/'a.mp4').write_bytes(b'vid')"
)


def ready_session(env):
    return save(env, avatar_ref=put(env, b"face", "png"), audio_ref=put(env, b"speech"))["session_id"]


class BackendTests(unittest.TestCase):
    def setUp(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        self.env = make_environment(tmp_path)

    def test_empty_lists_before_first_save(self):
        env = self.env
        assert call(env, "session_list") == {"ok": True, "sessions": []}
        assert call(env, "render_list")["renders"] == []
        assert call(env, "session_get", {"session_id": "x"})["error"]["code"] == "talk.not_found"


    def test_save_get_list_and_watermark(self):
        env = self.env
        r = save(env)
        assert r["ok"] and r["revision"] == 1
        assert call(env, "session_get", {"session_id": r["session_id"]})["session"]["fps"] == 25
        assert call(env, "session_list")["sessions"][0]["status"] == "draft"
        rev, js = state_rev(env)
        assert rev == 1 and js == "{}"
        assert save(env, session_id=r["session_id"], name="m")["revision"] == 2
        assert state_rev(env)[0] == 2


    def test_revision_conflict_and_validation(self):
        env = self.env
        sid = save(env)["session_id"]
        save(env, session_id=sid)
        e = save(env, session_id=sid, expected_revision=1)["error"]
        assert e["code"] == "talk.revision_conflict" and e["current_revision"] == 2
        assert save(env, avatar_ref="bad")["error"]["code"] == "talk.invalid_argument"
        assert save(env, fps=0)["error"]["code"] == "talk.invalid_argument"
        assert state_rev(env)[0] == 2


    def test_read_only_blocks_writes(self):
        env = self.env
        assert save(env)["ok"]
        assert call(env, "session_save", {}, read_only=True)["error"]["code"] == "talk.read_only"
        assert call(env, "lipsync_render", {"session_id": "x"}, read_only=True)["error"]["code"] == "talk.read_only"


    def test_preflight_reports_hash_mismatch_and_runtime(self):
        env = self.env
        ref = put(env, b"face", "png")
        f = next((env[0] / "data" / "inbox").iterdir())
        f.write_bytes(b"tampered")
        sid = save(env, avatar_ref=ref)["session_id"]
        r = call(env, "preflight", {"session_id": sid})
        msgs = " ".join(i["message"] for i in r["issues"])
        assert not r["ready"] and "hash mismatch" in msgs and "Audio is not set" in msgs and "Missing" in msgs


    def test_render_fails_closed_without_runtime(self):
        env = self.env
        sid = ready_session(env)
        e = call(env, "lipsync_render", {"session_id": sid}, gpu_lease_id="l1")["error"]
        assert e["code"] == "runtime.missing"
        assert call(env, "runtime_status")["ready"] is False


    def test_render_needs_gpu_lease(self):
        env = self.env
        fake_runtime(env[0], self, OK_CODE)
        sid = ready_session(env)
        assert call(env, "lipsync_render", {"session_id": sid})["error"]["code"] == "talk.gpu_required"


    def test_render_success(self):
        env = self.env
        fake_runtime(env[0], self, OK_CODE)
        sid = ready_session(env)
        r = call(env, "lipsync_render", {"session_id": sid}, gpu_lease_id="l1")
        assert r["ok"] and r["bytes"] == 3 and r["sha256"] == hashlib.sha256(b"vid").hexdigest()
        assert (env[0] / r["relative_path"]).read_bytes() == b"vid"
        assert r["relative_path"].startswith("data/outputs/")
        assert call(env, "render_list")["renders"][0]["status"] == "done"
        assert call(env, "session_get", {"session_id": sid})["session"]["status"] == "rendered"


    def test_render_failure_is_recorded(self):
        env = self.env
        fake_runtime(env[0], self, "import sys;sys.exit(3)")
        sid = ready_session(env)
        e = call(env, "lipsync_render", {"session_id": sid}, gpu_lease_id="l1")["error"]
        assert e["code"] == "talk.render_failed"
        assert call(env, "render_list")["renders"][0]["status"] == "failed"
        assert call(env, "session_get", {"session_id": sid})["session"]["status"] == "failed"
