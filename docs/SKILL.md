---
name: rocko-talking-studio
description: "Manage saved avatar sessions, plan LivePortrait motion, and render MuseTalk speech or combined MP4s for VME."
---

# Rocko Talking Studio

## Select and protect the take

Use only portraits, performances and voice recordings cleared for this use. Confirm the speaker has authorized the script and synthetic portrayal. Keep private speech and media out of diagnostic messages. Prefer a single unobstructed face with visible jaw and eyes. Inspect the driving clip for cuts, occlusions and turns beyond the portrait's visible features.

Call session_list with offset 0 and page by next_offset. Match the session by ID and confirm references with session_get. For a new take omit the ID and revision. Start with bbox_shift 0 and fps 25 for a 25 fps speech timeline. Supply the approved transcript as script and the staged recording as audio_ref. Script text alone does not synthesize the recording. For edits send the complete desired session with its ID and latest expected_revision. On talk.revision_conflict reload and reconcile changes, especially paired script and speech edits. Check the saved references again before planning.

## Troubleshoot and accept

If a hash fails, compare the original bytes to the staged file. Re-encoding changes the digest. Restage the authorized version and update the reference before preflight. If a render response is lost, match the job in render_list before dispatching again. A missing weight calls for runtime setup, while a lease failure calls for rescheduling.

Check first, middle and last consonant closures against audio. At 25 fps a frame is 40 ms. A constant offset suggests alignment trouble, while increasing drift warrants checking time bases and durations. For jaw seams test a small bbox_shift adjustment on a short take. For exaggerated blink or head movement lower strength and compare the same frames. Verify the final MP4 duration and hash before VME import.

## Stage and dispatch

1. Put the avatar, clip, and speech assets in `data/inbox` as `<sha256>.<extension>`. Supply them as `sha256:<digest>` references. The app verifies their content hashes.
2. Use `session_save` with `name`, `avatar_ref`, `audio_ref`, `script`, `bbox_shift` (−50 to 50), and `fps` (1 to 60). Use an empty reference for optional media. Read the latest revision with `session_get` before updating a session. If a list returns `next_offset`, pass it as `offset` for the next page.
3. Call `runtime_status` or run **Runtime Setup** in Canvas. The top-level readiness fields describe MuseTalk. The `liveportrait` field describes the optional MIT LivePortrait runtime and lists required local files. These checks verify file presence. GPU execution is checked when dispatching.
4. Use `preflight` with the session ID and optional engine. The default is `musetalk`. Supply `driving_ref` for `liveportrait` or `combined`. LivePortrait uses a PNG, JPEG or WebP still and an MP4, MOV, AVI or WebM driving clip. Combined mode also needs the session's speech audio.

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

## Optional local runtime layout

Keep the app directory on a non-system drive. Both engines use `data/runtime/venv` and its shared GPU libraries, with app-local caches in `data/runtime/cache`. MuseTalk source belongs at `data/runtime/src` and its models at `data/runtime/src/models`. Place LivePortrait source with `inference.py` under `data/runtime/liveportrait` and its checkpoints under `pretrained_weights` in that source directory. Use the exact filenames reported by `runtime_status`. The app uses pre-provisioned dependencies and weights. Logs are written to `data/logs` and verified output MP4s to `data/outputs`.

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

### lipsync_render

Render a lip-sync video with MuseTalk (GPU job, long running).

`{session_id:text≤64}`

### render_list

List renders, newest first.

`{offset?:integer 0..200}`

### runtime_status

Report whether the isolated runtime and weights exist. Installs nothing.

`{}`

### portrait_animate

Plan or render a LivePortrait expression pass, optionally followed by MuseTalk lip-sync.

`{session_id:text≤64, engine?:liveportrait|combined, mode?:plan|render, driving_ref?:text≤71, motion?:{region?:all|pose|exp|eyes|lip, strength?:number 0..2, eye_retargeting?:boolean, lip_retargeting?:boolean}}`
