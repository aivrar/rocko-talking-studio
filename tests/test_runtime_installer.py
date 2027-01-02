"""Offline unit tests for 1-click MuseTalk & LivePortrait runtime installers."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import main  # noqa: E402
import portrait  # noqa: E402
import runner  # noqa: E402
import store  # noqa: E402
from test_backend import call, make_environment, put, save  # noqa: E402


def _make_local_git_repo(root: Path, files: dict[str, str]) -> Path:
    repo = root / "upstream_repo"
    repo.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Rocko Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Rocko Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-q"], cwd=str(repo), env=env, check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=str(repo), env=env, check=True)
    return repo


class RuntimeInstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.env = make_environment(self.tmp)
        self.app = self.env[0]
        self.db = self.env[1]

    def test_rejects_c_drive_mnt_c_traversal_and_symlinks(self):
        for bad_db in (
            "/mnt/c/Users/test/rocko-talking-studio/data/app.db",
            "/mnt/C/rocko/data/app.db",
            "C:\\Users\\test\\rocko-talking-studio\\data\\app.db",
            "c:/rocko/data/app.db",
            str(self.app / "data" / ".." / "data" / "app.db"),
        ):
            bad_ctx = {
                "app_id": "rocko-talking-studio",
                "db_path": bad_db,
                "read_only": False,
                "job_id": None,
                "gpu_device": "0",
                "gpu_lease_id": None,
                "report_progress": lambda p, m: None,
            }
            res = main.invoke("runtime_install", {"backend": "musetalk", "accept_license": True}, bad_ctx)
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"]["code"], "talk.unsafe_path", bad_db)

            st = main.invoke("runtime_install_status", {"backend": "all"}, bad_ctx)
            self.assertFalse(st["ok"])
            self.assertEqual(st["error"]["code"], "talk.unsafe_path", bad_db)

            rm = main.invoke("runtime_remove", {"backend": "musetalk"}, bad_ctx)
            self.assertFalse(rm["ok"])
            self.assertEqual(rm["error"]["code"], "talk.unsafe_path", bad_db)

        # Reject symlinked backend folder (skip only symlink assertion on unprivileged Windows)
        outside = self.tmp / "outside_dir"
        outside.mkdir()
        rt_dir = self.app / "data" / "runtime"
        rt_dir.mkdir(parents=True, exist_ok=True)
        symlink_created = False
        try:
            (rt_dir / "musetalk").symlink_to(outside, target_is_directory=True)
            symlink_created = True
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise

        if symlink_created:
            res_inst = call(self.env, "runtime_install", {"backend": "musetalk", "accept_license": True})
            self.assertEqual(res_inst["error"]["code"], "talk.unsafe_path")
            res_rm = call(self.env, "runtime_remove", {"backend": "musetalk"})
            self.assertEqual(res_rm["error"]["code"], "talk.unsafe_path")
            res_st = call(self.env, "runtime_install_status", {"backend": "musetalk"})
            self.assertEqual(res_st["error"]["code"], "talk.unsafe_path")

        # Reject traversal in backend argument
        for bad_backend in ("../musetalk", "musetalk/repo", "unknown", ""):
            r = call(self.env, "runtime_install", {"backend": bad_backend, "accept_license": True})
            self.assertEqual(r["error"]["code"], "talk.invalid_argument")

    def test_requires_accept_license_with_exact_repo_and_license_text(self):
        expectations = {
            "musetalk": ("https://github.com/TMElyralab/MuseTalk.git", "MIT"),
            "liveportrait": ("https://github.com/KlingAIResearch/LivePortrait.git", "MIT"),
        }
        for backend, (expected_url, expected_lic) in expectations.items():
            for args in ({"backend": backend}, {"backend": backend, "accept_license": False}):
                res = call(self.env, "runtime_install", args)
                self.assertFalse(res["ok"])
                err = res["error"]
                self.assertEqual(err["code"], "license_required")
                self.assertEqual(err["backend"], backend)
                self.assertEqual(err["repo_url"], expected_url)
                self.assertIn(expected_lic, err["license"])
                self.assertIn(expected_url, err["license_text"])
        self.assertFalse((self.app / "data" / "runtime").exists())

    def test_read_only_enforcement(self):
        st = call(self.env, "runtime_install_status", {"backend": "all"}, read_only=True)
        self.assertTrue(st["ok"])
        self.assertEqual(st["backends"]["musetalk"]["state"], "not_installed")
        self.assertEqual(st["backends"]["liveportrait"]["state"], "not_installed")
        self.assertFalse((self.app / "data" / "runtime").exists())

        r1 = call(self.env, "runtime_install", {"backend": "musetalk", "accept_license": True}, read_only=True)
        self.assertEqual(r1["error"]["code"], "talk.read_only")
        r2 = call(self.env, "runtime_remove", {"backend": "musetalk"}, read_only=True)
        self.assertEqual(r2["error"]["code"], "talk.read_only")

    def test_requirements_filter_skips_only_exact_torch_packages(self):
        sample = (
            "# core deps\n"
            "--extra-index-url https://download.pytorch.org/whl/cu121\n"
            "torch==2.1.2\n"
            "torchvision>=0.16.0\n"
            "torchaudio==2.1.2 ; sys_platform == 'linux'\n"
            "Torch[cuda]>=2.0 # inline comment\n"
            "torchmetrics==1.3.0\n"
            "pytorch-lightning==2.2.0\n"
            "numpy==1.26.4\n"
        )
        filtered, skipped = runner.filter_requirements_text(sample, skip_torch=True)
        self.assertEqual(len(skipped), 4)
        self.assertNotIn("torch==2.1.2", filtered)
        self.assertNotIn("torchvision>=0.16.0", filtered)
        self.assertNotIn("torchaudio==2.1.2", filtered)
        self.assertIn("--extra-index-url", filtered)
        self.assertIn("torchmetrics==1.3.0", filtered)
        self.assertIn("pytorch-lightning==2.2.0", filtered)
        self.assertIn("numpy==1.26.4", filtered)

        kept, skipped_none = runner.filter_requirements_text(sample, skip_torch=False)
        self.assertEqual(skipped_none, [])
        self.assertIn("torch==2.1.2", kept)

    def _run_offline_worker_for(self, backend: str, *, reuse_system_torch: bool, cuda_torch_present: bool):
        entry = "scripts/inference.py" if backend == "musetalk" else "inference.py"
        local_repo = _make_local_git_repo(
            self.tmp / f"src_{backend}_{reuse_system_torch}_{cuda_torch_present}",
            {
                entry: "print('ok')\n",
                "requirements.txt": "torch==2.1.2\ntorchvision==0.16.2\ntorchaudio==2.1.2\nnumpy==1.26.4\n",
            },
        )
        patched_backends = {
            k: {**v, "repo_url": str(local_repo) if k == backend else v["repo_url"]}
            for k, v in runner.BACKENDS.items()
        }
        pip_calls: list[dict] = []
        real_run_logged_step = runner._run_logged_step

        def intercept_step(cmd, **kwargs):
            if len(cmd) >= 4 and cmd[1:4] == ["-m", "pip", "install"]:
                req_path = Path(cmd[cmd.index("-r") + 1])
                pip_calls.append({
                    "cmd": list(cmd),
                    "env": dict(kwargs["env"]),
                    "req_text": req_path.read_text(encoding="utf-8"),
                })
                with kwargs["log_path"].open("a", encoding="utf-8") as fh:
                    fh.write("Successfully installed numpy-1.26.4\n")
                return
            return real_run_logged_step(cmd, **kwargs)

        with (
            patch.object(runner, "BACKENDS", patched_backends),
            patch.object(runner, "_probe_cuda_torch", return_value=cuda_torch_present),
            patch.object(runner, "_run_logged_step", side_effect=intercept_step),
        ):
            state = runner.run_install_worker(self.app, backend, reuse_system_torch=reuse_system_torch)
        return state, pip_calls

    def test_offline_worker_full_install_musetalk_reuses_cuda_torch(self):
        state, pip_calls = self._run_offline_worker_for("musetalk", reuse_system_torch=True, cuda_torch_present=True)
        self.assertEqual(state["state"], "ready", state)
        self.assertEqual(state["phase"], "complete")
        self.assertTrue(state["reused_cuda_torch"])

        # Verify real venv was created with --system-site-packages
        pyvenv_cfg = (self.app / "data" / "runtime" / "musetalk" / "venv" / "pyvenv.cfg").read_text(encoding="utf-8")
        self.assertIn("include-system-site-packages = true", pyvenv_cfg)

        # Verify pip call flags, filtered torch packages, and PIP_CACHE_DIR/TMPDIR inside data/runtime/.tmp
        self.assertEqual(len(pip_calls), 1)
        pcall = pip_calls[0]
        self.assertIn("--no-cache-dir", pcall["cmd"])
        self.assertNotIn("torch==2.1.2", pcall["req_text"])
        self.assertNotIn("torchvision==", pcall["req_text"])
        self.assertNotIn("torchaudio==", pcall["req_text"])
        self.assertIn("numpy==1.26.4", pcall["req_text"])
        tmp_root = str((self.app / "data" / "runtime" / ".tmp").resolve())
        self.assertTrue(pcall["env"]["PIP_CACHE_DIR"].startswith(tmp_root))
        self.assertTrue(pcall["env"]["TMPDIR"].startswith(tmp_root))
        self.assertTrue(pcall["env"]["TEMP"].startswith(tmp_root))
        self.assertTrue(pcall["env"]["TMP"].startswith(tmp_root))

        # Verify atomic receipt & install status
        receipt_path = self.app / "data" / "runtime" / "musetalk" / "install.json"
        self.assertTrue(receipt_path.is_file())
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["backend"], "musetalk")
        self.assertEqual(receipt["entrypoint_path"], "data/runtime/musetalk/repo/scripts/inference.py")
        self.assertEqual(len(receipt["git_commit"]), 40)
        self.assertEqual(len(receipt["skipped_packages"]), 3)

        st = call(self.env, "runtime_install_status", {"backend": "musetalk"})
        self.assertTrue(st["ok"])
        self.assertEqual(st["state"], "ready")
        self.assertEqual(st["installed_path"], "data/runtime/musetalk")
        self.assertTrue(len(st["log_tail"]) > 0)

    def test_offline_worker_full_install_liveportrait_isolated_venv(self):
        state, pip_calls = self._run_offline_worker_for(
            "liveportrait", reuse_system_torch=False, cuda_torch_present=True
        )
        self.assertEqual(state["state"], "ready", state)
        self.assertFalse(state["reused_cuda_torch"])

        pyvenv_cfg = (
            self.app / "data" / "runtime" / "liveportrait" / "venv" / "pyvenv.cfg"
        ).read_text(encoding="utf-8")
        self.assertIn("include-system-site-packages = false", pyvenv_cfg)

        self.assertEqual(len(pip_calls), 1)
        self.assertIn("torch==2.1.2", pip_calls[0]["req_text"])
        self.assertIn("numpy==1.26.4", pip_calls[0]["req_text"])

        receipt = json.loads(
            (self.app / "data" / "runtime" / "liveportrait" / "install.json").read_text(encoding="utf-8")
        )
        self.assertEqual(receipt["entrypoint_path"], "data/runtime/liveportrait/repo/inference.py")

    def test_offline_worker_fails_when_entrypoint_missing(self):
        local_repo = _make_local_git_repo(self.tmp / "broken_repo", {"README.md": "no inference script\n"})
        patched_backends = {
            k: {**v, "repo_url": str(local_repo) if k == "musetalk" else v["repo_url"]}
            for k, v in runner.BACKENDS.items()
        }
        with patch.object(runner, "BACKENDS", patched_backends):
            state = runner.run_install_worker(self.app, "musetalk", reuse_system_torch=True)
        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["phase"], "verifying")
        self.assertIn("entrypoint missing", state["last_error"])
        self.assertFalse((self.app / "data" / "runtime" / "musetalk" / "install.json").exists())

        st = call(self.env, "runtime_install_status", {"backend": "musetalk"})
        self.assertEqual(st["state"], "failed")

    def test_offline_worker_handles_pip_failure_and_timeout(self):
        local_repo = _make_local_git_repo(
            self.tmp / "pip_fail_repo",
            {"inference.py": "print('ok')\n", "requirements.txt": "nonexistent-pkg==0.0.1\n"},
        )
        patched_backends = {
            k: {**v, "repo_url": str(local_repo) if k == "liveportrait" else v["repo_url"]}
            for k, v in runner.BACKENDS.items()
        }
        real_step = runner._run_logged_step

        def fail_pip(cmd, **kwargs):
            if len(cmd) >= 4 and cmd[1:4] == ["-m", "pip", "install"]:
                raise RuntimeError("pip install exited with code 1")
            return real_step(cmd, **kwargs)

        with (
            patch.object(runner, "BACKENDS", patched_backends),
            patch.object(runner, "_probe_cuda_torch", return_value=False),
            patch.object(runner, "_run_logged_step", side_effect=fail_pip),
        ):
            state = runner.run_install_worker(self.app, "liveportrait", reuse_system_torch=True)
        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["phase"], "installing_requirements")
        self.assertIn("pip install exited with code 1", state["last_error"])
        self.assertFalse((self.app / "data" / "runtime" / "liveportrait" / "install.json").exists())

        # Verify bounded step timeout kills silent hung subprocess cleanly
        log_path = self.tmp / "timeout.log"
        with self.assertRaises(RuntimeError) as ctx:
            runner._run_logged_step(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=self.tmp,
                env=dict(os.environ),
                log_path=log_path,
                deadline=time.monotonic() + 0.4,
                on_tick=lambda: None,
                label="hung step",
            )
        self.assertIn("timeout", str(ctx.exception))

    def test_manifest_schemas_match_actual_tool_outputs(self):
        try:
            from agent_rocko.rocko_apps_contracts import load_manifest_file, validate_tool_arguments
        except ImportError:
            self.skipTest("agent_rocko.rocko_apps_contracts not installed in this python")
        root = Path(__file__).resolve().parents[1]
        m = load_manifest_file(root / "rocko-app.json")
        self.assertEqual(m.version, "0.3.5")
        self.assertEqual(len(m.tools), 13)

        # Validate live outputs against output_schema
        st_all = call(self.env, "runtime_install_status", {"backend": "all"})
        validate_tool_arguments(m.tool_by_name("runtime_install_status").output_schema, st_all)

        st_one = call(self.env, "runtime_install_status", {"backend": "musetalk"})
        validate_tool_arguments(m.tool_by_name("runtime_install_status").output_schema, st_one)

        lic_err = call(self.env, "runtime_install", {"backend": "liveportrait", "accept_license": False})
        validate_tool_arguments(m.tool_by_name("runtime_install").output_schema, lic_err)

        rm_res = call(self.env, "runtime_remove", {"backend": "musetalk"})
        validate_tool_arguments(m.tool_by_name("runtime_remove").output_schema, rm_res)

        rt_res = call(self.env, "runtime_status")
        validate_tool_arguments(m.tool_by_name("runtime_status").output_schema, rt_res)

    def test_background_spawn_live_status_409_conflict_and_remove(self):
        # Write a small fast worker script that simulates live phases & pauses briefly while holding PID alive
        script = self.tmp / "sim_worker.py"
        script.write_text(
            "import json, os, pathlib, sys, time\n"
            "app = pathlib.Path(sys.argv[1])\n"
            "backend = sys.argv[2]\n"
            "run_id = sys.argv[3]\n"
            "bdir = app / 'data' / 'runtime' / backend\n"
            "gate = bdir / 'release.gate'\n"
            "st_path = bdir / 'install_state.json'\n"
            "print('Sim worker phase: cloning', flush=True)\n"
            "wait_dl = time.monotonic() + 5.0\n"
            "st = {}\n"
            "while time.monotonic() < wait_dl:\n"
            "    if st_path.exists():\n"
            "        try:\n"
            "            cur = json.loads(st_path.read_text())\n"
            "            if cur.get('run_id') == run_id and cur.get('pid') == os.getpid():\n"
            "                st = cur\n"
            "                break\n"
            "        except Exception:\n"
            "            pass\n"
            "    time.sleep(0.02)\n"
            "st.update(pid=os.getpid(), state='installing', phase='cloning', run_id=run_id)\n"
            "st_path.write_text(json.dumps(st))\n"
            "deadline = time.monotonic() + 10.0\n"
            "while not gate.exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.05)\n"
            "(bdir / 'repo' / 'scripts').mkdir(parents=True, exist_ok=True)\n"
            "(bdir / 'repo' / 'scripts' / 'inference.py').write_text('pass')\n"
            "(bdir / 'venv' / 'bin').mkdir(parents=True, exist_ok=True)\n"
            "(bdir / 'venv' / 'bin' / 'python').write_text('#!/bin/sh\\n')\n"
            "(bdir / 'install.json').write_text(json.dumps({'backend': backend, 'schema_version': 1}))\n"
            "print('Sim worker phase: complete', flush=True)\n"
            "st.update(state='ready', phase='complete', log_tail=['Sim worker phase: complete'])\n"
            "st_path.write_text(json.dumps(st))\n",
            encoding="utf-8",
        )

        with patch.object(
            runner,
            "_build_worker_cmd",
            lambda app, backend, reuse, run_id: [sys.executable, "-u", str(script), str(app), backend, run_id],
        ):
            res = call(self.env, "runtime_install", {"backend": "musetalk", "accept_license": True})
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["state"], "installing")
            self.assertGreater(res["pid"], 0)

            try:
                # Wait briefly for worker to enter 'cloning' phase (generous bound under heavy CPU load)
                st = {}
                for _ in range(300):
                    st = call(self.env, "runtime_install_status", {"backend": "musetalk"})
                    if st.get("phase") == "cloning":
                        break
                    time.sleep(0.05)
                self.assertEqual(st["state"], "installing")
                self.assertEqual(st["phase"], "cloning")
                self.assertTrue(st["pid_alive"])
                self.assertTrue(any("cloning" in ln for ln in st["log_tail"]))

                # Concurrent install refused with 409
                dup = call(self.env, "runtime_install", {"backend": "musetalk", "accept_license": True})
                self.assertFalse(dup["ok"])
                self.assertEqual(dup["error"]["code"], "talk.conflict")
                self.assertEqual(dup["error"]["status"], 409)

                # Remove while installing refused with 409
                rm_busy = call(self.env, "runtime_remove", {"backend": "musetalk"})
                self.assertFalse(rm_busy["ok"])
                self.assertEqual(rm_busy["error"]["code"], "talk.conflict")
                self.assertEqual(rm_busy["error"]["status"], 409)

                # Release worker to complete
                (self.app / "data" / "runtime" / "musetalk" / "release.gate").write_text("go")
                for _ in range(200):
                    st = call(self.env, "runtime_install_status", {"backend": "musetalk"})
                    if st.get("state") == "ready" and not st.get("pid_alive"):
                        break
                    time.sleep(0.05)
                self.assertEqual(st["state"], "ready")
                self.assertFalse(st["pid_alive"])
                self.assertEqual(st["installed_path"], "data/runtime/musetalk")

                # Remove after completion succeeds cleanly
                rm_ok = call(self.env, "runtime_remove", {"backend": "musetalk"})
            finally:
                gate = self.app / "data" / "runtime" / "musetalk" / "release.gate"
                if gate.parent.is_dir():
                    gate.write_text("go")
                proc = runner._SPAWNED_PROCS.get(res.get("pid"))
                if proc is not None:
                    try:
                        proc.wait(timeout=15)
                    except Exception:
                        proc.kill()
            self.assertTrue(rm_ok["ok"], rm_ok)
            self.assertTrue(rm_ok["removed"])
            self.assertFalse((self.app / "data" / "runtime" / "musetalk").exists())

            st_after = call(self.env, "runtime_install_status", {"backend": "musetalk"})
            self.assertEqual(st_after["state"], "not_installed")

    def test_stale_dead_pid_reconciles_to_failed_and_allows_remove(self):
        bdir = self.app / "data" / "runtime" / "liveportrait"
        bdir.mkdir(parents=True, exist_ok=True)
        # Spawn and immediately wait on a short-lived process to get a guaranteed dead PID
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = p.pid
        p.wait()

        (bdir / "install_state.json").write_text(
            json.dumps({"backend": "liveportrait", "state": "installing", "phase": "cloning", "pid": dead_pid}),
            encoding="utf-8",
        )
        st = call(self.env, "runtime_install_status", {"backend": "liveportrait"})
        self.assertEqual(st["state"], "failed")
        self.assertFalse(st["pid_alive"])

        rm = call(self.env, "runtime_remove", {"backend": "liveportrait"})
        self.assertTrue(rm["ok"])
        self.assertTrue(rm["removed"])

    def test_active_render_blocks_runtime_remove_and_install_with_409(self):
        sid = save(self.env)["session_id"]
        c = sqlite3.connect(self.db, isolation_level=None)
        c.row_factory = sqlite3.Row
        rid = store.new_render(c, sid)
        try:
            rm = call(self.env, "runtime_remove", {"backend": "musetalk"})
            self.assertFalse(rm["ok"])
            self.assertEqual(rm["error"]["code"], "talk.conflict")
            self.assertEqual(rm["error"]["status"], 409)

            inst = call(self.env, "runtime_install", {"backend": "musetalk", "accept_license": True})
            self.assertFalse(inst["ok"])
            self.assertEqual(inst["error"]["code"], "talk.conflict")
            self.assertEqual(inst["error"]["status"], 409)
        finally:
            store.finish(c, rid, sid, True, "data/outputs/x.mp4", "0" * 64, 1)
            c.close()

        rm_after = call(self.env, "runtime_remove", {"backend": "musetalk"})
        self.assertTrue(rm_after["ok"])
        self.assertFalse(rm_after["removed"])

    def test_auto_discovery_and_execution_in_installed_per_backend_venvs(self):
        # Provision ONLY the new 1-click per-backend layouts (NO legacy data/runtime/venv or data/runtime/src)
        mt = self.app / "data" / "runtime" / "musetalk"
        (mt / "venv" / "bin").mkdir(parents=True)
        (mt / "venv" / "bin" / "python").write_bytes(b"mt-py")
        (mt / "repo" / "scripts").mkdir(parents=True)
        (mt / "repo" / "scripts" / "inference.py").write_bytes(b"mt-entry")
        (mt / "repo" / "models").mkdir(parents=True)
        (mt / "repo" / "models" / "unet.pth").write_bytes(b"weights")
        (mt / "install.json").write_text(json.dumps({"backend": "musetalk", "schema_version": 1}))

        lp = self.app / "data" / "runtime" / "liveportrait"
        (lp / "venv" / "bin").mkdir(parents=True)
        (lp / "venv" / "bin" / "python").write_bytes(b"lp-py")
        (lp / "repo").mkdir(parents=True)
        (lp / "repo" / "inference.py").write_bytes(b"lp-entry")
        for w in portrait.WEIGHTS:
            wp = lp / "repo" / "pretrained_weights" / w
            wp.parent.mkdir(parents=True, exist_ok=True)
            wp.write_bytes(b"lp-weight")
        (lp / "install.json").write_text(json.dumps({"backend": "liveportrait", "schema_version": 1}))

        # Verify runtime_status discovers both isolated venvs & repos
        rt = call(self.env, "runtime_status")
        self.assertTrue(rt["ok"])
        self.assertTrue(rt["ready"])
        self.assertEqual(rt["python_path"], "data/runtime/musetalk/venv/bin/python")
        self.assertEqual(rt["source_path"], "data/runtime/musetalk/repo")
        self.assertEqual(rt["install_state"], "ready")
        self.assertTrue(rt["liveportrait"]["ready"])
        self.assertEqual(rt["liveportrait"]["python_path"], "data/runtime/liveportrait/venv/bin/python")
        self.assertEqual(rt["liveportrait"]["source_path"], "data/runtime/liveportrait/repo")
        self.assertEqual(rt["liveportrait"]["install_state"], "ready")

        # Verify preflight for all 3 engines
        avatar = put(self.env, b"portrait-still", "png")
        driver = put(self.env, b"driving-motion", "mp4")
        audio = put(self.env, b"voice-speech", "wav")
        sid = save(self.env, avatar_ref=avatar, audio_ref=audio)["session_id"]

        self.assertTrue(call(self.env, "preflight", {"session_id": sid, "engine": "musetalk"})["ready"])
        self.assertTrue(
            call(self.env, "preflight", {"session_id": sid, "engine": "liveportrait", "driving_ref": driver})["ready"]
        )
        self.assertTrue(
            call(self.env, "preflight", {"session_id": sid, "engine": "combined", "driving_ref": driver})["ready"]
        )

        # Verify combined render executes Stage 1 in liveportrait venv/repo and Stage 2 in musetalk venv/repo
        spawned: list[tuple[list[str], str]] = []

        def fake_popen(cmd, **kwargs):
            spawned.append((list(cmd), str(kwargs["cwd"])))
            if len(spawned) == 1:
                av = Path(cmd[cmd.index("--source") + 1])
                dr = Path(cmd[cmd.index("--driving") + 1])
                out = Path(cmd[cmd.index("--output-dir") + 1])
                (out / f"{av.stem}--{dr.stem}.mp4").write_bytes(b"stage1-mp4")
            else:
                out = Path(cmd[cmd.index("--result_dir") + 1])
                (out / "final.mp4").write_bytes(b"stage2-mp4")
            return type("Done", (), {"poll": lambda self: 0, "returncode": 0})()

        with patch.object(runner.subprocess, "Popen", side_effect=fake_popen):
            res = call(
                self.env,
                "portrait_animate",
                {"session_id": sid, "engine": "combined", "mode": "render", "driving_ref": driver},
                gpu_lease_id="lease-1",
                gpu_device="cuda:0",
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(spawned), 2)
        self.assertEqual(spawned[0][0][0], str(lp / "venv" / "bin" / "python"))
        self.assertEqual(spawned[0][0][1], str(lp / "repo" / "inference.py"))
        self.assertEqual(spawned[0][1], str(lp / "repo"))
        self.assertEqual(spawned[1][0][0], str(mt / "venv" / "bin" / "python"))
        self.assertEqual(spawned[1][1], str(mt / "repo"))
        self.assertEqual(res["sha256"], hashlib.sha256(b"stage2-mp4").hexdigest())

        # Verify lipsync_render also executes inside musetalk venv/repo
        spawned.clear()
        with patch.object(runner.subprocess, "Popen", side_effect=fake_popen):
            # Adjust fake_popen: for single stage, create mp4 inside --result_dir
            def fake_mt_popen(cmd, **kwargs):
                spawned.append((list(cmd), str(kwargs["cwd"])))
                out = Path(cmd[cmd.index("--result_dir") + 1])
                (out / "mt.mp4").write_bytes(b"mt-only-mp4")
                return type("Done", (), {"poll": lambda self: 0, "returncode": 0})()

            with patch.object(runner.subprocess, "Popen", side_effect=fake_mt_popen):
                mt_res = call(self.env, "lipsync_render", {"session_id": sid}, gpu_lease_id="lease-2")
        self.assertTrue(mt_res["ok"], mt_res)
        self.assertEqual(spawned[0][0][0], str(mt / "venv" / "bin" / "python"))
        self.assertEqual(spawned[0][1], str(mt / "repo"))

    def test_manifest_and_ui_have_v030_talking_engines_panel(self):
        root = Path(__file__).resolve().parents[1]
        manifest = json.loads((root / "rocko-app.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "0.3.5")
        tool_names = {t["name"] for t in manifest["tools"]}
        self.assertTrue({"runtime_install", "runtime_install_status", "runtime_remove"}.issubset(tool_names))
        for t in manifest["tools"]:
            self.assertLessEqual(len(t["input_schema"].get("properties", {})), 32)
            self.assertLessEqual(len(t["output_schema"].get("properties", {})), 32)

        html = (root / "ui" / "index.html").read_text(encoding="utf-8")
        app_js = (root / "ui" / "app.js").read_text(encoding="utf-8")
        self.assertIn("Talking Engines (1-Click Install)", html)
        for token in (
            "lic-musetalk", "lic-liveportrait",
            "btn-install-musetalk", "btn-remove-musetalk",
            "btn-install-liveportrait", "btn-remove-liveportrait",
            "log-musetalk", "log-liveportrait",
        ):
            self.assertIn(token, html)
        for tool in ("runtime_install", "runtime_install_status", "runtime_remove"):
            self.assertIn(tool, app_js)


if __name__ == "__main__":
    unittest.main()
