<div align="center">
  <a href="https://agentrocko.com/">
    <img src="docs/assets/hero.png" alt="Rocko Talking Studio — Official Agent Rocko App" width="100%" />
  </a>

  <h1>Rocko Talking Studio</h1>

  <p><strong>Audio-driven lip-sync and expressive portrait video studio for Agent Rocko with 1-click isolated MuseTalk &amp; LivePortrait installers, native TTS, and VME timeline handoff.</strong></p>

  <p>
    <a href="https://github.com/aivrar/rocko-talking-studio/releases/latest"><img src="https://img.shields.io/github/v/release/aivrar/rocko-talking-studio?style=flat-square&color=3159ff" alt="Latest Release" /></a>
    <a href="https://github.com/aivrar/AgentRocko"><img src="https://img.shields.io/badge/Agent%20Rocko-App%20v1.5-3159ff?style=flat-square" alt="Agent Rocko App" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-22c55e?style=flat-square" alt="MIT License" /></a>
    <a href="https://github.com/aivrar/rocko-talking-studio/wiki"><img src="https://img.shields.io/badge/docs-Wiki-0ea5e9?style=flat-square" alt="App Wiki" /></a>
  </p>

  <p>
    <a href="https://github.com/aivrar/AgentRocko"><strong>Agent Rocko Hub</strong></a> ·
    <a href="https://agentrocko.com/"><strong>Website</strong></a> ·
    <a href="https://agentrocko.com/manual/"><strong>User Manual</strong></a> ·
    <a href="https://github.com/aivrar/rocko-talking-studio/wiki"><strong>App Wiki</strong></a> ·
    <a href="CHANGELOG.md"><strong>Changelog</strong></a> ·
    <a href="https://github.com/aivrar/rocko-talking-studio/releases"><strong>Releases (<code>v0.3.4</code>)</strong></a> ·
    <a href="https://agentrocko.com/projects/#rocko-apps"><strong>All 22 Rocko Apps</strong></a>
  </p>
</div>

---

## What It Does

**Rocko Talking Studio** (`v0.3.4`) brings local lip-synced talking-head and expressive portrait video rendering into [**Agent Rocko**](https://github.com/aivrar/AgentRocko) by wrapping [`TMElyralab/MuseTalk`](https://github.com/TMElyralab/MuseTalk) and [`KlingAIResearch/LivePortrait`](https://github.com/KlingAIResearch/LivePortrait):

- **Avatar + Speech to Lip-Sync Video:** Combine any portrait image or avatar clip with local TTS or recorded audio to render realistic lip-synced MP4 videos.
- **Portrait Expression & Combined Pipeline:** Drive facial expressions, eye gaze, blinks, and head pose with LivePortrait, optionally piping the animated clip straight into MuseTalk lip-sync.
- **Built for Agent Rocko's Creative Pipeline:** Generate voice narration with Agent Rocko's native Chatterbox/Kokoro TTS studio, render the talking head via GPU-leased `lipsync_render` / `portrait_animate` background jobs, and hand the verified MP4 straight into Agent Rocko's Video & Motion Editor (VME).
- **Isolated 1-Click GPU Runtimes:** Installs cleanly with minimal host dependencies; MuseTalk and LivePortrait repos, venvs, and caches remain opt-in and isolated inside `data/runtime/<backend>/` off C:.

## Install in Agent Rocko

1. Download or launch [**Agent Rocko**](https://github.com/aivrar/AgentRocko/releases/latest) ([agentrocko.com](https://agentrocko.com/)).
2. Open **Apps → Discover**, search `rocko-talking-studio` (or `topic:agent-rocko-app`), and click **Install**.
3. Click **Open in Canvas**, accept the upstream license in **Talking Engines (1-Click Install)**, click **Install MuseTalk** / **Install LivePortrait**, stage local weights, and start rendering talking-head clips.

## Agent Tools Exposed (`13` Tools)

`session_list`, `session_get`, `session_save`, `preflight`, `audio_inspect`, `batch_plan`, `lipsync_render`, `render_list`, `runtime_status`, `portrait_animate`, `runtime_install`, `runtime_install_status`, `runtime_remove`. See [`docs/SKILL.md`](docs/SKILL.md) for the complete Tool Side-Effect Matrix, schemas, and recipes.

---

## Part of the Agent Rocko Ecosystem

This app is built for [**Agent Rocko**](https://github.com/aivrar/AgentRocko) — an open-source, MIT-licensed local-first multi-agent AI desktop workspace for Windows and Linux. Browse all 22 official apps in [**Rocko App Manager**](https://github.com/aivrar/rocko-app-manager) or install directly from **Apps → Discover** (`topic:agent-rocko-app`) and **Work → Role Packs** (`topic:agent-rocko-skill`).

> **Explore more:** [agentrocko.com](https://agentrocko.com/) · [User Manual](https://agentrocko.com/manual/) · [All Projects](https://agentrocko.com/projects/) · [Rocko Apps Guide](https://github.com/aivrar/AgentRocko/wiki/Rocko-Apps) · [Role & Skill Packs Guide](https://github.com/aivrar/AgentRocko/wiki/Role-and-Skill-Packs)

## License

MIT — see [LICENSE](LICENSE).
