// Zero-dependency polyphonic Web Audio synthesizer & transport for Rocko DAW.
export class DawAudioEngine {
  constructor() {
    this.ctx = null;
    this.playing = false;
    this.loop = true;
    this.metronome = false;
    this.bpm = 120;
    this.step = 0;
    this.totalSteps = 32; // 2 bars of 16th notes (120 ticks/step at 480 PPQ)
    this.timer = null;
    this.onStep = null;
  }

  ensureCtx() {
    if (!this.ctx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      this.ctx = new AC();
    }
    if (this.ctx.state === 'suspended') this.ctx.resume();
    return this.ctx;
  }

  midiToFreq(midi) {
    return 440 * Math.pow(2, (midi - 69) / 12);
  }

  playNote(voice, midi, durationSec = 0.25, velocity = 90, gainLevel = 0.7) {
    const ctx = this.ensureCtx();
    const now = ctx.currentTime;
    const vol = Math.max(0.02, Math.min(1, (velocity / 127) * gainLevel * 0.35));

    if (voice === 'drums') {
      this._playDrum(ctx, now, midi, vol);
      return;
    }

    const osc = ctx.createOscillator();
    const filt = ctx.createBiquadFilter();
    const amp = ctx.createGain();

    if (voice === 'bass') {
      osc.type = 'sawtooth';
      filt.type = 'lowpass';
      filt.frequency.setValueAtTime(520, now);
    } else if (voice === 'piano') {
      osc.type = 'triangle';
      filt.type = 'lowpass';
      filt.frequency.setValueAtTime(2800, now);
    } else {
      osc.type = 'square';
      filt.type = 'lowpass';
      filt.frequency.setValueAtTime(1600, now);
    }

    osc.frequency.setValueAtTime(this.midiToFreq(midi), now);
    amp.gain.setValueAtTime(0.0001, now);
    amp.gain.linearRampToValueAtTime(vol, now + 0.01);
    amp.gain.exponentialRampToValueAtTime(0.0001, now + Math.max(0.06, durationSec));

    osc.connect(filt);
    filt.connect(amp);
    amp.connect(ctx.destination);
    osc.start(now);
    osc.stop(now + Math.max(0.08, durationSec + 0.03));
  }

  _playDrum(ctx, now, midi, vol) {
    const mod = midi % 12;
    if (mod === 0 || mod === 1) {
      // Kick
      const osc = ctx.createOscillator();
      const g = ctx.createGain();
      osc.type = 'sine';
      osc.frequency.setValueAtTime(140, now);
      osc.frequency.exponentialRampToValueAtTime(42, now + 0.14);
      g.gain.setValueAtTime(vol * 1.4, now);
      g.gain.exponentialRampToValueAtTime(0.0001, now + 0.18);
      osc.connect(g);
      g.connect(ctx.destination);
      osc.start(now);
      osc.stop(now + 0.2);
    } else if (mod === 2 || mod === 4) {
      // Snare noise burst
      const len = Math.floor(ctx.sampleRate * 0.12);
      const buf = ctx.createBuffer(1, len, ctx.sampleRate);
      const data = buf.getChannelData(0);
      for (let i = 0; i < len; i++) data[i] = (Math.random() * 2 - 1) * (1 - i / len);
      const src = ctx.createBufferSource();
      src.buffer = buf;
      const g = ctx.createGain();
      g.gain.setValueAtTime(vol, now);
      g.gain.exponentialRampToValueAtTime(0.0001, now + 0.12);
      src.connect(g);
      g.connect(ctx.destination);
      src.start(now);
    } else {
      // Hi-hat / perc
      const len = Math.floor(ctx.sampleRate * 0.05);
      const buf = ctx.createBuffer(1, len, ctx.sampleRate);
      const data = buf.getChannelData(0);
      for (let i = 0; i < len; i++) data[i] = (Math.random() * 2 - 1) * (1 - i / len);
      const src = ctx.createBufferSource();
      src.buffer = buf;
      const hp = ctx.createBiquadFilter();
      hp.type = 'highpass';
      hp.frequency.setValueAtTime(6000, now);
      const g = ctx.createGain();
      g.gain.setValueAtTime(vol * 0.6, now);
      g.gain.exponentialRampToValueAtTime(0.0001, now + 0.05);
      src.connect(hp);
      hp.connect(g);
      g.connect(ctx.destination);
      src.start(now);
    }
  }

  _click(accent) {
    const ctx = this.ensureCtx();
    const now = ctx.currentTime;
    const osc = ctx.createOscillator();
    const g = ctx.createGain();
    osc.frequency.setValueAtTime(accent ? 1200 : 880, now);
    g.gain.setValueAtTime(0.08, now);
    g.gain.exponentialRampToValueAtTime(0.0001, now + 0.03);
    osc.connect(g);
    g.connect(ctx.destination);
    osc.start(now);
    osc.stop(now + 0.04);
  }

  start(getSchedule) {
    this.ensureCtx();
    this.stop();
    this.playing = true;
    this.step = 0;
    const tick = () => {
      if (!this.playing) return;
      const stepMs = (60 / this.bpm / 4) * 1000;
      const stepSec = stepMs / 1000;
      if (this.metronome && this.step % 4 === 0) {
        this._click(this.step % 16 === 0);
      }
      const events = getSchedule(this.step);
      for (const ev of events) {
        this.playNote(ev.voice, ev.pitch, Math.max(stepSec, (ev.lengthTicks / 120) * stepSec), ev.velocity, ev.gain);
      }
      this.onStep?.(this.step);
      this.step += 1;
      if (this.step >= this.totalSteps) {
        if (this.loop) {
          this.step = 0;
        } else {
          this.stop();
          return;
        }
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
    this.onStep?.(-1);
  }
}
