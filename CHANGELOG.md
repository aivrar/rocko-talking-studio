# Changelog

All notable releases of **Rocko Talking Studio** are documented here.

## `v1.0.0`

- **Multi-Speaker Talking Studio (`speaker_manage`, `scene_manage`, `scene_render`):** Added full multi-speaker speaker profiles (with portrait refs, voice profiles, and recorded consent status) and multi-turn scenes supporting `single`, `split`, `pip`, `over_shoulder`, and `cutaway` layouts, exact rational frame rates, and direct `batch_plan` → scene conversion (`action: "from_batch_plan"`).
- **Per-Turn Hash Caching & Zero-Pack FFmpeg Layout Compositor (`src/compose.py`):** Each speaker turn renders and caches by deterministic SHA-256 content key in `data/cache/turns/` so editing one line re-renders only that single turn. Zero-pack FFmpeg compositing delivers BT.709 legal-range multi-speaker MP4s with animated speaking indicators and EBU R128 `-14 LUFS` stereo audio out of the box, while optional GPU engines plan per-turn parallel job cards across available GPUs.
- **Consent-Gated Voice Pipeline (`voice_generate`, `src/tts_bridge.py`):** Added Media Bus audio import, native core TTS handoff, optional TTS pack job cards (`cosyvoice`, `f5-tts`, `xtts-v2`), and offline cadence guide WAV synthesis. Voice cloning (including via speaker `voice_profile.sample_ref`) is strictly rejected with `talk.consent_required` unless `consent_recorded: true` is recorded on the speaker profile.
- **7-Axis Quality Critic & Neural Hooks (`quality_score`, `src/rocko_critic.py`):** Wired automated 7-axis quality scoring (integrity, sharpness/compression, exposure/color, temporal stability, audio loudness/true-peak/A-V sync, flash safety) plus optional SyncNet (`critic-sync`) and ArcFace (`critic-identity`) pack hooks with honest `technical_pass` ceiling when neural packs are absent.
- **1-Click Video Studio Handoff & Shared Media Bus (`send_to_video`, `media_bus`, `src/align.py`):** Publishes one `rocko-media-manifest` v1 bundle (`rmm:<hex>`) containing master and per-turn clips, turn voices, optional mattes, word/speaker-turn markers (with optional WhisperX alignment adapter), and a validated `.otio` timeline with strict end-to-end `output_use` license inheritance persisted across inbox imports.
- **Optional Talking Pack Catalog (`rocko-packs.json`, `pack_list`, `pack_manage`):** Added unified offline pack catalog (`musetalk-1.5`, `liveportrait`, `hallo3`, `whisperx`, `cosyvoice`, `f5-tts`, `xtts-v2`, `critic-sync`, `critic-identity`) with license/non-commercial gating, dynamic GPU/VRAM tiering, and SHA-256 receipt verification while keeping all 13 legacy tools and `runtime_*` commands backwards-compatible.
- **Modular Engine Adapters & Real Progress Parsing (`src/engines/`):** Extracted `musetalk`, `liveportrait`, and `hallo3` adapters; validated MuseTalk CLI flags explicitly against installed `scripts/inference.py` and v1.5/v1.0 checkpoints; replaced wall-clock progress guessing in `src/runner.py` with real engine/FFmpeg output parsing.
- **Critical Reliability & Contract Fixes:**
  - Fixed GPU lease isolation in `src/runner.py` so inherited or explicit leased GPU UUIDs (`CUDA_VISIBLE_DEVICES` / `ctx["gpu_uuid"]`) are never overwritten with `"0"`.
  - Removed `PRAGMA journal_mode=WAL` mutations on host SQLite databases and preserved all non-revision host `app_state` columns across both `DELETE` and `WAL` modes.
  - Enforced `fsync_and_evict()` on all final MP4 and audio outputs, strict `read_only` enforcement (including `ROCKO_APP_READ_ONLY=1`), dual UTF-8/ASCII `<= 35,000 B` stdout caps with ANSI + C1 control stripping, and `document.hasFocus()` non-sticky coalesced live sync in the Canvas UI.
- **Upgraded Canvas UI (`ui/`):** Added Speaker Profile & Consent cards, Multi-Speaker Scene & Layout Picker, Turn Timeline with duration meters and 1-click Retake Turn, 7-Axis Quality Scorecard, Pack Store drawer, and 1-click **Send to Video** button under strict CSP (`connect-src 'none'`, zero inline styles/handlers).

## `v0.3.5`

- **Windows-Safe Process Liveness (`src/runner.py`):** Upgraded `_pid_is_alive` on `os.name == "nt"` to use `ctypes.WinDLL("kernel32", use_last_error=True)` with explicit 64-bit `argtypes`/`restype`, checking `GetExitCodeProcess == 259` (`STILL_ACTIVE`) and treating `ERROR_ACCESS_DENIED` (`5`) as alive; `os.kill` and `os.killpg` remain strictly POSIX-only.
- **Non-Clobbering Host Live Auto-Sync (`data/app.sqlite3`):** `store.bump` now creates `app_state` if absent, updates only `state_revision` and `updated_at_ns` on existing host rows (preserving `state_json`, `last_actor_*`, and `last_tool`), and wraps watermark updates best-effort in `try/except (sqlite3.Error, OSError)`. Background installer completion also bumps an existing `data/app.sqlite3`.
- **Coalesced UI Live Sync (`ui/app.js`):** Added `pendingLiveSync`, `liveSyncInFlight`, and `runBusy()` guards so `host.state.changed` events coalesce safely, defer during active saves/renders/installs, stay read-only (zero refresh loops), clear stale conflict/batch views when items disappear, and never leave `formDirty` stuck.
- **Strict 40 KiB Tool Stdout Cap & ANSI Stripping:** Stripped ANSI escape sequences and C0/C1 control characters from installer `log_tail`, `last_error`, and tool error messages, collapsed `\r` progress bar updates, and enforced UTF-8 JSON byte budgets across `runtime_install_status`, `batch_plan`, `_list_page`, and `main.invoke`.
- **Page-Cache Eviction & Stale Temp Cleanup:** Extracted shared `store.evict_page_cache` (`POSIX_FADV_DONTNEED` for files >= 4 MiB) used on both SHA-256 hashes and published MP4 renders, added `runner.prune_stale_temp` (> 24h cleanup skipping symlinks and active jobs), and kept `HF_HOME`/`TORCH_HOME` confined off `C:` inside `data/runtime/.tmp`.
- **Node UI Tests & CI Gates:** Added `tests/ui.test.mjs` covering manifest/CSP/syntax/live-sync/bridge contracts, wired `ruff check --select E4,E7,E9,F src tests` and `node --test tests/ui.test.mjs` into `.github/workflows/ci.yml`, and added Windows PID, watermark, stdout-cap, page-cache, and stale-temp unit tests.

## `v0.3.4`

- **Full Untruncated Shot Script Storage (`batch_plan`):** Preserves full `spoken_text` in each shot's `"text"` field without silently chopping at 220 characters (envelope trimming applies only if the full response exceeds the 35 KiB host budget).
- **Accurate Speaker Label Detection:** Only strips `Prefix:` as a speaker label when ALL-CAPS (`HOST:`), paired with a parenthetical director tag (`Jane (warm):`), or repeated across multiple lines — preserving natural prose such as `"Remember: always save your work."` in full.
- **Automated GitHub CI:** Added Linux Python 3.13 & 3.14 `pytest` CI workflow.

## `v0.3.3`

- **Pure-Stdlib WAV Audio Pre-Check (`audio_inspect`):** Inspects 8/16/24/32-bit PCM WAV narration takes (from `data/inbox` CAS refs, active sessions, or relative workspace paths) for duration, active speech window, sample rate, channels, bit depth, peak/RMS dBFS, leading/trailing silence ms, clipping sample count, and an actionable lip-sync readiness verdict — strictly blocking `C:`, `/mnt/c`, `..` traversal, and symlinks.
- **Multi-Shot Script Batch Planner (`batch_plan`):** Parses multi-line dialogue scripts with `[emotion]` and `[framing]` director tags into ordered talking-head shots with WPM duration estimates, frame counts, `bbox_shift` framing presets, and LivePortrait motion hints, saved cleanly in SQLite with optimistic revision checking.
- **Strict CSP Canvas UI Upgrade:** Added the **Audio Pre-Check & Script Batch Planner** panel with tabular-nums readouts, strict CSP meta policy, and zero inline `<style>`/`style="..."`/JS handlers (`13` tools total).

## `v0.3.0` – `v0.3.2`

- **Real 1-Click Engine Installers (`runtime_install`, `runtime_install_status`, `runtime_remove`):** Install both **MuseTalk** (`TMElyralab/MuseTalk`, MIT) and **LivePortrait** (`KlingAIResearch/LivePortrait`, MIT code + upstream model weight terms) into isolated `data/runtime/<backend>/{repo,venv}` folders directly from Canvas or via agent tools (`11` tools total).
- **Zero-C:, System CUDA PyTorch Reuse & Live Progress Logs:** Enforces non-C: storage (rejecting `C:\`, `/mnt/c`, symlinks, and `..`), requires explicit `accept_license=true`, reuses system CUDA PyTorch via `--system-site-packages` when available, confines `PIP_CACHE_DIR` & `TMPDIR` to `data/runtime/.tmp`, streams live logs/phases into `install_state.json` & `install.log`, writes atomic `install.json` receipts, and refuses `runtime_remove` with 409 while installs or renders are active.
- **Automatic Venv Discovery & Talking Engines UI:** `preflight`, `runtime_status`, `lipsync_render`, and `portrait_animate` automatically discover and run inside the installed per-backend venvs, and Canvas includes a live **Talking Engines (1-Click Install)** panel with license confirmation, Install/Remove buttons, and live log viewer.
