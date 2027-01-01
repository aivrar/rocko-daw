import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import { DawAudioEngine } from '../ui/audio_engine.js';
import { ProPianoRoll, patternTick, STEP_TICKS } from '../ui/piano_roll.js';
import { ArrangementTimeline, formatBarBeatTick, formatRulerTime, formatTimecode, formatDurationCompact } from '../ui/arrangement.js';
import { MasterScopeVisualizer, LedMeterState, drawEqSpectrumOverlay, canvasSize, canvasSizeRevision, studioRule } from '../ui/scope.js';
import { buildRack, defaultParamsFor } from '../ui/fx_rack.js';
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
    value: '', dataset: {}, style: {}, classList: { toggle() {}, add() {}, remove() {} },
    addEventListener(name, fn) { this[name] = fn; },
    focus() { document.activeElement = this; }, select() {},
    children: [], add(item) { this.append(item); }, get lastChild() { return this.children.at(-1); },
    reportValidity: () => true, setAttribute(key, value) { this[key] = value; },
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; }, appendChild(item) { this.append(item); },
    replaceWith(item) { this.replacement = item; },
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
    ...showcase, canvasSize, canvasSizeRevision, studioRule, DawAudioEngine, defaultParamsFor, drawEqSpectrumOverlay, formatRulerTime, formatTimecode, formatDurationCompact,
    Option: class { constructor(text, value) { this.text = text; this.value = value; } },
    patternTick, formatBarBeatTick, STEP_TICKS, TICKS_PER_BAR: 1920,
    document, window, requestAnimationFrame(fn) { window.frame = fn; }, connect: () => ({ invoke }),
    MasterScopeVisualizer: stub, LedMeterState,
    ProPianoRoll: class { setScale(root, scale) { this.scale = [root, scale]; } },
    ArrangementTimeline: class { constructor(canvas, scroll, callbacks) { Object.assign(this, callbacks); } },
    wireLabs: () => ({ setLastWav() {}, clearLastWav() {}, updateRack() {} }), Blob, atob, setTimeout, clearTimeout,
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
    createChannelSplitter: () => node(),
    createChannelMerger: () => node(),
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

const metrics = {
  bpm_estimate: 127.96, key_root: 'F', key_mode: 'minor', key_confidence: 0.94,
  predicted_role: 'drums', integrated_lufs: -11.4,
};
const rankedResult = {
  revision: 2, track_id: 'takes', active_clip_id: 'comp', take_group_id: 'g', engine_used: 'synth_kit',
  candidates: [
    { ...metrics, rank: 2, audio_ref_id: 'second', score: 76, relative_path: '2.wav' },
    { ...metrics, rank: 1, audio_ref_id: 'first', score: 91, relative_path: '1.wav' },
  ],
};
const cardButton = (card, label) => card.children.find(el => el.textContent === label);

test('Wave C project changes clear the take path in Labs while retaining manual paths', t => {
  const get = labsHarness(t);
  const labs = wireLabs({});
  labs.setLastWav('takes/second.wav');
  get('meter-wav-path').value = 'manual.wav';
  labs.clearLastWav();
  assert.equal(get('ot-input-wav').value, '');
  assert.equal(get('meter-wav-path').value, 'manual.wav');
});

test('Wave C session plan previews routing, arrangement and preserved tracks before a revisioned commit', async () => {
  const calls = [];
  const { get, run } = appHarness((tool, args) => {
    calls.push({ tool, ...args });
    return args.action === 'plan' ? {
      buses: [{ name: 'Drums' }], aux_returns: ['Dub delay'], tracks: [{ name: 'Kick' }],
      markers: [{ name: 'Intro' }], chords: [{ label: 'Fm9' }, 'Ab'], preserved_tracks: 3,
    } : { summary: 'Built 32 bars', revision: 2 };
  });
  run('currentProject.bpm = 128; pushUndoSnapshot(cloneSnapshot()); redoStack.push(cloneSnapshot())');
  get('prod-style').value = 'dub_techno';
  get('prod-bars').value = '32';
  get('prod-root').value = 'F';
  get('prod-scale').value = 'minor';
  get('prod-brief').value = '  Sparse intro ';
  const common = {
    tool: 'producer_session', project_id: 'p', style: 'dub_techno', bars: 32,
    bpm: 128, root: 'F', scale: 'minor', prompt: 'Sparse intro',
  };
  await get('btn-prod-plan').click();
  assert.deepEqual(calls, [{ ...common, action: 'plan' }]);
  assert.equal(run('undoStack.length + redoStack.length'), 2);
  const preview = get('prod-plan-preview');
  assert.equal(preview.hidden, false);
  assert.deepEqual(preview.children.map(n => n.textContent), [
    'Buses', 'Drums', 'Aux returns', 'Dub delay', 'Tracks', 'Kick',
    'Markers', 'Intro', 'Chords', 'Fm9 · Ab', 'Preserved tracks', '3',
  ]);
  await get('btn-prod-commit').click();
  const { request_id, ...commit } = calls[1];
  assert.ok(request_id);
  assert.deepEqual(commit, { ...common, action: 'commit', expected_revision: 1 });
  assert.equal(get('prod-out').textContent, 'Built 32 bars');
  assert.equal(preview.hidden, true);
  assert.equal(run('undoStack.length + redoStack.length'), 0);
});

test('Wave C ranked generation orders cards and promotes the chosen ref on the original clip', async () => {
  const calls = [];
  const { get, run } = appHarness((tool, args) => {
    calls.push({ tool, ...args });
    return args.action === 'generate_takes' ? rankedResult : { revision: 3, audio_ref_id: 'second' };
  });
  run('arrangement.cursorTick = 721; pushUndoSnapshot(cloneSnapshot()); redoStack.push(cloneSnapshot())');
  get('dock-ai-takes').value = '2';
  get('dock-ai-takes').change();
  get('dock-ai-engine').value = 'synth_kit';
  get('dock-ai-prompt').value = 'tight drums';
  get('dock-ai-dur').value = '16';
  get('prod-root').value = 'F';
  get('prod-scale').value = 'minor';
  await get('btn-dock-ai-gen').click();
  const { request_id, ...generation } = calls[0];
  assert.ok(request_id);
  assert.deepEqual(generation, {
    tool: 'producer_session', action: 'generate_takes', project_id: 'p', expected_revision: 1,
    prompt: 'tight drums', engine: 'synth_kit', num_takes: 2, start_tick: 721,
    duration_seconds: 16, bars: 9, root: 'F', scale: 'minor', bpm: 128,
  });
  assert.equal(run('undoStack.length + redoStack.length'), 0);
  assert.equal(run('selectedClipId'), 'comp');
  const cards = get('dock-take-cards').children;
  assert.equal(cards.length, 2);
  assert.deepEqual(cards[0].children.map(n => n.textContent), [
    '#1', '91/100', 'Audition', 'Use Take', '128 BPM · F min · drums · -11.4 LUFS',
  ]);
  run("selectedClipId = 'other'");
  await cardButton(cards[1], 'Use Take').click();
  const { request_id: promotionId, ...promotion } = calls[1];
  assert.ok(promotionId && promotionId !== request_id);
  assert.deepEqual(promotion, {
    tool: 'producer_session', action: 'promote_take', project_id: 'p', expected_revision: 2,
    active_clip_id: 'comp', audio_ref_id: 'second',
  });
  assert.match(get('dock-ai-out').textContent, /Using #2/);
});

test('Wave C bounds ranked durations, maps tempo to bars and limits prompts on both engines', async () => {
  assert.match(source('index.html'), /id="dock-ai-prompt"[^>]*maxlength="1000"/);
  const calls = [];
  const { get, run } = appHarness((tool, args, options) => {
    calls.push({ tool, ...args, timeout: options.timeoutMs });
    return tool === 'producer_session' ? rankedResult : { clip_id: 'c' };
  });
  get('dock-ai-prompt').value = 'a'.repeat(1100);
  get('dock-ai-engine').value = 'synth_kit';
  for (const [takes, seconds, bpm, duration, bars] of [
    [2, 240, 120, 120, 16], [3, 5, 40, 8, 2], [4, 12, 100, 12, 5], [1, 240, 120, 240, undefined],
  ]) {
    run(`currentProject.bpm = ${bpm}`);
    get('dock-ai-takes').value = String(takes);
    get('dock-ai-dur').value = String(seconds);
    await get('btn-dock-ai-gen').click();
    const call = calls.shift();
    assert.equal(call.tool, takes === 1 ? 'ace_flash_render' : 'producer_session');
    assert.equal(call.timeout, 600000);
    assert.equal(call.duration_seconds, duration);
    assert.equal(call.bars, bars);
    assert.equal(call.prompt, 'a'.repeat(1000));
  }
});

test('Wave C audition is read-only, replaces the old source, and Stop cancels a pending load', async () => {
  const reads = [];
  const { get, run } = appHarness((tool, args) => {
    if (tool === 'producer_session') return rankedResult;
    reads.push([tool, args.project_id, args.audio_ref_id]);
    return {};
  });
  get('dock-ai-takes').value = '2';
  get('dock-ai-prompt').value = 'beat';
  await get('btn-dock-ai-gen').click();
  run(`
    const sources = [];
    arrangement.setPlayhead = () => {};
    engine.ctx = { createBufferSource() {
      const source = {
        connect() {}, start() { this.started = true; }, stop() { this.stopped = true; },
        disconnect() { this.disconnected = true; },
      };
      sources.push(source);
      return source;
    }};
    engine.loadAudioBuffer = (ref, read) => read(ref.id, 0);
    pushUndoSnapshot(cloneSnapshot());
  `);
  const [one, two] = get('dock-take-cards').children.map(c => cardButton(c, 'Audition'));
  await one.click();
  await two.click();
  assert.equal(run('sources[0].stopped && sources[0].disconnected && sources[1].started'), true);
  get('btn-stop').click();
  assert.equal(run('sources[1].stopped && sources[1].disconnected'), true);
  run('let decode; engine.loadAudioBuffer = () => new Promise(resolve => { decode = resolve; })');
  const pending = one.click();
  get('btn-stop').click();
  run('decode({})');
  await pending;
  assert.equal(run('sources.length'), 2);
  assert.deepEqual(reads, [['audio_read', 'p', 'first'], ['audio_read', 'p', 'second']]);
  assert.equal(run('undoStack.length'), 1);
});

test('Wave C analysis saves only the selected audio ref and respects key confidence', async () => {
  const calls = [];
  const { get, run } = appHarness((tool, args) => {
    calls.push({ tool, ...args });
    return calls.length === 1 ? metrics : { ...metrics, key_root: 'A', key_confidence: 0.15, integrated_lufs: 0 };
  });
  run("clips = [{id: 'midi'}, {id: 'beat', audio_ref_id: 'wav'}]; selectedClipId = 'midi'");
  await get('btn-analyze-clip').click();
  assert.equal(calls.length, 0);
  run("selectedClipId = 'beat'");
  await get('btn-analyze-clip').click();
  const { request_id, ...save } = calls[0];
  assert.match(request_id, /^ana-/);
  assert.deepEqual(save, { tool: 'media_analyze', project_id: 'p', audio_ref_id: 'wav',
    save_to_ref: true, expected_revision: 1 });
  assert.equal(run('currentProject.revision'), 2);
  assert.equal(get('clip-inspector-readout').textContent, '128 BPM · F min · drums · -11.4 LUFS');
  assert.equal(get('lcd-key').textContent, 'F MIN');
  await get('btn-dock-analyze').click();
  assert.equal(calls[1].expected_revision, 2);
  assert.notEqual(calls[1].request_id, request_id);
  assert.equal(get('lcd-key').textContent, 'F MIN');
  assert.match(get('clip-inspector-readout').textContent, /0\.0 LUFS/);
  run("selectedClipId = 'midi'; updateClipInspectorBar()");
  assert.doesNotMatch(get('clip-inspector-readout').textContent, /LUFS/);
});

test('Wave C loads saved badges and resolves analysis revisions after queued edits', async () => {
  const calls = [];
  const { get, run } = appHarness((tool, args) => {
    calls.push(args);
    return { ok: false, error: { code: 'daw.revision_conflict', message: 'Conflict' } };
  });
  run(`
    clips = [{id: 'beat', audio_ref_id: 'wav'}];
    audioRefs = [{id: 'wav', analysis: {bpm_estimate: 111, predicted_role: 'bass'}}];
    selectedClipId = 'beat';
    updateClipInspectorBar();
    enqueueEdit(async () => { currentProject.revision = 6; });
  `);
  assert.equal(get('clip-inspector-readout').textContent, '111 BPM \u00b7 bass');
  assert.equal(get('prod-analysis').textContent, '111 BPM \u00b7 bass');
  await get('btn-dock-analyze').click();
  assert.equal(calls[0].expected_revision, 6);
  assert.equal(run('currentProject.revision'), 7);
  assert.equal(get('banner').textContent, 'Conflict');
});

test('Wave C ignores a stale plan, analysis and late generation after switching projects', async () => {
  let respond;
  const { get, run } = appHarness(() => new Promise(resolve => { respond = resolve; }));
  get('prod-plan-preview').hidden = true;
  const plan = get('btn-prod-plan').click();
  run('currentProject.revision++');
  respond({ tracks: ['stale'] });
  await plan;
  assert.equal(get('prod-plan-preview').hidden, true);
  run("clips = [{id: 'beat', audio_ref_id: 'wav'}]; selectedClipId = 'beat'");
  const analysis = get('btn-analyze-clip').click();
  await new Promise(resolve => setImmediate(resolve));
  run("selectedClipId = 'other'");
  respond(metrics);
  await analysis;
  assert.equal(get('lcd-key').textContent, undefined);
  assert.equal(run('clipAnalyses.size'), 0);
  get('dock-ai-prompt').value = 'beat';
  get('dock-ai-takes').value = '3';
  const generation = get('btn-dock-ai-gen').click();
  await new Promise(resolve => setImmediate(resolve));
  run("currentProject = { id: 'other', revision: 10 }; pushUndoSnapshot(cloneSnapshot())");
  respond(rankedResult);
  await generation;
  assert.equal(run('currentProject.id'), 'other');
  assert.equal(run('undoStack.length'), 1);
  assert.equal(get('dock-take-cards').children.length, 0);
});

test('Wave C forwards the selected separator to manual and automatic splits and reports the one used', async () => {
  const splits = [];
  const { get, run } = appHarness((tool, args, options) => {
    if (tool === 'ace_flash_render') return { clip_id: 'generated', audio_ref_id: 'new', start_tick: 99 };
    splits.push({ tool, ...args, timeout: options.timeoutMs });
    return { stems: [1, 2, 3, 4], separator_used: 'studio_htdemucs' };
  });
  run("clips = [{id: 'beat', audio_ref_id: 'wav', start_tick: 480}]; selectedClipId = 'beat'");
  get('stem-quality-mode').value = 'studio_htdemucs';
  await get('btn-stem-split-sel').click();
  assert.equal(splits[0].tool, 'stem_split');
  assert.equal(splits[0].quality_mode, 'studio_htdemucs');
  assert.equal(splits[0].start_tick, 480);
  assert.match(get('banner').textContent, /4 stems.*Studio HTDemucs/);
  get('dock-ai-takes').value = '1';
  get('dock-ai-prompt').value = 'drums';
  get('dock-ai-autosplit').checked = true;
  get('stem-quality-mode').value = 'auto';
  const render = get('btn-dock-ai-gen').click();
  get('stem-quality-mode').value = 'instant_dsp';
  await render;
  assert.deepEqual(splits.map(s => s.timeout), [600000, 600000]);
  assert.equal(splits[1].quality_mode, 'auto');
  assert.equal(splits[1].mute_source_clip_id, 'generated');
  assert.match(get('banner').textContent, /Studio HTDemucs/);
});

test('Wave C keeps a successful single render visible when the separator fails', async () => {
  const { get, run } = appHarness(tool => {
    if (tool === 'ace_flash_render') return { clip_id: 'clip', audio_ref_id: 'master' };
    return { ok: false, error: { message: 'Separator unavailable' } };
  });
  get('dock-ai-prompt').value = 'drums';
  get('dock-ai-autosplit').checked = true;
  await get('btn-dock-ai-gen').click();
  assert.equal(run('currentProject.revision'), 2);
  assert.equal(get('btn-dock-ai-gen').disabled, false);
  assert.match(get('dock-ai-out').textContent, /Clip placed.*Separator unavailable/);
});

test('Wave C preserves all sound presets, strict CSP and the timeline hidden rule', () => {
  const html = source('index.html');
  assert.match(html, /id="dock-tab-ai"[^>]*>AI Producer</);
  for (const id of ['prod-style', 'prod-bars', 'prod-root', 'prod-scale', 'prod-brief', 'prod-plan-preview',
    'dock-ai-engine', 'dock-ai-takes', 'dock-take-cards', 'stem-quality-mode', 'btn-analyze-clip']) {
    assert.equal(html.split('id="' + id + '"').length, 2, id);
  }
  const select = id => html.split('id="' + id + '"')[1].split('</select>')[0];
  assert.equal(select('dock-sound-preset').match(/<option\b/g).length, 20);
  assert.deepEqual([...select('stem-quality-mode').matchAll(/value="([^"]+)"/g)].map(m => m[1]),
    ['auto', 'instant_dsp', 'studio_htdemucs', 'premium_roformer']);
  assert.match(html, /style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'none'/);
  assert.doesNotMatch(html, /<style\b|\s(?:style|on\w+)\s*=/i);
  for (const file of ['app.js', 'labs.js']) assert.doesNotMatch(source(file), /window\.(?:prompt|alert|confirm)\s*\(/);
  assert.match(source('daw.css'), /\.roll-wrap \[hidden\][^{]*\{\s*display: none !important;/);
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
  get('arr-render-depth').value = '24';
  get('arr-render-fmt').value = 'flac';
  get('arr-render-fmt').change();
  assert.equal(get('arr-depth-24').disabled, false);
  assert.equal(get('arr-render-depth').value, '24');
  get('arr-render-start').value = '7';
  await get('btn-render').click();
  assert.equal(calls[0].args.master_gain, 0.63);
  assert.equal(calls[0].args.bit_depth, 24);
  get('arr-render-fmt').value = 'wav';
  get('arr-render-fmt').change();
  assert.equal(get('arr-depth-24').disabled, false);
  assert.equal(calls[0].args.tail_seconds, 1.5);
  assert.equal(calls[0].args.start_seconds, undefined);
  assert.equal(get('btn-download-mix').disabled, false);
  await get('btn-download-mix').click();
  assert.equal(calls.at(-1).args.preview, false);
  assert.equal(run('saved.name'), 'mix.flac');
  assert.equal(await run('saved.blob.text()'), 'fLaC');
});

test('large renders offer the resolved path without reading or decoding pages', async () => {
  const calls = [];
  const path = 'E:\\Studio Projects\\data\\renders\\Full Act.wav';
  const { run, get } = appHarness(tool => {
    calls.push(tool);
    return { done: true, relative_path: 'data/renders/Full Act.wav', resolved_path: path, file_size_bytes: 3110400044 };
  });
  await get('btn-render').click();
  assert.ok(get('banner').textContent.includes(path));
  await get('btn-download-mix').click();
  assert.deepEqual(calls, ['arrangement_render']);
  assert.match(get('banner').textContent, /3110400044 bytes.*shorter range.*96 MiB/);
  assert.equal(get('btn-download-mix').disabled, false);
  run('let copied; const navigator = { clipboard: { writeText(path) { copied = path; } } };');
  const copy = get('banner').lastChild;
  assert.equal(copy.textContent, 'Copy path');
  await copy.click();
  assert.equal(run('copied'), path);
});

test('older render hosts need at most one page to reject an oversized browser transfer', async () => {
  const calls = [];
  const { run, get } = appHarness((tool, args) => {
    calls.push([tool, args.offset]);
    return { total_bytes: 96 * 1024 * 1024 + 1, get base64() { assert.fail('decoded an oversized file'); } };
  });
  run("lastMix = { pid: 'p', path: 'data/renders/three.wav' }");
  await get('btn-download-mix').click();
  await get('btn-download-mix').click();
  assert.deepEqual(calls, [['audio_read', 0]]);
  assert.match(get('banner').textContent, /data\/renders\/three.wav.*100663297 bytes/);
  assert.equal(get('btn-render').disabled, false);
});

test('track actions, visual rack and drawer saves each add one undo entry and failed saves preserve history', async () => {
  const writes = [];
  const { run } = appHarness((tool, args) => {
    if (args.fail) throw new Error('write failed');
    if (tool === 'project_edit') writes.push(args.edits);
    return { revision: 2 };
  });
  run("tracks[0].name = 'Before'; pushUndoSnapshot(cloneSnapshot())");
  for (const action of ['rename', 'reorder', 'set_routing', 'color']) {
    await run("trackAction('" + action + "', { track_id: 't' })");
  }
  assert.equal(run('undoStack.length'), 5);
  await run("editRack('t', chain => chain.push({ type: 'eq3' }))");
  await run("api('fx_chain_set', {project_id:'p', track_id:'t', chain:[]})");
  assert.equal(run('undoStack.length'), 7);
  run("tracks[0].fx_chain = [{type:'eq3'}]");
  await run("applySnapshot('undo')");
  assert.deepEqual(JSON.parse(writes[0][0].record).fx_chain, []);
  await assert.rejects(run("api('fx_chain_set', {project_id:'p', track_id:'t', chain:[], fail:true})"));
  await run("trackAction('rename', {track_id:'t', fail:true})");
  assert.equal(run('undoStack.length'), 6);
  assert.equal(run('redoStack.length'), 1);
});

test('playing seeks dispatch immediately with exact MIDI, even with a cold background sample', async () => {
  const { run } = appHarness(() => assert.fail('unexpected host call'));
  run(`
    const calls = [];
    engine.playing = true;
    engine.stop = () => calls.push('stop');
    engine.start = (schedule, step, provider, options) => calls.push(['start', step, options.exactMidi]);
    engine.seekWarm = (step, schedule, provider, options) => calls.push([
      'warm', step, schedule === scheduleForStep, provider().tracks === tracks, options.exactMidi,
    ]);
    clips = [{ audio_ref_id:'ready', track_id:'t' }, { audio_ref_id:'cold', track_id:'t' }];
    audioRefs = [{ id:'ready', sha256:'a' }, { id:'cold' }];
    engine.audioBuffers.set('ready', { sha256:'a', buffer:{} });
    engine.loadAudioBuffer = ref => { calls.push(ref.id); return new Promise(() => {}); };
    arrangement.onSeekTick(1515);
  `);
  assert.deepEqual(JSON.parse(run('JSON.stringify(calls)')), [['warm', 12.625, true, true, true], 'cold']);
  run("engine.seekWarm = undefined; engine.audioBuffers.set('cold', {sha256:''})");
  await run('startTransport(8.75)');
  assert.deepEqual(JSON.parse(run('JSON.stringify(calls.slice(2))')), [['start', 8.75, true]]);
});

test('preload skips warm buffers, repaints one shared decode once and honors monitoring quality', async () => {
  const requests = [];
  const { run, get } = appHarness((tool, args) => { requests.push([tool, args.preview]); return {}; });
  run(`
    clips = [{ audio_ref_id:'a', track_id:'t' }];
    audioRefs = [{ id:'a', sha256:'new' }];
    engine.audioBuffers.set('a', { sha256:'old' });
    let invalidations = 0, shared, quality = 'preview';
    arrangement.invalidateStatic = () => invalidations++;
    engine.getMonitorQuality = () => quality;
    engine.setMonitorQuality = value => { quality = value; shared = null; };
    engine.loadAudioBuffer = (ref, read) => shared ??= read(ref.id, 0).then(() => {
      engine.audioBuffers.set(ref.id, {sha256:ref.sha256, buffer:{}});
    });
  `);
  await run("Promise.all([preloadProjectAudioBuffers('p', null), preloadProjectAudioBuffers('p', null)])");
  await run("preloadProjectAudioBuffers('p', null)");
  assert.equal(run('invalidations'), 1);
  assert.deepEqual(requests, [['audio_read', true]]);
  const toggle = get('btn-monitor-quality');
  await toggle.click();
  assert.equal(toggle.textContent, 'Source WAV');
  assert.equal(run('quality'), 'source');
  await run('shared');
  assert.deepEqual(requests.at(-1), ['audio_read', false]);
  await toggle.click();
  assert.equal(toggle.textContent, 'Preview');
  assert.deepEqual(requests.at(-1), ['audio_read', true]);
});

test('the app frame loop leaves settled meters idle and uses the scrub tick for the LCD', () => {
  const { run, get, window } = appHarness(() => {});
  run(`
    let trackReads = 0, masterReads = 0, scopeReads = 0;
    trackMeterStates.set('t', new LedMeterState());
    trackMeterEls.set('t', {});
    scopeViz.render = () => scopeReads++;
    engine.getMasterMeter = () => { masterReads++; return {l:0,r:0}; };
    engine.getTrackMeter = () => { trackReads++; return {l:0,r:0}; };
    arrangement.flushFrame = () => {};
    arrangement.setPlayhead = () => {};
    globalThis.drawStereoLedMeter = () => {};
  `);
  for (let i = 0; i < 100; i++) window.frame(i * 17);
  assert.equal(run('trackReads + masterReads + scopeReads'), 3);
  run('engine.playing = true; engine.getFractionalStep = () => 100; arrangement.visualTick = 36655; arrangement.onScrubTick(36655)');
  for (let i = 100; i < 160; i++) window.frame(i * 17);
  assert.equal(get('lcd-pos').textContent, formatBarBeatTick(36655));
  assert.equal(run('trackReads'), 31);
});

test('changing monitor quality during a cold start resumes once at the newly committed scrub position', async () => {
  const { run, get } = appHarness(() => {});
  run(`
    const starts = [], pending = [];
    engine.ensureCtx = () => (engine.ctx = { currentTime: 0 });
    engine.start = (schedule, step) => { starts.push(step); engine.playing = true; };
    engine.loadAudioBuffer = ref => new Promise(resolve => pending.push(resolve));
    arrangement.setPlayhead = arrangement.invalidateStatic = () => {};
    audioRefs = [{ id: 'a' }];
    clips = [{ id: 'clip', track_id:'t', audio_ref_id: 'a', start_tick: 0, length_ticks: 8000 }];
    const initial = startTransport(1);
    arrangement.onSeekTick(2700);
  `);
  const switching = get('btn-monitor-quality').click();
  assert.equal(run('pending.length'), 3);
  run("engine.audioBuffers.set('a', {buffer:{}}); pending[2]();");
  await switching;
  await run('pending[1](); pending[0](); initial');
  assert.equal(run('starts.join()'), '22.5');
  assert.equal(run('pendingStartStep'), null);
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

// Wave B3. Inspect graph edges as well as settings so a parallel master path
// or a stale send after a routing change fails the regression.
function graphHarness() {
  const { engine, starts } = audioHarness();
  const ctx = engine.ctx;
  const node = extra => ({
    outputs: new Set(),
    links: [],
    connect(dest, channel = 0, input = 0) {
      this.outputs.add(dest);
      this.links.push({ dest, channel, input });
      dest.channel = channel;
      return dest;
    },
    disconnect(dest) {
      if (dest) {
        this.outputs.delete(dest);
        this.links = this.links.filter(link => link.dest !== dest);
      } else {
        this.outputs.clear();
        this.links = [];
      }
    },
    ...extra,
  });
  const createGain = ctx.createGain;
  ctx.createGain = () => node({ gain: createGain().gain });
  ctx.createChannelSplitter = () => node();
  ctx.createChannelMerger = () => node();
  ctx.createDelay = max => node({ max, delayTime: { setTargetAtTime(v) { this.value = v; } } });
  const createBiquadFilter = ctx.createBiquadFilter;
  ctx.createBiquadFilter = () => {
    const { frequency, Q, gain } = createBiquadFilter();
    return node({ frequency, Q, gain });
  };
  ctx.createAnalyser = () => node({
    getFloatTimeDomainData(out) { out.fill(this.channel ? 0.25 : 0); },
    getByteFrequencyData(out) { out.fill(88); },
  });
  engine.masterGain = ctx.createGain();
  return { engine, ctx, starts };
}

test('group output, shared pre/post aux sends, mute, solo and live re-routing', () => {
  const { engine, ctx } = graphHarness();
  const track = { id: 't', output_bus_id: 'group', solo: true, gain: 0, sends: [
    { bus_id: 'aux', level: 0.6, pre_fader: true },
    { bus_id: 'aux', level: 0.3, pre_fader: false },
  ] };
  const buses = [{ id: 'group', kind: 'bus' }, { id: 'aux', kind: 'aux' }];
  engine.setTrackRacks([track, ...buses]);
  const input = engine.trackOutput(ctx, 't');
  const strip = engine.trackStrips.get('t');
  const group = engine.trackStrips.get('group');
  const aux = engine.trackStrips.get('aux');
  const [pre, post] = strip.sends;
  assert.deepEqual([...strip.output.outputs], [group.input, post.node]);
  assert.ok(group.output.outputs.has(engine.masterGain));
  assert.ok(group.mixGain.gain.value > 0 && aux.mixGain.gain.value > 0);
  assert.ok(strip.autoGain.outputs.has(pre.node));
  assert.equal(pre.node.gain.value, 0.6);
  assert.equal(post.node.gain.value, 0.3);
  for (const send of [pre, post]) assert.deepEqual([...send.node.outputs], [aux.input]);
  engine.setTrackRacks([{ ...track, mute: true }, ...buses]);
  assert.equal(pre.node.gain.value, 0);
  engine.setTrackRacks([{ id: 't', output_bus_id: 'gone' }]);
  assert.equal(engine.trackOutput(ctx, 't'), input);
  assert.deepEqual([...strip.output.outputs], [engine.masterGain]);
  assert.ok(!strip.autoGain.outputs.has(pre.node));
  assert.equal(pre.node.outputs.size + post.node.outputs.size, 0);
});

test('routing rejects self, indirect output and mixed aux feedback cycles', () => {
  const { engine, ctx } = graphHarness();
  engine.setTrackRacks([
    { id: 'a', output_bus_id: 'b', sends: [{ bus_id: 'a' }] },
    { id: 'b', output_bus_id: 'c' },
    { id: 'c', output_bus_id: 'a', sends: [{ bus_id: 'b' }, { bus_id: 'd' }] },
    { id: 'd', sends: [{ bus_id: 'a' }] },
  ]);
  engine.trackOutput(ctx, 'a');
  const [a, b, c, d] = ['a', 'b', 'c', 'd'].map(id => engine.trackStrips.get(id));
  assert.ok(a.output.outputs.has(b.input) && b.output.outputs.has(c.input));
  assert.ok(c.output.outputs.has(engine.masterGain));
  assert.equal(c.sends.length, 1);
  assert.ok(c.sends[0].node.outputs.has(d.input));
  assert.equal(a.sends.length + d.sends.length, 0);
});

test('strip meter reads split PCM, FFT attaches lazily and switches EQ sides cleanly', () => {
  const { engine, ctx } = graphHarness();
  engine.setTrackRacks([{ id: 't', fx_chain: [{ type: 'eq3' }] }]);
  engine.trackOutput(ctx, 't');
  const meter = engine.getTrackMeter('t');
  assert.equal(meter.l, 0);
  assert.ok(Math.abs(meter.r - (20 * Math.log10(0.25) + 60) / 60) < 1e-12);
  assert.equal(meter.peakLinear, 0.25);
  assert.equal(meter.peakDbfs, 20 * Math.log10(0.25));
  assert.equal(engine._fftTap, null);
  const bins = new Uint8Array(512);
  assert.ok(engine.getTrackFftSpectrum('t', bins, 'pre'));
  assert.equal(bins[10], 88);
  const before = engine._fftTap;
  assert.equal(before.analyser.fftSize, 1024);
  assert.equal(before.source, engine.racks.get('t').eqInput);
  engine.getTrackFftSpectrum('t', bins);
  assert.equal(engine._fftTap.source, engine.racks.get('t').eqOutput);
  assert.ok(!before.source.outputs.has(before.analyser));
  engine.releaseTrackFft();
  assert.equal(engine._fftTap, null);
  const simple = audioHarness().engine;
  simple.trackOutput(simple.ctx, 't');
  assert.deepEqual(simple.getTrackMeter('t'), { l: 0, r: 0, peakLinear: 0, peakDbfs: -Infinity, rmsLinear: 0 });
  assert.equal(simple.getTrackFftSpectrum('t', bins), false);
});

test('Pro-EQ 3 combines exact biquad magnitudes in dB and tolerates mock nodes', () => {
  const { engine: { ctx } } = audioHarness();
  const rack = buildRack(ctx, [{ type: 'eq3' }, { type: 'eq3', enabled: false }]);
  const hz = Float32Array.of(60, 1000, 12000);
  assert.equal(rack.getEqFrequencyResponse(hz), null);
  assert.deepEqual(rack.eqFilters.map(f => f.type), ['lowshelf', 'peaking', 'highshelf']);
  rack.eqFilters.forEach((f, i) => {
    f.getFrequencyResponse = (freqs, mag, phase) => {
      assert.equal(freqs, hz);
      assert.equal(phase.length, hz.length);
      mag.set([[2, 1, 1], [0.5, 2, 1], [1, 2, 0.5]][i]);
    };
  });
  const db = rack.getEqFrequencyResponse(hz);
  assert.ok(db instanceof Float32Array);
  assert.deepEqual(Array.from(db, v => Math.round(v * 100)), [0, 1204, -602]);
});

test('marquee selects active notes only, group moves on a triplet grid and deletes by ID', () => {
  const canvas = {
    style: {}, getBoundingClientRect: () => ({ left: 0, top: 0 }),
    addEventListener(type, fn) { this[type] = fn; },
  };
  let moves, removed, inserted;
  const roll = new ProPianoRoll({
    gridCanvas: canvas, onMoveNotes: m => { moves = m; }, onDeleteNotes: ids => { removed = ids; },
    onToggleNote: (pitch, step) => { inserted = step * STEP_TICKS; },
  });
  roll.draw = roll._syncSizes = () => {};
  const clips = ['c', 'ghost'].map(id => ({ id, track_id: 't', length_ticks: 1920, offset_ticks: 30 }));
  const notes = [60, 62, 60].map((pitch, i) => ({
    id: String(i), clip_id: i === 2 ? 'ghost' : 'c', start_tick: i === 1 ? 270 : 150, pitch, length_ticks: 120,
  }));
  roll.setData({ tracks: [{ id: 't' }], clips, notes, selectedTrackId: 't' });
  for (const ticks of [120, 240, 160, 60, 80]) {
    roll.setGridDivision(ticks);
    assert.equal(roll.gridTicks, ticks);
    assert.equal(Math.round(roll._gridStep(roll.stepW * ticks / 120 + 1) * 120), ticks);
  }
  const ptr = (clientX, pitch, shiftKey = false) => ({
    button: 0, clientX, clientY: (roll.maxPitch - pitch + 0.5) * roll.rowH, shiftKey,
  });
  canvas.pointerdown(ptr(10, 63, true));
  canvas.pointermove(ptr(65, 59));
  canvas.pointerup();
  assert.deepEqual([...roll.selectedNoteIds], ['0', '1']);
  canvas.pointerdown(ptr(44, 62));
  canvas.pointermove(ptr(58, 64));
  canvas.pointerup();
  assert.deepEqual(moves, [{ id: '0', start_tick: 230, pitch: 62 }, { id: '1', start_tick: 350, pitch: 64 }]);
  canvas.pointerdown(ptr(44, 62));
  canvas.pointermove(ptr(3000, 62));
  assert.equal(roll._moving.dt, 1520);
  canvas.pointermove(ptr(-3000, 62));
  assert.equal(roll._moving.dt, -80);
  canvas.pointerup();
  assert.ok(roll.deleteSelectedNotes());
  assert.deepEqual(removed, ['0', '1']);
  assert.equal(roll.deleteSelectedNotes(), false);
  canvas.pointerdown(ptr(14, 65));
  assert.equal(inserted, 80);
});

test('timeline reaches 960 px/bar and Alt-click cycles the exact unsnapped breakpoint', () => {
  const canvas = { getBoundingClientRect: () => ({ left: 0, top: 0 }), addEventListener(k, fn) { this[k] = fn; } };
  const point = { tick: 213, value: 0, curve: 'linear' };
  const timeline = new ArrangementTimeline(canvas, null, {
    onEditAutomation: event => {
      assert.equal(event.tick, 213);
      assert.equal(event.value, 0);
      point.curve = event.curve;
    },
  });
  timeline.draw = () => {};
  timeline.setZoom(2000);
  assert.equal(timeline.barWidth, 960);
  timeline.tracks = [{ id: 't' }];
  timeline.trackViews.set('t', 'pan');
  timeline.automation = [{ track_id: 't', param: 'pan', points: [point] }];
  for (const curve of ['exp', 'step', 'linear']) {
    canvas.pointerdown({ button: 0, clientX: 106.5, clientY: 140, altKey: true });
    assert.equal(point.curve, curve);
  }
});

test('pad samples start on the audio clock, record on the selected track and replay through the sampler', () => {
  const { engine, starts } = graphHarness();
  engine.ctx.currentTime = 0.5;
  engine.triggerSamplerPad('t', 36, 'a', 90);
  assert.equal(starts[0].buffer, engine.audioBuffers.get('a').buffer);
  assert.equal(starts[0].when, 0.5);
  const { run, get, window } = appHarness(() => {});
  assert.equal(get('pad-grid').children.length, 16);
  run(`
    tracks[0].kind = 'midi';
    recording = engine.playing = dockOpen = true;
    armedTrackIds.add('other');
    engine.ctx = { currentTime: 0 };
    engine.triggerSamplerPad = (...args) => { globalThis.hit = args; };
    dockTab = 'pads';
    padAssignments.set('t', new Map([[36, 'a']]));
  `);
  window.keydown({ code: 'Digit1', key: '1', preventDefault() {} });
  assert.equal(run('hit.join()'), 't,36,a,104');
  assert.equal(run('recordedNotesBuffer[0].trackId'), 't');
  run(`
    const ev = recordedNotesBuffer[0];
    clips = [ev.newClip];
    notes = [{id: ev.id, pitch: ev.pitch, start_tick: 0, clip_id: ev.clipId}];
    rebuildMidiStepIndex();
  `);
  assert.equal(run('scheduleForStep(0)[0].samplerPad'), true);
  assert.equal(run('scheduleForStep(0)[0].audioRefId'), 'a');
});

test('inline rename commits once, Escape cancels, transforms and stems use current revisions', async () => {
  const calls = [];
  const { run, get } = appHarness((tool, args) => { calls.push({ tool, ...args }); return {}; });
  run(`
    tracks[0].name = 'Old';
    const label = document.createElement('span');
    wireTrackName(label, tracks[0]);
    label.dblclick();
    label.replacement.value = '  Lead  ';
    label.replacement.keydown({ key: 'Enter', stopPropagation() {}, preventDefault() {} });
    label.replacement.blur();
    label.dblclick();
    label.replacement.keydown({ key: 'Escape', stopPropagation() {}, preventDefault() {} });
    clips = [{ id: 'c', track_id: 't' }];
  `);
  get('roll-grid').value = '80';
  get('roll-swing').value = '40';
  await get('btn-quantize').click();
  await get('btn-oct-down').click();
  get('arr-render-depth').value = '24';
  get('arr-render-sr').value = '48000';
  await get('btn-export-stems').click();
  assert.deepEqual(calls.map(c => c.action), ['rename', 'quantize', 'transpose', 'export_stems']);
  assert.deepEqual(calls.map(c => c.expected_revision), [1, 2, 3, 4]);
  assert.ok(calls.every(c => c.request_id && c.project_id === 'p'));
  assert.equal(calls[0].name, 'Lead');
  assert.equal(calls[1].tool, 'midi_transform');
  assert.equal(calls[1].grid_ticks, 80);
  assert.equal(calls[1].swing, 0.4);
  assert.equal(calls[1].clip_id, 'c');
  assert.equal(calls[2].semitones, -12);
  assert.equal(calls[3].bit_depth, 24);
  assert.equal(calls[3].sample_rate, 48000);
  assert.equal(calls[3].tool, 'track_action');
});

test('loudness cells accept real zero values and clear when optional measurements disappear', async t => {
  const get = labsHarness(t);
  const readings = { integrated_lufs: -13.38, true_peak_dbtp: 0, stereo_correlation: -0.37 };
  wireLabs({ api: async () => ({ peak_dbfs: -1, rms_dbfs: -2, headroom_db: 1, crest_factor_db: 1, ...readings }) });
  get('meter-wav-path').value = 'song.wav';
  await get('meter-form').submit({ preventDefault() {} });
  assert.equal(get('meter-lufs').textContent, '-13.4 LUFS');
  assert.equal(get('meter-true-peak').textContent, '0.0 dBTP');
  assert.equal(get('meter-correlation').textContent, '-0.37');
  readings.stereo_correlation = null;
  await get('meter-form').submit({ preventDefault() {} });
  assert.equal(get('meter-correlation').textContent, '—');
});

test('Wave B3 dock and track tools stay under strict external-only CSP', () => {
  const html = source('index.html');
  for (const id of ['dock-tab-pads', 'dock-panel-pads', 'pad-grid', 'track-actions', 'btn-export-stems', 'roll-grid']) {
    assert.match(html, new RegExp('id="' + id + '"'));
  }
  assert.match(html, /style-src 'self'/);
  assert.doesNotMatch(html, /<style\b|\s(?:style|on\w+)\s*=/i);
  assert.match(source('daw.css'), /\.roll-wrap \[hidden\]/);
  for (const file of readdirSync(new URL('../ui/', import.meta.url)).filter(f => f.endsWith('.js'))) {
    assert.doesNotMatch(source(file), /window\.(?:prompt|alert|confirm)\s*\(/);
  }
});


function canvasFixture(t) {
  const old = globalThis.window;
  globalThis.window = { devicePixelRatio: 1 };
  t.after(() => {
    if (old === undefined) delete globalThis.window;
    else globalThis.window = old;
  });
  const strokes = [];
  const fills = [];
  const labels = [];
  let path;
  const ctx = {
    setTransform() {}, save() {}, restore() {}, scale() {}, translate() {}, strokeRect() {},
    fillRect(x, y, w, h) { fills.push({ x, y, w, h, color: this.fillStyle }); },
    beginPath() { path = []; }, lineTo(x, y) { path.push([x, y]); }, moveTo(x, y) { path.push([x, y]); },
    stroke() { strokes.push({ color: this.strokeStyle, path }); },
    createLinearGradient: () => ({ addColorStop() {} }),
    closePath() {}, fill() {}, rect() {}, arc() {}, arcTo() {}, clip() {},
    fillText(label) { labels.push(label); }, setLineDash() {},
  };
  return { ctx, strokes, fills, labels, canvas: {
    addEventListener() {}, style: {}, getContext: () => ctx,
    getBoundingClientRect: () => ({ width: 320, height: 96 }),
  } };
}

test('scope stays flat in silence, detects right-only audio and maps overlay bins to Hz', t => {
  const { canvas, ctx, strokes } = canvasFixture(t);
  const tag = { classList: { toggle() {} } };
  const scope = new MasterScopeVisualizer(canvas, tag);
  const engine = { playing: true, getScopeBuffers: () => true };
  scope.render(engine, 200);
  assert.equal(tag.textContent, 'STANDBY');
  const standby = strokes.length;
  engine.getScopeBuffers = (l, bins, r) => { r.fill(0.25); bins.fill(35); return true; };
  scope.render(engine, 500);
  assert.equal(tag.textContent, 'LIVE DSP');
  assert.equal(strokes.length - standby, standby + 2);
  assert.notEqual(strokes.at(-1).path[0][1], strokes.at(-2).path[0][1]);
  const freqs = [];
  drawEqSpectrumOverlay(ctx, new Uint8Array(512), 48000, 320, 96, hz => { freqs.push(hz); return hz; });
  assert.equal(freqs[0], 48000 / 1024);
  assert.ok(freqs.at(-1) <= 20000);
});

test('only overlapping audio on a shared lane draws a pair of equal-power curves', t => {
  const { canvas, strokes } = canvasFixture(t);
  const timeline = new ArrangementTimeline(canvas, null);
  const audio = { track_id: 't', audio_ref_id: 'audio', start_tick: 0, length_ticks: 1920 };
  timeline.setState({
    tracks: [{ id: 't' }, { id: 'other' }],
    clips: [
      { ...audio, id: 'a' }, { ...audio, id: 'b', start_tick: 960 },
      { ...audio, id: 'c', track_id: 'other' }, { ...audio, id: 'd', audio_ref_id: null },
    ],
  });
  const curves = strokes.filter(s => ['#a5f3fc', '#fde68a'].includes(s.color));
  assert.equal(curves.length, 2);
  const [rise, fall] = curves.map(c => c.path);
  const floor = rise[0][1];
  const height = floor - fall[0][1];
  assert.ok(height > 0);
  for (let i = 0; i < rise.length; i++) {
    const power = ((floor - rise[i][1]) / height) ** 2 + ((floor - fall[i][1]) / height) ** 2;
    assert.ok(Math.abs(power - 1) < 1e-6);
  }
});

test('management menu confirms deletion before dispatch and uses separate bus/aux kinds', async () => {
  const calls = [];
  const { run, get } = appHarness((tool, args) => { calls.push(args); return {}; });
  run("tracks[0].name = 'Kit'; tracks[0].frozen = true; syncTrackTools()");
  await get('track-freeze').click();
  await get('btn-add-bus').click();
  await get('btn-add-aux').click();
  const chooseDelete = () => get('track-actions').change({ target: { value: 'delete' } });
  chooseDelete();
  assert.equal(get('track-delete-pill').hidden, false);
  get('track-delete-cancel').click();
  assert.equal(calls.length, 3);
  chooseDelete();
  await get('track-delete-confirm').click();
  assert.deepEqual(calls.map(c => c.action), ['unfreeze', 'create_bus', 'create_bus', 'delete']);
  assert.equal(calls[1].kind, 'bus');
  assert.equal(calls[2].kind, 'aux');
  assert.equal(calls[3].track_id, 't');
});


test('EQ reads only with the dock open and a Mid wheel burst commits one Q change', async () => {
  const calls = [];
  const { run, get } = appHarness((tool, args) => calls.push({ tool, args }));
  const canvas = get('visual-eq-canvas');
  canvas.getBoundingClientRect = () => ({ left: 0, top: 0, width: 460, height: 148 });
  canvas.getContext = () => ({
    setTransform() {}, fillRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() {},
    fillText() {}, closePath() {}, fill() {}, arc() {},
  });
  run(`
    let reads = 0;
    engine.getTrackFftSpectrum = () => { reads++; return false; };
    tracks[0].fx_chain = [{ type: 'eq3', params: { mid_q: 1 } }];
    drawVisualEqCurve();
  `);
  assert.equal(run('reads'), 0);
  get('dock-tab-fx').click();
  run('drawVisualEqCurve()');
  assert.equal(run('reads'), 1);
  for (let i = 0; i < 2; i++) canvas.wheel({
    clientX: run('freqToEqX(1000, 460)'), clientY: run('dbToEqY(0, 148)'), deltaY: -1, preventDefault() {},
  });
  assert.match(get('eq-readout').textContent, /Q 1\.2/);
  await canvas.pointerup();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].args.chain[0].params.mid_q, 1.2);
  get('dock-tab-fx').click();
  assert.equal(run('const before = reads; drawVisualEqCurve(); reads === before'), true);
});

test('mix selectors omit self, route to a bus and key from another track', async () => {
  const calls = [];
  const { run } = appHarness((tool, args) => { calls.push(args); });
  const controls = run(`
    tracks.push({ id: 'bus', kind: 'bus', name: 'Group' }, { id: 's', kind: 'midi', name: 'Synth' });
    buildRoutingControls(tracks[0]);
  `);
  const output = controls.children[0].lastChild;
  const key = controls.children[1].lastChild;
  assert.equal(output.children.map(o => o.value).join(), ',bus');
  assert.equal(key.children.map(o => o.value).join(), ',bus,s');
  output.value = 'bus';
  await output.change();
  key.value = 's';
  await key.change();
  const [target, tap, amount] = controls.children[2].children;
  target.value = 'bus';
  target.change();
  tap.value = 'pre';
  amount.value = '35';
  await amount.change();
  assert.ok(calls.every(c => c.action === 'set_routing' && c.track_id === 't'));
  assert.equal(calls[0].output_bus_id, 'bus');
  assert.equal(calls[1].sidechain_source_track_id, 's');
  assert.deepEqual(JSON.parse(JSON.stringify(calls[2].sends)), [{ bus_id: 'bus', level: 0.35, pre_fader: true }]);
});

test('frozen playback uses one clean print per pass, live routing and exact seek offsets', () => {
  const { engine, ctx, starts } = graphHarness();
  const print = { duration: 3 };
  engine.audioBuffers.set('print', { buffer: print, playbackGain: 3.75 });
  const track = { id: 't', frozen: true, frozen_audio_ref_id: 'print', gain: 0.25, pan: 0.4,
    fx_chain: [{ type: 'compressor' }], output_bus_id: 'bus', solo: true,
    sends: [{ bus_id: 'aux', level: 0.5, pre_fader: true }] };
  const tracks = [track, { id: 'bus', kind: 'bus' }, { id: 'aux', kind: 'aux' }];
  const clips = [{ track_id: 't', audio_ref_id: 'a', length_ticks: 1920 }];
  const automation = [{ track_id: 't', param: 'gain_db', points: [{ tick: 0, value: -12 }] }];
  engine.updateLiveArrangement({ tracks, clips, automation });
  engine.playNote = engine.triggerSamplerPad = () => assert.fail('printed MIDI retriggered');
  try {
    engine.start(() => [{ trackId: 't', pitch: 36 }], 0, () => ({ tracks, clips }));
    ctx.currentTime = 0.1;
    engine._pumpScheduler();
    assert.equal(starts.length, 1);
    assert.equal(starts[0].buffer, print);
    assert.equal(starts[0].offset, 0);
    assert.equal(starts[0].duration, 3);
    const strip = engine.trackStrips.get('t');
    assert.equal([...engine.activeSources][0].nodes[1].gain.value, 3.75);
    assert.ok(engine.racks.get('t').fade.outputs.has(strip.autoGain));
    assert.equal(strip.autoGain.gain.value, 1);
    assert.equal(strip.mixGain.gain.value, 0.25);
    assert.equal(engine.trackMeta.get('t').pan, 0.4);
    assert.ok(strip.output.outputs.has(engine.trackStrips.get('bus').input));
    assert.equal(strip.sends[0].node.gain.value, 0.5);
    engine.setTrackRacks([{ ...track, mute: true }, ...tracks.slice(1)]);
    assert.equal(strip.mixGain.gain.value, 0);
    assert.equal(strip.sends[0].node.gain.value, 0);
    engine._rescheduleFrom(8);
    assert.equal(starts[1].offset, 1);
    assert.equal(starts[1].duration, 2);
  } finally { engine.stop(); }
});

test('rolling keyed gain follows compressor attack and release, silence, clearing and cycles', () => {
  const { engine, ctx } = graphHarness();
  const key = { id: 'key' };
  const target = { id: 'pad', sidechain_source_track_id: 'key' };
  const params = { threshold: -20, ratio: 2, attack: 0.02, release: 0.4 };
  const tracks = [key, { ...target, fx_chain: [{ type: 'compressor', params }] }];
  engine.setTrackRacks(tracks);
  const strip = engine._ensureTrackStrip(ctx, 'pad');
  assert.ok(strip.sidechainGain.outputs.has(strip.autoHp));
  const gain = strip.sidechainGain.gain;
  const changes = [];
  gain.setTargetAtTime = (value, at, tau) => { gain.value = value; changes.push({ value, at, tau }); };
  let level = 1;
  engine.getTrackMeter = id => { assert.equal(id, 'key'); return { l: 0, r: level }; };
  try {
    engine.start(() => [], 0);
    assert.ok(Math.abs(gain.value - 10 ** -0.5) < 1e-6);
    assert.equal(changes[0].tau, 0.02);
    level = 0;
    ctx.currentTime = 0.04;
    engine._pumpScheduler();
    assert.deepEqual(changes.at(-1), { value: 1, at: 0.04, tau: 0.4 });
    level = 1;
    engine.setTrackRacks([key, target]);
    assert.ok(Math.abs(gain.value - 10 ** (-6 / 20)) < 1e-6);
    engine.setTrackRacks([key, { id: 'pad' }]);
    assert.equal(gain.value, 1);
    engine.setTrackRacks([{ ...key, sidechain_source_track_id: 'pad' }, target]);
    assert.equal(gain.value, 1);
    assert.equal(engine.trackMeta.get('key').keySource, undefined);
    engine.setTrackRacks([target]);
    assert.equal(gain.value, 1);
  } finally { engine.stop(); }
});

test('live equal-power windows include separate contained takes, seeks and mock ramps', () => {
  const { engine, tracks } = audioHarness();
  const clips = [[0, 960], [120, 240], [600, 240]].map(([start_tick, length_ticks]) =>
    ({ track_id: 't', audio_ref_id: 'a', start_tick, length_ticks }));
  const curves = [], ramps = [];
  const createGain = engine.ctx.createGain;
  let native = true;
  engine.ctx.createGain = () => {
    const node = createGain();
    if (native) node.gain.setValueCurveAtTime = (curve, at, span) => curves.push({ curve, at, span });
    node.gain.linearRampToValueAtTime = v => ramps.push(v);
    return node;
  };
  engine._scheduleAudioWindow(clips, tracks, 0, 1, t => t);
  assert.equal(curves.length, 8);
  for (const at of [0.125, 0.25, 0.625, 0.75]) {
    const pair = curves.filter(c => c.at === at);
    assert.equal(pair.length, 2);
    assert.equal(pair[0].span, 0.125);
    for (const i of [0, 16, 32, 48, 64]) {
      assert.ok(Math.abs(pair[0].curve[i] ** 2 + pair[1].curve[i] ** 2 - 1) < 1e-6);
    }
    assert.ok(Math.abs(pair[0].curve[32] - Math.SQRT1_2) < 0.001);
  }
  curves.length = 0;
  engine._scheduleAudioWindow(clips, tracks, 0.6875, 0.72, t => t);
  assert.equal(curves.length, 2);
  assert.ok(Math.abs(curves[0].curve[0] - Math.SQRT1_2) < 0.001);
  native = false;
  engine._scheduleAudioWindow(clips, tracks, 0.125, 0.25, t => t);
  assert.ok(ramps.some(v => Math.abs(v - Math.SQRT1_2) < 0.001));
});

test('sampler and frozen references load without audio clips and sampler assignments persist', async () => {
  const calls = [];
  const { run, get } = appHarness((tool, args) => { calls.push({ tool, ...args }); return {}; });
  await run(`
    tracks = [
      { id: 't', kind: 'sampler', drum_pads: [{ note: 36, name: 'Custom', audio_ref_id: 'kick' }] },
      { id: 'f', frozen: true, frozen_audio_ref_id: 'print' },
      { id: 'm', kind: 'sampler', mute: true, drum_pads: [{ note: 36, audio_ref_id: 'silent' }] },
    ];
    clips = [{ id: 'c', track_id: 't' }, { id: 'p', track_id: 'f' }];
    notes = ['c', 'p'].map(clip_id => ({ clip_id, pitch: 36, start_tick: 0 }));
    audioRefs = ['kick', 'print', 'silent', 'new'].map(id => ({ id }));
    arrangement.draw = arrangement.setPlayhead = () => {};
    engine.loadAudioBuffer = async ref => engine.audioBuffers.set(ref.id, {});
    engine.ensureCtx = () => engine.ctx;
    engine.ctx = { currentTime: 0 };
    engine.start = () => { engine.playing = true; };
    engine.getFractionalStep = () => 0;
    engine.triggerSamplerPad = (...args) => { globalThis.lastHit = args; };
    dockOpen = true;
    dockTab = 'pads';
    renderPads();
    startTransport(0);
  `);
  assert.equal(run('[...engine.audioBuffers.keys()].sort().join()'), 'kick,print');
  assert.equal(run('scheduleForStep(0).length'), 1);
  assert.equal(run('scheduleForStep(0)[0].audioRefId'), 'kick');
  assert.equal(run('scheduleForStep(0)[0].samplerPad'), true);
  assert.equal(get('pad-sample').value, 'kick');
  await get('btn-record').click();
  run("hitPad(0); triggerLiveMidiPitch(36, 99)");
  assert.equal(run('armedTrackIds.has("t")'), true);
  assert.equal(run('lastHit.join()'), 't,36,kick,99');
  assert.equal(run('recordedNotesBuffer.length'), 2);
  await get('pad-sample').change({ target: { value: 'new' } });
  assert.equal(calls[0].tool, 'project_edit');
  const track = JSON.parse(calls[0].edits[0].record);
  assert.deepEqual(track.drum_pads, [{ note: 36, name: 'Custom', audio_ref_id: 'new' }]);
  await get('pad-sample').change({ target: { value: '' } });
  assert.deepEqual(JSON.parse(calls[1].edits[0].record).drum_pads, [{ note: 36, name: 'Custom' }]);
});

test('sampler MIDI uses assigned PCM or built-in percussion by pitch', () => {
  const { engine, starts } = graphHarness();
  engine.setTrackRacks([{ id: 'rack', kind: 'sampler', drum_pads: [{ note: 36, audio_ref_id: 'a' }] }]);
  const drums = [];
  engine._playDrum = (_, when, pitch) => drums.push(pitch);
  try {
    engine.start(step => step ? [] : [36, 38].map(pitch => ({ pitch, trackId: 'rack', velocity: 80 })));
    assert.equal(starts[0].buffer, engine.audioBuffers.get('a').buffer);
    assert.deepEqual(drums, [38]);
  } finally { engine.stop(); }
});

test('track and piano roll controls dispatch bounded reorder, bounce, velocity and rack creation', async () => {
  const calls = [];
  const { run, get } = appHarness((tool, args) => { calls.push({ tool, ...args }); return {}; });
  run("tracks.push({ id: 'b' }); clips = [{ id: 'c', track_id: 't' }]; syncTrackTools()");
  assert.equal(get('track-up').disabled, true);
  await get('track-down').click();
  run("tracks.reverse(); syncTrackTools()");
  assert.equal(get('track-down').disabled, true);
  await get('track-up').click();
  await get('track-bounce').click();
  await get('btn-vel-shape').click();
  await get('btn-add-sampler').click();
  assert.deepEqual(calls.map(c => c.action), ['reorder', 'reorder', 'bounce_in_place', 'velocity_curve', 'create_bus']);
  assert.deepEqual(calls.slice(0, 2).map(c => c.order), [1, 0]);
  assert.equal(calls[2].track_id, 't');
  assert.equal(calls[3].clip_id, 'c');
  assert.equal(calls[3].curve, 0.8);
  assert.equal(calls[4].kind, 'sampler');
});

test('live scheduler plays whole clips and native loops without 40ms slicing or idle convolvers', () => {
  const { engine, starts } = audioHarness();
  let convolvers = 0;
  let delays = 0;
  const origSource = engine.ctx.createBufferSource;
  const sources = [];
  engine.ctx.createBufferSource = () => {
    const src = origSource();
    sources.push(src);
    return src;
  };
  engine.ctx.createConvolver = () => {
    convolvers += 1;
    return { connect(d) { return d; }, disconnect() {} };
  };
  engine.ctx.createDelay = () => {
    delays += 1;
    return { connect(d) { return d; }, disconnect() {}, delayTime: { value: 0, setTargetAtTime() {} } };
  };
  engine.ctx.createBuffer = (ch, len) => ({
    numberOfChannels: ch, length: len,
    getChannelData: () => new Float32Array(len),
  });

  const tracks = Array.from({ length: 16 }, (_, i) => ({ id: `t${i}`, gain: 0.8 }));
  engine.audioBuffers.set('loop4', { buffer: { duration: 4.006 } });
  engine.audioBuffers.set('short2', { buffer: { duration: 2.0 } });
  engine.audioBuffers.set('long60', { buffer: { duration: 60.0 } });
  const clips = [
    { id: 'c-loop', track_id: 't0', audio_ref_id: 'loop4', start_tick: 0, length_ticks: 57600, loop_enabled: true, loop_length_ticks: 3840 },
    { id: 'c-gap', track_id: 't1', audio_ref_id: 'short2', start_tick: 0, length_ticks: 11520, loop_enabled: true, loop_length_ticks: 3840 },
    { id: 'c-long', track_id: 't2', audio_ref_id: 'long60', start_tick: 0, length_ticks: 57600, loop_enabled: false },
  ];
  engine.totalSteps = 480; // 60 s at 120 BPM
  engine.setTrackRacks(tracks);
  try {
    engine.start(() => [], 0, () => ({ tracks, clips }));
    for (let i = 1; i <= 150; i += 1) {
      engine.ctx.currentTime = i * 0.04; // 6.0 seconds across 150 x 40ms scheduler ticks
      engine._pumpScheduler();
    }
    // 16 tracks with zero reverb/delay automation -> ZERO idle ConvolverNodes or DelayNodes!
    assert.equal(convolvers, 0);
    assert.equal(delays, 0);
    // c-loop: 1 continuous native-loop source; c-long: 1 continuous source; c-gap (4s period over 6.25s horizon): 2 whole iterations!
    const loopSrc = sources.filter(s => s.buffer.duration === 4.006);
    const longSrc = sources.filter(s => s.buffer.duration === 60.0);
    const gapSrc = sources.filter(s => s.buffer.duration === 2.0);
    assert.equal(loopSrc.length, 1);
    assert.equal(loopSrc[0].loop, true);
    assert.equal(loopSrc[0].loopEnd, 4);
    assert.equal(longSrc.length, 1);
    assert.equal(gapSrc.length, 2);
    assert.equal(starts.length, 4);

    // Adding automation lazily attaches ONLY that track's reverb/delay nodes.
    engine.setAutomationLanes([
      { track_id: 't0', param: 'delay_wet', enabled: true, points: [{ tick: 0, value: 0.4 }] },
      { track_id: 't1', param: 'reverb_wet', enabled: true, points: [{ tick: 0, value: 0.3 }] },
    ]);
    assert.equal(delays, 2); // stereo L/R delay pair for t0 only
    assert.equal(convolvers, 1); // single convolver for t1 only
  } finally {
    engine.stop();
  }
});

test('v1.4.0 unambiguous time formatting, 3-hour overview zoom, and drag playhead scrubbing', () => {
  assert.equal(formatRulerTime(0), '0m 00s');
  assert.equal(formatRulerTime(600), '10m 00s');
  assert.equal(formatRulerTime(660), '11m 00s');
  assert.equal(formatRulerTime(3600), '1h 00m');
  assert.equal(formatRulerTime(5415), '1h 30m 15s');
  assert.equal(formatRulerTime(10800), '3h 00m');
  assert.equal(formatTimecode(600, true), '00:10:00.000');

  const events = {};
  const canvas = {
    style: {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 1000, height: 400 }),
    addEventListener(k, fn) { events[k] = fn; },
    setPointerCapture() {},
  };
  const scrollEl = {
    clientWidth: 1000, clientHeight: 400, scrollLeft: 0, scrollTop: 0, scrollWidth: 1000,
    addEventListener() {}, querySelector: () => null,
  };
  const scrubbed = [];
  const sought = [];
  const tl = new ArrangementTimeline(canvas, scrollEl, {
    onScrubTick: t => scrubbed.push(t),
    onSeekTick: t => sought.push(t),
  });
  tl.draw = () => {};
  tl.bpm = 128;
  tl.totalBars = 5760; // Full 3-hour timeline
  tl.fitWidth();
  assert.ok(tl.barWidth < 0.25, `Expected full 3h overview barWidth < 0.25, got ${tl.barWidth}`);
  assert.ok(tl.getVisibleDurationSec() >= 10000);
  tl.zoomToSpanSeconds(1800, 0); // 30-minute Act view
  assert.ok(tl.barWidth > 0.8 && tl.barWidth < 1.3);

  // Drag-scrub playhead across ruler
  tl.setZoom(10);
  events.pointerdown({ button: 0, clientX: 100, clientY: 12, shiftKey: false, altKey: false, pointerId: 1 });
  events.pointermove({ clientX: 350, clientY: 12, altKey: false });
  events.pointerup({ clientX: 350, clientY: 12 });
  assert.ok(scrubbed.length >= 2);
  assert.ok(scrubbed.at(-1) > scrubbed[0]);
  assert.equal(sought.length, 1);
  assert.equal(sought[0], scrubbed.at(-1));
});


test('piano roll renders dynamic scale lanes and a bounded viewport across 128 bars', t => {
  const { canvas, fills, labels, strokes } = canvasFixture(t);
  const body = { scrollLeft: 0, clientWidth: 600, clientHeight: 320, addEventListener(type, fn) { this[type] = fn; } };
  let inserted;
  canvas.addEventListener = (type, fn) => { canvas[type] = fn; };
  canvas.getBoundingClientRect = () => ({ left: 0, top: 0 });
  const roll = new ProPianoRoll({
    bodyScroll: body, gridCanvas: canvas, onToggleNote: (pitch, step) => { inserted = [pitch, step]; },
  });
  const length = 128 * 16 * STEP_TICKS;
  const lastStep = 127 * 16;
  roll.setData({
    tracks: [{ id: 't' }], selectedTrackId: 't',
    clips: [{ id: 'c', track_id: 't', length_ticks: length }],
    notes: [
      { id: 'first', clip_id: 'c', pitch: 60, start_tick: 0, length_ticks: 240 },
      { id: 'last', clip_id: 'c', pitch: 66, start_tick: lastStep * STEP_TICKS, length_ticks: 240 },
    ],
  });
  assert.equal(roll.totalSteps, 2048);
  assert.equal(canvas.width, body.clientWidth - roll.keysW);
  assert.ok(labels.includes('C4'));
  assert.ok(!labels.includes('F#4'));
  const lane = pitch => fills.find(f => f.y === (roll.maxPitch - pitch) * roll.rowH && f.h === roll.rowH)?.color;
  const oldFSharp = lane(66);
  fills.length = 0;
  roll.setScale('F', 'phrygian');
  assert.deepEqual([...roll.scalePitchClasses].sort((a, b) => a - b), [0, 1, 3, 5, 6, 8, 10]);
  assert.notEqual(lane(66), oldFSharp);
  assert.equal(lane(65), '#18263a');
  labels.length = strokes.length = 0;
  body.scrollLeft = lastStep * roll.stepW - 20;
  body.scroll();
  assert.ok(labels.includes('F#4'));
  assert.ok(!labels.includes('C4'));
  assert.ok(strokes.length < 100, 'render only visible grid ticks and notes');
  assert.equal(roll._hitTestActiveNote(lastStep * roll.stepW + 4, (roll.maxPitch - 66) * roll.rowH + 4).item.note.id, 'last');
  // Check a click beyond bar 16 still inserts at clip-local time.
  const clickStep = lastStep + 4;
  canvas.pointerdown({
    button: 0, clientX: clickStep * roll.stepW - body.scrollLeft + 2,
    clientY: (roll.maxPitch - 60) * roll.rowH + 2,
  });
  assert.deepEqual(inserted, [60, clickStep]);

  roll.setData({
    tracks: [{ id: 't' }], selectedTrackId: 't', clips: [{ id: 'c', track_id: 't' }],
    notes: [{ id: 'n', clip_id: 'c', pitch: 60, start_tick: length - 120, length_ticks: 120 }],
  });
  assert.equal(roll.totalSteps, 2048);
});

test('sampler roll labels absolute GM notes and assigned sample names', t => {
  const { canvas, labels } = canvasFixture(t);
  const roll = new ProPianoRoll({ keysCanvas: canvas });
  roll.setData({
    tracks: [{ id: 'rack', kind: 'sampler', drum_pads: [{ note: 36, audio_ref_id: 'a' }] }],
    selectedTrackId: 'rack', clips: [], notes: [], audioRefs: [{ id: 'a', name: 'Deep kick.wav' }],
  });
  assert.ok(labels.includes('Deep kick.wav'));
  for (const name of ['Rim', 'Snare', 'Clap', 'Closed Hat', 'Open Hat', 'Crash', 'Ride']) assert.ok(labels.includes(name));
  assert.ok(roll.minPitch <= 36 && roll.maxPitch >= 51);
});

test('scale dropdowns update the roll and common mode controls', () => {
  const { run, get } = appHarness(() => {});
  get('arr-root').value = 'Eb';
  get('arr-scale').value = 'lydian';
  get('arr-scale').change();
  assert.equal(run('pianoRoll.scale.join()'), 'Eb,lydian');
  assert.equal(get('prod-root').value, 'Eb');
  assert.equal(get('prod-scale').value, 'lydian');
  get('roll-scale').value = 'harmonic_minor';
  get('roll-scale').change();
  assert.equal(run('pianoRoll.scale.join()'), 'Eb,harmonic_minor');
  assert.equal(get('arr-scale').value, 'lydian');
  const html = source('index.html');
  for (const id of ['roll-scale', 'prod-scale', 'arr-scale']) {
    const select = html.match(new RegExp('<select[^>]*id="' + id + '"[^>]*>([\\s\\S]*?)</select>'))[1];
    const modes = ['major', 'minor', 'dorian', 'phrygian', 'lydian', 'mixolydian'];
    if (id === 'roll-scale') modes.push('harmonic_minor', 'pentatonic_minor', 'pentatonic_major');
    for (const mode of modes) assert.ok(select.includes('value="' + mode + '"'));
  }
  const roots = html.match(/<select[^>]*id="arr-root"[^>]*>([\s\S]*?)<\/select>/)[1];
  assert.deepEqual([...roots.matchAll(/value="([^"]+)"/g)].map(match => match[1]),
    ['C', 'C#', 'D', 'Eb', 'E', 'F', 'F#', 'G', 'Ab', 'A', 'Bb', 'B']);
});

test('dub delay splits and merges left and right independently at 20 BPM', () => {
  const { engine, ctx } = graphHarness();
  engine.setTrackRacks([{ id: 't' }]);
  engine.trackOutput(ctx, 't');
  engine.setBpm(20);
  const strip = engine.trackStrips.get('t');
  engine._ensureStripDelay(strip);
  const { delaySend, delaySplitter, delayMerger, delayNodeL, delayNodeR,
    delayDampL, delayDampR, delayFbL, delayFbR } = strip;
  assert.equal(delayNodeL.max, 3);
  assert.equal(delayNodeR.max, 3);
  assert.equal(delayNodeL.delayTime.value, 2.25);
  assert.equal(delayNodeR.delayTime.value, 1.5);
  assert.deepEqual([...delaySend.outputs], [delaySplitter]);
  assert.deepEqual(delaySplitter.links.map(({ dest, channel }) => [dest, channel]), [[delayNodeL, 0], [delayNodeR, 1]]);
  assert.deepEqual([...delayNodeL.outputs], [delayDampL]);
  assert.deepEqual([...delayNodeR.outputs], [delayDampR]);
  assert.deepEqual([...delayDampL.outputs], [delayMerger, delayFbL]);
  assert.deepEqual([...delayDampR.outputs], [delayMerger, delayFbR]);
  assert.equal(delayDampL.links.find(link => link.dest === delayMerger).input, 0);
  assert.equal(delayDampR.links.find(link => link.dest === delayMerger).input, 1);
  assert.deepEqual([...delayFbL.outputs], [delayNodeR]);
  assert.deepEqual([...delayFbR.outputs], [delayNodeL]);
  assert.deepEqual([...delayMerger.outputs], [strip.autoGain]);
  engine.setBpm(120);
  assert.equal(delayNodeL.delayTime.value, 0.375);
  engine.setBpm(20);
  assert.equal(delayNodeL.delayTime.value, 2.25);
});

test('live peak meter maps -60 to 0 dBFS and reports uninflated raw levels', () => {
  const engine = new DawAudioEngine();
  engine.analyserL = { getFloatTimeDomainData: buf => buf.fill(0.03125) };
  engine.analyserR = { getFloatTimeDomainData: buf => { buf.fill(0); buf[0] = -0.5; } };
  const meter = engine.getMasterMeter();
  const db = 20 * Math.log10(0.5);
  assert.equal(meter.peakLinear, 0.5);
  assert.equal(meter.peakDbfs, db);
  assert.equal(meter.r, (db + 60) / 60);
  assert.equal(meter.l, (20 * Math.log10(0.03125) + 60) / 60);
  assert.ok(meter.rmsLinear < meter.peakLinear);
  engine.analyserL = engine.analyserR = { getFloatTimeDomainData: buf => buf.fill(0) };
  assert.deepEqual(engine.getMasterMeter(), { l: 0, r: 0, peakLinear: 0, peakDbfs: -Infinity, rmsLinear: 0 });
});

test('read-only actions preserve undo and redo, with a 100-edit history', async () => {
  const { run } = appHarness(() => ({}));
  run('for (let i = 0; i < 105; i++) pushUndoSnapshot({ i }); redoStack.push(cloneSnapshot())');
  for (const [tool, args] of [
    ['producer_session', { action: 'plan' }], ['producer_session', { action: 'audition' }],
    ['media_analyze', { save: false }], ['audio_meter', {}],
  ]) {
    await run(`api('${tool}', { project_id: 'p', ...${JSON.stringify(args)} })`);
  }
  assert.equal(run('undoStack.length'), 100);
  assert.equal(run('undoStack[0].i'), 5);
  assert.equal(run('redoStack.length'), 1);
});

test('browser WAV import retains signed 24-bit stereo samples', () => {
  const { run } = appHarness(() => {});
  const bytes = run(`encodeStereoWavPcm24({
    sampleRate: 48000, length: 3, numberOfChannels: 2,
    getChannelData(ch) { return ch ? Float32Array.of(1, -1, 0.00000011920928955078125) : Float32Array.of(-1, 0.5, -0.00000011920928955078125); }
  })`);
  const view = new DataView(Uint8Array.from(bytes).buffer);
  assert.equal(view.getUint16(32, true), 6);
  assert.equal(view.getUint16(34, true), 24);
  assert.equal(view.getUint32(28, true), 48000 * 6);
  assert.equal(view.getUint32(40, true), 18);
  assert.deepEqual(Array.from(bytes.slice(44)), [
    0, 0, 128, 255, 255, 127, 0, 0, 64, 0, 0, 128, 255, 255, 255, 1, 0, 0,
  ]);
});


test('project load initializes roll highlighting from producer musical brief', async () => {
  const { run, get } = appHarness((tool, args) => {
    assert.equal(tool, 'project_read');
    const records = args.section === 'meta' ? [{ musical_brief: { root: 'F#', scale: 'dorian' } }]
      : args.section === 'tracks' ? [{ id: 't' }] : [];
    return {
      revision: 2, bpm: 120, name: 'New Session',
      total: records.length, records: records.map(record => JSON.stringify(record)),
    };
  });
  await run("readProjectSnapshot('p', lastLoad)");
  assert.equal(get('roll-root').value, 'F#');
  assert.equal(get('roll-scale').value, 'dorian');
  assert.equal(run('pianoRoll.scale.join()'), 'F#,dorian');
});

test('eight mixer sends can be edited independently and added up to the limit', async () => {
  const calls = [];
  const { run } = appHarness((tool, args) => { calls.push(args); });
  const box = run(`
    tracks.push(...Array.from({ length: 8 }, (_, i) => ({ id: 'bus' + i, kind: 'aux', name: 'Aux ' + i })));
    tracks[0].sends = Array.from({ length: 7 }, (_, i) => ({ bus_id: 'bus' + i, level: 0.2 + i * 0.1, pre_fader: i % 2 === 0 }));
    buildRoutingControls(tracks[0]);
  `);
  assert.equal(box.children.filter(row => row.className === 'mix-send').length, 7);
  const add = box.lastChild;
  assert.equal(add.textContent, '+ Add Send');
  assert.equal(add.disabled, false);
  add.click();
  assert.equal(add.disabled, true);
  const rows = box.children.filter(row => row.className === 'mix-send');
  assert.equal(rows.length, 8);
  const [target, tap, level] = rows[7].children;
  target.value = 'bus7';
  await target.change();
  tap.value = 'pre';
  await tap.change();
  level.value = '45';
  await level.change();
  assert.equal(calls[0].sends.length, 8);
  assert.deepEqual(JSON.parse(JSON.stringify(calls[0].sends[7])), { bus_id: 'bus7', level: 0.45, pre_fader: true });
  rows[1].children[2].value = '90';
  await rows[1].children[2].change();
  assert.equal(calls[1].sends[1].level, 0.9);
  assert.deepEqual(JSON.parse(JSON.stringify(calls[1].sends[7])), JSON.parse(JSON.stringify(calls[0].sends[7])));
});

test('percussion noise repeats at the same musical trigger time', () => {
  const { engine } = audioHarness();
  const ctx = engine.ctx;
  const ramps = { setValueAtTime() {}, exponentialRampToValueAtTime() {} };
  const node = extra => ({ connect(dest) { return dest; }, disconnect() {}, ...extra });
  ctx.createGain = () => node({ gain: { ...ramps } });
  ctx.createOscillator = () => node({ frequency: { ...ramps }, start() {}, stop() {} });
  const buffers = [];
  ctx.createBuffer = (_, len) => {
    const samples = new Float32Array(len);
    buffers.push(samples);
    return { getChannelData: () => samples };
  };
  for (const pitch of [38, 42]) {
    engine._playDrum(ctx, 1, pitch, 0.2, ctx.destination, true, 0.5);
    engine._playDrum(ctx, 8, pitch, 0.2, ctx.destination, true, 0.5);
    assert.deepEqual(buffers.at(-2), buffers.at(-1));
    engine._playDrum(ctx, 8, pitch, 0.2, ctx.destination, true, 0.75);
    assert.notDeepEqual(buffers.at(-2), buffers.at(-1));
  }
});
