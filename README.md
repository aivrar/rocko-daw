<div align="center">
  <a href="https://agentrocko.com/">
    <img src="docs/assets/hero.png" alt="Rocko DAW — Official Agent Rocko App" width="100%" />
  </a>

  <h1>Rocko DAW</h1>

  <p><strong>AI-native multi-track Digital Audio Workstation for Agent Rocko: Web Audio synth, piano roll, MIDI, FluidSynth WAV render, and ACE Music V1 Flash packs.</strong></p>

  <p>
    <a href="https://github.com/aivrar/rocko-daw/releases/latest"><img src="https://img.shields.io/github/v/release/aivrar/rocko-daw?style=flat-square&color=3159ff" alt="Latest Release" /></a>
    <a href="https://github.com/aivrar/AgentRocko"><img src="https://img.shields.io/badge/Agent%20Rocko-App%20v2.0-3159ff?style=flat-square" alt="Agent Rocko App" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-22c55e?style=flat-square" alt="MIT License" /></a>
    <a href="https://github.com/aivrar/rocko-daw/wiki"><img src="https://img.shields.io/badge/docs-Wiki-0ea5e9?style=flat-square" alt="App Wiki" /></a>
  </p>

  <p>
    <a href="https://github.com/aivrar/AgentRocko"><strong>Agent Rocko Hub</strong></a> ·
    <a href="https://agentrocko.com/"><strong>Website</strong></a> ·
    <a href="https://agentrocko.com/manual/"><strong>User Manual</strong></a> ·
    <a href="https://github.com/aivrar/rocko-daw/wiki"><strong>App Wiki</strong></a> ·
    <a href="https://github.com/aivrar/rocko-daw/releases"><strong>Releases (<code>v2.0.0</code>)</strong></a> ·
    <a href="https://agentrocko.com/projects/#rocko-apps"><strong>All 12 Rocko Apps</strong></a>
  </p>
</div>

---

## What's New in `v2.0.0` (Wave 4 — Real Perceptual "Ears" Critic, Dual-GPU Worker, Reference Mastering & Closed-Loop Mastery)

- **UUID-Pinned Dual-GPU Worker & Exclusive Lease Supervisor (`src/worker.py`):** Discovers GPUs by immutable UUID (assigning 24 GB primary GPU to ACE-Step/Omni Critic with atomic off-`C:` lease locks, and 12 GB auxiliary GPU to HTDemucs-6s/CLAP/Whisper/Basic Pitch/Audiobox Aesthetics), with graceful single-GPU & CPU fallback.
- **Full-Song Perceptual "Real Ears" Critic & Qualification Harness (`ai_critic`, `src/critic.py`):** Analyzes the entire mix across 8 fault classes (`clipping_true_peak`, `out_of_key_clash`, `phase_inversion_mono_loss`, `muddy_lowmid_buildup`, `harsh_resonant_spike`, `dead_silence_dropout`, `monotonous_static_loop`, `boundary_click_dc_offset`), blends optional GPU neural ears (`Audiobox Aesthetics`, `Qwen3-Omni Captioner`, `CLAP`), provides loudness-matched blind A/B judging (`compare_ab`), and passes a built-in planted-fault qualification harness (`>= 85%` recall, `< 10%` false alarms).
- **Closed-Loop Autonomous Producer & Reference-Matched Mastering (`auto_produce`, `master_action(match_reference)`, `src/revise.py`, `src/master.py`):** Composes or audits any of 19 genres, renders, listens, maps detected faults to surgical DAW repairs (`eq_pro`, `deesser`, `ms_imager`, `limiter_tp`, `scale_snap`, section automation, gap bridging, fades), matches external reference tracks with bounded `±4 dB` 5-band spectral + width curves, and atomically rolls back any iteration that fails the loudness-matched A/B gate.
- **Resumable Multi-GB Pack Downloads (`src/instrument_packs.py`):** Added HTTP `Range:` resume and retry handling for large off-`C:` model packs while preserving strict SHA-256 and byte-budget verification.

## What's New in `v1.8.0` (Wave 3 — Universal-Genre Composer, Voice-Led Harmony, Groove Engine & Hybrid AI Stems)

- **19 Declarative Universal Genre Packs & MIDI-First Composer (`src/genres/`, `src/composer.py`, `src/producer.py`):** Composes authentic, editable multi-section MIDI tracks with distinct section progressions, idiomatic ensembles, pro FX racks, and Master Bus profiles across **19 genres** (`dark_minimal_techno`, `melodic_techno`, `dub_techno`, `house`, `dnb`, `dubstep`, `trap_808`, `boom_bap`, `lofi_hiphop`, `synthwave`, `rock`, `metal`, `jazz`, `funk_soul`, `orchestral`, `pop`, `ambient`, `cinematic`, `experimental`) in arbitrary meters (`4/4, 3/4, 6/8, 5/4, 7/8`).
- **Voice-Led Harmony & Groove/Motif Engine (`src/harmony.py`, `src/groove.py`, `src/midi_tools.py`):** `18` scales, `12` voicing styles (`satb`, `jazz_rootless_a/b`, `drop2`, `power`, `orchestral_divisi`, `guitar_open/barre`), secondary dominants & tritone subs, `12` named genre pockets (`mpc_16th`, `dilla_drunk`, `jazz_triplet`, `funk_16th`, `bossa_clave`, odd meters), limb-constrained drummer engine + fills, `12` bass styles, antecedent-consequent motivic development, Euclidean rhythms, arpeggiator, guitar strum, and CC1/CC11/CC64 ramps exposed directly in `midi_transform`.
- **Hybrid AI Stems & 24-Bit Studio Foley (`src/separation.py`, `src/backends.py`, `src/sfx.py`):** Added 6-stem `studio_htdemucs_6s` (`vocals, drums, bass, guitar, piano, other`) and `studio_htdemucs_ft` 24-bit separation, `ai-ace-base` auto-discovery for in-context `lego`/`extract`/`complete` stems, isolated Whisper lyric alignment, optional `ai-yue-vocals` bridge, and `12` layered stereo 24-bit cinematic/acoustic Foley & transition SFX presets.

## What's New in `v1.7.0` (Wave 2 — C99 Studio DSP Kernel, 14 Pro FX, Master Bus, Modular Instruments & Pro UI)

- **Shared C99 Studio DSP Kernel & 14 Pro FX (`src/kernel/rocko_dsp.c`, `src/fx.py`, `src/fx_dsp.py`):** On-demand `gcc -std=c99 -O3` compiled DSP kernel (`~62 KB` off-`C:` in `data/cache/kernel/`) with bit-identical Python/NumPy/stdlib fallback across **24 FX types** (`eq_pro` 8-band M/S + dynamic EQ, `comp_pro` VCA/Opto/FET + lookahead/SC-HPF, `multiband_comp` 4-band LR4, `limiter_tp` 4× true-peak, `reverb_pro` FDN/shimmer/convolution IR, `delay_pro` stereo/ping-pong/tape/tempo-sync/duck, `saturator_os` 4× tape/tube/triode/fuzz, `transient_shaper`, `ms_imager` bass-mono, `mod_fx`, `deesser`, `amp_cab`, `bitcrusher_pro`, and `vst3_plugin`).
- **Dedicated Master Bus & Latency Compensation (`master_action`, `src/master.py`, `src/arrangement_render.py`):** Dedicated `t-master` bus with 6 genre mastering profiles (`club_techno`, `streaming_balanced`, `jazz_acoustic`, `rock_metal`, `orchestral_wide`, `hiphop_trap`), full insert latency alignment (`_Timing`), and pre-master stem/freeze/bounce isolation.
- **Modular Off-`C:` Pick-and-Choose Packs & Pro Instrument Host (`instrument_action`, `src/instruments.py`, `src/instrument_packs.py`):** Ultra-light base install (`requirements: []`) with 12 individually selectable packs (SFZ Essentials/Orchestral/Band Pro, Surge XT, VST3 Studio Pack, Convolution IRs, Basic Pitch ONNX, HTDemucs-6s, ACE-Step Base, YuE Vocals, Audiobox+SongEval, Omni Critic) tagged with `commercial_safe` and installable via UI **Packs & Libraries** or Agent Rocko chat; 18 built-in PolyBLEP `native_va` presets + Pro multi-velocity/round-robin/choke Sampler + `audio_to_midi`.
- **Pro DAW UI & Hardware I/O (`ui/worklet_dsp.js`, `ui/arrangement.js`, `ui/piano_roll.js`, `ui/scope.js`, `ui/labs.js`, `ui/audio_engine.js`):** AudioWorklet BS.1770-4 LUFS/4× dBTP/Vectorscope/Correlation metering, Control Room (Mono/Side/Dim/Loudness-Matched A/B Reference), 24-bit live microphone recording, Web MIDI hardware input, Take Lanes & Swipe Comping, multi-clip edit & fade curves, Piano Roll CC1/CC11/CC64/Pitch-Bend/Probability lanes + Fold/Lock-to-Scale, and `?` shortcut sheet.

## What's New in `v1.6.0` (Wave 1 — Truth, Elastic Audio, TimeMap, Mastering & Pro Precision)

- **Rubber Band R3 Elastic Audio & Windowed-Sinc SRC (`audio_elastic`, `src/elastic.py`):** Tempo-independent pitch shifting, time stretching, formant preservation, multi-marker warp (`--timemap`), transient detection, beat slicing to Sampler, downbeat alignment, and 32-tap Blackman-Harris sinc resampling (`-116 dBc` stopband imaging vs. `-21 dBc` linear).
- **Full Musical Time & MIDI Expression (`src/timemap.py`, `src/midi_io.py`):** Float BPM, step/linear tempo ramps, arbitrary meters (`4/4, 3/4, 6/8, 5/4, 7/8, 12/8`), full CC / Pitch-Bend / Aftertouch / FIFO overlapping-note SMF round-trip, and dynamic 9-scale / 128+ bar Piano Roll (`ui/piano_roll.js`).
- **Authoritative Mixdown & Mastering (`src/arrangement_render.py`, `src/bounce.py`, `src/audio_meter.py`):** Per-track FluidSynth rendering directly inside `arrangement_render`, Sampler pad gain/pan/choke parity, 4× oversampled 5 ms lookahead true-peak limiter + TPDF dither, 24-bit FLAC & 32-bit float WAV export, 24-bit browser audio import, mutually exclusive pre-master stem exports (`≤ −90 dBFS` null-sum), and 4 GiB streaming LUFS/LRA/dBTP metering.
- **Genre & Audio Guardrails (`src/producer.py`, `src/sample_prep.py`, `src/backends.py`):** Fixed bass synth octave-tuning (`≤ 1.03 cents` across all 12 keys), removed silent Berlin-techno genre fallback, 12-slot FX racks, 8 UI mixer sends, stereo ping-pong live dub delay, and ACE-Step `cfg_scale` / `key` / `time_signature` / `repaint` / `cover` / `lego` support.

## What's New in `v0.4.2`

- **MIDI & Audio Engine Reliability Fixes:** Sorts Standard MIDI File events so NoteOff always precedes NoteOn at identical ticks (preserving adjacent same-pitch notes cleanly), invokes installed Overtone runtimes directly via `venv_python -c` (with POSIX trampoline shebang handling for long >127-char paths and zero Windows `.exe` launcher relocation issues), hardens `midi_render` with symlink checks and atomic unique-temp staging + `os.replace`, and fixes Windows `os.access(..., X_OK)` false positives in Overtone core-pack detection.

## What's New in `v0.4.1` (Security Hardening, 1-Click Audio Engines, Overtone 48 kHz Mastering & Live ACE-Step Bridge)

- **1-Click Engine Management (`backend_status`, `backend_install`, `backend_remove`):** Explicit license-confirmed (`accept_license=true`) installation and removal strictly under `data/runtime/` (never `C:`!) with live Canvas status badges in the new **Audio Engines & Mastering (1-Click Install)** drawer (`ui/index.html`, `ui/labs.js`).
- **FluidSynth + Open GM SoundFont Auto-Discovery (`LGPL-2.1` + Open `.sf2`):** Downloads and validates (`RIFF` + `sfbk` header & size checks) open-licensed GM SoundFonts (`GeneralUser GS`, `TimGM6mb`, or `MuseScore General`) into `data/runtime/soundfonts/` and automatically discovers them in `midi_render(engine="fluidsynth")`.
- **Overtone 48 kHz Stereo Mastering (`overtone_enhance`, `Apache-2.0`):** Auto-detects Agent Rocko Core's `optional_ecosystem_packs/audio.overtone` or installs `fakerybakery/overtone` in an isolated `--system-site-packages` venv under `data/runtime/overtone/`, enhancing real project WAVs to 48 kHz and saving them straight into project `audio_refs`.
- **ACE-Step 1.5 Native Live Render Bridge (`ace_flash_render`, `Apache-2.0`):** Connects directly to Agent Rocko's local loopback ACE-Step / Omni service (`ROCKO_ACE_URL` / loopback endpoint) or installed `acemusic` CLI, imports produced WAVs directly into DAW tracks/clips/`audio_refs`, or returns a clear `runtime_unavailable` error when ACE-Step isn't loaded (never faking audio).
- **Zero-Dependency Base (`18` Typed Tools):** Still pure stdlib (`isolate_from_shared: true`), plus deterministic Game SFX (`sfx_generate`) and per-track Web Audio FX racks (`fx_chain_set`) documented in [`docs/SKILL.md`](docs/SKILL.md).

## What It Does

**Rocko DAW** (`v2.0.0`) turns [**Agent Rocko**](https://github.com/aivrar/AgentRocko) into a collaborative, AI-native multi-track music workstation inside Canvas (`39` typed tools, pure-stdlib MIT core, modular optional off-`C:` engines):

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

## Agent Tools Exposed (39 Tools)

See [`docs/SKILL.md`](docs/SKILL.md) for the complete 35-tool specification (`project_*`, `track_action`, `clip_action`, `midi_*`, `fx_chain_set`, `automation_set`, `sample_prep`, `audio_elastic`, `stem_split`, `audio_import_chunk`, `audio_read`, `audio_meter`, `media_analyze`, `chord_progression_generate`, `producer_session`, `arrangement_plan`, `arrangement_apply`, `arrangement_render`, `backend_*`, `pack_*`, `sfx_generate`, `overtone_enhance`, `ace_flash_*`, `groova_render`).

---

## Part of the Agent Rocko Ecosystem

This app is built for [**Agent Rocko**](https://github.com/aivrar/AgentRocko) — an open-source, MIT-licensed local-first multi-agent AI desktop workspace for Windows and Linux. Install any official app directly from **Apps → Discover** (`topic:agent-rocko-app`) or any official skill pack from **Work → Role Packs** (`topic:agent-rocko-skill`).

### Official MIT Rocko Apps (12 Apps)

| Project | Version | What It Does | Links |
| --- | --- | --- | --- |
| [**Agent Rocko**](https://github.com/aivrar/AgentRocko) | **Core Hub** | Local-first multi-agent AI desktop workspace (Windows & Linux), Canvas apps, Role/Skill Packs & GPU creative studios | [Website](https://agentrocko.com/) · [Wiki](https://github.com/aivrar/AgentRocko/wiki) · [Windows `.exe`](https://github.com/aivrar/AgentRocko/releases/latest) |
| [**Rocko App Manager**](https://github.com/aivrar/rocko-app-manager) | `v1.2.3` | Starter hub & visual App Builder — pin apps, wrap GitHub repos, design `rocko-app.json` blueprints | [Wiki](https://github.com/aivrar/rocko-app-manager/wiki) · [Releases](https://github.com/aivrar/rocko-app-manager/releases) |
| **Rocko DAW** *(this app)* | `v0.4.2` | AI-native multi-track DAW — tactile piano roll, live stereo oscilloscope & FFT, per-track FX rack, FluidSynth WAV synthesis, Overtone 48 kHz mastering & ACE-Step 1.5 | [Wiki](https://github.com/aivrar/rocko-daw/wiki) · [Releases](https://github.com/aivrar/rocko-daw/releases) |
| [**Rocko 3D Studio**](https://github.com/aivrar/rocko-3d-studio) | `v0.4.3` | 3D Asset Factory — WebGL2 Cook-Torrance PBR viewport, shared `ashen_core` rendering, opt-in installers (`TRELLIS.2`, `TripoSR`, `UniRig`, `Hunyuan3D-2`, `HY-Motion-1.0`, `nerfstudio`) & procedural meshes | [Wiki](https://github.com/aivrar/rocko-3d-studio/wiki) · [Releases](https://github.com/aivrar/rocko-3d-studio/releases) |
| [**Rocko Game Studio**](https://github.com/aivrar/rocko-game-studio) | `v0.3.4` | Co-driven 2D & 3D playable game workbench — JS engine packs (Three.js/PlayCanvas/Phaser/Rapier/Gelatin/Rigby2D), Godot 4, shared Raea MP4 render & portable HTML5 export | [Wiki](https://github.com/aivrar/rocko-game-studio/wiki) · [Releases](https://github.com/aivrar/rocko-game-studio/releases) |
| [**Rocko CAD Studio**](https://github.com/aivrar/rocko-cad-studio) | `v0.3.3` | Code-first parametric mechanical CAD & 3D printing workbench in millimeters — CNC 3D viewport, printability checks, CadQuery/OpenSCAD/FreeCAD installers & binary STL/OBJ export | [Wiki](https://github.com/aivrar/rocko-cad-studio/wiki) · [Releases](https://github.com/aivrar/rocko-cad-studio/releases) |
| [**Rocko Motion Studio**](https://github.com/aivrar/rocko-motion-studio) | `v0.3.5` | Code-first 60 FPS motion graphics, explainers & launch video workbench — shared `raea` & `ashen_core`, `openmontage`, `bloodshot`, beat-synced timeline, Brand Kits & VME handoff | [Wiki](https://github.com/aivrar/rocko-motion-studio/wiki) · [Releases](https://github.com/aivrar/rocko-motion-studio/releases) |
| [**Rocko Code IDE**](https://github.com/aivrar/rocko-code-ide) | `v0.1.4` | VS Code-inspired co-driven codebase workbench — live diffs, SHA-256 locking, local Git, diagnostics, bounded runner & Stage 2 OpenVSCode status | [Wiki](https://github.com/aivrar/rocko-code-ide/wiki) · [Releases](https://github.com/aivrar/rocko-code-ide/releases) |
| [**Rocko LoRA Studio**](https://github.com/aivrar/rocko-lora-studio) | `v0.2.3` | FLUX.2, Wan 2.2, Qwen-Image, LTX-Video, HunyuanVideo, Z-Image Turbo, Flux, Wan 2.1 & SDXL LoRA training studio wrapping `ostris/ai-toolkit` | [Wiki](https://github.com/aivrar/rocko-lora-studio/wiki) · [Releases](https://github.com/aivrar/rocko-lora-studio/releases) |
| [**Rocko Model Arena**](https://github.com/aivrar/rocko-model-arena) | `v0.1.1` | Zero-dependency blind side-by-side AI evaluation lab — shuffled cards, unique-word diff highlights, local Elo leaderboard (base 1500, K=32) & Markdown/JSON scorecards | [Wiki](https://github.com/aivrar/rocko-model-arena/wiki) · [Releases](https://github.com/aivrar/rocko-model-arena/releases) |
| [**Rocko Talking Studio**](https://github.com/aivrar/rocko-talking-studio) | `v0.3.2` | Audio-driven lip-sync & portrait expression studio — 1-click isolated `MuseTalk` & `LivePortrait` runtime installers, TTS integration & VME handoff | [Wiki](https://github.com/aivrar/rocko-talking-studio/wiki) · [Releases](https://github.com/aivrar/rocko-talking-studio/releases) |
| [**Rocko Torrent**](https://github.com/aivrar/rocko-torrent) | `v0.1.5` | BitTorrent & open-weight AI model downloader — PirateFace, NostrFace, AcademicTorrents, Internet Archive, Torznab, magnets, optional seeding & static GGUF safety scanning | [Wiki](https://github.com/aivrar/rocko-torrent/wiki) · [Releases](https://github.com/aivrar/rocko-torrent/releases) |
| [**Rocko Train Studio**](https://github.com/aivrar/rocko-train-studio) | `v0.2.4` | Full-spectrum local model & adapter trainer (LLM QLoRA, VLM, `FLUX.2`, `Wan 2.2`, `LTX-Video`, `Kokoro-82M`, `ACE-Step 1.5`, `Whisper`, embeddings & `AnyFlow`) + static GGUF safety checks | [Wiki](https://github.com/aivrar/rocko-train-studio/wiki) · [Releases](https://github.com/aivrar/rocko-train-studio/releases) |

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
