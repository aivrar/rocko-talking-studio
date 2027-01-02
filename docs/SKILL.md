---
name: rocko-talking-studio
description: "Multi-speaker talking-head & lip-sync studio with hash-cached per-turn rendering, FFmpeg layout compositor (single/split/pip/over_shoulder/cutaway), 7-axis SyncNet/ArcFace critic, consent-gated voice cloning, optional GPU packs, and 1-click Media Bus + OTIO handoff to Video Studio."
---

# Rocko Talking Studio (v1.0.0)

## Tool Side-Effect Matrix (All 22 Tools)

Start every co-drive pass with read-only tools (`runtime_status`, `runtime_install_status`, `pack_list`, `speaker_manage` list/get, `scene_manage` list/get, `session_list`, `session_get`, `preflight`, `audio_inspect`, `media_bus` list) before invoking any state mutation, installer, or render.

| Tool | Permissions | Side Effect | Revision / Conflict Guard | Consent / GPU Gate |
| --- | --- | --- | --- | --- |
| `session_list` | `data.read` | Read-only (SQLite) | None | None |
| `session_get` | `data.read` | Read-only (SQLite) | None | None |
| `session_save` | `data.read`, `data.write` | DB write (`talk_sessions` + host `state_revision`) | Pass `expected_revision`; returns `talk.revision_conflict` | Blocked in `read_only` |
| `preflight` | `data.read` | Read-only (SQLite + inbox SHA-256 + runtime probe) | None | None |
| `audio_inspect` | `data.read`, `workspace.read` | Read-only (pure-stdlib PCM WAV analysis) | None | Blocks `C:`, `/mnt/c`, `..`, symlinks, protected paths |
| `batch_plan` | `data.read`, `data.write` | `list`/`get`: Read-only; `create`/`delete`: DB write (`talk_batch_plans`) | Optional `expected_revision` when bound to `session_id` | Mutating actions blocked in `read_only` |
| `render_list` | `data.read` | Read-only (reconciles dead render PIDs when writable) | None | None |
| `runtime_status` | `data.read` | Read-only (probes venvs, entrypoints, weights) | None | Installs nothing |
| `runtime_install_status` | `data.read` | Read-only (install state, PID liveness, log tail) | None | Installs nothing |
| `lipsync_render` | `data.read`, `data.write`, `gpu.use` | DB + disk write (`data/outputs/<id>.mp4`, fsync+evict) | Records render row & active PID | Requires host GPU lease (preserves leased GPU UUID) |
| `portrait_animate` | `data.read`, `data.write`, `gpu.use` | `mode: "plan"`: Read-only; `mode: "render"`: DB + disk write | Reports session revision in plan | `mode: "render"` requires host GPU lease |
| `runtime_install` | `data.read`, `data.write`, `network` | Disk write (`data/runtime/<backend>`) + background clone/pip | Refuses `409 talk.conflict` during active install or render | Requires explicit `accept_license: true` |
| `runtime_remove` | `data.read`, `data.write` | Disk delete (`data/runtime/<backend>`) | Refuses `409 talk.conflict` during active install or render | Destructive reset of installed runtime |
| `speaker_manage` | `data.read`, `data.write` | `list`/`get`: Read-only; `create`/`update`/`delete`: DB write (`talk_speakers`) | `expected_revision` on `update` (`talk.revision_conflict`) | Records `consent_recorded` (defaults `false`) |
| `scene_manage` | `data.read`, `data.write` | `list`/`get`: Read-only; `create`/`update`/`delete`/`from_batch_plan`/`*_turn`: DB write | `expected_revision` conflict guard | Mutating actions blocked in `read_only` |
| `voice_generate` | `data.read`, `data.write`, `workspace.read` | `core_tts_handoff`/`pack_plan`: Read-only; `bus_import`/`synth_guide`: stages WAV (`fsync_and_evict`) | Optional turn attach bumps scene revision | **Blocks voice cloning unless `speaker.consent_recorded: true`** |
| `scene_render` | `data.read`, `data.write`, `workspace.read` | `plan`: Read-only; `render`/`render_turns`: caches per-turn MP4s + master MP4 | Updates `last_render` & bumps `state_revision` | Zero-pack FFmpeg CPU compositor by default; GPU engines via job cards preserve leased GPU UUID |
| `quality_score` | `data.read`, `data.write`, `workspace.read` | Runs 7-axis `rocko_critic` (+ SyncNet & ArcFace hooks when installed); saves report when `save_report: true` | Updates `scene.last_quality` | Honest `technical_pass` ceiling without neural packs; writes blocked in `read_only` |
| `send_to_video` | `data.read`, `data.write`, `workspace.read`, `workspace.write` | Publishes ONE `rocko-media-manifest` v1 bundle (`rmm:<hex>`) with clips, voices, markers & OTIO | Records `last_bus_ref` on scene | Strict license inheritance; blocked in `read_only` |
| `pack_list` | `data.read` | Read-only offline inspection of `rocko-packs.json` + dynamic GPU tiers | None | Installs nothing; displays license & `output_use` badges |
| `pack_manage` | `data.read`, `data.write`, `workspace.read`, `workspace.write`, `network` | `status`: Read-only; `install`/`remove`: verified pack storage off `C:` | `.installed.json` SHA-256 verification | Requires `accept_license: true` (and `allow_non_commercial: true` for NC/unknown packs) |
| `media_bus` | `data.read`, `data.write`, `workspace.read`, `workspace.write` | `list`/`gc(dry_run:true)`: Read-only; `publish`/`import`/`gc(dry_run:false)`: Media Bus write | Content-addressed immutable blobs & manifests | Enforces path safety & license inheritance; blocked in `read_only` |

## Multi-Speaker Scene Workflow

1. **Register speakers (`speaker_manage`)**: Create speakers with portrait refs (`sha256:...`, `rmm:...`, or workspace relative path), voice profiles, and explicit `consent_recorded: true` ONLY when recorded speaker authorization is on file.
2. **Author or convert a scene (`scene_manage`)**: Create a scene directly (`single`, `split`, `pip`, `over_shoulder`, `cutaway`) with rational `fps_num`/`fps_den`, OR convert any `batch_plan` via `scene_manage {action: "from_batch_plan", plan_id: "..."}`.
3. **Prepare voices (`voice_generate`)**: Import Media Bus audio (`mode: "bus_import"`), build a core TTS handoff (`mode: "core_tts_handoff"`), plan an optional TTS pack job card (`mode: "pack_plan"`), or synthesize an offline cadence guide WAV (`mode: "synth_guide"`). Any request with `voice_clone: true` or `reference_audio_ref` is rejected with `talk.consent_required` unless `consent_recorded` is `true` on the speaker.
4. **Render with per-turn hash caching (`scene_render`)**:
   - `mode: "plan"` returns per-turn cache status and parallel GPU job cards (one card per uncached GPU turn, dynamically mapped across visible GPUs).
   - `mode: "render"` renders only uncached turns (`data/cache/turns/<sha256>.mp4`) and composites the master MP4 (`fsync_and_evict`). Editing 1 turn re-renders ONLY that 1 turn.
   - `mode: "render_turns"` with `turn_ids: [...]` executes 1-click turn retakes or parallel GPU turn jobs while preserving the exact host-leased GPU UUID (`CUDA_VISIBLE_DEVICES`).
5. **Score quality (`quality_score`)**: Evaluates integrity, sharpness, exposure/color, temporal stability, audio/sync (`-14 LUFS`, true peak, A/V stream offset + optional SyncNet), pacing/safety (flash risk), and faithfulness/identity (optional ArcFace). Without neural packs, the maximum verdict is honestly `technical_pass`.
6. **1-Click Video Studio Handoff (`send_to_video`)**: Publishes ONE `rocko-media-manifest` v1 bundle (`bus_ref: "rmm:<hex>"`) onto `<workspace>/rocko-media/v1` containing the master clip, per-turn clips, per-turn voices, optional mattes, word & speaker-turn markers, and a valid `.otio` timeline with strict `output_use` license inheritance.

## Legacy Single-Speaker Tools & 1-Click Runtimes

All 13 original tools (`session_list`, `session_get`, `session_save`, `preflight`, `lipsync_render`, `render_list`, `runtime_status`, `portrait_animate`, `runtime_install`, `runtime_install_status`, `runtime_remove`, `audio_inspect`, `batch_plan`) remain fully supported and backwards-compatible.
