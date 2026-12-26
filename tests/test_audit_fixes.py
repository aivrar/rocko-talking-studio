"""Regression test for TALK-1 (strip cuda: prefix from CUDA_VISIBLE_DEVICES)."""
from __future__ import annotations

import sys
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import runner


class AuditTests(unittest.TestCase):
    def setUp(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        self.tmp_path = tmp_path

    def test_talk1_strips_cuda_prefix_for_cuda_visible_devices(self) -> None:
        tmp_path = self.tmp_path
        rt = tmp_path / "data" / "runtime"
        (rt / "venv" / "bin").mkdir(parents=True)
        (rt / "venv" / "Scripts").mkdir(parents=True)
        (rt / "src" / "scripts").mkdir(parents=True)
        (rt / "src" / "models").mkdir(parents=True)
        (rt / "venv" / "bin" / "python").write_text("", encoding="utf-8")
        (rt / "venv" / "Scripts" / "python.exe").write_text("", encoding="utf-8")
        (rt / "src" / "scripts" / "inference.py").write_text("", encoding="utf-8")
        (rt / "src" / "models" / "w.bin").write_bytes(b"1")

        captured: dict[str, object] = {}

        class _FakeProc:
            returncode = 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        def _fake_popen(cmd, **kwargs):
            captured["env"] = dict(kwargs["env"])
            out_dir = Path(cmd[cmd.index("--result_dir") + 1])
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "out.mp4").write_bytes(b"MP4")
            return _FakeProc()

        self.enterContext(patch.object(runner.subprocess, "Popen", _fake_popen))
        avatar = tmp_path / "a.png"
        audio = tmp_path / "a.wav"
        avatar.write_bytes(b"1")
        audio.write_bytes(b"1")

        out = runner.render(tmp_path, avatar, audio, 0, 25, "r1", "cuda:0", lambda *_: None)
        assert out.name == "out.mp4"
        assert captured["env"]["CUDA_VISIBLE_DEVICES"] == "0"
