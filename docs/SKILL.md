---
name: rocko-talking-studio
description: "Install isolated MuseTalk and LivePortrait runtimes, pre-check WAV narration takes, plan multi-shot talking-head scripts, manage avatar sessions, plan LivePortrait motion, and render speech or combined MP4s for VME."
---

# Rocko Talking Studio

## Tool Side-Effect Matrix (All 13 Tools)

Start every co-drive pass with read-only tools (`runtime_status`, `runtime_install_status`, `session_list`, `session_get`, `preflight`, `audio_inspect`) before invoking any state mutation, installer, or GPU render.

| Tool | Permissions | Side Effect | Revision / Conflict Guard | Consent / GPU Gate |
| --- | --- | --- | --- | --- |
| `session_list` | `data.read` | Read-only (SQLite) | None | None |
| `session_get` | `data.read` | Read-only (SQLite) | None | None |
| `session_save` | `data.read`, `data.write` | DB write (`talk_sessions` + host watermark) | Pass `expected_revision`; returns `talk.revision_conflict` with `current_revision` | None |
| `preflight` | `data.read` | Read-only (SQLite + inbox SHA-256 + runtime probe) | None | None |
| `audio_inspect` | `data.read`, `workspace.read` | Read-only (pure-stdlib PCM WAV analysis) | None | Strictly blocks `C:`, `/mnt/c`, `..`, symlinks, protected paths |
| `batch_plan` | `data.read`, `data.write` | `list`/`get`: Read-only; `create`/`delete`: DB write (`talk_batch_plans` + watermark) | Optional `expected_revision` when bound to `session_id` (returns `talk.revision_conflict`) | None |
| `render_list` | `data.read` | Read-only (reconciles dead render PIDs when writable) | None | None |
| `runtime_status` | `data.read` | Read-only (probes venvs, entrypoints, weights) | None | Installs nothing |
| `runtime_install_status` | `data.read` | Read-only (install state, PID liveness, log tail) | None | Installs nothing |
| `lipsync_render` | `data.read`, `data.write`, `gpu.use` | DB write + disk write (`data/outputs/<id>.mp4`) | Records render row & active PID | Requires host GPU lease (`gpu_lease_id`) |
| `portrait_animate` | `data.read`, `data.write`, `gpu.use` | `mode: "plan"`: Read-only; `mode: "render"`: DB + disk write | Reports session revision in plan | `mode: "render"` requires host GPU lease |
| `runtime_install` | `data.read`, `data.write`, `network` | Disk write (`data/runtime/<backend>`) + background clone/pip | Refuses `409 talk.conflict` during active install or render | Requires explicit `accept_license: true` |
| `runtime_remove` | `data.read`, `data.write` | Disk delete (`data/runtime/<backend>`) | Refuses `409 talk.conflict` during active install or render | Destructive reset of installed runtime |

## Select and protect the take

Use only portraits, performances and voice recordings cleared for this use. Confirm the speaker has authorized the script and synthetic portrayal. Keep private speech and media out of diagnostic messages. Prefer a single unobstructed face with visible jaw and eyes. Inspect the driving clip for cuts, occlusions and turns beyond the portrait's visible features.

Call `session_list` with offset 0 and page by `next_offset`. Match the session by ID and confirm references with `session_get`. For a new take omit the ID and revision. Start with `bbox_shift` 0 and `fps` 25 for a 25 fps speech timeline. Supply the approved transcript as `script` and the staged recording as `audio_ref`. Script text alone does not synthesize the recording. For edits send the complete desired session with its ID and latest `expected_revision`. On `talk.revision_conflict` reload and reconcile changes, especially paired script and speech edits. Check the saved references again before planning.

## Audio pre-check (`audio_inspect`)

Before queuing a GPU lip-sync render, inspect the PCM WAV take with `audio_inspect` (pure Python stdlib `wave` + `struct`, supporting 8/16/24/32-bit uncompressed PCM WAV):

- Supply exactly one target: `session_id` (reads the session's staged `audio_ref`), `audio_ref` (`sha256:<64 hex>` in `data/inbox/`), or `relative_path` (a forward-slash relative `.wav` inside the active workspace or app folder).
- Optional tuning: `silence_threshold_dbfs` (`-80..-10`, default `-45`) and `fps` (`1..60`, default `25` or session FPS).
- Returns exact `duration_s`, `speech_active_s`, `estimated_frames`, `sample_rate`, `channels`, `bit_depth`, `peak_dbfs`, `rms_dbfs`, `leading_silence_ms`, `trailing_silence_ms`, `clipping_count`, `verdict` (`ready` | `warning` | `fail`), `ready_for_lipsync`, `issues`, and `recommendations`.
- Path guard strictly rejects `C:\`, `/mnt/c`, `..` traversal, backslashes, symlinks, Windows reserved names, and protected folders (`.git`, `.venv`, `.rocko`, `.env`).

## Multi-shot script batch planning (`batch_plan`)

Use `batch_plan` to break a multi-line script into ordered talking-head shots saved in `talk_batch_plans` (with `action: "create" | "list" | "get" | "delete"`):

- One spoken shot per non-empty line (comment lines beginning with `#` are skipped, up to `64` shots per batch plan).
- Inline director tags at the start of a line or after a `SPEAKER:` prefix set emotion and framing presets:
  - **Emotions:** `neutral`, `warm`, `happy`, `excited`, `serious`, `curious`, `empathetic`, `confident`, `calm`, `surprised` (plus aliases like `smile`, `friendly`, `focused`, `energetic`). Each maps to recommended LivePortrait motion hints.
  - **Framing presets:** `extreme_closeup` (`+6`), `closeup` (`+4`), `medium_closeup` (`0`), `medium` (`-4`), `wide_bust` (`-8`) with automatic `bbox_shift` recommendations.
- Example:

```json
{
  "action": "create",
  "name": "Product Launch Intro",
  "wpm": 150,
  "fps": 25,
  "default_framing": "medium_closeup",
  "script": "[warm] [medium_closeup] Welcome back to Agent Rocko!\n[serious] [closeup] Every model stays local on your portable drive."
}
```

- When linked to `session_id`, pass `expected_revision`; set `sync_to_session: true` only when you also intend to overwrite the session's `script` and `fps` in the same atomic transaction.

## 1-click runtime installation & removal

Both **MuseTalk** (`https://github.com/TMElyralab/MuseTalk.git`, MIT) and **LivePortrait** (`https://github.com/KlingAIResearch/LivePortrait.git`, MIT code + upstream model weight terms) can be installed directly inside the app workspace off the system C: drive (`data/runtime/<backend>/`):

1. Review the upstream license and confirm explicit user consent, then call `runtime_install` with `backend: "musetalk"` or `"liveportrait"`, `accept_license: true`, and optional `reuse_system_torch: true` (default).
   - Omitting `accept_license` or passing `false` returns a structured `license_required` error containing the exact upstream `repo_url`, `license`, and `license_text`.
   - When `reuse_system_torch` is `true`, the venv is created with `--system-site-packages` and duplicate `torch`/`torchvision`/`torchaudio` lines in `requirements.txt` are skipped when system CUDA PyTorch is already importable.
   - All pip caches and temp files (`PIP_CACHE_DIR`, `TMPDIR`) stay strictly inside `data/runtime/.tmp`. Paths on `C:\` or `/mnt/c` and symlinks/`..` traversal are rejected.
2. Poll `runtime_install_status` (`backend: "musetalk" | "liveportrait" | "all"`) to inspect live `state` (`not_installed`, `installing`, `ready`, `failed`), `phase`, `pid`, `pid_alive`, `log_tail`, and `installed_path`.
3. Stage the upstream model weights locally inside `data/runtime/musetalk/repo/models` or `data/runtime/liveportrait/repo/pretrained_weights` (exact filenames are reported by `runtime_status` and `preflight`).
4. To reclaim space or reset a runtime, call `runtime_remove` with `backend: "musetalk"` or `"liveportrait"`. Removal refuses with HTTP 409 (`talk.conflict`) if an install or render job is active.

## Troubleshoot and accept

If a hash fails, compare the original bytes to the staged file. Re-encoding changes the digest. Restage the authorized version and update the reference before preflight. If a render response is lost, match the job in `render_list` before dispatching again. A missing weight calls for weight staging or runtime setup, while a lease failure calls for rescheduling.

Check first, middle and last consonant closures against audio. At 25 fps a frame is 40 ms. A constant offset suggests alignment trouble, while increasing drift warrants checking time bases and durations. For jaw seams test a small `bbox_shift` adjustment on a short take. For exaggerated blink or head movement lower `strength` and compare the same frames. Verify the final MP4 duration and hash before VME import.

## Stage and dispatch

1. Put the avatar, clip, and speech assets in `data/inbox` as `<sha256>.<extension>`. Supply them as `sha256:<digest>` references. The app verifies their content hashes.
2. Run `audio_inspect` on the speech WAV take to verify peak/RMS levels, zero clipping, and tight silence margins before queuing GPU work.
3. Use `session_save` with `name`, `avatar_ref`, `audio_ref`, `script`, `bbox_shift` (−50 to 50), and `fps` (1 to 60). Use an empty reference for optional media. Read the latest revision with `session_get` before updating a session. If a list returns `next_offset`, pass it as `offset` for the next page.
4. Call `runtime_status`, `runtime_install_status`, or open **Talking Engines (1-Click Install)** in Canvas. `lipsync_render` and `portrait_animate` automatically discover and execute inside `data/runtime/<backend>/venv` and `data/runtime/<backend>/repo` (with backward compatibility for legacy `data/runtime/venv`, `data/runtime/src`, and `data/runtime/liveportrait`).
5. Use `preflight` with the session ID and optional engine. The default is `musetalk`. Supply `driving_ref` for `liveportrait` or `combined`. LivePortrait uses a PNG, JPEG or WebP still and an MP4, MOV, AVI or WebM driving clip. Combined mode also needs the session's speech audio.

## Plan and render

For MuseTalk only, call `lipsync_render` with the session ID. For expression or combined jobs use `portrait_animate`.

```json
{
  "session_id": "<saved session>",
  "engine": "combined",
  "mode": "plan",
  "driving_ref": "sha256:<64 lowercase hex characters>",
  "motion": {"region":"all","strength":1.0,"eye_retargeting":true,"lip_retargeting":false}
}
```

Motion regions are `all`, `pose`, `exp`, `eyes`, and `lip`. They select motion such as head pose, expression, gaze and blink, or mouth movement from the driving clip. Strength ranges from 0 to 2. The special eye and lip retargeting switches default to false. The plan reports the normalized controls, session revision, stages, and missing prerequisites. Canvas passes these settings with the job.

When ready, use `mode: "render"` with a host GPU lease. The combined job gives the LivePortrait MP4 to MuseTalk as its source video. The session FPS and bounding-box shift apply to the MuseTalk stage. Standalone LivePortrait uses the driving video's timing. Use the receipt's `relative_path`, `sha256`, and `bytes` for VME handoff. Use `render_list` for job history.

## Isolated runtime layout

Keep the app directory on a non-system drive (never `C:\` or `/mnt/c`). Each 1-click engine lives under `data/runtime/<backend>/`:
- `data/runtime/musetalk/repo` (`scripts/inference.py`, weights under `models/`) and `data/runtime/musetalk/venv`
- `data/runtime/liveportrait/repo` (`inference.py`, weights under `pretrained_weights/`) and `data/runtime/liveportrait/venv`
- Live installer metadata: `install_state.json`, `install.log`, and verified receipt `install.json`
- Installer scratch/cache: `data/runtime/.tmp` (`PIP_CACHE_DIR` & `TMPDIR`)
- Render logs are written to `data/logs` and verified output MP4s to `data/outputs`. Legacy manual paths (`data/runtime/venv`, `data/runtime/src`, `data/runtime/liveportrait/inference.py`) remain supported as fallbacks.

## Input reference

Send one closed JSON object per call. In the signatures below, a question mark marks an optional key. All other keys are required. Omit the question marks on the wire. Brackets denote arrays, ≤ limits item or character counts, two dots give inclusive bounds and vertical bars separate choices. Send enum labels as strings and numeric resolutions as integers. Empty braces mean no inputs.

### session_list

List talking sessions.

`{offset?:integer 0..200}`

### session_get

Get one session.

`{session_id:text≤64}`

### session_save

Create or update a session. Stale expected_revision returns talk.revision_conflict.

`{session_id?:text≤64, name:text≤120, avatar_ref:text≤71, audio_ref:text≤71, script:text≤5000, bbox_shift:integer -50..50, fps:integer 1..60, expected_revision?:integer 0..∞}`

### preflight

Check inbox files, hashes and runtime before rendering.

`{session_id:text≤64, engine?:musetalk|liveportrait|combined, driving_ref?:text≤71, motion?:{region?:all|pose|exp|eyes|lip, strength?:number 0..2, eye_retargeting?:boolean, lip_retargeting?:boolean}}`

### audio_inspect

Inspect a PCM WAV take for duration, sample rate, channels, bit depth, peak/RMS dBFS, leading/trailing silence, clipping, and lip-sync readiness.

`{audio_ref?:text≤71, relative_path?:text≤240, session_id?:text≤64, silence_threshold_dbfs?:number -80..-10, fps?:integer 1..60}`

### batch_plan

Parse a multi-line script into ordered talking-head shots with WPM durations, emotion tags, and framing presets, saving plans in the session store.

`{action?:create|list|get|delete, plan_id?:text≤64, session_id?:text≤64, name?:text≤120, script?:text≤12000, wpm?:integer 80..260, fps?:integer 1..60, default_framing?:extreme_closeup|closeup|medium_closeup|medium|wide_bust, default_emotion?:neutral|warm|happy|excited|serious|curious|empathetic|confident|calm|surprised, pause_between_shots_s?:number 0..5, sync_to_session?:boolean, expected_revision?:integer 0..∞, offset?:integer 0..200}`

### lipsync_render

Render a lip-sync video with MuseTalk (GPU job, long running).

`{session_id:text≤64}`

### render_list

List renders, newest first.

`{offset?:integer 0..200}`

### runtime_status

Report whether the isolated runtimes and weights exist. Installs nothing.

`{}`

### portrait_animate

Plan or render a LivePortrait expression pass, optionally followed by MuseTalk lip-sync.

`{session_id:text≤64, engine?:liveportrait|combined, mode?:plan|render, driving_ref?:text≤71, motion?:{region?:all|pose|exp|eyes|lip, strength?:number 0..2, eye_retargeting?:boolean, lip_retargeting?:boolean}}`

### runtime_install

Spawn a bounded background installer for MuseTalk or LivePortrait inside `data/runtime/<backend>`. Requires `accept_license: true` (otherwise returns structured `license_required` with upstream repo URL and license text).

`{backend:musetalk|liveportrait, accept_license?:boolean, reuse_system_torch?:boolean}`

### runtime_install_status

Report live install state (`not_installed`, `installing`, `ready`, `failed`), phase, PID liveness, log tail, and installed path.

`{backend?:musetalk|liveportrait|all}`

### runtime_remove

Safely remove `data/runtime/<backend>` (refuses with 409 conflict if an install or render job is active).

`{backend:musetalk|liveportrait}`
