import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { runInNewContext } from 'node:vm';
import { wireLabs } from '../ui/labs.js';

const source = name => readFileSync(new URL('../ui/' + name, import.meta.url), 'utf8');

test('shell uses external styles and scripts under strict CSP', () => {
  assert.doesNotMatch(source('index.html'), /<style\b|\s(?:style|on\w+)\s*=|<script\b(?![^>]*\bsrc=)/i);
});

test('reopening preserves the meter and pending generation disables stale insertion', async () => {
  const nodes = new Map();
  const element = () => ({
    value: '', append() {}, replaceChildren() {}, focus() {},
    addEventListener(type, fn) { this[type] = fn; },
  });
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, element());
    return nodes.get(id);
  };
  globalThis.document = { getElementById: get, createElement: element };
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

test('a new clip covers the last chord without a duplicate clip edit', async () => {
  const app = source('app.js');
  const handler = app.slice(app.indexOf('async function insertChordEvents'), app.indexOf('const labs = wireLabs'));
  let edits;
  const insert = runInNewContext(handler + ';insertChordEventsIntoActiveTrack', {
    currentProject: {}, selectedTrackId: 't', enqueueEdit: fn => fn(),
    applyProjectEdits: (_, build) => { edits = build(); return true; },
    ensureClipForTrack: () => ({ clip: { id: 'c', length_ticks: 3840 }, extraEdit: {} }),
    showBanner() {},
  });
  await insert({ events: [{ start_tick: 7680, length_ticks: 1920, pitch: 64 }] });
  assert.equal(edits.length, 2);
  assert.equal(JSON.parse(edits[0].record).length_ticks, 9600);
});
