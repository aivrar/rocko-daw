// Zero-dependency polyphonic Web Audio synthesizer, stereo bus metering & transport for Rocko DAW.
import { buildRack } from './fx_rack.js';

export class DawAudioEngine {
  constructor() {
    this.ctx = null;
    this.playing = false;
    this.loop = true;
    this.metronome = false;
    this.bpm = 128;
    this.step = 0;
    this.totalSteps = 64;
    this.timer = null;
    this.lastStepAt = 0;
    this.onStep = null;

    this.masterVolume = 0.88;
    this.masterGain = null;
    this.masterLimiter = null;
    this.masterAnalyser = null;
    this.splitter = null;
    this.analyserL = null;
    this.analyserR = null;

    this.racks = new Map();
    this.chains = new Map();
    this.trackStrips = new Map();
    this.trackMeta = new Map();

    // Scratch buffers for metering
    this._meterBuf = new Float32Array(256);
    this._meterBufL = new Float32Array(256);
    this._meterBufR = new Float32Array(256);
    this._transientPeaks = new Map(); // trackId -> { l, r } fallback boost for short percussive hits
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

  setTrackRacks(tracks) {
    const keepIds = new Set();
    this.chains = new Map();
    this.trackMeta = new Map();
    for (const track of tracks) {
      keepIds.add(track.id);
      this.trackMeta.set(track.id, {
        gain: Number.isFinite(track.gain) ? track.gain : 0.8,
        pan: Number.isFinite(track.pan) ? Math.max(-1, Math.min(1, track.pan)) : 0,
      });
      if (Array.isArray(track.fx_chain) && track.fx_chain.length) {
        this.chains.set(track.id, { chain: track.fx_chain, key: JSON.stringify(track.fx_chain) });
      }
      const strip = this.trackStrips.get(track.id);
      if (strip && this.ctx) {
        const meta = this.trackMeta.get(track.id);
        if (strip.panner) strip.panner.pan.setTargetAtTime(meta.pan, this.ctx.currentTime, 0.015);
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
  }

  setTrackPan(trackId, pan) {
    const clamped = Math.max(-1, Math.min(1, Number(pan) || 0));
    const meta = this.trackMeta.get(trackId) || { gain: 0.8, pan: 0 };
    meta.pan = clamped;
    this.trackMeta.set(trackId, meta);
    const strip = this.trackStrips.get(trackId);
    if (strip?.panner && this.ctx) {
      strip.panner.pan.setTargetAtTime(clamped, this.ctx.currentTime, 0.015);
    }
  }

  setTrackGain(trackId, gain) {
    const clamped = Math.max(0, Math.min(1.2, Number(gain) || 0));
    const meta = this.trackMeta.get(trackId) || { gain: 0.8, pan: 0 };
    meta.gain = clamped;
    this.trackMeta.set(trackId, meta);
  }

  _ensureTrackStrip(ctx, trackId) {
    if (!trackId) return { input: this.masterGain || ctx.destination };
    let strip = this.trackStrips.get(trackId);
    if (!strip) {
      const input = ctx.createGain();
      const panner = typeof ctx.createStereoPanner === 'function' ? ctx.createStereoPanner() : null;
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 256;
      const meta = this.trackMeta.get(trackId) || { pan: 0 };
      if (panner) {
        panner.pan.value = meta.pan;
        input.connect(panner);
        panner.connect(analyser);
      } else {
        input.connect(analyser);
      }
      analyser.connect(this.masterGain || ctx.destination);
      strip = {
        input,
        panner,
        analyser,
        dispose() {
          try { input.disconnect(); } catch { /* ignore */ }
          try { panner?.disconnect(); } catch { /* ignore */ }
          try { analyser.disconnect(); } catch { /* ignore */ }
        },
      };
      this.trackStrips.set(trackId, strip);
    }
    return strip;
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

  playNote(voice, midi, durationSec = 0.25, velocity = 90, gainLevel = 0.7, trackId) {
    const ctx = this.ensureCtx();
    const now = ctx.currentTime;
    const liveGain = this.trackMeta.get(trackId)?.gain ?? gainLevel;
    if (liveGain <= 0 || velocity <= 0) return;
    const output = this.trackOutput(ctx, trackId);
    const vol = Math.max(0.02, Math.min(0.95, (velocity / 127) * liveGain * 0.36));
    this._pulseMeter(trackId, velocity, liveGain);

    if (voice === 'drums') {
      this._playDrum(ctx, now, midi, vol, output);
      return;
    }

    const freq = this.midiToFreq(midi);
    const dur = Math.max(0.07, durationSec);

    if (voice === 'bass') {
      // Punchy cyber-techno saw + sub-octave sine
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
      filt.Q.setValueAtTime(3.2, now);
      filt.frequency.setValueAtTime(1400, now);
      filt.frequency.exponentialRampToValueAtTime(220, now + Math.min(0.18, dur));

      amp.gain.setValueAtTime(0.0001, now);
      amp.gain.linearRampToValueAtTime(vol * 1.15, now + 0.008);
      amp.gain.exponentialRampToValueAtTime(0.0001, now + dur + 0.04);

      osc1.connect(filt);
      oscSub.connect(subGain).connect(filt);
      filt.connect(amp).connect(output);
      osc1.onended = () => {
        osc1.disconnect(); oscSub.disconnect(); subGain.disconnect(); filt.disconnect(); amp.disconnect();
      };
      osc1.start(now);
      oscSub.start(now);
      osc1.stop(now + dur + 0.06);
      oscSub.stop(now + dur + 0.06);
      return;
    }

    if (voice === 'pad') {
      // Wide detuned 3-oscillator atmospheric pad
      const oscA = ctx.createOscillator();
      const oscB = ctx.createOscillator();
      const filt = ctx.createBiquadFilter();
      const amp = ctx.createGain();

      oscA.type = 'sawtooth';
      oscB.type = 'triangle';
      oscA.frequency.setValueAtTime(freq, now);
      oscB.frequency.setValueAtTime(freq * 1.005, now);

      filt.type = 'lowpass';
      filt.Q.setValueAtTime(1.1, now);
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
      oscA.onended = () => { oscA.disconnect(); oscB.disconnect(); filt.disconnect(); amp.disconnect(); };
      oscA.start(now);
      oscB.start(now);
      oscA.stop(now + dur + 0.32);
      oscB.stop(now + dur + 0.32);
      return;
    }

    if (voice === 'arp') {
      // Crisp resonant emerald pluck
      const osc = ctx.createOscillator();
      const filt = ctx.createBiquadFilter();
      const amp = ctx.createGain();
      osc.type = 'sawtooth';
      osc.frequency.setValueAtTime(freq, now);
      filt.type = 'lowpass';
      filt.Q.setValueAtTime(4.2, now);
      filt.frequency.setValueAtTime(4200, now);
      filt.frequency.exponentialRampToValueAtTime(560, now + Math.min(0.16, dur));

      amp.gain.setValueAtTime(0.0001, now);
      amp.gain.linearRampToValueAtTime(vol * 0.82, now + 0.005);
      amp.gain.exponentialRampToValueAtTime(0.0001, now + Math.max(0.12, dur * 0.95));

      osc.connect(filt).connect(amp).connect(output);
      osc.onended = () => { osc.disconnect(); filt.disconnect(); amp.disconnect(); };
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
      osc.onended = () => { osc.disconnect(); over.disconnect(); overGain.disconnect(); filt.disconnect(); amp.disconnect(); };
      osc.start(now);
      over.start(now);
      osc.stop(now + dur + 0.18);
      over.stop(now + dur + 0.18);
      return;
    }

    // Default 'synth' lead: detuned twin saw+square with expressive filter
    const osc1 = ctx.createOscillator();
    const osc2 = ctx.createOscillator();
    const filt = ctx.createBiquadFilter();
    const amp = ctx.createGain();
    osc1.type = 'sawtooth';
    osc2.type = 'square';
    osc1.frequency.setValueAtTime(freq, now);
    osc2.frequency.setValueAtTime(freq * 1.004, now);
    filt.type = 'lowpass';
    filt.Q.setValueAtTime(2.6, now);
    filt.frequency.setValueAtTime(3400, now);
    filt.frequency.exponentialRampToValueAtTime(1100, now + Math.min(0.24, dur));

    amp.gain.setValueAtTime(0.0001, now);
    amp.gain.linearRampToValueAtTime(vol * 0.85, now + 0.01);
    amp.gain.exponentialRampToValueAtTime(0.0001, now + dur + 0.06);

    osc1.connect(filt);
    osc2.connect(filt);
    filt.connect(amp).connect(output);
    osc1.onended = () => { osc1.disconnect(); osc2.disconnect(); filt.disconnect(); amp.disconnect(); };
    osc1.start(now);
    osc2.start(now);
    osc1.stop(now + dur + 0.08);
    osc2.stop(now + dur + 0.08);
  }

  _playDrum(ctx, now, midi, vol, output) {
    const mod = midi % 12;
    if (mod === 0 || mod === 1) {
      // Punchy techno kick
      const osc = ctx.createOscillator();
      const g = ctx.createGain();
      osc.type = 'sine';
      osc.frequency.setValueAtTime(155, now);
      osc.frequency.exponentialRampToValueAtTime(42, now + 0.12);
      g.gain.setValueAtTime(vol * 1.55, now);
      g.gain.exponentialRampToValueAtTime(0.0001, now + 0.22);
      osc.connect(g).connect(output);
      osc.onended = () => { osc.disconnect(); g.disconnect(); };
      osc.start(now);
      osc.stop(now + 0.24);
    } else if (mod === 2 || mod === 4) {
      // Layered snare / clap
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
      src.onended = () => { src.disconnect(); bp.disconnect(); g.disconnect(); };
      src.start(now);

      const body = ctx.createOscillator();
      const bg = ctx.createGain();
      body.type = 'triangle';
      body.frequency.setValueAtTime(195, now);
      body.frequency.exponentialRampToValueAtTime(110, now + 0.08);
      bg.gain.setValueAtTime(vol * 0.6, now);
      bg.gain.exponentialRampToValueAtTime(0.0001, now + 0.09);
      body.connect(bg).connect(output);
      body.onended = () => { body.disconnect(); bg.disconnect(); };
      body.start(now);
      body.stop(now + 0.1);
    } else {
      // Closed vs Open hi-hat / perc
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
      src.onended = () => { src.disconnect(); hp.disconnect(); g.disconnect(); };
      src.start(now);
    }
  }

  _click(accent) {
    const ctx = this.ensureCtx();
    const now = ctx.currentTime;
    const osc = ctx.createOscillator();
    const g = ctx.createGain();
    osc.frequency.setValueAtTime(accent ? 1320 : 880, now);
    g.gain.setValueAtTime(0.09, now);
    g.gain.exponentialRampToValueAtTime(0.0001, now + 0.03);
    osc.connect(g).connect(this.masterGain || ctx.destination);
    osc.onended = () => { osc.disconnect(); g.disconnect(); };
    osc.start(now);
    osc.stop(now + 0.04);
  }

  getStepDurationMs() {
    return (60 / Math.max(20, this.bpm) / 4) * 1000;
  }

  getFractionalStep() {
    if (!this.playing) return -1;
    const stepMs = this.getStepDurationMs();
    const elapsed = Math.max(0, performance.now() - this.lastStepAt);
    const frac = Math.min(0.999, elapsed / stepMs);
    const active = (this.step - 1 + this.totalSteps) % this.totalSteps;
    return active + frac;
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

  start(getSchedule, startStep = 0) {
    this.ensureCtx();
    this.stop();
    this.playing = true;
    this.step = Math.max(0, Math.min(this.totalSteps - 1, startStep));
    const tick = () => {
      if (!this.playing) return;
      const stepMs = this.getStepDurationMs();
      const stepSec = stepMs / 1000;
      const cur = this.step;
      this.lastStepAt = performance.now();
      if (this.metronome && cur % 4 === 0) {
        this._click(cur % 16 === 0);
      }
      const events = getSchedule(cur);
      for (const ev of events) {
        this.playNote(
          ev.voice,
          ev.pitch,
          Math.max(stepSec, (ev.lengthTicks / 120) * stepSec),
          ev.velocity,
          ev.gain,
          ev.trackId,
        );
      }
      this.step = (cur + 1) % this.totalSteps;
      this.onStep?.(cur, events);
      if (!this.loop && cur + 1 >= this.totalSteps) {
        this.timer = setTimeout(() => this.stop(), stepMs);
        return;
      }
      this.timer = setTimeout(tick, stepMs);
    };
    tick();
  }

  stop() {
    this.playing = false;
    if (this.timer) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    this.step = 0;
    this.onStep?.(-1, []);
  }
}
