---
name: rocko-daw
description: "Edit revisioned DAW projects, exchange MIDI, render WAVs, design arcade effects, configure playback racks and plan ACE Flash sessions."
---

# Rocko DAW

## Edit and exchange a session

Select by ID after paging projects. For a new session supply name and the intended tempo. Read meta and target tracks at a consistent revision, then inspect dependent clips and notes. Preserve record IDs and unrelated fields. For put, serialize the complete updated record as a string using the structure read from that section. Group related edits atomically. Check references before deleting a clip or track. Reuse a request_id only for an identical retry. After a conflict reread, merge and issue a new request ID. Read back edited sections before rendering.

For authorized MIDI input select the MIDI track and encode chunks within the base64 character limit. Start at offset zero. Follow acknowledged offsets and revisions, keep each chunk retry identical and set done only on the final chunk. On an ambiguous timeout check the clip before restarting. Verify note count, start position, duration and tempo. For export follow returned offsets until complete, reconstruct the MIDI bytes in order and reopen to check timing. Stop on a repeated offset or revision change.

For a listening copy select fluidsynth with its SoundFont available or builtin for portable preview. Use auto if fallback is acceptable. Check stereo duration and clipping. Compare Canvas playback separately because the browser rack may differ from the MIDI render.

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
