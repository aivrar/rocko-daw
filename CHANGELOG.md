# Changelog

All notable releases of **Rocko DAW** are documented here.

---

## `v2.1.2` — Direct 1-Click Upstream Installers for All 12 Optional Packs & VST3 Pipe Hardening

- **Full 12/12 1-Click Off-`C:` Pack Installers (`src/instrument_packs.py`):** Added direct SHA-256-verified upstream fallback installers for all 5 previously bundle-only packs (`sfz-band-pro`, `ir-convolution-pack`, `vst3-studio-pack`, `synth-surge-xt`, `ai-critic-aesthetics`) while preserving local `_sources/<pack_id>.json` and published release-bundle overrides. Every pack now installs cleanly on demand with zero manual manifest setup, skips macOS `__MACOSX`/`._*` AppleDouble entries on zip unpack, and prefers stable releases over nightlies.
- **VST3 Host Hardening (`src/fx_dsp.py`):** Isolated C-level file descriptor 1 (`stdout` → `stderr`) inside the VST3 worker before loading plugins so verbose plugins (such as Dexed's startup banner) cannot corrupt the binary audio protocol, and added `plugin_name` selection for multi-plugin VST3 bundles (such as LSP Plugins).
- **Zero-Bloat Neural Critic `pylib/` Loaders & VRAM Timeout Guard (`src/critic.py`, `src/worker.py`, `src/instrument_packs.py`):** Added pack-local `pylib/` import support so `ai-critic-aesthetics` (`audiobox_aesthetics`, `submitit`) and `ai-critic-omni` (`compressed-tensors`) run GPU scoring inside the shared ML Python environment without duplicating PyTorch; terminated timed-out worker daemons before returning so VRAM is never double-allocated, and added a fast VRAM/backend guard for 30B `compressed-tensors` checkpoints when running plain Transformers under 32 GB VRAM.

---

## `v2.1.1` — Zero-P1 Final Hardening

- **Timeline, Meter & Readback Safety:** Synchronized `meta/timeline` tick-0 tempo on synth `producer_session` commits and `arrangement_apply` (preserving downstream `meter_map` changes), and enforced combined `meta` readback size bounds (`< 35 KiB`) on `project_edit` so oversized tempo maps can never create an unloadable project.
- **Exact Live/Offline Sampler & Loop Parity:** Aligned `src/instruments.py` sampler center pan to unity-at-center equal-power (`0.00 dB` delta on neutral pad params like `hold_s=0`/`drive=0`), eliminated synthetic drum fallback on unmatched `velocity_layers`-only pads during offline render, and matched implicit MIDI loop periods to the clip's starting meter (`3/4`, `7/8`, `5/4`, `6/8`, `12/8`) in both `src/instruments.py` and `ui/app.js`.
- **Non-Destructive Mastering, Revision & Undo Protection:** Upgraded direct `master_action(match_reference)` to merge matched EQ/width/limiter into existing `t-master` racks without wiping user VST3/filter/delay inserts; hardened `auto_produce` harmony repair to skip muted notes/tracks, respect flagged windows, and preserve intentional chromatic/tritone-sub resolutions (`Db7 -> Cmaj7`); removed destructive automation-lifting and clip-unmuting from dropout repair; surfaced render warnings (such as `fx.vst3_unavailable`) on `auto_produce` receipts and capped verdict below `release_ready` when active plugins bypass; disabled stale snapshot replay on Undo/Redo revision conflicts in Canvas UI.

---

## `v2.1.0` — Live/Offline Parity, Precision, Safety & Loudness Polish

- **32-Bit IEEE Float WAV & End-to-End 24-Bit Pipeline:** Added pure-stdlib IEEE float WAV (`format=3` / `WAVE_FORMAT_EXTENSIBLE`) decoding across `audio_meter`, `master_action(match_reference)`, `sample_prep`, `ai_critic`, `audio_elastic`, and `audio_analysis`; preserved 24-bit output in `split_audio_to_stems`; expanded `sample_prep` to all 18 scales; verified post-limiter `final_integrated_lufs` / `final_true_peak_dbtp` accuracy (`-36..-4 LUFS`) across 16/24/32-bit WAV & FLAC.
- **Core Timing, MIDI & Export Preservation:** Preserved `meta/timeline` tempo ramps and meters across freeze, bounce-in-place, stem export, and built-in `midi_render` (with explicit truncation reporting); synchronized agent `meta/project` BPM edits with `meta/timeline`; preserved `sampler` track notes in `midi_export`; bounded dense CC MIDI imports cleanly so `project_read` never overflows.
- **Live/Offline Timing, DSP, Sampler & UI Parity:** Ported `TimeMap` and variable-meter barlines (`4/4, 3/4, 6/8, 5/4, 7/8, 12/8`) to browser timeline, Piano Roll, and live transport; upgraded live keyed `comp_pro` sidechain (`makeup_db`, `mix`, `knee_db`, `sc_hpf_hz`, RMS, lookahead) and live Sampler pads (`<= 4×` gain clamp, pitch, trim, gate/ADSR, lowpass filter, choke groups, velocity layers, round-robin); applied live `t-master` gain/pan and per-note mute; synchronized UTF-8 FNV-1a `note.probability`; preserved VST3/pro rack params, concurrent rack edits, and Auto-Produce undo/redo; fixed Space-key accessibility and added keyboard probability editing (`Shift+[`/`Shift+]`); expanded Canvas menus to all 19 genres, 18 scales, 12 Foley presets, 32-bit float & LUFS export, and `.flac`/`.mp3`/`.ogg` meter validation under strict external-only CSP.
- **Revision Safety, Full-Song Critique & Adaptive Hardware Coordination:** Protected existing `t-master` racks, 12-slot chains, 8-band EQ filters, user automation lanes, clip sync, and intentional chromatic harmony during composition and autonomous revisions; evaluated full-song winning renders directly; fixed loudness-compliance and reference-match A/B retention; hardened persistent loopback hardware workers (canonical GPU ordinal/UUID lease keys, cross-owner VRAM release, safe fallback, honest Omni readiness); added monotone-LCS Whisper lyric alignment, meter-accurate synth plans, A/B→B/A take-lane swaps, and `POSIX_FADV_DONTNEED` page-cache eviction on large off-`C:` pack downloads.

---

## `v2.0.0` — Perceptual Audio Critic, Adaptive Hardware Worker, Reference Mastering & Closed-Loop Production

- **Adaptive Hardware / GPU Worker (`src/worker.py`):** Automatically discovers available NVIDIA GPUs by immutable UUID and adapts dynamically to any workstation — running cleanly on CPU-only systems, single-GPU setups, or multi-GPU machines (separating heavy generative/listening workloads from auxiliary stem/analysis tasks with atomic off-`C:` lease locks).
- **Full-Song Audio Critic & Qualification Harness (`ai_critic`, `src/critic.py`):** Analyzes complete mixes across 8 defect classes (`clipping_true_peak`, `out_of_key_clash`, `phase_inversion_mono_loss`, `muddy_lowmid_buildup`, `harsh_resonant_spike`, `dead_silence_dropout`, `monotonous_static_loop`, `boundary_click_dc_offset`), blends optional local neural listeners (`Audiobox Aesthetics`, `Qwen3-Omni Captioner`, `CLAP`), provides loudness-matched blind A/B comparison (`compare_ab`), and includes a built-in planted-fault qualification harness (`qualify`).
- **Closed-Loop Autonomous Producer & Reference-Matched Mastering (`auto_produce`, `master_action(match_reference)`):** Composes or audits projects across 19 genres, renders, diagnoses audio faults, applies surgical DAW repairs (`eq_pro`, `deesser`, `ms_imager`, `limiter_tp`, `scale_snap`, section automation, gap bridging, fades), matches external reference tracks with bounded 5-band spectral and stereo-width curves, and atomically rolls back any iteration that fails the A/B gate.
- **Resumable Multi-GB Pack Downloads (`src/instrument_packs.py`):** Added HTTP `Range:` resume and retry handling for large optional off-`C:` model packs with strict SHA-256 verification.

---

## `v1.8.0` — Universal-Genre Composer, Voice-Led Harmony, Groove Engine & Hybrid AI Stems

- **19 Declarative Genre Packs & Multi-Section MIDI Composer (`src/genres/`, `src/composer.py`, `src/producer.py`):** Composes editable multi-section MIDI tracks with distinct section progressions, idiomatic ensembles, FX racks, and Master Bus profiles across 19 genres (`dark_minimal_techno`, `melodic_techno`, `dub_techno`, `house`, `dnb`, `dubstep`, `trap_808`, `boom_bap`, `lofi_hiphop`, `synthwave`, `rock`, `metal`, `jazz`, `funk_soul`, `orchestral`, `pop`, `ambient`, `cinematic`, `experimental`) in arbitrary meters (`4/4, 3/4, 6/8, 5/4, 7/8`).
- **Voice-Led Harmony & Groove Engine (`src/harmony.py`, `src/groove.py`, `src/midi_tools.py`):** Added 18 scales, 12 voicing styles (`satb`, `jazz_rootless_a/b`, `drop2`, `power`, `orchestral_divisi`, `guitar_open/barre`), secondary dominants and tritone substitutions, 12 genre pockets (`mpc_16th`, `dilla_drunk`, `jazz_triplet`, `funk_16th`, `bossa_clave`, odd meters), limb-constrained drum generation with fills, 12 bass styles, antecedent-consequent motif development, Euclidean rhythms, arpeggiator, guitar strum, and CC1/CC11/CC64 ramps in `midi_transform`.
- **6-Stem Separation & 24-Bit Studio Foley (`src/separation.py`, `src/backends.py`, `src/sfx.py`):** Added 6-stem `studio_htdemucs_6s` (`vocals, drums, bass, guitar, piano, other`) and `studio_htdemucs_ft`, `ai-ace-base` auto-discovery for in-context `lego`/`extract`/`complete` stems, isolated Whisper lyric alignment, optional `ai-yue-vocals` bridge, and 12 layered 24-bit stereo Foley & transition SFX presets.

---

## `v1.7.0` — Native C99 DSP Kernel, 14 Studio FX, Master Bus, Modular Instrument Packs & Pro UI

- **On-Demand C99 DSP Kernel & 24 FX Inserts (`src/kernel/rocko_dsp.c`, `src/fx.py`, `src/fx_dsp.py`):** Compiles a ~62 KB native C99 shared library off `C:` (`data/cache/kernel/`) with bit-identical Python/NumPy/stdlib fallback across 24 FX types (`eq_pro`, `comp_pro`, `multiband_comp`, `limiter_tp`, `reverb_pro`, `delay_pro`, `saturator_os`, `transient_shaper`, `ms_imager`, `mod_fx`, `deesser`, `amp_cab`, `bitcrusher_pro`, `vst3_plugin`, plus the 10 built-in inserts).
- **Dedicated Master Bus & Latency Compensation (`master_action`, `src/master.py`):** Added dedicated `t-master` bus with 6 mastering profiles, full insert latency compensation, and pre-master stem/freeze/bounce isolation.
- **Modular Optional Packs & Instrument Host (`instrument_action`, `src/instruments.py`, `src/instrument_packs.py`):** Ultra-light pure-stdlib base install with 12 individually selectable optional packs stored off `C:` (SFZ Essentials/Orchestral/Band Pro, Surge XT, VST3 Studio Pack, Convolution IRs, Basic Pitch ONNX, HTDemucs-6s, ACE-Step Base, YuE Vocals, Audiobox+SongEval, Omni Critic), 18 PolyBLEP `native_va` presets, Pro multi-velocity/round-robin/choke Sampler, and `audio_to_midi`.
- **Pro DAW Interface & Hardware I/O (`ui/`):** Added AudioWorklet BS.1770-4 LUFS / 4× True Peak / Vectorscope / Correlation metering, Control Room (`MONO`/`SIDE`/`DIM`/Loudness-Matched A/B Reference), 24-bit live microphone recording, Web MIDI hardware input, Take Lanes & Swipe Comping, multi-clip edits, fade curves, Piano Roll CC/Pitch-Bend/Probability lanes + Fold/Lock-to-Scale, and keyboard shortcut sheet.

---

## `v1.6.0` — Elastic Audio, TimeMap, Authoritative Mastering & Precision Upgrades

- **Rubber Band R3 Elastic Audio & Windowed-Sinc SRC (`audio_elastic`, `src/elastic.py`):** Added tempo-independent pitch shifting, time stretching, formant preservation, multi-marker warp (`--timemap`), transient detection, beat slicing to Sampler, downbeat alignment, and 32-tap Blackman-Harris sinc resampling.
- **Full Musical Time & MIDI Expression (`src/timemap.py`, `src/midi_io.py`):** Added float BPM, step/linear tempo ramps, arbitrary time signatures, full CC/Pitch-Bend/Aftertouch/overlapping-note SMF round-trip, and unlimited-bar Piano Roll.
- **Authoritative Mixdown & Mastering (`src/arrangement_render.py`, `src/bounce.py`, `src/audio_meter.py`):** Added per-track FluidSynth mixdown, 4× oversampled 5 ms lookahead true-peak limiting + TPDF dither, 24-bit FLAC & 32-bit float WAV export, 24-bit browser audio import, mutually exclusive pre-master stems, and 4 GiB streaming LUFS/LRA/dBTP metering.
- **Tuning & Arrangement Fixes:** Fixed bass synth octave tuning across all 12 keys, added 12-slot FX racks and 8 UI mixer sends, upgraded live dub delay to stereo ping-pong, and wired ACE-Step `cfg_scale`/key/meter/`repaint`/`cover`/`lego`.

---

## `v0.4.2` — MIDI & Audio Engine Reliability

- Fixed SMF event ordering (NoteOff before NoteOn at identical ticks), direct Overtone `venv_python -c` invocation, symlink-hardened atomic `midi_render` staging, and Windows executable detection.

---

## `v0.4.1` — 1-Click Audio Engines, Overtone Mastering & ACE-Step Bridge

- Added explicit license-gated engine management (`backend_status`, `backend_install`, `backend_remove`), FluidSynth + open GM SoundFont auto-discovery, Overtone 48 kHz mastering (`overtone_enhance`), and the ACE-Step 1.5 bridge (`ace_flash_render`).
