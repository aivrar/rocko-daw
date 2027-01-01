// Zero-dependency polyphonic Web Audio synthesizer, rolling lookahead audio-clip
// scheduler, live automation & send-FX mixer, and stereo bus metering for Rocko DAW.
import { buildRack } from './fx_rack.js';

const LOOKAHEAD_SEC = 0.25;
const SCHEDULER_INTERVAL_MS = 40;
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
    this.bpm = 128;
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
    this._scheduledStep = 0;
    this._lastReportedStep = -1;
    this._clipCursorSec = 0;
    this._clipLoopEpoch = 0;
    this._getSchedule = null;
    this._clipProvider = null;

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
    this._cacheGen = 0;
    this._protectedAudioIds = new Set();
    this._inFlightLoads = new Map(); // `${gen}:${id}:${sha256}` -> Promise<AudioBuffer>
    this.automationByTrack = new Map(); // trackId -> Map<param, lane>
    this.activeSources = new Set(); // currently scheduled/playing audio-clip nodes
    this.activeMidiNodes = new Set(); // currently scheduled/playing MIDI synth & metronome nodes

    this._meterBuf = new Float32Array(256);
    this._meterBufL = new Float32Array(256);
    this._meterBufR = new Float32Array(256);
    this._transientPeaks = new Map();
  }

  ensureCtx() {
    if (!this.ctx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      this.ctx = new AC();
      this._initMasterBus(this.ctx);
    }
    if (this.ctx.state === 'suspended') {
      this.ctx.resume().catch(() => {});
    }
    return this.ctx;
  }

  _initMasterBus(ctx) {
    this.masterGain = ctx.createGain();
    this.masterGain.gain.value = this.masterVolume;

    this.masterLimiter = ctx.createDynamicsCompressor();
    this.masterLimiter.threshold.value = -3;
    this.masterLimiter.knee.value = 6;
    this.masterLimiter.ratio.value = 8;
    this.masterLimiter.attack.value = 0.003;
    this.masterLimiter.release.value = 0.14;

    this.masterAnalyser = ctx.createAnalyser();
    this.masterAnalyser.fftSize = 1024;
    this.masterAnalyser.smoothingTimeConstant = 0.78;

    this.splitter = ctx.createChannelSplitter(2);
    this.analyserL = ctx.createAnalyser();
    this.analyserR = ctx.createAnalyser();
    this.analyserL.fftSize = 256;
    this.analyserR.fftSize = 256;

    this.masterGain.connect(this.masterLimiter);
    this.masterLimiter.connect(this.masterAnalyser);
    this.masterLimiter.connect(this.splitter);
    this.splitter.connect(this.analyserL, 0);
    this.splitter.connect(this.analyserR, 1);
    this.masterAnalyser.connect(ctx.destination);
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
    if (anySolo && !meta.solo) return 0;
    return Math.max(0, Math.min(1.2, Number(meta.gain) || 0));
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
      if (strip.panner) strip.panner.pan.setTargetAtTime(meta.pan, now, 0.015);
      if (strip.delayNodeL) strip.delayNodeL.delayTime.setTargetAtTime(Math.min(1.9, beatSec * 0.75), now, 0.03);
      if (strip.delayNodeR) strip.delayNodeR.delayTime.setTargetAtTime(Math.min(1.9, beatSec * 0.5), now, 0.03);
    }
  }

  setBpm(newBpm) {
    const clamped = Math.max(20, Math.min(320, Math.round(Number(newBpm) || 128)));
    if (clamped === this.bpm) return;
    const wasPlaying = this.playing;
    const resumeStep = wasPlaying ? Math.max(0, this.getFractionalStep()) : this.step;
    this.bpm = clamped;
    this._syncAllStripMixers();
    if (wasPlaying && this._getSchedule) {
      this._rescheduleFrom(resumeStep);
    }
  }

  setTrackRacks(tracks) {
    const keepIds = new Set();
    this.chains = new Map();
    this.trackMeta = new Map();
    for (const track of tracks || []) {
      keepIds.add(track.id);
      this.trackMeta.set(track.id, {
        gain: Number.isFinite(track.gain) ? Math.max(0, Math.min(1.2, track.gain)) : 0.8,
        pan: Number.isFinite(track.pan) ? Math.max(-1, Math.min(1, track.pan)) : 0,
        mute: Boolean(track.mute),
        solo: Boolean(track.solo),
      });
      if (Array.isArray(track.fx_chain) && track.fx_chain.length) {
        this.chains.set(track.id, { chain: track.fx_chain, key: JSON.stringify(track.fx_chain) });
      }
    }
    for (const [id, rack] of this.racks) {
      if (this.chains.get(id)?.key === rack.key) continue;
      rack.dispose();
      this.racks.delete(id);
    }
    for (const [id, strip] of this.trackStrips) {
      if (keepIds.has(id)) continue;
      strip.dispose();
      this.trackStrips.delete(id);
    }
    this._syncAllStripMixers();
  }

  setTrackPan(trackId, pan) {
    const clamped = Math.max(-1, Math.min(1, Number(pan) || 0));
    const meta = this.trackMeta.get(trackId) || { gain: 0.8, pan: 0, mute: false, solo: false };
    meta.pan = clamped;
    this.trackMeta.set(trackId, meta);
    const strip = this.trackStrips.get(trackId);
    if (strip?.panner && this.ctx) {
      strip.panner.pan.setTargetAtTime(clamped, this.ctx.currentTime, 0.015);
    }
  }

  setTrackGain(trackId, gain) {
    const clamped = Math.max(0, Math.min(1.2, Number(gain) || 0));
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
      const autoHp = ctx.createBiquadFilter();
      autoHp.type = 'highpass';
      autoHp.frequency.value = 20;
      autoHp.Q.value = linearQToDb(0.707);

      const autoLp = ctx.createBiquadFilter();
      autoLp.type = 'lowpass';
      autoLp.frequency.value = 20000;
      autoLp.Q.value = linearQToDb(0.707);

      const dryBus = ctx.createGain();
      dryBus.gain.value = 1;

      // Tempo-synced ping-pong dub delay send (matches offline delay_wet)
      const beatSec = 60 / Math.max(20, this.bpm);
      let delaySend = null;
      let delayNodeL = null;
      let delayNodeR = null;
      let delayFbL = null;
      let delayFbR = null;
      let delayDamp = null;
      if (typeof ctx.createDelay === 'function') {
        delaySend = ctx.createGain();
        delaySend.gain.value = 0;
        delayNodeL = ctx.createDelay(2.0);
        delayNodeR = ctx.createDelay(2.0);
        delayNodeL.delayTime.value = Math.min(1.9, beatSec * 0.75);
        delayNodeR.delayTime.value = Math.min(1.9, beatSec * 0.5);
        delayFbL = ctx.createGain();
        delayFbR = ctx.createGain();
        delayFbL.gain.value = 0.44;
        delayFbR.gain.value = 0.44;
        delayDamp = ctx.createBiquadFilter();
        delayDamp.type = 'lowpass';
        delayDamp.frequency.value = 2600;
      }

      // Warehouse reverb send (matches offline reverb_wet)
      let reverbSend = null;
      let reverbConv = null;
      if (typeof ctx.createConvolver === 'function') {
        reverbSend = ctx.createGain();
        reverbSend.gain.value = 0;
        reverbConv = ctx.createConvolver();
        if (!this._reverbImpulse) this._reverbImpulse = createWarehouseImpulse(ctx);
        reverbConv.buffer = this._reverbImpulse;
      }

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
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 256;

      input.connect(autoHp);
      autoHp.connect(autoLp);
      autoLp.connect(dryBus);
      dryBus.connect(autoGain);

      if (delaySend && delayNodeL && delayNodeR && delayFbL && delayFbR && delayDamp) {
        autoLp.connect(delaySend);
        delaySend.connect(delayNodeL);
        delaySend.connect(delayNodeR);
        delayNodeL.connect(delayDamp);
        delayNodeR.connect(delayDamp);
        delayDamp.connect(autoGain);
        delayNodeL.connect(delayFbL).connect(delayNodeR);
        delayNodeR.connect(delayFbR).connect(delayNodeL);
      }

      if (reverbSend && reverbConv) {
        autoLp.connect(reverbSend);
        reverbSend.connect(reverbConv);
        reverbConv.connect(autoGain);
      }

      autoGain.connect(mixGain);
      if (panner) {
        panner.pan.value = meta.pan;
        mixGain.connect(panner);
        panner.connect(analyser);
      } else {
        mixGain.connect(analyser);
      }
      analyser.connect(this.masterGain || ctx.destination);

      strip = {
        input,
        autoHp,
        autoLp,
        dryBus,
        delaySend,
        delayNodeL,
        delayNodeR,
        delayFbL,
        delayFbR,
        delayDamp,
        reverbSend,
        reverbConv,
        autoGain,
        mixGain,
        panner,
        analyser,
        dispose() {
          for (const node of [
            input, autoHp, autoLp, dryBus, delaySend, delayNodeL, delayNodeR,
            delayFbL, delayFbR, delayDamp, reverbSend, reverbConv,
            autoGain, mixGain, panner, analyser,
          ]) {
            try { node?.disconnect(); } catch { /* ignore */ }
          }
        },
      };
      this.trackStrips.set(trackId, strip);
    }
    return strip;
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
    if (logScale && p0.value > 0 && p1.value > 0) {
      return p0.value * Math.pow(p1.value / p0.value, frac);
    }
    if (p0.curve === 'exp') {
      const shaped = (Math.exp(3 * frac) - 1) / (Math.exp(3) - 1);
      return p0.value + (p1.value - p0.value) * shaped;
    }
    return p0.value + (p1.value - p0.value) * frac;
  }

  applyAutomationAtStep(step, when = null, immediate = false) {
    if (!this.ctx) return;
    const at = Number.isFinite(when) ? Math.max(this.ctx.currentTime, when) : this.ctx.currentTime;
    const tick = step * 120;
    const beatPhase = (step % 4) / 4;
    const maxFreq = Math.min(20000, this.ctx.sampleRate * 0.45);
    const setParam = (param, value, tau) => {
      if (immediate) {
        param.cancelScheduledValues?.(at);
        param.setValueAtTime(value, at);
      } else {
        param.setTargetAtTime(value, at, tau);
      }
    };
    for (const [trackId, strip] of this.trackStrips) {
      const byParam = this.automationByTrack.get(trackId);
      const meta = this.trackMeta.get(trackId) || { gain: 0.8, pan: 0 };
      const hp = this._evalAutomation(byParam?.get('highpass_hz'), tick, 20, true);
      const lp = this._evalAutomation(byParam?.get('lowpass_hz'), tick, 20000, true);
      const lpq = this._evalAutomation(byParam?.get('lowpass_q'), tick, 0.707, false);
      const gainDb = this._evalAutomation(byParam?.get('gain_db'), tick, 0, false);
      const pan = this._evalAutomation(byParam?.get('pan'), tick, meta.pan, false);
      const scDepth = this._evalAutomation(byParam?.get('sidechain_depth'), tick, 0, false);
      const delayWet = this._evalAutomation(byParam?.get('delay_wet'), tick, 0, false);
      const reverbWet = this._evalAutomation(byParam?.get('reverb_wet'), tick, 0, false);

      let scMult = 1;
      if (scDepth > 0.001) {
        scMult = beatPhase < 0.05 ? Math.max(0.05, 1 - scDepth) : beatPhase < 0.5 ? 1 - scDepth * 0.45 : 1;
      }
      // Match offline +12 dB cap (10^(12/20) ~= 3.981)
      const linGain = Math.max(0, Math.min(4.0, Math.pow(10, gainDb / 20) * scMult));
      setParam(strip.autoHp.frequency, Math.max(20, Math.min(maxFreq, hp)), 0.015);
      setParam(strip.autoLp.frequency, Math.max(20, Math.min(maxFreq, lp)), 0.015);
      setParam(strip.autoLp.Q, linearQToDb(lpq), 0.015);
      setParam(strip.autoGain.gain, linGain, 0.012);
      if (strip.delaySend) {
        setParam(strip.delaySend.gain, Math.max(0, Math.min(1, delayWet)), 0.018);
      }
      if (strip.reverbSend) {
        const rev = Math.max(0, Math.min(1, reverbWet));
        setParam(strip.reverbSend.gain, rev * 0.55, 0.02);
        if (strip.dryBus) setParam(strip.dryBus.gain, 1 - 0.3 * rev, 0.02);
      }
      if (strip.panner) {
        setParam(strip.panner.pan, Math.max(-1, Math.min(1, pan)), 0.015);
      }
    }
  }

  clearAudioBuffers() {
    this._cacheGen += 1;
    this.audioBuffers.clear();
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
    return rack && typeof rack.getReductionDb === 'function' ? rack.getReductionDb() : 0;
  }

  setLoopRegion(startStep, endStep) {
    const s = Math.max(0, Math.floor(Number(startStep) || 0));
    const e = Math.max(0, Math.floor(Number(endStep) || 0));
    if (e > s + 3) {
      this.loopStartStep = s;
      this.loopEndStep = e;
    } else {
      this.loopStartStep = 0;
      this.loopEndStep = 0;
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
    const cached = this.audioBuffers.get(audioRef.id);
    if (cached && cached.sha256 === sha) {
      cached.lastUsed = performance.now();
      return cached.buffer;
    }
    const flightKey = `${myCacheGen}:${audioRef.id}:${sha}`;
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
      // Do NOT repopulate cache if clearAudioBuffers() ran while decoding!
      if (myCacheGen !== this._cacheGen) return decoded;
      const bytes = bufferByteSize(decoded);
      if (cached) {
        this._audioCacheBytes = Math.max(0, this._audioCacheBytes - cached.bytes);
      }
      const fits = this._evictAudioCacheIfNeeded(bytes, protectedIds);
      if (!fits) {
        throw new Error(
          `Audio sample "${audioRef.name || audioRef.id}" exceeds the ${Math.round(MAX_AUDIO_CACHE_BYTES / (1024 * 1024))} MiB browser sample cache budget`,
        );
      }
      this.audioBuffers.set(audioRef.id, {
        sha256: sha,
        buffer: decoded,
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
      const rev = createReversedBuffer(this.ctx, entry.buffer);
      const extra = bufferByteSize(rev);
      // Never evict active project samples to cache a reversed variant; return uncached if tight!
      if (this._evictAudioCacheIfNeeded(extra, this._protectedAudioIds)) {
        entry.revBuffer = rev;
        entry.bytes += extra;
        this._audioCacheBytes += extra;
      } else {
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
  }

  _stopMidiNodes() {
    for (const entry of this.activeMidiNodes) {
      for (const s of entry.sources) {
        try { s.stop(); } catch { /* ignore */ }
      }
      for (const n of entry.nodes) {
        try { n.disconnect(); } catch { /* ignore */ }
      }
    }
    this.activeMidiNodes.clear();
  }

  resyncPlayingClips() {
    if (!this.playing || !this.ctx || !this._getSchedule) return;
    const curStep = Math.max(0, this.getFractionalStep());
    this._rescheduleFrom(curStep);
  }

  _stopAudioClips() {
    for (const entry of this.activeSources) {
      try { entry.src.stop(); } catch { /* ignore */ }
      for (const n of entry.nodes) {
        try { n.disconnect(); } catch { /* ignore */ }
      }
    }
    this.activeSources.clear();
  }

  _scheduleAudioWindow(clips, tracks, windowStartSec, windowEndSec, timelineToAudioFn) {
    if (!this.ctx || !Array.isArray(clips) || !clips.length || windowEndSec <= windowStartSec) return;
    const ticksPerSec = (Math.max(20, this.bpm) / 60) * 480;
    const endSongSec = (this.totalSteps * 120) / ticksPerSec;
    const clampedEndSec = Math.min(windowEndSec, endSongSec);
    if (clampedEndSec <= windowStartSec) return;

    const trackMap = new Map((tracks || []).map((t) => [t.id, t]));
    const maxFreq = Math.min(20000, this.ctx.sampleRate * 0.45);

    for (const clip of clips) {
      if (!clip?.audio_ref_id || clip.muted) continue;
      const tr = trackMap.get(clip.track_id);
      if (!tr) continue;
      const buf = this._getBufferForClip(clip.audio_ref_id, Boolean(clip.reverse));
      if (!buf || buf.duration <= 0) continue;

      const cStartSec = (Number(clip.start_tick) || 0) / ticksPerSec;
      const cLenSec = (Number(clip.length_ticks) || 0) / ticksPerSec;
      const cEndSec = Math.min(endSongSec, cStartSec + cLenSec);
      if (cEndSec <= windowStartSec || cStartSec >= clampedEndSec) continue;

      const loopEnabled = Boolean(clip.loop_enabled);
      const rawLoopSec = clip.loop_length_ticks > 0 ? Number(clip.loop_length_ticks) / ticksPerSec : buf.duration;
      const loopPeriodSec = Math.max(0.02, rawLoopSec);
      const clipOffsetSec = (Number(clip.offset_ticks) || 0) / ticksPerSec;
      const fiSec = Math.min(cLenSec * 0.5, (Number(clip.fade_in_ticks) || 0) / ticksPerSec);
      const foSec = Math.min(cLenSec * 0.5, (Number(clip.fade_out_ticks) || 0) / ticksPerSec);
      const clipLinGain = Math.pow(10, (Number(clip.gain_db) || 0) / 20);

      const spawnSegment = (segStartSec, segEndSec, bufOffsetSec) => {
        if (bufOffsetSec >= buf.duration - 0.001) return;
        const maxPlayable = Math.min(segEndSec - segStartSec, buf.duration - bufOffsetSec);
        if (maxPlayable <= 0.002) return;
        const when = timelineToAudioFn(segStartSec);
        if (when + maxPlayable <= this.ctx.currentTime) return;

        const outNode = this.trackOutput(this.ctx, tr.id);
        const src = this.ctx.createBufferSource();
        src.buffer = buf;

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
          const fiM = fiSec > 0.004 ? Math.min(1, Math.max(0, rel / fiSec)) : 1;
          const foM = foSec > 0.004 ? Math.min(1, Math.max(0, (cLenSec - rel) / foSec)) : 1;
          return Math.max(0.0001, clipLinGain * fiM * foM);
        };
        clipGain.gain.setValueAtTime(fadeAt(relStart), when);
        const breakpoints = [];
        if (fiSec > 0.004 && fiSec > relStart && fiSec < relEnd) breakpoints.push(fiSec);
        if (foSec > 0.004 && foStartRel > relStart && foStartRel < relEnd) breakpoints.push(foStartRel);
        breakpoints.sort((a, b) => a - b);
        for (const bp of breakpoints) {
          clipGain.gain.linearRampToValueAtTime(fadeAt(bp), when + (bp - relStart));
        }
        if ((fiSec > 0.004 && relStart < fiSec) || (foSec > 0.004 && relEnd > foStartRel)) {
          clipGain.gain.linearRampToValueAtTime(fadeAt(relEnd), when + maxPlayable);
        }

        head.connect(clipGain).connect(outNode);
        const entry = { src, nodes };
        this.activeSources.add(entry);
        src.onended = () => {
          this.activeSources.delete(entry);
          for (const n of nodes) {
            try { n.disconnect(); } catch { /* ignore */ }
          }
        };
        const safeWhen = Math.max(this.ctx.currentTime, when);
        const late = safeWhen - when;
        if (late >= maxPlayable) return;
        src.start(safeWhen, bufOffsetSec + late, maxPlayable - late);
      };

      if (!loopEnabled) {
        // Trigger once if clip starts inside window OR was already active at seek origin
        const ovStart = Math.max(cStartSec, windowStartSec);
        if (ovStart === cStartSec || (windowStartSec === this._originTimelineSec() && cStartSec < windowStartSec)) {
          const skip = Math.max(0, ovStart - cStartSec);
          spawnSegment(ovStart, cEndSec, clipOffsetSec + skip);
        }
      } else {
        // Schedule each exact loop iteration whose start falls in [windowStartSec, clampedEndSec),
        // plus the partial active iteration if seek landed mid-iteration at transport start.
        const spawnWrapped = (segStartSec, segEndSec, phaseSec) => {
          const totalSeg = segEndSec - segStartSec;
          if (totalSeg <= 0.002) return;
          const firstSpan = Math.min(totalSeg, Math.max(0, loopPeriodSec - phaseSec));
          if (firstSpan > 0.002 && phaseSec < buf.duration - 0.001) {
            spawnSegment(segStartSec, segStartSec + firstSpan, phaseSec);
          }
          const rem = totalSeg - firstSpan;
          if (rem > 0.002) {
            spawnSegment(segStartSec + firstSpan, segEndSec, 0);
          }
        };

        const firstK = Math.max(0, Math.floor((windowStartSec - cStartSec) / loopPeriodSec));
        const lastK = Math.floor((Math.min(clampedEndSec, cEndSec) - cStartSec - 1e-6) / loopPeriodSec);
        const atOrigin = Math.abs(windowStartSec - this._originTimelineSec()) < 1e-6;
        for (let k = firstK; k <= lastK; k += 1) {
          const iterStart = cStartSec + k * loopPeriodSec;
          const iterEnd = Math.min(cEndSec, iterStart + loopPeriodSec);
          if (iterEnd <= windowStartSec || iterStart >= clampedEndSec) continue;
          if (iterStart < windowStartSec) {
            if (!atOrigin) continue;
            const skip = windowStartSec - iterStart;
            const phase = (clipOffsetSec + skip) % loopPeriodSec;
            spawnWrapped(windowStartSec, iterEnd, phase);
          } else {
            const phase = clipOffsetSec % loopPeriodSec;
            spawnWrapped(iterStart, iterEnd, phase);
          }
        }
      }
    }
  }

  _originTimelineSec() {
    return this._originStep * (this.getStepDurationMs() / 1000);
  }

  trackOutput(ctx, trackId) {
    const strip = this._ensureTrackStrip(ctx, trackId);
    const config = this.chains.get(trackId);
    if (!config) return strip.input;
    if (!this.racks.has(trackId)) {
      this.racks.set(trackId, { ...buildRack(ctx, config.chain, strip.input), key: config.key });
    }
    return this.racks.get(trackId).input;
  }

  _pulseMeter(trackId, velocity, gainLevel) {
    if (!trackId) return;
    const meta = this.trackMeta.get(trackId) || { pan: 0 };
    const base = Math.min(1, (velocity / 127) * Math.max(0.15, gainLevel));
    const panL = Math.min(1, 1 - Math.max(0, meta.pan * 0.55));
    const panR = Math.min(1, 1 - Math.max(0, -meta.pan * 0.55));
    const prev = this._transientPeaks.get(trackId) || { l: 0, r: 0 };
    this._transientPeaks.set(trackId, {
      l: Math.max(prev.l, base * panL),
      r: Math.max(prev.r, base * panR),
    });
  }

  playNote(voice, midi, durationSec = 0.25, velocity = 90, gainLevel = 0.7, trackId, when = null) {
    const ctx = this.ensureCtx();
    const now = Number.isFinite(when) ? Math.max(ctx.currentTime, when) : ctx.currentTime;
    const meta = this.trackMeta.get(trackId);
    const liveGain = meta ? meta.gain : gainLevel;
    if (liveGain <= 0 || velocity <= 0) return;
    const output = this.trackOutput(ctx, trackId);
    // Track gain is applied by persistent strip.mixGain when trackId is present.
    const vol = Math.max(0.02, Math.min(0.95, (velocity / 127) * (trackId ? 0.36 : liveGain * 0.36)));
    this._pulseMeter(trackId, velocity, liveGain);

    if (voice === 'drums') {
      this._playDrum(ctx, now, midi, vol, output);
      return;
    }

    const freq = this.midiToFreq(midi);
    const dur = Math.max(0.07, durationSec);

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

  _playDrum(ctx, now, midi, vol, output) {
    const mod = midi % 12;
    if (mod === 0 || mod === 1) {
      const osc = ctx.createOscillator();
      const g = ctx.createGain();
      osc.type = 'sine';
      osc.frequency.setValueAtTime(155, now);
      osc.frequency.exponentialRampToValueAtTime(42, now + 0.12);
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
      for (let i = 0; i < len; i++) data[i] = (Math.random() * 2 - 1) * Math.pow(1 - i / len, 1.4);
      const src = ctx.createBufferSource();
      src.buffer = buf;
      const bp = ctx.createBiquadFilter();
      bp.type = 'bandpass';
      bp.frequency.setValueAtTime(mod === 4 ? 1900 : 1400, now);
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
      const isOpen = mod === 8 || mod === 9 || mod === 10;
      const dur = isOpen ? 0.19 : 0.052;
      const len = Math.floor(ctx.sampleRate * dur);
      const buf = ctx.createBuffer(1, len, ctx.sampleRate);
      const data = buf.getChannelData(0);
      for (let i = 0; i < len; i++) data[i] = (Math.random() * 2 - 1) * Math.pow(1 - i / len, isOpen ? 1.8 : 1.1);
      const src = ctx.createBufferSource();
      src.buffer = buf;
      const hp = ctx.createBiquadFilter();
      hp.type = 'highpass';
      hp.frequency.setValueAtTime(isOpen ? 5600 : 7200, now);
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
    osc.connect(g).connect(this.masterGain || ctx.destination);
    this._trackMidiVoice([osc], [osc, g]);
    osc.start(now);
    osc.stop(now + 0.04);
  }

  getStepDurationMs() {
    return (60 / Math.max(20, this.bpm) / 4) * 1000;
  }

  _effectiveLoopBounds() {
    const total = Math.max(1, this.totalSteps);
    if (this.loop && this.loopEndStep > this.loopStartStep + 3 && this.loopStartStep < total) {
      const s = Math.max(0, this.loopStartStep);
      const e = Math.min(total, this.loopEndStep);
      if (e > s + 3) return { start: s, end: e, len: e - s };
    }
    return { start: 0, end: total, len: total };
  }

  getFractionalStep() {
    if (!this.playing || !this.ctx) return -1;
    const stepSec = this.getStepDurationMs() / 1000;
    const elapsedSteps = Math.max(0, (this.ctx.currentTime - this._originAudioTime) / stepSec);
    const total = Math.max(1, this.totalSteps);
    const raw = this._originStep + elapsedSteps;
    if (this.loop) {
      const { start, end, len } = this._effectiveLoopBounds();
      if (raw >= start && this.loopEndStep > this.loopStartStep + 3) {
        return start + (((raw - start) % len) + len) % len;
      }
      if (raw < end) return raw % total;
      return start + (((raw - start) % len) + len) % len;
    }
    return Math.min(total - 0.001, raw);
  }

  _rmsFromAnalyser(analyser, buf) {
    if (!analyser) return 0;
    analyser.getFloatTimeDomainData(buf);
    let sum = 0;
    let peak = 0;
    for (let i = 0; i < buf.length; i += 1) {
      const v = buf[i];
      sum += v * v;
      const a = Math.abs(v);
      if (a > peak) peak = a;
    }
    const rms = Math.sqrt(sum / buf.length);
    return Math.min(1, Math.max(rms * 2.4, peak * 1.15));
  }

  getMasterMeter() {
    let sumL = 0;
    let sumR = 0;
    for (const p of this._transientPeaks.values()) {
      sumL += p.l * 0.45;
      sumR += p.r * 0.45;
    }
    const fallbackL = Math.min(0.96, sumL * this.masterVolume);
    const fallbackR = Math.min(0.96, sumR * this.masterVolume);
    if (!this.ctx || !this.analyserL || !this.analyserR) {
      return { l: fallbackL, r: fallbackR };
    }
    return {
      l: Math.min(1, Math.max(this._rmsFromAnalyser(this.analyserL, this._meterBufL), fallbackL)),
      r: Math.min(1, Math.max(this._rmsFromAnalyser(this.analyserR, this._meterBufR), fallbackR)),
    };
  }

  getTrackMeter(trackId) {
    const transient = this._transientPeaks.get(trackId);
    let tl = 0;
    let tr = 0;
    if (transient) {
      tl = transient.l;
      tr = transient.r;
      transient.l *= 0.84;
      transient.r *= 0.84;
      if (transient.l < 0.005 && transient.r < 0.005) this._transientPeaks.delete(trackId);
    }
    const strip = this.trackStrips.get(trackId);
    if (!strip?.analyser) return { l: tl, r: tr };
    const sig = this._rmsFromAnalyser(strip.analyser, this._meterBuf);
    const meta = this.trackMeta.get(trackId) || { pan: 0 };
    const panL = Math.min(1, 1 - Math.max(0, meta.pan * 0.55));
    const panR = Math.min(1, 1 - Math.max(0, -meta.pan * 0.55));
    return {
      l: Math.min(1, Math.max(sig * panL, tl)),
      r: Math.min(1, Math.max(sig * panR, tr)),
    };
  }

  getScopeBuffers(timeOut, freqOut) {
    if (!this.ctx || !this.masterAnalyser) return false;
    this.masterAnalyser.getFloatTimeDomainData(timeOut);
    this.masterAnalyser.getByteFrequencyData(freqOut);
    return true;
  }

  _rescheduleFrom(startStep) {
    if (!this.ctx) return;
    this._stopAudioClips();
    this._stopMidiNodes();
    const total = Math.max(1, this.totalSteps);
    const stepSec = this.getStepDurationMs() / 1000;
    // Preserve exact fractional position so live reload/BPM changes NEVER rewind or retrigger notes!
    const clampedStep = Math.max(0, Math.min(total - 1e-4, Number(startStep) || 0));
    this._originStep = clampedStep;
    this._originAudioTime = this.ctx.currentTime + 0.015;
    this._scheduledStep = Math.ceil(clampedStep - 1e-9);
    this._lastReportedStep = clampedStep > Math.floor(clampedStep) + 1e-9 ? Math.floor(clampedStep) : -1;
    this._clipCursorSec = clampedStep * stepSec;
    this._clipLoopEpoch = 0;
    this.step = Math.floor(clampedStep);
    // Eagerly instantiate track strips & snap exact initial automation BEFORE frame 0!
    for (const trackId of this.trackMeta.keys()) {
      this._ensureTrackStrip(this.ctx, trackId);
    }
    this._syncAllStripMixers();
    this.applyAutomationAtStep(clampedStep, this.ctx.currentTime, true);
    this._pumpScheduler();
  }

  _pumpScheduler() {
    if (!this.playing || !this.ctx) return;
    const now = this.ctx.currentTime;
    const horizon = now + LOOKAHEAD_SEC;
    const stepSec = this.getStepDurationMs() / 1000;
    const total = Math.max(1, this.totalSteps);
    const songDurSec = total * stepSec;

    // 1. Report current audible playhead step (derived from AudioContext clock, zero drift!)
    const curStepFloat = this.getFractionalStep();
    const curWholeStep = Math.max(0, Math.floor(curStepFloat));
    if (!this.loop && now >= this._originAudioTime + (total - this._originStep) * stepSec) {
      this.stop();
      return;
    }
    if (curWholeStep !== this._lastReportedStep) {
      this._lastReportedStep = curWholeStep;
      this.step = curWholeStep;
      const curEvs = this._getSchedule ? this._getSchedule(curWholeStep) : [];
      this.onStep?.(curWholeStep, curEvs);
    }

    // 2. Rolling lookahead schedule for MIDI notes, metronome & automation on exact AudioContext clock
    const { start: mLoopS, end: mLoopE, len: mLoopLen } = this._effectiveLoopBounds();
    let guard = 0;
    while (guard < 64) {
      guard += 1;
      const deltaSteps = this._scheduledStep - this._originStep;
      const evAudioTime = this._originAudioTime + deltaSteps * stepSec;
      if (evAudioTime > horizon) break;
      if (!this.loop && this._scheduledStep >= total) break;
      const modStep = (this.loop && this.loopEndStep > this.loopStartStep + 3 && this._scheduledStep >= mLoopS)
        ? (mLoopS + (((this._scheduledStep - mLoopS) % mLoopLen) + mLoopLen) % mLoopLen)
        : (((this._scheduledStep % total) + total) % total);

      // Skip firing stale missed steps if tab stalled > 150ms in background (keeps MIDI locked to audio!)
      if (evAudioTime >= now - 0.12) {
        this.applyAutomationAtStep(modStep, evAudioTime);
        if (this.metronome && modStep % 4 === 0) {
          this._click(modStep % 16 === 0, evAudioTime);
        }
        const events = this._getSchedule ? this._getSchedule(modStep) : [];
        for (const ev of events) {
          this.playNote(
            ev.voice,
            ev.pitch,
            Math.max(stepSec, (ev.lengthTicks / 120) * stepSec),
            ev.velocity,
            ev.gain,
            ev.trackId,
            evAudioTime,
          );
        }
      }
      this._scheduledStep += 1;
    }

    // 3. Rolling lookahead schedule for Audio Clips (supports custom Loop Region!)
    if (this._clipProvider) {
      const { clips, tracks } = this._clipProvider();
      const { start: loopS, end: loopE } = this._effectiveLoopBounds();
      const loopStartSec = loopS * stepSec;
      const loopEndSec = loopE * stepSec;
      const loopDurSec = Math.max(0.05, loopEndSec - loopStartSec);
      const targetElapsedSec = Math.max(0, horizon - this._originAudioTime);
      const targetTotalTimelineSec = this._originStep * stepSec + targetElapsedSec;
      let clipGuard = 0;
      while (clipGuard < 8) {
        clipGuard += 1;
        const curAbsSec = this._clipLoopEpoch === 0
          ? this._clipCursorSec
          : (loopEndSec + (this._clipLoopEpoch - 1) * loopDurSec + (this._clipCursorSec - loopStartSec));
        if (curAbsSec >= targetTotalTimelineSec) break;
        const epochEndAbsSec = this._clipLoopEpoch === 0
          ? loopEndSec
          : (loopEndSec + this._clipLoopEpoch * loopDurSec);
        const sliceEndAbsSec = Math.min(targetTotalTimelineSec, epochEndAbsSec);
        const winStart = this._clipCursorSec;
        const winEnd = winStart + (sliceEndAbsSec - curAbsSec);
        const absBaseOffset = curAbsSec - winStart;
        this._scheduleAudioWindow(clips, tracks, winStart, winEnd, (tlSec) => (
          this._originAudioTime + (absBaseOffset + tlSec - this._originStep * stepSec)
        ));
        if (sliceEndAbsSec >= epochEndAbsSec - 1e-9) {
          if (!this.loop) {
            this._clipCursorSec = loopEndSec;
            break;
          }
          this._clipLoopEpoch += 1;
          this._clipCursorSec = loopStartSec;
        } else {
          this._clipCursorSec = winEnd;
        }
      }
    }
  }

  start(getSchedule, startStep = 0, getAudioClips = null) {
    this.ensureCtx();
    this.stop();
    this.playing = true;
    this._getSchedule = typeof getSchedule === 'function' ? getSchedule : () => [];
    this._clipProvider = typeof getAudioClips === 'function' ? getAudioClips : null;
    this._rescheduleFrom(startStep);
    this.timer = setInterval(() => this._pumpScheduler(), SCHEDULER_INTERVAL_MS);
  }

  stop() {
    this.playing = false;
    this._stopAudioClips();
    this._stopMidiNodes();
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
