<div align="center">
  <a href="https://agentrocko.com/">
    <img src="docs/assets/hero.png" alt="Rocko Talking Studio — Official Agent Rocko App" width="100%" />
  </a>

  <h1>Rocko Talking Studio</h1>

  <p><strong>Multi-speaker talking-head and lip-sync studio for Agent Rocko with hash-cached per-turn rendering, FFmpeg layout compositing, 7-axis SyncNet/ArcFace quality scoring, consent-gated voice cloning, optional GPU packs, and 1-click Video Studio Media Bus + OTIO handoff.</strong></p>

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
    <a href="https://github.com/aivrar/rocko-talking-studio/releases"><strong>Releases (<code>v1.0.0</code>)</strong></a> ·
    <a href="https://agentrocko.com/projects/#rocko-apps"><strong>All Rocko Apps</strong></a>
  </p>
</div>

---

## What It Does

**Rocko Talking Studio** (`v1.0.0`) is a local-first multi-speaker talking-head and lip-sync studio for [**Agent Rocko**](https://github.com/aivrar/AgentRocko) with zero-pack FFmpeg compositing out of the box and optional GPU packs for neural lip-sync, expression retargeting, forced word alignment, TTS, and quality critics:

- **Multi-Speaker Scenes & Layouts:** Author scenes with multiple speakers and turns across `single`, `split`, `pip`, `over_shoulder`, and `cutaway` layouts using exact rational frame rates. Convert any `batch_plan` script directly into an editable multi-speaker scene.
- **Per-Turn Hash Caching & Parallel GPU Scheduling:** Every speaker turn caches by content hash (`speaker`, `portrait`, `audio`, `driving`, `engine`, `params`, `layout`). Editing one line re-renders only that single turn, and multi-GPU hosts schedule uncached turns in parallel while preserving exact leased GPU UUIDs.
- **Zero-Pack FFmpeg Compositor & Optional GPU Packs:** Render broadcast-calibrated BT.709 / `-14 LUFS` multi-speaker MP4s immediately with zero external weights installed, or opt into `musetalk-1.5`, `liveportrait`, `hallo3`, `whisperx`, `cosyvoice`, `f5-tts`, `xtts-v2`, `critic-sync` (SyncNet), and `critic-identity` (ArcFace) packs with explicit license and `output_use` badges.
- **Consent-Gated Voice Cloning:** Voice cloning across core TTS handoffs and optional TTS packs is strictly blocked unless `consent_recorded: true` is recorded on the speaker profile.
- **7-Axis Automated Quality Critic (`quality_score`):** Evaluates integrity, sharpness, exposure/color, temporal stability, audio loudness & A/V offset, flash safety, and optional SyncNet / ArcFace neural hooks with honest coverage reporting.
- **1-Click Video Studio Handoff (`send_to_video`):** Publishes one content-addressed `rocko-media-manifest` v1 bundle (`rmm:<hex>`) onto the shared Media Bus containing the master MP4, turn clips, voices, word/speaker-turn markers, and a valid `.otio` timeline with strict license inheritance.

## Install in Agent Rocko

1. Download or launch [**Agent Rocko**](https://github.com/aivrar/AgentRocko/releases/latest) ([agentrocko.com](https://agentrocko.com/)).
2. Open **Apps → Discover**, search `rocko-talking-studio` (or `topic:agent-rocko-app`), and click **Install**.
3. Click **Open in Canvas** to register speakers, build multi-speaker scenes, render immediately with the zero-pack FFmpeg compositor, optionally install GPU packs in **Pack Store**, score quality, and click **Send to Video**.

## Agent Tools Exposed (`22` Tools)

**Multi-Speaker Studio & Media Bus:** `speaker_manage`, `scene_manage`, `voice_generate`, `scene_render`, `quality_score`, `send_to_video`, `pack_list`, `pack_manage`, `media_bus`.

**Legacy Single-Speaker & 1-Click Runtimes (Backwards-Compatible):** `session_list`, `session_get`, `session_save`, `preflight`, `audio_inspect`, `batch_plan`, `lipsync_render`, `render_list`, `runtime_status`, `portrait_animate`, `runtime_install`, `runtime_install_status`, `runtime_remove`.

See [`docs/SKILL.md`](docs/SKILL.md) for the complete Tool Side-Effect Matrix, schemas, and workflows.

---

## Part of the Agent Rocko Ecosystem

This app is built for [**Agent Rocko**](https://github.com/aivrar/AgentRocko) — an open-source, MIT-licensed local-first multi-agent AI desktop workspace for Windows and Linux.

> **Explore more:** [agentrocko.com](https://agentrocko.com/) · [User Manual](https://agentrocko.com/manual/) · [All Projects](https://agentrocko.com/projects/) · [Rocko Apps Guide](https://github.com/aivrar/AgentRocko/wiki/Rocko-Apps)

## License

MIT — see [LICENSE](LICENSE).
