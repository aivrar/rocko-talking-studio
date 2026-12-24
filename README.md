# Rocko Talking Studio

[![Agent Rocko App](https://img.shields.io/badge/Agent%20Rocko-App%20v1.5-3159ff?style=flat-square)](https://github.com/aivrar/AgentRocko)
[![License: MIT](https://img.shields.io/badge/license-MIT-22c55e?style=flat-square)](LICENSE)

Audio-driven lip-sync talking-head video studio for [**Agent Rocko**](https://github.com/aivrar/AgentRocko) ([agentrocko.com](https://agentrocko.com)), wrapping [`TMElyralab/MuseTalk`](https://github.com/TMElyralab/MuseTalk) with native TTS integration and Video & Motion Editor (VME) handoff.

## Features

- **Avatar + Speech to Lip-Sync Video:** Combine any portrait image or avatar clip with local TTS or recorded audio to render realistic lip-synced MP4 videos.
- **Built for Agent Rocko's Creative Pipeline:** Generate narration with Agent Rocko's native TTS studio, render the talking head via GPU-leased `lipsync_render` background jobs, and hand the verified MP4 straight into VME.
- **Isolated GPU Runtime:** Installs cleanly with minimal host dependencies; MuseTalk, PyTorch, and CUDA remain opt-in and isolated inside the app's own `data/runtime/` directory.

## Install in Agent Rocko

1. Open [**Agent Rocko**](https://github.com/aivrar/AgentRocko) → **Apps → Discover**.
2. Search `rocko-talking-studio` (or `topic:agent-rocko-app`) and click **Install**.
3. Click **Open in Canvas** to set up the MuseTalk runtime and start rendering talking-head clips.

Learn more at [agentrocko.com](https://agentrocko.com) · [Agent Rocko](https://github.com/aivrar/AgentRocko).
