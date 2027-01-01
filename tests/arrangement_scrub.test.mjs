import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { ArrangementTimeline, TICKS_PER_BAR } from '../ui/arrangement.js';
import { LedMeterState, drawVerticalStereoLedMeter, drawStereoLedMeter } from '../ui/scope.js';

function fixture(t, zoom = 480) {
  const old = globalThis.window;
  const eventTarget = () => ({ addEventListener(k, fn) { this[k] = fn; } });
  const win = globalThis.window = { ...eventTarget(), devicePixelRatio: 2 };
  t.after(() => { if (old) globalThis.window = old; else delete globalThis.window; });
  let reads = 0;
  const seeks = [], previews = [], peaks = [];
  const doc = { createElement: () => surface(0, 0) };
  function surface(width, height) {
    const rects = [], text = [], images = [];
    const ctx = new Proxy({
      fillRect(...args) { rects.push(args); },
      fillText(label) { text.push(label); },
      measureText(label) { return { width: label.length * 6 }; },
      drawImage(image) { images.push(image); },
    }, { get: (obj, key) => obj[key] ?? (() => {}) });
    return {
      ...eventTarget(), dataset: {}, ownerDocument: doc, rects, text, images,
      getContext: () => ctx,
      getBoundingClientRect() { reads++; return { width, height, left: 30, top: 50 }; },
      setPointerCapture(id) { this.capture = id; },
      hasPointerCapture(id) { return this.capture === id; },
      releasePointerCapture() { this.capture = null; },
    };
  }
  const canvas = surface(1000, 400);
  const minimap = surface(800, 28);
  const scroll = {
    ...eventTarget(), get clientWidth() { reads++; return 1000; },
    get clientHeight() { reads++; return 400; },
    get scrollWidth() { throw new Error('Unexpected layout read'); },
    scrollLeft: 0, scrollTop: 0,
  };
  const tl = new ArrangementTimeline(canvas, scroll, {
    minimapCanvas: minimap, onScrubTick: tick => previews.push(tick),
    onSeekTick: tick => seeks.push(tick),
    getPeaks(id) { peaks.push(id); return [1, 0.2, 0.8]; },
  });
  tl.setState({ totalBars: 5760 });
  tl.setZoom(zoom, 0);
  tl.flushFrame();
  const event = (x, extras) => ({ clientX: x + 30, clientY: 62, button: 0, pointerId: 5, ...extras });
  return { canvas, minimap, scroll, win, tl, seeks, previews, peaks, event, reads: () => reads };
}

test('60 transport frames cannot steal a captured ruler scrub or the actual painted needle', t => {
  const { tl, canvas, event, seeks, previews } = fixture(t);
  tl.setPlayhead(1);
  canvas.pointerdown(event(120));
  canvas.pointermove(event(351.5));
  const tick = 1406;
  for (let i = 0; i < 60; i++) {
    tl.setPlayhead(i + 0.125);
    tl.requestDraw();
    tl.flushFrame(16 * i);
    assert.equal(tl.transportTick, i * 120 + 15);
    assert.equal(tl.cursorTick, 120);
    assert.equal(tl.scrubTick, tick);
    assert.equal(tl.visualTick, tick);
    const needle = canvas.rects.findLast(([, y, w]) => y === 22 && w === 2);
    assert.equal(needle[0] + 1, 351.5);
    assert.match(canvas.text.at(-1), /^Bar 1\.3 · 0h 00m \d{2}\.\d{3}s$/);
  }
  canvas.pointerup(event(364.25));
  assert.deepEqual(seeks, [1457]);
  assert.equal(previews.at(-1), 1457);
  assert.equal(tl.editTick, 1457);
  assert.equal(tl.scrubTick, null);
  assert.equal(tl._drag, null);
  assert.equal(canvas.capture, null);
});

test('continuous ruler positions at all zoom levels, handle offset, Shift snap and exact release with scroll', t => {
  const { tl, canvas, scroll, event, seeks } = fixture(t);
  for (const zoom of [0.18, 10, 44, 200, 480, 960]) {
    tl.setZoom(zoom, 0);
    tl.cursorTick = 0;
    canvas.pointerdown(event(70));
    for (let x = 101; x < 222; x += 3) {
      canvas.pointermove(event(x));
      assert.ok(Math.abs(tl.visualTick * zoom / TICKS_PER_BAR - x) <= 2);
    }
    canvas.pointerup(event(224));
    assert.equal(seeks.at(-1), Math.round(224 / zoom * TICKS_PER_BAR));
  }
  scroll.scrollLeft = 200;
  scroll.scroll();
  tl.cursorTick = 800;
  canvas.pointerdown(event(214));
  assert.equal(tl.visualTick, 800);
  canvas.pointermove(event(364));
  assert.equal(tl.visualTick, 1100);
  canvas.pointermove(event(364, { shiftKey: true }));
  assert.equal(tl.visualTick, 960);
  canvas.pointerup(event(388));
  assert.equal(seeks.at(-1), 1148);
});

test('pointercancel, capture loss, unrelated pointer and Escape never commit a preview', t => {
  const { tl, canvas, minimap, win, event, seeks } = fixture(t);
  tl.cursorTick = 721;
  for (const surface of [canvas, minimap]) {
    for (const type of ['pointercancel', 'lostpointercapture', 'Escape']) {
      surface.pointerdown(event(102));
      surface.pointermove(event(542));
      surface.pointerup(event(11, { pointerId: 6 }));
      assert.ok(tl.isScrubbing);
      assert.notEqual(tl.scrubTick, null);
      if (type === 'Escape') win.keydown({ key: type, preventDefault() {} });
      else surface[type](event(731));
      surface.pointerup(event(731));
      assert.equal(tl._drag, null);
      assert.equal(tl.scrubTick, null);
      assert.equal(tl.visualTick, 721);
      assert.deepEqual(seeks, []);
    }
  }
});

test('minimap grab preserves offset, stays continuous during playback and pans only on commit', t => {
  const { tl, minimap, scroll, event, seeks } = fixture(t);
  const perPixel = 5760 * TICKS_PER_BAR / 800;
  tl.setPlayhead(200 * perPixel / 120);
  minimap.pointerdown(event(204));
  assert.equal(tl._drag.kind, 'minimap-scrub');
  assert.equal(tl.scrubTick, 200 * perPixel);
  minimap.pointermove(event(355.5));
  tl.setPlayhead(17);
  tl.flushFrame();
  assert.equal(tl.visualTick, 351.5 * perPixel);
  assert.equal(minimap.rects.at(-1)[0] + 1, 352);
  assert.equal(scroll.scrollLeft, 0);
  minimap.pointerup(event(411.25));
  assert.deepEqual(seeks, [407.25 * perPixel]);
  assert.ok(scroll.scrollLeft > 0);
});

test('edge scrolling proceeds on frames with a stationary pointer and stops on cancellation', t => {
  const { tl, canvas, scroll, seeks, event } = fixture(t);
  canvas.pointerdown(event(300));
  for (let i = 0; i < 10; i++) canvas.pointermove(event(994));
  assert.equal(scroll.scrollLeft, 0);
  tl.flushFrame(100);
  const first = scroll.scrollLeft;
  assert.ok(first > 0);
  tl.flushFrame(117);
  assert.ok(scroll.scrollLeft > first);
  assert.equal(tl.visualTick / 4 - scroll.scrollLeft, 994);
  canvas.pointercancel(event(994));
  const last = scroll.scrollLeft;
  tl.flushFrame(134);
  assert.equal(scroll.scrollLeft, last);
  assert.deepEqual(seeks, []);
});

test('the entire ten-pixel overview viewport is draggable even at maximum zoom', t => {
  const { tl, minimap, event, scroll, seeks } = fixture(t, 960);
  tl.cursorTick = 2764800;
  minimap.pointerdown(event(9));
  assert.equal(tl._drag.kind, 'minimap-pan');
  minimap.pointermove(event(409));
  tl.flushFrame();
  assert.ok(scroll.scrollLeft > 2000000);
  assert.equal(tl.scrubTick, null);
  minimap.pointerup(event(509));
  assert.equal(tl.cursorTick, 2764800);
  assert.deepEqual(seeks, []);
});

test('928 clips, 60 playback frames and 240 moves cause no waveform or overview repaints or layout reads', t => {
  const { tl, canvas, minimap, scroll, peaks, event, reads } = fixture(t, 44);
  const tracks = Array.from({ length: 18 }, (_, id) => ({ id: String(id) }));
  const clips = Array.from({ length: 928 }, (_, i) => ({
    id: 'c' + i, track_id: String(i % tracks.length), audio_ref_id: 'a' + i,
    start_tick: Math.floor(i / 18) * TICKS_PER_BAR * 100, length_ticks: 8 * TICKS_PER_BAR,
  }));
  tl.setState({ tracks, clips });
  tl.flushFrame();
  assert.deepEqual(peaks, ['a0', 'a1', 'a2', 'a3']);
  const staticCount = tl._staticCanvas.rects.length;
  const miniCount = tl._minimapStaticCanvas.rects.length;
  assert.ok(staticCount && miniCount >= 928);
  const initialReads = reads();
  const count = canvas.images.length;
  tl.clips = new Proxy(clips, { get() { throw new Error('Per-frame clip traversal'); } });
  for (let i = 0; i < 60; i++) {
    tl.setPlayhead(i);
    tl.flushFrame();
  }
  assert.equal(reads(), initialReads);
  assert.equal(canvas.images.length, count + 60);
  canvas.pointerdown(event(320));
  const dragReads = reads();
  for (let i = 0; i < 240; i++) canvas.pointermove(event(321 + i));
  assert.equal(canvas.images.length, count + 60);
  tl.flushFrame();
  tl.flushFrame();
  assert.equal(canvas.images.length, count + 61);
  assert.equal(minimap.images.length, count + 61);
  assert.equal(reads(), dragReads);
  assert.equal(tl._staticCanvas.rects.length, staticCount);
  assert.equal(tl._minimapStaticCanvas.rects.length, miniCount);
  assert.equal(peaks.length, 4);
  canvas.pointercancel(event(560));
  tl.invalidateStatic();
  tl.flushFrame();
  assert.equal(peaks.length, 8);
  scroll.scrollTop = 5 * tl.laneHeight;
  scroll.scrollLeft = 4400;
  scroll.scroll();
  tl.flushFrame();
  assert.deepEqual(peaks.slice(-4), ['a23', 'a24', 'a25', 'a26']);
  assert.equal(tl._minimapStaticCanvas.rects.length, miniCount);
});

test('clip interval query preserves overlapping long regions, hit order and drag ghosts', t => {
  const { tl, canvas, scroll, event, peaks } = fixture(t, 100);
  const clip = (id, start, length) => ({
    id, audio_ref_id: id, track_id: 'a', start_tick: start * 1920, length_ticks: length * 1920,
  });
  tl.setState({
    tracks: [{ id: 'a' }],
    clips: [clip('long', 0, 100), clip('short', 2, 1), clip('hidden', 9, 1), clip('top', 50, 4)],
  });
  scroll.scrollLeft = 5000;
  scroll.scroll();
  tl.flushFrame();
  assert.deepEqual(peaks, ['long', 'top']);
  canvas.pointerdown(event(150, { clientY: 150 }));
  assert.equal(tl._drag.clip.id, 'top');
  tl.flushFrame();
  peaks.length = 0;
  canvas.pointermove(event(350, { clientY: 150 }));
  tl.flushFrame();
  assert.deepEqual(peaks, []);
  assert.ok(canvas.rects.some(([x, y, w]) => x === 200 && y === 93 && w === 400));
});

test('VU dimensions are cached and both channel holds eventually settle', () => {
  let reads = 0;
  const canvas = {
    getBoundingClientRect() { reads++; return { width: 90, height: 90 }; },
    getContext: () => ({ save() {}, scale() {}, fillRect() {}, restore() {} }),
  };
  const state = new LedMeterState();
  state.update(0.7, 1);
  assert.equal(state.settled, false);
  for (let i = 0; i < 100; i++) {
    drawStereoLedMeter(canvas, state);
    drawVerticalStereoLedMeter(canvas, state);
    state.update(0, 0);
  }
  assert.equal(state.settled, true);
  assert.equal(reads, 1);
});

test('studio CSP permits only external scripts and styles, with no inline HTML or modal handlers', () => {
  const ui = new URL('../ui/', import.meta.url);
  const html = readFileSync(new URL('index.html', ui), 'utf8');
  assert.match(html, /default-src 'none'; script-src 'self'; style-src 'self';/);
  assert.doesNotMatch(html, /\s(?:style|on[a-z]+)\s*=|<style\b|<script\b(?![^>]*\bsrc=)/i);
  assert.match(html, /id="btn-monitor-quality"/);
  for (const file of readdirSync(ui).filter(file => file.endsWith('.js'))) {
    const js = readFileSync(new URL(file, ui), 'utf8');
    assert.doesNotMatch(js, /\bwindow\.(?:alert|prompt|confirm)\s*\(|setAttribute\(\s*['"](?:style|on[a-z]+)['"]|<\w+[^<>]*\s(?:style|on[a-z]+)\s*=/i, file);
  }
});
