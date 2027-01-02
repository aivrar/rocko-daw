import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import { runInNewContext } from 'node:vm';
import {
  DawAudioEngine, TimeMap, ticksPerBar, stepsPerBar, sidechainDuck, noteTriggersDeterministic,
} from '../ui/audio_engine.js';
import * as arrangement from '../ui/arrangement.js';
import * as roll from '../ui/piano_roll.js';
import * as rack from '../ui/fx_rack.js';
import * as scope from '../ui/scope.js';
import * as showcase from '../ui/showcase.js';
import { wireLabs } from '../ui/labs.js';

const ui = new URL('../ui/', import.meta.url);
const source = name => readFileSync(new URL(name, ui), 'utf8');
const html = source('index.html');
const near = (actual, expected) => assert.ok(Math.abs(actual - expected) < 1e-8, actual + ' vs ' + expected);
const tempo = [{ tick: 480, bpm: 60 }, { tick: 1440, bpm: 240 }];

test('external-only studio CSP and syntax checks cover every browser module', () => {
  assert.match(html, /http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'self'; style-src 'self';/);
  assert.doesNotMatch(html, /\s(?:style|on[a-z]+)\s*=|<style\b|<script\b(?![^>]*\bsrc=)|unsafe-inline/i);
  for (const file of readdirSync(ui).filter(name => name.endsWith('.js'))) {
    assert.doesNotMatch(source(file), /\bwindow\.(?:alert|prompt|confirm)\s*\(|setAttribute\(\s*['"](?:style|on[a-z]+)['"]|<\w+[^<>]*\s(?:style|on[a-z]+)\s*=/i, file);
    const check = spawnSync(process.execPath, ['--check', fileURLToPath(new URL(file, ui))], { encoding: 'utf8' });
    assert.equal(check.status, 0, file + ' ' + check.stderr);
  }
});

test('keyed comp_pro occupies the right slot and sends pro parameters to the duck worklet', t => {
  const previous = globalThis.AudioWorkletNode;
  t.after(() => {
    if (previous === undefined) delete globalThis.AudioWorkletNode;
    else globalThis.AudioWorkletNode = previous;
  });
  const engine = new DawAudioEngine();
  const params = { threshold: -19, ratio: 6, attack: 0.008, release: 1.5 };
  const bypass = { type: 'compressor', enabled: false };
  const pro = { type: 'comp_pro', params: { ...params, mode: 'fet', knee: 7 } };
  const low = { type: 'lowpass' }, high = { type: 'highpass' };
  engine.setTrackRacks([{ id: 'key' }, {
    id: 'bass', sidechain_source_track_id: 'key', fx_chain: [low, bypass, pro, high],
  }]);
  assert.deepEqual(engine.chains.get('bass').chain, [low, bypass, null, null]);
  assert.deepEqual(engine.chains.get('bass').post, [null, null, null, high]);
  assert.equal(sidechainDuck([bypass, { ...pro, enabled: false }]), null);
  assert.deepEqual(sidechainDuck([{ type: 'comp_pro' }]), { threshold: -24, ratio: 4, attack: 0.005, release: 0.15 });
  const messages = [];
  globalThis.AudioWorkletNode = class {
    constructor(ctx, name, opts) {
      assert.equal(name, 'rocko-duck');
      messages.push(opts.processorOptions);
      this.port = { postMessage: data => messages.push(data) };
    }
    connect(dest) { this.dest = dest; }
  };
  const strip = { sidechainGain: { gain: {} } };
  const key = { connect(node) { this.output = node; } };
  engine.trackStrips.set('bass', strip);
  engine.trackStrips.set('key', { autoGain: key });
  engine._duckerReady = true;
  engine._syncDuckers();
  assert.equal(key.output.dest, strip.sidechainGain.gain);
  const classic = { ...params, release: 0.2 };
  engine.trackMeta.get('bass').duck = sidechainDuck([{ type: 'compressor', params: classic }, pro]);
  engine._syncDuckers();
  assert.deepEqual(messages, [params, classic]);
});

test('FNV-1a matches unsigned 32-bit boundaries for n1:60:0 and n2:64:480', () => {
  for (const [id, pitch, start_tick, hash] of [['n1', 60, 0, 4029662194], ['n2', 64, 480, 1394305989]]) {
    const note = { id, pitch, start_tick };
    for (const [probability, expected] of [[0, false], [1, true], [undefined, true],
      [hash / 2 ** 32, false], [(hash + 1) / 2 ** 32, true], [0.5, id === 'n2']]) {
      for (let i = 0; i < 20; i++) assert.equal(noteTriggersDeterministic({ ...note, probability }), expected);
    }
  }
});

test('TimeMap integrates tempo steps, linear ramps and tick-zero overrides in both directions', () => {
  const clock = new TimeMap(120, [...tempo].reverse());
  for (const [tick, sec] of [[-240, -0.25], [0, 0], [480, 0.5], [960, 1.5], [1440, 2.5], [1920, 2.75]]) {
    near(clock.tickToSeconds(tick), sec);
    near(clock.secondsToTick(sec), tick);
  }
  const ramp = new TimeMap(90, [{ tick: 0, bpm: 120, curve: 'linear' }, { tick: 960, bpm: 60 }]);
  near(ramp.bpmAtTick(480), 90);
  near(ramp.tickToSeconds(960), 2 * Math.log(2));
  for (const tick of [-50, 0, 3.125, 480, 959.99, 960, 16384]) near(ramp.secondsToTick(ramp.tickToSeconds(tick)), tick);
  near(new TimeMap(120).tickToSeconds(1920), 2);
});

function canvas() {
  const labels = [], lines = [];
  const ctx = new Proxy({
    fillText(text, x) { labels.push([text, x]); },
    moveTo(x, y) { lines.push([x, y, this.strokeStyle]); },
    measureText(text) { return { width: text.length * 5 }; },
    createLinearGradient() { return { addColorStop() {} }; },
  }, { get: (obj, name) => obj[name] ?? (() => {}) });
  return {
    labels, lines, dataset: {}, clientWidth: 800, clientHeight: 320, scrollLeft: 0, scrollTop: 0,
    addEventListener(type, fn) { this[type] = fn; }, setPointerCapture() {}, releasePointerCapture() {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 320 }), getContext: () => ctx,
  };
}

for (const [numerator, denominator, ticks, steps] of [
  [4, 4, 1920, 16], [3, 4, 1440, 12], [7, 8, 1680, 14], [5, 4, 2400, 20], [6, 8, 1440, 12], [12, 8, 2880, 24],
]) {
  test(numerator + '/' + denominator + ' bar grid, loop drag, ruler labels and piano roll agree', () => {
    assert.equal(ticksPerBar(numerator, denominator), ticks);
    assert.equal(stepsPerBar(numerator, denominator), steps);
    const meterMap = [{ tick: 0, numerator, denominator }];
    const editor = canvas(), ruler = canvas(), grid = canvas();
    const timeline = new arrangement.ArrangementTimeline(editor, canvas());
    timeline.setState({ meterMap, totalBars: 8, bpm: 120 });
    timeline.setZoom(192);
    timeline.setGridTicks(1920);
    assert.equal(timeline.ticksPerBar, ticks);
    assert.equal(timeline._tickToLogicalX(ticks), 192);
    assert.equal(timeline._logicalXToTick(384), ticks * 2);
    assert.equal(timeline._snapTick(ticks - 30), ticks);
    assert.equal(arrangement.formatBarBeatTick(ticks + 1920 / denominator, timeline.timeMap), '02| 2| 000');
    const pointer = clientX => ({ clientX, clientY: 10, button: 0, pointerId: 1, shiftKey: true });
    editor.pointerdown(pointer(186));
    editor.pointermove(pointer(382));
    editor.pointerup(pointer(382));
    assert.deepEqual(timeline.loopRegion, { startTick: ticks, endTick: ticks * 2 });
    timeline.flushFrame();
    assert.ok(editor.labels.some(([label, x]) => label === 'Bar 2.1' && x === 196));
    const piano = new roll.ProPianoRoll({ rulerCanvas: ruler, gridCanvas: grid });
    piano.setGridDivision(160);
    piano.setData({ tracks: [], clips: [], notes: [], meterMap, totalSteps: 64 });
    assert.equal(piano.stepsPerBar, steps);
    assert.ok(ruler.labels.some(([label, x]) => label === '2.1' && x === steps * piano.stepW + 4));
    assert.ok(grid.lines.some(([x, y, color]) => x === steps * piano.stepW + 0.5 && y === 0 && color.endsWith('0.17)')));
  });
}

test('meter changes shorten partial bars, resolve bar events, and reset the snap grid', () => {
  const meterMap = [{ tick: 1000, numerator: 7, denominator: 8 }, { bar: 3, numerator: 5, denominator: 4 }];
  const tl = new arrangement.ArrangementTimeline(canvas(), canvas());
  tl.setState({ meterMap, totalBars: 4 });
  assert.deepEqual([0, 1, 2, 3, 4].map(b => tl.timeMap.barToTick(b)), [0, 1000, 2680, 4360, 6760]);
  assert.equal(tl.totalTicks, 6760);
  assert.equal(tl._snapTick(2650), 2680);
  assert.equal(tl._snapTick(3180), 3160);
  const piano = new roll.ProPianoRoll({});
  piano.setData({ tracks: [], clips: [{ track_id: 't', start_tick: 1000 }], selectedTrackId: 't', notes: [], meterMap });
  assert.equal(piano.stepsPerBar, 14);
  assert.equal(piano._stepPosition(28).bar, 3);
  assert.equal(piano._stepPosition(42).isBar, false);
  assert.equal(piano._stepPosition(48).isBar, true);
});

// AudioContext test doubles retain the actual gain and panner connections.
function audioFixture() {
  const engine = new DawAudioEngine(), starts = [], output = {};
  const node = props => ({
    connect(dest) { this.dest = dest; return dest; }, disconnect() { this.disconnected = true; }, ...props,
  });
  engine.ctx = {
    currentTime: 0, sampleRate: 48000,
    createGain: () => node({ gain: { setValueAtTime(value) { this.value = value; }, linearRampToValueAtTime() {} } }),
    createStereoPanner: () => node({ pan: {} }),
    createBufferSource: () => node({
      start(when, offset, duration) { starts.push({ src: this, when, offset, duration }); }, stop() {},
    }),
  };
  engine._voiceBus = () => output;
  engine.audioBuffers.set('sample', { buffer: { duration: 8 }, playbackGain: 0.75 });
  engine.setBpm(120);
  return { engine, starts, output };
}

test('saved sampler pads apply linear or dB gain, velocity, playback gain and stereo pan on live and scheduled hits', () => {
  const { engine, starts, output } = audioFixture();
  engine.setTrackRacks([{ id: 'pads', kind: 'sampler', drum_pads: [
    { note: 36, audio_ref_id: 'sample', gain: 0.5, pan: -0.7 },
    { note: 38, audio_ref_id: 'sample', gain: 2, gain_db: -6, pan: 0.4 },
    { note: 39, audio_ref_id: 'sample', gain: 0 },
  ] }]);
  engine.triggerSamplerPad('pads', 36, 'sample', 100, 0.4);
  const first = starts[0].src;
  near(first.dest.gain.value, 100 / 127 * 0.5 * 0.75);
  assert.equal(first.dest.dest.pan.value, -0.7);
  assert.equal(first.dest.dest.dest, output);
  first.onended();
  assert.equal(first.dest.dest.disconnected, true);
  engine._getSchedule = step => step === 0 ? [{ trackId: 'pads', pitch: 38, velocity: 127 }] : [];
  engine._scheduleMidiWindow(0, 0.25, 16, sec => sec);
  near(starts[1].src.dest.gain.value, 10 ** (-6 / 20) * 0.75);
  assert.equal(starts[1].src.dest.dest.pan.value, 0.4);
  engine.triggerSamplerPad('pads', 39, 'sample');
  assert.equal(starts.length, 2);
  delete engine.ctx.createStereoPanner;
  engine.triggerSamplerPad('pads', 36, 'sample', 127);
  assert.equal(starts[2].src.dest.dest, output);
  near(starts[2].src.dest.gain.value, 0.375);
});

test('tempo map drives sustained MIDI, automation, metronome, playhead, loop wrap and natural end', () => {
  const { engine } = audioFixture();
  const notes = [], clicks = [], automation = [];
  engine.updateLiveArrangement({ tempo_map: tempo, meter_map: [{ tick: 0, numerator: 3, denominator: 4 }] });
  engine.playNote = (...args) => notes.push(args);
  engine.applyAutomationAtStep = (step, when) => automation.push([step, when]);
  engine.metronome = true;
  engine._click = (accent, when) => clicks.push([accent, when]);
  engine._getSchedule = step => step === 2 ? [{ pitch: 45, lengthTicks: 720 }] : [];
  engine._scheduleMidiWindow(0, 2.7, 16, sec => sec);
  near(notes[0][6], 0.25);
  near(notes[0][2], 1.25);
  assert.deepEqual(clicks, [[true, 0], [false, 0.5], [false, 1.5], [true, 2.5]]);
  assert.ok(automation.some(([step, when]) => step === 8 && when === 1.5));

  engine.setLoopRegion(2, 8);
  engine.totalSteps = 16;
  engine.playing = true;
  engine._originStep = 2;
  engine.ctx.currentTime = 0.75;
  near(engine.getFractionalStep(), 6);
  engine.ctx.currentTime = 1.25;
  near(engine.getFractionalStep(), 2);
  engine.loop = false;
  engine.ctx.currentTime = 2.49;
  engine._pumpScheduler();
  assert.equal(engine.playing, true);
  engine.ctx.currentTime = 2.5;
  engine._pumpScheduler();
  assert.equal(engine.playing, false);
});

test('mapped audio clips respect trims, variable loop periods and seeks into a later pass', () => {
  const { engine, starts } = audioFixture();
  engine.setBpm(120, tempo);
  const tracks = [{ id: 'audio' }];
  const clip = { track_id: 'audio', audio_ref_id: 'sample', start_tick: 240, offset_ticks: 240, length_ticks: 1680 };
  const play = start => engine._scheduleAudioWindow([clip], tracks, start, 3, sec => sec);
  play(0);
  assert.deepEqual(starts.map(s => [s.when, s.offset, s.duration]), [[0.25, 0.25, 2.5]]);
  starts.length = 0;
  Object.assign(clip, { loop_enabled: true, loop_length_ticks: 480 });
  play(0);
  assert.deepEqual(starts.map(s => [s.when, s.offset, s.duration]),
    [[0.25, 0.25, 0.25], [0.5, 0, 1], [1.5, 0, 1], [2.5, 0, 0.25]]);
  starts.length = 0;
  play(2);
  assert.deepEqual(starts.map(s => [s.when, s.offset, s.duration]), [[2, 0.5, 0.5], [2.5, 0, 0.25]]);
  engine.setBpm(120, []);
  near(engine.timeMap.tickToSeconds(1920), 2);
});

const scales = 'major minor dorian phrygian lydian mixolydian harmonic_minor melodic_minor pentatonic_minor pentatonic_major blues whole_tone diminished_hw diminished_wh hirajoshi double_harmonic locrian lydian_dominant'.split(' ');
const genres = 'dark_minimal_techno melodic_techno dub_techno house dnb dubstep trap_808 boom_bap lofi_hiphop synthwave rock metal jazz funk_soul orchestral pop ambient cinematic experimental'.split(' ');
const foley = 'riser_cinematic impact_boom whoosh_sweep vinyl_crackle rain_ambience room_tone tape_stop sub_drop reverse_swell crowd_swell metallic_scrape heart_pulse'.split(' ');

function values(id) {
  const body = html.match(new RegExp('<select[^>]*id="' + id + '"[^>]*>([\\s\\S]*?)</select>'))[1];
  return [...body.matchAll(/<option[^>]*value="([^"]*)"/g)].map(match => match[1]);
}

test('scale, genre, Foley and classic arcade menus expose the complete catalog', () => {
  assert.deepEqual(new Set(Object.keys(roll.SCALE_INTERVALS)), new Set(scales));
  for (const id of ['roll-scale', 'arr-scale', 'prod-scale', 'chord-scale']) assert.deepEqual(new Set(values(id)), new Set(scales));
  for (const id of ['arr-genre', 'prod-style']) assert.deepEqual(new Set(values(id)), new Set(genres));
  assert.deepEqual(new Set(values('sfx-preset')), new Set([...foley, 'pickup', 'laser', 'explosion', 'powerup', 'hit', 'jump', 'blip', 'click', 'custom']));
  const piano = new roll.ProPianoRoll({});
  piano.setScale('D', 'lydian_dominant');
  assert.deepEqual([...piano.scalePitchClasses], [2, 4, 6, 8, 9, 11, 0]);
  assert.deepEqual(roll.SCALE_INTERVALS.hirajoshi, [0, 2, 3, 7, 8]);
});

// Run the production event handlers, queue and Labs wiring with a local host double.
function studio(t, respond) {
  const nodes = new Map(), calls = [];
  const element = () => ({
    value: '', dataset: {}, children: [], classList: { toggle() {}, add() {}, remove() {} },
    addEventListener(type, fn) { this[type] = fn; },
    focus() {}, reportValidity: () => true, checkValidity: () => true, getContext: () => null,
    append(...items) { this.children.push(...items); }, replaceChildren(...items) { this.children = items; },
    add(item) { this.append(item); }, appendChild(item) { this.append(item); }, setAttribute() {},
  });
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, element());
    return nodes.get(id);
  };
  for (const [, id, tool] of html.matchAll(/<button id="([^"]+)" data-tool="([^"]+)"/g)) get(id).dataset.tool = tool;
  for (const id of ['roll-scale', 'prod-scale', 'arr-scale']) get(id).options = values(id).map(value => ({ value }));
  const previous = globalThis.document;
  t.after(() => {
    if (previous === undefined) delete globalThis.document;
    else globalThis.document = previous;
  });
  const document = globalThis.document = { getElementById: get, createElement: element, querySelectorAll: () => [] };
  const context = {
    ...arrangement, ...roll, ...rack, ...scope, ...showcase, DawAudioEngine, wireLabs,
    document, window: element(), requestAnimationFrame() {}, setTimeout, clearTimeout,
    Option: class {}, MasterScopeVisualizer: class {},
    ArrangementTimeline: class { setState(state) { this.state = state; } },
    ProPianoRoll: class { setScale(root, scale) { this.scale = scale; } setData(data) { this.data = data; } },
    connect: () => ({ invoke(tool, payload) {
      calls.push({ tool, ...structuredClone(payload) });
      return respond(tool, payload);
    } }),
  };
  const run = code => runInNewContext(code, context);
  const app = source('app.js');
  run(app.slice(app.indexOf('const APP_ID')));
  run("currentProject = { id: 'p', revision: 7, bpm: 120 }; renderTracks = preloadMissingAudio = () => {};");
  run("loadProject = async () => { currentProject.revision++; };");
  return { get, calls, run };
}

test('a project load shares timeline metadata with both editors and keeps note identity across repeats', async t => {
  const records = {
    meta: [{ id: 'producer', musical_brief: { root: 'D', scale: 'hirajoshi' } },
      { id: 'timeline', tempo_map: tempo, meter_map: [{ tick: 0, numerator: 7, denominator: 8 }] }],
    tracks: [{ id: 't' }],
    clips: [{ id: 'c', track_id: 't', start_tick: 120, length_ticks: 1920, loop_enabled: true, loop_length_ticks: 960 }],
    notes: [{ id: 'n1', clip_id: 'c', pitch: 60, start_tick: 0, probability: 0.5 },
      { id: 'n2', clip_id: 'c', pitch: 64, start_tick: 480, probability: 0.5 }],
  };
  const { get, run } = studio(t, (tool, { section }) => {
    assert.equal(tool, 'project_read');
    const items = records[section] || [];
    return { records: items.map(item => JSON.stringify(item)), total: items.length, bpm: 120, revision: 8 };
  });
  await run("readProjectSnapshot('p', lastLoad)");
  run('renderRoll()');
  assert.ok(run('arrangement.state.timeMap === engine.timeMap && pianoRoll.data.timeMap === engine.timeMap'));
  assert.equal(run('transportTotalSteps'), 56);
  assert.equal(run('ticksToSeconds(960)'), 1.5);
  for (const prefix of ['roll', 'prod', 'arr']) assert.equal(get(prefix + '-scale').value, 'hirajoshi');
  get('prod-scale').value = 'melodic_minor';
  get('prod-scale').change();
  assert.equal(run('pianoRoll.scale'), 'melodic_minor');
  run('engine.ctx = { currentTime: 0 }; engine._getSchedule = scheduleForStep; const pitches = []; engine.playNote = (_, p) => pitches.push(p)');
  run('engine._scheduleMidiWindow(0, 4, 56, sec => sec)');
  assert.equal(run('pitches.join()'), '64,64');
  assert.equal(run('scheduleForStep(13)[0].start_tick'), 480);
  assert.equal(run('scheduleForStep(13)[0].id'), 'n2');
});

test('tempo edits preserve existing curves and warn if the host drops the timeline on reload', async t => {
  const { run, get, calls } = studio(t, () => ({ revision: 8 }));
  run("meterEditTick = 480; currentProject.tempo_map = [{ tick: 480, bpm: 90, curve: 'linear' }]");
  get('tempo-edit-bpm').value = '105';
  get('meter-numerator').value = '7';
  get('meter-denominator').value = '8';
  await get('tempo-meter-form').submit({ preventDefault() {} });
  const edit = calls[0].edits[0];
  assert.equal(edit.id, 'timeline');
  const data = JSON.parse(edit.record);
  assert.deepEqual(data.meter_map, [{ tick: 480, numerator: 7, denominator: 8 }]);
  assert.deepEqual(data.tempo_map, [{ tick: 480, bpm: 105, curve: 'linear' }]);
  assert.match(get('banner').textContent, /did not return the edited tempo or meter/);
});

test('changing tempo during playback preserves the fractional playhead and schedules the next note once', () => {
  const { engine } = audioFixture();
  const hits = [];
  engine.playNote = (...args) => hits.push(args[6]);
  try {
    engine.start(step => step === 5 ? [{ startTick: 600, pitch: 60 }] : [], 0, null, { exactMidi: true });
    engine.ctx.currentTime = engine._originAudioTime + 0.55;
    const position = engine.getFractionalStep();
    near(position, 4.4);
    engine.updateLiveArrangement({ tempo_map: tempo });
    near(engine.getFractionalStep(), position);
    engine._pumpScheduler();
    assert.equal(hits.length, 1);
    near(hits[0], engine._originAudioTime + 0.15);
  } finally {
    engine.stop();
  }
});

test('mix export sends optional loudness values only when specified and reserves float for WAV', async t => {
  assert.deepEqual(values('arr-render-depth'), ['16', '24', '32']);
  assert.match(html, /value="32">32-bit float \(WAV\)/);
  for (const name of ['target_lufs', 'true_peak_ceiling_dbtp']) assert.ok(html.includes('name="' + name + '"'));
  const { calls, get } = studio(t, () => ({ done: true, relative_path: 'renders/mix.wav' }));
  get('arr-render-fmt').value = 'wav';
  get('arr-render-depth').value = '32';
  get('arr-render-lufs').value = '-14.5';
  get('arr-render-peak').value = '-1';
  await get('btn-render').click();
  assert.equal(calls[0].tool, 'arrangement_render');
  assert.equal(calls[0].bit_depth, 32);
  assert.equal(calls[0].target_lufs, -14.5);
  assert.equal(calls[0].true_peak_ceiling_dbtp, -1);
  get('arr-render-fmt').value = 'flac';
  get('arr-render-fmt').change();
  assert.equal(get('arr-depth-32').disabled, true);
  assert.equal(get('arr-render-depth').value, '24');
  get('arr-render-lufs').value = get('arr-render-peak').value = '';
  await get('btn-render').click();
  assert.equal(calls[1].bit_depth, 24);
  assert.ok(!('target_lufs' in calls[1]) && !('true_peak_ceiling_dbtp' in calls[1]));
  get('arr-render-fmt').value = 'wav';
  get('arr-render-fmt').change();
  assert.equal(get('arr-depth-32').disabled, false);
});

test('Studio Tools dispatch revisioned production, mastering and transcription, plus read-only critique', async t => {
  const { calls, get, run } = studio(t, tool => ({
    auto_produce: { draft1_score: 72, final_score: 86, final_verdict: 'release_ready', final_render_path: 'data/mix.wav' },
    ai_critic: { score: 81, verdict: 'needs_polish', faults: [{ suggested_fix: 'Lower the peak.' }] },
    master_action: { profile: 'rock_metal', ceiling_dbtp: -1 },
    audio_elastic: { track_id: 'melody', clip_id: 'transcription', note_count: 42 },
  })[tool]);
  await get('btn-ai-critic').click();
  assert.equal(calls.length, 0);
  assert.match(get('studio-action-result').textContent, /Select an audio clip/);
  run("selectedClipId = 'clip'; clips = [{ id: 'clip', audio_ref_id: 'ref' }]");
  await get('btn-ai-critic').click();
  assert.deepEqual(calls[0], { tool: 'ai_critic', action: 'evaluate', project_id: 'p', audio_ref_id: 'ref' });
  assert.match(get('studio-action-result').textContent, /Lower the peak/);
  await get('btn-auto-produce').click();
  assert.equal(calls[1].tool, 'auto_produce');
  assert.equal(calls[1].skip_compose, true);
  assert.equal(get('meter-wav-path').value, 'data/mix.wav');
  get('studio-master-profile').value = 'rock_metal';
  await get('btn-auto-master').click();
  assert.equal(calls[2].tool, 'master_action');
  assert.equal(calls[2].action, 'auto_master');
  assert.equal(calls[2].profile, 'rock_metal');
  await get('btn-audio-to-midi').click();
  assert.equal(calls[3].tool, 'audio_elastic');
  assert.equal(calls[3].action, 'audio_to_midi');
  assert.equal(calls[3].clip_id, 'clip');
  assert.equal(run('selectedClipId'), 'transcription');
  assert.match(get('studio-action-result').textContent, /42 notes/);
  assert.deepEqual(calls.slice(1).map(c => c.expected_revision), [7, 8, 9]);
  for (const c of calls.slice(1)) assert.ok(c.request_id && c.project_id === 'p');
  get('studio-audio-path').value = 'data/renders/new.wav';
  await get('btn-ai-critic').click();
  await get('btn-audio-to-midi').click();
  assert.equal(calls[4].wav_path, 'data/renders/new.wav');
  assert.equal(calls[5].relative_path, 'data/renders/new.wav');
  get('studio-production-mode').value = 'compose';
  for (const [key, value] of Object.entries({ style: 'jazz', bars: '32', root: 'G', scale: 'blues', brief: 'Sparse' })) {
    get('prod-' + key).value = value;
  }
  await get('btn-auto-produce').click();
  assert.equal(calls[6].skip_compose, false);
  assert.equal(calls[6].genre, 'jazz');
  assert.equal(calls[6].scale, 'blues');
  assert.equal(calls[6].bars, 32);
});

test('Labs displays stereo Foley and sends all four supported meter extensions', async t => {
  const { get, calls } = studio(t, tool => tool === 'sfx_generate'
    ? { channels: 2, sample_rate: 48000, bytes: 2048, relative_path: 'data/sfx/rain.wav' }
    : { peak_dbfs: -1, rms_dbfs: -12, crest_factor_db: 11, headroom_db: 1, sample_rate: 48000, channels: 2 });
  const event = { preventDefault() {} };
  get('sfx-preset').value = 'rain_ambience';
  await get('sfx-form').submit(event);
  assert.equal(calls[0].preset, 'rain_ambience');
  assert.match(get('sfx-result').textContent, /stereo 24-bit/);
  const paths = ['take.wav', 'mix.FLAC', 'clip.mp3', 'sample.ogg'];
  for (const path of [...paths, 'test.wav.exe']) {
    get('meter-wav-path').value = path;
    await get('meter-form').submit(event);
  }
  assert.deepEqual(calls.slice(1).map(c => c.wav_path), paths);
  assert.ok(calls.slice(1).every(c => c.tool === 'audio_meter'));
  assert.match(get('meter-detail').textContent, /FLAC/);
});

// Track 6C: exercise both Canvas save paths and the real edit queue.
const submit = { preventDefault() {} };
const plugin = { type: 'vst3_plugin', enabled: true, params: {
  plugin_path: 'E:/Plugins/Test.vst3', preset: 'Hall', preset_name: 'Large hall',
  params_json: '{"Room":0.49,"Color":0}', wet: 0.3,
} };

test('drawer and quick bypass round-trip all 14 pro types, native plugin JSON and unrendered settings', async t => {
  const { run, calls, get } = studio(t, () => ({ revision: 8 }));
  const pro = Object.keys(rack.EFFECTS).slice(10).map(type => ({
    type, enabled: true, params: rack.defaultParamsFor(type),
  }));
  assert.equal(pro.length, 14);
  pro[0].params.bands = [{ type: 'peak', freq: 661, gain: -3, q: 2, mode: 'side', extra: { nested: [0, 1] } }];
  pro[1].params.mix = 0;
  pro[1].params.makeup_db = 5;
  pro[pro.length - 1] = plugin;
  for (const chain of [pro.slice(0, 10), [{ type: 'limiter', params: { ceiling: -2 } }, ...pro.slice(10)]]) {
    run("selectedTrackId = 't'; tracks = [{ id: 't', fx_chain: " + JSON.stringify(chain) + ' }]');
    run('updateRack(true)');
    await get('fx-form').submit(submit);
    const save = calls.at(-1);
    assert.equal(save.tool, 'fx_chain_set');
    assert.ok(!('chain' in save));
    assert.deepEqual(JSON.parse(save.chain_json), chain);
    await run("toggleInsertBypass(tracks[0], 0)");
    assert.deepEqual(JSON.parse(calls.at(-1).chain_json), [{ ...chain[0], enabled: false }, ...chain.slice(1)]);
  }
  assert.equal(run('undoStack.length'), 4);
});

test('rack conflict reload preserves the concurrent rack and refreshes the drawer without resubmitting', async t => {
  const { run, get, calls } = studio(t, () => {
    if (calls.length === 1) throw Object.assign(new Error('conflict'), { code: 'daw.revision_conflict' });
    return { revision: 9 };
  });
  run("selectedTrackId = 't'; tracks = [{ id: 't', fx_chain: [" + JSON.stringify(plugin) + '] }];' +
    'loadProject = async () => { currentProject.revision++; tracks[0].fx_chain[0].params.wet = 0.7; updateRack(); };');
  run('updateRack(true)');
  get('fx-type').value = 'compressor';
  get('add-fx').click();
  await get('fx-form').submit(submit);
  assert.equal(calls.length, 1);
  assert.deepEqual(JSON.parse(calls[0].chain_json)[0], plugin);
  assert.equal(run('undoStack.length'), 0);
  assert.equal(get('fx-chain').children.length, 1);
  assert.match(get('fx-status').textContent, /rack changed concurrently.*refreshed/i);
  await get('fx-form').submit(submit);
  assert.equal(JSON.parse(calls[1].chain_json)[0].params.wet, 0.7);
  assert.equal(calls[1].expected_revision, 8);
});

test('rack retry tolerates reordered object keys but detects a background rack change before save', async t => {
  const { run, get, calls } = studio(t, () => {
    if (calls.length === 1) throw Object.assign(new Error('stale'), { code: 'daw.revision_conflict' });
    return { revision: 9 };
  });
  run("selectedTrackId = 't'; tracks = [{ id: 't', fx_chain: [{ type: 'comp_pro', params: { mix: 0, ratio: 3 } }] }];" +
    'loadProject = async () => { currentProject.revision++; tracks[0].fx_chain[0].params = { ratio: 3, mix: 0 }; };');
  run('updateRack(true)');
  get('fx-type').value = 'limiter';
  get('add-fx').click();
  await get('fx-form').submit(submit);
  assert.deepEqual(calls.map(call => call.expected_revision), [7, 8]);
  assert.equal(calls[0].chain_json, calls[1].chain_json);
  assert.equal(JSON.parse(calls[1].chain_json).length, 2);
  run('currentProject.revision++; tracks[0].fx_chain[0].params.ratio = 5; updateRack()');
  await get('fx-form').submit(submit);
  assert.equal(calls.length, 2);
  assert.match(get('fx-status').textContent, /concurrently/i);
});

test('Ctrl+Z and redo restore both sides of Auto-Produce including nested records, BPM and timeline', async t => {
  const { run, calls, get } = studio(t, (tool, args) => {
    if (tool === 'auto_produce') {
      run("tracks[0].fx_chain[0].params.bands[0].gain = -12; tracks.push({ id: 'new', fx_chain: [] });" +
        "clips = []; notes = []; markers = []; audioRefs = []; automation[0].points[0].value = -10;" +
        "currentProject.bpm = 145; currentProject.tempo_map[0].bpm = 145; currentProject.meter_map = [];");
      return { revision: 8, final_score: 90, final_verdict: 'ready' };
    }
    assert.equal(tool, 'project_edit');
    for (const edit of args.edits) {
      if (edit.section === 'meta') {
        assert.equal(edit.id, 'timeline');
        run('Object.assign(currentProject, JSON.parse(' + JSON.stringify(edit.record) + '), { id: "p" })');
      } else {
        const section = edit.section === 'audio_refs' ? 'audioRefs' : edit.section;
        run(section + ' = ' + section + '.filter(r => r.id !== ' + JSON.stringify(edit.id) + ')');
        if (edit.op === 'put') run(section + '.push(' + edit.record + ')');
      }
    }
    return { revision: args.expected_revision + 1 };
  });
  run(`
    tracks = [{ id: 't', fx_chain: [{ type: 'eq_pro', params: { bands: [{ gain: 2 }] } }] }];
    clips = [{ id: 'c', track_id: 't' }]; notes = [{ id: 'n', clip_id: 'c', pitch: 66 }];
    markers = [{ id: 'm', tick: 240 }]; audioRefs = [{ id: 'a' }];
    automation = [{ id: 'lane', points: [{ tick: 0, value: -3 }] }];
    currentProject.tempo_map = [{ tick: 0, bpm: 120 }];
    currentProject.meter_map = [{ tick: 0, numerator: 7, denominator: 8 }];
    pushUndoSnapshot(cloneSnapshot());
    const saved = JSON.stringify(cloneSnapshot(true));
  `);
  await get('btn-auto-produce').click();
  assert.equal(run('undoStack.length'), 2);
  const after = run('JSON.stringify(cloneSnapshot(true))');
  run("window.keydown({ code: 'KeyZ', key: 'z', ctrlKey: true, preventDefault() {} })");
  await run('editChain');
  assert.equal(run('JSON.stringify(cloneSnapshot(true))'), run('saved'));
  assert.equal(run('undoStack.length'), 1);
  assert.equal(run('redoStack.length'), 1);
  await get('btn-redo').click();
  assert.equal(run('JSON.stringify(cloneSnapshot(true))'), after);
  assert.deepEqual(calls.map(c => c.expected_revision), [7, 8, 9]);
});

test('failed Auto-Produce keeps both histories untouched', async t => {
  const { run, get } = studio(t, () => { throw new Error('render failed'); });
  run('pushUndoSnapshot(cloneSnapshot()); redoStack.push(cloneSnapshot())');
  await get('btn-auto-produce').click();
  assert.match(get('studio-action-result').textContent, /render failed/);
  assert.equal(run('undoStack.length'), 1);
  assert.equal(run('redoStack.length'), 1);
});

function liveGraph() {
  const engine = new DawAudioEngine(), starts = [], filters = [], delays = [];
  const param = (value = 0) => ({
    value, events: [],
    setTargetAtTime(v) { this.value = v; },
    setValueAtTime(v, time) { this.events.push(['set', v, time]); },
    linearRampToValueAtTime(v, time) { this.events.push(['ramp', v, time]); },
    cancelAndHoldAtTime(time) { this.events.push(['hold', time]); },
  });
  const node = (props = {}) => ({
    edges: [],
    connect(dest, output = 0, input = 0) { this.edges.push({ dest, output, input }); return dest; },
    disconnect(dest) { this.edges = this.edges.filter(edge => dest && edge.dest !== dest); },
    get next() { return this.edges[0]?.dest; }, ...props,
  });
  engine.ctx = {
    currentTime: 0, sampleRate: 48000, destination: node(),
    createGain: () => node({ gain: param(1) }),
    createStereoPanner: () => node({ pan: param() }),
    createWaveShaper: () => node(), createAnalyser: () => node(),
    createBiquadFilter() {
      const filter = node({ frequency: param(), Q: param(), gain: param() });
      filters.push(filter);
      return filter;
    },
    createDelay() {
      const delay = node({ delayTime: param() });
      delays.push(delay);
      return delay;
    },
    createBufferSource: () => node({
      playbackRate: param(1), stops: [],
      start(when, offset, duration) { starts.push({ src: this, when, offset, duration }); },
      stop(time) { this.stops.push(time); },
    }),
  };
  engine.setBpm(120);
  for (const id of ['a', 'b', 'c', 'd']) engine.audioBuffers.set(id, { buffer: { id, duration: 4 }, playbackGain: 0.75 });
  return { engine, node, starts, filters, delays };
}

test('live pro graph puts a stereo worklet between inserts and connects only the key to input 1', t => {
  const { engine, node } = liveGraph();
  const previous = globalThis.AudioWorkletNode, processors = [];
  t.after(() => {
    if (previous === undefined) delete globalThis.AudioWorkletNode;
    else globalThis.AudioWorkletNode = previous;
  });
  globalThis.AudioWorkletNode = class {
    constructor(ctx, name, opts) {
      const processor = node({ name, opts, port: { postMessage() {} } });
      processors.push(processor);
      return processor;
    }
  };
  const params = { threshold: -15, ratio: 5, attack: 0.004, release: 1.5, makeup_db: 6, mix: 0.2,
    knee_db: 10, sc_hpf_hz: 150, mode: 'rms', lookahead_ms: 3 };
  engine._duckerReady = true;
  engine.setTrackRacks([{ id: 'k' }, { id: 't', sidechain_source_track_id: 'k',
    fx_chain: [{ type: 'lowpass' }, { type: 'comp_pro', params }, { type: 'highpass' }] }]);
  const strip = engine._ensureTrackStrip(engine.ctx, 't');
  engine._syncDuckers();
  assert.equal(processors.length, 1);
  const [comp] = processors;
  assert.equal(comp.name, 'rocko-comp-pro');
  assert.deepEqual(comp.opts.processorOptions, params);
  assert.equal(comp.opts.numberOfInputs, 2);
  assert.deepEqual(comp.opts.outputChannelCount, [2]);
  assert.ok(engine.trackStrips.get('k').autoGain.edges.some(edge => edge.dest === comp && edge.input === 1));
  assert.equal(strip.input.next.next.type, 'lowpass');
  assert.equal(strip.input.next.next.next, comp);
  assert.equal(comp.next.next, strip.sidechainGain);
  assert.equal(strip.sidechainGain.next.next.type, 'highpass');
  assert.equal(strip.duck, null);
});

test('registered comp_pro worklet computes dry bypass, wet makeup, parallel blend, quadratic knee and RMS', async t => {
  const previous = [globalThis.AudioWorkletProcessor, globalThis.registerProcessor, globalThis.sampleRate];
  t.after(() => {
    [globalThis.AudioWorkletProcessor, globalThis.registerProcessor, globalThis.sampleRate] = previous;
  });
  const processors = new Map();
  globalThis.AudioWorkletProcessor = class { constructor() { this.port = { postMessage() {} }; } };
  globalThis.registerProcessor = (name, processor) => processors.set(name, processor);
  globalThis.sampleRate = 48000;
  await import('../ui/worklet_dsp.js?parity-compressor');
  const Processor = processors.get('rocko-comp-pro');
  const make = options => new Processor({ processorOptions: {
    threshold: -20, ratio: 2, attack: 0, release: 0, knee: 0, ...options,
  } });
  const process = (processor, key, size = 1) => {
    const left = new Float64Array(size).fill(0.5), right = new Float64Array(size).fill(-0.25);
    const out = [new Float64Array(size), new Float64Array(size)];
    processor.process([[left, right], [new Float64Array(size).fill(key)]], [out]);
    return out;
  };
  const dry = process(make({ makeup_db: 12, mix: 0 }), 1);
  assert.deepEqual(dry.map(ch => ch[0]), [0.5, -0.25]);
  near(process(make({ makeup_db: 6 }), 0)[0][0], 0.5 * 10 ** (6 / 20));
  const wet = process(make({ makeup_db: 6, mix: 0.4 }), 1);
  const multiplier = 0.6 + 0.4 * 10 ** ((6 - 10) / 20);
  near(wet[0][0], 0.5 * multiplier);
  near(wet[1][0], -0.25 * multiplier);
  for (const knee of [{ knee_db: 8 }, { knee: 8 }]) near(process(make(knee), 0.1)[0][0], 0.5 * 10 ** (-0.5 / 20));
  near(process(make({ mode: 'peak' }), 1)[0][0], 0.5 * 10 ** -0.5);
  for (const rms of [{ mode: 'rms' }, { rms_mix: 1 }]) {
    const detector = make(rms);
    near(process(detector, 1)[0][0], 0.5);
    assert.ok(process(detector, 1, 4800)[0].at(-1) < 0.16);
  }
  near(process(make({ sc_hpf_hz: 180 }), 1, 4096)[0].at(-1), 0.5);
  const look = make({ lookahead_ms: 1 });
  assert.equal(process(look, 1, 32)[0].every(v => v === 0), true);
  const delayed = process(look, 0, 32);
  assert.equal(delayed[0][15], 0);
  near(delayed[0][16], 0.5 * 10 ** -0.5);
  near(delayed[1][16], -0.25 * 10 ** -0.5);
  const bounded = process(make({ lookahead_ms: 1e9 }), 0, 481);
  assert.equal(bounded[0].findIndex(v => v !== 0), 480);
});

test('metered fallback respects pro mix, makeup, knee and bounded main-path delay', () => {
  const { engine, delays } = liveGraph();
  const set = mix => engine.setTrackRacks([{ id: 'k' }, { id: 't', sidechain_source_track_id: 'k',
    fx_chain: [{ type: 'comp_pro', params: { threshold: -20, ratio: 2, attack: 0, knee_db: 8,
      makeup_db: 6, lookahead_ms: 5, mix } }] }]);
  set(0.5);
  const strip = engine._ensureTrackStrip(engine.ctx, 't');
  engine.getTrackMeter = () => ({ l: 0.1, r: 0.1 });
  engine._updateSidechains();
  assert.equal(delays[0].delayTime.value, 0.005);
  assert.ok(Math.abs(strip.sidechainGain.gain.value - (0.5 + 0.5 * 10 ** (5.5 / 20))) < 1e-6);
  set(0);
  assert.equal(strip.sidechainGain.gain.value, 1);
});

test('stored master gain and stereo pan follow inserts independently of the monitor and reset when removed', () => {
  const { engine } = liveGraph();
  engine.setTrackRacks([{ id: 't-master', gain: 0.6, pan: -0.5, fx_chain: [{ type: 'lowpass' }] }]);
  engine._initMasterBus(engine.ctx);
  const filter = engine.masterGain.next.next;
  assert.equal(filter.type, 'lowpass');
  assert.equal(filter.next, engine.masterTrackGain);
  assert.equal(filter.next.gain.value, 0.6);
  assert.equal(filter.next.next.pan.value, -0.5);
  assert.equal(filter.next.next.next.next, engine.masterLimiter);
  engine.setMasterGain(0.75);
  engine.setTrackRacks([{ id: 't-master', gain: 0, pan: 0.9 }]);
  assert.equal(engine.masterGain.gain.value, 0.75);
  assert.equal(engine.masterGain.next.gain.value, 0);
  assert.equal(engine.masterPanner.pan.value, 0.9);
  engine.setTrackRacks([]);
  assert.equal(engine.masterTrackGain.gain.value, 1);
  assert.equal(engine.masterPanner.pan.value, 0);
  assert.equal(engine.trackMeta.has('t-master'), false);
});

test('scheduled gated pads cap gain, pitch source-time trims and apply filter, attack, decay, sustain and release', () => {
  const { engine, starts } = liveGraph();
  engine.setTrackRacks([{ id: 'p', kind: 'sampler', drum_pads: [
    { note: 36, audio_ref_id: 'a', play_mode: 'gate', gain_db: 24, pitch_semitones: 12,
      trim_start_s: 0.25, trim_end_s: 3.5, attack_s: 0.02, hold_s: 0.01, decay_s: 0.07,
      sustain: 0.5, release_s: 0.125, filter_hz: 3000, pan: 0.3 },
    { note: 37, audio_ref_id: 'b', play_mode: 'one_shot', gain: 9, pitch_semitones: -12,
      start_s: 0.5, end_s: 3, release_s: 0.4, filter_hz: 19500 },
    { note: 38, audio_ref_id: 'a', start_s: 5 },
  ] }]);
  engine._getSchedule = step => step === 0 ? [36, 37, 38].map(pitch =>
    ({ trackId: 'p', pitch, velocity: 127, lengthTicks: 240 })) : [];
  engine._scheduleMidiWindow(0, 0.125, 16, sec => 1 + sec);
  assert.equal(starts.length, 2);
  const [gate, shot] = starts;
  assert.equal(gate.src.playbackRate.value, 2);
  assert.equal(gate.when, 1);
  assert.equal(gate.offset, 0.25);
  near(gate.duration, 2 * (0.25 + 0.125));
  assert.equal(gate.src.next.type, 'lowpass');
  assert.equal(gate.src.next.frequency.value, 3000);
  const amp = gate.src.next.next;
  assert.equal(amp.next.pan.value, 0.3);
  assert.deepEqual(amp.gain.events, [
    ['set', 0, 1], ['ramp', 3, 1.02], ['set', 3, 1.03], ['ramp', 1.5, 1.1],
    ['set', 1.5, 1.25], ['ramp', 0, 1.375],
  ]);
  assert.equal(shot.src.playbackRate.value, 0.5);
  assert.equal(shot.offset, 0.5);
  assert.equal(shot.duration, 2.5);
  assert.equal(shot.src.next.gain.value, 3);
  assert.deepEqual(shot.src.next.gain.events, []);
});

test('a short gate releases from its partial attack and live MIDI note-off respects the sustain pedal', () => {
  const { engine, starts } = liveGraph();
  const track = { id: 't', kind: 'sampler', drum_pads: [
    { note: 36, audio_ref_id: 'a', attack_s: 0.5, release_s: 0.125, play_mode: 'gate' },
  ] };
  engine.setTrackRacks([track]);
  engine.triggerSamplerPad('t', 36, 'a', 127, 0, 0, 0.25);
  assert.deepEqual(starts[0].src.next.gain.events, [
    ['set', 0, 0], ['ramp', 0.375, 0.25], ['set', 0.375, 0.25], ['ramp', 0, 0.375],
  ]);
  const send = (...bytes) => engine.handleHardwareMidi(bytes, track);
  send(0x90, 36, 127);
  send(0xb0, 64, 127);
  engine.ctx.currentTime = 0.1;
  send(0x80, 36, 0);
  assert.deepEqual(starts[1].src.stops, []);
  engine.ctx.currentTime = 0.25;
  send(0xb0, 64, 0);
  assert.deepEqual(starts[1].src.stops, [0.375]);
  assert.deepEqual(starts[1].src.next.gain.events.slice(-2), [['hold', 0.25], ['ramp', 0, 0.375]]);
});

test('chokes are scoped by track and group, fade smoothly, and do not extend a previous stop', () => {
  const { engine, starts } = liveGraph();
  const pads = [36, 37, 38].map(note => ({ note, audio_ref_id: 'a', choke_group: note === 38 ? 2 : 1 }));
  engine.setTrackRacks(['t', 'u'].map(id => ({ id, kind: 'sampler', drum_pads: pads })));
  engine.triggerSamplerPad('t', 36, 'a', 100, 0);
  engine.triggerSamplerPad('u', 36, 'a', 100, 0.1);
  engine.triggerSamplerPad('t', 38, 'a', 100, 0.2);
  engine.triggerSamplerPad('t', 37, 'a', 100, 0.5);
  engine.triggerSamplerPad('t', 36, 'a', 100, 0.75);
  assert.deepEqual(starts.map(hit => hit.src.stops), [[0.5], [], [], [0.75], []]);
  assert.deepEqual(starts[0].src.next.next.gain.events, [['set', 1, 0.497], ['ramp', 0, 0.5]]);
  starts[0].src.onended();
  assert.equal(engine.activeMidiNodes.size, 4);
});

test('velocity layers are inclusive, round robin is per pad and restartable, and every sample is preloaded', t => {
  const { engine, starts } = liveGraph();
  const track = { id: 't', kind: 'sampler', drum_pads: [
    { note: 36, audio_ref_id: 'a', layers: [
      { vel_min: 1, vel_max: 64, audio_ref_id: 'b' }, { vel_min: 64, vel_max: 100, audio_ref_id: 'c' },
    ] },
    { note: 37, round_robin: ['a', 'b'], velocity_layers: [{ min_vel: 90, max_vel: 127, audio_ref_id: 'd' }] },
    { note: 38, layers: [{ vel_min: 1, vel_max: 127, samples: ['b', 'c'] }] },
  ] };
  engine.setTrackRacks([track]);
  const hit = (pitch, velocity) => engine.triggerSamplerPad('t', pitch, null, velocity);
  for (const velocity of [1, 64, 64, 64, 100, 101]) hit(36, velocity);
  for (const velocity of [10, 90, 10, 127, 10]) hit(37, velocity);
  hit(38, 20);
  hit(38, 40);
  engine.stop();
  hit(37, 20);
  assert.deepEqual(starts.map(s => s.src.buffer.id), ['b', 'b', 'c', 'b', 'c', 'a', 'a', 'd', 'b', 'd', 'a', 'b', 'c', 'a']);
  const { run } = studio(t, () => assert.fail('no writes expected'));
  run('tracks = [' + JSON.stringify(track) + ']');
  assert.equal(run('[...playbackAudio().priority].sort().join()'), 'a,b,c,d');
});

test('muted notes are excluded from arrangement repeats and direct MIDI and sampler events', t => {
  const { run } = studio(t, () => assert.fail('no writes expected'));
  run(`
    tracks = [{ id: 't', kind: 'midi' }];
    clips = [{ id: 'c', track_id: 't', length_ticks: 960, loop_length_ticks: 480, loop_enabled: true }];
    notes = [60, 61].map(pitch => ({ id: 'n' + pitch, pitch, clip_id: 'c', start_tick: 0, muted: pitch === 60 }));
    rebuildMidiStepIndex();
  `);
  assert.equal(run('[...scheduleForStep(0), ...scheduleForStep(4)].map(e => e.pitch).join()'), '61,61');
  const { engine } = audioFixture();
  engine._getSchedule = step => step ? [] : [{ muted: true }, { muted: true, samplerPad: true }];
  engine.playNote = engine.triggerSamplerPad = () => assert.fail('muted note sounded');
  engine._scheduleMidiWindow(0, 0.125, 16, sec => sec);
});

test('Space and repeat preserve native activation on controls, including range inputs and role buttons', async t => {
  const { run } = studio(t, () => assert.fail('no writes expected'));
  run(`
    let prevented = 0, transports = 0;
    startTransport = async () => { transports++; };
    const space = (focus, repeat) => {
      document.activeElement = focus;
      window.keydown({ code: 'Space', key: ' ', repeat, preventDefault() { prevented++; } });
    };
    for (const tagName of ['BUTTON', 'A', 'SUMMARY', 'TEXTAREA', 'SELECT', 'INPUT']) {
      space({ tagName }); space({ tagName }, true);
    }
    space({ tagName: 'INPUT', type: 'range', id: 'pad-velocity' });
    space({ tagName: 'DIV', getAttribute: name => name === 'role' ? 'button' : null });
    space({ tagName: 'SPAN', closest: () => ({ tagName: 'BUTTON' }) });
  `);
  assert.equal(run('prevented + transports'), 0);
  run("space({ tagName: 'BODY' })");
  assert.equal(run('prevented'), 1);
  assert.equal(run('transports'), 1);
});

test('the focusable Piano Roll grid selects by keyboard and adjusts only active selected probabilities in one edit', () => {
  assert.match(html, /<canvas id="piano-roll"[^>]*tabindex="0"[^>]*aria-label="Piano roll note grid"[^>]*aria-keyshortcuts="[^"]*Shift\+\[/);
  const grid = canvas(), changes = [], status = {};
  const piano = new roll.ProPianoRoll({ gridCanvas: grid, statusReadoutEl: status,
    onChangeNoteExpressions: batch => changes.push(batch) });
  const notes = [
    { id: 'b', clip_id: 'c', pitch: 64, start_tick: 120, probability: 0.98 },
    { id: 'a', clip_id: 'c', pitch: 60, start_tick: 0, probability: 0.02 },
    { id: 'ghost', clip_id: 'other', pitch: 69, start_tick: 0, probability: 0.5 },
  ];
  piano.setData({ tracks: [{ id: 't' }], clips: [{ id: 'c', track_id: 't' }, { id: 'other', track_id: 't' }],
    selectedTrackId: 't', activeClipId: 'c', notes });
  const press = (code, shiftKey = false) => grid.keydown({ code, shiftKey, preventDefault() {} });
  press('ArrowRight');
  assert.deepEqual([...piano.selectedNoteIds], ['a']);
  press('BracketLeft', true);
  assert.match(status.textContent, /Probability 0%/);
  press('ArrowRight');
  press('BracketRight', true);
  piano.selectedNoteIds.add('a');
  piano.selectedNoteIds.add('ghost');
  press('BracketRight', true);
  assert.deepEqual(changes, [
    [{ id: 'a', probability: 0 }], [{ id: 'b', probability: 1 }],
    [{ id: 'b', probability: 1 }, { id: 'a', probability: 0.07 }],
  ]);
});

test('AI Critic and Auto-Produce display warnings and explicit full and partial evaluation durations', async t => {
  const { get } = studio(t, tool => tool === 'ai_critic'
    ? { score: 64, verdict: 'review', warnings: ['Neural model unavailable', { message: 'Using fallback' }],
      full_song_evaluated: false, evaluated_duration_s: 12.5 }
    : { final_score: 83, final_render_path: 'mix.wav', warnings: ['Runtime warning'],
      full_song_evaluated: true, evaluated_duration_s: 312 });
  get('studio-audio-path').value = 'mix.wav';
  const out = get('studio-action-result');
  await get('btn-ai-critic').click();
  assert.match(out.textContent, /64\/100.*Partial evaluation.*12\.5 s.*Neural model unavailable.*Using fallback/s);
  await get('btn-auto-produce').click();
  assert.match(out.textContent, /mix\.wav.*Full song evaluated.*312 s.*Runtime warning/s);
});

test('a second conflict refreshes concurrent inserts without a third write', async t => {
  const { run, get, calls } = studio(t, () => {
    throw Object.assign(new Error('stale'), { code: 'daw.revision_conflict' });
  });
  run(`
    selectedTrackId = 't';
    tracks = [{ id: 't', fx_chain: [] }];
    loadProject = async () => {
      if (++currentProject.revision === 9) tracks[0].fx_chain = [{ type: 'delay', params: { wet: 0.6 } }];
      updateRack();
    };
    updateRack(true);
  `);
  get('fx-type').value = 'limiter';
  get('add-fx').click();
  await get('fx-form').submit(submit);
  assert.deepEqual(calls.map(c => c.expected_revision), [7, 8]);
  assert.match(get('fx-status').textContent, /concurrently/i);
  assert.match(get('fx-chain').children[0].children[0].textContent, /Delay/);
  assert.equal(get('save-fx').disabled, false);
});

test('a layer-only pad skips unmatched velocities, including in a scheduled drum track', () => {
  const { engine, starts } = liveGraph();
  engine.setTrackRacks([{ id: 'drums', voice: 'drums', drum_pads: [
    { note: 42, velocity_layers: [{ min_vel: 50, max_vel: 80, audio_ref_id: 'c' }] },
  ] }]);
  engine._getSchedule = step => step ? [] : [49, 50, 80, 81].map(velocity => ({
    trackId: 'drums', pitch: 42, velocity, voice: 'drums',
  }));
  engine._scheduleMidiWindow(0, 0.125, 16, sec => sec);
  assert.deepEqual(starts.map(hit => hit.src.buffer.id), ['c', 'c']);
  near(starts[0].src.next.gain.value, 50 / 127 * 0.75);
  near(starts[1].src.next.gain.value, 80 / 127 * 0.75);
});

test('legacy rack extensions outside the structured schema survive both save paths', async t => {
  const { run, calls, get } = studio(t, () => ({ revision: 8 }));
  const effect = { type: 'bitcrusher', params: { bits: 8, wet: 0.25, downsample: 6 } };
  run("selectedTrackId = 't'; tracks = [{ id: 't', fx_chain: [" + JSON.stringify(effect) + '] }]; updateRack(true)');
  await get('fx-form').submit(submit);
  await run('toggleInsertBypass(tracks[0], 0)');
  assert.deepEqual(JSON.parse(calls[0].chain_json), [effect]);
  assert.deepEqual(JSON.parse(calls[1].chain_json), [{ ...effect, enabled: false }]);
});

test('Auto-Produce Undo does not overwrite concurrent edits on revision conflict', async t => {
  let editCalls = 0;
  const { run, get } = studio(t, (tool) => {
    if (tool === 'auto_produce') {
      run("tracks[0].fx_chain = [{ type: 'eq_pro', params: { bands: [{ gain: -3 }] } }]");
      return { revision: 8, final_score: 92, final_verdict: 'release_ready' };
    }
    if (tool === 'project_edit') {
      editCalls += 1;
      // Simulate another editor concurrently adding a reverb at rev 9 before our undo lands.
      run("currentProject.revision = 9; tracks[0].fx_chain.push({ type: 'reverb', params: { wet: 0.4 } })");
      const err = new Error('Revision conflict');
      err.code = 'daw.revision_conflict';
      throw err;
    }
    return { revision: 9 };
  });
  run("tracks = [{ id: 't', fx_chain: [] }]; pushUndoSnapshot(cloneSnapshot())");
  await get('btn-auto-produce').click();
  run("window.keydown({ code: 'KeyZ', key: 'z', ctrlKey: true, preventDefault() {} })");
  await run('editChain');
  assert.equal(editCalls, 1, 'Undo must NOT retry with stale snapshot over concurrent edits');
  assert.ok(run("tracks[0].fx_chain.some(f => f.type === 'reverb')"), 'Concurrent reverb must survive');
});

test('implicit MIDI clip loops repeat on 3/4 and 7/8 bar boundaries matching offline export', t => {
  const { run } = studio(t, () => ({ revision: 7 }));
  // 3/4 meter: 1 bar = 1440 ticks (12 steps). Across 4320 ticks (3 bars), 1 hit per bar -> 3 hits at steps 0, 12, 24.
  run(`
    engine.setBpm(120, [{ tick: 0, bpm: 120 }], [{ tick: 0, numerator: 3, denominator: 4 }]);
    tracks = [{ id: 't1', kind: 'midi', voice: 'synth' }];
    clips = [{ id: 'c1', track_id: 't1', kind: 'midi', start_tick: 0, length_ticks: 4320, loop_enabled: true }];
    notes = [{ id: 'n1', clip_id: 'c1', pitch: 60, start_tick: 0, length_ticks: 240, velocity: 100 }];
    transportTotalSteps = 64;
    rebuildMidiStepIndex();
  `);
  assert.deepEqual(Array.from(run('Array.from(midiStepBuckets.keys()).sort((a,b) => a - b)')), [0, 12, 24]);

  // 7/8 meter: 1 bar = 1680 ticks (14 steps). Across 3360 ticks (2 bars), 2 hits at steps 0, 14.
  run(`
    engine.setBpm(120, [{ tick: 0, bpm: 120 }], [{ tick: 0, numerator: 7, denominator: 8 }]);
    clips = [{ id: 'c1', track_id: 't1', kind: 'midi', start_tick: 0, length_ticks: 3360, loop_enabled: true }];
    rebuildMidiStepIndex();
  `);
  assert.deepEqual(Array.from(run('Array.from(midiStepBuckets.keys()).sort((a,b) => a - b)')), [0, 14]);
});
