import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import test from 'node:test';
import { ProgramMeter, computeKWeightedLufs, computeCorrelation, encodeWav24 } from '../ui/worklet_dsp.js';
import { ArrangementTimeline } from '../ui/arrangement.js';
import { ProPianoRoll } from '../ui/piano_roll.js';
import { DawAudioEngine } from '../ui/audio_engine.js';
import { EFFECTS, buildRack, defaultParamsFor } from '../ui/fx_rack.js';
import { createPacksManager, filterPacks } from '../ui/labs.js';

const ui = new URL('../ui/', import.meta.url);
const source = name => readFileSync(new URL(name, ui), 'utf8');

test('Wave 2 modules and controls use strict same-origin CSP', () => {
  const html = source('index.html');
  assert.match(html, /default-src 'none'; script-src 'self'; style-src 'self'/);
  assert.doesNotMatch(html, /<style\b|\s(?:style|on\w+)\s*=|<script\b(?![^>]*\bsrc=)/i);
  for (const id of ['scope-mode', 'broadcast-lufs', 'control-mono', 'control-side', 'control-dim',
    'reference-file', 'master-rack', 'roll-expression', 'roll-fold-scale', 'roll-lock-scale',
    'packs-all', 'packs-installed', 'packs-commercial', 'packs-research', 'shortcut-sheet']) {
    assert.match(html, new RegExp('id="' + id + '"'));
  }
  assert.match(source('audio_engine.js'), /audioWorklet\.addModule\(new URL\('\.\/worklet_dsp\.js', import\.meta\.url\)\)/);
  assert.match(source('worklet_dsp.js'), /registerProcessor\('rocko-meter-processor'/);
  assert.match(source('worklet_dsp.js'), /registerProcessor\('rocko-capture-processor'/);
  for (const file of readdirSync(ui).filter(name => name.endsWith('.js'))) {
    assert.doesNotMatch(source(file), /window\.(?:prompt|alert|confirm)\s*\(/);
    const check = spawnSync(process.execPath, ['--check', fileURLToPath(new URL(file, ui))], { stdio: 'inherit' });
    assert.ifError(check.error);
    assert.equal(check.status, 0, file);
  }
});

test('BS.1770-4 stereo reference tone, gating and four-times true peak', () => {
  const sr = 48000;
  const tone = Float32Array.from({ length: sr * 3 }, (_, i) => 0.1 * Math.sin(i * 2 * Math.PI * 1000 / sr));
  // At 1 kHz, identical -20 dBFS peak channels produce approximately -20 LUFS.
  const lufs = computeKWeightedLufs(tone, tone, sr);
  assert.ok(Math.abs(lufs + 20) < 0.15, String(lufs));
  const meter = new ProgramMeter(sr);
  for (let offset = 0; offset < tone.length; offset += 128) {
    meter.add(tone.subarray(offset, offset + 128), tone.subarray(offset, offset + 128));
  }
  assert.ok(Math.abs(meter.frame().momentary - lufs) < 0.05);
  assert.ok(Math.abs(meter.frame().shortTerm - lufs) < 0.05);
  assert.ok(Math.abs(meter.frame().truePeak + 20) < 0.1);
  assert.equal(meter.frame().correlation, 1);
  assert.equal(computeCorrelation(tone, Float32Array.from(tone, value => -value)), -1);
  assert.equal(computeCorrelation(new Float32Array(8)), 0);
  const silence = new Float32Array(sr * 4);
  meter.add(silence, silence);
  assert.ok(Math.abs(meter.frame().integrated - lufs) < 1);
  assert.ok(meter.frame().momentary < -70);
  const intersample = new ProgramMeter(sr);
  const high = Float32Array.from({ length: sr }, (_, i) => Math.sin(i * Math.PI / 2 + Math.PI / 4));
  intersample.add(high, high);
  assert.ok(intersample.frame().truePeak > -0.8);
});

test('24-bit capture WAV preserves signed stereo and mono PCM with RIFF padding', () => {
  const wav = encodeWav24([Float32Array.of(-1, 0.5), Float32Array.of(1, -0.5)], 48000);
  const view = new DataView(wav.buffer);
  assert.equal(new TextDecoder().decode(wav.subarray(0, 4)), 'RIFF');
  assert.equal(view.getUint16(22, true), 2);
  assert.equal(view.getUint16(34, true), 24);
  assert.equal(view.getUint32(24, true), 48000);
  assert.deepEqual([...wav.subarray(44)], [0, 0, 128, 255, 255, 127, 0, 0, 64, 0, 0, 192]);
  const mono = encodeWav24([Float32Array.of(0.25)], 44100);
  assert.equal(mono.length, 48);
  assert.equal(new DataView(mono.buffer).getUint32(40, true), 3);
});

function surface() {
  return {
    events: {}, dataset: {}, clientWidth: 640, clientHeight: 360, scrollLeft: 0, scrollTop: 0,
    addEventListener(type, callback) { this.events[type] = callback; },
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 640, height: 80 }),
    setPointerCapture() {}, releasePointerCapture() {},
    fire(type, x, y, extra = {}) {
      this.events[type]?.({ clientX: x, clientY: y, button: 0, pointerId: 1, preventDefault() {}, ...extra });
    },
  };
}

test('timeline multi-selection, take comping, separate automation and follow mode', () => {
  const canvas = surface();
  const scroll = surface();
  const edits = [], comps = [];
  const timeline = new ArrangementTimeline(canvas, scroll, {
    onGroupEdit: (...args) => edits.push(args),
    onCompTakeRange: (...args) => comps.push(args),
  });
  const clips = [
    { id: 'a', track_id: 't', audio_ref_id: 'r', start_tick: 0, length_ticks: 1920, take_group_id: 'takes' },
    { id: 'b', track_id: 't', audio_ref_id: 'r2', start_tick: 1920, length_ticks: 1920, take_group_id: 'takes' },
  ];
  timeline.setState({ tracks: [{ id: 't' }, { id: 'u' }], clips, totalBars: 32,
    automation: [{ track_id: 't', param: 'gain_db', points: [{ tick: 0, value: -3 }] }] });
  timeline.setZoom(192);
  canvas.fire('pointerdown', 50, 140, { shiftKey: true });
  canvas.fire('pointerdown', 240, 140, { shiftKey: true });
  assert.deepEqual([...timeline.selectedClipIds], ['a', 'b']);
  assert.equal(timeline.selectedClipId, 'b');
  timeline.nudge(1);
  assert.equal(edits[0][0], 'move');
  assert.equal(edits[0][1].length, 2);
  timeline.editSelectedClips('mute', true);
  assert.equal(edits[1][2], true);
  timeline.selectedClipId = null;
  canvas.fire('pointerdown', 400, 140, { shiftKey: true });
  canvas.fire('pointermove', 20, 140, { shiftKey: true });
  canvas.fire('pointerup', 20, 140, { shiftKey: true });
  assert.deepEqual([...timeline.selectedClipIds], ['a', 'b']);
  timeline.toggleTakeLanes('t');
  timeline.toggleAutomationLanes('t');
  assert.deepEqual(timeline._trackRows[0].sub.map(row => row.kind), ['take', 'take', 'automation']);
  const takeLane = timeline._trackRows[0].sub[0];
  canvas.fire('pointerdown', 0, takeLane.top + 10);
  canvas.fire('pointerup', 190, takeLane.top + 10);
  assert.deepEqual(comps[0].slice(1), [0, 1920, { crossfade: 'equal_power' }]);
  timeline.setLaneHeight(140);
  assert.equal(timeline._trackRows[1].top, 90 + 140 + 84 + 54);
  timeline.setFollowPlayhead(true);
  timeline.setPlayhead(320);
  assert.ok(scroll.scrollLeft > 0);
});

test('timeline fade midpoint, warp marker and Alt edge stretch dispatch patches', () => {
  const canvas = surface(), scroll = surface();
  const edits = [], stretches = [];
  const timeline = new ArrangementTimeline(canvas, scroll, {
    onMutateClip: (_, patch) => edits.push(patch), onStretchClip: (_, patch) => stretches.push(patch),
  });
  const clip = { id: 'c', track_id: 't', audio_ref_id: 'r', start_tick: 0, length_ticks: 1920,
    fade_in_ticks: 480, fade_in_curve: 0, warp: { markers: [{ tick: 960 }] } };
  timeline.setState({ tracks: [{ id: 't' }], clips: [clip], totalBars: 8 });
  timeline.setZoom(384);
  canvas.fire('pointerdown', 48, 142);
  canvas.fire('pointerup', 48, 132);
  assert.ok(edits[0].fade_in_curve > 0);
  timeline.setWarpView(true);
  canvas.fire('pointerdown', 192, 125);
  canvas.fire('pointerup', 288, 125);
  assert.equal(edits[1].warp.markers[0].tick, 1440);
  timeline.setWarpView(false);
  timeline.setTool('trim');
  canvas.fire('pointerdown', 383, 155, { altKey: true });
  canvas.fire('pointerup', 480, 155, { altKey: true });
  assert.equal(stretches[0].length_ticks, 2400);
});

test('roll expression events, pitch bend, probability, fold and scale-lock', () => {
  const changes = [], probabilities = [];
  const roll = new ProPianoRoll({ onChangeExpression: (_, patch) => changes.push(patch),
    onChangeProbability: (note, value) => probabilities.push([note.id, value]) });
  // Directly feed a clip without browser canvas APIs.
  roll.tracks = [{ id: 't' }];
  roll.clips = [{ id: 'c', track_id: 't', length_ticks: 1920, cc_events: [{ tick: 0, cc: 11, value: 110 }] }];
  roll.notes = [{ id: 'n', clip_id: 'c', pitch: 60, start_tick: 0, length_ticks: 120 }];
  roll.selectedTrackId = 't';
  roll.activeClipId = 'c';
  roll.setScale('C', 'major');
  roll.setScaleLock(true);
  assert.equal(roll.snapPitch(61), 60);
  roll.setFoldToScale(true);
  assert.ok(roll.pitches.every(p => roll.scalePitchClasses.has(p % 12)));
  for (const [mode, expected] of [['cc1', 1], ['cc11', 11], ['cc64', 64]]) {
    roll.setExpressionMode(mode);
    roll._commitExpression([{ tick: 0, norm: 0.5 }, { tick: 120, norm: 1 }]);
    assert.ok(changes.at(-1).cc_events.some(event => event.cc === expected && event.tick === 120 && event.value === 127));
  }
  roll.setExpressionMode('pitch_bend');
  roll._commitExpression([{ tick: 0, norm: 0 }, { tick: 120, norm: 1 }]);
  assert.deepEqual(changes.at(-1).pitch_bend, [{ tick: 0, value: -8192 }, { tick: 120, value: 8191 }]);
  roll.setExpressionMode('probability');
  roll._commitExpression([{ tick: 0, norm: 0.75 }]);
  assert.deepEqual(probabilities, [['n', 0.75]]);
});

test('control-room matrix, dim and loudness-matched A/B are independent monitor stages', () => {
  const gain = () => ({ gain: { value: 0, setTargetAtTime(value) { this.value = value; } } });
  const engine = new DawAudioEngine();
  engine.ctx = { currentTime: 0 };
  engine._monitorMatrix = Array.from({ length: 4 }, gain);
  engine._monitorLevel = gain();
  engine._sessionMonitor = gain();
  engine._referenceMonitor = gain();
  engine._reference = { gain: 0.5 };
  engine.setControlRoom({ mono: true });
  assert.deepEqual(engine._monitorMatrix.map(node => node.gain.value), [0.5, 0.5, 0.5, 0.5]);
  engine.setControlRoom({ side: true, dim: true });
  assert.deepEqual(engine._monitorMatrix.map(node => node.gain.value), [0.5, 0.5, -0.5, -0.5]);
  assert.equal(engine.controlRoom.mono, false);
  assert.equal(engine._monitorLevel.gain.value, 0.1);
  engine.setControlRoom({ source: 'B' });
  assert.equal(engine._sessionMonitor.gain.value, 0);
  assert.equal(engine._referenceMonitor.gain.value, 0.5);
  engine.setControlRoom({ source: 'A' });
  assert.equal(engine._sessionMonitor.gain.value, 1);
  assert.equal(engine._referenceMonitor.gain.value, 0);
});

test('pack filters and license-gated individual install/remove dispatch', async t => {
  const previous = globalThis.document;
  t.after(() => { globalThis.document = previous; });
  const element = () => ({
    children: [], events: {}, hidden: false,
    append(...children) { this.children.push(...children); },
    replaceChildren() { this.children = []; },
    addEventListener(type, handler) { this.events[type] = handler; },
  });
  globalThis.document = { createElement: element };
  const packs = [
    { pack_id: 'safe', name: 'Safe', category: 'studio_fx', commercial_safe: true, installed: true, license: 'MIT' },
    { pack_id: 'research', name: 'Research', category: 'ai_critic', commercial_safe: false, installed: false, license: 'NC' },
  ];
  assert.equal(filterPacks(packs).length, 2);
  assert.deepEqual(filterPacks(packs, 'installed'), [packs[0]]);
  assert.deepEqual(filterPacks(packs, 'commercial'), [packs[0]]);
  assert.deepEqual(filterPacks(packs, 'research'), [packs[1]]);
  const container = element(), status = element(), calls = [];
  const manager = createPacksManager({ container, status, api: async (tool, args) => {
    calls.push([tool, args]);
    return { packs };
  } });
  await manager.refresh();
  manager.setFilter('research');
  const card = container.children[0].children[1];
  const action = card.children.at(-2), consent = card.children.at(-1);
  action.events.click();
  assert.equal(consent.hidden, false);
  assert.equal(calls.length, 1);
  await consent.children[1].events.click();
  assert.deepEqual(calls[1], ['instrument_action', { action: 'install_pack', pack_id: 'research', accept_license: true }]);
  manager.setFilter('installed');
  await container.children[0].children[1].children.at(-2).events.click();
  assert.ok(calls.some(([tool, args]) => tool === 'instrument_action' && args.action === 'remove_pack' && args.pack_id === 'safe'));
});

test('all fourteen Wave 2 insert types have editor definitions', () => {
  for (const type of ['eq_pro', 'comp_pro', 'multiband_comp', 'limiter_tp', 'reverb_pro',
    'delay_pro', 'saturator_os', 'transient_shaper', 'ms_imager', 'mod_fx', 'deesser',
    'amp_cab', 'bitcrusher_pro', 'vst3_plugin']) assert.ok(Object.hasOwn(EFFECTS, type), type);
});

test('external worklet registers real processors and flushes clean captured PCM', async t => {
  const processors = new Map();
  const previous = [globalThis.AudioWorkletProcessor, globalThis.registerProcessor, globalThis.sampleRate];
  t.after(() => {
    [globalThis.AudioWorkletProcessor, globalThis.registerProcessor, globalThis.sampleRate] = previous;
  });
  globalThis.AudioWorkletProcessor = class {
    constructor() {
      this.messages = [];
      this.port = { postMessage: message => this.messages.push(message) };
    }
  };
  globalThis.registerProcessor = (name, processor) => processors.set(name, processor);
  globalThis.sampleRate = 48000;
  await import('../ui/worklet_dsp.js?mock-worklet');
  const Capture = processors.get('rocko-capture-processor');
  const capture = new Capture();
  const left = Float32Array.of(0.25, -0.5);
  const right = Float32Array.of(-0.25, 0.5);
  capture.process([[left, right]]);
  left[0] = 0;
  capture.port.onmessage({ data: 'stop' });
  assert.deepEqual([...capture.messages[0].chunks[0][0]], [0.25, -0.5]);
  assert.deepEqual(capture.messages[1], { done: true });
  const Meter = processors.get('rocko-meter-processor');
  const meter = new Meter();
  for (let i = 0; i < 19; i++) meter.process([[new Float32Array(128).fill(0.25)]]);
  assert.equal(meter.messages.length, 1);
  assert.equal(meter.messages[0].correlation, 1);
});

test('local reference decoding measures its gain against the session loudness', async () => {
  const sr = 48000;
  const pcm = Float32Array.from({ length: sr }, (_, i) => 0.05 * Math.sin(i * 2 * Math.PI * 1000 / sr));
  const reference = { sampleRate: sr, numberOfChannels: 1, getChannelData: () => pcm };
  const source = { connect() {}, start() { this.started = true; }, stop() {}, disconnect() {} };
  const gain = () => ({ gain: { value: 0, setTargetAtTime(value) { this.value = value; } } });
  const engine = new DawAudioEngine();
  engine.ctx = { currentTime: 0, decodeAudioData: async () => reference, createBufferSource: () => source };
  engine.ensureCtx = () => engine.ctx;
  engine._sessionMonitor = gain();
  engine._referenceMonitor = gain();
  engine.getBroadcastMeter = () => ({ integrated: -20 });
  engine.getMasterMeter = () => ({ rmsLinear: 0.07 });
  const loaded = await engine.loadReference({ arrayBuffer: async () => new ArrayBuffer(1) });
  assert.ok(Math.abs(loaded.gain - 2) < 0.05);
  assert.equal(source.started, true);
  engine.setControlRoom({ source: 'B' });
  assert.ok(Math.abs(engine._referenceMonitor.gain.value - 2) < 0.05);
  assert.equal(engine._sessionMonitor.gain.value, 0);
});

test('all pro inserts construct and dispose a live WebAudio graph with backend-shaped defaults', () => {
  const created = [];
  const param = () => ({
    _value: 0,
    get value() { return this._value; },
    set value(value) { assert.ok(Number.isFinite(value), String(value)); this._value = value; },
  });
  const node = () => {
    const item = { gain: param(), frequency: param(), Q: param(), threshold: param(), ratio: param(),
      attack: param(), release: param(), knee: param(), delayTime: param(), pan: param(),
      connect(target) { return target; }, disconnect() {}, start() {}, stop() {} };
    created.push(item);
    return item;
  };
  const ctx = { sampleRate: 8000, destination: node(), createGain: node, createBiquadFilter: node,
    createDynamicsCompressor: node, createDelay: node, createConvolver: node, createOscillator: node,
    createWaveShaper: node, createChannelSplitter: node, createChannelMerger: node, createStereoPanner: node,
    createBuffer: (_, length) => ({ getChannelData: () => new Float32Array(length) }) };
  for (const type of ['eq_pro', 'comp_pro', 'multiband_comp', 'limiter_tp', 'reverb_pro', 'delay_pro',
    'saturator_os', 'transient_shaper', 'ms_imager', 'mod_fx', 'deesser', 'amp_cab', 'bitcrusher_pro', 'vst3_plugin']) {
    const params = defaultParamsFor(type);
    if (type === 'eq_pro') params.bands.push({ type: 'peak', freq: 500, gain: 3, q: 1, mode: 'stereo' });
    if (type === 'vst3_plugin') params.plugin_path = 'Dragonfly Reverb.vst3';
    const previous = created.length;
    const rack = buildRack(ctx, [{ type, params }]);
    assert.ok(created.length > previous + 1, type);
    rack.dispose();
  }
});
