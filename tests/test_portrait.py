import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import portrait
import runner
from test_backend import call, make_environment, put, save, state_rev


class PortraitTests(unittest.TestCase):
    def setUp(self):
        self.env = make_environment(Path(self.enterContext(TemporaryDirectory())))
        self.app = self.env[0]
        self.runtime = self.app / "data" / "runtime"
        self.avatar = put(self.env, b"still", "png")
        self.driver = put(self.env, b"motion", "mp4")
        self.audio = put(self.env, b"speech", "wav")
        self.sid = save(self.env, avatar_ref=self.avatar, audio_ref=self.audio)["session_id"]
        self.options = {"session_id": self.sid, "driving_ref": self.driver}

    def provision_liveportrait(self):
        files = ["venv/bin/python", "liveportrait/inference.py"]
        files += ["liveportrait/pretrained_weights/" + name for name in portrait.WEIGHTS]
        for name in files:
            path = self.runtime / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"runtime fixture")

    def provision_musetalk(self):
        for name in ("src/scripts/inference.py", "src/models/checkpoint"):
            path = self.runtime / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"runtime fixture")

    def test_plan_probes_optional_runtime_without_writes(self):
        status = call(self.env, "runtime_status", read_only=True)
        self.assertFalse(status["liveportrait"]["ready"])
        self.assertEqual(status["liveportrait"]["license"], "MIT")
        self.assertIn("data/runtime/liveportrait/inference.py", status["liveportrait"]["missing"])
        rev = state_rev(self.env)
        plan = call(self.env, "portrait_animate", self.options, read_only=True)
        self.assertTrue(plan["ok"])
        self.assertFalse(plan["ready"])
        self.assertEqual(plan["plan"]["stages"], ["liveportrait"])
        self.assertEqual(state_rev(self.env), rev)
        self.assertFalse(self.runtime.exists())

    def test_engine_preflight_separates_dependencies(self):
        self.provision_liveportrait()
        empty_audio_id = save(self.env, avatar_ref=self.avatar)["session_id"]
        opts = {**self.options, "session_id": empty_audio_id, "engine": "liveportrait"}
        self.assertTrue(call(self.env, "preflight", opts)["ready"])
        self.assertFalse(call(self.env, "preflight", {"session_id": empty_audio_id})["ready"])
        combined = call(self.env, "portrait_animate", {**opts, "engine": "combined"})
        self.assertFalse(combined["ready"])
        self.assertIn("Speech audio is not set", [issue["message"] for issue in combined["issues"]])
        self.assertEqual(combined["plan"]["stages"], ["liveportrait", "musetalk"])

    def test_rejects_invalid_motion_and_driver_and_requires_gpu(self):
        self.provision_liveportrait()
        for motion in ({"region": "face"}, {"strength": float("inf")}, {"lip_retargeting": 1}):
            result = call(self.env, "portrait_animate", {**self.options, "motion": motion})
            self.assertEqual(result["error"]["code"], "talk.invalid_argument")
        bad = {**self.options, "driving_ref": put(self.env, b"motion template", "pkl"), "engine": "liveportrait"}
        result = call(self.env, "preflight", bad)
        self.assertFalse(result["ready"])
        self.assertIn("Driving video must use", result["issues"][0]["message"])
        render = {**self.options, "mode": "render"}
        self.assertEqual(call(self.env, "portrait_animate", render)["error"]["code"], "talk.gpu_required")
        self.assertEqual(call(self.env, "portrait_animate", render, read_only=True)["error"]["code"], "talk.read_only")
        self.assertEqual(call(self.env, "render_list")["renders"], [])

    def test_real_dispatch_constructs_both_stage_commands(self):
        self.provision_liveportrait()
        self.provision_musetalk()
        spawned = []

        def fake_popen(cmd, **kwargs):
            spawned.append((cmd, kwargs))
            if len(spawned) == 1:
                avatar = Path(cmd[cmd.index("--source") + 1])
                driver = Path(cmd[cmd.index("--driving") + 1])
                out = Path(cmd[cmd.index("--output-dir") + 1])
                stem = f"{avatar.stem}--{driver.stem}"
                (out / (stem + ".mp4")).write_bytes(b"portrait video")
                (out / (stem + "_concat.mp4")).write_bytes(b"comparison")
            else:
                cfg = Path(cmd[cmd.index("--inference_config") + 1])
                task = json.loads(cfg.read_text())["task_0"]
                self.assertEqual(Path(task["video_path"]).read_bytes(), b"portrait video")
                self.assertEqual(Path(task["audio_path"]).read_bytes(), b"speech")
                out = Path(cmd[cmd.index("--result_dir") + 1])
                (out / "final.mp4").write_bytes(b"lip-sync video")
            return type("Finished", (), {"poll": lambda self: 0, "returncode": 0})()

        args = {**self.options, "mode": "render", "engine": "combined",
                "motion": {"region": "eyes", "strength": 1.3, "eye_retargeting": True}}
        with patch.object(runner.subprocess, "Popen", side_effect=fake_popen):
            result = call(self.env, "portrait_animate", args, gpu_lease_id="lease", gpu_device="cuda:2")
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(spawned), 2)
        live_cmd, live_ctx = spawned[0]
        self.assertEqual(live_cmd[:2], [str(self.runtime / "venv/bin/python"),
                                        str(self.runtime / "liveportrait/inference.py")])
        self.assertIn("--flag-eye-retargeting", live_cmd)
        self.assertEqual(live_cmd[live_cmd.index("--animation-region") + 1], "eyes")
        self.assertEqual(live_ctx["env"]["CUDA_VISIBLE_DEVICES"], "2")
        self.assertEqual(live_ctx["env"]["HF_HUB_OFFLINE"], "1")
        self.assertEqual(spawned[1][1]["env"]["TORCH_HOME"], live_ctx["env"]["TORCH_HOME"])
        self.assertEqual(result["sha256"], hashlib.sha256(b"lip-sync video").hexdigest())
        self.assertEqual((self.app / result["relative_path"]).read_bytes(), b"lip-sync video")
        self.assertEqual(call(self.env, "render_list")["renders"][0]["status"], "done")
        self.assertFalse((self.app / "data" / "work" / result["render_id"]).exists())

    def test_failed_liveportrait_is_recorded_without_output(self):
        self.provision_liveportrait()
        failed = type("Failed", (), {"poll": lambda self: 3, "returncode": 3})()
        with patch.object(runner.subprocess, "Popen", return_value=failed):
            result = call(self.env, "portrait_animate", {**self.options, "mode": "render"}, gpu_lease_id="lease")
        self.assertEqual(result["error"]["code"], "talk.render_failed")
        self.assertEqual(call(self.env, "render_list")["renders"][0]["status"], "failed")
        self.assertEqual(list((self.app / "data" / "outputs").iterdir()), [])
