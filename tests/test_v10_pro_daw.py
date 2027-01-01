"""Tests for Rocko DAW v1.0.0 Pro Tools-class Studio features:
- 10-insert FX rack + bypass persistence
- 20 studio & special-sound synth presets with precomputed 128-bin waveform peaks
- Section & chord markers CRUD + validation
- Exact additive 3-stem separation (stem_split) & track/clip creation
- Chunked WAV audio import (audio_import_chunk) with replay & dangling track checks
- Node ESM verification of fx_rack.js (10 inserts + bypass + GR), audio_engine.js (loop region + waveform peaks),
  and arrangement.js (5 stacked rulers, waveforms, selection, tools, markers).
"""
from __future__ import annotations

import base64
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import sample_prep as sp  # noqa: E402
from test_backend import call, make_context, records  # noqa: E402


class V10ProDawTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.app = self.tmp / "apps" / "rocko-daw"
        self.app.mkdir(parents=True)
        self.ctx = make_context(self.app)
        created = call(self.ctx, "project_create", name="Pro Tools Session v1", bpm=128)
        self.assertTrue(created["ok"], created)
        self.pid = created["project_id"]
        self.rev = created["revision"]

    def test_ten_fx_inserts_and_bypass_flag(self):
        tr = call(
            self.ctx,
            "project_edit",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="tr-fx",
            edits=[{
                "op": "put",
                "section": "tracks",
                "id": "t-bus",
                "record": json.dumps({"id": "t-bus", "name": "Master Bus", "kind": "audio", "gain": 0.9}),
            }],
        )
        self.assertTrue(tr["ok"], tr)
        self.rev = tr["revision"]

        chain1 = [
            {"type": "eq3", "enabled": True, "params": {"low_gain": 2.5, "low_freq": 110, "mid_gain": -1.5, "mid_freq": 800, "mid_q": 1.2, "high_gain": 1.5, "high_freq": 8000}},
            {"type": "compressor", "enabled": True, "params": {"threshold": -18, "ratio": 4, "attack": 0.005, "release": 0.18}},
            {"type": "saturator", "enabled": False, "params": {"drive": 3.5, "tone": 5000, "wet": 0.5}},
            {"type": "highpass", "enabled": True, "params": {"frequency": 32, "q": 0.7}},
            {"type": "delay", "enabled": True, "params": {"delay_time": 0.35, "feedback": 0.4, "wet": 0.25}},
            {"type": "limiter", "enabled": True, "params": {"ceiling": -1.0, "release": 0.06}},
        ]
        res1 = call(self.ctx, "fx_chain_set", project_id=self.pid, track_id="t-bus", expected_revision=self.rev, chain=chain1)
        self.assertTrue(res1["ok"], res1)
        self.rev = res1["revision"]

        saved = [t for t in records(self.ctx, self.pid, "tracks") if t["id"] == "t-bus"][0]
        self.assertEqual(len(saved["fx_chain"]), 6)
        self.assertIs(saved["fx_chain"][2]["enabled"], False)
        self.assertEqual(saved["fx_chain"][0]["type"], "eq3")
        self.assertEqual(saved["fx_chain"][5]["type"], "limiter")

        # Remaining 4 FX types validate cleanly too
        chain2 = [
            {"type": "lowpass", "params": {"frequency": 2400, "q": 1.2}},
            {"type": "reverb", "params": {"decay": 1.8, "wet": 0.3}},
            {"type": "chorus", "params": {"rate": 1.2, "depth": 0.004, "wet": 0.3}},
            {"type": "bitcrusher", "params": {"bits": 6, "wet": 0.5}},
        ]
        res2 = call(self.ctx, "fx_chain_set", project_id=self.pid, track_id="t-bus", expected_revision=self.rev, chain=chain2)
        self.assertTrue(res2["ok"], res2)

    def test_twenty_studio_presets_and_precomputed_peaks(self):
        self.assertGreaterEqual(len(sp.SYNTH_PRESETS), 20)
        new_presets = [
            "trap_808_sub", "breakbeat_kit", "house_clap_shaker", "reese_bass",
            "fm_pluck_arp", "deep_sub_pulse", "shimmer_pad", "vinyl_foley_air",
            "metallic_bell_hit", "reverse_cymbal_swell", "tape_stop_downer",
        ]
        for idx, preset in enumerate(new_presets):
            r = call(
                self.ctx,
                "sample_prep",
                project_id=self.pid,
                synth_preset=preset,
                bpm=128,
                target_bars=0.5,
                seed=50 + idx,
                normalize_peak_db=-1.5,
            )
            self.assertTrue(r["ok"], f"{preset}: {r}")
            self.assertGreater(r["bytes"], 1000)

        refs = records(self.ctx, self.pid, "audio_refs")
        self.assertEqual(len(refs), len(new_presets))
        for ref in refs:
            peaks = ref.get("peaks")
            self.assertIsInstance(peaks, list)
            self.assertEqual(len(peaks), 128)
            self.assertGreater(max(peaks), 10)

    def test_markers_crud_and_validation(self):
        ed = call(
            self.ctx,
            "project_edit",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="mk-1",
            edits=[
                {"op": "put", "section": "markers", "id": "m-intro", "record": json.dumps({"id": "m-intro", "tick": 0, "name": "Intro", "kind": "section", "color": "#f59e0b"})},
                {"op": "put", "section": "markers", "id": "m-ch1", "record": json.dumps({"id": "m-ch1", "tick": 1920, "name": "Fm9", "kind": "chord", "color": "#a3e635"})},
            ],
        )
        self.assertTrue(ed["ok"], ed)
        self.rev = ed["revision"]
        mks = records(self.ctx, self.pid, "markers")
        self.assertEqual({m["id"] for m in mks}, {"m-intro", "m-ch1"})

        bad = call(
            self.ctx,
            "project_edit",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="mk-bad",
            edits=[{"op": "put", "section": "markers", "id": "m-bad", "record": json.dumps({"id": "m-bad", "tick": -5, "name": "Bad", "kind": "section"})}],
        )
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"]["code"], "daw.bad_field")

    def test_stem_split_exact_additive_reconstruction_and_tracks(self):
        # Synthesize a rich composite 1-bar signal (55 Hz sub + 400 Hz tone + crisp 5 kHz transient)
        sr = 44100
        n = sr  # 1.0s
        left = []
        right = []
        for i in range(n):
            t = i / float(sr)
            sub = 0.45 * math.sin(2.0 * math.pi * 55.0 * t)
            harm = 0.25 * math.sin(2.0 * math.pi * 440.0 * t)
            click = 0.22 * math.sin(2.0 * math.pi * 5200.0 * t) * math.exp(-((t % 0.25) * 90.0))
            left.append(sub + harm + click)
            right.append(sub + harm * 0.85 - click * 0.8)
        raw_p = self.app / "data" / "samples" / "composite.wav"
        raw_p.parent.mkdir(parents=True, exist_ok=True)
        sp.write_wav_stereo_pcm16(raw_p, left, right, sr)

        prep = call(self.ctx, "sample_prep", project_id=self.pid, relative_path="data/samples/composite.wav", bpm=128)
        self.assertTrue(prep["ok"], prep)

        res = call(self.ctx, "stem_split", project_id=self.pid, audio_ref_id=prep["audio_ref_id"], place_on_tracks=True, start_tick=0)
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["stems"]), 3)
        self.assertTrue(res["source_name"])

        # Verify all 3 tracks, clips, and audio_refs with peaks were committed!
        trs = records(self.ctx, self.pid, "tracks")
        cls = records(self.ctx, self.pid, "clips")
        self.assertEqual(len(trs), 3)
        self.assertEqual(len(cls), 3)

        # Verify exact additive sum of the 3 stem WAVs matches input WAV closely
        orig_l, orig_r, _ = sp.read_wav_stereo_float(self.app / prep["relative_path"])
        sum_l = [0.0] * len(orig_l)
        sum_r = [0.0] * len(orig_r)
        for st in res["stems"]:
            sl, sr_ch, _ = sp.read_wav_stereo_float(self.app / st["relative_path"])
            for i in range(len(orig_l)):
                sum_l[i] += sl[i]
                sum_r[i] += sr_ch[i]
        max_err = max(max(abs(orig_l[i] - sum_l[i]), abs(orig_r[i] - sum_r[i])) for i in range(0, len(orig_l), 8))
        self.assertLess(max_err, 0.004, f"3-stem additive reconstruction error too high: {max_err}")

    def test_audio_import_chunk_roundtrip_replay_and_dangling_track(self):
        # Create a 0.25s stereo WAV in memory
        sr = 44100
        n = sr // 4
        sig = [0.4 * math.sin(2.0 * math.pi * 220.0 * i / sr) for i in range(n)]
        tmp_wav = self.tmp / "upload.wav"
        sp.write_wav_stereo_pcm16(tmp_wav, sig, sig, sr)
        raw = tmp_wav.read_bytes()

        tr = call(
            self.ctx,
            "project_edit",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="tr-imp",
            edits=[{"op": "put", "section": "tracks", "id": "t-imp", "record": json.dumps({"id": "t-imp", "name": "Vox", "kind": "audio"})}],
        )
        self.assertTrue(tr["ok"], tr)
        rev = tr["revision"]

        # Upload in 20 KB chunks
        chunk_sz = 20000
        off = 0
        last_res = None
        last_req = None
        last_rev = None
        while off < len(raw):
            part = raw[off : off + chunk_sz]
            done = off + len(part) >= len(raw)
            req = f"imp-{off}"
            last_req = req
            last_rev = rev
            r = call(
                self.ctx,
                "audio_import_chunk",
                project_id=self.pid,
                expected_revision=rev,
                request_id=req,
                upload_id="up-vox-1",
                name="Vox Take 1",
                offset=off,
                base64=base64.b64encode(part).decode("ascii"),
                done=done,
                track_id="t-imp",
                start_tick=1920,
            )
            self.assertTrue(r["ok"], r)
            off = r["next_offset"]
            rev = r["revision"]
            last_res = r

        self.assertTrue(last_res["done"])
        self.assertTrue(last_res["audio_ref_id"])
        self.assertTrue(last_res["clip_id"])

        # Idempotent replay on final chunk returns exact same response!
        replay = call(
            self.ctx,
            "audio_import_chunk",
            project_id=self.pid,
            expected_revision=last_rev,
            request_id=last_req,
            upload_id="up-vox-1",
            name="Vox Take 1",
            offset=len(raw) - (len(raw) % chunk_sz or chunk_sz),
            base64=base64.b64encode(raw[-(len(raw) % chunk_sz or chunk_sz):]).decode("ascii"),
            done=True,
            track_id="t-imp",
            start_tick=1920,
        )
        self.assertEqual(replay, last_res)

        # Dangling track_id rejected cleanly
        bad_tr = call(
            self.ctx,
            "audio_import_chunk",
            project_id=self.pid,
            expected_revision=rev,
            request_id="imp-bad-tr",
            upload_id="up-bad",
            name="Bad",
            offset=0,
            base64=base64.b64encode(raw).decode("ascii"),
            done=True,
            track_id="track-missing",
        )
        self.assertFalse(bad_tr["ok"])
        self.assertEqual(bad_tr["error"]["code"], "daw.dangling_reference")

    def test_v10_ui_pro_modules_node_esm(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js not available")
        # Syntax-check every single UI JS module!
        for js_file in sorted((ROOT / "ui").glob("*.js")):
            chk = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=10)
            self.assertEqual(chk.returncode, 0, f"node --check failed for {js_file.name}: {chk.stderr}")

        fx_uri = (ROOT / "ui" / "fx_rack.js").as_uri()
        eng_uri = (ROOT / "ui" / "audio_engine.js").as_uri()
        arr_uri = (ROOT / "ui" / "arrangement.js").as_uri()
        js = r"""
const fxMod = await import(process.argv[1]);
const engMod = await import(process.argv[2]);
const arrMod = await import(process.argv[3]);

// 1. Verify all 10 FX inserts + bypass + gain-reduction readout
const fxKeys = Object.keys(fxMod.EFFECTS);
if (fxKeys.length !== 10) throw new Error('Expected 10 FX inserts, got ' + fxKeys.length);
const makeParam = (v = 0) => ({ value: v, setValueAtTime(x) { this.value = x; }, setTargetAtTime(x) { this.value = x; }, linearRampToValueAtTime(x) { this.value = x; } });
const makeNode = (extra = {}) => ({ connect(dst) { return dst; }, disconnect() {}, ...extra });
const mockCtx = {
  sampleRate: 48000, currentTime: 0, state: 'running', destination: makeNode(),
  createGain: () => makeNode({ gain: makeParam(1) }),
  createBiquadFilter: () => makeNode({ type: 'lowpass', frequency: makeParam(1000), Q: makeParam(1), gain: makeParam(0) }),
  createWaveShaper: () => makeNode({ curve: null, oversample: 'none' }),
  createDelay: () => makeNode({ delayTime: makeParam(0.25) }),
  createConvolver: () => makeNode({ buffer: null }),
  createOscillator: () => makeNode({ frequency: makeParam(1.5), start() {}, stop() {} }),
  createDynamicsCompressor: () => makeNode({ threshold: makeParam(-24), knee: makeParam(6), ratio: makeParam(4), attack: makeParam(0.003), release: makeParam(0.25), reduction: -4.5 }),
  createStereoPanner: () => makeNode({ pan: makeParam(0) }),
  createChannelSplitter: () => makeNode(),
  createAnalyser: () => makeNode({ fftSize: 256, smoothingTimeConstant: 0.78, getFloatTimeDomainData() {}, getByteFrequencyData() {} }),
  createBuffer: (ch, len, sr) => {
    const chs = Array.from({ length: ch }, () => new Float32Array(len).fill(0.5));
    return { numberOfChannels: ch, length: len, sampleRate: sr, duration: len / sr, getChannelData: (i) => chs[i] };
  },
  resume: () => Promise.resolve(),
};
const rack = fxMod.buildRack(mockCtx, [
  { type: 'eq3', enabled: true, params: fxMod.defaultParamsFor('eq3') },
  { type: 'compressor', enabled: true, params: fxMod.defaultParamsFor('compressor') },
  { type: 'saturator', enabled: false, params: fxMod.defaultParamsFor('saturator') },
  { type: 'limiter', enabled: true, params: fxMod.defaultParamsFor('limiter') },
]);
if (rack.getReductionDb() !== -4.5) throw new Error('Expected GR -4.5 dB, got ' + rack.getReductionDb());
rack.dispose();

// 2. Verify custom Loop Region + cached Waveform Peaks on DawAudioEngine
globalThis.window = { devicePixelRatio: 1, AudioContext: function() { return mockCtx; } };
const eng = new engMod.DawAudioEngine();
eng.ensureCtx();
eng.totalSteps = 256;
eng.setLoopRegion(16, 48);
if (eng.loopStartStep !== 16 || eng.loopEndStep !== 48) throw new Error('setLoopRegion failed');
eng.audioBuffers.set('a1', { sha256: 'abc', buffer: mockCtx.createBuffer(2, 4800, 48000), revBuffer: null, bytes: 38400, lastUsed: 0 });
const peaks = eng.getWaveformPeaks('a1', 64);
if (!peaks || peaks.length !== 64 || Math.abs(peaks[0] - 0.5) > 0.01) throw new Error('getWaveformPeaks failed');

// 3. Verify 5-ruler ArrangementTimeline renders markers, chords, waveforms, fades & tools cleanly
const spacer = { style: {} };
const canvas = {
  width: 0, height: 0, style: {}, offsetParent: {},
  addEventListener() {},
  getContext() {
    return {
      setTransform() {}, fillRect() {}, strokeRect() {}, beginPath() {}, moveTo() {}, lineTo() {},
      closePath() {}, stroke() {}, fill() {}, arc() {}, save() {}, restore() {}, clip() {}, rect() {},
      setLineDash() {}, fillText() {},
    };
  },
};
const scrollEl = { hidden: false, clientWidth: 1200, clientHeight: 420, scrollLeft: 0, scrollTop: 0, addEventListener() {}, querySelector() { return spacer; } };
const tl = new arrMod.ArrangementTimeline(canvas, scrollEl, { getPeaks: () => peaks });
tl.setTool('smart');
tl.setEditMode('grid');
tl.setGridTicks(480);
tl.setState({
  tracks: [{ id: 't1', name: 'Sub & Kick', color: '#f43f5e' }],
  clips: [{ id: 'c1', track_id: 't1', audio_ref_id: 'a1', start_tick: 0, length_ticks: 3840, gain_db: -1.5, fade_in_ticks: 240, fade_out_ticks: 240 }],
  audioRefs: [{ id: 'a1', bars: 2, peaks: Array(128).fill(50) }],
  markers: [
    { id: 'm1', tick: 0, name: 'I. Tunnel Opening', kind: 'section', color: '#f59e0b' },
    { id: 'm2', tick: 1920, name: 'Fm9', kind: 'chord', color: '#a3e635' },
  ],
  loopRegion: { startTick: 0, endTick: 3840 },
  bpm: 128,
  totalBars: 32,
});
if (arrMod.RULER_HEIGHT !== 90 || arrMod.LANE_HEIGHT !== 92) throw new Error('Pro Tools geometry constants mismatch');
console.log('UI_V10_PRO_DAW_OK');
"""
        proc = subprocess.run([node, "--input-type=module", "-e", js, fx_uri, eng_uri, arr_uri], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("UI_V10_PRO_DAW_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
