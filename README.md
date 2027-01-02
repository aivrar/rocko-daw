<div align="center">
  <a href="https://agentrocko.com/">
    <img src="docs/assets/hero.png" alt="Rocko DAW — Official Agent Rocko App" width="100%" />
  </a>

  <h1>Rocko DAW</h1>

  <p><strong>AI-native multi-track Digital Audio Workstation for Agent Rocko — native C99 studio DSP, 19 genres, elastic audio, modular off-<code>C:</code> instrument &amp; AI packs, and closed-loop autonomous mastering.</strong></p>

  <p>
    <a href="https://github.com/aivrar/rocko-daw/releases/latest"><img src="https://img.shields.io/github/v/release/aivrar/rocko-daw?style=flat-square&color=3159ff" alt="Latest Release" /></a>
    <a href="https://github.com/aivrar/AgentRocko"><img src="https://img.shields.io/badge/Agent%20Rocko-App%20v2.1-3159ff?style=flat-square" alt="Agent Rocko App" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-22c55e?style=flat-square" alt="MIT License" /></a>
    <a href="https://github.com/aivrar/rocko-daw/wiki"><img src="https://img.shields.io/badge/docs-Wiki-0ea5e9?style=flat-square" alt="App Wiki" /></a>
  </p>

  <p>
    <a href="https://github.com/aivrar/AgentRocko"><strong>Agent Rocko Hub</strong></a> ·
    <a href="https://agentrocko.com/"><strong>Website</strong></a> ·
    <a href="https://agentrocko.com/manual/"><strong>User Manual</strong></a> ·
    <a href="https://github.com/aivrar/rocko-daw/wiki"><strong>App Wiki</strong></a> ·
    <a href="CHANGELOG.md"><strong>Version History (<code>v2.1.0</code>)</strong></a> ·
    <a href="https://github.com/aivrar/rocko-daw/releases"><strong>Releases</strong></a> ·
    <a href="https://agentrocko.com/projects/#rocko-apps"><strong>All Rocko Apps</strong></a>
  </p>
</div>

---

## Overview

**Rocko DAW** (`v2.1.0`) turns [**Agent Rocko**](https://github.com/aivrar/AgentRocko) into a collaborative, AI-native multi-track music workstation inside Canvas (`39` typed tools, pure-stdlib MIT core, zero heavy base dependencies).

The base install stays ultra-light (`requirements: []`) and works on any system (CPU-only, single-GPU, or multi-GPU). Every heavy soundbank, synth runtime, and AI audio model is **100% optional and pick-and-choose** — browse, filter (`Commercial-Safe` / `Personal-Research`), install, or remove individual packs from the **Packs & Libraries** panel in the UI or by asking Agent Rocko in chat.

See [**CHANGELOG.md**](CHANGELOG.md) for the full version-by-version release history.

## Key Capabilities

- **Pro Multi-Track Timeline, Comping & TimeMap:** Expandable Take Lanes with equal-power Swipe Comping, multi-clip edits, warp pins, fade curves, separate automation sub-lanes, float BPM + tempo ramps, and variable meters (`4/4, 3/4, 6/8, 5/4, 7/8, 12/8`) synced between browser and offline export.
- **Native C99 Studio DSP Kernel & Master Bus:** On-demand compiled C99 DSP kernel (`~62 KB` off `C:`) with bit-identical Python/NumPy/stdlib fallback across **24 FX inserts** (`eq_pro` 8-band M/S dynamic EQ, `comp_pro` VCA/Opto/FET lookahead sidechain, `multiband_comp` 4-band LR4, `limiter_tp` 4× true-peak, `reverb_pro` FDN/shimmer/IR convolution, `delay_pro` stereo/ping-pong/tape/tempo-sync, `saturator_os` 4× tape/tube/triode/fuzz, `transient_shaper`, `ms_imager`, `mod_fx`, `deesser`, `amp_cab`, `bitcrusher_pro`, `vst3_plugin`, plus 10 built-in live inserts), full insert latency compensation, and a dedicated **Master Bus (`t-master`)** with 6 genre mastering profiles and bounded 5-band reference matching.
- **Instruments, Pro Sampler & Modular Off-`C:` Packs:** Built-in 18-preset PolyBLEP `native_va` synthesizer, per-track FluidSynth GM synthesis, multi-velocity / round-robin / choke-group Pro Sampler, plus 12 individually installable optional packs (`sfizz` + Salamander Grand Piano, Virtuosity Acoustic Drums, jRhodes, VSCO-2 Orchestra, Surge XT, `pedalboard` VST3 host, Convolution IRs, Basic Pitch ONNX `audio_to_midi`, HTDemucs 6-Stem, ACE-Step 1.5 Base, YuE Vocals, Audiobox Aesthetics / SongEval, and Omni Audio Critic).
- **Elastic Audio, 24/32-Bit Precision & Broadcast Metering:** Rubber Band R3 tempo-independent pitch shift, time stretch, formant preservation, multi-marker warp, transient slicing, 32-tap Blackman-Harris sinc SRC, 24-bit FLAC & 32-bit float WAV round-trip, live AudioWorklet BS.1770-4 LUFS / 4× True Peak / Vectorscope / Correlation meters, Control Room (`MONO`/`SIDE`/`DIM`/Loudness-Matched A/B Reference), 24-bit mic recording, and Web MIDI hardware input.
- **Universal-Genre Composition & Harmony/Groove Engine:** `19` declarative Genre Packs (Techno, Melodic/Dub Techno, House, DnB, Dubstep, Trap, Boom-Bap, Lo-Fi, Synthwave, Rock, Metal, Jazz, Funk/Soul, Orchestral, Pop, Ambient, Cinematic, Experimental), `18` scales, `12` voice-led chord voicings, `12` genre pocket templates, limb-constrained drum generation with fills, antecedent-consequent motif development, and `12` layered 24-bit stereo Foley & transition SFX presets.
- **Adaptive Hardware Worker & Closed-Loop Audio Critic:** Automatically discovers available GPUs by UUID and adapts dynamically to CPU-only, single-GPU, or multi-GPU setups. Includes full-song 8-class deterministic audio critique + optional local neural listeners, Whisper vocal/lyric alignment, loudness-matched A/B judging, and closed-loop `auto_produce` with surgical DAW repairs and atomic rollback.

## Install in Agent Rocko

1. Download or launch [**Agent Rocko**](https://github.com/aivrar/AgentRocko/releases/latest) ([agentrocko.com](https://agentrocko.com/)).
2. Open **Apps → Discover**, search `rocko-daw` (or `topic:agent-rocko-app`), and click **Install**.
3. Click **Open in Canvas** → choose any genre or click **Starter Groove** → **Play**.
4. Open **Packs & Libraries** (or ask Agent Rocko in chat) to install optional SFZ banks, VST3/synth runtimes, or AI models into portable storage off `C:`.

## Agent Tools Exposed (39 Tools)

See [**docs/SKILL.md**](docs/SKILL.md) for the complete 39-tool specification (`project_*`, `track_action`, `clip_action`, `midi_*`, `fx_chain_set`, `master_action`, `instrument_action`, `automation_set`, `sample_prep`, `audio_elastic`, `stem_split`, `audio_import_chunk`, `audio_read`, `audio_meter`, `media_analyze`, `chord_progression_generate`, `producer_session`, `auto_produce`, `ai_critic`, `arrangement_*`, `backend_*`, `pack_*`, `sfx_generate`, `overtone_enhance`, `ace_flash_*`, `groova_render`).

---

## Part of the Agent Rocko Ecosystem

This app is built for [**Agent Rocko**](https://github.com/aivrar/AgentRocko) — an open-source, MIT-licensed local-first multi-agent AI desktop workspace for Windows and Linux. Install any official app directly from **Apps → Discover** (`topic:agent-rocko-app`) or any official skill pack from **Work → Role Packs** (`topic:agent-rocko-skill`).

> **Explore more:** [agentrocko.com](https://agentrocko.com/) · [User Manual](https://agentrocko.com/manual/) · [All Projects](https://agentrocko.com/projects/) · [Rocko Apps Guide](https://github.com/aivrar/AgentRocko/wiki/Rocko-Apps) · [Role & Skill Packs Guide](https://github.com/aivrar/AgentRocko/wiki/Role-and-Skill-Packs)

## License

MIT — see [LICENSE](LICENSE).
