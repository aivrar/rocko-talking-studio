# Rocko Talking Studio

A Rocko App that wraps [TMElyralab/MuseTalk](https://github.com/TMElyralab/MuseTalk). It makes lip-synced talking-head videos from an avatar image or video and a speech file.

## Handoff with Rocko
1. Rocko makes the speech with its native TTS. It copies the avatar and the audio into `data/inbox/<64 hex sha256>.<ext>`.
2. In a session you save `avatar_ref` and `audio_ref` as `sha256:<hex>`. The app checks each inbox file's hash before use.
3. `lipsync_render` runs MuseTalk as a GPU job and writes the video to `data/outputs/<render_id>.mp4`. It returns the relative path and the sha256.
4. Rocko then imports that file into VME (video editor). The app can't read AR's artifact store, and it doesn't import into VME itself.

## Runtime
The host pip step installs only `PyYAML`. MuseTalk, PyTorch and CUDA live in an isolated venv inside this app folder:
`data/runtime/venv`, with the MuseTalk source in `data/runtime/src` and weights in `data/runtime/src/models`.
You or the user install these. `runtime_status` lists the steps and installs nothing. This app never downloads weights.
If the runtime or weights are missing, tools return `runtime.missing`.
Caches and temp files stay in `data/runtime/cache`. Logs go to `data/logs`. The child process runs with `HF_HUB_OFFLINE=1`.
Upstream licence terms, model licences, VRAM needs (`min_vram_mb` 8192) and the inference flags are UNVERIFIED. Check them before use.

## Consent
Only use faces and voices of real people with their clear consent. Don't impersonate anyone or mislead viewers. Label synthetic media where that is needed.

## Removal
Removing the app deletes `data/`. That removes sessions, inbox copies, the runtime, logs and renders. Export what you want to keep first.

## Tests
`pytest tests` uses a temporary folder and a fake runtime.
