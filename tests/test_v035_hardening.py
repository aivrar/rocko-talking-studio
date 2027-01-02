"""v0.3.5 hardening tests: Windows PID liveness, host watermark preservation, 40 KiB cap, cache, temp."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT / "src"))
import main  # noqa: E402
import portrait  # noqa: E402
import runner  # noqa: E402
import store  # noqa: E402


def _make_host_env(tmp_path: Path) -> tuple[Path, Path]:
    app = tmp_path / "app"
    (app / "data").mkdir(parents=True, exist_ok=True)
    db = app / "data" / "app.sqlite3"
    c = sqlite3.connect(db)
    c.executescript(
        "CREATE TABLE app_state("
        "id INTEGER PRIMARY KEY,"
        "state_json TEXT NOT NULL DEFAULT '{}',"
        "state_revision INTEGER NOT NULL DEFAULT 0,"
        "updated_at_ns INTEGER NOT NULL DEFAULT 0,"
        "last_actor_kind TEXT NOT NULL DEFAULT '',"
        "last_actor_id TEXT NOT NULL DEFAULT '',"
        "last_actor_label TEXT NOT NULL DEFAULT '',"
        "last_tool TEXT NOT NULL DEFAULT ''"
        ");"
        "INSERT INTO app_state VALUES(1,'{\"host_key\":\"keep\"}',5,100,'agent','a1','Rocko','host_init');"
    )
    c.commit()
    c.close()
    return app, db


def _call(app: Path, db: Path, tool: str, args: dict | None = None, **kw):
    ctx = {
        "app_id": "rocko-talking-studio",
        "db_path": str(db),
        "read_only": False,
        "job_id": None,
        "gpu_device": "0",
        "gpu_lease_id": None,
        "report_progress": lambda p, m: None,
    }
    ctx.update(kw)
    return main.invoke(tool, args or {}, ctx)


class V035HardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory(prefix="tmp_talk_v035_")
        self.tmp = Path(self._tmp.name)
        self.app, self.db = _make_host_env(self.tmp)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _read_host_row(self) -> tuple:
        c = sqlite3.connect(self.db)
        try:
            return c.execute(
                "SELECT state_json, state_revision, updated_at_ns, "
                "last_actor_kind, last_actor_id, last_actor_label, last_tool "
                "FROM app_state WHERE id=1"
            ).fetchone()
        finally:
            c.close()

    def test_windows_pid_is_alive_never_calls_os_kill(self) -> None:
        closed_handles: list[int] = []
        state = {"handle": 42, "exit_code": 259, "get_exit_ok": 1, "last_error": 0}

        class _FakeFn:
            def __init__(self, impl):
                self._impl = impl
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._impl(*args)

        fake_kernel32 = SimpleNamespace(
            OpenProcess=_FakeFn(lambda access, inherit, pid: state["handle"]),
            GetExitCodeProcess=_FakeFn(
                lambda handle, code_ref: (
                    setattr(ctypes.cast(code_ref, ctypes.POINTER(ctypes.c_ulong)).contents, "value", state["exit_code"])
                    if False
                    else (code_ref._obj.__setattr__("value", state["exit_code"]) or state["get_exit_ok"])
                )
            ),
            CloseHandle=_FakeFn(lambda handle: (closed_handles.append(handle) or 1)),
        )

        with (
            patch.object(runner.os, "name", "nt"),
            patch.object(runner.os, "kill", side_effect=AssertionError("os.kill MUST NEVER be called on Windows!")),
            patch.object(runner.ctypes, "WinDLL", return_value=fake_kernel32, create=True) as mock_windll,
            patch.object(runner.ctypes, "get_last_error", side_effect=lambda: state["last_error"], create=True),
        ):
            # STILL_ACTIVE (259) -> True
            self.assertTrue(runner._pid_is_alive(12345))
            mock_windll.assert_called_with("kernel32", use_last_error=True)

            # Exited process (0) -> False
            state["exit_code"] = 0
            self.assertFalse(runner._pid_is_alive(12345))

            # OpenProcess denied (handle=0, ERROR_ACCESS_DENIED=5) -> True
            state["handle"] = 0
            state["last_error"] = 5
            self.assertTrue(runner._pid_is_alive(12345))

            # OpenProcess invalid param (handle=0, ERROR_INVALID_PARAMETER=87) -> False
            state["handle"] = 0
            state["last_error"] = 87
            self.assertFalse(runner._pid_is_alive(12345))

            # GetExitCodeProcess failed with ERROR_ACCESS_DENIED=5 -> True
            state["handle"] = 99
            state["get_exit_ok"] = 0
            state["last_error"] = 5
            self.assertTrue(runner._pid_is_alive(12345))

        self.assertEqual(closed_handles, [42, 42, 99])

    def test_all_mutating_tools_bump_revision_without_clobbering_host_columns(self) -> None:
        base_json, base_rev, base_ts, kind, actor_id, label, tool_name = self._read_host_row()
        self.assertEqual(base_rev, 5)
        self.assertEqual(base_ts, 100)

        def assert_bumped(prev_rev: int) -> int:
            js, rev, ts, k, aid, lbl, t = self._read_host_row()
            self.assertGreater(rev, prev_rev)
            self.assertGreater(ts, base_ts)
            self.assertEqual(js, base_json)
            self.assertEqual((k, aid, lbl, t), (kind, actor_id, label, tool_name))
            return rev

        # 1. session_save
        res = _call(self.app, self.db, "session_save", {
            "name": "s1", "avatar_ref": "", "audio_ref": "", "script": "hello", "bbox_shift": 0, "fps": 25,
        })
        self.assertTrue(res["ok"], res)
        sid = res["session_id"]
        rev = assert_bumped(base_rev)

        # 2. batch_plan create + delete
        bp = _call(self.app, self.db, "batch_plan", {"action": "create", "script": "[happy] Hello world!"})
        self.assertTrue(bp["ok"], bp)
        rev = assert_bumped(rev)
        del_res = _call(self.app, self.db, "batch_plan", {"action": "delete", "plan_id": bp["plan_id"]})
        self.assertTrue(del_res["ok"] and del_res["deleted"])
        rev = assert_bumped(rev)

        # 3. runtime_install (mocked spawn)
        fake_proc = SimpleNamespace(pid=44444, poll=lambda: None)
        with (
            patch.object(runner.subprocess, "Popen", return_value=fake_proc),
            patch.object(runner, "_pid_is_alive", return_value=True),
        ):
            inst = _call(self.app, self.db, "runtime_install", {"backend": "musetalk", "accept_license": True})
        self.assertTrue(inst["ok"], inst)
        rev = assert_bumped(rev)
        runner._SPAWNED_PROCS.pop(44444, None)

        # 4. runtime_remove (mark fake pid dead)
        with patch.object(runner, "_pid_is_alive", return_value=False):
            rm = _call(self.app, self.db, "runtime_remove", {"backend": "musetalk"})
        self.assertTrue(rm["ok"], rm)
        rev = assert_bumped(rev)

        # 5. lipsync_render (mocked engine)
        avatar = b"face"
        audio = b"speech"
        inbox = self.app / "data" / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        ah = hashlib.sha256(avatar).hexdigest()
        uh = hashlib.sha256(audio).hexdigest()
        (inbox / f"{ah}.png").write_bytes(avatar)
        (inbox / f"{uh}.wav").write_bytes(audio)
        _call(self.app, self.db, "session_save", {
            "session_id": sid, "name": "s1", "avatar_ref": f"sha256:{ah}", "audio_ref": f"sha256:{uh}",
            "script": "hello", "bbox_shift": 0, "fps": 25,
        })
        rev = assert_bumped(rev)

        rt = self.app / "data" / "runtime"
        (rt / "venv" / "bin").mkdir(parents=True)
        (rt / "venv" / "bin" / "python").write_text("", encoding="utf-8")
        (rt / "src" / "scripts").mkdir(parents=True)
        (rt / "src" / "scripts" / "inference.py").write_text("", encoding="utf-8")
        (rt / "src" / "models").mkdir(parents=True)
        (rt / "src" / "models" / "w.bin").write_bytes(b"w")

        ok_code = (
            "import sys,pathlib;p=pathlib.Path(sys.argv[1]);"
            "p.mkdir(parents=True,exist_ok=True);(p/'a.mp4').write_bytes(b'vid')"
        )
        with (
            patch.object(runner, "build_cmd", lambda py, cfg, out, b, f: [sys.executable, "-c", ok_code, str(out)]),
            patch.object(runner, "POLL", 0.05),
        ):
            ren = _call(self.app, self.db, "lipsync_render", {"session_id": sid}, gpu_lease_id="l1")
        self.assertTrue(ren["ok"], ren)
        rev = assert_bumped(rev)

        # 6. portrait_animate render (mocked engine)
        dh = hashlib.sha256(b"driver").hexdigest()
        (inbox / f"{dh}.mp4").write_bytes(b"driver")
        for name in ("liveportrait/inference.py", *("liveportrait/pretrained_weights/" + w for w in portrait.WEIGHTS)):
            fp = rt / name
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(b"x")
        with patch.object(
            portrait,
            "render",
            lambda app, av, dr, mo, rid, gpu, prog: (
                (app / "data" / "work" / rid / "lp.mp4").parent.mkdir(parents=True, exist_ok=True)
                or (app / "data" / "work" / rid / "lp.mp4").write_bytes(b"lp")
                and (app / "data" / "work" / rid / "lp.mp4")
            ),
        ):
            pa = _call(self.app, self.db, "portrait_animate", {
                "session_id": sid, "engine": "liveportrait", "mode": "render", "driving_ref": f"sha256:{dh}",
            }, gpu_lease_id="l2")
        self.assertTrue(pa["ok"], pa)
        assert_bumped(rev)

    def test_bump_creates_missing_app_state_and_swallows_sqlite_error(self) -> None:
        fresh_db = self.tmp / "fresh.sqlite3"
        c = sqlite3.connect(fresh_db, isolation_level=None)
        try:
            store.bump(c, "init")
            row = c.execute("SELECT state_revision, state_json FROM app_state WHERE id=1").fetchone()
            self.assertEqual(row, (1, "{}"))
            c.close()
            # Calling bump on closed connection must not raise (wrapped best-effort)
            store.bump(c, "after_close")
        finally:
            try:
                c.close()
            except sqlite3.Error:
                pass

    def test_log_tail_strips_ansi_control_chars_and_enforces_byte_cap(self) -> None:
        for backend in ("musetalk", "liveportrait"):
            bdir = self.app / "data" / "runtime" / backend
            bdir.mkdir(parents=True, exist_ok=True)
            ansi_chunk = "\x1b[31m\x1b[1mERROR\x1b[0m\x07\x08 " + ("█" * 220) + "\rfinal progress \x1b[32mOK\x1b[0m\n"
            (bdir / "install.log").write_text(ansi_chunk * 120, encoding="utf-8")
            (bdir / "install_state.json").write_text(
                json.dumps({
                    "backend": backend,
                    "state": "failed",
                    "phase": "installing_requirements",
                    "last_error": "\x1b[31mBoom\x1b[0m\x07 " + ("é" * 200),
                }),
                encoding="utf-8",
            )

        res = _call(self.app, self.db, "runtime_install_status", {"backend": "all"})
        self.assertTrue(res["ok"], res)
        encoded = json.dumps(res).encode("utf-8")
        self.assertLess(len(encoded), 36_000, f"Response exceeded 36 KiB safe budget: {len(encoded)} bytes")
        for backend in ("musetalk", "liveportrait"):
            st = res["backends"][backend]
            self.assertNotIn("\x1b", st["last_error"])
            self.assertNotIn("\x07", st["last_error"])
            self.assertLessEqual(len(st["last_error"].encode("utf-8")), 300)
            self.assertLessEqual(len(json.dumps(st["log_tail"]).encode("utf-8")), runner.MAX_LOG_TAIL_BYTES)
            for ln in st["log_tail"]:
                self.assertNotIn("\x1b", ln)
                self.assertNotIn("\x07", ln)
                self.assertNotIn("\r", ln)
                self.assertIn("final progress OK", ln)

    def test_evict_page_cache_invokes_fadvise_only_for_large_files(self) -> None:
        small = self.tmp / "small.bin"
        small.write_bytes(b"tiny")
        calls: list[tuple] = []

        with (
            patch.object(
                os,
                "posix_fadvise",
                lambda fd, off, length, advice: calls.append((fd, off, length, advice)),
                create=True,
            ),
            patch.object(os, "POSIX_FADV_DONTNEED", 4, create=True),
        ):
            self.assertFalse(store.evict_page_cache(small))
            self.assertEqual(calls, [])
            self.assertTrue(store.evict_page_cache(small, min_bytes=4))
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1:], (0, 0, 4))

    def test_prune_stale_temp_removes_old_and_preserves_recent_and_active(self) -> None:
        tmp_dir = self.app / "data" / "runtime" / ".tmp"
        work_dir = self.app / "data" / "work"
        mt_dir = self.app / "data" / "runtime" / "musetalk"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        work_dir.mkdir(parents=True, exist_ok=True)
        mt_dir.mkdir(parents=True, exist_ok=True)

        old_ts = time.time() - (2 * 86400)
        stale_tmp = tmp_dir / "old_reqs.txt"
        stale_tmp.write_text("old", encoding="utf-8")
        os.utime(stale_tmp, (old_ts, old_ts))

        fresh_tmp = tmp_dir / "fresh.txt"
        fresh_tmp.write_text("new", encoding="utf-8")

        stale_work = work_dir / "dead_render"
        stale_work.mkdir()
        os.utime(stale_work, (old_ts, old_ts))

        active_work = work_dir / "active_render"
        active_work.mkdir()
        os.utime(active_work, (old_ts, old_ts))

        stale_state_tmp = mt_dir / ".install_state.json.999.tmp"
        stale_state_tmp.write_text("{}", encoding="utf-8")
        os.utime(stale_state_tmp, (old_ts, old_ts))

        removed = runner.prune_stale_temp(self.app, active_work_ids={"active_render"})
        self.assertEqual(removed, 3)
        self.assertFalse(stale_tmp.exists())
        self.assertTrue(fresh_tmp.exists())
        self.assertFalse(stale_work.exists())
        self.assertTrue(active_work.exists())
        self.assertFalse(stale_state_tmp.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
