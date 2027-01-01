import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import { DawAudioEngine } from '../ui/audio_engine.js';
import { ProPianoRoll, patternTick, STEP_TICKS } from '../ui/piano_roll.js';
import { buildRack } from '../ui/fx_rack.js';
import * as showcase from '../ui/showcase.js';
import test from 'node:test';
import { runInNewContext } from 'node:vm';
import { wireLabs } from '../ui/labs.js';

const source = name => readFileSync(new URL('../ui/' + name, import.meta.url), 'utf8');

test('shell uses external styles and scripts under strict CSP', () => {
  assert.doesNotMatch(source('index.html'), /<style\b|\s(?:style|on\w+)\s*=|<script\b(?![^>]*\bsrc=)/i);
  assert.match(source('index.html'), /default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'none'/);
  assert.match(source('daw.css'), /\.roll-wrap \[hidden\]/);
  assert.doesNotMatch(source('app.js'), /window\.(?:prompt|alert|confirm)\s*\(/);
});

test('node --check passes for every UI script', () => {
  const dir = new URL('../ui/', import.meta.url);
  for (const file of readdirSync(dir).filter(f => f.endsWith('.js'))) {
    const check = spawnSync(process.execPath, ['--check', fileURLToPath(new URL(file, dir))], { stdio: 'inherit' });
    assert.ifError(check.error);
    assert.equal(check.status, 0, file);
  }
});

function labsHarness(t) {
  const previous = globalThis.document;
  t.after(() => {
    if (previous === undefined) delete globalThis.document;
    else globalThis.document = previous;
  });
  const nodes = new Map();
  const element = () => ({
    value: '', append() {}, replaceChildren() {}, focus() {}, reportValidity: () => true,
    addEventListener(type, fn) { this[type] = fn; },
  });
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, element());
    return nodes.get(id);
  };
  globalThis.document = { getElementById: get, createElement: element };
  get('meter-peak-bar').getContext = () => null;
  return get;
}

test('reopening preserves the meter and pending generation disables stale insertion', async t => {
  const get = labsHarness(t);
  let barWidth, respond;
  Object.assign(get('meter-peak-bar'), {
    width: 400, height: 26,
    getContext: () => ({ clearRect() {}, fillRect(x, y, w) { barWidth = w; } }),
  });
  wireLabs({ api: () => new Promise(resolve => { respond = resolve; }) });
  const event = { preventDefault() {} };
  get('meter-wav-path').value = 'test.wav';
  const analysis = get('meter-form').submit(event);
  respond({ peak_dbfs: -1, rms_dbfs: -2, headroom_db: 1, crest_factor_db: 1, sample_rate: 44100 });
  await analysis;
  get('btn-studio-tools').click();
  assert.equal(barWidth, 393);
  for (let i = 0; i < 2; i++) {
    const generation = get('chord-form').submit(event);
    assert.equal(get('btn-chord-drop').disabled, true);
    respond({ chords: [{ label: 'C' }], events: [{ pitch: 60 }] });
    await generation;
    assert.equal(get('btn-chord-drop').disabled, false);
  }
});

test('Save Rack retries once with the latest revision and preserves edited inserts', async t => {
  const get = labsHarness(t);
  let revision = 1;
  const saves = [];
  const labs = wireLabs({
    getProject: () => ({ id: 'p', revision }), getTrack: () => ({ id: 't' }),
    reload: async () => { revision++; },
    api: async (_, args) => {
      saves.push(args);
      if (saves.length === 1) throw Object.assign(new Error('stale'), { code: 'daw.revision_conflict' });
      return { revision: revision + 1 };
    },
  });
  get('btn-fx').click();
  get('fx-type').value = 'limiter';
  get('add-fx').click();
  revision = 8;
  await get('fx-form').submit({ preventDefault() {} });
  assert.deepEqual(saves.map(s => s.expected_revision), [8, 9]);
  assert.deepEqual(saves.map(s => s.chain[0].type), ['limiter', 'limiter']);
  labs.setLastWav('test.wav');
  labs.setLastWav('mix.flac');
  assert.equal(get('ot-input-wav').value, 'test.wav');
  assert.equal(get('meter-wav-path').value, 'test.wav');
});

// Run app handlers with their real queue, history and project guards. Stub only
// browser surfaces and the host bridge, keeping module state private per test.
function appHarness(invoke) {
  const nodes = new Map();
  const element = () => ({
    value: '', dataset: {}, classList: { toggle() {}, add() {}, remove() {} },
    addEventListener(name, fn) { this[name] = fn; },
    focus() { document.activeElement = this; }, select() {},
    append() {}, replaceChildren() {}, appendChild() {},
  });
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, element());
    return nodes.get(id);
  };
  const document = { getElementById: get, createElement: element, querySelectorAll: () => [] };
  const window = element();
  const stub = class {};
  const app = source('app.js');
  const context = {
    ...showcase, DawAudioEngine, patternTick, STEP_TICKS, TICKS_PER_BAR: 1920,
    document, window, requestAnimationFrame() {}, connect: () => ({ invoke }),
    MasterScopeVisualizer: stub, LedMeterState: stub, ArrangementTimeline: stub, ProPianoRoll: stub,
    wireLabs: () => ({ setLastWav() {}, updateRack() {} }), Blob, atob,
  };
  const run = code => runInNewContext(code, context);
  run(app.slice(app.indexOf('const APP_ID')) + `
    currentProject = { id: 'p', revision: 1 };
    selectedTrackId = 't';
    tracks = [{ id: 't' }];
    loadProject = async id => { currentProject = { id, revision: currentProject.revision + 1 }; };
    renderTracks = syncArrangementView = () => {};
  `);
  return { run, get, window, document };
}

test('a new clip covers the last chord without a duplicate clip edit', async () => {
  let edits;
  const { run } = appHarness((_, payload) => { edits = payload.edits; });
  await run('insertChordEventsIntoActiveTrack({ events: [{ start_tick: 7680, length_ticks: 1920, pitch: 64 }] })');
  assert.equal(edits.length, 2);
  assert.equal(JSON.parse(edits[0].record).length_ticks, 9600);
});

test('Showcase creates a new project and never deletes existing tracks', async () => {
  const calls = [];
  const { get, run } = appHarness((tool, payload) => {
    calls.push({ tool, payload });
    if (tool === 'project_create') return { project_id: 'fresh' };
  });
  run("refreshProjects = async id => { currentProject = { id, revision: 1 }; tracks = []; }");
  await get('btn-demo').click();
  assert.equal(calls[0].tool, 'project_create');
  assert.ok(calls.length > 1);
  for (const { tool, payload } of calls.slice(1)) {
    assert.equal(tool, 'project_edit');
    assert.equal(payload.project_id, 'fresh');
    assert.ok(payload.edits.every(e => e.op === 'put'));
  }
  const { batches } = showcase.buildShowcaseBatches('fresh', [{ id: 'keep' }]);
  assert.ok(batches.flat().every(e => e.op !== 'delete'));
});

test('a switch during project_edit blocks the reload and following queued edits', async () => {
  const writes = [];
  let resolve;
  const { run } = appHarness((tool, args) => {
    writes.push(args.project_id);
    return new Promise(done => { resolve = done; });
  });
  const pending = run("Promise.all([updateTrack('t', { gain: 0 }), updateTrack('t', { pan: 1 })])");
  await Promise.resolve();
  run("currentProject = { id: 'other', revision: 1 }");
  resolve({ ok: true });
  await pending;
  assert.deepEqual(writes, ['p']);
  assert.equal(run('currentProject.id'), 'other');
  assert.equal(run('undoStack.length'), 0);
});

function audioHarness() {
  const engine = new DawAudioEngine();
  const starts = [];
  const param = () => ({
    setValueAtTime(v) { this.value = v; }, setTargetAtTime(v) { this.value = v; },
    linearRampToValueAtTime(v) { this.value = v; },
  });
  const node = extra => ({ connect(dst) { return dst; }, disconnect() {}, ...extra });
  engine.ctx = {
    currentTime: 0, sampleRate: 48000, destination: node(),
    createGain: () => node({ gain: param() }),
    createBiquadFilter: () => node({ frequency: param(), Q: param(), gain: param() }),
    createAnalyser: () => node(),
    createBufferSource: () => node({
      start(when, offset, duration) { starts.push({ when, offset, duration, buffer: this.buffer }); },
      stop() {},
    }),
  };
  engine.bpm = 120;
  engine.audioBuffers.set('a', { buffer: { duration: 8 }, revBuffer: { duration: 8, reverse: true } });
  const tracks = [{ id: 't' }];
  const clips = [{ id: 'c', track_id: 't', audio_ref_id: 'a', start_tick: 0, length_ticks: 7680 }];
  return { engine, starts, tracks, clips };
}

test('8s audio is clamped to the 2–4s brace and restarts at the exact phase every pass', () => {
  const { engine, starts, tracks, clips } = audioHarness();
  engine.setLoopRegion(16, 32);
  try {
    engine.start(() => [], 16, () => ({ tracks, clips }));
    for (let i = 1; i <= 42; ++i) {
      engine.ctx.currentTime = i / 10;
      engine._pumpScheduler();
    }
    const elapsed = s => s.when - engine._originAudioTime;
    for (const start of starts) {
      const pass = Math.floor((elapsed(start) + 1e-8) / 2);
      assert.ok(start.duration <= 2 && elapsed(start) + start.duration <= (pass + 1) * 2 + 1e-8);
      assert.ok(Math.abs(start.offset - (2 + elapsed(start) - 2 * pass)) < 1e-8);
    }
    for (const wrap of [0, 2, 4]) {
      const atWrap = starts.filter(s => Math.abs(elapsed(s) - wrap) < 1e-8);
      assert.equal(atWrap.length, 1);
      assert.equal(atWrap[0].offset, 2);
    }
  } finally { engine.stop(); }
});

test('reverse loop phase includes offset, window is bounded and late starts are discarded', () => {
  const { engine, starts, tracks, clips } = audioHarness();
  Object.assign(clips[0], { reverse: true, offset_ticks: 720, loop_enabled: true, loop_length_ticks: 960 });
  engine._scheduleAudioWindow(clips, tracks, 2, 2.5, t => t);
  assert.deepEqual(starts.map(s => [s.offset, s.duration]), [[0.75, 0.25], [0, 0.25]]);
  assert.ok(starts.every(s => s.buffer.reverse));
  engine._stopAudioClips();
  engine.ctx.currentTime = 5;
  engine._scheduleAudioWindow(clips, tracks, 2, 2.5, t => t);
  assert.equal(engine.activeSources.size, 0);
  assert.equal(starts.length, 2);
});

test('MIDI preserves triplets, clip offset, fractional seek and clipped duration', () => {
  const { run } = appHarness();
  const schedule = run(`
    clips = [{ id: 'c', track_id: 't', start_tick: 40, offset_ticks: 20, length_ticks: 150 }];
    notes = [0, 140, 170].map(start_tick => ({ clip_id: 'c', pitch: 60, start_tick, length_ticks: 100 }));
    rebuildMidiStepIndex();
    scheduleForStep;
  `);
  const { engine } = audioHarness();
  const played = [];
  engine.playNote = (...args) => played.push(args);
  try {
    engine.start(schedule, 1.25, null, { exactMidi: true });
    assert.equal(played.length, 1);
    assert.ok(Math.abs(played[0][6] - engine._originAudioTime - 10 / 960) < 1e-9);
    assert.equal(played[0][2], 30 / 960);
    engine.start(step => { assert.notEqual(step, 1); return []; }, 1.84);
  } finally { engine.stop(); }
});

test('MIDI scheduler clips sustained notes at both trims including later loop cycles', () => {
  const { run } = appHarness();
  const events = run(`
    transportTotalSteps = 24;
    clips = [{ id: 'c', track_id: 't', start_tick: 120, offset_ticks: 900, length_ticks: 1080,
      loop_enabled: true, loop_length_ticks: 720 }];
    notes = [0, 360].map(start_tick => ({ clip_id: 'c', pitch: 60, start_tick, length_ticks: 240 }));
    rebuildMidiStepIndex();
    Array.from(midiStepBuckets.values()).flat().map(e => [e.startTick, e.lengthTicks]);
  `);
  assert.deepEqual(JSON.parse(JSON.stringify(events)).sort((a, b) => a[0] - b[0]),
    [[120, 60], [300, 240], [660, 240], [1020, 180]]);
});

test('a fractional loop boundary never duplicates MIDI or lets a source cross the brace', () => {
  const { engine, starts, tracks, clips } = audioHarness();
  const played = [];
  engine.setLoopRegion(1.25, 4.75);
  engine.playNote = (...args) => played.push(args[6]);
  try {
    engine.start(step => step === 1 ? [{ startTick: 160 }] : [], 1.25, () => ({ tracks, clips }), { exactMidi: true });
    for (let i = 1; i <= 20; i++) {
      engine.ctx.currentTime = i * 0.04;
      engine._pumpScheduler();
    }
    assert.equal(played.length, 3);
    const period = 3.5 * 0.125;
    assert.ok(Math.abs(played[2] - played[0] - 2 * period) < 1e-9);
    for (const s of starts) {
      const elapsed = s.when - engine._originAudioTime;
      const epoch = Math.floor((elapsed + 1e-9) / period);
      assert.ok(elapsed + s.duration <= (epoch + 1) * period + 1e-9);
    }
  } finally { engine.stop(); }
});

test('only a natural end reports transport completion', () => {
  const { engine } = audioHarness();
  let ended = 0;
  engine.onEnded = () => ended++;
  engine.loop = false;
  engine.totalSteps = 2;
  try {
    engine.start(() => []);
    assert.equal(ended, 0);
    engine.ctx.currentTime = 0.3;
    engine._pumpScheduler();
    assert.equal(engine.playing, false);
    assert.equal(ended, 1);
  } finally { engine.stop(); }
  assert.equal(ended, 1);
});

test('mixer, rack and automation updates preserve the live source path', () => {
  const { engine, tracks, clips } = audioHarness();
  engine.updateLiveArrangement({ tracks, clips, automation: [] });
  const input = engine.trackOutput(engine.ctx, 't');
  engine.playing = true;
  let resyncs = 0;
  engine.resyncPlayingClips = () => resyncs++;
  engine.updateLiveArrangement({
    tracks: [{ id: 't', mute: true, fx_chain: [{ type: 'lowpass' }] }], clips,
    automation: [{ track_id: 't', param: 'gain_db', points: [{ tick: 0, value: -20 }] }],
  });
  assert.equal(engine.trackOutput(engine.ctx, 't'), input);
  assert.equal(engine.trackStrips.get('t').mixGain.gain.value, 0);
  assert.equal(engine.trackStrips.get('t').autoGain.gain.value, 0.1);
  assert.equal(resyncs, 0);
  engine.updateLiveArrangement({ clips: [{ ...clips[0], start_tick: 30 }] });
  assert.equal(resyncs, 1);
});

test('recording keeps a failed batch recoverable with stable IDs and actual key duration', async () => {
  const batches = [];
  const { run, window } = appHarness((tool, { edits }) => {
    batches.push(edits);
    if (batches.length === 2) throw new Error('offline');
  });
  run(`
    recording = true;
    armedTrackIds.add('t');
    engine.ctx = { currentTime: 0 };
    engine.playing = true;
    engine.bpm = 120;
    engine.playNote = () => {};
    triggerLiveMidiPitch(60, 100, 'KeyA');
    engine.ctx.currentTime = 0.25;
  `);
  window.keyup({ code: 'KeyA' });
  await run('for (let i = 0; i < 400; i++) triggerLiveMidiPitch(61); finishRecording()');
  assert.equal(run('recordedNotesBuffer.length'), 401);
  assert.equal(batches.length, 2);
  assert.equal(JSON.parse(batches[0][1].record).length_ticks, 240);
  await run('flushRecordedMidiNotes()');
  assert.equal(run('recordedNotesBuffer.length'), 0);
  assert.equal(batches[0][1].id, batches[2][1].id);
  assert.ok(batches.every(batch => batch.length <= 200));
});

test('external commits clear both histories and reject stale pending snapshots', async () => {
  const { run, get } = appHarness((tool, args) => args.fail
    ? { ok: false, error: { message: 'failed' } }
    : { result: { ok: true, done: args.done } });
  for (const [tool, args] of [
    ['audio_import_chunk', { done: true }], ['stem_split', {}], ['ace_flash_render', {}],
    ['overtone_enhance', {}], ['arrangement_apply', {}], ['sample_prep', { place_on_track_id: 't' }],
    ['fx_chain_set', {}],
  ]) {
    run('pushUndoSnapshot(cloneSnapshot()); redoStack.push(cloneSnapshot()); syncUndoButtons()');
    assert.equal(get('btn-undo').disabled, false);
    assert.equal(get('btn-redo').disabled, false);
    await run(`(async () => {
      const pending = captureUndo();
      await api('${tool}', { project_id: 'p', ...${JSON.stringify(args)} });
      pending();
    })()`);
    assert.equal(run('undoStack.length + redoStack.length'), 0, tool);
    assert.equal(get('btn-undo').disabled, true, tool);
    assert.equal(get('btn-redo').disabled, true, tool);
  }
  run('pushUndoSnapshot(cloneSnapshot()); redoStack.push(cloneSnapshot())');
  await run("api('audio_import_chunk', { project_id: 'p', done: false })");
  await run("api('sample_prep', { project_id: 'p' })");
  await run("api('stem_split', { project_id: 'other' })");
  await assert.rejects(run("api('stem_split', { project_id: 'p', fail: true })"));
  assert.equal(run('undoStack.length + redoStack.length'), 2);
  await run("editRack('t', chain => chain.push({ type: 'eq3' }))");
  assert.equal(run('undoStack.length'), 2);
  assert.equal(run('redoStack.length'), 0);
});

test('reverse overflow uses one slot keyed by reference and hash across scheduler ticks', () => {
  const engine = new DawAudioEngine();
  let allocations = 0;
  const buffer = () => {
    const data = Float32Array.of(1, 2, 3);
    return { numberOfChannels: 1, length: data.length, sampleRate: 48000, getChannelData: () => data };
  };
  engine.ctx = { createBuffer() { allocations++; return buffer(); } };
  const cap = 384 * 1024 * 1024;
  for (const id of ['a', 'b']) {
    engine.audioBuffers.set(id, { buffer: buffer(), sha256: 'first', bytes: cap / 2, lastUsed: 0 });
    engine._protectedAudioIds.add(id);
  }
  engine._audioCacheBytes = cap;
  const first = engine._getBufferForClip('a', true);
  assert.deepEqual([...first.getChannelData(0)], [3, 2, 1]);
  for (let i = 0; i < 20; i++) assert.equal(engine._getBufferForClip('a', true), first);
  assert.equal(allocations, 1);
  engine.audioBuffers.get('a').sha256 = 'second';
  assert.notEqual(engine._getBufferForClip('a', true), first);
  engine._getBufferForClip('b', true);
  engine._getBufferForClip('a', true);
  assert.equal(allocations, 4);
  assert.equal(engine._audioCacheBytes, cap);
  assert.equal(engine.audioBuffers.size, 2);
  engine.clearAudioBuffers();
  assert.equal(engine._transientRev, null);
});

test('failed undo leaves history intact and undoing the first FX sends an empty rack', async () => {
  const attempts = [];
  const { run } = appHarness((tool, { edits }) => {
    attempts.push(edits);
    if (attempts.length === 1) throw new Error('failed');
  });
  run("pushUndoSnapshot(cloneSnapshot()); tracks[0].fx_chain = [{ type: 'eq3' }]");
  await run("applySnapshot('undo')");
  assert.equal(run('undoStack.length'), 1);
  assert.equal(run('redoStack.length'), 0);
  await run("applySnapshot('undo')");
  assert.deepEqual(JSON.parse(attempts[1][0].record).fx_chain, []);
  assert.equal(run('undoStack.length'), 0);
  assert.equal(run('redoStack.length'), 1);
});

test('atomic clip actions capture selection and legacy duplication includes every note', async () => {
  const calls = [];
  const { run, get } = appHarness((tool, payload) => {
    calls.push({ tool, payload });
    if (payload.action === 'duplicate') throw Object.assign(new Error('unknown tool'), { code: 'daw.unknown_tool' });
    return { ok: true };
  });
  await run(`
    selectedClipId = 'c';
    clips = [{ id: 'c', track_id: 't', length_ticks: 480 }];
    notes = Array.from({ length: 405 }, (_, i) => ({ id: 'n' + i, clip_id: 'c' }));
    duplicateSelectedClip()
  `);
  assert.equal(calls[0].tool, 'clip_action');
  assert.equal(calls[0].payload.clip_id, 'c');
  assert.equal(calls.slice(1).flatMap(c => c.payload.edits).length, 406);
  const clear = get('btn-clear-track').click();
  run("selectedTrackId = 'other'");
  await clear;
  assert.equal(calls.at(-1).payload.action, 'clear_track_notes');
  assert.equal(calls.at(-1).payload.track_id, 't');
});

test('marker bar restores focus, cancels with Escape and stores the opening tick', async () => {
  let edits;
  const { get, run, document } = appHarness((_, args) => { edits = args.edits; });
  const trigger = get('btn-add-chord-flag');
  trigger.focus();
  trigger.click();
  assert.equal(document.activeElement, get('marker-name-input'));
  get('marker-popover').keydown({ key: 'Escape', preventDefault() {}, stopPropagation() {} });
  assert.equal(document.activeElement, trigger);
  assert.equal(edits, undefined);
  run('arrangement.cursorTick = 231');
  trigger.click();
  run('arrangement.cursorTick = 444');
  await get('marker-popover').submit({ preventDefault() {} });
  assert.equal(JSON.parse(edits[0].record).tick, 231);
  assert.equal(JSON.parse(edits[0].record).kind, 'chord');
});

test('AI generation and split keep the returned placement and mute the source', async () => {
  const calls = [];
  const { get, run } = appHarness((tool, args) => {
    calls.push({ tool, args });
    if (tool === 'ace_flash_render') return { clip_id: 'src', audio_ref_id: 'a', start_tick: 720 };
    return { stems: [1, 2, 3] };
  });
  run('arrangement.cursorTick = 721');
  get('dock-ai-prompt').value = 'test';
  get('dock-ai-autosplit').checked = true;
  await get('btn-dock-ai-gen').click();
  assert.equal(calls[0].args.start_tick, 721);
  assert.equal(calls[1].args.start_tick, 720);
  assert.equal(calls[1].args.mute_source_clip_id, 'src');
});

test('primary mix export polls the job and downloads raw FLAC pages in order', async () => {
  const calls = [];
  const { get, run } = appHarness((tool, args) => {
    calls.push({ tool, args });
    if (tool === 'arrangement_render') return args.job_id
      ? { done: true, relative_path: 'renders/mix.flac' }
      : { done: false, job_id: 'j', progress_pct: 25 };
    const done = args.offset === 2;
    return { total_bytes: 4, base64: btoa(done ? 'aC' : 'fL'), next_offset: args.offset + 2, done };
  });
  run('let saved; downloadBlob = (blob, name) => { saved = { blob, name }; }; engine.setMasterGain(0.63);');
  get('arr-render-fmt').value = 'flac';
  get('arr-render-start').value = '7';
  await get('btn-render').click();
  assert.equal(calls[0].args.master_gain, 0.63);
  assert.equal(calls[0].args.tail_seconds, 1.5);
  assert.equal(calls[0].args.start_seconds, undefined);
  assert.equal(get('btn-download-mix').disabled, false);
  await get('btn-download-mix').click();
  assert.equal(calls.at(-1).args.preview, false);
  assert.equal(run('saved.name'), 'mix.flac');
  assert.equal(await run('saved.blob.text()'), 'fLaC');
});

test('the selected pattern alone is editable, with clip-relative offsets', () => {
  const roll = Object.create(ProPianoRoll.prototype);
  roll._syncSizes = roll.draw = () => {};
  const clips = ['c1', 'c2'].map(id => ({ id, track_id: 't', offset_ticks: 70, start_tick: 480, length_ticks: 480 }));
  const notes = clips.map(c => ({ clip_id: c.id, start_tick: 130, pitch: 60, length_ticks: 40 }));
  roll.setData({ tracks: [{ id: 't' }], selectedTrackId: 't', activeClipId: 'c2', clips, notes });
  const { active, ghost } = roll._partitionNotes();
  assert.deepEqual(active.map(i => i.note.clip_id), ['c2']);
  assert.deepEqual(ghost.map(i => i.note.clip_id), ['c1']);
  assert.equal(active[0].step, 0.5);
});

test('filter Q uses dB and limiter curve caps both polarities', () => {
  const { engine: { ctx } } = audioHarness();
  const filters = [];
  const filter = ctx.createBiquadFilter;
  ctx.createBiquadFilter = () => { filters.push(filter()); return filters.at(-1); };
  let cap;
  ctx.createWaveShaper = () => (cap = ctx.createGain());
  ctx.createDynamicsCompressor = () => Object.assign(ctx.createGain(), {
    threshold: {}, knee: {}, ratio: {}, attack: {}, release: {},
  });
  buildRack(ctx, [
    { type: 'lowpass', params: { q: 10 } }, { type: 'highpass', params: { q: 0 } },
    { type: 'limiter', params: { ceiling: -6 } },
  ]);
  assert.equal(filters[0].Q.value, 20);
  assert.equal(filters[1].Q.value, 20 * Math.log10(0.5));
  assert.ok(Math.abs(cap.curve.at(-1) - 10 ** (-6 / 20)) < 1e-7);
  assert.equal(cap.curve[0], -cap.curve.at(-1));
});
