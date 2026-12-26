<div align="center">
  <a href="https://agentrocko.com/">
    <img src="docs/assets/hero.png" alt="Rocko DAW — Official Agent Rocko App" width="100%" />
  </a>

  <h1>Rocko DAW</h1>

  <p><strong>AI-native multi-track Digital Audio Workstation for Agent Rocko: Web Audio synth, piano roll, MIDI, FluidSynth WAV render, and ACE Music V1 Flash packs.</strong></p>

  <p>
    <a href="https://github.com/aivrar/rocko-daw/releases/latest"><img src="https://img.shields.io/github/v/release/aivrar/rocko-daw?style=flat-square&color=3159ff" alt="Latest Release" /></a>
    <a href="https://github.com/aivrar/AgentRocko"><img src="https://img.shields.io/badge/Agent%20Rocko-App%20v1.5-3159ff?style=flat-square" alt="Agent Rocko App" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-22c55e?style=flat-square" alt="MIT License" /></a>
    <a href="https://github.com/aivrar/rocko-daw/wiki"><img src="https://img.shields.io/badge/docs-Wiki-0ea5e9?style=flat-square" alt="App Wiki" /></a>
  </p>

  <p>
    <a href="https://github.com/aivrar/AgentRocko"><strong>Agent Rocko Hub</strong></a> ·
    <a href="https://agentrocko.com/"><strong>Website</strong></a> ·
    <a href="https://agentrocko.com/manual/"><strong>User Manual</strong></a> ·
    <a href="https://github.com/aivrar/rocko-daw/wiki"><strong>App Wiki</strong></a> ·
    <a href="https://github.com/aivrar/rocko-daw/releases"><strong>Releases (<code>v0.2.3</code>)</strong></a> ·
    <a href="https://agentrocko.com/projects/#rocko-apps"><strong>All 8 Rocko Apps</strong></a>
  </p>
</div>

---

## What It Does

**Rocko DAW** (`v0.2.3`) turns [**Agent Rocko**](https://github.com/aivrar/AgentRocko) into a collaborative, AI-native multi-track music workstation inside Canvas:

- **Live Multi-Track Sequencer & Piano Roll:** Interactive 16th-note grid, starter grooves, real-time Web Audio synth playback, track mixer (mute/solo/volume), and project history persisted in isolated SQLite.
- **Pure-Python MIDI & FluidSynth WAV Rendering:** Import/export standard `.mid` files and render stereo WAV mixes cleanly without external DAW bloat.
- **Modular Optional AI Music Packs (`Apache-2.0`):**
  - **`ace-flash-gguf`:** Lightweight C++ / `audio.cpp` GGUF inference (`flash-q4`, `flash-q8`, `flash-f16`) streaming full songs faster than real time on 8+ GB VRAM with zero PyTorch duplication.
  - **`ace-flash-studio`:** Full isolated PyTorch/vLLM studio for ABC score/chord editing, retakes, and LoRA workflows.
- **Human + Agent Co-Driving:** Agents inspect BPM, tracks, and notes, generate MIDI/audio briefs (`ace_flash_plan`), and hand finished stems straight into Agent Rocko's Video & Motion Editor (VME).

## Install in Agent Rocko

1. Download or launch [**Agent Rocko**](https://github.com/aivrar/AgentRocko/releases/latest) ([agentrocko.com](https://agentrocko.com/)).
2. Open **Apps → Discover**, search `rocko-daw` (or `topic:agent-rocko-app`), and click **Install**.
3. Click **Open in Canvas** → **Starter Groove** → **Play**.

## Agent Tools Exposed

`project_list`, `project_create`, `project_read`, `project_edit`, `midi_import`, `midi_export`, `midi_render`, `pack_list`, `pack_set`, `pack_update_plan`, `ace_flash_plan` (optimistic revision checks via `expected_revision` and idempotent `request_id`).

---

## Part of the Agent Rocko Ecosystem

This app is built for [**Agent Rocko**](https://github.com/aivrar/AgentRocko) — an open-source, MIT-licensed local-first multi-agent AI desktop workspace for Windows and Linux. Install any official app directly from **Apps → Discover** inside Agent Rocko or browse [`topic:agent-rocko-app`](https://github.com/topics/agent-rocko-app).

| Project | Version | What It Does | Links |
| --- | --- | --- | --- |
| [**Agent Rocko**](https://github.com/aivrar/AgentRocko) | **Core Hub** | Local-first multi-agent AI desktop workspace (Windows & Linux), Canvas apps & GPU creative studios | [Website](https://agentrocko.com/) · [Wiki](https://github.com/aivrar/AgentRocko/wiki) · [Windows `.exe`](https://github.com/aivrar/AgentRocko/releases/latest) |
| [**Rocko App Manager**](https://github.com/aivrar/rocko-app-manager) | `v1.2.0` | Starter hub & visual App Builder — pin apps, wrap GitHub repos, design `rocko-app.json` blueprints | [Wiki](https://github.com/aivrar/rocko-app-manager/wiki) · [Releases](https://github.com/aivrar/rocko-app-manager/releases) |
| **Rocko DAW** *(this app)* | `v0.2.3` | AI-native multi-track DAW — Web Audio synth, piano roll, MIDI, FluidSynth WAV, ACE Music V1 Flash | [Wiki](https://github.com/aivrar/rocko-daw/wiki) · [Releases](https://github.com/aivrar/rocko-daw/releases) |
| [**Rocko 3D Studio**](https://github.com/aivrar/rocko-3d-studio) | `v0.1.0` | Image-to-3D GLB/PBR asset generator wrapping `microsoft/TRELLIS.2` with Canvas 3D preview | [Wiki](https://github.com/aivrar/rocko-3d-studio/wiki) · [Releases](https://github.com/aivrar/rocko-3d-studio/releases) |
| [**Rocko LoRA Studio**](https://github.com/aivrar/rocko-lora-studio) | `v0.1.0` | Flux, Wan 2.1, and SDXL LoRA training studio wrapping `ostris/ai-toolkit` with captioning | [Wiki](https://github.com/aivrar/rocko-lora-studio/wiki) · [Releases](https://github.com/aivrar/rocko-lora-studio/releases) |
| [**Rocko Talking Studio**](https://github.com/aivrar/rocko-talking-studio) | `v0.1.0` | Audio-driven lip-sync talking-head video studio wrapping `TMElyralab/MuseTalk` + native TTS | [Wiki](https://github.com/aivrar/rocko-talking-studio/wiki) · [Releases](https://github.com/aivrar/rocko-talking-studio/releases) |
| [**Rocko Torrent**](https://github.com/aivrar/rocko-torrent) | `v0.1.0` | BitTorrent & open-weight AI model downloader — PirateFace, NostrFace, AcademicTorrents, magnets & optional seeding | [Wiki](https://github.com/aivrar/rocko-torrent/wiki) · [Releases](https://github.com/aivrar/rocko-torrent/releases) |
| [**Rocko Train Studio**](https://github.com/aivrar/rocko-train-studio) | `v0.1.0` | Full-spectrum local trainer — LLM QLoRA/GRPO, VLM, ACE-Step 1.5, TTS, Whisper, diffusion & GGUF export | [Wiki](https://github.com/aivrar/rocko-train-studio/wiki) · [Releases](https://github.com/aivrar/rocko-train-studio/releases) |
| [**Rocko Code IDE**](https://github.com/aivrar/rocko-code-ide) | `v0.1.0` | VS Code-inspired co-driven codebase workbench — live diffs, SHA-256 locking, local Git, diagnostics, bounded runner & Stage 2 OpenVSCode status | [Wiki](https://github.com/aivrar/rocko-code-ide/wiki) · [Releases](https://github.com/aivrar/rocko-code-ide/releases) |

> **Explore more:** [agentrocko.com](https://agentrocko.com/) · [User Manual](https://agentrocko.com/manual/) · [All Projects](https://agentrocko.com/projects/) · [Rocko Apps Guide](https://github.com/aivrar/AgentRocko/wiki/Rocko-Apps)

## License

MIT — see [LICENSE](LICENSE).
