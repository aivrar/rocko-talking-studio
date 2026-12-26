---
name: rocko-talking-studio
description: "Plan and render MuseTalk and LivePortrait portrait jobs with local media."
---

# Rocko Talking Studio tools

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
