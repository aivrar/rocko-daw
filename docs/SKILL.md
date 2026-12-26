---
name: rocko-daw
description: "Work with Rocko DAW projects, generate game effects, and configure per-track playback racks."
---

# Rocko DAW tools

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
