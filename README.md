# rocko-daw

Rocko App (tier 2, MIT) that stores DAW projects in the app database, imports and exports MIDI, and renders MIDI to WAV with FluidSynth. UI lives in `ui/index.html` (separate author).

## Tools
`project_list`, `project_create`, `project_read`, `project_edit`, `midi_import`, `midi_export`, `midi_render`, `pack_list`, `pack_set`, `pack_update_plan`, `ace_flash_plan`.
Records are JSON strings (max 4096 chars) in the sections header, tempo, tracks, clips, notes, mixer, artifacts and requests. Each change bumps the project revision and `app_state.state_revision` in one transaction. A stale `expected_revision` returns `daw.revision_conflict` and changes nothing. A repeated `request_id` returns the first result. Dangling references are rejected.

## ACE Music V1 Flash Optional Packs (`Apache-2.0`)
- **`ace-flash-gguf`** (`rocko-daw-ace-flash-gguf`): Lightweight C++ / `audio.cpp` GGUF (`flash-q4`, `flash-q8`, `flash-f16`) — zero PyTorch duplication, streams whole songs faster than real time from 8+ GB VRAM.
- **`ace-flash-studio`** (`rocko-daw-ace-flash-studio`): Full PyTorch/vLLM Studio (`torch>=2.14`, `transformers>=5.20`, `vllm>=0.34`) in an isolated runtime on `E:` for ABC score/chord editing, retakes, and LoRA.
- `ace_flash_plan` builds a ready-to-run Flash Plan JSON + CLI command bound to your DAW project's BPM.

## Native AI bridge
This app cannot call Agent Rocko. The UI adds a record to `requests` (kind stable_audio, ace_step, tts, stems or midi) with status `waiting`. Rocko reads waiting requests, runs the native AR service, then saves the artifact and the final status (`done` or `failed`) with `project_edit`. This app does not generate audio itself.

## Rendering
`midi_render` needs `fluidsynth` on PATH and a `.sf2` file in `data/soundfonts/`. Nothing is downloaded. Without them it returns `fluidsynth.absent` or `soundfont.absent`. Output goes to `data/renders/`.

## Optional packs
`src/packs.py` (separate author) implements `pack_list`, `pack_set` and `pack_update_plan` through `handle(tool, arguments, context, con)`. Any GPLv3 engines belong only in those optional packs, never in this core.

## Storage
Projects, renders, soundfonts and caches live under the app's `data/` folder. Removing the app deletes `data/`, including your projects. Export MIDI first if you want to keep them.

## Tests
`pytest tests/` (needs mido). Not yet run.
