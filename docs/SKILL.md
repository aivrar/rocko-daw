---
name: rocko-daw
description: "Edit revisioned DAW projects, generate music-theory chord progressions, meter PCM WAV loudness and headroom, exchange MIDI, render WAVs, design arcade effects, configure playback racks, install audio engines (FluidSynth, Overtone, ACE-Step), master to 48 kHz, and run live ACE-Step renders."
---

# Rocko DAW

## Tool Side-Effect Matrix

| Tool | Read-Only | Disk Effect | SQLite / Project State | Bumps `revision` | Network |
| --- | --- | --- | --- | --- | --- |
| `project_list` | **Yes** | None | Reads projects | No | No |
| `project_read` | **Yes** | None | Reads project sections | No | No |
| `midi_export` | **Yes** | None | Reads MIDI data | No | No |
| `pack_list` | **Yes** | None | Reads pack config | No | No |
| `pack_update_plan` | **Yes** | None | Reads pack plan | No | No |
| `ace_flash_plan` | **Yes** | None | Reads project BPM | No | No |
| `backend_status` | **Yes** | None | Probes runtime paths | No | Loopback only |
| `chord_progression_generate` | **Yes** | None | None | No | No |
| `audio_meter` | **Yes** | Reads WAV under `data/` or workspace off `C:` | None | No | No |
| `project_create` | No | None | Creates project | **Yes** | No |
| `project_edit` | No | None | Edits tracks/clips/notes/refs/meta | **Yes** | No |
| `midi_import` | No | None | Imports MIDI clip & notes | **Yes** | No |
| `midi_render` | No | Writes `data/renders/*.wav` | None | No | No |
| `sfx_generate` | No | Writes `data/outputs/sfx/*.wav` | None | No | No |
| `fx_chain_set` | No | None | Updates track `fx_chain` | **Yes** | No |
| `pack_set` | No | None | Updates pack status/toggle | **Yes** (watermark) | No |
| `backend_install` | No | Installs under `data/runtime/` | Bumps watermark | No | **Yes** (explicit) |
| `backend_remove` | No | Removes `data/runtime/<backend>` | Bumps watermark | No | No |
| `overtone_enhance` | No | Writes 48 kHz WAV under `data/` | Registers `audio_refs` | **Yes** | Optional |
| `ace_flash_render` | No | Writes WAV under `data/` | Creates track/clip/`audio_refs` | **Yes** | Loopback only |

## Generate chord progressions and meter WAV loudness

- **Chord progressions (`chord_progression_generate`):** Pure-Python music-theory generator (read-only) supporting all 12 root keys (`C..B`, including sharp/flat spellings), 6 scales/modes (`major`, `minor`, `dorian`, `mixolydian`, `phrygian`, `lydian`), 5 presets (`pop_I_V_vi_IV`, `jazz_ii_V_I`, `cinematic_i_VI_III_VII`, `techno_i_bVII_bVI_V`, `ambient_I_iii_vi_IV`), or a custom `numerals` list (`1..16` Roman numerals such as `i`, `bVII`, `ii7`, `V7`, `Imaj7`, `iio`, `Isus4`). Returns chord labels, playable MIDI note numbers (`0..127`), and piano-roll-ready `events` (`pitch`, `start_beat`, `duration_beats`, `start_tick`, `length_ticks`, `velocity`) ready to drop directly into `project_edit`.
- **Audio loudness & headroom meter (`audio_meter`):** Pure-Python stdlib `wave` + `struct` PCM analyzer (read-only) for 8/16/24/32-bit uncompressed WAV files inside `data/` (or an active off-`C:` workspace). Strictly blocks `C:` / `/mnt/c`, `..` traversal, and symlinks. Returns `sample_rate`, `channels`, `duration_s`, `peak_dbfs`, `rms_dbfs`, `crest_factor_db`, `headroom_db`, `clipping_sample_count`, and a mastering `verdict` (`silent`, `quiet`, `healthy_headroom`, `hot_master`, `clipping`) so you can verify headroom before calling `overtone_enhance`.

## Edit and exchange a session

Select by ID after paging projects. For a new session supply name and the intended tempo. Read meta and target tracks at a consistent revision, then inspect dependent clips and notes. Preserve record IDs and unrelated fields. For put, serialize the complete updated record as a string using the structure read from that section. Group related edits atomically. Check references before deleting a clip or track. Reuse a request_id only for an identical retry. After a conflict reread, merge and issue a new request ID. Read back edited sections before rendering.

For authorized MIDI input select the MIDI track and encode chunks within the base64 character limit. Start at offset zero. Follow acknowledged offsets and revisions, keep each chunk retry identical and set done only on the final chunk. On an ambiguous timeout check the clip before restarting. Verify note count, start position, duration and tempo. For export follow returned offsets until complete, reconstruct the MIDI bytes in order and reopen to check timing. Stop on a repeated offset or revision change.

For a listening copy select fluidsynth with its SoundFont available or builtin for portable preview. Use auto if fallback is acceptable. Check stereo duration and clipping. Compare Canvas playback separately because the browser rack may differ from the MIDI render.

## Manage audio engines and live mastering

Call `backend_status` first to inspect live readiness for `fluidsynth` (LGPL-2.1 + open GM SoundFont `.sf2`), `overtone` (`fakerybakery/overtone`, Apache-2.0, auto-detects Core's `optional_ecosystem_packs/audio.overtone` or app-local `data/runtime/overtone/`), and `ace_step` (ACE-Step 1.5 local loopback Omni/ACE service or `acemusic` CLI).

Install an engine explicitly with `backend_install` and `accept_license: true`. All downloads, git clones, isolated venvs, pip caches, and temp staging live strictly under `data/runtime/` off the `C:` drive; `C:` paths, symlinks, and `..` traversals are rejected. Call `backend_remove` to uninstall an app-managed `data/runtime/` installation without touching system PATH tools or Core packs.

- **FluidSynth + SoundFont:** After `backend_install(backend="fluidsynth", accept_license=true)`, `midi_render(engine="fluidsynth")` automatically discovers `data/runtime/soundfonts/*.sf2` and renders real SoundFont stereo WAVs.
- **Overtone 48 kHz Mastering:** Call `overtone_enhance` with `project_id` and a project-local `input_wav_path` (under `data/`) to run the installed Overtone CLI/venv and register the enhanced 48 kHz `.wav` as a project `audio_refs` record.
- **ACE-Step 1.5 Live Rendering:** Call `ace_flash_render` with `project_id` and `prompt` (plus optional `lyrics`, `duration_seconds`, `bpm`, `seed`). It submits live generation to `ROCKO_ACE_URL` / local loopback ACE-Step / Omni service or an installed `acemusic` CLI and imports the resulting WAV straight into the project's `tracks`, `clips`, and `audio_refs`. If ACE-Step is not loaded, it returns a structured `runtime_unavailable` error and never fakes audio.

## Prepare optional packs

Read pack_list and use pack_update_plan to inspect side-by-side installation and rollback. Record only verified versions via pack_set. A toggle cannot establish installation. For an original ACE brief match the project BPM, meter and duration. Choose gguf with a supported quant for a lightweight plan or pytorch for studio score work. Review runtime gaps and return the plan separately from any rendered audio.

## Canvas workflow

Use `project_list` or `project_create` first. Use `project_read` for project metadata and the `tracks`, `clips`, `notes`, or `audio_refs` sections. Read more records by increasing `offset` by the actual number returned until it reaches `total`. When `project_list` returns `next_offset`, pass it as `offset` for the remainder.

## Generate a game SFX WAV

Call `sfx_generate` with `project_id`, a preset, and an optional 32-bit unsigned seed (default 0). Presets are `pickup`, `laser`, `explosion`, `powerup`, `hit`, `jump`, `blip`, `click`, and `custom`.

```json
{"project_id":"proj-example","preset":"jump","seed":24,"pitch_slide":8,"envelope":{"attack":0.004,"sustain":0.06,"decay":0.16}}
```

The offline synth implements jsfxr-style synthesis based on the Unlicense design. Overrides include `waveform` (`square`, `sawtooth`, `triangle`, `sine`, or `noise`), `frequency_hz` (20–12000), `pitch_slide` (−24 to 24 octaves per second), and `envelope` (attack, sustain, and decay each scale from 0.001 to 2 seconds). Identical settings render identical 44.1 kHz, 16-bit, mono WAVs on the same runtime. The receipt contains the app-relative path under `data/outputs/sfx/`, SHA-256, sample format, and byte count. Pass the local WAV and SHA-256 to the consuming app.

## Set a track's FX rack

Read the track and project revision with `project_read`, then call `fx_chain_set`.

```json
{"project_id":"proj-example","track_id":"t-synth","expected_revision":2,"chain":[{"type":"lowpass","params":{"frequency":1200,"q":0.8}},{"type":"delay","params":{"delay_time":0.25,"feedback":0.32,"wet":0.2}}]}
```

The chain can contain up to six effects. An empty list clears it. Defaults fill omitted parameters.

| Effect | Parameters |
| --- | --- |
| reverb | `decay` in seconds, `wet` mix |
| delay | `delay_time` in seconds, `feedback`, `wet` mix |
| chorus | `rate` in Hz, `depth` in seconds, `wet` mix |
| bitcrusher | `bits`, `wet` mix |
| lowpass | `frequency` in Hz, `q` |
| compressor | `threshold` in dB, `ratio`, `attack` and `release` in seconds |

The rack is stored as `fx_chain` in the track record. A stale revision returns `daw.revision_conflict` with `current_revision`. Reload the current track before retrying. The Tone.js-inspired graph uses native Web Audio and runs during Canvas playback.

Use `project_edit` for other changes with a stable `request_id` and the latest revision. Use `midi_import`, `midi_export`, or `midi_render` for MIDI exchange or stereo WAV mixes. Use `ace_flash_plan` to prepare an ACE Music V1 Flash brief, and `pack_list`, `pack_set`, or `pack_update_plan` to manage local companion preferences.

## Input reference

Send one closed JSON object per call. In the signatures below, a question mark marks an optional key. All other keys are required. Omit the question marks on the wire. Brackets denote arrays, ≤ limits item or character counts, two dots give inclusive bounds and vertical bars separate choices. Send enum labels as strings and numeric resolutions as integers. Empty braces mean no inputs.

### project_list

List saved DAW projects.

`{offset?:integer 0..200}`

### project_create

Create a new multi-track DAW project.

`{name:text≤120, bpm?:integer 20..320}`

### project_read

Read a project section (meta, tracks, clips, notes, audio_refs) with bounded pagination.

`{project_id:text≤64, section:meta|tracks|clips|notes|audio_refs, offset?:integer 0..∞, limit?:integer 1..500}`

### project_edit

Apply atomic, idempotent, revision-checked edits to tracks, clips, notes, audio_refs, or meta.

`{project_id:text≤64, expected_revision:integer 1..∞, request_id:text≤128, edits:[{op:put|delete, section:meta|tracks|clips|notes|audio_refs, id:text≤64, record?:text≤4096}]≤250}`

### midi_import

Import a Standard MIDI File in base64 chunks into a MIDI track clip.

`{project_id:text≤64, expected_revision:integer 1..∞, request_id:text≤128, track_id:text≤64, offset:integer 0..∞, base64:text≤24000, done:boolean}`

### midi_export

Export a project's MIDI tracks as a Standard MIDI File in base64 chunks.

`{project_id:text≤64, offset?:integer 0..∞}`

### midi_render

Render project MIDI to stereo 44.1 kHz WAV via FluidSynth+SoundFont (default), built-in zero-dependency polyphonic synth ('builtin'), or automatic fallback ('auto').

`{project_id:text≤64, engine?:fluidsynth|builtin|auto}`

### pack_list

List optional companion DAW sub-packs (analysis, FX/pedalboard, synths, HeartMuLa, ACE Music V1 Flash GGUF/Studio, Deformer) and their statuses.

`{}`

### pack_set

Update an optional companion sub-pack's enabled toggle or recorded installation/update status.

`{pack_id:text≤48, enabled?:boolean, status?:unknown|missing|installed|disabled|update_available|failed, installed_version?:text≤40, available_version?:text≤40, checked_at?:text≤64}`

### pack_update_plan

Return safe side-by-side upgrade & rollback instructions for an optional companion sub-pack.

`{pack_id:text≤48}`

### ace_flash_plan

Build a ready-to-run ACE Music V1 Flash song plan (GGUF lightweight or PyTorch/vLLM studio) bound to a DAW project's BPM and check local acemusic runtime presence.

`{project_id:text≤64, description:text≤1000, lyrics?:text≤8000, language?:text≤24, key?:text≤32, meter?:text≤16, bpm?:integer 20..320, duration_seconds?:integer 10..360, backend?:gguf|pytorch, quant?:flash-q4|flash-q8|flash-f16, abc_score?:text≤8000}`

### sfx_generate

Synthesize a deterministic arcade effect and save a 44.1 kHz PCM WAV.

`{project_id:text≤64, preset?:pickup|laser|explosion|powerup|hit|jump|blip|click|custom, seed?:integer 0..4294967295, waveform?:square|sawtooth|triangle|sine|noise, frequency_hz?:number 20..12000, pitch_slide?:number -24..24, envelope?:{attack?:number 0.001..2, sustain?:number 0.001..2, decay?:number 0.001..2}}`

### fx_chain_set

Replace the ordered Web Audio effects on one track using the project revision.

`{project_id:text≤64, track_id:text≤120, expected_revision:integer 1..∞, chain:[{type:reverb|delay|chorus|bitcrusher|lowpass|compressor, params?:{decay?:number 0.1..4, wet?:number 0..1, delay_time?:number 0.01..1, feedback?:number 0..0.85, rate?:number 0.1..8, depth?:number 0..0.01, bits?:integer 2..16, frequency?:number 20..20000, q?:number 0..24, threshold?:number -100..0, ratio?:number 1..20, attack?:number 0..1, release?:number 0..1}}]≤6}`

### backend_status

Inspect live readiness and local paths for FluidSynth+SoundFont, Overtone 48 kHz (Core pack or local), and ACE-Step 1.5 native bridge.

`{backend?:fluidsynth|overtone|ace_step}`

### backend_install

1-click install FluidSynth GM SoundFont, Overtone 48 kHz venv, or ACE-Step bridge off C: under `data/runtime/` with `accept_license=true`.

`{backend:fluidsynth|overtone|ace_step, accept_license?:boolean, force?:boolean, soundfont_preset?:generaluser_gs|timgm6mb|musescore_general, timeout_seconds?:integer 10..600}`

### backend_remove

Remove an app-managed backend under `data/runtime/` without touching system PATH tools or Core packs.

`{backend:fluidsynth|overtone|ace_step}`

### overtone_enhance

Run installed Overtone 48 kHz mastering on a project WAV file and save the enhanced 48 kHz WAV into the DAW project.

`{project_id:text≤64, input_wav_path:text≤240, output_name?:text≤80, model?:base|small, steps?:integer 1..16, fp16?:boolean, timeout_seconds?:integer 10..600}`

### ace_flash_render

Submit a live music render to Agent Rocko's local ACE-Step/Omni service or `acemusic` CLI and import the produced WAV into the DAW project.

`{project_id:text≤64, prompt:text≤1000, lyrics?:text≤8000, duration_seconds?:integer 5..360, bpm?:integer 20..320, seed?:integer 0..4294967295, model?:text≤64, timeout_seconds?:integer 10..600}`

### chord_progression_generate

Generate playable MIDI chord progressions across 12 keys, 6 modes, classic presets, or custom Roman numerals.

`{root?:C|C#|Db|D|D#|Eb|E|F|F#|Gb|G|G#|Ab|A|A#|Bb|B, scale?:major|minor|dorian|mixolydian|phrygian|lydian, preset?:pop_I_V_vi_IV|jazz_ii_V_I|cinematic_i_VI_III_VII|techno_i_bVII_bVI_V|ambient_I_iii_vi_IV|custom, numerals?:[text≤12]≤16, octave?:integer 1..6, voicing?:close|open|seventh|bass_and_triad, beats_per_chord?:number 0.5..16, velocity?:integer 1..127, ppq?:integer 96..960}`

### audio_meter

Analyze a PCM WAV file for peak dBFS, RMS dBFS, crest factor, clipping sample count, and mastering headroom verdict.

`{wav_path:text≤260, clip_threshold_dbfs?:number -6..0}`
