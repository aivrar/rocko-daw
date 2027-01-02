import { KeyedCompressor, ProgramMeter, encodeWav24, computeKWeightedLufs, fadeCurveValue } from './worklet_dsp.js';
// Zero-dependency polyphonic Web Audio synthesizer, rolling lookahead audio-clip
// scheduler, live automation & send-FX mixer, and stereo bus metering for Rocko DAW.
import { buildRack, defaultParamsFor, sidechainParams } from './fx_rack.js';

const LOOKAHEAD_SEC = 0.25;
const SCHEDULER_INTERVAL_MS = 40;
const DUCK_INTERVAL_MS = 10; // Only used where AudioWorklet is unavailable.
const STOP_FADE_SEC = 0.004;
const SEEK_FADE_SEC = 0.005;
const MAX_DELAY_SEC = 3;
const MAX_TRACK_GAIN = 4; // +12 dB, like the offline renderer.
const isFrozen = track => Boolean(track?.frozen && track.frozen_audio_ref_id);
const isCompressor = fx => fx?.type === 'compressor' || fx?.type === 'comp_pro';

function padSamples(layer) {
  const samples = layer.round_robin || layer.samples;
  return samples?.length ? samples.map(sample => typeof sample === 'string' ? sample : sample.audio_ref_id).filter(Boolean)
    : layer.audio_ref_id ? [layer.audio_ref_id] : [];
}

function samplerEnvelope(param, peak, pad, start, gate) {
  const attack = pad.attack_s || 0, decay = pad.decay_s || 0;
  const decayStart = attack + (pad.hold_s || 0);
  const sustain = pad.sustain ?? (decay ? 0.5 : 1);
  const levelAt = age => peak * (age < attack ? age / attack : age < decayStart ? 1
    : age < decayStart + decay ? 1 - (1 - sustain) * (age - decayStart) / decay : sustain);
  param.value = levelAt(0);
  if (attack) {
    param.setValueAtTime(0, start);
    const end = Math.min(gate, attack);
    param.linearRampToValueAtTime(peak * end / attack, start + end);
  }
  if (decayStart < gate && (decay || sustain !== 1)) {
    param.setValueAtTime(decay ? peak : peak * sustain, start + decayStart);
    if (decay) {
      const end = Math.min(gate, decayStart + decay);
      param.linearRampToValueAtTime(levelAt(end), start + end);
    }
  }
  return age => {
    const at = start + age;
    // A hardware/pad note-off can arrive partway through a scheduled ramp.
    if (!Number.isFinite(gate) && param.cancelAndHoldAtTime) param.cancelAndHoldAtTime(at);
    else {
      if (!Number.isFinite(gate)) param.cancelScheduledValues?.(at);
      param.setValueAtTime(levelAt(age), at);
    }
    param.linearRampToValueAtTime(0, at + (pad.release_s ?? 0.05));
  };
}

const _UTF8 = typeof TextEncoder === 'function' ? new TextEncoder() : null;
export function noteTriggersDeterministic(note) {
  const prob = note?.probability ?? 1;
  if (prob >= 1) return true;
  if (prob <= 0) return false;
  const key = `${note?.id || ''}:${Number(note?.pitch ?? 60) | 0}:${Number(note?.start_tick ?? 0) | 0}`;
  const bytes = _UTF8 ? _UTF8.encode(key) : Array.from(key, ch => ch.charCodeAt(0) & 0xff);
  let h = 2166136261 >>> 0;
  for (let i = 0; i < bytes.length; i++) {
    h ^= bytes[i];
    h = Math.imul(h, 16777619) >>> 0;
  }
  return (h / 4294967296) < prob;
}

const PPQ = 480;
export const ticksPerBar = (numerator = 4, denominator = 4) => Math.round(numerator * PPQ * 4 / denominator);
export const stepsPerBar = (numerator = 4, denominator = 4) => Math.round(numerator * 16 / denominator);

// Last segment starting at or before the requested tick, second or zero-based bar.
function segmentAt(points, field, value) {
  let lo = 0, hi = points.length;
  while (lo + 1 < hi) {
    const mid = (lo + hi) >>> 1;
    if (points[mid][field] <= value) lo = mid;
    else hi = mid;
  }
  return points[lo];
}

function elapsed({ bpm, slope }, ticks) {
  return slope ? 60 * Math.log1p(ticks * slope / bpm) / (PPQ * slope) : ticks / (bpm * 8);
}

// Like src/timemap.py, a curve belongs to the span on its right. Cache the
// integral at each tempo point so both directions take one binary search.
export class TimeMap {
  constructor(bpm = 120, tempoMap = [], meterMap = []) {
    this.bpm = bpm;
    this.tempoMap = tempoMap || [];
    this.meterMap = meterMap || [];
    const tempo = new Map([[0, { tick: 0, bpm }]]);
    for (const point of this.tempoMap) {
      if (Number.isInteger(point?.tick) && point.tick >= 0 && point.bpm >= 20 && point.bpm <= 320) tempo.set(point.tick, point);
    }
    this.tempos = [...tempo.values()].sort((a, b) => a.tick - b.tick).map(({ tick, bpm, curve }) =>
      ({ tick, bpm, curve, seconds: 0, slope: 0 }));
    for (let i = 1; i < this.tempos.length; i++) {
      const prev = this.tempos[i - 1], next = this.tempos[i];
      const span = next.tick - prev.tick;
      if (prev.curve === 'linear') prev.slope = (next.bpm - prev.bpm) / span;
      next.seconds = prev.seconds + elapsed(prev, span);
    }
    this.constant = this.tempos.every(p => p.bpm === this.tempos[0].bpm);

    // A signature change begins a new bar, even when it cuts a bar short.
    const byTick = [], byBar = [];
    for (const point of this.meterMap) {
      if (!Number.isInteger(point?.numerator) || !Number.isInteger(point.denominator)
        || point.numerator <= 0 || point.denominator <= 0) continue;
      if (Number.isInteger(point.tick) && point.tick >= 0) byTick.push(point);
      else if (Number.isInteger(point.bar) && point.bar >= 0) byBar.push(point);
    }
    byTick.sort((a, b) => a.tick - b.tick);
    byBar.sort((a, b) => a.bar - b.bar);
    this.meters = [{ tick: 0, bar: 0, numerator: 4, denominator: 4, ticksPerBar: ticksPerBar(), ticksPerBeat: PPQ }];
    let i = 0, j = 0;
    while (i < byTick.length || j < byBar.length) {
      const prev = this.meters.at(-1);
      const barTick = j < byBar.length ? prev.tick + (byBar[j].bar - prev.bar) * prev.ticksPerBar : Infinity;
      const point = byTick[i]?.tick <= barTick ? byTick[i++] : byBar[j++];
      const { tick = barTick, numerator, denominator } = point;
      const bar = prev.bar + Math.ceil((tick - prev.tick) / prev.ticksPerBar);
      if (tick === prev.tick) this.meters.pop();
      this.meters.push({ tick, bar, numerator, denominator,
        ticksPerBar: Math.max(1, ticksPerBar(numerator, denominator)), ticksPerBeat: PPQ * 4 / denominator });
    }
  }

  bpmAtTick(tick) {
    const p = segmentAt(this.tempos, 'tick', tick);
    return p.bpm + p.slope * Math.max(0, tick - p.tick);
  }

  tickToSeconds(tick) {
    if (this.constant || tick <= 0) return tick / (this.tempos[0].bpm * 8);
    const p = segmentAt(this.tempos, 'tick', tick);
    return p.seconds + elapsed(p, tick - p.tick);
  }

  secondsToTick(seconds) {
    if (this.constant || seconds <= 0) return seconds * this.tempos[0].bpm * 8;
    const p = segmentAt(this.tempos, 'seconds', seconds);
    const delta = (seconds - p.seconds) * 8;
    return p.tick + p.bpm * (p.slope ? Math.expm1(delta * p.slope) / p.slope : delta);
  }

  duration(start, ticks) {
    return this.constant ? ticks / (this.tempos[0].bpm * 8) : this.tickToSeconds(start + ticks) - this.tickToSeconds(start);
  }

  meterAtTick(tick) { return segmentAt(this.meters, 'tick', tick); }

  barAtTick(tick) {
    const m = this.meterAtTick(tick);
    return m.bar + Math.floor((tick - m.tick) / m.ticksPerBar);
  }

  barToTick(bar) {
    const m = segmentAt(this.meters, 'bar', bar);
    return m.tick + (bar - m.bar) * m.ticksPerBar;
  }
}

// Ducking for a keyed track that has no compressor. src/fx_dsp.py uses the same values.
export const DEFAULT_DUCK = Object.freeze({ threshold: -24, ratio: 4, attack: 0.005, release: 0.11, cap: -6 });

// The first active compressor shapes the ducking of a keyed track. If every compressor
// is bypassed the track does not duck at all.
export function sidechainDuck(chain) {
  const compressors = (chain || []).filter(isCompressor);
  if (!compressors.length) return DEFAULT_DUCK;
  const active = compressors.find(fx => fx.enabled !== false);
  if (!active) return null;
  if (active.type === 'compressor') return sidechainParams(active);
  // Pro release extends to 2s, beyond the classic rack's 1s limit.
  const { threshold, ratio, attack, release } = { ...defaultParamsFor('comp_pro'), ...active.params };
  return { threshold, ratio, attack, release, ...active.params };
}

// Sample-by-sample peak follower and gain curve, identical to _Dynamics in src/fx_dsp.py.
export class DuckFollower {
  constructor(sampleRate, duck) {
    this.sampleRate = sampleRate;
    this.level = 0;
    this.configure(duck);
  }

  configure({ threshold, ratio, attack, release, cap = -Infinity }) {
    const pole = seconds => seconds > 0 ? Math.exp(-1 / (seconds * this.sampleRate)) : 0;
    this.threshold = 10 ** (threshold / 20);
    this.slope = 1 - 1 / ratio;
    this.attack = pole(attack);
    this.release = pole(release);
    this.floor = 10 ** (cap / 20);
  }

  next(peak) {
    const pole = peak > this.level ? this.attack : this.release;
    this.level = peak + pole * (this.level - peak);
    if (this.level > this.threshold) return Math.max(this.floor, (this.threshold / this.level) ** this.slope);
    if (this.level < 1e-9) this.level = 0; // Skip slow denormal arithmetic in long silences.
    return 1;
  }
}

// This file is also loaded as an AudioWorklet module. The strict CSP blocks blob scripts.
// The output is gain - 1, added to a GainNode resting at 1, so a stopped node never mutes.
if (typeof registerProcessor === 'function') {
  registerProcessor('rocko-duck', class extends AudioWorkletProcessor {
    constructor({ processorOptions }) {
      super();
      this.follower = new DuckFollower(sampleRate, processorOptions);
      this.frames = 0;
      this.low = 1;
      this.sent = 1;
      this.port.onmessage = ({ data }) => {
        if (data) this.follower.configure(data);
        else this.closed = true;
      };
    }

    process([[left, right = left]], [[out]]) {
      for (let i = 0; i < out.length; i++) {
        const gain = this.follower.next(left ? Math.max(Math.abs(left[i]), Math.abs(right[i])) : 0);
        out[i] = gain - 1;
        if (gain < this.low) this.low = gain;
      }
      this.frames += out.length;
      if (this.frames >= 1024) {
        if (this.low !== this.sent) this.port.postMessage(this.low);
        this.sent = this.low;
        this.frames = 0;
        this.low = 1;
      }
      return !this.closed;
    }
  });
}

// Transparent below -1.5 dBFS and never above -0.3 dBFS, like the offline master.
const MASTER_KNEE = 10 ** (-1.5 / 20);
const MASTER_WIDTH = 10 ** (-0.3 / 20) - MASTER_KNEE;
const MASTER_RANGE = 8; // A WaveShaper clamps its input to +-1, so leave 18 dB of headroom.

export function masterLimit(x) {
  const excess = Math.abs(x) - MASTER_KNEE;
  if (excess <= 0) return x;
  return Math.sign(x) * (MASTER_KNEE + excess / Math.sqrt(1 + (excess / MASTER_WIDTH) ** 2));
}

// Beat-locked ducking for the sidechain_depth lane, like the offline renderer.
function beatDuck(phase, depth) {
  let gain = 1;
  if (phase < 0.015) gain = 1 - phase / 0.015 * depth;
  else if (phase < 0.45) {
    const recovered = (1 - Math.exp(-4.5 * (phase - 0.015) / 0.435)) / (1 - Math.exp(-4.5));
    gain = 1 - depth + depth * recovered;
  }
  return Math.max(0.05, Math.min(1, gain));
}

// Match the offline pair ordering, including multiple takes inside a bed.
// Each pair has its own gain stage so simultaneous envelopes multiply. An explicit fade on
// an overlapping edge is replaced, since it would stack on the crossfade or dip by 3 dB.
function overlapPlan(clips, rate, clock) {
  const lanes = new Map(), windows = new Map();
  const frames = ticks => Math.round(clock.tickToSeconds(ticks) * rate);
  for (const clip of clips) {
    if (!clip?.audio_ref_id || clip.muted || !(clip.length_ticks > 0)) continue;
    if (!lanes.has(clip.track_id)) lanes.set(clip.track_id, []);
    const tick = Number(clip.start_tick) || 0;
    const start = frames(tick);
    const end = clock.constant ? start + frames(clip.length_ticks) : frames(tick + clip.length_ticks);
    lanes.get(clip.track_id).push({ clip, start, end });
    windows.set(clip, { list: [], fadeIn: true, fadeOut: true });
  }
  for (const lane of lanes.values()) {
    lane.sort((a, b) => a.start - b.start || b.end - a.end);
    for (let i = 0; i < lane.length; i++) {
      const a = lane[i];
      for (let j = i + 1; j < lane.length; j++) {
        const b = lane[j];
        if (b.start >= a.end) break;
        const contained = b.end < a.end;
        const end = Math.min(a.end, b.end);
        const mid = contained ? Math.floor((b.start + end) / 2) : end;
        const earlier = windows.get(a.clip), later = windows.get(b.clip);
        earlier.list.push([b.start, mid, false]);
        later.list.push([b.start, mid, true]);
        later.fadeIn = false;
        if (contained) {
          earlier.list.push([mid, end, true]);
          later.list.push([mid, end, false]);
          later.fadeOut = false;
        } else {
          earlier.fadeOut = false;
        }
      }
    }
  }
  return { clips, clock, windows };
}

function scheduleCrossfade(ctx, nodes, head, windows, start, duration, when) {
  const rate = ctx.sampleRate;
  for (const [a, b, incoming] of windows || []) {
    const lo = Math.max(start, a / rate);
    const hi = Math.min(start + duration, b / rate);
    if (hi <= lo + 1e-10) continue;
    const node = ctx.createGain();
    nodes.push(node);
    head.connect(node);
    head = node;
    const param = node.gain;
    const at = when + (lo - start);
    const span = hi - lo;
    const curve = new Float32Array(65);
    for (let i = 0; i < curve.length; i++) {
      const frame = (lo + span * i / (curve.length - 1)) * rate;
      const phase = Math.max(0, Math.min(1, (frame - a) / Math.max(1, b - a - 1)));
      curve[i] = incoming ? Math.sin(phase * Math.PI / 2) : Math.cos(phase * Math.PI / 2);
    }
    if (typeof param.setValueCurveAtTime === 'function') {
      param.setValueCurveAtTime(curve, at, span);
    } else {
      param.setValueAtTime(curve[0], at);
      for (let i = 1; i < curve.length; i++) {
        param.linearRampToValueAtTime(curve[i], at + span * i / (curve.length - 1));
      }
    }
    // A contained pair's second half has a separate node. Leave this
    // node transparent outside its own interval.
    if (!incoming && hi < start + duration - 1e-10) param.setValueAtTime(1, at + span);
  }
  return head;
}

const MAX_AUDIO_CACHE_BYTES = 384 * 1024 * 1024; // 384 MiB decoded PCM cache cap (supports full-song multi-track stems)

function linearQToDb(linearQ) {
  // Web Audio BiquadFilterNode lowpass/highpass Q is specified in decibels.
  const q = Math.max(0.5, Math.min(18, Number(linearQ) || 0.707));
  return 20 * Math.log10(q);
}

function createWarehouseImpulse(ctx) {
  const sr = ctx.sampleRate || 44100;
  const len = Math.max(1, Math.floor(sr * 1.9));
  const buf = ctx.createBuffer(2, len, sr);
  let seed = 0x9e3779b9;
  const rand = () => {
    seed = (seed * 1664525 + 1013904223) >>> 0;
    return (seed / 0xffffffff) * 2 - 1;
  };
  for (let ch = 0; ch < 2; ch += 1) {
    const data = buf.getChannelData(ch);
    let lp = 0;
    for (let i = 0; i < len; i += 1) {
      const t = i / len;
      const env = Math.pow(1 - t, 2.8) * (i < 600 ? i / 600 : 1);
      lp = lp * 0.52 + rand() * 0.48;
      data[i] = lp * env * 0.42;
    }
  }
  return buf;
}

function createReversedBuffer(ctx, srcBuf) {
  const rev = ctx.createBuffer(srcBuf.numberOfChannels, srcBuf.length, srcBuf.sampleRate);
  for (let ch = 0; ch < srcBuf.numberOfChannels; ch += 1) {
    const src = srcBuf.getChannelData(ch);
    const dst = rev.getChannelData(ch);
    const last = src.length - 1;
    for (let i = 0; i <= last; i += 1) {
      dst[i] = src[last - i];
    }
  }
  return rev;
}

function bufferByteSize(buf) {
  if (!buf) return 0;
  return (buf.numberOfChannels || 2) * (buf.length || 0) * 4;
}

export class DawAudioEngine {
  constructor() {
    this.ctx = null;
    this.playing = false;
    this.loop = true;
    this.metronome = false;
    this.timeMap = new TimeMap(128);
    this.step = 0;
    this.totalSteps = 64;
    this.loopStartStep = 0;
    this.loopEndStep = 0; // 0 = loop entire song (totalSteps)
    this.timer = null;
    this.onStep = null;
    this._peakCache = new Map(); // `${audioRefId}:${bins}` -> Float32Array

    // Single AudioContext-clock transport origin (zero setTimeout drift)
    this._originAudioTime = 0;
    this._originStep = 0;
    this._lastReportedStep = -1;
    this._clipCursorSec = 0;
    this._clipLoopEpoch = 0;
    this._printEpochs = new Map();
    this._scheduledAudioKeys = new Set();
    this._getSchedule = null;
    this._clipProvider = null;
    this._monitorQuality = 'preview'; // 'preview' (fast Opus) or 'source' (WAV)

    this.masterVolume = 0.88;
    this.masterGain = null;
    this.masterLimiter = null;
    this.masterAnalyser = null;
    this.splitter = null;
    this.analyserL = null;
    this.analyserR = null;
    this._reverbImpulse = null;

    this.racks = new Map();
    this.chains = new Map();
    this.trackStrips = new Map();
    this.trackMeta = new Map();
    this.audioBuffers = new Map(); // audio_ref_id -> { sha256, buffer, revBuffer, bytes, lastUsed }
    this._audioCacheBytes = 0;
    this._transientRev = null;
    this._cacheGen = 0;
    this._protectedAudioIds = new Set();
    this._latestAudioKey = new Map(); // audio_ref_id -> `${gen}:${sha}:${quality}`
    this._inFlightLoads = new Map(); // `${gen}:${id}:${sha256}` -> Promise<AudioBuffer>
    this.automationByTrack = new Map(); // trackId -> Map<param, lane>
    this.activeSources = new Set(); // currently scheduled/playing audio-clip nodes
    this.activeMidiNodes = new Set(); // currently scheduled/playing MIDI synth & metronome nodes
    this._padRounds = new Map();
    // Voices reach their strip through a gain that fades out the whole generation on a seek.
    this._voiceBuses = { audio: new Map(), midi: new Map() };
    this._duckerReady = false;
    this._duckTimer = null;

    this._fftTap = null;
    this._meterBufL = new Float32Array(256);
    this._meterBufR = new Float32Array(256);
    this.routes = new Map();
    this.controlRoom = { mono: false, side: false, dim: false, source: 'A' };
    this._reference = null;
    this._masterChain = [];
    this._masterMix = { gain: 1, pan: 0 };
    this.meterFrame = null;
    this.hardwareVoices = new Map();
    this.hardwareControllers = new Map();
  }

  ensureCtx() {
    if (!this.ctx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      try {
        this.ctx = new AC({ latencyHint: 'playback' });
      } catch {
        this.ctx = new AC();
      }
      this._initMasterBus(this.ctx);
      this._loadDucker(this.ctx);
      this._loadStudioWorklet(this.ctx);
    }
    if (this.ctx.state === 'suspended') {
      this.ctx.resume().catch(() => {});
    }
    return this.ctx;
  }

  _initMasterBus(ctx) {
    this.masterGain = ctx.createGain();
    this.masterGain.gain.value = this.masterVolume;

    let input;
    if (ctx.createWaveShaper) {
      input = ctx.createGain();
      input.gain.value = 1 / MASTER_RANGE;
      this.masterLimiter = ctx.createWaveShaper();
      this.masterLimiter.curve = Float32Array.from({ length: 16385 }, (_, i) => masterLimit((i / 8192 - 1) * MASTER_RANGE));
      input.connect(this.masterLimiter);
    } else {
      input = this.masterLimiter = ctx.createDynamicsCompressor();
      this.masterLimiter.threshold.value = -1.5;
      this.masterLimiter.knee.value = 0;
      this.masterLimiter.ratio.value = 20;
      this.masterLimiter.attack.value = 0.001;
      this.masterLimiter.release.value = 0.14;
    }

    this.masterAnalyser = ctx.createAnalyser();
    this.masterAnalyser.fftSize = 1024;
    this.masterAnalyser.smoothingTimeConstant = 0.78;

    const meters = this._stereoMeters(ctx, this.masterLimiter);
    Object.assign(this, meters);

    // The monitor fader feeds the rack. The stored master strip follows its
    // inserts, before the safety limiter and output meters.
    this.masterTrackGain = ctx.createGain();
    this.masterTrackGain.gain.value = this._masterMix.gain;
    this.masterPanner = ctx.createStereoPanner?.();
    if (this.masterPanner) {
      this.masterPanner.channelCount = 2;
      this.masterPanner.channelCountMode = 'explicit';
      this.masterPanner.pan.value = this._masterMix.pan;
      this.masterTrackGain.connect(this.masterPanner);
    }
    (this.masterPanner || this.masterTrackGain).connect(input);
    this._masterRackInput = this.masterTrackGain;
    this._syncMasterRack();
    this.masterLimiter.connect(this.masterAnalyser);
    if (ctx.createChannelMerger && ctx.createChannelSplitter) {
      this._initControlRoom(ctx);
    } else {
      this.masterAnalyser.connect(ctx.destination);
    }
  }

  _syncMasterRack() {
    if (!this.masterGain || !this._masterRackInput) return;
    this.masterGain.disconnect();
    this._masterRack?.dispose();
    this._masterRack = this._masterChain.length ? buildRack(this.ctx, this._masterChain, this._masterRackInput, { bpm: this.bpm }) : null;
    this.masterGain.connect(this._masterRack?.input || this._masterRackInput);
  }

  _initControlRoom(ctx) {
    this._sessionMonitor = ctx.createGain();
    this._referenceMonitor = ctx.createGain();
    this._referenceMonitor.gain.value = 0;
    this._referenceMonitor.channelCount = 2;
    this._referenceMonitor.channelCountMode = 'explicit';
    this._referenceMonitor.channelInterpretation = 'speakers';
    this._monitorLevel = ctx.createGain();
    this._monitorSplit = ctx.createChannelSplitter(2);
    const merge = ctx.createChannelMerger(2);
    this.masterAnalyser.connect(this._sessionMonitor);
    this._sessionMonitor.connect(this._monitorSplit);
    this._referenceMonitor.connect(this._monitorSplit);
    this._monitorMatrix = Array.from({ length: 4 }, (_, i) => {
      const gain = ctx.createGain();
      this._monitorSplit.connect(gain, Math.floor(i / 2));
      gain.connect(merge, 0, i % 2);
      return gain;
    });
    merge.connect(this._monitorLevel).connect(ctx.destination);
    this.setControlRoom({});
  }

  setControlRoom(patch) {
    Object.assign(this.controlRoom, patch);
    if (patch.mono) this.controlRoom.side = false;
    if (patch.side) this.controlRoom.mono = false;
    const { mono, side, dim, source } = this.controlRoom;
    const matrix = mono ? [0.5, 0.5, 0.5, 0.5] : side ? [0.5, 0.5, -0.5, -0.5] : [1, 0, 0, 1];
    const set = (node, value) => {
      if (!node) return;
      if (node.gain.setTargetAtTime) node.gain.setTargetAtTime(value, this.ctx.currentTime, 0.012);
      else node.gain.value = value;
    };
    this._monitorMatrix?.forEach((node, i) => set(node, matrix[i]));
    set(this._monitorLevel, dim ? 0.1 : 1);
    const reference = source === 'B' && this._reference;
    if (reference && Number.isFinite(reference.lufs)) {
      const level = this.getBroadcastMeter().integrated;
      if (Number.isFinite(level)) reference.gain = Math.max(0.01, Math.min(10, 10 ** ((level - reference.lufs) / 20)));
    }
    set(this._sessionMonitor, reference ? 0 : 1);
    set(this._referenceMonitor, reference ? this._reference.gain : 0);
    return { ...this.controlRoom };
  }

  async loadReference(file) {
    const ctx = this.ensureCtx();
    const buffer = await ctx.decodeAudioData(await file.arrayBuffer());
    const left = buffer.getChannelData(0);
    const right = buffer.numberOfChannels > 1 ? buffer.getChannelData(1) : left;
    const lufs = computeKWeightedLufs(left, right, buffer.sampleRate);
    const session = this.getBroadcastMeter().integrated;
    let energy = 0;
    for (let i = 0; i < left.length; i++) energy += left[i] ** 2 + right[i] ** 2;
    const referenceRms = Math.sqrt(energy / (2 * Math.max(1, left.length)));
    const sessionRms = this.getMasterMeter().rmsLinear;
    const ratio = Number.isFinite(lufs) && Number.isFinite(session) ? 10 ** ((session - lufs) / 20)
      : referenceRms && sessionRms > 0 ? sessionRms / referenceRms : 1;
    const gain = Math.max(0.01, Math.min(10, ratio));
    if (!this._referenceMonitor) throw new Error('Reference monitoring is unavailable');
    if (this._reference) {
      this._reference.node.stop();
      this._reference.node.disconnect();
    }
    const node = ctx.createBufferSource();
    node.buffer = buffer;
    node.loop = true;
    node.connect(this._referenceMonitor);
    node.start();
    this._reference = { node, gain, lufs };
    this.setControlRoom({});
    return { lufs, gain };
  }

  _loadStudioWorklet(ctx) {
    const attachFallback = () => {
      if (!ctx.createScriptProcessor) return;
      this._fallbackProgramMeter = new ProgramMeter(ctx.sampleRate);
      const processor = ctx.createScriptProcessor(2048, 2, 1);
      processor.onaudioprocess = event => {
        const input = event.inputBuffer;
        this._fallbackProgramMeter ??= new ProgramMeter(ctx.sampleRate);
        this._fallbackProgramMeter.add(input.getChannelData(0), input.getChannelData(Math.min(1, input.numberOfChannels - 1)));
        this.meterFrame = this._fallbackProgramMeter.frame();
      };
      this.masterLimiter.connect(processor);
      processor.connect(ctx.destination);
    };
    if (typeof ctx.audioWorklet?.addModule !== 'function' || typeof AudioWorkletNode !== 'function') {
      attachFallback();
      return;
    }
    this._studioWorklet = Promise.resolve().then(() => ctx.audioWorklet.addModule(new URL('./worklet_dsp.js', import.meta.url)))
      .then(() => {
        const node = new AudioWorkletNode(ctx, 'rocko-meter-processor', { numberOfOutputs: 1 });
        node.port.onmessage = event => { this.meterFrame = event.data; };
        this.masterLimiter.connect(node);
        node.connect(ctx.destination);
        this._meterNode = node;
        return true;
      }).catch(() => { attachFallback(); return false; });
  }

  resetBroadcastMeter() {
    this.meterFrame = null;
    this._analyserProgramMeter = null;
    this._meterNode?.port.postMessage('reset');
    this._fallbackProgramMeter = null;
  }

  getBroadcastMeter() {
    if (this.meterFrame) return this.meterFrame;
    const left = new Float32Array(256), right = new Float32Array(256);
    this.analyserL?.getFloatTimeDomainData?.(left);
    this.analyserR?.getFloatTimeDomainData?.(right);
    this._analyserProgramMeter ??= new ProgramMeter(this.ctx?.sampleRate || 48000);
    this._analyserProgramMeter.add(left, right);
    return this._analyserProgramMeter.frame();
  }

  async startAudioCapture(stream) {
    const ctx = this.ensureCtx();
    const source = ctx.createMediaStreamSource(stream);
    const chunks = [];
    let node;
    let finish;
    const done = new Promise(resolve => { finish = resolve; });
    if (await this._studioWorklet) {
      node = new AudioWorkletNode(ctx, 'rocko-capture-processor');
      node.port.onmessage = ({ data }) => {
        if (data.chunks) chunks.push(...data.chunks);
        if (data.done) finish();
      };
    } else if (ctx.createScriptProcessor) {
      node = ctx.createScriptProcessor(2048, 2, 1);
      node.onaudioprocess = event => {
        const input = event.inputBuffer;
        chunks.push(Array.from({ length: Math.min(2, input.numberOfChannels) }, (_, i) => input.getChannelData(i).slice()));
      };
    } else throw new Error('Audio capture is unavailable in this browser');
    source.connect(node);
    node.connect(ctx.destination);
    this._capture = { source, node, stream, chunks, done, sampleRate: ctx.sampleRate };
  }

  async stopAudioCapture(maxSeconds = Infinity) {
    const capture = this._capture;
    if (!capture) return null;
    this._capture = null;
    const { source, node, stream, chunks, done, sampleRate } = capture;
    try {
      if (node.port) {
        node.port.postMessage('stop');
        let timeout;
        await Promise.race([done, new Promise(resolve => { timeout = setTimeout(resolve, 500); })]);
        clearTimeout(timeout);
      }
    } finally {
      source.disconnect();
      node.disconnect();
      stream.getTracks().forEach(track => track.stop());
    }
    if (!chunks.length) return null;
    const frames = Math.min(Math.round(maxSeconds * sampleRate), chunks.reduce((sum, chunk) => sum + chunk[0].length, 0));
    const channels = Array.from({ length: chunks[0].length }, () => new Float32Array(frames));
    let offset = 0;
    for (const chunk of chunks) {
      if (offset >= frames) break;
      const length = Math.min(frames - offset, chunk[0].length);
      channels.forEach((channel, i) => channel.set((chunk[i] || chunk[0]).subarray(0, length), offset));
      offset += length;
    }
    return encodeWav24(channels, sampleRate);
  }

  handleHardwareMidi(bytes, track) {
    if (!track || !bytes?.length) return null;
    const status = bytes[0] & 0xf0;
    const channel = bytes[0] & 0x0f;
    const pitch = bytes[1];
    const velocity = bytes[2] || 0;
    const key = channel + ':' + pitch;
    let controller = this.hardwareControllers.get(channel);
    if (!controller) {
      controller = { modulation: 0, expression: 127, sustain: false, bend: 0 };
      this.hardwareControllers.set(channel, controller);
    }
    const release = voice => {
      if (!voice) return;
      this.hardwareVoices.delete(voice.key);
      if (voice.releasePad) return voice.releasePad();
      const now = this.ctx.currentTime;
      voice.gain.gain.setTargetAtTime(0, now, 0.015);
      voice.osc.stop(now + 0.1);
      voice.lfo?.stop(now + 0.1);
    };
    if (status === 0x90 && velocity) {
      const ctx = this.ensureCtx();
      release(this.hardwareVoices.get(key));
      if (track.kind === 'sampler' || track.voice === 'drums') {
        const releasePad = this.triggerSamplerPad(track.id, pitch, track.drum_pads?.find(pad => pad.note === pitch)?.audio_ref_id,
          velocity, null, null, Infinity);
        if (releasePad) this.hardwareVoices.set(key, { key, channel, releasePad });
      } else {
        const osc = ctx.createOscillator();
        osc.type = track.voice === 'bass' ? 'triangle' : track.voice === 'piano' ? 'sine' : 'sawtooth';
        osc.frequency.value = this.midiToFreq(pitch);
        osc.detune.value = controller.bend / 8192 * 200;
        const gain = ctx.createGain();
        const level = velocity / 127 * 0.15;
        gain.gain.value = level * controller.expression / 127;
        osc.connect(gain).connect(this.trackOutput(ctx, track.id));
        const lfo = ctx.createOscillator();
        const depth = ctx.createGain();
        lfo.frequency.value = 5;
        depth.gain.value = controller.modulation / 127 * 35;
        lfo.connect(depth).connect(osc.detune);
        osc.start();
        lfo.start();
        this.hardwareVoices.set(key, { key, channel, osc, gain, lfo, depth, level, released: false });
      }
      return { type: 'on', key, pitch, velocity };
    }
    if (status === 0x80 || status === 0x90) {
      const voice = this.hardwareVoices.get(key);
      if (voice && controller.sustain) voice.released = true;
      else release(voice);
      return { type: 'off', key, pitch };
    }
    if (status === 0xb0 && [1, 11, 64].includes(pitch)) {
      if (pitch === 1) controller.modulation = velocity;
      if (pitch === 11) controller.expression = velocity;
      if (pitch === 64) controller.sustain = velocity >= 64;
      for (const voice of this.hardwareVoices.values()) {
        if (voice.channel !== channel) continue;
        if (pitch === 1) voice.depth?.gain.setTargetAtTime(velocity / 127 * 35, this.ctx.currentTime, 0.01);
        if (pitch === 11) voice.gain?.gain.setTargetAtTime(voice.level * velocity / 127, this.ctx.currentTime, 0.01);
        if (pitch === 64 && !controller.sustain && voice.released) release(voice);
      }
      return { type: 'cc', cc: pitch, value: velocity };
    }
    if (status === 0xe0) {
      controller.bend = (velocity << 7) + pitch - 8192;
      for (const voice of this.hardwareVoices.values()) {
        if (voice.channel === channel) voice.osc?.detune.setTargetAtTime(controller.bend / 8192 * 200, this.ctx.currentTime, 0.005);
      }
      return { type: 'bend', value: controller.bend };
    }
    return null;
  }

  releaseHardwareMidi() {
    for (const voice of this.hardwareVoices.values()) {
      if (voice.releasePad) { voice.releasePad(); continue; }
      const now = this.ctx.currentTime;
      voice.gain.gain.setTargetAtTime(0, now, 0.01);
      voice.osc.stop(now + 0.1);
      voice.lfo?.stop(now + 0.1);
    }
    this.hardwareVoices.clear();
    this.hardwareControllers.clear();
  }

  _stereoMeters(ctx, source, fftSize = 256) {
    const analyserL = ctx.createAnalyser();
    analyserL.fftSize = fftSize;
    const splitter = ctx.createChannelSplitter?.(2);
    if (!splitter?.connect || splitter.numberOfOutputs === 1) {
      source.connect(analyserL);
      return { analyserL, analyserR: analyserL };
    }
    const analyserR = ctx.createAnalyser();
    analyserR.fftSize = fftSize;
    source.connect(splitter);
    splitter.connect(analyserL, 0);
    splitter.connect(analyserR, 1);
    return { splitter, analyserL, analyserR };
  }

  setMasterGain(value) {
    this.masterVolume = Math.max(0, Math.min(1.25, Number(value) || 0));
    if (this.masterGain && this.ctx) {
      this.masterGain.gain.setTargetAtTime(this.masterVolume, this.ctx.currentTime, 0.015);
    }
  }

  getSampleRateKhz() {
    const sr = this.ctx?.sampleRate || 48000;
    return `${(sr / 1000).toFixed(sr % 1000 === 0 ? 0 : 1)} kHz`;
  }

  midiToFreq(midi) {
    return 440 * Math.pow(2, (midi - 69) / 12);
  }

  _effectiveMixGain(meta, anySolo) {
    if (!meta || meta.mute) return 0;
    if (anySolo && !meta.solo && !meta.soloPath && !meta.detectorFeed) return 0;
    return Math.max(0, Math.min(MAX_TRACK_GAIN, Number(meta.gain) || 0));
  }

  _syncAllStripMixers() {
    if (!this.ctx) return;
    const now = this.ctx.currentTime;
    let anySolo = false;
    for (const meta of this.trackMeta.values()) {
      if (meta.solo) {
        anySolo = true;
        break;
      }
    }
    const beatSec = 60 / Math.max(20, this.bpm);
    for (const [id, strip] of this.trackStrips) {
      const meta = this.trackMeta.get(id) || { gain: 0.8, pan: 0, mute: false, solo: false };
      const g = this._effectiveMixGain(meta, anySolo);
      strip.mixGain.gain.setTargetAtTime(g, now, 0.012);
      for (const send of strip.sends) {
        const targetMeta = this.trackMeta.get(send.target);
        const allowDetectorSend = Boolean(anySolo && !meta.soloPath && meta.detectorFeed && targetMeta?.detectorKey);
        if (send.pre) {
          send.node.gain.setTargetAtTime(meta.mute || (anySolo && !meta.soloPath && !allowDetectorSend) ? 0 : send.level, now, 0.012);
        } else if (anySolo && !meta.soloPath && meta.detectorFeed) {
          send.node.gain.setTargetAtTime(meta.mute || !allowDetectorSend ? 0 : send.level, now, 0.012);
        } else {
          send.node.gain.setTargetAtTime(send.level, now, 0.012);
        }
      }
      if (strip.panner) strip.panner.pan.setTargetAtTime(meta.pan, now, 0.015);
      if (strip.delayNodeL) strip.delayNodeL.delayTime.setTargetAtTime(Math.min(MAX_DELAY_SEC, beatSec * 0.75), now, 0.03);
      if (strip.delayNodeR) strip.delayNodeR.delayTime.setTargetAtTime(Math.min(MAX_DELAY_SEC, beatSec * 0.5), now, 0.03);
    }
  }

  get bpm() { return this.timeMap.bpm; }

  set bpm(value) {
    this.setBpm(value);
  }

  // Prepare the clock before indexing new clips. Install it only when the
  // new MIDI buckets and transport bounds are ready to schedule together.
  projectTimeMap({ bpm = this.bpm, tempo_map = this.timeMap.tempoMap, meter_map = this.timeMap.meterMap }) {
    const clamped = Math.max(20, Math.min(320, Math.round(Number(bpm) || 128)));
    const current = this.timeMap;
    if (clamped === current.bpm && JSON.stringify(tempo_map) === JSON.stringify(current.tempoMap)
      && JSON.stringify(meter_map) === JSON.stringify(current.meterMap)) return current;
    return new TimeMap(clamped, tempo_map, meter_map);
  }

  setBpm(bpm, tempoMap, meterMap) {
    this._setTimeMap(this.projectTimeMap({ bpm, tempo_map: tempoMap, meter_map: meterMap }));
  }

  _setTimeMap(clock) {
    if (clock === this.timeMap) return;
    const wasPlaying = this.playing;
    const resumeStep = wasPlaying ? Math.max(0, this.getFractionalStep()) : this.step;
    this.timeMap = clock;
    this._syncAllStripMixers();
    if (wasPlaying && this._getSchedule) {
      this._rescheduleFrom(resumeStep);
    }
  }

  updateLiveArrangement({ tracks, clips, automation, bpm, tempo_map, meter_map, timeMap }) {
    if (tracks) this.setTrackRacks(tracks);
    if (automation) this.setAutomationLanes(automation);
    const clock = timeMap || this.projectTimeMap({ bpm, tempo_map, meter_map });
    const clockChanged = clock !== this.timeMap;
    if (clockChanged) this._setTimeMap(clock);
    this._overlapPlan = null;
    if (!clips) return;
    const timing = JSON.stringify(clips.map(c => [
      c.id, c.track_id, c.audio_ref_id, c.start_tick, c.length_ticks, c.offset_ticks,
      c.loop_enabled, c.loop_length_ticks, c.reverse, c.muted, c.fade_in_ticks, c.fade_out_ticks, c.gain_db, c.fade_in_curve, c.fade_out_curve, c.warp,
    ]).sort(([a], [b]) => String(a).localeCompare(String(b))));
    const prints = JSON.stringify((tracks || []).filter(isFrozen).map(t => [t.id, t.frozen_audio_ref_id]));
    const printsChanged = this._prints !== undefined && prints !== this._prints;
    this._prints = prints;
    const changed = this._clipTiming !== undefined && timing !== this._clipTiming;
    this._clipTiming = timing;
    if (!clockChanged && (changed || printsChanged) && this.playing) this.resyncPlayingClips();
  }

  setTrackRacks(tracks) {
    const master = (tracks || []).find(track => track.id === 't-master');
    this.setTrackGain('t-master', master?.mute ? 0 : master?.gain ?? 1);
    this.setTrackPan('t-master', master?.pan ?? 0);
    const chain = master?.fx_chain || [];
    if (JSON.stringify(chain) !== JSON.stringify(this._masterChain)) {
      this._masterChain = chain;
      this._syncMasterRack();
    }
    tracks = (tracks || []).filter(track => track.id !== 't-master');
    const keepIds = new Set();
    const freezeChanged = (tracks || []).some(t => Boolean(this.trackMeta.get(t.id)?.frozen) !== isFrozen(t));
    this.chains = new Map();
    this.trackMeta = new Map();
    for (const track of tracks || []) {
      keepIds.add(track.id);
      this.trackMeta.set(track.id, {
        gain: Number.isFinite(track.gain) ? Math.max(0, Math.min(MAX_TRACK_GAIN, track.gain))
          : track.kind === 'bus' || track.kind === 'aux' ? 1 : 0.8,
        pan: Number.isFinite(track.pan) ? Math.max(-1, Math.min(1, track.pan)) : 0,
        mute: Boolean(track.mute),
        solo: Boolean(track.solo),
        frozen: isFrozen(track),
        sampler: track.kind === 'sampler',
        pads: track.kind === 'sampler' || (track.voice === 'drums' && (track.drum_pads || track.pads)?.length)
          ? new Map((track.drum_pads || track.pads || []).map(p => [p.note, p])) : null,
      });
    }
    const previousRoutes = this.routes;
    this.routes = this._planRoutes(tracks || []);
    for (const track of tracks || []) {
      const meta = this.trackMeta.get(track.id);
      let chain = Array.isArray(track.fx_chain) && !meta.frozen ? track.fx_chain : [];
      let post = [];
      let pro = null;
      if (meta.keySource) {
        const index = chain.findIndex(f => isCompressor(f) && f.enabled !== false);
        meta.duck = sidechainDuck(chain);
        if (chain[index]?.type === 'comp_pro') {
          pro = { params: meta.duck, source: this.trackMeta.get(meta.keySource)?.mute ? null : meta.keySource };
        }
        // The sidechain gain takes the place of the keyed compressor, between the inserts
        // before and after it. Empty entries keep the slot indices stable.
        if (index >= 0) {
          if (chain.some((fx, i) => i > index && fx && fx.enabled !== false)) {
            post = chain.map((fx, i) => i > index ? fx : null);
          }
          chain = chain.map((fx, i) => i < index ? fx : null);
        }
      }
      if (chain.length || meta.frozen) {
        this.chains.set(track.id, { chain, post, pro, key: meta.frozen ? 'frozen' : JSON.stringify([chain, post, pro]) });
      }
    }
    if (this._fftTap && !keepIds.has(this._fftTap.trackId)) this.releaseTrackFft();
    // Detach changed edges before connecting new ones (including reversed routes).
    const rewire = [];
    for (const [id, strip] of this.trackStrips) {
      if (!freezeChanged && JSON.stringify(previousRoutes.get(id)) === JSON.stringify(this.routes.get(id))) continue;
      strip.clearRoutes();
      if (keepIds.has(id)) rewire.push([id, strip]);
    }
    for (const [id, rack] of this.racks) {
      if (keepIds.has(id)) {
        this._routeRack(id, this.trackStrips.get(id));
        continue;
      }
      rack.dispose();
      this.racks.delete(id);
    }
    for (const [id, strip] of this.trackStrips) {
      if (keepIds.has(id)) continue;
      strip.dispose();
      this.trackStrips.delete(id);
    }
    for (const [id, strip] of rewire) this._connectRoutes(this.ctx, id, strip);
    this._syncAllStripMixers();
    if (this.ctx) {
      this._syncDuckers();
      this._updateSidechains();
    }
  }

  _planRoutes(tracks) {
    const routes = new Map(tracks.map(t => [t.id, { output: null, sends: [] }]));
    const edges = new Map(tracks.map(t => [t.id, []]));
    const incoming = new Map(tracks.map(t => [t.id, []]));
    function reachable(graph, start) {
      const seen = new Set([start]);
      for (const id of seen) for (const next of graph.get(id)) seen.add(next);
      return seen;
    }
    function link(id, target) {
      if (!edges.has(target) || reachable(edges, target).has(id)) return false;
      edges.get(id).push(target);
      incoming.get(target).push(id);
      return true;
    }
    // Main outputs take priority over sends. Invalid outputs fall back to master.
    for (const { id, output_bus_id: target } of tracks) {
      if (link(id, target)) routes.get(id).output = target;
    }
    for (const { id, sends } of tracks) {
      for (const send of Array.isArray(sends) ? sends : []) {
        const target = send?.bus_id ?? send?.target_bus_id ?? send?.aux_id ?? send?.target_id;
        const level = Number(send?.level ?? send?.gain ?? 1);
        if (send?.enabled === false || send?.mute || !Number.isFinite(level) || level <= 0 || !link(id, target)) continue;
        const pre = Boolean(send.pre_fader ?? send.pre ?? (send.mode === 'pre'));
        routes.get(id).sends.push({ target, level, pre });
      }
    }
    for (const { id, solo } of tracks) {
      if (!solo) continue;
      for (const graph of [incoming, edges]) {
        for (const peer of reachable(graph, id)) this.trackMeta.get(peer).soloPath = true;
      }
    }
    // Include all key dependencies before testing reachability so every
    // member of a cycle is rejected, independent of track order.
    for (const { id, sidechain_source_track_id: src } of tracks) {
      if (edges.has(src) && !this.trackMeta.get(id).frozen) edges.get(src).push(id);
    }
    for (const { id, sidechain_source_track_id: src } of tracks) {
      const meta = this.trackMeta.get(id);
      if (!meta.frozen && edges.has(src) && !reachable(edges, id).has(src)) meta.keySource = src;
    }
    // Keep upstream bus feeders alive for sidechain detectors when a keyed track is soloed,
    // without letting an un-soloed key bus or feeder leak to master.
    for (const { id } of tracks) {
      const meta = this.trackMeta.get(id);
      if (!meta?.soloPath || !meta.keySource) continue;
      const keyMeta = this.trackMeta.get(meta.keySource);
      if (!keyMeta || keyMeta.solo || keyMeta.soloPath) continue;
      keyMeta.detectorKey = true;
      for (const upstream of reachable(incoming, meta.keySource)) {
        if (upstream === meta.keySource) continue;
        const uMeta = this.trackMeta.get(upstream);
        const uRoute = routes.get(upstream);
        if (uMeta && !uMeta.soloPath && uRoute?.output) {
          uMeta.detectorFeed = true;
        }
      }
    }
    return routes;
  }

  _connectRoutes(ctx, id, strip) {
    const route = this.routes.get(id);
    const destination = target => this._ensureTrackStrip(ctx, target).input;
    if (!this.trackMeta.get(route?.output)?.frozen) {
      strip.output.connect(route?.output ? destination(route.output) : this.masterGain || ctx.destination);
    }
    for (const send of route?.sends || []) {
      if (this.trackMeta.get(send.target)?.frozen) continue;
      const node = ctx.createGain();
      const source = send.pre ? strip.autoGain : strip.output;
      const meta = this.trackMeta.get(id);
      const muted = meta?.mute || (!meta?.soloPath && Array.from(this.trackMeta.values()).some(t => t.solo));
      node.gain.value = send.pre && muted ? 0 : send.level;
      source.connect(node);
      node.connect(destination(send.target));
      strip.sends.push({ ...send, source, node });
    }
  }

  setTrackPan(trackId, pan) {
    const clamped = Math.max(-1, Math.min(1, Number(pan) || 0));
    if (trackId === 't-master') {
      this._masterMix.pan = clamped;
      if (this.masterPanner) this.masterPanner.pan.setTargetAtTime(clamped, this.ctx.currentTime, 0.015);
      return;
    }
    const meta = this.trackMeta.get(trackId) || { gain: 0.8, pan: 0, mute: false, solo: false };
    meta.pan = clamped;
    this.trackMeta.set(trackId, meta);
    const strip = this.trackStrips.get(trackId);
    if (strip?.panner && this.ctx) {
      strip.panner.pan.setTargetAtTime(clamped, this.ctx.currentTime, 0.015);
    }
  }

  setTrackGain(trackId, gain) {
    const clamped = Math.max(0, Math.min(MAX_TRACK_GAIN, Number(gain) || 0));
    if (trackId === 't-master') {
      this._masterMix.gain = clamped;
      if (this.masterTrackGain) this.masterTrackGain.gain.setTargetAtTime(clamped, this.ctx.currentTime, 0.015);
      return;
    }
    const meta = this.trackMeta.get(trackId) || { gain: 0.8, pan: 0, mute: false, solo: false };
    meta.gain = clamped;
    this.trackMeta.set(trackId, meta);
    this._syncAllStripMixers();
  }

  _ensureTrackStrip(ctx, trackId) {
    if (!trackId) return { input: this.masterGain || ctx.destination };
    let strip = this.trackStrips.get(trackId);
    if (!strip) {
      const input = ctx.createGain();
      // At 0 Hz and Nyquist these filters pass audio through untouched.
      const autoHp = ctx.createBiquadFilter();
      autoHp.type = 'highpass';
      autoHp.frequency.value = 0;
      autoHp.Q.value = linearQToDb(0.707);

      const autoLp = ctx.createBiquadFilter();
      autoLp.type = 'lowpass';
      autoLp.frequency.value = ctx.sampleRate / 2;
      autoLp.Q.value = linearQToDb(0.707);

      const dryBus = ctx.createGain();
      dryBus.gain.value = 1;

      const autoGain = ctx.createGain();
      autoGain.gain.value = 1;

      // Persistent track mixer gain (enforces live volume, mute & solo including true 0)
      const mixGain = ctx.createGain();
      let anySolo = false;
      for (const m of this.trackMeta.values()) {
        if (m.solo) {
          anySolo = true;
          break;
        }
      }
      const meta = this.trackMeta.get(trackId) || { gain: 0.8, pan: 0, mute: false, solo: false };
      mixGain.gain.value = this._effectiveMixGain(meta, anySolo);

      const panner = typeof ctx.createStereoPanner === 'function' ? ctx.createStereoPanner() : null;
      const output = ctx.createGain();

      const sidechainGain = ctx.createGain();
      sidechainGain.gain.value = 1;
      sidechainGain.connect(autoHp);
      autoHp.connect(autoLp);
      autoLp.connect(dryBus);
      dryBus.connect(autoGain);

      autoGain.connect(mixGain);
      if (panner) {
        // A mono input would switch the panner to a law that is 3 dB quieter at center.
        panner.channelCount = 2;
        panner.channelCountMode = 'explicit';
        panner.pan.value = meta.pan;
        mixGain.connect(panner);
      }
      const post = panner || mixGain;
      post.connect(output);
      const meters = this._stereoMeters(ctx, post);

      strip = {
        input,
        sidechainGain,
        autoHp,
        autoLp,
        dryBus,
        delaySend: null,
        delayNodeL: null,
        delayNodeR: null,
        delayFbL: null,
        delayFbR: null,
        delaySplitter: null,
        delayMerger: null,
        delayDampL: null,
        delayDampR: null,
        reverbSend: null,
        reverbConv: null,
        _autoActive: false,
        autoGain,
        mixGain,
        panner,
        output,
        ...meters,
        keyMeters: null,
        duck: null,
        sends: [],
        clearRoutes() {
          output.disconnect();
          for (const { source, node } of this.sends) {
            if (source !== output) source.disconnect(node);
            node.disconnect();
          }
          this.sends.length = 0;
        },
        dispose() {
          this.clearRoutes();
          for (const node of [
            input, sidechainGain, autoHp, autoLp, dryBus,
            this.delaySend, this.delayNodeL, this.delayNodeR,
            this.delayFbL, this.delayFbR, this.delayDampL, this.delayDampR,
            this.delaySplitter, this.delayMerger,
            this.reverbSend, this.reverbConv,
            autoGain, mixGain, panner, ...Object.values(meters),
            ...Object.values(this.keyMeters || {}), this.duck?.node,
          ]) {
            try { node?.disconnect(); } catch { /* ignore */ }
          }
          this.duck?.node.port.postMessage(null);
        },
      };
      this.trackStrips.set(trackId, strip);
      this._routeRack(trackId, strip);
      this._connectRoutes(ctx, trackId, strip);
    }
    return strip;
  }

  _ensureStripDelay(strip) {
    if (!this.ctx || !strip || strip.delaySend || typeof this.ctx.createDelay !== 'function') return;
    const ctx = this.ctx;
    const beatSec = 60 / Math.max(20, this.bpm);
    const delaySend = ctx.createGain();
    delaySend.gain.value = 0;
    const delayNodeL = ctx.createDelay(MAX_DELAY_SEC);
    const delayNodeR = ctx.createDelay(MAX_DELAY_SEC);
    delayNodeL.delayTime.value = Math.min(MAX_DELAY_SEC, beatSec * 0.75);
    delayNodeR.delayTime.value = Math.min(MAX_DELAY_SEC, beatSec * 0.5);
    const delayFbL = ctx.createGain();
    const delayFbR = ctx.createGain();
    delayFbL.gain.value = 0.44;
    delayFbR.gain.value = 0.44;
    const hasStereoRouting = typeof ctx.createChannelSplitter === 'function' && typeof ctx.createChannelMerger === 'function';
    const delaySplitter = hasStereoRouting ? ctx.createChannelSplitter(2) : null;
    const delayMerger = hasStereoRouting ? ctx.createChannelMerger(2) : null;
    const delayDampL = ctx.createBiquadFilter();
    const delayDampR = ctx.createBiquadFilter();
    for (const damp of [delayDampL, delayDampR]) {
      damp.type = 'lowpass';
      damp.frequency.value = 2600;
    }
    strip.autoLp.connect(delaySend);
    if (delaySplitter && delayMerger) {
      delaySend.connect(delaySplitter);
      delaySplitter.connect(delayNodeL, 0);
      delaySplitter.connect(delayNodeR, 1);
      delayNodeL.connect(delayDampL);
      delayNodeR.connect(delayDampR);
      delayDampL.connect(delayMerger, 0, 0);
      delayDampR.connect(delayMerger, 0, 1);
      delayDampL.connect(delayFbL).connect(delayNodeR);
      delayDampR.connect(delayFbR).connect(delayNodeL);
      delayMerger.connect(strip.autoGain);
    } else {
      delaySend.connect(delayNodeL);
      delaySend.connect(delayNodeR);
      delayNodeL.connect(delayDampL);
      delayNodeR.connect(delayDampR);
      delayDampL.connect(strip.autoGain);
      delayDampR.connect(strip.autoGain);
      delayDampL.connect(delayFbL).connect(delayNodeR);
      delayDampR.connect(delayFbR).connect(delayNodeL);
    }
    Object.assign(strip, { delaySend, delayNodeL, delayNodeR, delayFbL, delayFbR,
      delaySplitter, delayMerger, delayDampL, delayDampR });
  }

  _ensureStripReverb(strip) {
    if (!this.ctx || !strip || strip.reverbSend || typeof this.ctx.createConvolver !== 'function') return;
    const ctx = this.ctx;
    const reverbSend = ctx.createGain();
    reverbSend.gain.value = 0;
    const reverbConv = ctx.createConvolver();
    if (!this._reverbImpulse) this._reverbImpulse = createWarehouseImpulse(ctx);
    reverbConv.buffer = this._reverbImpulse;
    strip.autoLp.connect(reverbSend);
    reverbSend.connect(reverbConv);
    reverbConv.connect(strip.autoGain);
    Object.assign(strip, { reverbSend, reverbConv });
  }

  setAutomationLanes(lanes) {
    this.automationByTrack = new Map();
    for (const lane of lanes || []) {
      if (!lane || lane.enabled === false || !lane.track_id || !lane.param) continue;
      if (!Array.isArray(lane.points) || !lane.points.length) continue;
      let byParam = this.automationByTrack.get(lane.track_id);
      if (!byParam) {
        byParam = new Map();
        this.automationByTrack.set(lane.track_id, byParam);
      }
      byParam.set(lane.param, lane);
    }
    if (this.playing) this.applyAutomationAtStep(this.getFractionalStep(), null, false, true);
  }

  _evalAutomation(lane, tick, fallback, logScale = false) {
    if (!lane || !Array.isArray(lane.points) || !lane.points.length) return fallback;
    const pts = lane.points;
    if (tick <= pts[0].tick) return pts[0].value;
    if (tick >= pts[pts.length - 1].tick) return pts[pts.length - 1].value;
    let lo = 0;
    let hi = pts.length - 1;
    while (lo + 1 < hi) {
      const mid = (lo + hi) >> 1;
      if (pts[mid].tick <= tick) lo = mid;
      else hi = mid;
    }
    const p0 = pts[lo];
    const p1 = pts[lo + 1];
    if (!p1 || p1.tick <= p0.tick || p0.curve === 'step') return p0.value;
    const frac = Math.max(0, Math.min(1, (tick - p0.tick) / (p1.tick - p0.tick)));
    // "linear" sweeps a frequency evenly in pitch. "exp" holds back, then rushes to the target.
    if (p0.curve === 'exp') {
      const shaped = (Math.exp(3 * frac) - 1) / (Math.exp(3) - 1);
      return p0.value + (p1.value - p0.value) * shaped;
    }
    if (logScale && p0.value > 0 && p1.value > 0) {
      return p0.value * Math.pow(p1.value / p0.value, frac);
    }
    return p0.value + (p1.value - p0.value) * frac;
  }

  applyAutomationAtStep(step, when = null, immediate = false, refresh = false) {
    if (!this.ctx) return;
    const at = Number.isFinite(when) ? Math.max(this.ctx.currentTime, when) : this.ctx.currentTime;
    const tick = step * 120;
    const beatPhase = (step % 4) / 4;
    const beatSec = 60 / this.timeMap.bpmAtTick(tick);
    const maxFreq = Math.min(20000, this.ctx.sampleRate * 0.45);
    const setParam = (param, value, tau) => {
      if (refresh) param.cancelScheduledValues?.(at);
      if (immediate) {
        param.cancelScheduledValues?.(at);
        param.setValueAtTime(value, at);
      } else {
        param.setTargetAtTime(value, at, tau);
      }
    };
    for (const [trackId, strip] of this.trackStrips) {
      const lanes = this.automationByTrack.get(trackId);
      const hasLanes = Boolean(lanes && lanes.size);
      if (!hasLanes && !strip._autoActive && !immediate && !refresh) continue;
      const byParam = this.trackMeta.get(trackId)?.frozen ? null : lanes;
      const meta = this.trackMeta.get(trackId) || { gain: 0.8, pan: 0 };
      const hp = this._evalAutomation(byParam?.get('highpass_hz'), tick, 20, true);
      const lp = this._evalAutomation(byParam?.get('lowpass_hz'), tick, 20000, true);
      const lpq = this._evalAutomation(byParam?.get('lowpass_q'), tick, 0.707, false);
      const gainDb = this._evalAutomation(byParam?.get('gain_db'), tick, 0, false);
      const pan = this._evalAutomation(lanes?.get('pan'), tick, meta.pan, false);
      const scDepth = this._evalAutomation(byParam?.get('sidechain_depth'), tick, 0, false);
      const delayWet = this._evalAutomation(byParam?.get('delay_wet'), tick, 0, false);
      const reverbWet = this._evalAutomation(byParam?.get('reverb_wet'), tick, 0, false);

      // Match offline +12 dB cap (10^(12/20) ~= 3.981)
      const trim = Math.max(0, Math.min(4.0, Math.pow(10, gainDb / 20)));
      setParam(strip.autoHp.frequency, hp > 22 ? Math.min(maxFreq, hp) : 0, 0.015);
      setParam(strip.autoLp.frequency, lp < 19500 || lpq > 1 ? Math.max(20, Math.min(maxFreq, lp))
        : this.ctx.sampleRate / 2, 0.015);
      setParam(strip.autoLp.Q, linearQToDb(lpq), 0.015);
      if (scDepth > 0.001 && !immediate && !refresh) {
        // Draw this sixteenth of a beat, with the sharp attack as its own corner.
        const gain = strip.autoGain.gain;
        gain.setValueAtTime(trim * beatDuck(beatPhase, scDepth), at);
        for (const phase of beatPhase < 0.015 ? [0.015, 1 / 32, 1 / 16] : [beatPhase + 1 / 32, beatPhase + 1 / 16]) {
          gain.linearRampToValueAtTime(trim * beatDuck(phase % 1, scDepth), at + (phase - beatPhase) * beatSec);
        }
      } else {
        setParam(strip.autoGain.gain, trim * beatDuck(beatPhase, scDepth), 0.012);
      }
      if (delayWet > 0.001 || byParam?.has('delay_wet')) this._ensureStripDelay(strip);
      if (strip.delaySend) {
        setParam(strip.delaySend.gain, Math.max(0, Math.min(1, delayWet)), 0.018);
      }
      if (reverbWet > 0.001 || byParam?.has('reverb_wet')) this._ensureStripReverb(strip);
      if (strip.reverbSend) {
        const rev = Math.max(0, Math.min(1, reverbWet));
        setParam(strip.reverbSend.gain, rev * 0.55, 0.02);
        if (strip.dryBus) setParam(strip.dryBus.gain, 1 - 0.3 * rev, 0.02);
      }
      if (strip.panner) {
        setParam(strip.panner.pan, Math.max(-1, Math.min(1, pan)), 0.015);
      }
      strip._autoActive = hasLanes;
    }
  }

  clearAudioBuffers() {
    this._cacheGen += 1;
    this.audioBuffers.clear();
    this._transientRev = null;
    this._peakCache.clear();
    this._audioCacheBytes = 0;
    this._protectedAudioIds.clear();
    this._inFlightLoads.clear();
  }

  getWaveformPeaks(audioRefId, numBins = 512) {
    const entry = this.audioBuffers.get(audioRefId);
    const buf = entry?.buffer;
    if (!buf || !buf.length) return null;
    const bins = Math.max(32, Math.min(2048, Math.round(numBins)));
    const key = `${audioRefId}:${entry.sha256 || ''}:${bins}`;
    const cached = this._peakCache.get(key);
    if (cached) return cached;
    const ch0 = buf.getChannelData(0);
    const ch1 = buf.numberOfChannels > 1 ? buf.getChannelData(1) : ch0;
    const out = new Float32Array(bins);
    const n = buf.length;
    const step = n / bins;
    for (let i = 0; i < bins; i += 1) {
      const s0 = Math.floor(i * step);
      const s1 = Math.max(s0 + 1, Math.min(n, Math.floor((i + 1) * step)));
      const stride = Math.max(1, Math.floor((s1 - s0) / 32));
      let pk = 0;
      for (let j = s0; j < s1; j += stride) {
        const a = Math.abs(ch0[j]);
        const b = Math.abs(ch1[j]);
        const m = a > b ? a : b;
        if (m > pk) pk = m;
      }
      out[i] = pk;
    }
    if (this._peakCache.size > 160) this._peakCache.clear();
    this._peakCache.set(key, out);
    return out;
  }

  getTrackReductionDb(trackId) {
    const rack = this.racks.get(trackId);
    const inserts = rack && typeof rack.getReductionDb === 'function' ? rack.getReductionDb() : 0;
    const gain = this._duckGain(this.trackStrips.get(trackId));
    return inserts + (gain < 1 ? 20 * Math.log10(gain) : 0);
  }

  // The live gain of the sidechain stage, from the worklet or from our own last ramp.
  _duckGain(strip) {
    if (!strip) return 1;
    if (strip.duck) return strip.duck.gain;
    const ramp = strip.duckRamp;
    if (!ramp) return 1;
    return ramp.target + (ramp.from - ramp.target) * Math.exp(-Math.max(0, this.ctx.currentTime - ramp.at) / ramp.tau);
  }

  // 'preview' streams fast compressed audio, 'source' the original WAV. The caller reloads.
  setMonitorQuality(quality) {
    this._monitorQuality = quality === 'source' ? 'source' : 'preview';
    return this._monitorQuality;
  }

  getMonitorQuality() {
    return this._monitorQuality;
  }

  setLoopRegion(startStep, endStep) {
    const prevS = this.loopStartStep;
    const prevE = this.loopEndStep;
    const s = Math.max(0, Number(startStep) || 0);
    const e = Math.max(0, Number(endStep) || 0);
    if (e > s + 2) {
      this.loopStartStep = s;
      this.loopEndStep = e;
    } else {
      this.loopStartStep = 0;
      this.loopEndStep = 0;
    }
    if (this.playing && (prevS !== this.loopStartStep || prevE !== this.loopEndStep)) {
      this.resyncPlayingClips();
    }
  }

  _evictAudioCacheIfNeeded(incomingBytes, protectedIds = null) {
    if (this._audioCacheBytes + incomingBytes <= MAX_AUDIO_CACHE_BYTES) return true;
    const entries = Array.from(this.audioBuffers.entries()).sort((a, b) => a[1].lastUsed - b[1].lastUsed);
    for (const [id, entry] of entries) {
      if (this._audioCacheBytes + incomingBytes <= MAX_AUDIO_CACHE_BYTES) break;
      if (protectedIds && protectedIds.has(id)) continue;
      this.audioBuffers.delete(id);
      this._audioCacheBytes = Math.max(0, this._audioCacheBytes - entry.bytes);
    }
    return (this._audioCacheBytes + incomingBytes) <= MAX_AUDIO_CACHE_BYTES;
  }

  async loadAudioBuffer(audioRef, readChunkFn, protectedIds = null) {
    if (!audioRef?.id) return null;
    if (protectedIds) {
      this._protectedAudioIds = new Set(protectedIds);
    }
    const myCacheGen = this._cacheGen;
    const sha = audioRef.sha256 || '';
    const quality = this._monitorQuality;
    const targetKey = `${myCacheGen}:${sha}:${quality}`;
    this._latestAudioKey.set(audioRef.id, targetKey);
    const cached = this.audioBuffers.get(audioRef.id);
    if (cached && cached.sha256 === sha && (cached.quality ?? quality) === quality) {
      cached.lastUsed = performance.now();
      return cached.buffer;
    }
    const flightKey = `${myCacheGen}:${audioRef.id}:${sha}:${quality}`;
    if (this._inFlightLoads.has(flightKey)) {
      return this._inFlightLoads.get(flightKey);
    }
    const task = (async () => {
      const ctx = this.ensureCtx();
      let offset = 0;
      let expectedTotal = null;
      let merged = null;
      const fallbackChunks = [];
      let received = 0;
      while (true) {
        const page = await readChunkFn(audioRef.id, offset);
        if (!page || typeof page.base64 !== 'string') {
          throw new Error(`Invalid audio chunk for ${audioRef.name || audioRef.id}`);
        }
        if (expectedTotal === null && Number.isFinite(page.total_bytes) && page.total_bytes > 0) {
          expectedTotal = page.total_bytes;
          merged = new Uint8Array(expectedTotal);
        }
        const bin = atob(page.base64);
        const chunkLen = bin.length;
        if (merged) {
          if (offset + chunkLen > merged.byteLength) {
            throw new Error(`Audio chunk overflow for ${audioRef.name || audioRef.id}`);
          }
          for (let i = 0; i < chunkLen; i += 1) merged[offset + i] = bin.charCodeAt(i);
        } else {
          const raw = new Uint8Array(chunkLen);
          for (let i = 0; i < chunkLen; i += 1) raw[i] = bin.charCodeAt(i);
          fallbackChunks.push(raw);
        }
        received += chunkLen;
        if (page.done) break;
        if (!(page.next_offset > offset)) {
          throw new Error(`Audio read stalled for ${audioRef.name || audioRef.id}`);
        }
        offset = page.next_offset;
      }
      if (!merged) {
        merged = new Uint8Array(received);
        let pos = 0;
        for (const chunk of fallbackChunks) {
          merged.set(chunk, pos);
          pos += chunk.byteLength;
        }
      } else if (expectedTotal !== null && received !== expectedTotal) {
        throw new Error(`Truncated audio read for ${audioRef.name || audioRef.id} (${received}/${expectedTotal} bytes)`);
      }

      const decoded = await ctx.decodeAudioData(merged.buffer);
      // Do NOT repopulate cache if clearAudioBuffers() ran or a newer ref version superseded this decode!
      if (myCacheGen !== this._cacheGen || this._latestAudioKey.get(audioRef.id) !== targetKey) {
        return decoded;
      }
      const bytes = bufferByteSize(decoded);
      const current = this.audioBuffers.get(audioRef.id);
      if (current) {
        this._audioCacheBytes = Math.max(0, this._audioCacheBytes - current.bytes);
        this.audioBuffers.delete(audioRef.id);
      }
      const fits = this._evictAudioCacheIfNeeded(bytes, protectedIds);
      if (!fits) {
        throw new Error(
          `Audio sample "${audioRef.name || audioRef.id}" exceeds the ${Math.round(MAX_AUDIO_CACHE_BYTES / (1024 * 1024))} MiB browser sample cache budget`,
        );
      }
      this.audioBuffers.set(audioRef.id, {
        sha256: sha,
        quality,
        buffer: decoded,
        playbackGain: Number.isFinite(audioRef.playback_gain) ? audioRef.playback_gain : 1,
        revBuffer: null,
        bytes,
        lastUsed: performance.now(),
      });
      this._audioCacheBytes += bytes;
      return decoded;
    })();
    this._inFlightLoads.set(flightKey, task);
    try {
      return await task;
    } finally {
      this._inFlightLoads.delete(flightKey);
    }
  }

  _getBufferForClip(audioRefId, reverse = false) {
    const entry = this.audioBuffers.get(audioRefId);
    if (!entry?.buffer) return null;
    entry.lastUsed = performance.now();
    if (!reverse) return entry.buffer;
    if (!entry.revBuffer && this.ctx) {
      const transient = this._transientRev;
      if (transient?.audioRefId === audioRefId && transient.sha256 === entry.sha256) {
        return transient.buffer;
      }
      const extra = bufferByteSize(entry.buffer);
      const protectedIds = new Set(this._protectedAudioIds);
      protectedIds.add(audioRefId);
      const fits = this._evictAudioCacheIfNeeded(extra, protectedIds);
      const rev = createReversedBuffer(this.ctx, entry.buffer);
      if (fits) {
        entry.revBuffer = rev;
        entry.bytes += extra;
        this._audioCacheBytes += extra;
      } else {
        // Keep just one overflow variant across scheduler ticks.
        this._transientRev = { audioRefId, sha256: entry.sha256, buffer: rev };
        return rev;
      }
    }
    return entry.revBuffer || entry.buffer;
  }

  _trackMidiVoice(sources, allNodes) {
    const entry = { sources, nodes: allNodes };
    this.activeMidiNodes.add(entry);
    const primary = sources[0];
    if (primary) {
      primary.onended = () => {
        this.activeMidiNodes.delete(entry);
        for (const n of allNodes) {
          try { n.disconnect(); } catch { /* ignore */ }
        }
      };
    }
    return entry;
  }

  _voiceBus(kind, trackId) {
    const output = this.trackOutput(this.ctx, trackId);
    const buses = this._voiceBuses[kind];
    if (!buses.has(output)) {
      const bus = this.ctx.createGain();
      bus.connect(output);
      buses.set(output, bus);
    }
    return buses.get(output);
  }

  // Fade out everything scheduled so far. New voices get new buses, so they can start
  // while the old ones are still fading.
  _releaseVoices(kind, entries, fadeSec) {
    const buses = [...this._voiceBuses[kind].values()];
    this._voiceBuses[kind] = new Map();
    const now = this.ctx?.currentTime ?? 0;
    for (const { gain } of buses) {
      gain.setValueAtTime(1, now);
      gain.linearRampToValueAtTime(0, now + fadeSec);
    }
    for (const entry of entries) {
      // The ended handler of each source disconnects its nodes.
      for (const source of entry.sources) {
        try { source.stop(now + fadeSec); } catch { /* ignore */ }
      }
    }
    entries.clear();
    if (buses.length) setTimeout(() => { for (const bus of buses) bus.disconnect(); }, 200);
  }

  _stopMidiNodes(fadeSec = STOP_FADE_SEC) {
    this._padRounds.clear();
    this._releaseVoices('midi', this.activeMidiNodes, fadeSec);
  }

  resyncPlayingClips() {
    if (!this.playing || !this.ctx || !this._getSchedule) return;
    const curStep = Math.max(0, this.getFractionalStep());
    this._rescheduleFrom(curStep);
  }

  _stopAudioClips(fadeSec = STOP_FADE_SEC) {
    this._printEpochs.clear();
    // Fading sources still end later. They must not clear keys of the next generation.
    this._scheduledAudioKeys = new Set();
    this._releaseVoices('audio', this.activeSources, fadeSec);
  }

  _scheduleAudioWindow(clips, tracks, windowStartSec, windowEndSec, timelineToAudioFn, { wholeClips = false } = {}) {
    if (!this.ctx || !Array.isArray(clips) || windowEndSec <= windowStartSec) return;
    const clock = this.timeMap;
    const epochEndSec = clock.tickToSeconds(this._effectiveLoopBounds().end * 120);
    const clampedEndSec = Math.min(windowEndSec, epochEndSec);
    if (clampedEndSec <= windowStartSec) return;
    const endLimitSec = wholeClips ? epochEndSec : clampedEndSec;

    const trackMap = new Map((tracks || []).map((t) => [t.id, t]));
    const maxFreq = Math.min(20000, this.ctx.sampleRate * 0.45);

    if (this._overlapPlan?.clips !== clips || this._overlapPlan.clock !== clock) {
      this._overlapPlan = overlapPlan(clips, this.ctx.sampleRate, clock);
    }
    for (const tr of trackMap.values()) {
      if (!isFrozen(tr) || this._printEpochs.get(tr.id) === this._clipLoopEpoch) continue;
      const entry = this.audioBuffers.get(tr.frozen_audio_ref_id);
      if (!entry?.buffer) continue;
      const when = timelineToAudioFn(windowStartSec);
      const offset = windowStartSec + Math.max(0, this.ctx.currentTime - when);
      const duration = Math.min(entry.buffer.duration, epochEndSec) - offset;
      if (duration <= 0) continue;
      const src = this.ctx.createBufferSource();
      const trim = this.ctx.createGain();
      src.buffer = entry.buffer;
      trim.gain.value = entry.playbackGain ?? 1;
      src.connect(trim).connect(this._voiceBus('audio', tr.id));
      const source = { sources: [src], nodes: [src, trim] };
      src.onended = () => {
        this.activeSources.delete(source);
        src.disconnect();
        trim.disconnect();
      };
      src.start(Math.max(when, this.ctx.currentTime), offset, duration);
      this.activeSources.add(source);
      this._printEpochs.set(tr.id, this._clipLoopEpoch);
    }

    for (let clipIdx = 0; clipIdx < clips.length; clipIdx += 1) {
      const clip = clips[clipIdx];
      if (!clip?.audio_ref_id || clip.muted) continue;
      const tr = trackMap.get(clip.track_id);
      if (!tr || isFrozen(tr)) continue;
      const startTick = Number(clip.start_tick) || 0;
      const lengthTicks = Number(clip.length_ticks) || 0;
      const cStartSec = clock.tickToSeconds(startTick);
      const cLenSec = clock.duration(startTick, lengthTicks);
      const cEndWindow = Math.min(clampedEndSec, cStartSec + cLenSec);
      if (cEndWindow <= windowStartSec || cStartSec >= clampedEndSec) continue;
      const cEndFull = Math.min(endLimitSec, cStartSec + cLenSec);

      const buf = this._getBufferForClip(clip.audio_ref_id, Boolean(clip.reverse));
      if (!buf || buf.duration <= 0) continue;
      const loopEnabled = Boolean(clip.loop_enabled);
      const offsetTicks = Number(clip.offset_ticks) || 0;
      const origin = startTick - offsetTicks;
      const loopTicks = Number(clip.loop_length_ticks) || 0;
      const loopPeriodSec = loopTicks > 0 ? clock.duration(origin, loopTicks) : buf.duration;
      const clipOffsetSec = clock.duration(origin, offsetTicks);
      const overlap = this._overlapPlan.windows.get(clip);
      const fadeOut = Number(clip.fade_out_ticks) || 0;
      const fiSec = overlap?.fadeIn === false ? 0 : Math.min(cLenSec / 2, clock.duration(startTick, Number(clip.fade_in_ticks) || 0));
      const foSec = overlap?.fadeOut === false ? 0 : Math.min(cLenSec / 2, clock.duration(startTick + lengthTicks - fadeOut, fadeOut));
      const clipLinGain = Math.pow(10, (Number(clip.gain_db) || 0) / 20)
        * (this.audioBuffers.get(clip.audio_ref_id)?.playbackGain ?? 1);
      const clipKey = clip.id || `idx:${clipIdx}`;
      const scheduledKeys = this._scheduledAudioKeys;

      const spawnSegment = (segStartSec, segEndSec, bufOffsetSec, { nativeLoopEnd = 0, rate = 1, key = null } = {}) => {
        const span = segEndSec - segStartSec;
        const maxPlayable = nativeLoopEnd > 0 ? span : Math.min(span, (buf.duration - bufOffsetSec) / rate);
        const when = timelineToAudioFn(segStartSec);
        if (maxPlayable < 1e-9 || when + maxPlayable <= this.ctx.currentTime) return false;

        const outNode = this._voiceBus('audio', tr.id);
        const src = this.ctx.createBufferSource();
        src.buffer = buf;
        if (nativeLoopEnd > 0) {
          src.loop = true;
          src.loopStart = 0;
          src.loopEnd = nativeLoopEnd;
        }
        if (rate !== 1) src.playbackRate.value = rate;

        const nodes = [src];
        let head = src;
        if (Number.isFinite(clip.hp_hz) && clip.hp_hz > 20.5) {
          const hp = this.ctx.createBiquadFilter();
          hp.type = 'highpass';
          hp.frequency.value = Math.max(20, Math.min(maxFreq, clip.hp_hz));
          hp.Q.value = linearQToDb(0.707);
          head.connect(hp);
          head = hp;
          nodes.push(hp);
        }
        if (Number.isFinite(clip.lp_hz) && clip.lp_hz < 19950) {
          const lp = this.ctx.createBiquadFilter();
          lp.type = 'lowpass';
          lp.frequency.value = Math.max(20, Math.min(maxFreq, clip.lp_hz));
          lp.Q.value = linearQToDb(0.707);
          head.connect(lp);
          head = lp;
          nodes.push(lp);
        }

        const clipGain = this.ctx.createGain();
        nodes.push(clipGain);
        const relStart = segStartSec - cStartSec;
        const relEnd = relStart + maxPlayable;
        const foStartRel = cLenSec - foSec;
        const fadeAt = (rel) => {
          const fiM = fiSec > 0 ? Math.min(1, Math.max(0, rel / fiSec)) : 1;
          const foM = foSec > 0 ? Math.min(1, Math.max(0, (cLenSec - rel) / foSec)) : 1;
          return Math.max(0.0001, clipLinGain * fadeCurveValue(fiM, clip.fade_in_curve) * fadeCurveValue(foM, clip.fade_out_curve));
        };
        const safeWhen = Math.max(this.ctx.currentTime, when);
        const late = safeWhen - when;
        if (late >= maxPlayable) {
          for (const node of nodes) node.disconnect();
          return false;
        }
        const effRelStart = relStart + late;
        clipGain.gain.setValueAtTime(fadeAt(effRelStart), safeWhen);
        const breakpoints = [];
        if (fiSec > 0 && fiSec > effRelStart && fiSec < relEnd) breakpoints.push(fiSec);
        if (foSec > 0 && foStartRel > effRelStart && foStartRel < relEnd) breakpoints.push(foStartRel);
        for (const [curve, start, length] of [[clip.fade_in_curve, 0, fiSec], [clip.fade_out_curve, foStartRel, foSec]]) {
          if (!curve || !length) continue;
          for (let i = 1; i < 16; i++) {
            const point = start + length * i / 16;
            if (point > effRelStart && point < relEnd) breakpoints.push(point);
          }
        }
        breakpoints.sort((a, b) => a - b);
        for (const bp of breakpoints) {
          clipGain.gain.linearRampToValueAtTime(fadeAt(bp), safeWhen + (bp - effRelStart));
        }
        if ((fiSec > 0 && effRelStart < fiSec) || (foSec > 0 && relEnd > foStartRel)) {
          clipGain.gain.linearRampToValueAtTime(fadeAt(relEnd), safeWhen + (maxPlayable - late));
        }

        head = scheduleCrossfade(this.ctx, nodes, head, overlap?.list,
          segStartSec + late, maxPlayable - late, safeWhen);
        head.connect(clipGain).connect(outNode);
        const entry = { sources: [src], nodes };
        src.onended = () => {
          this.activeSources.delete(entry);
          if (key) scheduledKeys.delete(key);
          for (const n of nodes) {
            try { n.disconnect(); } catch { /* ignore */ }
          }
        };
        const startOffset = nativeLoopEnd > 0
          ? (((bufOffsetSec + late) * rate) % nativeLoopEnd + nativeLoopEnd) % nativeLoopEnd
          : (bufOffsetSec + late * rate);
        // start() counts its duration in buffer time, before the playback rate.
        src.start(safeWhen, startOffset, (maxPlayable - late) * rate);
        this.activeSources.add(entry);
        return true;
      };

      // Schedule full continuous clip/loop spans ONCE per epoch in live playback
      // so audio never chops into 40 ms scheduler-window fragments.
      let start = Math.max(cStartSec, windowStartSec);
      const offset = clipOffsetSec + (start - cStartSec);
      if (!loopEnabled) {
        const warp = clip.warp?.enabled ? clip.warp : null;
        const speed = 1 / Math.max(0.05, Number(warp?.time_ratio) || 1);
        const markers = warp?.markers?.filter(marker => Number.isFinite(marker.src_s) && Number.isFinite(marker.dst_s));
        if (markers?.length >= 2) {
          const points = [...markers].sort((a, b) => a.dst_s - b.dst_s);
          if (points[0].dst_s > 0) points.unshift({ dst_s: 0, src_s: 0 });
          const last = points.at(-1);
          if (last.dst_s < buf.duration / speed) points.push({ dst_s: buf.duration / speed, src_s: buf.duration });
          for (let index = 1; index < points.length; index++) {
            const a = points[index - 1], b = points[index];
            const rate = (b.src_s - a.src_s) / (b.dst_s - a.dst_s);
            if (!(rate > 0)) continue;
            const segStart = Math.max(start, cStartSec + a.dst_s - clipOffsetSec);
            const segEnd = Math.min(wholeClips ? cEndFull : cEndWindow, cStartSec + b.dst_s - clipOffsetSec);
            if (segEnd <= segStart || segStart >= cEndWindow) continue;
            const key = wholeClips ? `${this._clipLoopEpoch}:${clipKey}:warp${index}` : null;
            if (key && this._scheduledAudioKeys.has(key)) continue;
            const sourceOffset = a.src_s + (segStart - cStartSec + clipOffsetSec - a.dst_s) * rate;
            if (spawnSegment(segStart, segEnd, sourceOffset, { rate, key }) && key) this._scheduledAudioKeys.add(key);
          }
          continue;
        }
        if (wholeClips) {
          const key = `${this._clipLoopEpoch}:${clipKey}:once`;
          if (this._scheduledAudioKeys.has(key)) continue;
          if (spawnSegment(start, cEndFull, offset * speed, { key, rate: speed })) this._scheduledAudioKeys.add(key);
        } else {
          spawnSegment(start, cEndWindow, offset * speed, { rate: speed });
        }
        continue;
      }

      // Native Web Audio loops have a fixed period. With tempo changes each
      // source iteration starts at its own mapped tick, including after a seek.
      const mappedLoop = !clock.constant && loopTicks > 0;
      const canNativeLoop = wholeClips && !mappedLoop && loopPeriodSec > 0.01
        && loopPeriodSec <= buf.duration + Math.max(0.0002, 0.5 / (clock.bpmAtTick(0) * 8));
      if (canNativeLoop) {
        const key = `${this._clipLoopEpoch}:${clipKey}:loop`;
        if (this._scheduledAudioKeys.has(key)) continue;
        const loopEnd = Math.min(buf.duration, loopPeriodSec);
        const phase = ((offset % loopPeriodSec) + loopPeriodSec) % loopPeriodSec;
        // A bar is rarely a whole number of samples. Play a buffer that is a fraction short
        // that much slower, so a thousand repeats still land on the grid.
        if (spawnSegment(start, cEndFull, phase, { nativeLoopEnd: loopEnd, rate: loopEnd / loopPeriodSec, key })) {
          this._scheduledAudioKeys.add(key);
        }
        continue;
      }

      let phase = ((offset % loopPeriodSec) + loopPeriodSec) % loopPeriodSec;
      let iter = Math.floor((offset + 1e-9) / loopPeriodSec);
      if (mappedLoop) {
        iter = Math.floor((clock.secondsToTick(start) - origin) / loopTicks + 1e-9);
        phase = Math.max(0, start - clock.tickToSeconds(origin + iter * loopTicks));
      }
      while (start < cEndWindow) {
        const iterEnd = Math.min(cEndFull, mappedLoop
          ? clock.tickToSeconds(origin + (iter + 1) * loopTicks) : start + (loopPeriodSec - phase));
        if (iterEnd <= start) break;
        const end = wholeClips ? iterEnd : Math.min(cEndWindow, iterEnd);
        if (end > start) {
          if (wholeClips) {
            const key = `${this._clipLoopEpoch}:${clipKey}:i${iter}`;
            if (!this._scheduledAudioKeys.has(key) && spawnSegment(start, end, phase, { key })) {
              this._scheduledAudioKeys.add(key);
            }
          } else {
            spawnSegment(start, end, phase);
          }
        }
        start = iterEnd;
        phase = 0;
        iter += 1;
      }
    }
  }

  // All voices feed a permanent strip input. Crossfade only the insert path
  // so a rack change never disconnects an already sounding source.
  _routeRack(trackId, strip) {
    const config = this.chains.get(trackId);
    const previous = this.racks.get(trackId);
    const key = config?.pro && this._duckerReady ? config.key + ':worklet' : config?.key;
    if (previous && previous.key === key) return;
    const ctx = this.ctx;
    const stage = (chain, source, target, level, processor = null) => {
      const fade = ctx.createGain();
      const rack = buildRack(ctx, chain, processor || fade, { bpm: this.bpm });
      processor?.connect(fade);
      fade.gain.value = level;
      source.connect(rack.input);
      fade.connect(target);
      return {
        fade, rack,
        dispose() {
          try { source.disconnect(rack.input); } catch { /* strip already disposed */ }
          rack.dispose();
          processor?.disconnect();
          fade.disconnect();
        },
      };
    };
    const level = previous ? 0 : 1;
    const { sidechainGain, autoHp, autoGain } = strip;
    // Unlike classic gain-only ducking, pro needs both the stereo program and
    // the detector signal for lookahead, parallel mix and FET coloration.
    let processor, keySource, detector, reduction = 1;
    if (config?.pro) {
      const { params, source } = config.pro;
      if (this._duckerReady) {
        processor = new AudioWorkletNode(ctx, 'rocko-comp-pro', {
          numberOfInputs: 2, numberOfOutputs: 1, outputChannelCount: [2], processorOptions: params,
        });
        processor.port.onmessage = ({ data }) => { reduction = data; };
        if (source) {
          keySource = this._ensureTrackStrip(ctx, source).autoGain;
          keySource.connect(processor, 0, 1);
        }
      } else {
        detector = new KeyedCompressor(ctx.sampleRate, params);
        if (detector.look && ctx.createDelay) {
          processor = ctx.createDelay(0.01);
          processor.delayTime.value = detector.look / ctx.sampleRate;
        }
      }
    }
    const pre = stage(config?.chain || [], strip.input,
      this.trackMeta.get(trackId)?.frozen ? autoGain : sidechainGain, level, processor);
    const stages = [pre];
    if (config?.post?.length && !strip.split) {
      // Hand the direct link over to a stage that can fade, without a gap.
      sidechainGain.disconnect(autoHp);
      strip.split = true;
      previous?.stages.push(stage([], sidechainGain, autoHp, 1));
    }
    if (strip.split) stages.push(stage(config?.post || [], sidechainGain, autoHp, level));
    const racks = stages.map(({ rack }) => rack);
    const withEq = racks.filter(rack => rack.eqSlots.size);
    this.racks.set(trackId, {
      key, fade: pre.fade, stages, detector, proWorklet: Boolean(processor?.port),
      getReductionDb: () => racks.reduce((db, rack) => db + rack.getReductionDb(), 20 * Math.log10(reduction)),
      eqSlots: new Map(racks.flatMap(rack => [...rack.eqSlots])),
      eqInput: (withEq[0] || pre.rack).eqInput,
      eqOutput: (withEq.at(-1) || racks.at(-1)).eqOutput,
      getEqFrequencyResponse(freqs, slot) {
        const owner = racks.find(rack => rack.eqSlots.has(slot));
        if (owner || withEq.length < 2) return (owner || withEq[0] || pre.rack).getEqFrequencyResponse(freqs, slot);
        const [first, second] = withEq.map(rack => rack.getEqFrequencyResponse(freqs));
        return first && second ? first.map((db, i) => db + second[i]) : null;
      },
      dispose() {
        try { keySource?.disconnect(processor); } catch { /* key strip already disposed */ }
        processor?.port?.postMessage(null);
        for (const { dispose } of stages) dispose();
      },
    });
    if (previous) {
      const now = ctx.currentTime;
      for (const { fade } of previous.stages) fade.gain.setTargetAtTime(0, now, 0.008);
      for (const { fade } of stages) fade.gain.setTargetAtTime(1, now, 0.008);
      setTimeout(() => previous.dispose(), 100);
    }
  }

  trackOutput(ctx, trackId) {
    return this._ensureTrackStrip(ctx, trackId).input;
  }

  getEqFrequencyResponse(trackId, freqs, slot, preview = null) {
    if (this.ctx && trackId) this._ensureTrackStrip(this.ctx, trackId);
    // Preview with isolated biquads, without rebuilding the live insert path per pointer event.
    if (preview && this.ctx) {
      if (!this._previewEq) this._previewEq = buildRack(this.ctx, [{ type: 'eq3' }], this.ctx.createGain());
      const [low, mid, high] = this._previewEq.eqFilters;
      for (const [band, node] of [['low', low], ['mid', mid], ['high', high]]) {
        node.frequency.value = Math.min(this.ctx.sampleRate * 0.45, preview[band + '_freq']);
        node.gain.value = preview[band + '_gain'];
      }
      mid.Q.value = preview.mid_q;
      return this._previewEq.getEqFrequencyResponse(freqs);
    }
    return this.racks.get(trackId)?.getEqFrequencyResponse(freqs, slot) ?? null;
  }

  releaseTrackFft() {
    if (!this._fftTap) return;
    const { source, analyser } = this._fftTap;
    try { source.disconnect(analyser); } catch { /* old rack disposed */ }
    analyser.disconnect();
    this._fftTap = null;
  }

  getTrackFftSpectrum(trackId, outUint8Array, position = 'post', slot) {
    if (!this.ctx || !trackId) return false;
    this._ensureTrackStrip(this.ctx, trackId);
    const rack = this.racks.get(trackId);
    const band = rack.eqSlots.get(slot);
    const source = position === 'pre' ? band?.input || rack.eqInput : band?.output || rack.eqOutput;
    if (this._fftTap?.source !== source) {
      this.releaseTrackFft();
      const analyser = this.ctx.createAnalyser();
      if (!analyser.getByteFrequencyData) return false;
      analyser.fftSize = 1024;
      analyser.smoothingTimeConstant = 0.78;
      source.connect(analyser);
      this._fftTap = { source, analyser, trackId };
    }
    this._fftTap.analyser.getByteFrequencyData(outUint8Array);
    return true;
  }

  _padSample(trackId, pad, velocity, fallback) {
    const matches = (pad.velocity_layers || pad.layers || [])
      .filter(layer => velocity >= (layer.min_vel ?? layer.vel_min ?? 1) && velocity <= (layer.max_vel ?? layer.vel_max ?? 127))
      .flatMap(padSamples);
    const samples = matches.length ? matches : padSamples(pad);
    if (samples.length < 2) return samples[0] ?? fallback;
    const key = JSON.stringify([trackId, pad.note, samples]);
    const index = this._padRounds.get(key) || 0;
    this._padRounds.set(key, (index + 1) % samples.length);
    return samples[index];
  }

  triggerSamplerPad(trackId, padNote, audioRefId, velocity = 100, when = null, seedTime = null, durationSec = 0.25) {
    if (velocity <= 0) return;
    const pads = this.trackMeta.get(trackId)?.pads;
    const pad = pads?.get(padNote) || (pads && [...pads.values()].filter(p => p.chromatic)
      .sort((a, b) => Math.abs(a.note - padNote) - Math.abs(b.note - padNote))[0]) || {};
    const gain = Math.min(4, Number.isFinite(pad.gain_db) ? 10 ** (pad.gain_db / 20) : pad.gain ?? 1);
    if (!(gain > 0)) return;
    const ctx = this.ensureCtx();
    const now = Math.max(ctx.currentTime, when ?? 0);
    audioRefId = this._padSample(trackId, pad, velocity, audioRefId);
    if (!audioRefId && (pad.velocity_layers || pad.layers)?.length) return;
    const buffer = audioRefId && this._getBufferForClip(audioRefId);
    const offset = Math.max(0, pad.trim_start_s ?? pad.start_s ?? 0);
    const limit = Math.min(buffer?.duration ?? Infinity, pad.trim_end_s ?? pad.end_s ?? Infinity);
    if (buffer && limit <= offset) return;
    const output = this._voiceBus('midi', trackId);
    const level = Math.min(127, velocity) / 127 * gain;
    const panner = pad?.pan ? ctx.createStereoPanner?.() : null;
    if (panner) {
      panner.pan.value = Math.max(-1, Math.min(1, pad.pan));
      panner.connect(output);
    }
    if (!buffer) return this._playDrum(ctx, now, padNote, level * 0.36, panner || output, true, seedTime ?? now);
    const src = ctx.createBufferSource();
    src.buffer = buffer;
    const semitones = (pad.pitch_semitones ?? 0) + padNote - (pad.note ?? padNote);
    const rate = Math.pow(2, semitones / 12);
    if (src.playbackRate) src.playbackRate.value = rate;
    const gated = (pad.play_mode ?? (pad.release_s != null || pad.chromatic ? 'gate' : 'one_shot')) === 'gate';
    const gate = gated ? Math.max(0, durationSec) : Infinity;
    const duration = Math.min(limit - offset, (gate + (pad.release_s ?? 0.05)) * rate);
    const amp = ctx.createGain();
    const release = samplerEnvelope(amp.gain, level * (this.audioBuffers.get(audioRefId)?.playbackGain ?? 1), pad, now, gate);
    const nodes = [src];
    if (pad.filter_hz > 0 && pad.filter_hz < 19500) {
      const filter = ctx.createBiquadFilter();
      filter.type = 'lowpass';
      filter.frequency.value = Math.min(pad.filter_hz, ctx.sampleRate / 2);
      filter.Q.value = linearQToDb(pad.filter_q ?? 0.707);
      nodes.push(filter);
    }
    nodes.push(amp);
    const voice = this._trackMidiVoice([src], nodes);
    let stopAt = now + duration / rate;
    const stopEarly = time => {
      if (time >= stopAt) return;
      stopAt = time;
      src.stop(time);
    };
    let nextChoke = Infinity;
    if (pad.choke_group > 0) {
      // A separate fade keeps the scheduled ADSR intact. Anticipate a scheduled
      // hit by 3 ms, or begin fading immediately on a live hit.
      const fade = ctx.createGain();
      nodes.push(fade);
      const group = pad.choke_group;
      const choke = time => {
        const start = Math.max(ctx.currentTime, time - 0.003);
        if (start >= stopAt) return;
        fade.gain.cancelScheduledValues?.(start);
        fade.gain.setValueAtTime(1, start);
        fade.gain.linearRampToValueAtTime(0, start + 0.003);
        stopEarly(start + 0.003);
      };
      for (const other of this.activeMidiNodes) {
        if (other.trackId !== trackId || other.group !== group) continue;
        if (other.when <= now) other.choke(now);
        else nextChoke = Math.min(nextChoke, other.when);
      }
      Object.assign(voice, { trackId, group, when: now, choke });
    }
    if (panner) nodes.push(panner);
    for (let i = 1; i < nodes.length; i++) nodes[i - 1].connect(nodes[i]);
    if (!panner) nodes.at(-1).connect(output);
    src.start(now, offset, duration);
    if (Number.isFinite(nextChoke)) voice.choke(nextChoke);
    if (gate < (limit - offset) / rate) release(gate);
    if (gated && !Number.isFinite(gate)) return () => {
      if (!this.activeMidiNodes.has(voice)) return;
      release(Math.max(0, ctx.currentTime - now));
      stopEarly(ctx.currentTime + (pad.release_s ?? 0.05));
    };
  }

  playNote(voice, midi, durationSec = 0.25, velocity = 90, gainLevel = 0.7, trackId, when = null, seedTime = null) {
    const ctx = this.ensureCtx();
    const now = Number.isFinite(when) ? Math.max(ctx.currentTime, when) : ctx.currentTime;
    const meta = this.trackMeta.get(trackId);
    const liveGain = meta ? meta.gain : gainLevel;
    if ((!trackId && liveGain <= 0) || velocity <= 0) return;
    const output = this._voiceBus('midi', trackId);
    // Track gain is applied by persistent strip.mixGain when trackId is present.
    const vol = Math.max(0.02, Math.min(0.95, (velocity / 127) * (trackId ? 0.36 : liveGain * 0.36)));

    if (voice === 'drums') {
      this._playDrum(ctx, now, midi, vol, output, false, seedTime ?? now);
      return;
    }

    const freq = this.midiToFreq(midi);
    const dur = Math.max(0.001, durationSec);

    if (voice === 'bass') {
      const osc1 = ctx.createOscillator();
      const oscSub = ctx.createOscillator();
      const filt = ctx.createBiquadFilter();
      const amp = ctx.createGain();
      const subGain = ctx.createGain();

      osc1.type = 'sawtooth';
      osc1.frequency.setValueAtTime(freq * 0.5, now);
      oscSub.type = 'sine';
      oscSub.frequency.setValueAtTime(freq * 0.5, now);
      subGain.gain.value = 0.65;

      filt.type = 'lowpass';
      filt.Q.setValueAtTime(linearQToDb(3.2), now);
      filt.frequency.setValueAtTime(1400, now);
      filt.frequency.exponentialRampToValueAtTime(220, now + Math.min(0.18, dur));

      amp.gain.setValueAtTime(0.0001, now);
      amp.gain.linearRampToValueAtTime(vol * 1.15, now + 0.008);
      amp.gain.exponentialRampToValueAtTime(0.0001, now + dur + 0.04);

      osc1.connect(filt);
      oscSub.connect(subGain).connect(filt);
      filt.connect(amp).connect(output);
      this._trackMidiVoice([osc1, oscSub], [osc1, oscSub, subGain, filt, amp]);
      osc1.start(now);
      oscSub.start(now);
      osc1.stop(now + dur + 0.06);
      oscSub.stop(now + dur + 0.06);
      return;
    }

    if (voice === 'pad') {
      const oscA = ctx.createOscillator();
      const oscB = ctx.createOscillator();
      const filt = ctx.createBiquadFilter();
      const amp = ctx.createGain();

      oscA.type = 'sawtooth';
      oscB.type = 'triangle';
      oscA.frequency.setValueAtTime(freq, now);
      oscB.frequency.setValueAtTime(freq * 1.005, now);

      filt.type = 'lowpass';
      filt.Q.setValueAtTime(linearQToDb(1.1), now);
      filt.frequency.setValueAtTime(900, now);
      filt.frequency.linearRampToValueAtTime(2100, now + Math.min(0.45, dur * 0.6));
      filt.frequency.exponentialRampToValueAtTime(700, now + dur + 0.25);

      const atk = Math.min(0.16, dur * 0.35);
      amp.gain.setValueAtTime(0.0001, now);
      amp.gain.linearRampToValueAtTime(vol * 0.62, now + atk);
      amp.gain.setValueAtTime(vol * 0.56, now + dur);
      amp.gain.exponentialRampToValueAtTime(0.0001, now + dur + 0.28);

      oscA.connect(filt);
      oscB.connect(filt);
      filt.connect(amp).connect(output);
      this._trackMidiVoice([oscA, oscB], [oscA, oscB, filt, amp]);
      oscA.start(now);
      oscB.start(now);
      oscA.stop(now + dur + 0.32);
      oscB.stop(now + dur + 0.32);
      return;
    }

    if (voice === 'arp') {
      const osc = ctx.createOscillator();
      const filt = ctx.createBiquadFilter();
      const amp = ctx.createGain();
      osc.type = 'sawtooth';
      osc.frequency.setValueAtTime(freq, now);
      filt.type = 'lowpass';
      filt.Q.setValueAtTime(linearQToDb(4.2), now);
      filt.frequency.setValueAtTime(4200, now);
      filt.frequency.exponentialRampToValueAtTime(560, now + Math.min(0.16, dur));

      amp.gain.setValueAtTime(0.0001, now);
      amp.gain.linearRampToValueAtTime(vol * 0.82, now + 0.005);
      amp.gain.exponentialRampToValueAtTime(0.0001, now + Math.max(0.12, dur * 0.95));

      osc.connect(filt).connect(amp).connect(output);
      this._trackMidiVoice([osc], [osc, filt, amp]);
      osc.start(now);
      osc.stop(now + Math.max(0.14, dur + 0.04));
      return;
    }

    if (voice === 'piano') {
      const osc = ctx.createOscillator();
      const over = ctx.createOscillator();
      const overGain = ctx.createGain();
      const filt = ctx.createBiquadFilter();
      const amp = ctx.createGain();
      osc.type = 'triangle';
      over.type = 'sine';
      osc.frequency.setValueAtTime(freq, now);
      over.frequency.setValueAtTime(freq * 2, now);
      overGain.gain.value = 0.22;
      filt.type = 'lowpass';
      filt.frequency.setValueAtTime(3200, now);
      amp.gain.setValueAtTime(0.0001, now);
      amp.gain.linearRampToValueAtTime(vol * 0.95, now + 0.006);
      amp.gain.exponentialRampToValueAtTime(0.0001, now + dur + 0.14);
      osc.connect(filt);
      over.connect(overGain).connect(filt);
      filt.connect(amp).connect(output);
      this._trackMidiVoice([osc, over], [osc, over, overGain, filt, amp]);
      osc.start(now);
      over.start(now);
      osc.stop(now + dur + 0.18);
      over.stop(now + dur + 0.18);
      return;
    }

    const osc1 = ctx.createOscillator();
    const osc2 = ctx.createOscillator();
    const filt = ctx.createBiquadFilter();
    const amp = ctx.createGain();
    osc1.type = 'sawtooth';
    osc2.type = 'square';
    osc1.frequency.setValueAtTime(freq, now);
    osc2.frequency.setValueAtTime(freq * 1.004, now);
    filt.type = 'lowpass';
    filt.Q.setValueAtTime(linearQToDb(2.6), now);
    filt.frequency.setValueAtTime(3400, now);
    filt.frequency.exponentialRampToValueAtTime(1100, now + Math.min(0.24, dur));

    amp.gain.setValueAtTime(0.0001, now);
    amp.gain.linearRampToValueAtTime(vol * 0.85, now + 0.01);
    amp.gain.exponentialRampToValueAtTime(0.0001, now + dur + 0.06);

    osc1.connect(filt);
    osc2.connect(filt);
    filt.connect(amp).connect(output);
    this._trackMidiVoice([osc1, osc2], [osc1, osc2, filt, amp]);
    osc1.start(now);
    osc2.start(now);
    osc1.stop(now + dur + 0.08);
    osc2.stop(now + dur + 0.08);
  }

  _playDrum(ctx, now, midi, vol, output, sampler = false, seedTime = now) {
    // Seed scheduled percussion from musical time so a replay or seek produces
    // the same noise even when the AudioContext clock has advanced.
    let seed = (Math.round(seedTime * ctx.sampleRate) ^ Math.imul(midi + 1, 0x9e3779b9)) >>> 0;
    const noise = () => {
      seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
      return seed / 2147483648 - 1;
    };
    const mod = midi % 12;
    const pad = sampler ? midi : null;
    const tom = { 39: 480, 41: 102, 43: 135, 45: 178, 47: 820 }[pad];
    if (tom) {
      const osc = ctx.createOscillator();
      const g = ctx.createGain();
      const short = pad === 39 || pad === 47;
      const decay = short ? 0.048 : 0.26;
      osc.type = short ? 'triangle' : 'sine';
      osc.frequency.setValueAtTime(tom * 1.6, now);
      osc.frequency.exponentialRampToValueAtTime(tom, now + decay * 0.24);
      g.gain.setValueAtTime(vol, now);
      g.gain.exponentialRampToValueAtTime(0.0001, now + decay);
      osc.connect(g).connect(output);
      this._trackMidiVoice([osc], [osc, g]);
      osc.start(now);
      osc.stop(now + decay);
    } else if ((mod === 0 || mod === 1) && pad !== 49) {
      const osc = ctx.createOscillator();
      const g = ctx.createGain();
      osc.type = 'sine';
      const fundamental = pad === 37 ? 32 : pad === 48 ? 64 : 42;
      osc.frequency.setValueAtTime(fundamental * 3.7, now);
      osc.frequency.exponentialRampToValueAtTime(fundamental, now + 0.12);
      g.gain.setValueAtTime(vol * 1.55, now);
      g.gain.exponentialRampToValueAtTime(0.0001, now + 0.22);
      osc.connect(g).connect(output);
      this._trackMidiVoice([osc], [osc, g]);
      osc.start(now);
      osc.stop(now + 0.24);
    } else if (mod === 2 || mod === 4) {
      const len = Math.floor(ctx.sampleRate * 0.15);
      const buf = ctx.createBuffer(1, len, ctx.sampleRate);
      const data = buf.getChannelData(0);
      for (let i = 0; i < len; i++) data[i] = noise() * Math.pow(1 - i / len, 1.4);
      const src = ctx.createBufferSource();
      src.buffer = buf;
      const bp = ctx.createBiquadFilter();
      bp.type = 'bandpass';
      bp.frequency.setValueAtTime(pad === 50 ? 2700 : mod === 4 ? 1900 : 1400, now);
      bp.Q.value = 0.8;
      const g = ctx.createGain();
      g.gain.setValueAtTime(vol * 1.1, now);
      g.gain.exponentialRampToValueAtTime(0.0001, now + 0.15);
      src.connect(bp).connect(g).connect(output);
      this._trackMidiVoice([src], [src, bp, g]);
      src.start(now);

      const body = ctx.createOscillator();
      const bg = ctx.createGain();
      body.type = 'triangle';
      body.frequency.setValueAtTime(195, now);
      body.frequency.exponentialRampToValueAtTime(110, now + 0.08);
      bg.gain.setValueAtTime(vol * 0.6, now);
      bg.gain.exponentialRampToValueAtTime(0.0001, now + 0.09);
      body.connect(bg).connect(output);
      this._trackMidiVoice([body], [body, bg]);
      body.start(now);
      body.stop(now + 0.1);
    } else {
      const cymbal = pad === 49 || pad === 51;
      const isOpen = cymbal || mod === 8 || mod === 9 || mod === 10;
      const dur = cymbal ? (pad === 49 ? 0.68 : 0.43) : pad === 44 ? 0.1 : isOpen ? 0.19 : 0.052;
      const len = Math.floor(ctx.sampleRate * dur);
      const buf = ctx.createBuffer(1, len, ctx.sampleRate);
      const data = buf.getChannelData(0);
      for (let i = 0; i < len; i++) data[i] = noise() * Math.pow(1 - i / len, isOpen ? 1.8 : 1.1);
      const src = ctx.createBufferSource();
      src.buffer = buf;
      const hp = ctx.createBiquadFilter();
      hp.type = 'highpass';
      hp.frequency.setValueAtTime(cymbal ? (pad === 49 ? 3200 : 4600) : isOpen ? 5600 : 7200, now);
      const g = ctx.createGain();
      g.gain.setValueAtTime(vol * (isOpen ? 0.62 : 0.55), now);
      g.gain.exponentialRampToValueAtTime(0.0001, now + dur);
      src.connect(hp).connect(g).connect(output);
      this._trackMidiVoice([src], [src, hp, g]);
      src.start(now);
    }
  }

  _click(accent, when = null) {
    const ctx = this.ensureCtx();
    const now = Number.isFinite(when) ? Math.max(ctx.currentTime, when) : ctx.currentTime;
    const osc = ctx.createOscillator();
    const g = ctx.createGain();
    osc.frequency.setValueAtTime(accent ? 1320 : 880, now);
    g.gain.setValueAtTime(0.09, now);
    g.gain.exponentialRampToValueAtTime(0.0001, now + 0.03);
    osc.connect(g).connect(this._voiceBus('midi', null));
    this._trackMidiVoice([osc], [osc, g]);
    osc.start(now);
    osc.stop(now + 0.04);
  }

  getStepDurationMs() {
    return this.timeMap.duration(this.step * 120, 120) * 1000;
  }

  _effectiveLoopBounds() {
    const total = Math.max(1, this.totalSteps);
    if (this.loop && this.loopEndStep > this.loopStartStep + 2 && this.loopStartStep < total) {
      const s = Math.max(0, this.loopStartStep);
      const e = Math.min(total, this.loopEndStep);
      if (e > s + 2) return { start: s, end: e, len: e - s };
    }
    return { start: 0, end: total, len: total };
  }

  getFractionalStep() {
    if (!this.playing || !this.ctx) return -1;
    const clock = this.timeMap;
    let sec = clock.tickToSeconds(this._originStep * 120) + Math.max(0, this.ctx.currentTime - this._originAudioTime);
    if (this.loop) {
      const { start, end } = this._effectiveLoopBounds();
      const endSec = clock.tickToSeconds(end * 120);
      if (sec >= endSec) {
        const startSec = clock.tickToSeconds(start * 120);
        sec = startSec + (sec - endSec) % (endSec - startSec);
      }
    }
    const step = clock.secondsToTick(sec) / 120;
    return this.loop ? step : Math.min(Math.max(1, this.totalSteps) - 0.001, step);
  }

  _meterFromAnalyser(analyser, buf) {
    let peakLinear = 0;
    let sum = 0;
    if (analyser?.getFloatTimeDomainData) {
      analyser.getFloatTimeDomainData(buf);
      for (const sample of buf) {
        sum += sample * sample;
        peakLinear = Math.max(peakLinear, Math.abs(sample));
      }
    }
    const peakDbfs = 20 * Math.log10(peakLinear);
    const rmsLinear = Math.sqrt(sum / buf.length);
    const level = Math.max(0, Math.min(1, (peakDbfs + 60) / 60));
    return { level, peakLinear, peakDbfs, rmsLinear };
  }

  _stereoMeterReading(analyserL, analyserR) {
    const l = this._meterFromAnalyser(analyserL, this._meterBufL);
    const r = this._meterFromAnalyser(analyserR, this._meterBufR);
    return {
      l: l.level,
      r: r.level,
      peakLinear: Math.max(l.peakLinear, r.peakLinear),
      peakDbfs: Math.max(l.peakDbfs, r.peakDbfs),
      rmsLinear: Math.sqrt((l.rmsLinear ** 2 + r.rmsLinear ** 2) / 2),
    };
  }

  getMasterMeter() {
    return this._stereoMeterReading(this.analyserL, this.analyserR);
  }

  // raw reads linear sample peaks before the fader, where a sidechain listens.
  getTrackMeter(trackId, raw = false) {
    const strip = this.trackStrips.get(trackId);
    if (raw) {
      if (!strip) return { l: 0, r: 0 };
      strip.keyMeters ??= this._stereoMeters(this.ctx, strip.autoGain, 1024);
      this._keyBuf ??= new Float32Array(1024);
      const peak = analyser => {
        if (!analyser.getFloatTimeDomainData) return 0;
        analyser.getFloatTimeDomainData(this._keyBuf);
        return this._keyBuf.reduce((max, v) => Math.max(max, Math.abs(v)), 0);
      };
      return { l: peak(strip.keyMeters.analyserL), r: peak(strip.keyMeters.analyserR) };
    }
    return this._stereoMeterReading(strip?.analyserL, strip?.analyserR);
  }

  getScopeBuffers(timeOut, freqOut, rightOut = null) {
    if (!this.masterAnalyser?.getByteFrequencyData) return false;
    if (rightOut && (!this.analyserL?.getFloatTimeDomainData || !this.analyserR?.getFloatTimeDomainData)) return false;
    if (!rightOut && !this.masterAnalyser.getFloatTimeDomainData) return false;
    if (rightOut) {
      this.analyserL.getFloatTimeDomainData(timeOut);
      this.analyserR.getFloatTimeDomainData(rightOut);
    } else this.masterAnalyser.getFloatTimeDomainData(timeOut);
    this.masterAnalyser.getByteFrequencyData(freqOut);
    return true;
  }

  _rescheduleFrom(startStep, fadeSec = STOP_FADE_SEC) {
    if (!this.ctx) return;
    this._stopAudioClips(fadeSec);
    this._stopMidiNodes(fadeSec);
    const total = Math.max(1, this.totalSteps);
    // Preserve exact fractional position so live reload/BPM changes NEVER rewind or retrigger notes!
    let clampedStep = Math.max(0, Math.min(total - 1e-4, Number(startStep) || 0));
    const bounds = this._effectiveLoopBounds();
    if (this.loop && clampedStep >= bounds.end) {
      clampedStep = bounds.start + (clampedStep - bounds.start) % bounds.len;
    }
    this._originStep = clampedStep;
    this._originAudioTime = this.ctx.currentTime + 0.015;
    this._lastReportedStep = clampedStep > Math.floor(clampedStep) + 1e-9 ? Math.floor(clampedStep) : -1;
    this._clipCursorSec = this.timeMap.tickToSeconds(clampedStep * 120);
    this._clipLoopEpoch = 0;
    this.step = Math.floor(clampedStep);
    // Eagerly instantiate track strips & snap exact initial automation BEFORE frame 0!
    for (const trackId of this.trackMeta.keys()) {
      this._ensureTrackStrip(this.ctx, trackId);
    }
    this._syncAllStripMixers();
    this._syncDuckers();
    // Jump to the new automation values between the old fade and the first new sample.
    this.applyAutomationAtStep(clampedStep, this.ctx.currentTime + fadeSec, true);
    this._pumpScheduler();
  }

  _scheduleMidiWindow(start, end, epochEnd, toAudio) {
    // Use half-open windows, including on a fractional seek or a slip-mode wrap.
    const clock = this.timeMap;
    const from = clock.secondsToTick(start) / 120;
    const until = clock.secondsToTick(end) / 120;
    for (let quarter = Math.ceil(from * 4 - 1e-9); quarter < until * 4 - 1e-9; quarter++) {
      const at = toAudio(clock.tickToSeconds(quarter * 30));
      if (at >= this.ctx.currentTime - 0.12) this.applyAutomationAtStep(quarter / 4, at);
    }
    if (this.metronome) {
      for (let bar = clock.barAtTick(from * 120); clock.barToTick(bar) < until * 120; bar++) {
        const firstTick = clock.barToTick(bar);
        const { ticksPerBeat } = clock.meterAtTick(firstTick);
        const limit = Math.min(clock.barToTick(bar + 1), until * 120);
        for (let tick = firstTick; tick < limit - 1e-7; tick += ticksPerBeat) {
          if (tick < from * 120 - 1e-7) continue;
          const at = toAudio(clock.tickToSeconds(tick));
          if (at >= this.ctx.currentTime - 0.12) this._click(tick === firstTick, at);
        }
      }
    }
    const first = this._exactMidi ? Math.floor(from) : Math.ceil(from - 1e-9);
    for (let step = first; step < until - 1e-9; step++) {
      if (toAudio(clock.tickToSeconds((step + 1) * 120)) < this.ctx.currentTime - 0.12) continue;
      for (const ev of this._getSchedule(step)) {
        if (ev.muted === true) continue;
        const tick = ev.startTick ?? step * 120 + (ev.offsetTicks || 0);
        const pos = tick / 120;
        if (!noteTriggersDeterministic(ev)) continue;
        if (pos < from - 1e-9 || pos >= epochEnd - 1e-9) continue;
        if (this._exactMidi && pos >= until - 1e-9) continue;
        const seconds = clock.tickToSeconds(tick);
        const when = toAudio(seconds);
        if (when < this.ctx.currentTime - 0.12) continue;
        const ticks = Math.min(ev.lengthTicks ?? 120, epochEnd * 120 - tick);
        const meta = this.trackMeta.get(ev.trackId);
        if (meta?.frozen) continue;
        if (meta?.sampler || meta?.pads?.has(ev.pitch) || ev.samplerPad) {
          const ref = meta?.pads?.get(ev.pitch)?.audio_ref_id ?? ev.audioRefId;
          this.triggerSamplerPad(ev.trackId, ev.pitch, ref, ev.velocity, when, seconds, clock.duration(tick, ticks));
          continue;
        }
        this.playNote(ev.voice, ev.pitch, clock.duration(tick, ticks), ev.velocity, ev.gain, ev.trackId, when, seconds);
      }
    }
  }

  // Run the offline follower on the audio thread, sample by sample. Until it has loaded, or
  // where AudioWorklet is missing, _updateSidechains approximates it from the meters.
  _loadDucker(ctx) {
    if (!ctx.audioWorklet || typeof AudioWorkletNode !== 'function') return;
    ctx.audioWorklet.addModule(import.meta.url).then(() => {
      if (this.ctx !== ctx) return;
      this._duckerReady = true;
      for (const [id, strip] of this.trackStrips) {
        if (this.chains.get(id)?.pro) this._routeRack(id, strip);
      }
      this._syncDuckers();
    }, err => console.warn('Sidechain worklet unavailable, using the metered fallback.', err));
  }

  _syncDuckers() {
    if (this._duckerReady) {
      for (const [id, strip] of this.trackStrips) {
        const { keySource, duck: params } = this.trackMeta.get(id) || {};
        if (!keySource || this.racks.get(id)?.proWorklet) {
          if (strip.duck) {
            const { node, source } = strip.duck;
            try { source?.disconnect(node); } catch { /* key strip already disposed */ }
            node.disconnect();
            node.port.postMessage(null);
            strip.duck = null;
          }
          if (strip.ducking) {
            strip.sidechainGain.gain.setTargetAtTime(1, this.ctx.currentTime, 0.005);
            strip.ducking = false;
            strip.duckRamp = null;
          }
          continue;
        }
        if (!params) {
          if (strip.duck?.source) {
            try { strip.duck.source.disconnect(strip.duck.node); } catch { /* source strip already disposed */ }
            strip.duck.source = null;
          }
          if (strip.ducking) {
            strip.sidechainGain.gain.setTargetAtTime(1, this.ctx.currentTime, 0.005);
            strip.ducking = false;
            strip.duckRamp = null;
          }
          continue;
        }
        const { threshold, ratio, attack, release, cap } = params;
        const config = { threshold, ratio, attack, release, ...(cap != null && { cap }) };
        // A muted key is silent. Solo does not matter, because keys listen before the fader.
        const source = !this.trackMeta.get(keySource)?.mute
          ? this._ensureTrackStrip(this.ctx, keySource).autoGain : null;
        if (!strip.duck) {
          const node = new AudioWorkletNode(this.ctx, 'rocko-duck', {
            numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1], processorOptions: config,
          });
          const duck = strip.duck = { node, config, source: null, gain: 1 };
          node.port.onmessage = ({ data }) => { duck.gain = data; };
          node.connect(strip.sidechainGain.gain);
          if (strip.ducking) {
            strip.sidechainGain.gain.setTargetAtTime(1, this.ctx.currentTime, 0.005);
            strip.ducking = false;
          }
        }
        const { duck } = strip;
        if (JSON.stringify(config) !== JSON.stringify(duck.config)) {
          duck.node.port.postMessage(config);
          duck.config = config;
        }
        if (source !== duck.source) {
          // Without a key the follower releases smoothly back to unity.
          try { duck.source?.disconnect(duck.node); } catch { /* source strip already disposed */ }
          source?.connect(duck.node);
          duck.source = source;
        }
      }
    }
    const poll = this.playing && !this._duckerReady
      && [...this.trackMeta.values()].some(meta => meta.keySource && meta.duck);
    if (poll && !this._duckTimer) {
      this._duckTimer = setInterval(() => this._updateSidechains(), DUCK_INTERVAL_MS);
    } else if (!poll && this._duckTimer) {
      clearInterval(this._duckTimer);
      this._duckTimer = null;
    }
  }

  // With no audio thread processor, run the same stereo detector on the
  // newest analyser window. Only the applied gain is then control-rate.
  _meteredProGain(detector, src, now) {
    const strip = this.trackMeta.get(src)?.mute ? null : this.trackStrips.get(src);
    const rate = this.ctx.sampleRate;
    const frames = Math.min(1024, Math.round((now - (detector.lastAt ?? now - 0.01)) * rate));
    if (frames <= 0) return detector.target ?? 1;
    detector.lastAt = now;
    if (strip) strip.keyMeters ??= this._stereoMeters(this.ctx, strip.autoGain, 1024);
    const { analyserL, analyserR } = strip?.keyMeters || {};
    const left = this._keyBuf ??= new Float32Array(1024);
    const right = this._keyRight ??= new Float32Array(1024);
    if (analyserL?.getFloatTimeDomainData) {
      analyserL.getFloatTimeDomainData(left);
      analyserR.getFloatTimeDomainData(right);
    } else {
      const level = this.trackMeta.get(src)?.mute ? { l: 0, r: 0 } : this.getTrackMeter(src, true);
      left.fill(level.l);
      right.fill(level.r);
    }
    let gain = 1;
    for (let i = 1024 - frames; i < 1024; i++) gain = detector.detect(left[i], right[i]);
    detector.target = 1 + detector.mix * (gain * detector.makeup - 1);
    return detector.target;
  }

  _updateSidechains() {
    if (this._duckerReady) return;
    const levels = new Map();
    const now = this.ctx.currentTime;
    for (const [id, strip] of this.trackStrips) {
      const { keySource: src, duck } = this.trackMeta.get(id) || {};
      const keyed = Boolean(src && duck);
      if (!keyed && !strip.ducking) continue;
      let target = 1;
      const detector = this.racks.get(id)?.detector;
      if (detector && keyed) {
        target = this._meteredProGain(detector, src, now);
        strip.release = duck.release;
      } else if (keyed) {
        if (!levels.has(src)) {
          const { l, r } = this.trackMeta.get(src)?.mute ? { l: 0, r: 0 } : this.getTrackMeter(src, true);
          levels.set(src, Math.max(l, r, 1e-9));
        }
        const over = Math.max(0, 20 * Math.log10(levels.get(src)) - duck.threshold);
        target = 10 ** (Math.max(duck.cap ?? -Infinity, -over * (1 - 1 / duck.ratio)) / 20);
        strip.release = duck.release;
      }
      const from = this._duckGain(strip);
      const tau = detector ? 0.001 : Math.max(0.001, target < from && keyed ? duck.attack : strip.release);
      strip.sidechainGain.gain.setTargetAtTime(target, now, tau);
      strip.duckRamp = { from, target, at: now, tau };
      strip.ducking = target !== 1;
    }
  }

  _pumpScheduler() {
    if (!this.playing || !this.ctx) return;
    const now = this.ctx.currentTime;
    this._updateSidechains();
    const horizon = now + LOOKAHEAD_SEC;
    const clock = this.timeMap;
    const origin = clock.tickToSeconds(this._originStep * 120);
    const total = Math.max(1, this.totalSteps);

    // 1. Report current audible playhead step (derived from AudioContext clock, zero drift!)
    const curStepFloat = this.getFractionalStep();
    const curWholeStep = Math.max(0, Math.floor(curStepFloat));
    if (!this.loop && now >= this._originAudioTime + (clock.tickToSeconds(total * 120) - origin)) {
      this.stop();
      this.onEnded?.();
      return;
    }
    if (curWholeStep !== this._lastReportedStep) {
      this._lastReportedStep = curWholeStep;
      this.step = curWholeStep;
      const curEvs = this._getSchedule ? this._getSchedule(curWholeStep) : [];
      this.onStep?.(curWholeStep, curEvs);
    }

    // Audio and MIDI share one cursor and one clock mapping for each loop pass.
    const audio = this._clipProvider?.();
    const bounds = this._effectiveLoopBounds();
    const loopStart = clock.tickToSeconds(bounds.start * 120);
    const loopEnd = clock.tickToSeconds(bounds.end * 120);
    const period = loopEnd - loopStart;
    const target = origin + (horizon - this._originAudioTime);
    // Skip fully missed epochs after a suspended tab resumes.
    const audible = origin + now - this._originAudioTime;
    if (this.loop && audible >= loopEnd + this._clipLoopEpoch * period) {
      this._clipLoopEpoch = 1 + Math.floor((audible - loopEnd) / period);
      this._clipCursorSec = loopStart;
    }
    for (;;) {
      const elapsed = this._clipLoopEpoch * period;
      const start = this._clipCursorSec;
      const end = Math.min(loopEnd, target - elapsed);
      if (end <= start) break;
      const toAudio = sec => this._originAudioTime + (elapsed + sec - origin);
      this._scheduleMidiWindow(start, end, bounds.end, toAudio);
      if (audio) this._scheduleAudioWindow(audio.clips, audio.tracks, start, end, toAudio, { wholeClips: true });
      this._clipCursorSec = end;
      if (!this.loop || end < loopEnd) break;
      this._clipLoopEpoch++;
      this._clipCursorSec = loopStart;
    }
  }

  _setProviders(getSchedule, getAudioClips, exactMidi) {
    this._exactMidi = exactMidi;
    this._getSchedule = typeof getSchedule === 'function' ? getSchedule : () => [];
    this._clipProvider = typeof getAudioClips === 'function' ? getAudioClips : null;
  }

  start(getSchedule, startStep = 0, getAudioClips = null, { exactMidi = false } = {}) {
    this.ensureCtx();
    this.stop();
    this.playing = true;
    this._setProviders(getSchedule, getAudioClips, exactMidi);
    this._rescheduleFrom(startStep);
    this.timer = setInterval(() => this._pumpScheduler(), SCHEDULER_INTERVAL_MS);
  }

  // Move a running transport. The context, decoded buffers, strips and timer all stay warm:
  // old voices fade out within 5 ms and the new position sounds 15 ms after the call.
  // While stopped, a schedule starts playback and its absence only moves the position.
  // Returns whether the transport is playing.
  seekWarm(startStep, getSchedule, getAudioClips, { exactMidi = false } = {}) {
    if (this.playing && this.ctx) {
      this._setProviders(getSchedule, getAudioClips, exactMidi);
      this._rescheduleFrom(startStep, SEEK_FADE_SEC);
    } else if (typeof getSchedule === 'function') {
      this.start(getSchedule, startStep, getAudioClips, { exactMidi });
    } else {
      this.step = Math.max(0, Math.min(this.totalSteps - 1, Math.floor(Number(startStep) || 0)));
    }
    return this.playing;
  }

  stop() {
    this.playing = false;
    this._stopAudioClips();
    this._stopMidiNodes();
    for (const strip of this.trackStrips.values()) {
      if (!strip.ducking) continue;
      const ramp = { from: this._duckGain(strip), target: 1, at: this.ctx.currentTime, tau: Math.max(0.001, strip.release) };
      strip.sidechainGain.gain.setTargetAtTime(1, ramp.at, ramp.tau);
      strip.duckRamp = ramp;
      strip.ducking = false;
    }
    if (this._duckTimer) {
      clearInterval(this._duckTimer);
      this._duckTimer = null;
    }
    if (this.timer) {
      clearInterval(this.timer);
      this.timer = null;
    }
    this._getSchedule = null;
    this._clipProvider = null;
    this._lastReportedStep = -1;
    this.step = 0;
    this.onStep?.(-1, []);
  }
}
