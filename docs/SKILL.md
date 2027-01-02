---
name: rocko-daw
description: "Native Rocko DAW project editing, brief-driven music production, sample analysis, MIDI, mixing, arrangement and long audio rendering."
---

# Rocko DAW

Use the native tools throughout the session. The core requires only Python stdlib. Optional engines run via discovered local installations. Store app data, runtime caches and source media outside C: and /mnt/c. All tool calls use closed JSON objects. Tool replies are bounded to 36,000 UTF-8 bytes.

Read the project ID and revision before edits, and use a unique request_id for each logical revision-checked operation. Retry the identical request after an ambiguous timeout. On a revision conflict, reread the project and merge the change before issuing a new request_id. Some legacy write tools accept only expected_revision or implicitly use the current revision, as indicated in their signatures.

## Universal-Genre Autonomous Production Playbook (v2.1.0 — 19 Genres)

Rocko DAW composes, arranges, mixes, and masters **any of 19 authentic genres** (`dark_minimal_techno`, `melodic_techno`, `dub_techno`, `house`, `dnb`, `dubstep`, `trap_808`, `boom_bap`, `lofi_hiphop`, `synthwave`, `rock`, `metal`, `jazz`, `funk_soul`, `orchestral`, `pop`, `ambient`, `cinematic`, `experimental`) — never defaulting non-techno styles to Berlin techno.

1. Call `project_create` with a name and genre-appropriate BPM (or call `producer_session(action="status")` to inspect all 19 genres, engines, and separators).
2. Call `producer_session` with `action="plan"`, `project_id`, your chosen `style`/`genre` (or natural-language `prompt`, optional `root`, `scale` from 18 scales, `meter` like `4/4`, `3/4`, `6/8`, `5/4`, `7/8`, `bars`, `seed`, and `engine="midi_composer"` for multi-section editable MIDI tracks). Inspect `musical_brief`, `tracks`, `markers`, and `provenance`.
3. Call `producer_session` with `action="commit"` (plus `expected_revision` and unique `request_id`). For acoustic/band/jazz/orchestral/hip-hop/rock/metal/dnb/pop/experimental genres (or any genre with `compose_mode="midi"`), this composes **distinct multi-section MIDI tracks** with voice-led harmony (`SATB`, jazz rootless A/B, drop-2, power chords, orchestral divisi, guitar voicings), genre-accurate pockets (MPC swing, Dilla drunk, jazz triplet, funk 16th, odd meters, drummer limb limits & phrase fills), CC1/CC11/CC64 expression curves, `TimeMap`, C99 pro FX chains, and a Master Bus (`t-master`) profile.
4. Enrich or customize parts with `midi_transform` (`generate_chords`, `generate_bass`, `generate_drums`, `generate_motif`, `arpeggiate`, `apply_groove`, `strum`, `legato`, `cc_ramp`), `instrument_action` (`native_va` 18 PolyBLEP presets, `fluidsynth`, optional off-`C:` `sfz` Salamander/VSCO2/Virtuosity, `surge_xt`, `vst3`, Pro `sampler`), `sfx_generate` (12 stereo 24-bit cinematic/acoustic Foley presets), `stem_split` (`studio_htdemucs_6s` 6-stem or `studio_htdemucs_ft`), or `ace_flash_render` (`text2music`/`cover`/`repaint`/`lego`/`extract`/`complete` with `ai-ace-base`).
5. Call `producer_session(action="audition", ...)` and `revise` if needed, tune the Master Bus with `master_action`, and export via `arrangement_render` (`wav` 16/24/32-bit float or `flac` 16/24-bit, with 4× lookahead true-peak limiting `<= -1.0 dBTP`).

For 15-minute to 3-hour long-form sessions, combine `sample_prep`, `media_analyze`, and `arrangement_plan` / `arrangement_apply` with the same brief, key, voice budget, and seed.

## Producer actions

| Action | Required fields and behavior |
| --- | --- |
| status | No project required. Reports available styles, engines and separators. |
| plan | project_id and optional brief settings. Returns musical_brief, buses, aux returns, tracks, markers, chords and preserved tracks. Settings (style, bpm, root, scale, bars) are in musical_brief. Full placements and flattened automation points are in provenance. Preview rack parameters are shown directly on effect records; committed racks use params objects. |
| commit | project_id, expected_revision, request_id and chosen brief settings. Atomic render/commit, gives creation counts and provenance. |
| generate_takes | project_id, expected_revision, request_id; optional target_track_id, preset, engine, prompt, num_takes (2-4), bars (2-16 synth), duration_seconds (8-120 ACE), base_seed and start_tick. Ranks candidates in context, places the best take, retains alternate sources. The group ID is in provenance.take_group_id. |
| promote_take | project_id, expected_revision, request_id, audio_ref_id and either active_clip_id or track_id. Chooses another ranked source without relocating the clip. |
| audition | project_id; optional prompt, max_foreground_melodies and render_preview. Read-only project analysis. Optional preview uses a temporary render, then removes it. |
| revise | project_id, expected_revision, request_id and new prompt. Returns changes, clips_muted, clips_removed, musical_brief, provenance and resulting audition_metrics. |

Brief settings include style, prompt, bpm, root, scale, bars and max_foreground_melodies. The dark minimal voice budget is capped at one. The native scorer combines technical, tempo, key, seam, optional offline CLAP similarity and contextual compatibility. Avoid low-end-heavy melodic scraps, weak bleed and redundant primary melodies.

### Audio Quality Guardrails (v1.5.2)

- **Never varispeed rhythmic or melodic stems**: `sample_prep(pitch_semitones=...)` resamples playback speed and shifts BPM off the project grid (`warning:varispeed_tempo_shifted`). Regenerate in-key or author in-scale MIDI instead.
- **Never over-boost weak neural separation bleed**: external stems below `-32 dBFS` RMS are cumulatively capped at `+14 dB` across re-prep passes (`warning:bleed_gain_capped`), and warnings/pitch tags carry over automatically. Run `media_analyze(save_to_ref=True)` on every external/non-synth audio ref before auditing so key, tempo, and bleed guardrails verify it.
- **Stay strictly in-key and clean in resonance**: `producer_session(action="audition")` flags unanalyzed external refs, varispeed drift, weak bleed boosts, audio/synth/MIDI key clashes (including tonal `dark_drone`), BPM mismatches, `lowpass` `q > 1.8`, stacked `eq3` mid boosts `> +3.5 dB` (`700–4500 Hz`) across tracks, buses, and aux returns, and looped 1-bar risers. `revise` enforces the same foreground test and preserves low-drone filters without opening existing lowpasses.
- **Rich dark harmonic + low-drone workflow**: combine native Berlin kick, sidechained sub rumble, hats/perc, and evolving 4-bar `dark_drone` / `acid_ostinato` / `phrygian_stab` with strictly scale-locked multi-bar FluidSynth GM MIDI tracks (e.g. Bowed Cello `42`, Warm Pad `89`, Sweep Pad `95`, Atmosphere `99`, Echoes `102`, Saw Lead `81`), keeping foreground melodies in call-and-response (`<= 1` foreground melody at a time in minimal mode) and `lowpass` `Q <= 1.6`.
- **Large render analysis**: `media_analyze` accepts validated `data/renders/*.wav` files up to 4 GiB via bounded 60-second prefix decoding.

## Complete tool reference (39 tools)

Required fields are listed without a question mark. Optional fields have a question mark. Use actual JSON keys without question marks, strings for enum choices, and arrays for list fields. Bounds are inclusive.


### project_list

Read a page of project IDs, names and revisions. Follow next_offset.

**Effect** Read-only.

`{offset?:integer 0..inf}`


### project_create

Create an empty, revisioned project and return its ID and initial revision.

**Effect** Project or app write.

`{name:text<=120, bpm?:integer 20..320}`


### project_read

Read one section at a consistent revision. Each record is a JSON-encoded string. Advance offset by the number returned until total; repeated calls can paginate large sessions. Meta includes native producer brief and provenance when available.

**Effect** Read-only.

`{project_id:text<=64, section:meta|tracks|clips|notes|audio_refs|automation|markers, offset?:integer 0..inf, limit?:integer 1..500}`


### project_edit

Atomically put or delete complete records. For put, record is a JSON string containing the full object including its ID. Preserve unrelated fields and validate referenced tracks, clips, notes, sources, buses and sends. Setting `bpm` on `meta/project` updates the timeline at tick zero and preserves later tempo changes. An explicit `meta/timeline` in the same batch takes precedence.

**Effect** Project or app write.

`{project_id:text<=64, expected_revision:integer 1..inf, request_id:text<=128, edits:[{op:put|delete, section:meta|tracks|clips|notes|audio_refs|automation|markers, id:text<=120, record?:text<=16384}]<=250}`


### clip_action

Delete, duplicate or split one clip, or clear a MIDI track's notes. Supply clip_id for clip actions, split_tick for split, track_id for clear_track_notes. Splitting preserves source offset and loop phase.

**Effect** Project or app write.

`{project_id:text<=64, expected_revision:integer 1..inf, request_id:text<=128, action:delete|duplicate|split|clear_track_notes, clip_id?:text<=120, track_id?:text<=120, split_tick?:integer 0..48000000}`


### track_action

Rename, delete, reorder or duplicate tracks; create buses/aux/sampler tracks; set routing; freeze, unfreeze, bounce in place or export stems. Supply track_id except for creation and multi-track export. Supply action-specific fields. Freeze and bounce render audio and update the project; export_stems writes files.

**Effect** Project or app write.

`{project_id:text<=64, expected_revision:integer 1..inf, request_id:text<=128, track_id?:text<=120, action:rename|delete|reorder|duplicate|create_bus|set_routing|freeze|unfreeze|bounce_in_place|export_stems, name?:text<=80, order?:integer 0..inf, kind?:bus|aux|sampler, output_bus_id?:text<=120, sends?:[{bus_id:text<=120, level:number 0..1.5, pre_fader:boolean}]<=8, sidechain_source_track_id?:text<=120, bit_depth?:16|24, sample_rate?:44100|48000, track_ids?:[text<=120]<=24}`


### midi_transform

Transform existing MIDI notes (`quantize`, `humanize`, `transpose`, `scale_snap`, `velocity_curve`, `apply_groove`, `strum`, `legato`) OR generate new voiced chords, basslines, limb-constrained drums with fills, antecedent-consequent motifs, arpeggios, and CC1/CC11/CC64 expression ramps (`generate_chords`, `generate_bass`, `generate_drums`, `generate_motif`, `arpeggiate`, `cc_ramp`) on a selected track or clip. Supports all 18 scales, 12 voicings, and 12 genre pockets.

**Effect** Project or app write.

`{project_id:text<=64, expected_revision:integer 1..inf, request_id:text<=128, track_id?:text<=120, clip_id?:text<=120, action:quantize|humanize|transpose|scale_snap|velocity_curve|apply_groove|strum|legato|generate_chords|generate_bass|generate_drums|generate_motif|arpeggiate|cc_ramp, groove?:text<=32, amount?:number 0..1, voicing?:text, style?:text<=32, bars?:integer 1..256, numerals?:[text<=16]<=32, pattern?:text<=32, cc?:integer 0..127, params_json?:text<=16384, ...}`


### midi_import

Import a Standard MIDI File into a track in base64 chunks. Start at offset zero, follow acknowledged offsets and revisions, and set `done` on the final chunk. Dense controller, pitch bend and pressure data can span multiple aligned clips. Check `warnings` and `clips_imported`. Keep the main `clip_id` and its numbered expression clips together when moving the performance.

**Effect** Project or app write.

`{project_id:text<=64, expected_revision:integer 1..inf, request_id:text<=128, track_id:text<=64, offset:integer 0..inf, base64:text<=24000, done:boolean}`


### midi_export

Export notes and expression from MIDI and sampler tracks as base64 pages. Assemble in offset order and verify `done` and revision consistency.

**Effect** Read-only.

`{project_id:text<=64, offset?:integer 0..inf}`


### midi_render

Write a stereo WAV of project MIDI using the project tempo map. FluidSynth uses an available GM SoundFont. The built-in synth also serves as the fallback for `auto`. It limits each render to 600 seconds including release tails, 50,000 note events and a processing budget of 7,200 summed voice seconds. Check `truncated` and `warnings` before using the file as a complete render.

**Effect** Render/file write.

`{project_id:text<=64, engine?:fluidsynth|builtin|auto}`


### pack_list

Read optional companion pack configuration and recorded installation status.

**Effect** Read-only.

`{}`


### pack_set

Update pack enablement or verified installation/version status. Bumps the app state watermark.

**Effect** Project or app write.

`{pack_id:text<=48, enabled?:boolean, status?:unknown|missing|installed|disabled|update_available|failed, installed_version?:text<=40, available_version?:text<=40, checked_at?:text<=64}`


### pack_update_plan

Read side-by-side upgrade and rollback steps for an optional pack.

**Effect** Read-only.

`{pack_id:text<=48}`


### ace_flash_plan

Prepare a project-bound ACE Music V1 Flash brief and inspect runtime detection. Returns a plan, no audio.

**Effect** Read-only.

`{project_id:text<=64, description:text<=1000, lyrics?:text<=8000, language?:text<=24, key?:text<=32, meter?:text<=16, bpm?:integer 20..320, duration_seconds?:integer 10..360, backend?:gguf|pytorch, quant?:flash-q4|flash-q8|flash-f16, abc_score?:text<=8000}`


### sfx_generate

Generate deterministic 44.1 kHz mono 16-bit arcade SFX (`pickup`, `laser`, `explosion`, `powerup`, `hit`, `jump`, `blip`, `click`, `custom`) OR 12 layered stereo 24-bit cinematic/acoustic Foley & transition SFX (`riser_cinematic`, `impact_boom`, `whoosh_sweep`, `vinyl_crackle`, `rain_ambience`, `room_tone`, `tape_stop`, `sub_drop`, `reverse_swell`, `crowd_swell`, `metallic_scrape`, `heart_pulse`).

**Effect** Render/file write.

`{project_id:text<=64, preset?:pickup|...|riser_cinematic|impact_boom|whoosh_sweep|vinyl_crackle|rain_ambience|room_tone|tape_stop|sub_drop|reverse_swell|crowd_swell|metallic_scrape|heart_pulse, seed?:integer 0..4294967295, duration_s?:number 0.2..16, sample_rate?:44100|48000, intensity?:number 0.1..1, waveform?:..., frequency_hz?:..., pitch_slide?:..., envelope?:...}`


### fx_chain_set

Replace a track's or Master Bus (`t-master`) ordered rack at expected_revision. Up to 12 effects (10 legacy + 14 pro C99 DSP inserts: `eq_pro`, `comp_pro`, `multiband_comp`, `limiter_tp`, `reverb_pro`, `delay_pro`, `saturator_os`, `transient_shaper`, `ms_imager`, `mod_fx`, `deesser`, `amp_cab`, `bitcrusher_pro`, `vst3_plugin`). Use an empty chain to clear. For pro inserts pass `params: {params_json: "..."}` or top-level `chain_json`. Track sends and sidechain source are set by track_action or project_edit.

**Effect** Project or app write.

`{project_id:text<=64, track_id:text<=120, expected_revision:integer 1..inf, chain?:[{type:eq3|compressor|lowpass|highpass|saturator|delay|reverb|chorus|bitcrusher|limiter|eq_pro|comp_pro|multiband_comp|limiter_tp|reverb_pro|delay_pro|saturator_os|transient_shaper|ms_imager|mod_fx|deesser|amp_cab|bitcrusher_pro|vst3_plugin, enabled?:boolean, params?:{..., params_json?:text<=4000}}]<=12, chain_json?:text<=16384}`


### backend_status

Probe installed FluidSynth, Overtone, ACE-Step and Groova runtimes and readiness.

**Effect** Read-only.

`{backend?:fluidsynth|overtone|ace_step|groova_music}`


### backend_install

Explicitly install an app-managed backend after accepting its license. Installs and stages media under app runtime storage off C:.

**Effect** Project or app write.

`{backend:fluidsynth|overtone|ace_step|groova_music, accept_license?:boolean, force?:boolean, soundfont_preset?:generaluser_gs|timgm6mb|musescore_general, timeout_seconds?:integer 10..600}`


### backend_remove

Uninstall only app-managed backend files, preserving shared and system installations.

**Effect** Project or app write.

`{backend:fluidsynth|overtone|ace_step|groova_music}`


### overtone_enhance

Use installed Overtone to master a project-local WAV to 48 kHz and register the resulting audio reference.

**Effect** Project or app write.

`{project_id:text<=64, input_wav_path:text<=240, output_name?:text<=80, model?:base|small, steps?:integer 1..16, fp16?:boolean, timeout_seconds?:integer 10..600}`


### ace_flash_render

Submit the brief to a detected local ACE-Step/Omni service or CLI, then import audio, track and clip. Returns runtime_unavailable if unavailable.

**Effect** Project or app write.

`{project_id:text<=64, prompt:text<=1000, lyrics?:text<=8000, duration_seconds?:integer 5..360, bpm?:integer 20..320, seed?:integer 0..4294967295, model?:text<=64, timeout_seconds?:integer 10..600, start_tick?:integer 0..48000000}`


### groova_render

Generate through the installed local Groova Music backend, with explicit non-commercial license acceptance where required. Imports the resulting audio, track and clip.

**Effect** Project or app write.

`{project_id:text<=64, prompt:text<=8192, lyrics?:text<=24000, cot?:boolean, accept_non_commercial_license?:boolean, timeout_seconds?:integer 10..600}`


### chord_progression_generate

Generate voiced chord labels and playable MIDI events from the root/scale, a preset or custom Roman numerals. Read-only.

**Effect** Read-only.

`{root?:C|C#|Db|D|D#|Eb|E|F|F#|Gb|G|G#|Ab|A|A#|Bb|B, scale?:major|minor|dorian|mixolydian|phrygian|lydian|harmonic_minor|melodic_minor|pentatonic_minor|pentatonic_major|blues|whole_tone|diminished_hw|diminished_wh|hirajoshi|double_harmonic|locrian|lydian_dominant, preset?:pop_I_V_vi_IV|jazz_ii_V_I|cinematic_i_VI_III_VII|techno_i_bVII_bVI_V|ambient_I_iii_vi_IV|custom, numerals?:[text<=12]<=16, octave?:integer 1..6, voicing?:close|open|seventh|bass_and_triad, beats_per_chord?:number 0.5..16, velocity?:integer 1..127, ppq?:integer 96..960}`


### audio_meter

Measure peak, true peak, integrated LUFS, RMS, crest, stereo correlation, clipping and headroom on integer PCM or IEEE float WAV audio. Reads project data or an authorized off-C: workspace.

**Effect** Read-only.

`{wav_path:text<=260, clip_threshold_dbfs?:number -6..0}`


### sample_prep

Provide exactly one source (audio_ref_id, relative_path or synth_preset). Trim, pitch, reverse, filter, loop-crossfade, normalize and optionally place on a track. Registers a WAV source. For loopable stems use seamless_loop_ms=40 (or loop_crossfade_ms=40) with fade_in_ms=0 and fade_out_ms=0. trim_silence optionally removes trailing silence before loop extraction.

**Effect** Project or app write.

`{project_id:text<=64, audio_ref_id?:text<=120, relative_path?:text<=260, synth_preset?:techno_kick_4x4|sub_rumble|minimal_hats|industrial_perc|phrygian_stab|acid_ostinato|dark_drone|noise_riser|sub_impact|trap_808_sub|breakbeat_kit|house_clap_shaker|reese_bass|fm_pluck_arp|deep_sub_pulse|shimmer_pad|vinyl_foley_air|metallic_bell_hit|reverse_cymbal_swell|tape_stop_downer, name?:text<=80, role?:kick|rumble|hats|perc|bass|synth|pad|chord|riser|impact|fx|other, bpm?:integer 20..320, target_bars?:number 0.25..64, root?:text<=4, scale?:major|minor|dorian|mixolydian|phrygian|lydian|harmonic_minor|melodic_minor|pentatonic_minor|pentatonic_major|blues|whole_tone|diminished_hw|diminished_wh|hirajoshi|double_harmonic|locrian|lydian_dominant, seed?:integer 0..4294967295, sample_rate?:44100|48000, trim_start_s?:number 0..inf, trim_end_s?:number 0.001..inf, pitch_semitones?:number -24..24, reverse?:boolean, highpass_hz?:number 20..12000, lowpass_hz?:number 20..20000, seamless_loop_ms?:number 0..500, fade_in_ms?:number 0..5000, fade_out_ms?:number 0..5000, normalize_peak_db?:number -24..0, place_on_track_id?:text<=120, loop_crossfade_ms?:number 0..500, trim_silence?:boolean}`


### media_analyze

Analyze a WAV by reference or relative path for estimated BPM/key, role, loudness, bands, loop seam and ranking. Pure DSP by default; local CLAP may run for a writable save if available. save_to_ref requires project_id, audio_ref_id, expected_revision and request_id.

**Effect** Action-dependent.

`{project_id?:text<=64, expected_revision?:integer 1..inf, request_id?:text<=128, audio_ref_id?:text<=120, relative_path?:text<=260, save_to_ref?:boolean, prompt?:text<=1000, target_bpm?:integer 20..320, target_key?:text<=24}`


### producer_session

Native brief-driven producer. See action reference below.

**Effect** Action-dependent.

`{project_id?:text<=64, expected_revision?:integer 1..inf, request_id?:text<=128, action:status|plan|commit|generate_takes|promote_take|audition|revise, style?:dark_minimal_techno|melodic_techno|dub_techno|house|dnb|dubstep|trap_808|boom_bap|lofi_hiphop|synthwave|rock|metal|jazz|funk_soul|orchestral|pop|ambient|cinematic|experimental, genre?:dark_minimal_techno|melodic_techno|dub_techno|house|dnb|dubstep|trap_808|boom_bap|lofi_hiphop|synthwave|rock|metal|jazz|funk_soul|orchestral|pop|ambient|cinematic|experimental, prompt?:text<=1000, bpm?:integer 20..320, root?:text<=4, scale?:text<=16, bars?:integer 2..128, engine?:auto|ace_step|synth_kit|midi_composer, meter?:text<=16, compose_mode?:auto|midi|synth, seed?:integer 0..4294967295, preset?:text<=64, num_takes?:integer 2..4, duration_seconds?:integer 8..120, base_seed?:integer 0..4294967295, target_track_id?:text<=120, start_tick?:integer 0..48000000, track_id?:text<=120, active_clip_id?:text<=120, audio_ref_id?:text<=120, max_foreground_melodies?:integer 1..3, render_preview?:boolean}`


### stem_split

Split a source reference or relative path. auto selects an available tier; instant_dsp is built in, studio_htdemucs and premium_roformer use optional local neural environments. Can place stems on tracks and mute an identified source clip.

**Effect** Project or app write.

`{project_id:text<=64, audio_ref_id?:text<=120, relative_path?:text<=260, bpm?:integer 20..320, start_tick?:integer 0..48000000, place_on_tracks?:boolean, mute_source_clip_id?:text<=120, quality_mode?:auto|instant_dsp|studio_htdemucs|premium_roformer}`


### audio_import_chunk

Upload authorized WAV/audio by successive base64 pages. Reuse upload_id, follow next_offset and revisions, set done on final chunk. Optionally register/place the result on a track.

**Effect** Project or app write.

`{project_id:text<=64, expected_revision:integer 1..inf, request_id:text<=128, upload_id:text<=64, offset:integer 0..inf, base64:text<=32000, done:boolean, name?:text<=80, role?:kick|rumble|hats|perc|bass|synth|pad|chord|riser|impact|fx|other, track_id?:text<=120, start_tick?:integer 0..48000000}`


### automation_set

Create or replace an automation lane on a track at expected_revision. Supply points (tick, value, curve) or delete=true; optional lane_id and enabled. Curves are step, linear or exp.

**Effect** Project or app write.

`{project_id:text<=64, track_id:text<=120, param:lowpass_hz|lowpass_q|highpass_hz|gain_db|pan|reverb_wet|delay_wet|sidechain_depth, lane_id?:text<=120, expected_revision:integer 1..inf, enabled?:boolean, delete?:boolean, points?:[{tick:integer 0..48000000, value:number, curve?:linear|exp|step}]<=500}`


### arrangement_plan

Read-only, paginated long-form plan (0.5 to 240 minutes). Provide a sample_bank or use project audio references. Pass the producer musical_brief directly, or provide a prompt and voice-budget override. These affect roles, tension, filter curves and deterministic choices. The project brief supplies default root and scale. Follow next_section_offset; unknown full mixes occupy only an isolated source lane when no classified bank exists.

**Effect** Read-only.

`{project_id:text<=64, genre?:dark_minimal_techno|melodic_techno|dub_techno|house|dnb|dubstep|trap_808|boom_bap|lofi_hiphop|synthwave|rock|metal|jazz|funk_soul|orchestral|pop|ambient|cinematic|experimental, duration_minutes?:number 0.5..240, bpm?:integer 20..320, root?:text<=4, scale?:major|minor|dorian|mixolydian|phrygian|lydian|harmonic_minor|melodic_minor|pentatonic_minor|pentatonic_major|blues|whole_tone|diminished_hw|diminished_wh|hirajoshi|double_harmonic|locrian|lydian_dominant, seed?:integer 0..4294967295, section_offset?:integer 0..inf, section_limit?:integer 1..40, sample_bank?:[{audio_ref_id:text<=120, role?:text<=32, bars?:number 0.001..inf, name?:text<=80}]<=128, prompt?:text<=1000, brief?:{density?:minimal|balanced|dense, darkness?:number, drive?:number, harmonic_mode?:pedal|modal|progressive, max_foreground_melodies?:integer, root?:text, scale?:text, style?:text, bpm?:integer, bars?:integer, kick_entry_bar?:integer, avoid?:[text]}, max_foreground_melodies?:integer 1..3}`


### arrangement_apply

Apply the complete deterministic plan atomically in one revision-checked request. Use the same genre, duration, key, seed, prompt/brief and sample bank as the preview. replace_generated replaces planner clips/lanes; manual edits are preserved.

**Effect** Project or app write.

`{project_id:text<=64, expected_revision:integer 1..inf, request_id:text<=128, genre?:dark_minimal_techno|melodic_techno|dub_techno|house|dnb|dubstep|trap_808|boom_bap|lofi_hiphop|synthwave|rock|metal|jazz|funk_soul|orchestral|pop|ambient|cinematic|experimental, duration_minutes?:number 0.5..240, bpm?:integer 20..320, root?:text<=4, scale?:major|minor|dorian|mixolydian|phrygian|lydian|harmonic_minor|melodic_minor|pentatonic_minor|pentatonic_major|blues|whole_tone|diminished_hw|diminished_wh|hirajoshi|double_harmonic|locrian|lydian_dominant, seed?:integer 0..4294967295, replace_generated?:boolean, sample_bank?:[{audio_ref_id:text<=120, role?:text<=32, bars?:number 0.001..inf, name?:text<=80}]<=128, prompt?:text<=1000, brief?:{density?:minimal|balanced|dense, darkness?:number, drive?:number, harmonic_mode?:pedal|modal|progressive, max_foreground_melodies?:integer, root?:text, scale?:text, style?:text, bpm?:integer, bars?:integer, kick_entry_bar?:integer, avoid?:[text]}, max_foreground_melodies?:integer 1..3}`


### arrangement_render

Render the arrangement with routing, MIDI, loops, effects and automation to WAV or FLAC. Use 32-bit float only with WAV. To resume a job started with `max_wall_seconds`, pass `job_id` until `done`, or add `cancel=true` to stop. The completed receipt includes `relative_path`, file size, SHA-256, duration, `final_integrated_lufs` and `final_true_peak_dbtp`. When you set `target_lufs`, check the measured result and warnings. Limiting can prevent a mix from reaching its target.

**Effect** Render/file write.

`{project_id:text<=64, format?:wav|flac, bit_depth?:16|24|32, sample_rate?:44100|48000, start_seconds?:number 0..inf, end_seconds?:number 0.001..inf, master_gain?:number 0..1.5, output_name?:text<=80, max_wall_seconds?:number 0.2..540, job_id?:text<=64, cancel?:boolean, tail_seconds?:number 0..12, target_lufs?:number -36..-4, true_peak_ceiling_dbtp?:number -12..-0.1, dither?:boolean, bypass_master_limiter?:boolean, strict_midi_engine?:boolean}`


### audio_elastic

Rubber Band R3 elastic audio warping (`markers`), tempo-independent pitch shifting (`r3_finer`, `r3_percussive`, `r3_formant`), time stretching, transient detection (`detect_transients` is read-only), beat slicing into a sampler track (`slice_to_sampler`), downbeat trimming (`align_downbeat`), and polyphonic audio-to-MIDI transcription (`audio_to_midi` via Basic Pitch ONNX with stdlib YIN fallback). Writes require `expected_revision` and `request_id`.

**Effect** Action-dependent.

`{project_id:text<=64, expected_revision?:integer 1..inf, request_id?:text<=128, action:warp|pitch_shift|time_stretch|detect_transients|slice_to_sampler|align_downbeat|audio_to_midi, clip_id?:text<=120, audio_ref_id?:text<=120, relative_path?:text<=260, place_on_track_id?:text<=120, track_id?:text<=120, target_track_id?:text<=120, name?:text<=80, mode?:r3_finer|r3_percussive|r3_formant|varispeed, time_ratio?:number 0.25..4, pitch_semitones?:number -24..24, fine_cents?:number -100..100, formant_preserve?:boolean, markers?:[{src_s:number, dst_s:number}]<=256, target_sr?:44100|48000, sample_rate?:44100|48000, sensitivity?:number 0..1, min_gap_s?:number 0.01..2, downbeat_s?:number 0..3600, start_tick?:integer 0..48000000, target_tick?:integer 0..48000000, min_note_s?:number 0.02..10, include_pitch_bend?:boolean}`


### instrument_action

Inspect the modular optional pack catalog (`catalog` is read-only; filter by `category`, `commercial_only`, `installed_only`), install or remove individual off-`C:` optional packs (`install_pack` / `remove_pack`, requiring `accept_license=true` and honoring `commercial_safe` tags), assign studio instrument engines (`native_va` with 18 PolyBLEP presets, `fluidsynth`, `sfz`, `surge_xt`, `vst3`, `sampler`) to a track (`assign`), configure multi-velocity/round-robin/choke sampler pads (`set_pad`), or render a cached 24-bit instrument print (`render_track`).

**Effect** Action-dependent (`catalog` is read-only; `assign` and `set_pad` require `expected_revision` and `request_id`).

`{action:catalog|install_pack|remove_pack|assign|set_pad|render_track, project_id?:text<=64, expected_revision?:integer 1..inf, request_id?:text<=128, track_id?:text<=120, engine?:native_va|fluidsynth|sfz|surge_xt|vst3|sampler, patch_id?:text<=240, preset?:text<=120, params_json?:text<=16384, pad_json?:text<=16384, note?:integer 0..127, audio_ref_id?:text<=120, name?:text<=80, gain_db?:number -48..24, pan?:number -1..1, pitch_semitones?:number -24..24, choke_group?:integer 0..16, play_mode?:one_shot|gate, pack_id?:text<=64, accept_license?:boolean, allow_non_commercial?:boolean, timeout_seconds?:integer 10..86400, category?:text<=48, commercial_only?:boolean, installed_only?:boolean, offset?:integer 0..inf, sample_rate?:44100|48000}`


### master_action

Read (`get_chain`, read-only) or replace (`set_chain`) the dedicated Master Bus (`t-master`) insert rack, apply a curated genre mastering chain (`auto_master` with `club_techno`, `streaming_balanced`, `jazz_acoustic`, `rock_metal`, `orchestral_wide`, `hiphop_trap`), or run bounded (`<= 6 dB`) 5-band spectral + stereo-width reference matching (`match_reference` via `reference_wav_path` or `reference_audio_ref_id`). Stems, freezes, and bounces are always taken pre-master.

**Effect** Action-dependent (`get_chain` is read-only; writes require `expected_revision` and `request_id`).

`{project_id:text<=64, action:get_chain|set_chain|auto_master|match_reference, expected_revision?:integer 1..inf, request_id?:text<=128, profile?:club_techno|streaming_balanced|jazz_acoustic|rock_metal|orchestral_wide|hiphop_trap, ceiling_dbtp?:number -24..0, reference_wav_path?:text<=260, reference_audio_ref_id?:text<=120, mix_wav_path?:text<=260, mix_audio_ref_id?:text<=120, max_band_db?:number 0.5..6, chain?:[{type:..., enabled?:boolean, params?:{params_json?:text<=4000}}]<=12, chain_json?:text<=16384}`


### ai_critic

Use `evaluate` for full-song analysis with optional perceptual checks across multiple windows. Use `compare_ab` for loudness-matched blind comparisons, `status` for local engine availability and `qualify` to test detection against planted faults.

For Whisper word-level timestamp alignment, call `ai_critic(action="align_lyrics")` with a vocal `wav_path`, `relative_path`, or `project_id` and `audio_ref_id`. Supply the expected `lyrics` and set `language` (default `en`). Check `available` and `details` first.

The aligner matches words in order and ignores bracketed section labels. Inspect `aligned_words` for `matched`, `start_s` and `end_s`. Unmatched words have null times. When Whisper supplies only segment timing, the aligner estimates individual word times within each segment. Use `aligned_lines` for line timing and coverage. Overall lyric coverage (`word_coverage`, also returned as `coverage`) is the fraction of expected words matched, from 0 to 1.

**Effect** Action-dependent (`status`, `evaluate`, `compare_ab`, `align_lyrics` are read-only; `qualify` stages temporary off-`C:` test audio).

`{action:status|evaluate|compare_ab|qualify|align_lyrics, project_id?:text<=64, wav_path?:text<=260, relative_path?:text<=260, audio_ref_id?:text<=120, wav_path_a?:text<=260, relative_path_a?:text<=260, audio_ref_id_a?:text<=120, wav_path_b?:text<=260, relative_path_b?:text<=260, audio_ref_id_b?:text<=120, genre?:..., root?:text<=4, scale?:..., prompt?:text<=1000, lyrics?:text<=8000, language?:text<=16, mode?:auto|deterministic, target_lufs?:number -36..-4, pairs_per_fault?:integer 1..200}`


### auto_produce

Compose in any of the 19 genres or audit the current project with `skip_compose=true`. The producer renders candidates, diagnoses musical, tonal, phase and loudness issues, applies repairs and compares the results at matched loudness. It keeps improvements and rolls back rejected changes. Supply a reference for optional mastering.

For full-song evaluation, leave `preview_only=false`. Iterations can use short previews. If the winning preview was shortened, the producer renders the complete song and evaluates it again before committing. Check `full_song_evaluated` and `evaluated_duration_s` alongside `final_render_path`. The final score, verdict, `final_faults` and `final_metrics` describe that evaluation. Select `preview_only=true` to keep the bounded audition and skip the full-song pass.

**Effect** Project or app write (`expected_revision` and `request_id` required).

`{project_id:text<=64, expected_revision:integer 1..inf, request_id:text<=128, prompt?:text<=1000, style?:..., genre?:..., root?:text<=4, scale?:..., bpm?:integer 20..320, meter?:text<=16, bars?:integer 4..128, seed?:integer 0..4294967295, engine?:auto|midi_composer|synth_kit, max_iterations?:integer 0..4, target_score?:number 50..100, critic_mode?:auto|deterministic, sample_rate?:44100|48000, bit_depth?:16|24, reference_wav_path?:text<=260, reference_audio_ref_id?:text<=120, skip_compose?:boolean, preview_only?:boolean, target_lufs?:number -36..-5}`


### audio_read

Read project audio in base64 chunks by audio_ref_id or app-relative path. Follow next_offset until done; never reread a completed offset. Ordinary media limited to 96 MiB; validated data/renders/ files can reach 4 GiB. Use preview=true for compact cached Ogg where available, false for exact download.

**Effect** Read-only.

`{project_id:text<=64, audio_ref_id?:text<=120, relative_path?:text<=260, offset?:integer 0..inf, limit?:integer 1..25500, preview?:boolean}`
