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
    <a href="https://github.com/aivrar/rocko-talking-studio/releases"><strong>Releases (<code>v0.3.4</code>)</strong></a> ·
    <a href="https://agentrocko.com/projects/#rocko-apps"><strong>All 22 Rocko Apps</strong></a>
  </p>
</div>

---

## What's New in `v0.3.4` (Wave 10 Batch Plan Hardening & CI)

- **Full Untruncated Shot Script Storage (`batch_plan`):** Preserves full `spoken_text` in each shot's `"text"` field without silently chopping at 220 characters (envelope trimming applies only if the full response exceeds the 35 KiB host budget).
- **Accurate Speaker Label Detection:** Only strips `Prefix:` as a speaker label when ALL-CAPS (`HOST:`), paired with a parenthetical director tag (`Jane (warm):`), or repeated across multiple lines — preserving natural prose such as `"Remember: always save your work."` in full.
- **Automated GitHub CI:** Added Linux Python 3.13 & 3.14 `pytest` CI workflow.

## What's New in `v0.3.3` (WAV Audio Pre-Check & Script Batch Planner)

- **Pure-Stdlib WAV Audio Pre-Check (`audio_inspect`):** Inspects 8/16/24/32-bit PCM WAV narration takes (from `data/inbox` CAS refs, active sessions, or relative workspace paths) for duration, active speech window, sample rate, channels, bit depth, peak/RMS dBFS, leading/trailing silence ms, clipping sample count, and an actionable lip-sync readiness verdict — strictly blocking `C:`, `/mnt/c`, `..` traversal, and symlinks.
- **Multi-Shot Script Batch Planner (`batch_plan`):** Parses multi-line dialogue scripts with `[emotion]` and `[framing]` director tags into ordered talking-head shots with WPM duration estimates, frame counts, `bbox_shift` framing presets, and LivePortrait motion hints, saved cleanly in SQLite with optimistic revision checking.
- **Strict CSP Canvas UI Upgrade:** Added the **Audio Pre-Check & Script Batch Planner** panel with tabular-nums readouts, strict CSP meta policy, and zero inline `<style>`/`style="..."`/JS handlers (`13` tools total).

## Highlights from `v0.3.0`–`v0.3.2` (1-Click Isolated Runtime Installers)

- **Real 1-Click Engine Installers (`runtime_install`, `runtime_install_status`, `runtime_remove`):** Install both **MuseTalk** (`TMElyralab/MuseTalk`, MIT) and **LivePortrait** (`KlingAIResearch/LivePortrait`, MIT code + upstream model weight terms) into isolated `data/runtime/<backend>/{repo,venv}` folders directly from Canvas or via agent tools (`11` tools total).
- **Zero-C:, System CUDA PyTorch Reuse & Live Progress Logs:** Enforces non-C: storage (rejecting `C:\`, `/mnt/c`, symlinks, and `..`), requires explicit `accept_license=true`, reuses system CUDA PyTorch via `--system-site-packages` when available, confines `PIP_CACHE_DIR` & `TMPDIR` to `data/runtime/.tmp`, streams live logs/phases into `install_state.json` & `install.log`, writes atomic `install.json` receipts, and refuses `runtime_remove` with 409 while installs or renders are active.
- **Automatic Venv Discovery & Talking Engines UI:** `preflight`, `runtime_status`, `lipsync_render`, and `portrait_animate` automatically discover and run inside the installed per-backend venvs, and Canvas includes a live **Talking Engines (1-Click Install)** panel with license confirmation, Install/Remove buttons, and live log viewer.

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

This app is built for [**Agent Rocko**](https://github.com/aivrar/AgentRocko) — an open-source, MIT-licensed local-first multi-agent AI desktop workspace for Windows and Linux. Install any official app directly from **Apps → Discover** (`topic:agent-rocko-app`) or any official skill pack from **Work → Role Packs** (`topic:agent-rocko-skill`).

### Official MIT Rocko Apps (12 Apps)

| Project | Version | What It Does | Links |
| --- | --- | --- | --- |
| [**Agent Rocko**](https://github.com/aivrar/AgentRocko) | **Core Hub** | Local-first multi-agent AI desktop workspace (Windows & Linux), Canvas apps, Role/Skill Packs & GPU creative studios | [Website](https://agentrocko.com/) · [Wiki](https://github.com/aivrar/AgentRocko/wiki) · [Windows `.exe`](https://github.com/aivrar/AgentRocko/releases/latest) |
| [**Rocko App Manager**](https://github.com/aivrar/rocko-app-manager) | `v1.2.2` | Starter hub & visual App Builder — pin apps, wrap GitHub repos, design `rocko-app.json` blueprints | [Wiki](https://github.com/aivrar/rocko-app-manager/wiki) · [Releases](https://github.com/aivrar/rocko-app-manager/releases) |
| [**Rocko DAW**](https://github.com/aivrar/rocko-daw) | `v0.4.1` | AI-native multi-track DAW — tactile piano roll, live stereo oscilloscope & FFT, per-track FX rack, FluidSynth WAV synthesis, Overtone 48 kHz mastering & ACE-Step 1.5 | [Wiki](https://github.com/aivrar/rocko-daw/wiki) · [Releases](https://github.com/aivrar/rocko-daw/releases) |
| [**Rocko 3D Studio**](https://github.com/aivrar/rocko-3d-studio) | `v0.4.2` | 3D Asset Factory — WebGL2 Cook-Torrance PBR viewport, shared `ashen_core` rendering, opt-in installers (`TRELLIS.2`, `TripoSR`, `UniRig`, `Hunyuan3D-2`, `HY-Motion-1.0`, `nerfstudio`) & procedural meshes | [Wiki](https://github.com/aivrar/rocko-3d-studio/wiki) · [Releases](https://github.com/aivrar/rocko-3d-studio/releases) |
| [**Rocko Game Studio**](https://github.com/aivrar/rocko-game-studio) | `v0.3.3` | Co-driven 2D & 3D playable game workbench — JS engine packs (Three.js/PlayCanvas/Phaser/Rapier/Gelatin/Rigby2D), Godot 4, shared Raea MP4 render & portable HTML5 export | [Wiki](https://github.com/aivrar/rocko-game-studio/wiki) · [Releases](https://github.com/aivrar/rocko-game-studio/releases) |
| [**Rocko CAD Studio**](https://github.com/aivrar/rocko-cad-studio) | `v0.3.1` | Code-first parametric mechanical CAD & 3D printing workbench in millimeters — CNC 3D viewport, printability checks, CadQuery/OpenSCAD/FreeCAD installers & binary STL/OBJ export | [Wiki](https://github.com/aivrar/rocko-cad-studio/wiki) · [Releases](https://github.com/aivrar/rocko-cad-studio/releases) |
| [**Rocko Motion Studio**](https://github.com/aivrar/rocko-motion-studio) | `v0.3.3` | Code-first 60 FPS motion graphics, explainers & launch video workbench — shared `raea` & `ashen_core`, `openmontage`, `bloodshot`, beat-synced timeline, Brand Kits & VME handoff | [Wiki](https://github.com/aivrar/rocko-motion-studio/wiki) · [Releases](https://github.com/aivrar/rocko-motion-studio/releases) |
| [**Rocko Code IDE**](https://github.com/aivrar/rocko-code-ide) | `v0.1.2` | VS Code-inspired co-driven codebase workbench — live diffs, SHA-256 locking, local Git, diagnostics, bounded runner & Stage 2 OpenVSCode status | [Wiki](https://github.com/aivrar/rocko-code-ide/wiki) · [Releases](https://github.com/aivrar/rocko-code-ide/releases) |
| [**Rocko LoRA Studio**](https://github.com/aivrar/rocko-lora-studio) | `v0.2.1` | FLUX.2, Wan 2.2, Qwen-Image, LTX-Video, HunyuanVideo, Z-Image Turbo, Flux, Wan 2.1 & SDXL LoRA training studio wrapping `ostris/ai-toolkit` | [Wiki](https://github.com/aivrar/rocko-lora-studio/wiki) · [Releases](https://github.com/aivrar/rocko-lora-studio/releases) |
| [**Rocko Model Arena**](https://github.com/aivrar/rocko-model-arena) | `v0.1.0` | Zero-dependency blind side-by-side AI evaluation lab — shuffled cards, unique-word diff highlights, local Elo leaderboard (base 1500, K=32) & Markdown/JSON scorecards | [Wiki](https://github.com/aivrar/rocko-model-arena/wiki) · [Releases](https://github.com/aivrar/rocko-model-arena/releases) |
| **Rocko Talking Studio** *(this app)* | `v0.3.4` | Audio-driven lip-sync, WAV audio pre-check, script batch planning & portrait expression studio — 1-click isolated `MuseTalk` & `LivePortrait` runtime installers, TTS integration & VME handoff | [Wiki](https://github.com/aivrar/rocko-talking-studio/wiki) · [Releases](https://github.com/aivrar/rocko-talking-studio/releases) |
| [**Rocko Torrent**](https://github.com/aivrar/rocko-torrent) | `v0.1.4` | BitTorrent & open-weight AI model downloader — PirateFace, NostrFace, AcademicTorrents, Internet Archive, Torznab, magnets, optional seeding & static GGUF safety scanning | [Wiki](https://github.com/aivrar/rocko-torrent/wiki) · [Releases](https://github.com/aivrar/rocko-torrent/releases) |
| [**Rocko Train Studio**](https://github.com/aivrar/rocko-train-studio) | `v0.2.3` | Full-spectrum local model & adapter trainer (LLM QLoRA, VLM, `FLUX.2`, `Wan 2.2`, `LTX-Video`, `Kokoro-82M`, `ACE-Step 1.5`, `Whisper`, embeddings & `AnyFlow`) + static GGUF safety checks | [Wiki](https://github.com/aivrar/rocko-train-studio/wiki) · [Releases](https://github.com/aivrar/rocko-train-studio/releases) |

### Official Curated MIT Skill Packs (6 Packs · `v2.0.0` · `74` Deep Skills, `140` Lessons · [`topic:agent-rocko-skill`](https://github.com/topics/agent-rocko-skill))

Install directly inside Agent Rocko via **Work → Role Packs → Discover & Import → Search GitHub (Skill Packs)**:

| Skill Pack | Version | Included Craft | Links |
| --- | --- | --- | --- |
| [**Rocko GameDev Skills**](https://github.com/aivrar/rocko-gamedev-skills) | `v2.0.0` | 24 deep skills, 40 lessons — photoreal Three.js/WebGPU, every visual style, GPU/CPU speed & compression, all engines, combat feel, procedural worlds, adaptive audio & rollback netcode | [Wiki](https://github.com/aivrar/rocko-gamedev-skills/wiki) · [Release](https://github.com/aivrar/rocko-gamedev-skills/releases/latest) |
| [**Rocko 3D Blender Skills**](https://github.com/aivrar/rocko-3d-blender-skills) | `v2.0.0` | 12 deep skills, 24 lessons — metric GLB, UV/PBR cage baking, rigging/blendshapes, watertight LODs, bpy automation, Geometry Nodes, CAD decimation & Blender MCP/Ashen handoff | [Wiki](https://github.com/aivrar/rocko-3d-blender-skills/wiki) · [Release](https://github.com/aivrar/rocko-3d-blender-skills/releases/latest) |
| [**Rocko Motion Video Skills**](https://github.com/aivrar/rocko-motion-video-skills) | `v2.0.0` | 10 deep skills, 20 lessons — damped beat-reactor envelopes, spring/easing choreography, 3D/Ashen shots, VME/FFmpeg bt709 rendering, -14 LUFS audio ducking & shortform cuts | [Wiki](https://github.com/aivrar/rocko-motion-video-skills/wiki) · [Release](https://github.com/aivrar/rocko-motion-video-skills/releases/latest) |
| [**Rocko UI Craft Skills**](https://github.com/aivrar/rocko-ui-craft-skills) | `v2.0.0` | 10 deep skills, 20 lessons — OKLCH/WCAG/APCA color systems, fluid typography, concentric surfaces/shadows/icons, purposeful motion, UX copy/tokens & zero-jank Canvas UI | [Wiki](https://github.com/aivrar/rocko-ui-craft-skills/wiki) · [Release](https://github.com/aivrar/rocko-ui-craft-skills/releases/latest) |
| [**Rocko Gemini Dev Skills**](https://github.com/aivrar/rocko-gemini-dev-skills) | `v2.0.0` | 10 deep skills, 20 lessons — context caching, multimodal verification, structured tool loops, thinking budgets, streaming retries, eval harnesses & Search/Code grounding | [Wiki](https://github.com/aivrar/rocko-gemini-dev-skills/wiki) · [Release](https://github.com/aivrar/rocko-gemini-dev-skills/releases/latest) |
| [**Rocko Game Modding Skills**](https://github.com/aivrar/rocko-game-modding-skills) | `v2.0.0` | 8 deep skills, 16 lessons — sandbox isolation, Unreal/Unity/Godot/Bethesda loaders, DDS/BC7 normals, skeleton retargeting, audio banks, digest rollback & VME showcases | [Wiki](https://github.com/aivrar/rocko-game-modding-skills/wiki) · [Release](https://github.com/aivrar/rocko-game-modding-skills/releases/latest) |

> **Explore more:** [agentrocko.com](https://agentrocko.com/) · [User Manual](https://agentrocko.com/manual/) · [All Projects](https://agentrocko.com/projects/) · [Rocko Apps Guide](https://github.com/aivrar/AgentRocko/wiki/Rocko-Apps) · [Role & Skill Packs Guide](https://github.com/aivrar/AgentRocko/wiki/Role-and-Skill-Packs)

## License

MIT — see [LICENSE](LICENSE).
