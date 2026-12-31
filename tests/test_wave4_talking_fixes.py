"""Wave 4 regression tests for Rocko Talking Studio weights preservation, concurrency locks, and UI co-drive."""

from __future__ import annotations

import gc
import json
import os
import subprocess
import sys
import threading
import time
import unittest
import warnings
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

APP_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_ROOT / "src"))
import runner  # noqa: E402
from store import Fail  # noqa: E402


class Wave4TalkingFixesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory(prefix="tmp_wave4_talking_")
        self.tmp = Path(self._tmp.name)
        self.app = self.tmp / "app"
        (self.app / "data").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        gc.collect()
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Fix 1: Partial git clone failure must NEVER delete user-staged weights
    # ------------------------------------------------------------------
    def test_partial_clone_failure_removes_partial_wdest_and_restores_weights(self) -> None:
        repo_dir = self.app / "data" / "runtime" / "musetalk" / "repo"
        models_dir = repo_dir / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        weight_file = models_dir / "unet.pth"
        original_payload = b"MULTI_GB_USER_STAGED_MUSE_WEIGHTS_SENTINEL"
        weight_file.write_bytes(original_payload)

        def failing_partial_clone(cmd, **kwargs):
            if cmd and cmd[0] == "git" and "clone" in cmd:
                # Simulate upstream git clone partially checking out a placeholder models/ dir before failing!
                dest = Path(cmd[-1])
                (dest / "models").mkdir(parents=True, exist_ok=True)
                (dest / "models" / ".gitkeep").write_text("placeholder\n", encoding="utf-8")
                raise RuntimeError("git clone exited with code 128")
            raise AssertionError(f"Unexpected command after failed clone: {cmd}")

        with patch.object(runner, "_run_logged_step", side_effect=failing_partial_clone):
            res = runner.run_install_worker(self.app, "musetalk", reuse_system_torch=True)

        self.assertEqual(res["state"], "failed")
        self.assertEqual(res["phase"], "cloning")
        # User-staged weights MUST survive intact inside repo/models/ and placeholder .gitkeep replaced
        self.assertTrue(weight_file.is_file(), "User-staged weights were lost on partial clone failure!")
        self.assertEqual(weight_file.read_bytes(), original_payload)
        self.assertFalse((models_dir / ".gitkeep").exists())
        # Empty backup root should be cleaned up once all backups were verified restored
        bdir = self.app / "data" / "runtime" / "musetalk"
        leftover_backups = list(bdir.glob(".weights_backup_*"))
        self.assertEqual(leftover_backups, [], f"Empty backup dir should be removed: {leftover_backups}")

    def test_backup_root_is_retained_if_restore_fails(self) -> None:
        repo_dir = self.app / "data" / "runtime" / "liveportrait" / "repo"
        weights_dir = repo_dir / "pretrained_weights"
        weights_dir.mkdir(parents=True, exist_ok=True)
        weight_file = weights_dir / "spade_generator.pth"
        original_payload = b"LIVEPORTRAIT_STAGED_CHECKPOINT_BYTES"
        weight_file.write_bytes(original_payload)

        real_move = runner.shutil.move
        move_calls = 0

        def fail_on_restore_move(src, dst, *args, **kwargs):
            nonlocal move_calls
            move_calls += 1
            if move_calls == 1:
                # Allow initial move into backup root
                return real_move(src, dst, *args, **kwargs)
            # Fail restore move to simulate transient filesystem/permission error
            raise PermissionError("simulated restore lock")

        def failing_clone(cmd, **kwargs):
            raise RuntimeError("git clone network dropped")

        with (
            patch.object(runner, "_run_logged_step", side_effect=failing_clone),
            patch.object(runner.shutil, "move", side_effect=fail_on_restore_move),
        ):
            res = runner.run_install_worker(self.app, "liveportrait", reuse_system_torch=True)

        self.assertEqual(res["state"], "failed")
        bdir = self.app / "data" / "runtime" / "liveportrait"
        backups = list(bdir.glob(".weights_backup_*"))
        self.assertEqual(len(backups), 1, "Non-empty weights_backup_root must NEVER be deleted in finally!")
        preserved = backups[0] / "pretrained_weights" / "spade_generator.pth"
        self.assertTrue(preserved.is_file(), "Weights must remain safely preserved in backup directory")
        self.assertEqual(preserved.read_bytes(), original_payload)

    # ------------------------------------------------------------------
    # Fix 2: Real cross-platform locking, no TOCTOU races, no pid=0 window
    # ------------------------------------------------------------------
    def test_with_state_lock_enforces_mutual_exclusion(self) -> None:
        lock_path = self.app / "data" / "runtime" / ".locks" / "test_mutex.lock"
        active_count = 0
        max_concurrent = 0
        counter_lock = threading.Lock()
        errors: list[BaseException] = []

        def worker() -> None:
            nonlocal active_count, max_concurrent
            try:
                def critical() -> None:
                    nonlocal active_count, max_concurrent
                    with counter_lock:
                        active_count += 1
                        if active_count > max_concurrent:
                            max_concurrent = active_count
                    time.sleep(0.08)
                    with counter_lock:
                        active_count -= 1

                runner._with_state_lock(lock_path, critical)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15.0)
            gc.collect()

        self.assertEqual(errors, [])
        self.assertEqual(max_concurrent, 1, f"_with_state_lock failed mutual exclusion (max={max_concurrent})")
        self.assertEqual([w for w in caught if issubclass(w.category, ResourceWarning)], [])

    def test_start_install_never_writes_pid_zero_and_serializes_concurrent_start_and_remove(self) -> None:
        state_writes: list[dict] = []
        real_atomic_write = runner._atomic_write_json

        def spy_atomic_write(path: Path, payload: dict) -> None:
            if path.name == "install_state.json":
                state_writes.append(dict(payload))
            return real_atomic_write(path, payload)

        entered_popen = threading.Event()
        release_popen = threading.Event()
        spawn_count = 0
        spawn_lock = threading.Lock()
        live_proc_ref: list[subprocess.Popen] = []

        real_popen = subprocess.Popen

        def slow_popen(cmd, **kwargs):
            nonlocal spawn_count
            with spawn_lock:
                spawn_count += 1
            entered_popen.set()
            release_popen.wait(timeout=5.0)
            # Launch a lightweight short-lived sleeper so PID is genuinely alive
            proc = real_popen(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            live_proc_ref.append(proc)
            return proc

        results: dict[str, object] = {}

        def run_first_start() -> None:
            try:
                results["start1"] = runner.start_install(self.app, "musetalk", accept_license=True)
            except BaseException as exc:
                results["start1_err"] = exc

        def run_second_start() -> None:
            try:
                results["start2"] = runner.start_install(self.app, "musetalk", accept_license=True)
            except BaseException as exc:
                results["start2_err"] = exc

        def run_concurrent_remove() -> None:
            try:
                results["remove"] = runner.remove_runtime(self.app, "musetalk")
            except BaseException as exc:
                results["remove_err"] = exc

        try:
            with (
                patch.object(runner, "_atomic_write_json", side_effect=spy_atomic_write),
                patch.object(runner.subprocess, "Popen", side_effect=slow_popen),
            ):
                t1 = threading.Thread(target=run_first_start)
                t1.start()
                self.assertTrue(entered_popen.wait(timeout=5.0), "start_install did not enter Popen")

                # Start a racing second start_install AND remove_runtime while t1 holds the lock inside Popen
                t2 = threading.Thread(target=run_second_start)
                t3 = threading.Thread(target=run_concurrent_remove)
                t2.start()
                t3.start()
                time.sleep(0.15)
                # Neither racing caller may bypass the lock before t1 finishes writing the real PID
                self.assertTrue(t2.is_alive(), "Concurrent start_install bypassed state lock!")
                self.assertTrue(t3.is_alive(), "Concurrent remove_runtime bypassed state lock!")

                release_popen.set()
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)
                t3.join(timeout=5.0)

            self.assertNotIn("start1_err", results, results)
            self.assertEqual(spawn_count, 1, "Only ONE installer process may be spawned under concurrent calls")
            self.assertIsInstance(results.get("start2_err"), Fail)
            self.assertEqual(results["start2_err"].code, "talk.conflict")
            self.assertIsInstance(results.get("remove_err"), Fail)
            self.assertEqual(results["remove_err"].code, "talk.conflict")

            # Verify install_state.json was NEVER written with state='installing' and pid=0!
            self.assertGreaterEqual(len(state_writes), 1)
            for payload in state_writes:
                if payload.get("state") == "installing":
                    self.assertGreater(
                        payload.get("pid", 0),
                        0,
                        f"Forbidden pid=0 installing state written: {payload}",
                    )
        finally:
            release_popen.set()
            for proc in live_proc_ref:
                try:
                    proc.terminate()
                    proc.wait(timeout=5.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=5.0)
                    except Exception:
                        pass
                runner._SPAWNED_PROCS.pop(proc.pid, None)

        # Once process exits, remove_runtime cleans up data/runtime/musetalk cleanly (even on Windows!)
        rm_ok = runner.remove_runtime(self.app, "musetalk")
        self.assertTrue(rm_ok["ok"], rm_ok)
        self.assertTrue(rm_ok["removed"])
        self.assertFalse((self.app / "data" / "runtime" / "musetalk").exists())

    # ------------------------------------------------------------------
    # Fix 3: UI dirty-state & conflict banner + version 0.3.2 contract
    # ------------------------------------------------------------------
    def test_ui_dirty_conflict_guard_and_version_032(self) -> None:
        manifest = json.loads((APP_ROOT / "rocko-app.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "0.3.4")

        html = (APP_ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        app_js = (APP_ROOT / "ui" / "app.js").read_text(encoding="utf-8")
        self.assertIn("conflict-banner", html)
        self.assertIn("btn-conflict-reload", html)
        self.assertIn("formDirty", app_js)
        self.assertIn("showConflictBanner", app_js)
        self.assertIn("populateSessionForm", app_js)
        self.assertIn("reloadSelectedSession", app_js)
        # Ensure UI hygiene remains intact
        for bad in ("innerHTML", "eval(", "new Function", "fetch("):
            self.assertNotIn(bad, app_js)


if __name__ == "__main__":
    unittest.main(verbosity=2)
