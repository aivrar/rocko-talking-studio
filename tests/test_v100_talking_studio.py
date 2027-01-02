"""Wave 1 v1.0.0 contract, GPU-lease, consent, multi-speaker FFmpeg E2E, turn cache, critic & Media Bus tests."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT / "src"))
CORE_SRC = Path("E:/AgentRocko/src")
if CORE_SRC.is_dir() and str(CORE_SRC) not in sys.path:
    sys.path.insert(0, str(CORE_SRC))

import engines  # noqa: E402
import main  # noqa: E402
import rocko_ffmpeg  # noqa: E402
import rocko_media  # noqa: E402
import rocko_otio  # noqa: E402
import runner  # noqa: E402

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _make_host_db(tmp: Path, *, journal_mode: str = "DELETE") -> tuple[Path, Path, Path]:
    app = tmp / "rocko-talking-studio"
    ws = tmp / "workspaces"
    (app / "data").mkdir(parents=True, exist_ok=True)
    ws.mkdir(parents=True, exist_ok=True)
    db = app / "data" / "app.sqlite3"
    c = sqlite3.connect(db)
    c.execute(f"PRAGMA journal_mode={journal_mode}")
    c.executescript(
        "CREATE TABLE app_state("
        "id INTEGER PRIMARY KEY,"
        "state_json TEXT NOT NULL DEFAULT '{}',"
        "state_revision INTEGER NOT NULL DEFAULT 0,"
        "updated_at_ns INTEGER NOT NULL DEFAULT 0,"
        "last_actor_kind TEXT NOT NULL DEFAULT 'agent',"
        "last_actor_id TEXT NOT NULL DEFAULT 'a-1',"
        "last_actor_label TEXT NOT NULL DEFAULT 'Rocko',"
        "last_tool TEXT NOT NULL DEFAULT 'init'"
        ");"
        "INSERT INTO app_state VALUES(1,'{\"host\":\"keep\"}',10,123456,'agent','a-1','Rocko','init');"
    )
    c.commit()
    c.close()
    return app, db, ws


def _invoke(app: Path, db: Path, ws: Path, tool: str, args: dict | None = None, **ctx_overrides):
    ctx = {
        "app_id": "rocko-talking-studio",
        "db_path": str(db),
        "workspace_dir": str(ws),
        "allowed_roots": [str(ws)],
        "read_only": False,
        "job_id": None,
        "gpu_device": "cuda:0",
        "gpu_lease_id": None,
        "report_progress": lambda p, m: None,
    }
    ctx.update(ctx_overrides)
    return main.invoke(tool, args or {}, ctx)


class TalkingStudioV100ContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory(prefix="tmp_talk_v100_")
        self.tmp = Path(self._tmp.name)
        self.app, self.db, self.ws = _make_host_db(self.tmp, journal_mode="DELETE")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # 1. Shared modules byte-identical + manifest contracts <= 60,000 B
    # ------------------------------------------------------------------
    def test_vendored_shared_modules_and_manifest_contract(self) -> None:
        shared_dir = APP_ROOT.parent / "_shared"
        for mod in (
            "rocko_media.py",
            "rocko_ffmpeg.py",
            "rocko_otio.py",
            "rocko_packs_core.py",
            "rocko_critic.py",
        ):
            dst = APP_ROOT / "src" / mod
            self.assertTrue(dst.is_file(), f"Missing vendored module: {mod}")
            if (shared_dir / mod).is_file():
                self.assertEqual(
                    hashlib.sha256(dst.read_bytes()).hexdigest(),
                    hashlib.sha256((shared_dir / mod).read_bytes()).hexdigest(),
                    f"Vendored {mod} diverged from _shared!",
                )

        mpath = APP_ROOT / "rocko-app.json"
        raw = mpath.read_bytes()
        self.assertLessEqual(len(raw), 60_000, f"Manifest exceeds 60 KB: {len(raw)}")
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["version"], "1.0.0")
        self.assertEqual(data["python"]["requirements"], [])
        self.assertIs(data["resources"]["gpu"], False)
        self.assertEqual(len(data["tools"]), 22)

        try:
            from agent_rocko.rocko_apps_contracts import parse_strict_json_bytes, validate_manifest_dict
            parsed = parse_strict_json_bytes(raw)
            m = validate_manifest_dict(parsed, expected_app_id="rocko-talking-studio")
            self.assertEqual(len(m.tools), 22)
        except ImportError:
            pass

    # ------------------------------------------------------------------
    # 2. CRITICAL GPU LEASE BUG FIX: never overwrite leased UUID with "0"
    # ------------------------------------------------------------------
    def test_gpu_lease_uuid_is_preserved_and_never_overwritten_with_zero(self) -> None:
        leased_uuid = "GPU-9f8e7d6c-5b4a-3210-fedc-ba9876543210"
        # Case A: inherited CUDA_VISIBLE_DEVICES=GPU-... + logical gpu_device="cuda:0"
        with patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": leased_uuid}, clear=False):
            os.environ.pop("ROCKO_APP_GPU_UUID", None)
            self.assertEqual(runner.resolve_cuda_visible_devices("cuda:0", None), leased_uuid)
            self.assertEqual(runner.resolve_cuda_visible_devices("0", None), leased_uuid)
            self.assertEqual(runner.resolve_cuda_visible_devices("2", None), leased_uuid)

        # Case B: explicit ctx["gpu_uuid"] overrides logical cuda:0 even if env has something else
        with patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "0"}, clear=False):
            self.assertEqual(runner.resolve_cuda_visible_devices("cuda:0", leased_uuid), leased_uuid)

        # Case C: end-to-end run_engine subprocess receives exact leased UUID in CUDA_VISIBLE_DEVICES
        rt = self.app / "data" / "runtime"
        (rt / "venv" / "bin").mkdir(parents=True)
        (rt / "venv" / "Scripts").mkdir(parents=True)
        (rt / "venv" / "bin" / "python").write_text("", encoding="utf-8")
        (rt / "venv" / "Scripts" / "python.exe").write_text("", encoding="utf-8")
        (rt / "src" / "scripts").mkdir(parents=True)
        (rt / "src" / "scripts" / "inference.py").write_text(
            "parser.add_argument('--inference_config')\nparser.add_argument('--result_dir')\n"
            "parser.add_argument('--bbox_shift')\nparser.add_argument('--fps')\n",
            encoding="utf-8",
        )
        (rt / "src" / "models" / "musetalkV15").mkdir(parents=True)
        (rt / "src" / "models" / "musetalkV15" / "unet.pth").write_bytes(b"weights")

        captured_env: dict[str, str] = {}
        progress_events: list[tuple[int, str]] = []

        def fake_popen(cmd, **kwargs):
            captured_env.update(kwargs["env"])
            out_dir = Path(cmd[cmd.index("--result_dir") + 1])
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "out.mp4").write_bytes(b"FAKE_MP4")
            kwargs["stdout"].write(b"Generating frames\n50%|#####     |\n[progress 85% blending]\n")
            kwargs["stdout"].flush()
            return type("P", (), {"returncode": 0, "poll": lambda self: 0, "wait": lambda self, timeout=None: 0})()

        avatar = self.app / "av.png"
        audio = self.app / "au.wav"
        avatar.write_bytes(b"png")
        audio.write_bytes(b"wav")
        with (
            patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": leased_uuid, "ROCKO_APP_GPU_UUID": leased_uuid}, clear=False),
            patch.object(runner.subprocess, "Popen", side_effect=fake_popen),
        ):
            vid = runner.render(
                self.app, avatar, audio, 0, 25, "gpu_lease_test", "cuda:0",
                lambda p, m: progress_events.append((p, m)), gpu_uuid=leased_uuid,
            )
        self.assertTrue(vid.is_file())
        self.assertEqual(captured_env.get("CUDA_VISIBLE_DEVICES"), leased_uuid)
        self.assertEqual(captured_env.get("ROCKO_APP_GPU_UUID"), leased_uuid)
        # Real progress parsed from engine log output (not wall-clock timer)
        self.assertTrue(any(p == 85 for p, _ in progress_events), progress_events)

    # ------------------------------------------------------------------
    # 3. MuseTalk CLI flag validation (honest inspection, no silent guessing)
    # ------------------------------------------------------------------
    def test_musetalk_cli_probe_validates_flags_and_v15_weights(self) -> None:
        src = self.app / "data" / "runtime" / "musetalk" / "repo"
        (src / "scripts").mkdir(parents=True)
        (src / "scripts" / "inference.py").write_text(
            "parser.add_argument('--inference_config')\n"
            "parser.add_argument('--result_dir')\n"
            "parser.add_argument('--bbox_shift')\n"
            "parser.add_argument('--fps')\n"
            "parser.add_argument('--version')\n"
            "parser.add_argument('--unet_model_path')\n",
            encoding="utf-8",
        )
        (src / "models" / "musetalkV15").mkdir(parents=True)
        (src / "models" / "musetalkV15" / "unet.pth").write_bytes(b"u")
        info = engines.musetalk.probe_musetalk_cli(src)
        self.assertTrue(info["cli_verified"])
        self.assertEqual(info["model_version"], "v15")
        cmd = engines.musetalk.build_cmd("py", "cfg.yaml", "out", 4, 25, source_dir=src)
        self.assertIn("--version", cmd)
        self.assertIn("v15", cmd)
        self.assertIn("--unet_model_path", cmd)
        self.assertNotIn("--whisper_dir", cmd)  # not declared in scripts/inference.py -> NOT guessed!

    # ------------------------------------------------------------------
    # 4. Host DB preservation (DELETE & WAL modes untouched + columns intact)
    # ------------------------------------------------------------------
    def test_host_db_preserves_journal_mode_delete_and_wal_and_all_columns(self) -> None:
        for mode in ("delete", "wal"):
            sub = self.tmp / f"db_{mode}"
            app, db, ws = _make_host_db(sub, journal_mode=mode.upper())
            c_chk = sqlite3.connect(db)
            before_jm = c_chk.execute("PRAGMA journal_mode").fetchone()[0].lower()
            before_row = c_chk.execute(
                "SELECT state_json,state_revision,updated_at_ns,last_actor_kind,last_actor_id,last_actor_label,last_tool "
                "FROM app_state WHERE id=1"
            ).fetchone()
            c_chk.close()
            self.assertEqual(before_jm, mode)

            res = _invoke(app, db, ws, "speaker_manage", {"action": "create", "name": "Host Maya"})
            self.assertTrue(res["ok"], res)
            res2 = _invoke(app, db, ws, "scene_manage", {
                "action": "create", "name": "Intro", "layout": "split",
                "speaker_ids": [res["speaker_id"]],
                "turns": [{"speaker_id": res["speaker_id"], "text": "Hello world", "duration_s": 1.2}],
            })
            self.assertTrue(res2["ok"], res2)

            c_chk = sqlite3.connect(db)
            after_jm = c_chk.execute("PRAGMA journal_mode").fetchone()[0].lower()
            after_row = c_chk.execute(
                "SELECT state_json,state_revision,updated_at_ns,last_actor_kind,last_actor_id,last_actor_label,last_tool "
                "FROM app_state WHERE id=1"
            ).fetchone()
            c_chk.close()

            self.assertEqual(after_jm, mode, f"journal_mode was mutated from {mode} to {after_jm}!")
            self.assertEqual(after_row[1], before_row[1] + 2)
            # Every other host column is bit-for-bit untouched
            self.assertEqual(after_row[0], before_row[0])
            self.assertEqual(after_row[2:], before_row[2:])

    # ------------------------------------------------------------------
    # 5. Voice cloning STRICTLY REJECTED without consent_recorded: true
    # ------------------------------------------------------------------
    def test_voice_cloning_strictly_rejected_without_recorded_consent(self) -> None:
        spk_no = _invoke(self.app, self.db, self.ws, "speaker_manage", {
            "action": "create",
            "name": "Unconsented Guest",
        })
        self.assertTrue(spk_no["ok"], spk_no)
        self.assertIs(spk_no["speaker"]["consent_recorded"], False)

        # Reject voice_clone=True across pack_plan and core_tts_handoff
        for mode_args in (
            {"mode": "pack_plan", "pack_id": "f5-tts", "speaker_id": spk_no["speaker_id"], "text": "Clone me", "voice_clone": True},
            {"mode": "core_tts_handoff", "speaker_id": spk_no["speaker_id"], "text": "Clone me", "voice_clone": True},
            {"mode": "core_tts_handoff", "speaker_id": spk_no["speaker_id"], "text": "Clone me", "reference_audio_ref": "sha256:" + "a" * 64},
            {"mode": "pack_plan", "pack_id": "cosyvoice", "text": "No speaker at all", "voice_clone": True},
        ):
            r = _invoke(self.app, self.db, self.ws, "voice_generate", mode_args)
            self.assertFalse(r["ok"], f"Voice cloning MUST fail without consent: {r}")
            self.assertEqual(r["error"]["code"], "talk.consent_required")

        # Now explicitly record consent -> voice cloning plan succeeds with consent_verified=True
        upd = _invoke(self.app, self.db, self.ws, "speaker_manage", {
            "action": "update",
            "speaker_id": spk_no["speaker_id"],
            "consent_recorded": True,
            "consent_note": "Signed talent voice release #2027-01",
            "expected_revision": 1,
        })
        self.assertTrue(upd["ok"], upd)
        self.assertIs(upd["speaker"]["consent_recorded"], True)

        ok_plan = _invoke(self.app, self.db, self.ws, "voice_generate", {
            "mode": "pack_plan",
            "pack_id": "f5-tts",
            "speaker_id": spk_no["speaker_id"],
            "text": "Authorized voice cloning test.",
            "voice_clone": True,
        })
        self.assertTrue(ok_plan["ok"], ok_plan)
        self.assertTrue(ok_plan["consent_verified"])
        self.assertEqual(ok_plan["output_use"], "noncommercial")

    # ------------------------------------------------------------------
    # 6. read_only enforcement across ALL mutating/render/export/pack/bus tools
    # ------------------------------------------------------------------
    def test_read_only_enforced_across_all_mutating_tools(self) -> None:
        mutating_calls = [
            ("speaker_manage", {"action": "create", "name": "A"}),
            ("speaker_manage", {"action": "delete", "speaker_id": "spk_1"}),
            ("scene_manage", {"action": "create", "name": "S", "layout": "single"}),
            ("scene_manage", {"action": "delete", "scene_id": "scn_1"}),
            ("voice_generate", {"mode": "synth_guide", "text": "hello"}),
            ("voice_generate", {"mode": "bus_import", "bus_ref": "rmm:" + "a" * 64}),
            ("scene_render", {"scene_id": "scn_1", "mode": "render"}),
            ("scene_render", {"scene_id": "scn_1", "mode": "render_turns"}),
            ("quality_score", {"scene_id": "scn_1"}),
            ("send_to_video", {"scene_id": "scn_1"}),
            ("pack_manage", {"action": "install", "pack_id": "musetalk-1.5", "accept_license": True}),
            ("pack_manage", {"action": "remove", "pack_id": "musetalk-1.5"}),
            ("media_bus", {"action": "publish", "scene_id": "scn_1"}),
            ("media_bus", {"action": "import", "bus_ref": "rmm:" + "a" * 64}),
            ("media_bus", {"action": "gc", "dry_run": False}),
        ]
        for tool, args in mutating_calls:
            r = _invoke(self.app, self.db, self.ws, tool, args, read_only=True)
            self.assertFalse(r["ok"], f"{tool}({args}) mutated in read_only mode!")
            self.assertEqual(r["error"]["code"], "talk.read_only", f"{tool} returned {r}")

        # Read-only tools succeed cleanly with read_only=True
        for tool, args in (
            ("pack_list", {}),
            ("speaker_manage", {"action": "list"}),
            ("scene_manage", {"action": "list"}),
            ("media_bus", {"action": "list"}),
            ("media_bus", {"action": "gc", "dry_run": True}),
        ):
            r = _invoke(self.app, self.db, self.ws, tool, args, read_only=True)
            self.assertTrue(r["ok"], f"Read-only {tool} failed: {r}")

    # ------------------------------------------------------------------
    # 7. Dual UTF-8/ASCII <= 35,000 B cap + ANSI/control strip + hostile paths
    # ------------------------------------------------------------------
    def test_dual_ascii_utf8_cap_ansi_strip_and_hostile_paths(self) -> None:
        # Worst-case CJK + emoji + ANSI escape sequences in batch_plan
        line = "\x1b[31mHOST\x1b[0m: 你好世界🎙️🎬" + ("测试字幕😀" * 35)
        script = "\n".join(line for _ in range(25))
        res = _invoke(self.app, self.db, self.ws, "batch_plan", {"action": "create", "script": script})
        self.assertTrue(res["ok"], res)
        ascii_len = len(json.dumps(res, ensure_ascii=True).encode("utf-8"))
        utf8_len = len(json.dumps(res, ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(max(ascii_len, utf8_len), 35_000)
        self.assertNotIn("\x1b", json.dumps(res))

        # Hostile paths refused on speaker/scene/media refs
        for bad in (
            "C:\\Windows\\system32\\cmd.exe",
            "/mnt/c/Users/secret.wav",
            "../../etc/passwd",
            "\\\\server\\share\\file.png",
        ):
            r = _invoke(self.app, self.db, self.ws, "speaker_manage", {
                "action": "create", "name": "BadPath", "portrait_ref": bad,
            })
            self.assertFalse(r["ok"], f"Hostile path accepted: {bad}")
            self.assertEqual(r["error"]["code"], "talk.unsafe_path")

    # ------------------------------------------------------------------
    # 8. Pack catalog matches Opus Talking spec + license gating
    # ------------------------------------------------------------------
    def test_talking_pack_catalog_and_license_gates(self) -> None:
        pl = _invoke(self.app, self.db, self.ws, "pack_list", {})
        self.assertTrue(pl["ok"], pl)
        by_id = {p["pack_id"]: p for p in pl["packs"]}
        expected_ids = {
            "musetalk-1.5", "liveportrait", "hallo3", "whisperx",
            "cosyvoice", "f5-tts", "xtts-v2", "critic-sync", "critic-identity",
        }
        self.assertEqual(set(by_id.keys()), expected_ids)
        self.assertEqual(by_id["musetalk-1.5"]["output_use"], "commercial")
        self.assertEqual(by_id["liveportrait"]["output_use"], "noncommercial")
        self.assertEqual(by_id["f5-tts"]["output_use"], "noncommercial")
        self.assertEqual(by_id["xtts-v2"]["output_use"], "noncommercial")
        self.assertEqual(by_id["critic-identity"]["output_use"], "noncommercial")
        self.assertEqual(by_id["hallo3"]["output_use"], "unknown")
        self.assertEqual(by_id["cosyvoice"]["output_use"], "unknown")
        self.assertEqual(by_id["critic-sync"]["output_use"], "unknown")

        # Install rejected without accept_license
        r1 = _invoke(self.app, self.db, self.ws, "pack_manage", {
            "action": "install", "pack_id": "f5-tts", "accept_license": False,
        })
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["error"]["code"], "pack.license_required")

        # Non-commercial pack rejected without allow_non_commercial
        r2 = _invoke(self.app, self.db, self.ws, "pack_manage", {
            "action": "install", "pack_id": "f5-tts", "accept_license": True, "allow_non_commercial": False,
        })
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"]["code"], "pack.non_commercial_blocked")

    # ------------------------------------------------------------------
    # 9. batch_plan -> scene_manage conversion
    # ------------------------------------------------------------------
    def test_batch_plan_converts_directly_to_editable_multi_speaker_scene(self) -> None:
        bp = _invoke(self.app, self.db, self.ws, "batch_plan", {
            "action": "create",
            "name": "Dual Host Interview",
            "script": "MAYA: [warm] Welcome back to the studio!\nLIAM: [curious] How fast is turn caching?",
        })
        self.assertTrue(bp["ok"], bp)
        scn = _invoke(self.app, self.db, self.ws, "scene_manage", {
            "action": "from_batch_plan",
            "plan_id": bp["plan_id"],
            "layout": "split",
        })
        self.assertTrue(scn["ok"], scn)
        self.assertEqual(scn["scene"]["layout"], "split")
        self.assertEqual(scn["scene"]["turn_count"], 2)
        self.assertEqual(len(scn["scene"]["speaker_ids"]), 2)
        self.assertEqual(scn["scene"]["source_plan_id"], bp["plan_id"])

    # ------------------------------------------------------------------
    # 10. REAL END-TO-END: 2 Speakers, 4 Turns (split + single), Turn Cache Hit,
    #     fsync_and_evict, rocko_critic quality_score & send_to_video Media Bus + OTIO!
    # ------------------------------------------------------------------
    @unittest.skipUnless(HAS_FFMPEG, "Requires real ffmpeg/ffprobe")
    def test_real_e2e_two_speakers_four_turns_cache_critic_and_send_to_video(self) -> None:
        # 1. Create 2 speakers with distinct natural-textured portraits generated via FFmpeg
        p1 = self.ws / "maya.png"
        p2 = self.ws / "liam.png"
        rocko_ffmpeg.run_ffmpeg(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
             "testsrc2=s=320x320:d=0.1", "-vf", "eq=saturation=0.75:brightness=-0.05,gblur=sigma=1.5,limiter=min=24:max=228:planes=7",
             "-frames:v", "1", str(p1)],
            output_path=p1,
        )
        rocko_ffmpeg.run_ffmpeg(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
             "testsrc2=s=320x320:d=0.1", "-vf", "hue=h=90,eq=saturation=0.75:brightness=-0.05,gblur=sigma=1.5,limiter=min=24:max=228:planes=7",
             "-frames:v", "1", str(p2)],
            output_path=p2,
        )

        s1 = _invoke(self.app, self.db, self.ws, "speaker_manage", {
            "action": "create", "name": "Maya", "portrait_ref": "maya.png", "consent_recorded": True,
        })
        s2 = _invoke(self.app, self.db, self.ws, "speaker_manage", {
            "action": "create", "name": "Liam", "portrait_ref": "liam.png", "consent_recorded": False,
        })
        self.assertTrue(s1["ok"] and s2["ok"])

        # 2. Generate 4 real broadcast-level guide WAV voices
        v_refs = []
        lines = [
            (s1["speaker_id"], "Welcome to Rocko Talking Studio one point zero.", "split", 160.0),
            (s2["speaker_id"], "Every speaker turn caches by content hash automatically.", "split", 125.0),
            (s1["speaker_id"], "Switching to single camera works seamlessly across turns.", "single", 165.0),
            (s2["speaker_id"], "And one click sends clips, voices, markers, and OTIO to Video Studio.", "split", 130.0),
        ]
        for spk_id, txt, _lay, pitch in lines:
            vg = _invoke(self.app, self.db, self.ws, "voice_generate", {
                "mode": "synth_guide", "speaker_id": spk_id, "text": txt, "duration_s": 1.2, "pitch_hz": pitch,
            })
            self.assertTrue(vg["ok"], vg)
            v_refs.append(vg["audio_ref"])

        # 3. Create 2-speaker, 4-turn scene mixing split & single layouts
        turns_in = [
            {"turn_id": "t1", "speaker_id": s1["speaker_id"], "text": lines[0][1], "audio_ref": v_refs[0], "duration_s": 1.2, "layout_override": "split"},
            {"turn_id": "t2", "speaker_id": s2["speaker_id"], "text": lines[1][1], "audio_ref": v_refs[1], "duration_s": 1.2, "layout_override": "split"},
            {"turn_id": "t3", "speaker_id": s1["speaker_id"], "text": lines[2][1], "audio_ref": v_refs[2], "duration_s": 1.2, "layout_override": "single"},
            {"turn_id": "t4", "speaker_id": s2["speaker_id"], "text": lines[3][1], "audio_ref": v_refs[3], "duration_s": 1.2, "layout_override": "split"},
        ]
        scn = _invoke(self.app, self.db, self.ws, "scene_manage", {
            "action": "create",
            "name": "Two-Speaker Pro Demo",
            "layout": "split",
            "engine": "compositor",
            "width": 640,
            "height": 360,
            "fps_num": 25,
            "fps_den": 1,
            "speaker_ids": [s1["speaker_id"], s2["speaker_id"]],
            "turns": turns_in,
        })
        self.assertTrue(scn["ok"], scn)
        scene_id = scn["scene_id"]

        # 4. First full render -> 0 hits, 4 misses; verify real MP4 + audio + exact duration + fsync_and_evict called
        fsync_calls: list[object] = []
        orig_fsync = rocko_media.fsync_and_evict

        def spy_fsync(arg, *a, **kw):
            fsync_calls.append(arg)
            return orig_fsync(arg, *a, **kw)

        with patch.object(rocko_media, "fsync_and_evict", side_effect=spy_fsync):
            r1 = _invoke(self.app, self.db, self.ws, "scene_render", {"scene_id": scene_id, "mode": "render"})
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(r1["turn_count"], 4)
        self.assertEqual(r1["cache_hits"], 0)
        self.assertEqual(r1["cache_misses"], 4)
        self.assertGreater(len(fsync_calls), 0, "fsync_and_evict must be called on rendered MP4s!")
        out_mp4 = self.app / r1["relative_path"]
        self.assertTrue(out_mp4.is_file())
        probe = rocko_ffmpeg.probe_media(out_mp4)
        self.assertTrue(probe["has_video"] and probe["has_audio"])
        self.assertEqual((probe["width"], probe["height"]), (640, 360))
        self.assertAlmostEqual(probe["duration_s"], 4.8, delta=0.25)

        # 5. Edit ONLY Turn 3 text -> Re-render MUST get 3 cache hits & ONLY 1 cache miss (t3)!
        upd = _invoke(self.app, self.db, self.ws, "scene_manage", {
            "action": "update_turn",
            "scene_id": scene_id,
            "turn_id": "t3",
            "text": "Edited single-camera turn three with updated narration!",
        })
        self.assertTrue(upd["ok"], upd)

        r2 = _invoke(self.app, self.db, self.ws, "scene_render", {"scene_id": scene_id, "mode": "render"})
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r2["cache_hits"], 3, f"Expected 3 cache hits after editing 1 turn: {r2}")
        self.assertEqual(r2["cache_misses"], 1, f"Expected 1 cache miss after editing 1 turn: {r2}")
        self.assertEqual(r2["rendered_turn_ids"], ["t3"])
        self.assertEqual(set(r2["cached_turn_ids"]), {"t1", "t2", "t4"})

        # 6. Run real rocko_critic quality_score on rendered talking clip!
        qs = _invoke(self.app, self.db, self.ws, "quality_score", {"scene_id": scene_id, "profile": "web"})
        self.assertTrue(qs["ok"], qs)
        self.assertIn(qs["verdict"], ("technical_pass", "repair"), qs)
        self.assertNotEqual(qs["verdict"], "pass", "Without neural packs, verdict must NEVER claim 'pass'")
        self.assertGreater(qs["score"], 0.7)
        self.assertGreaterEqual(qs["coverage"], 6 / 7 - 0.01)
        ax_by_name = {a["axis"]: a for a in qs["axes"]}
        self.assertEqual(ax_by_name["integrity"]["status"], "measured")
        self.assertEqual(ax_by_name["audio_sync"]["status"], "measured")
        self.assertEqual(ax_by_name["faithfulness_identity"]["status"], "unavailable")

        # 7. Publish ONE rocko-media-manifest v1 bundle via send_to_video -> verify clips, voices, markers & valid OTIO!
        sent = _invoke(self.app, self.db, self.ws, "send_to_video", {"scene_id": scene_id})
        self.assertTrue(sent["ok"], sent)
        self.assertTrue(sent["bus_ref"].startswith("rmm:"))
        self.assertEqual(sent["clip_count"], 5)   # 1 master + 4 turn clips
        self.assertEqual(sent["voice_count"], 4)  # 4 turn voices
        self.assertGreater(sent["marker_count"], 20)  # 4 turn chapter markers + word markers
        self.assertTrue(sent["has_otio"])
        self.assertEqual(sent["output_use"], "commercial")

        # Resolve directly via rocko_media.resolve & parse OTIO via rocko_otio.read_otio!
        bus_root = rocko_media.bus_root_for_workspace(self.ws)
        resolved = rocko_media.resolve(bus_root, sent["bus_ref"], verify_blobs=True, load_markers=True)
        self.assertEqual(resolved["manifest"]["kind"], "talking_scene")
        self.assertIsNotNone(resolved["timeline_path"])
        tl = rocko_otio.read_otio(resolved["timeline_path"])
        relink = rocko_otio.collect_relink_references(tl)
        self.assertEqual(tl["OTIO_SCHEMA"], "Timeline.1")
        self.assertEqual(relink, [], f"Published OTIO must have zero unsafe/relink refs: {relink}")
        tracks = tl["tracks"]["children"]
        self.assertEqual(len(tracks), 2)
        self.assertEqual(len(tracks[0]["children"]), 4)  # 4 video turn clips
        self.assertEqual(len(tracks[1]["children"]), 4)  # 4 audio voice clips
        kinds = {m["kind"] for m in resolved["markers"]}
        self.assertIn("word", kinds)
        self.assertIn("chapter", kinds)

        # Verify media_bus list & import round-trip work cleanly
        blist = _invoke(self.app, self.db, self.ws, "media_bus", {"action": "list"})
        self.assertTrue(blist["ok"] and blist["total"] >= 1)
        self.assertNotIn("next_offset", blist)
        imp = _invoke(self.app, self.db, self.ws, "media_bus", {
            "action": "import", "bus_ref": sent["bus_ref"], "item_id": "voice_1_t1",
        })
        self.assertTrue(imp["ok"], imp)
        self.assertTrue(imp["inbox_ref"].startswith("sha256:"))

    # ------------------------------------------------------------------
    # 11. Adversarial Audit Regression Suite (All 15 Audit Findings!)
    # ------------------------------------------------------------------
    def test_audit_regressions_license_consent_schema_c1_and_ro_env(self) -> None:
        # Finding #2: voice cloning bypass via speaker.voice_profile.sample_ref with voice_clone=False
        spk_sample = _invoke(self.app, self.db, self.ws, "speaker_manage", {
            "action": "create",
            "name": "SampleOnly",
            "consent_recorded": False,
            "voice_profile": {"engine": "chatterbox", "sample_ref": "sha256:" + "b" * 64},
        })
        self.assertTrue(spk_sample["ok"], spk_sample)
        bypass = _invoke(self.app, self.db, self.ws, "voice_generate", {
            "mode": "core_tts_handoff",
            "speaker_id": spk_sample["speaker_id"],
            "text": "Should fail without consent",
            "voice_clone": False,
        })
        self.assertFalse(bypass["ok"])
        self.assertEqual(bypass["error"]["code"], "talk.consent_required")

        # Finding #4: pack_manage(status) on uninstalled pack matches closed output_schema (no None strings)
        pstat = _invoke(self.app, self.db, self.ws, "pack_manage", {"action": "status", "pack_id": "musetalk-1.5"})
        self.assertTrue(pstat["ok"], pstat)
        self.assertIsInstance(pstat["revision"], str)
        self.assertIsInstance(pstat["installed_at"], str)
        try:
            from agent_rocko.rocko_apps_contracts import load_manifest_file, validate_tool_arguments
            m = load_manifest_file(APP_ROOT / "rocko-app.json")
            validate_tool_arguments(m.tool_by_name("pack_manage").output_schema, pstat)
        except ImportError:
            pass

        # Finding #10: C1 control chars (including 8-bit CSI \x9b31m) stripped from tool outputs
        c1_spk = _invoke(self.app, self.db, self.ws, "speaker_manage", {
            "action": "create", "name": "Host\x9b31mClean",
        })
        self.assertTrue(c1_spk["ok"], c1_spk)
        self.assertNotIn("\x9b", json.dumps(c1_spk, ensure_ascii=False))

        # Finding #15: ROCKO_APP_READ_ONLY=1 cannot be bypassed by ctx={"read_only": False}
        with patch.dict(os.environ, {"ROCKO_APP_READ_ONLY": "1"}, clear=False):
            ro_env = _invoke(self.app, self.db, self.ws, "speaker_manage", {
                "action": "create", "name": "BlockedByEnv",
            }, read_only=False)
            self.assertFalse(ro_env["ok"])
            self.assertEqual(ro_env["error"]["code"], "talk.read_only")

        # Finding #15: Windows reserved turn_id rejected fast
        bad_turn = _invoke(self.app, self.db, self.ws, "scene_manage", {
            "action": "create", "name": "BadTurn", "layout": "single",
            "turns": [{"turn_id": "CON", "speaker_id": c1_spk["speaker_id"], "text": "hi", "duration_s": 1.0}],
        })
        self.assertFalse(bad_turn["ok"])
        self.assertEqual(bad_turn["error"]["code"], "talk.invalid_argument")

        # Finding #15: gpu_device="cpu" suppresses ROCKO_APP_GPU_UUID
        with patch.dict(os.environ, {"ROCKO_APP_GPU_UUID": "GPU-abc"}, clear=False):
            self.assertEqual(runner.resolve_cuda_visible_devices("cpu", "GPU-abc"), "")

        # Finding #9: media_bus import rejects missing item_id and mismatched attach_as
        bus_root = rocko_media.bus_root_for_workspace(self.ws)
        nc_wav = self.ws / "nc_voice.wav"
        import tts_bridge
        tts_bridge.synthesize_guide_wav(nc_wav, "Non commercial bus audio sample.", duration_s=1.0)
        nc_pub = rocko_media.publish(
            bus_root,
            app_id="rocko-daw",
            app_version="2.2.0",
            project_id="nc_proj",
            revision=1,
            kind="audio_mix",
            title="NC Voice",
            items=[{"id": "voice_nc", "role": "voice", "source_path": str(nc_wav), "ext": "wav", "media_type": "audio/wav"}],
            output_use="noncommercial",
            license_sources=["CC-BY-NC-4.0 (F5-TTS)"],
        )
        miss_item = _invoke(self.app, self.db, self.ws, "media_bus", {
            "action": "import", "bus_ref": nc_pub["bus_ref"], "item_id": "does_not_exist",
        })
        self.assertFalse(miss_item["ok"])
        self.assertEqual(miss_item["error"]["code"], "talk.not_found")

        bad_attach = _invoke(self.app, self.db, self.ws, "media_bus", {
            "action": "import", "bus_ref": nc_pub["bus_ref"], "item_id": "voice_nc",
            "speaker_id": c1_spk["speaker_id"], "attach_as": "portrait",
        })
        self.assertFalse(bad_attach["ok"])
        self.assertEqual(bad_attach["error"]["code"], "talk.invalid_argument")

        # Finding #1 (BLOCKING): noncommercial bus audio imported -> sha256 inbox -> scene_render -> send_to_video
        # MUST retain output_use == "noncommercial" and inherit parent bus ref!
        if HAS_FFMPEG:
            imp_nc = _invoke(self.app, self.db, self.ws, "voice_generate", {
                "mode": "bus_import", "bus_ref": nc_pub["bus_ref"],
            })
            self.assertTrue(imp_nc["ok"], imp_nc)
            self.assertEqual(imp_nc["output_use"], "noncommercial")
            nc_scn = _invoke(self.app, self.db, self.ws, "scene_manage", {
                "action": "create",
                "name": "NC License Propagation + 320x180 Over-Shoulder",
                "layout": "over_shoulder",
                "engine": "compositor",
                "width": 320,
                "height": 180,
                "turns": [
                    {"turn_id": "nc1", "speaker_id": c1_spk["speaker_id"], "text": "Testing license propagation.", "audio_ref": imp_nc["audio_ref"], "duration_s": 1.0},
                    {"turn_id": "nc2", "speaker_id": c1_spk["speaker_id"], "text": "Testing cutaway layout bounds.", "audio_ref": imp_nc["audio_ref"], "duration_s": 1.0, "layout_override": "cutaway"},
                ],
            })
            self.assertTrue(nc_scn["ok"], nc_scn)
            nc_ren = _invoke(self.app, self.db, self.ws, "scene_render", {"scene_id": nc_scn["scene_id"], "mode": "render"})
            self.assertTrue(nc_ren["ok"], nc_ren)
            self.assertEqual(nc_ren["output_use"], "noncommercial")
            nc_sent = _invoke(self.app, self.db, self.ws, "send_to_video", {"scene_id": nc_scn["scene_id"]})
            self.assertTrue(nc_sent["ok"], nc_sent)
            self.assertEqual(nc_sent["output_use"], "noncommercial")
            res_nc = rocko_media.resolve(bus_root, nc_sent["bus_ref"])
            self.assertIn(nc_pub["manifest_hash"], res_nc["manifest"]["provenance"]["parents"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
