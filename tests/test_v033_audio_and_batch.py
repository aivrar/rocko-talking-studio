"""Unit tests for Rocko Talking Studio v0.3.4 audio_inspect, batch_plan, strict CSP, and manifest contracts."""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
import wave

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT / "src"))
CORE_SRC = Path("E:/AgentRocko/src")
if CORE_SRC.is_dir() and str(CORE_SRC) not in sys.path:
    sys.path.insert(0, str(CORE_SRC))

import main  # noqa: E402
from test_backend import call, make_environment, put, save, state_rev  # noqa: E402


def _write_pcm_wav(
    path: Path,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
    sampwidth: int = 2,
    lead_silence_s: float = 0.2,
    tone_s: float = 1.0,
    trail_silence_s: float = 0.3,
    amplitude: float = 0.5,
    clip_samples: int = 0,
    freq_hz: float = 440.0,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lead_n = int(round(lead_silence_s * sample_rate))
    tone_n = int(round(tone_s * sample_rate))
    trail_n = int(round(trail_silence_s * sample_rate))
    total_n = lead_n + tone_n + trail_n

    def encode_sample(norm: float, force_clip: bool = False) -> bytes:
        if sampwidth == 1:
            if force_clip:
                return struct.pack("<B", 255)
            v = max(1, min(254, int(round(norm * 127.0)) + 128))
            return struct.pack("<B", v)
        if sampwidth == 2:
            if force_clip:
                return struct.pack("<h", 32767)
            v = max(-32767, min(32766, int(round(norm * 32767.0))))
            return struct.pack("<h", v)
        if sampwidth == 3:
            if force_clip:
                v = 8388607
            else:
                v = max(-8388607, min(8388606, int(round(norm * 8388607.0))))
            return int(v).to_bytes(3, "little", signed=True)
        if sampwidth == 4:
            if force_clip:
                return struct.pack("<i", 2147483647)
            v = max(-2147483647, min(2147483646, int(round(norm * 2147483647.0))))
            return struct.pack("<i", v)
        raise ValueError(f"Unsupported sampwidth {sampwidth}")

    frames = bytearray()
    clipped_left = clip_samples
    for i in range(total_n):
        if i < lead_n or i >= lead_n + tone_n:
            norm = 0.0
        else:
            t = (i - lead_n) / float(sample_rate)
            norm = amplitude * math.sin(2.0 * math.pi * freq_hz * t)
        for _ in range(channels):
            do_clip = clipped_left > 0 and lead_n <= i < lead_n + tone_n
            if do_clip:
                clipped_left -= 1
            frames.extend(encode_sample(norm, force_clip=do_clip))

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


class TalkingStudioV033Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(TemporaryDirectory(prefix="tmp_talk_v033_")))
        self.env = make_environment(self.tmp)
        self.app = self.env[0]
        self.ws = self.tmp / "workspace"
        self.ws.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # audio_inspect tests
    # ------------------------------------------------------------------
    def test_audio_inspect_ready_16bit_mono_via_inbox_and_session(self) -> None:
        wav_path = _write_pcm_wav(
            self.tmp / "clean.wav",
            sample_rate=16000,
            channels=1,
            sampwidth=2,
            lead_silence_s=0.25,
            tone_s=1.0,
            trail_silence_s=0.25,
            amplitude=0.5,
        )
        audio_ref = put(self.env, wav_path.read_bytes(), "wav")
        sid = save(self.env, name="Clean Take", audio_ref=audio_ref, fps=30)["session_id"]
        rev_before = state_rev(self.env)

        # Inspect directly via inbox audio_ref in read-only mode
        res = call(self.env, "audio_inspect", {"audio_ref": audio_ref}, read_only=True)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["source"], "inbox")
        self.assertEqual(res["sample_rate"], 16000)
        self.assertEqual(res["channels"], 1)
        self.assertEqual(res["bit_depth"], 16)
        self.assertAlmostEqual(res["duration_s"], 1.5, places=2)
        self.assertGreaterEqual(res["leading_silence_ms"], 240)
        self.assertLessEqual(res["leading_silence_ms"], 265)
        self.assertGreaterEqual(res["trailing_silence_ms"], 240)
        self.assertLessEqual(res["trailing_silence_ms"], 265)
        self.assertEqual(res["clipping_count"], 0)
        self.assertAlmostEqual(res["peak_dbfs"], -6.02, delta=0.15)
        self.assertLess(res["rms_dbfs"], -6.0)
        self.assertGreater(res["rms_dbfs"], -20.0)
        self.assertEqual(res["verdict"], "ready")
        self.assertTrue(res["ready_for_lipsync"])
        self.assertEqual(state_rev(self.env), rev_before)

        # Inspect via session_id inherits session fps (30)
        res_sess = call(self.env, "audio_inspect", {"session_id": sid}, read_only=True)
        self.assertTrue(res_sess["ok"], res_sess)
        self.assertEqual(res_sess["fps"], 30)
        self.assertEqual(res_sess["estimated_frames"], 45)
        self.assertEqual(res_sess["verdict"], "ready")

    def test_audio_inspect_supports_8_24_32_bit_clipping_stereo_and_fail_verdict(self) -> None:
        # 24-bit clean mono via workspace relative_path
        wav24 = _write_pcm_wav(
            self.ws / "takes" / "narration_24bit.wav",
            sample_rate=24000,
            channels=1,
            sampwidth=3,
            lead_silence_s=0.1,
            tone_s=0.8,
            trail_silence_s=0.1,
            amplitude=0.45,
        )
        res24 = call(
            self.env,
            "audio_inspect",
            {"relative_path": "takes/narration_24bit.wav"},
            workspace_dir=str(self.ws),
            read_only=True,
        )
        self.assertTrue(res24["ok"], res24)
        self.assertEqual(res24["source"], "workspace")
        self.assertEqual(res24["bit_depth"], 24)
        self.assertEqual(res24["verdict"], "ready")
        self.assertEqual(res24["bytes"], wav24.stat().st_size)

        # 32-bit clipped stereo -> warning verdict with exact clipping count
        _write_pcm_wav(
            self.ws / "takes" / "hot_stereo_32bit.wav",
            sample_rate=48000,
            channels=2,
            sampwidth=4,
            lead_silence_s=0.05,
            tone_s=0.6,
            trail_silence_s=0.05,
            amplitude=0.6,
            clip_samples=12,
        )
        res32 = call(
            self.env,
            "audio_inspect",
            {"relative_path": "takes/hot_stereo_32bit.wav"},
            workspace_dir=str(self.ws),
        )
        self.assertTrue(res32["ok"], res32)
        self.assertEqual(res32["bit_depth"], 32)
        self.assertEqual(res32["channels"], 2)
        self.assertEqual(res32["clipping_count"], 12)
        self.assertEqual(res32["verdict"], "warning")
        self.assertTrue(res32["ready_for_lipsync"])

        # 8-bit silent take -> fail verdict
        _write_pcm_wav(
            self.ws / "takes" / "silent_8bit.wav",
            sample_rate=16000,
            channels=1,
            sampwidth=1,
            lead_silence_s=0.5,
            tone_s=0.0,
            trail_silence_s=0.0,
            amplitude=0.0,
        )
        res_silent = call(
            self.env,
            "audio_inspect",
            {"relative_path": "takes/silent_8bit.wav"},
            workspace_dir=str(self.ws),
        )
        self.assertTrue(res_silent["ok"], res_silent)
        self.assertEqual(res_silent["bit_depth"], 8)
        self.assertEqual(res_silent["verdict"], "fail")
        self.assertFalse(res_silent["ready_for_lipsync"])

    def test_audio_inspect_strictly_blocks_c_drive_traversal_and_symlinks(self) -> None:
        for bad_rel in (
            "C:\\Windows\\Media\\chimes.wav",
            "c:/Users/test/voice.wav",
            "/mnt/c/Users/test/voice.wav",
            "/etc/passwd.wav",
            "../outside.wav",
            "takes/../../escape.wav",
            "takes\\backslash.wav",
            ".git/config.wav",
            ".env.wav",
            "CON.wav",
            "take.txt:stream.wav",
            ".git. /take.wav",
            "takes/C:voice.wav",
        ):
            r = call(
                self.env,
                "audio_inspect",
                {"relative_path": bad_rel},
                workspace_dir=str(self.ws),
            )
            self.assertFalse(r["ok"], bad_rel)
            self.assertEqual(r["error"]["code"], "talk.unsafe_path", bad_rel)

        # Workspace dir itself on C: is rejected
        r_cws = call(
            self.env,
            "audio_inspect",
            {"relative_path": "voice.wav"},
            workspace_dir="C:\\Users\\test",
        )
        self.assertFalse(r_cws["ok"])
        self.assertEqual(r_cws["error"]["code"], "talk.unsafe_path")

        # Symlink escape check (skip symlink creation only on unprivileged Windows)
        outside_wav = _write_pcm_wav(self.tmp / "outside.wav")
        link_wav = self.ws / "linked.wav"
        try:
            link_wav.symlink_to(outside_wav)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
        else:
            r_sym = call(
                self.env,
                "audio_inspect",
                {"relative_path": "linked.wav"},
                workspace_dir=str(self.ws),
            )
            self.assertFalse(r_sym["ok"])
            self.assertEqual(r_sym["error"]["code"], "talk.unsafe_path")

    # ------------------------------------------------------------------
    # batch_plan tests
    # ------------------------------------------------------------------
    def test_batch_plan_parses_script_tags_saves_lists_gets_syncs_and_deletes(self) -> None:
        sid = save(self.env, name="Launch Video", script="Initial line", fps=25)["session_id"]
        script = (
            "# Intro section\n"
            "[warm] [medium_closeup] Welcome back to Agent Rocko!\n"
            "HOST (serious, closeup): Every local render stays strictly off C:.\n"
            "Ready to try the new ecosystem?\n"
            "[excited|wide_bust] Let's dive right in!\n"
        )
        res = call(
            self.env,
            "batch_plan",
            {
                "action": "create",
                "session_id": sid,
                "name": "Launch Cutdown",
                "script": script,
                "wpm": 150,
                "fps": 30,
                "default_framing": "medium",
                "pause_between_shots_s": 0.5,
                "sync_to_session": True,
                "expected_revision": 1,
            },
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["session_revision"], 2)
        plan = res["plan"]
        self.assertEqual(plan["shot_count"], 4)
        self.assertEqual(plan["fps"], 30)
        self.assertEqual(plan["wpm"], 150)
        self.assertGreater(plan["total_words"], 20)
        self.assertGreater(plan["total_duration_s"], 5.0)

        shots = plan["shots"]
        self.assertEqual(shots[0]["emotion"], "warm")
        self.assertEqual(shots[0]["framing"], "medium_closeup")
        self.assertEqual(shots[0]["bbox_shift"], 0)
        self.assertEqual(shots[1]["speaker"], "HOST")
        self.assertEqual(shots[1]["emotion"], "serious")
        self.assertEqual(shots[1]["framing"], "closeup")
        self.assertEqual(shots[1]["bbox_shift"], 4)
        self.assertEqual(shots[2]["emotion"], "curious")
        self.assertEqual(shots[2]["framing"], "medium")
        self.assertEqual(shots[2]["bbox_shift"], -4)
        self.assertEqual(shots[3]["emotion"], "excited")
        self.assertEqual(shots[3]["framing"], "wide_bust")
        self.assertEqual(shots[3]["bbox_shift"], -8)
        self.assertGreater(shots[1]["start_s"], shots[0]["end_s"])

        # Session was synced atomically to rev 2
        sess = call(self.env, "session_get", {"session_id": sid})["session"]
        self.assertEqual(sess["revision"], 2)
        self.assertEqual(sess["fps"], 30)
        self.assertIn("Welcome back", sess["script"])

        # Stale expected_revision returns talk.revision_conflict
        conflict = call(
            self.env,
            "batch_plan",
            {
                "action": "create",
                "session_id": sid,
                "script": "One more line",
                "expected_revision": 1,
            },
        )
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["error"]["code"], "talk.revision_conflict")
        self.assertEqual(conflict["error"]["current_revision"], 2)

        # Read-only mode allows list & get, blocks create & delete
        listed = call(self.env, "batch_plan", {"action": "list"}, read_only=True)
        self.assertTrue(listed["ok"])
        self.assertEqual(len(listed["plans"]), 1)
        self.assertEqual(listed["plans"][0]["id"], res["plan_id"])

        fetched = call(self.env, "batch_plan", {"action": "get", "plan_id": res["plan_id"]}, read_only=True)
        self.assertTrue(fetched["ok"])
        self.assertEqual(fetched["plan"]["shot_count"], 4)

        ro_create = call(self.env, "batch_plan", {"action": "create", "script": "Hi"}, read_only=True)
        self.assertEqual(ro_create["error"]["code"], "talk.read_only")
        ro_del = call(self.env, "batch_plan", {"action": "delete", "plan_id": res["plan_id"]}, read_only=True)
        self.assertEqual(ro_del["error"]["code"], "talk.read_only")

        # Delete works when writable
        deleted = call(self.env, "batch_plan", {"action": "delete", "plan_id": res["plan_id"]})
        self.assertTrue(deleted["ok"] and deleted["deleted"])
        self.assertEqual(call(self.env, "batch_plan", {"action": "list"})["plans"], [])

    def test_empty_pcm_and_corrupt_headers(self):
        path = self.ws / "take.wav"
        def inspect():
            return call(self.env, "audio_inspect", {"relative_path": path.name}, workspace_dir=str(self.ws))

        _write_pcm_wav(path, lead_silence_s=0, tone_s=0, trail_silence_s=0)
        empty = inspect()
        self.assertEqual((empty["verdict"], empty["duration_s"]), ("fail", 0))
        pcm = _write_pcm_wav(path).read_bytes()
        for bad in (pcm[:-2], pcm[:44], pcm[:20] + b"\x03\0" + pcm[22:],
                    pcm[:34] + b"\x0c\0" + pcm[36:], b"RIFF\x04\0\0\0WAVEJUNK"):
            with self.subTest(size=len(bad), fmt=bad[20:36]):
                path.write_bytes(bad)
                self.assertEqual(inspect().get("error", {}).get("code"), "talk.invalid_audio")

    def test_unicode_batch_create_and_get_fit_budget(self):
        script = "\n".join(["\U0001f399" * 186] * 64)
        created = call(self.env, "batch_plan", {"script": script})
        self.assertTrue(created["ok"], created)
        fetched = call(self.env, "batch_plan", {"action": "get", "plan_id": created["plan_id"]})
        for result in (created, fetched):
            self.assertLess(len(json.dumps(result)), 36000)
            self.assertEqual(len(result["plan"]["shots"]), 64)
            self.assertTrue(all(s["text"].endswith("…") for s in result["plan"]["shots"]))

    def test_invalid_batch_inputs_do_not_write(self):
        sid = save(self.env)["session_id"]
        before = state_rev(self.env)
        for args in ({"session_id": sid, "sync_to_session": True, "script": "x" * 5001},
                     {"sync_to_session": True}, {"expected_revision": 1},
                     {"default_framing": []}, {"default_emotion": {}}, {"pause_between_shots_s": 10**400}):
            result = call(self.env, "batch_plan", {"script": "hi", **args})
            self.assertEqual(result.get("error", {}).get("code"), "talk.invalid_argument", args)
            self.assertEqual(state_rev(self.env), before)
        result = call(self.env, "audio_inspect", {"relative_path": "take.wav", "silence_threshold_dbfs": 10**400})
        self.assertEqual(result["error"]["code"], "talk.invalid_argument")

    def test_batch_sync_updates_only_the_originating_session_form(self):
        if not shutil.which("node"):
            self.skipTest("node not installed in this environment")
        js = (APP_ROOT / "ui/app.js").read_text(encoding="utf-8")
        handler = js[js.index("$('btn-bp-create')?.addEventListener"):js.index("$('btn-new').addEventListener")]
        harness = """
const assert = require('node:assert/strict');
let click, selected = null, calls = 0, duringSave = () => {};
const fields = {};
const $ = id => fields[id] ??= {value: '', addEventListener: (_, fn) => click = fn};
const banner = () => {}, refresh = () => {}, renderActiveBatchPlan = () => {};
const runBusy = async (fn) => fn();
const api = async () => { calls++; duringSave(); return {session_revision: 2, plan: {}}; };
$('bp-sync').checked = true;
$('bp-script').value = 'new';
$('bp-fps').value = '30';
""" + handler + """
(async () => {
  await click();
  assert.equal(calls, 0);
  selected = {id: 'a', revision: 1};
  await click();
  assert.equal(selected.revision, 2);
  assert.equal($('s-script').value, 'new');
  assert.equal($('s-fps').value, '30');
  duringSave = () => { selected = {id: 'b', revision: 7}; $('s-script').value = 'other'; };
  await click();
  assert.equal(selected.revision, 7);
  assert.equal($('s-script').value, 'other');
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        subprocess.run(["node"], input=harness, text=True, encoding="utf-8", check=True)

    def test_batch_plan_64_shots_fits_36000b_stdout_budget(self) -> None:
        long_script = "\n".join(
            f"[confident] [closeup] Shot number {i}: speaking clearly for lip-sync verification with stable framing."
            for i in range(1, 65)
        )
        res = call(self.env, "batch_plan", {"action": "create", "name": "Max 64", "script": long_script})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["plan"]["shot_count"], 64)
        encoded_size = len(json.dumps(res).encode("utf-8"))
        self.assertLess(encoded_size, 36_000, f"batch_plan response too large: {encoded_size}B")

        # 65 shots cleanly rejected
        too_many = "\n".join(f"Line {i}" for i in range(65))
        err = call(self.env, "batch_plan", {"action": "create", "script": too_many})
        self.assertFalse(err["ok"])
        self.assertEqual(err["error"]["code"], "talk.invalid_argument")

    def test_wave10_batch_plan_preserves_full_untruncated_text_and_strict_speaker_prefixes(self) -> None:
        # Opus R3-#2: long spoken lines > 220 chars must NEVER be silently chopped at 220 chars!
        long_line = (
            "Remember: always save your work before exporting a lip-sync render so every phoneme frame "
            "aligns cleanly across MuseTalk and LivePortrait pipelines, and keep every intermediate "
            "cache, model checkpoint, and rendered MP4 strictly on your portable off-C: drive for "
            "deterministic recovery across restarts and future updates."
        )
        self.assertGreater(len(long_line), 300)
        res_long = call(self.env, "batch_plan", {"action": "create", "script": long_line})
        self.assertTrue(res_long["ok"], res_long)
        shot0 = res_long["plan"]["shots"][0]
        # Both untruncated AND "Remember:" is NOT stripped as a speaker label!
        self.assertEqual(shot0["speaker"], "")
        self.assertEqual(shot0["text"], long_line)

        # Persisted plan retrieved via get also retains full untruncated text
        fetched = call(self.env, "batch_plan", {"action": "get", "plan_id": res_long["plan_id"]})
        self.assertTrue(fetched["ok"], fetched)
        self.assertEqual(fetched["plan"]["shots"][0]["text"], long_line)

        # Opus R3-#10: speaker prefix rules — ALL-CAPS, parenthetical tag, or repeated speaker only
        script = "\n".join([
            "Remember: always save your work.",
            "Note: keep every cache off C:.",
            "HOST: Welcome to the Wave 10 release showcase!",
            "Jane (warm, closeup): Thanks for joining us today.",
            "Alex: First line from a repeated speaker.",
            "Alex: Second line confirms Alex is a speaker label.",
        ])
        res = call(self.env, "batch_plan", {"action": "create", "script": script})
        self.assertTrue(res["ok"], res)
        shots = res["plan"]["shots"]
        self.assertEqual(len(shots), 6)

        self.assertEqual(shots[0]["speaker"], "")
        self.assertEqual(shots[0]["text"], "Remember: always save your work.")
        self.assertEqual(shots[1]["speaker"], "")
        self.assertEqual(shots[1]["text"], "Note: keep every cache off C:.")
        self.assertEqual(shots[2]["speaker"], "HOST")
        self.assertEqual(shots[2]["text"], "Welcome to the Wave 10 release showcase!")
        self.assertEqual(shots[3]["speaker"], "Jane")
        self.assertEqual(shots[3]["emotion"], "warm")
        self.assertEqual(shots[3]["framing"], "closeup")
        self.assertEqual(shots[3]["text"], "Thanks for joining us today.")
        self.assertEqual(shots[4]["speaker"], "Alex")
        self.assertEqual(shots[4]["text"], "First line from a repeated speaker.")
        self.assertEqual(shots[5]["speaker"], "Alex")
        self.assertEqual(shots[5]["text"], "Second line confirms Alex is a speaker label.")

    # ------------------------------------------------------------------
    # Contract, Secret Scan, Strict CSP, JS syntax & SKILL.md checks
    # ------------------------------------------------------------------
    def test_manifest_contracts_secrets_and_new_tool_schemas(self) -> None:
        manifest_path = APP_ROOT / "rocko-app.json"
        self.assertLess(manifest_path.stat().st_size, 65_536)
        raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(raw_manifest["app_id"], "rocko-talking-studio")
        self.assertEqual(raw_manifest["version"], "1.0.0")
        self.assertEqual(len(raw_manifest["tools"]), 22)
        self.assertIn("workspace.read", raw_manifest["permissions"])

        try:
            from agent_rocko.rocko_apps_contracts import (
                collect_distributable_files,
                load_manifest_file,
                scan_distributable_files_for_secrets,
                validate_tool_arguments,
            )
        except ImportError:
            tools_by_name = {t["name"]: t for t in raw_manifest["tools"]}
            self.assertIn("audio_inspect", tools_by_name)
            self.assertIn("batch_plan", tools_by_name)
            self.assertEqual(tools_by_name["audio_inspect"]["permissions"], ["data.read", "workspace.read"])
            self.assertEqual(tools_by_name["batch_plan"]["permissions"], ["data.read", "data.write"])
            secret_re = re.compile(
                r"(?:ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|BEGIN (?:RSA |EC )?PRIVATE KEY)"
            )
            for rel in ("rocko-app.json", "ui/index.html", "ui/app.js", "src/main.py", "src/studio_tools.py"):
                self.assertIsNone(secret_re.search((APP_ROOT / rel).read_text(encoding="utf-8")), rel)
            return

        m = load_manifest_file(manifest_path, expected_app_id="rocko-talking-studio")
        self.assertEqual(m.version, "1.0.0")
        self.assertEqual(len(m.tools), 22)
        self.assertIn("workspace.read", m.permissions)

        ai_tool = m.tool_by_name("audio_inspect")
        bp_tool = m.tool_by_name("batch_plan")
        self.assertIsNotNone(ai_tool)
        self.assertIsNotNone(bp_tool)
        self.assertEqual(ai_tool.permissions, ("data.read", "workspace.read"))
        self.assertTrue(ai_tool.read_only)
        self.assertEqual(bp_tool.permissions, ("data.read", "data.write"))

        # Validate real outputs against closed output schemas
        _write_pcm_wav(self.ws / "check.wav")
        ai_out = call(self.env, "audio_inspect", {"relative_path": "check.wav"}, workspace_dir=str(self.ws))
        validate_tool_arguments(ai_tool.output_schema, ai_out)

        bp_out = call(self.env, "batch_plan", {"action": "create", "script": "[happy] Hello world!"})
        validate_tool_arguments(bp_tool.output_schema, bp_out)

        bp_list = call(self.env, "batch_plan", {"action": "list"})
        validate_tool_arguments(bp_tool.output_schema, bp_list)

        files = collect_distributable_files(APP_ROOT)
        findings = scan_distributable_files_for_secrets(files)
        self.assertEqual(findings, [], f"Secret scan findings: {findings}")

    def test_strict_csp_zero_inline_js_styles_and_skill_matrix(self) -> None:
        html = (APP_ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        app_js = (APP_ROOT / "ui" / "app.js").read_text(encoding="utf-8")
        skill_md = (APP_ROOT / "docs" / "SKILL.md").read_text(encoding="utf-8")

        self.assertIn('http-equiv="Content-Security-Policy"', html)
        self.assertIn("default-src 'none'", html)
        self.assertIn("script-src 'self'", html)
        self.assertIn("style-src 'self'", html)
        self.assertNotIn("unsafe-inline", html)
        self.assertNotIn("unsafe-eval", html)
        self.assertIsNone(re.search(r"<style\b", html, re.I), "Inline <style> tag found in ui/index.html")
        self.assertIsNone(re.search(r"\bstyle\s*=", html, re.I), "Inline style= attribute found in ui/index.html")
        self.assertIsNone(re.search(r"\bon[a-z]+\s*=", html, re.I), "Inline event handler found in ui/index.html")
        self.assertIsNone(
            re.search(r"<script\b(?![^>]*\bsrc=)[^>]*>", html, re.I),
            "Inline <script> tag found in ui/index.html",
        )
        self.assertNotIn(".style.", app_js)
        self.assertIn("audio_inspect", app_js)
        self.assertIn("batch_plan", app_js)
        self.assertIn("Audio Pre-Check &amp; Script Batch Planner", html)

        # Verify node --check passes on all UI JS files (when node is available)
        if shutil.which("node"):
            for js_file in sorted((APP_ROOT / "ui").glob("*.js")):
                proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, f"node --check failed for {js_file.name}: {proc.stderr}")

        # Verify SKILL.md contains complete Tool Side-Effect Matrix for all 13 tools
        self.assertIn("Tool Side-Effect Matrix", skill_md)
        for tname in main.TOOLS:
            self.assertIn(f"`{tname}`", skill_md)


if __name__ == "__main__":
    unittest.main()
