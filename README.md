# Rocko DAW

[![Agent Rocko App](https://img.shields.io/badge/Agent%20Rocko-App%20v1.5-3159ff?style=flat-square)](https://github.com/aivrar/AgentRocko)
[![License: MIT](https://img.shields.io/badge/license-MIT-22c55e?style=flat-square)](LICENSE)

An AI-native multi-track Digital Audio Workstation (DAW) built for [**Agent Rocko**](https://github.com/aivrar/AgentRocko) ([agentrocko.com](https://agentrocko.com)). Compose on a live piano roll, play built-in Web Audio synths, import/export MIDI, render stereo WAVs with FluidSynth, and co-write tracks with your AI agents inside Canvas.

## Features

- **Live Multi-Track Sequencer & Piano Roll:** Interactive 16th-note grid, starter grooves, real-time Web Audio synth playback, track mixer (mute/solo/volume), and project history stored in isolated SQLite.
- **Pure-Python MIDI & FluidSynth WAV Rendering:** Import/export standard `.mid` files and render stereo WAV mixes cleanly.
- **Modular Optional AI Music Packs (`Apache-2.0`):**
  - **`ace-flash-gguf`:** Lightweight C++ / `audio.cpp` GGUF inference (`flash-q4`, `flash-q8`, `flash-f16`) streaming full songs faster than real time on 8+ GB VRAM with zero PyTorch duplication.
  - **`ace-flash-studio`:** Full isolated PyTorch/vLLM studio for ABC score/chord editing, retakes, and LoRA workflows.
- **Human + Agent Co-Driving:** Agents can read your BPM, tracks, and notes, generate MIDI/audio briefs (`ace_flash_plan`), and hand finished stems straight into Agent Rocko's Video & Motion Editor.

## Install in Agent Rocko

1. Open [**Agent Rocko**](https://github.com/aivrar/AgentRocko) → **Apps → Discover**.
2. Search `rocko-daw` (or `topic:agent-rocko-app`) and click **Install**.
3. Click **Open in Canvas** → **Starter Groove** → **Play**.

## Agent Tools Exposed

`project_list`, `project_create`, `project_read`, `project_edit`, `midi_import`, `midi_export`, `midi_render`, `pack_list`, `pack_set`, `pack_update_plan`, `ace_flash_plan` (optimistic revision checks via `expected_revision` and idempotent `request_id`).

Learn more at [agentrocko.com](https://agentrocko.com) · [Agent Rocko](https://github.com/aivrar/AgentRocko).
