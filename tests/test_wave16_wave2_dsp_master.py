"""Wave 2, Track 2A. Studio inserts, C99 parity, Master Bus and offline prints."""
from __future__ import annotations

from array import array
import cmath
from contextlib import ExitStack, closing
from itertools import count, cycle
import json
import math
import os
from pathlib import Path
import random
import shutil
import sys
from tempfile import TemporaryDirectory, gettempdir
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import arrangement_render as ar  # noqa: E402
import audio_meter  # noqa: E402
import backends  # noqa: E402
import bounce  # noqa: E402
import db  # noqa: E402
import fx  # noqa: E402
import fx_dsp  # noqa: E402
import kernel  # noqa: E402
import main  # noqa: E402
import master  # noqa: E402
import sample_prep  # noqa: E402

SR = 48000
BANDS = ("low", "lowmid", "highmid", "high")
UNITY = {f"{band}_ratio": 1 for band in BANDS}
_resources = ExitStack()


def setUpModule():
    # Use a fresh build even when a previous test has already loaded the app's library.
    if os.name == "nt":
        root = Path(os.environ.get("TEMP", ""))
        if not root.is_absolute() or backends.is_c_drive_path(root):
            root = Path(r"E:\AgentRocko_tmp\temp")
    else:
        root = Path(gettempdir())
    backends.assert_off_c_drive(root, "DSP test directory")
    app = Path(_resources.enter_context(TemporaryDirectory(dir=root)))
    _resources.enter_context(patch.multiple(kernel, APP_DIR=app, _library=None, _problem=None))
    with patch.dict(os.environ, AR_MODEL_ROOT=str(app / "models")):
        library = kernel.load()
    if library is not None and os.name == "nt":
        # Windows locks the DLL until the last handle is closed.
        import _ctypes
        _resources.callback(_ctypes.FreeLibrary, library._handle)


def tearDownModule():
    _resources.close()


def slot(kind, **params):
    return {"type": kind, "params": params}


def sine(hz, n, amp=.5, rate=SR, phase=0):
    return [amp * math.sin(math.tau * hz * i / rate + phase) for i in range(n)]


def peak(x):
    return max(map(abs, x))


def rms(x):
    return math.sqrt(math.sumprod(x, x) / len(x))


def spectrum(x, hz):
    """Complex response of an impulse, or one DFT bin of a periodic signal."""
    step = -1j * math.tau * hz / SR
    return sum(v * cmath.exp(step * i) for i, v in enumerate(x))


def amplitude(x, hz):
    # All measurements use a whole number of cycles.
    return 2 * abs(spectrum(x, hz)) / len(x)


def true_peak_db(x):
    meter = audio_meter._ProgramMeter(SR, 1)
    meter.add(x, final=True)
    return 20 * math.log10(max(meter.peak, peak(x), 1e-12))


def stereo(n):
    rng = random.Random(216)
    return tuple([v + rng.uniform(-.35, .35) for v in sine(hz, n, .8)] for hz in (317, 6701))


def write_wav(app, name, samples, rate=SR, channels=1):
    path = f"data/{name}.wav"
    with wave.open(str(app / path), "wb") as wav:
        wav.setparams((channels, 2, rate, 0, "NONE", ""))
        wav.writeframes(array("h", (round(32767 * x) for x in samples)).tobytes())
    return path


def impulse_file(app, name):
    # Put the right reflection in a different FFT partition from the left.
    ir = [0.] * (1024 * 2)
    ir[0], ir[2 * 624 + 1] = .8, -.4
    return write_wav(app, name, ir, channels=2)


def studio_chain():
    return fx.normalize([
        slot("eq_pro", bands=[dict(freq=317, gain=4, dyn_thresh=-13, dyn_ratio=2),
                              dict(type="highshelf", freq=4300, mode="side", gain=-2)]),
        slot("comp_pro", mode="opto", lookahead_ms=2.5, rms_mix=.4, sc_hpf_hz=90, makeup_db=6),
        slot("delay_pro", mode="tape", delay_time=.013, feedback=.6, duck=.3),
        slot("reverb_pro", mode="room", predelay_ms=2, wet=.35),
        slot("saturator_os", drive=5, oversample=4, wet=.6),
        slot("limiter_tp", ceiling_dbtp=-16, lookahead_ms=3, oversample=4),
    ])


class SchemaTests(unittest.TestCase):
    def test_all_studio_defaults_and_invalid_parameters(self):
        invalid = {
            "eq_pro": [dict(bands=[{}] * 9), dict(bands=[dict(q=0)]), dict(bands=[dict(mode="left")]),
                       dict(bands=[dict(type="notch", dyn_ratio=2)]), dict(bands=[dict(dyn_thresh=-81)]),
                       dict(bands=[dict(dyn_ratio=.5)]), dict(params_json="{"), dict(params_json="42"),
                       dict(params_json="[]", bands=[])],
            "comp_pro": [dict(mode="tube"), dict(auto_makeup=1), dict(rms_mix=1.1), dict(lookahead_ms=-1)],
            "multiband_comp": [dict(xover_low=400, xover_mid=400), dict(xover_mid=3000, xover_high=2500),
                               dict(highmid_ratio=.9)],
            "limiter_tp": [dict(oversample=3), dict(oversample=True), dict(ceiling_dbtp=1), dict(lookahead_ms=0)],
            "reverb_pro": [dict(mode="cave"), dict(decay=0), dict(ir_path=3)],
            "delay_pro": [dict(sync_div="1/7"), dict(feedback=1), dict(duck=-1)],
            "saturator_os": [dict(mode="soft"), dict(oversample=8), dict(drive=math.nan)],
            "transient_shaper": [dict(attack_db=13), dict(sustain_db=-13)],
            "ms_imager": [dict(width=-1), dict(mono_below_hz=301)],
            "mod_fx": [dict(stages=3.5), dict(mode="tremolo"), dict(feedback=-1)],
            "deesser": [dict(freq_hz=100), dict(range_db=31)],
            "amp_cab": [dict(cab="missing"), dict(model="tube"), dict(gain=11)],
            "bitcrusher_pro": [dict(bits=2.5), dict(downsample=0), dict(jitter=2)],
            "vst3_plugin": [dict(params_json="[]"), dict(plugin_path="bad\0path"), dict(wet=-1)],
        }
        self.assertEqual(set(invalid), set(fx.PRO_EFFECTS))
        for kind, cases in invalid.items():
            with self.subTest(kind=kind):
                normalized = fx.normalize([{"type": kind}])
                self.assertEqual(normalized[0]["params"].keys(), fx.PRO_EFFECTS[kind].keys())
                self.assertEqual(fx.normalize(normalized), normalized)
            for params in [*cases, {"typo": 1}]:
                with self.subTest(kind=kind, params=params), self.assertRaises(ValueError):
                    fx.normalize([slot(kind, **params)])

    def test_eight_eq_bands_as_list_and_json(self):
        shapes = ("peak", "lowshelf", "highshelf", "lowpass", "highpass", "bandpass", "notch", "peak")
        bands = [dict(type=kind, freq=200 + i * 300, gain=2, mode=("stereo", "mid", "side")[i % 3])
                 for i, kind in enumerate(shapes)]
        bands[-1].update(dyn_thresh=-18, dyn_ratio=3)
        expected = fx.normalize([slot("eq_pro", bands=bands)])
        self.assertEqual(len(expected[0]["params"]["bands"]), 8)
        for value in (bands, {"bands": bands}):
            raw = [slot("eq_pro", params_json=json.dumps(value))]
            self.assertEqual(fx.normalize(raw), expected)
            a = fx_dsp.TrackFxChain(raw, SR).process_block(*stereo(1024))
            b = fx_dsp.TrackFxChain(expected, SR).process_block(*stereo(1024))
            self.assertEqual(a, b)
            first_seven = fx_dsp.TrackFxChain([slot("eq_pro", bands=bands[:-1])], SR)
            self.assertNotEqual(a, first_seven.process_block(*stereo(1024)))


class StudioTests(unittest.TestCase):
    def process(self, kind, left, right=None, *, key=None, sample_rate=SR, bpm=120, **params):
        chain = fx.normalize([slot(kind, **params)])
        rack = fx_dsp.TrackFxChain(chain, sample_rate, keyed=key is not None, bpm=bpm)
        self.assertFalse(rack.warnings)
        return rack.process_block(left.copy(), (left if right is None else right).copy(), key)

    def test_eq_filter_responses(self):
        # Low, center and high gains of a +6 dB band or a unity-gain filter.
        boost = 10 ** (6 / 20)
        for kind, expected in {
            "peak": (1, boost, 1), "lowshelf": (boost, math.sqrt(boost), 1),
            "highshelf": (1, math.sqrt(boost), boost), "lowpass": (1, math.sqrt(.5), 0),
            "highpass": (0, math.sqrt(.5), 1), "bandpass": (0, 1, 0), "notch": (1, 0, 1),
        }.items():
            band = dict(type=kind, freq=1000, q=math.sqrt(.5), gain=6)
            out, _ = self.process("eq_pro", [1.] + [0.] * 1023, bands=[band])
            for hz, gain in zip((0, 1000, SR / 2), expected):
                with self.subTest(kind=kind, hz=hz):
                    self.assertAlmostEqual(abs(spectrum(out, hz)), gain, delta=1e-9)

    def test_eq_mid_side_isolation_and_dynamic_threshold(self):
        x = sine(1000, 2400, .2)
        for mode in ("stereo", "mid", "side"):
            for polarity in (1, -1):
                with self.subTest(mode=mode, polarity=polarity):
                    band = dict(mode=mode, gain=6, freq=1000)
                    left, right = self.process("eq_pro", x, [v * polarity for v in x], bands=[band])
                    affected = mode == "stereo" or mode == ("mid" if polarity == 1 else "side")
                    self.assertAlmostEqual(amplitude(left[-1200:], 1000), .2 * (10 ** .3 if affected else 1))
                    self.assertEqual(right, [v * polarity for v in left])
        for amp, ratio, expected in ((.01, 4, 1), (.8, 1, 1), (.8, 4, .21)):
            band = dict(freq=1000, dyn_thresh=-20, dyn_ratio=ratio)
            out, _ = self.process("eq_pro", sine(1000, 4800, amp), bands=[band])
            self.assertAlmostEqual(amplitude(out[-1200:], 1000) / amp, expected, delta=.025)

    def test_compressor_modes_and_recovery(self):
        x = [.9] * 4800 + [.02] * 1200
        outputs = {}
        for mode in ("vca", "opto", "fet"):
            y, _ = self.process("comp_pro", x, mode=mode, threshold=-12, ratio=4, attack=0, release=.01)
            self.assertTrue(.2 < y[4799] < .45)
            outputs[mode] = y
        self.assertLess(outputs["opto"][-1], outputs["vca"][-1] * .98)
        self.assertLess(outputs["fet"][4799], outputs["vca"][4799] * .995)

    def test_compressor_knee_rms_makeup_and_parallel_blend(self):
        def level(x, **params):
            return self.process("comp_pro", x, attack=0, threshold=-20, ratio=2, **params)[0][-1]

        self.assertAlmostEqual(level([.1], knee=0), .1)
        self.assertAlmostEqual(level([.1], knee=16), .1 * 10 ** (-1 / 20))
        wet = level([1.])
        self.assertAlmostEqual(wet, 10 ** (-10 / 20))
        self.assertAlmostEqual(level([1.], makeup_db=3), wet * 10 ** (3 / 20))
        self.assertAlmostEqual(level([1.], auto_makeup=True), wet * 10 ** (5 / 20))
        self.assertAlmostEqual(level([1.], mix=.25), .75 + .25 * wet)
        self.assertAlmostEqual(level([1.], rms_mix=1), 1)  # An isolated spike barely moves the RMS detector.

    def test_external_key_hpf_and_lookahead(self):
        x = [.4] * 4800
        quiet, bass = [0.] * len(x), sine(50, len(x), .9)

        def keyed(key, cutoff):
            return self.process("comp_pro", x, key=(quiet, key), sc_hpf_hz=cutoff, lookahead_ms=3,
                                attack=0, threshold=-18, ratio=8)[0]

        self.assertEqual(keyed(quiet, 0), quiet[:144] + x[:-144])
        self.assertLess(keyed(bass, 0)[-1], .1)
        self.assertGreater(keyed(bass, 500)[-1], .38)
        key = quiet.copy()
        key[400] = 1.
        out = keyed(key, 0)
        self.assertEqual(out[399], .4)
        self.assertLess(max(out[400:545]), .1)

    def test_lr4_unity_recombines_with_expected_allpass_phase(self):
        out, _ = self.process("multiband_comp", [1.] + [0.] * 4095, **UNITY)
        # Each complementary LR4 pair sums to a second-order allpass. The
        # other branch must receive the same phase shift at each split.
        for hz in (0, 50, 120, 400, 1000, 2700, 6000, 12000, 20000):
            with self.subTest(hz=hz):
                expected = 1.
                for cutoff in (120, 1000, 6000):
                    w = math.tan(math.pi * hz / SR) / math.tan(math.pi * cutoff / SR)
                    pole = 1 - w * w + 1j * math.sqrt(2) * w
                    expected *= pole.conjugate() / pole
                response = spectrum(out, hz)
                self.assertAlmostEqual(abs(response), 1, delta=1e-9)
                self.assertLess(abs(response - expected), 1e-9)

    def test_multiband_detectors_are_independent(self):
        freqs = dict(zip(BANDS, (40, 400, 2500, 12000)))
        x = list(map(sum, zip(*(sine(hz, 9600, .2) for hz in freqs.values()))))
        for band in BANDS:
            params = {**UNITY, f"{band}_ratio": 12, f"{band}_threshold": -36}
            y, _ = self.process("multiband_comp", x, attack=.001, **params)
            for other, hz in freqs.items():
                with self.subTest(compressed=band, measured=other):
                    gain = amplitude(y[-4800:], hz) / .2
                    if other == band:
                        self.assertLess(gain, .25)
                    else:
                        self.assertAlmostEqual(gain, 1, delta=.06)

    def test_limiter_oversampling_detects_inter_sample_peaks(self):
        # At quarter rate, move the crest halfway and then a quarter of the
        # way between samples. The samples alone are below the -6 dB ceiling.
        for phase, amp, needed in ((math.pi / 4, .68, 2), (3 * math.pi / 8, .53, 4)):
            tone = sine(SR / 4, 3072, amp, phase=phase)
            x = [v * min(1, i / 256, (3071 - i) / 256) for i, v in enumerate(tone)] + [0.] * 512
            self.assertLess(peak(x), 10 ** (-6 / 20))
            for factor in (1, 2, 4):
                with self.subTest(phase=phase, factor=factor):
                    out, _ = self.process("limiter_tp", x, ceiling_dbtp=-6, oversample=factor)
                    measured = true_peak_db(out)
                    if factor < needed:
                        self.assertGreater(measured, -5.8)
                    else:
                        self.assertLessEqual(measured, -6 + .05)
                        self.assertGreater(measured, -6.2)

    def test_limiter_latency_and_linked_lookahead(self):
        for factor, ms in ((1, 1), (2, 3), (4, 7)):
            with self.subTest(factor=factor):
                rack = fx_dsp.TrackFxChain([slot("limiter_tp", oversample=factor, lookahead_ms=ms,
                                                 ceiling_dbtp=-9)], SR)
                x = [0.] * 2048
                x[900] = 2.
                left, right = rack.process_block(x, [.1] * len(x))
                delay = rack.latency
                self.assertGreaterEqual(delay, 48 * ms)
                self.assertEqual(right[:delay + 1], [0.] * delay + [.1])
                self.assertEqual(left.index(max(left)), 900 + delay)
                self.assertAlmostEqual(true_peak_db(left), -9, delta=.1)
                self.assertEqual(right[delay + 400], .1)
                self.assertLess(right[delay + 899], .03)

    def test_reverb_algorithms_have_distinct_wet_tails(self):
        x = [1.] + [0.] * 4095
        tails = {}
        for mode in ("hall", "plate", "room", "shimmer"):
            with self.subTest(mode=mode):
                out, right = self.process("reverb_pro", x, sample_rate=16000, mode=mode, predelay_ms=5, wet=1)
                self.assertFalse(any(out[:80]))
                self.assertGreater(rms(out[-1024:]), .0001)
                self.assertNotEqual(out, right)
                tails[mode] = out
        onset = {mode: next(i for i, v in enumerate(y) if abs(v) > 1e-7) for mode, y in tails.items()}
        self.assertLess(onset["room"], onset["plate"])
        self.assertLess(onset["plate"], onset["hall"])
        self.assertEqual(onset["shimmer"], onset["hall"])
        self.assertGreater(rms([a - b for a, b in zip(tails["shimmer"], tails["hall"])]), .0001)

    def test_stereo_convolution_wav_reflections(self):
        app = kernel.APP_DIR
        (app / "data").mkdir(exist_ok=True)
        ir = impulse_file(app, "reflections")
        effect = slot("reverb_pro", mode="convolution", ir_path=ir, wet=1, predelay_ms=1)
        rack = fx_dsp.TrackFxChain(fx.normalize([effect]), SR, app_dir=app)
        self.assertFalse(rack.warnings)
        x = [1.] + [0.] * 2047
        left, right = rack.process_block(x, x.copy())
        onset = rack.latency + 48
        self.assertLess(peak(left[:onset]), 1e-10)
        self.assertGreater(peak(left[onset:onset + 8]), .2)
        self.assertLess(peak(right[:onset + 624]), 1e-10)
        for a, b in zip(left[onset:onset + 300], right[onset + 624:onset + 924]):
            self.assertAlmostEqual(b, -.5 * a, delta=.0001)

    def test_delay_note_values_and_stereo_times(self):
        x = [1.] + [0.] * 3999
        for division, frames in (("1/8d", 3600), ("1/16t", 800)):
            with self.subTest(division=division):
                out, right = self.process("delay_pro", x, sample_rate=12000, bpm=150, sync_div=division,
                                          delay_time=.01, wet=1)
                self.assertEqual(out, right)
                self.assertFalse(any(out[:frames]))
                self.assertGreater(abs(out[frames]), .1)
        left, right = self.process("delay_pro", x, mode="stereo", delay_time=.01, delay_time_r=.015, wet=1)
        self.assertEqual([next(i for i, v in enumerate(y) if v) for y in (left, right)], [480, 720])

    def test_ping_pong_feedback_tape_wow_and_ducking(self):
        hit = [1.] + [0.] * 1919
        settings = dict(delay_time=.01, wet=1, feedback=.65)
        left, right = self.process("delay_pro", hit, mode="ping_pong", **settings)
        self.assertFalse(any(right[:960]))
        self.assertGreater(peak(left[480:960]), .08)
        self.assertGreater(peak(right[960:1440]), .05)
        self.assertGreater(peak(left[1440:]), .03)
        self.assertLess(peak(left[960:1440]), .01)
        tape, _ = self.process("delay_pro", hit, mode="tape", **settings)
        self.assertFalse(any(tape[:490]))
        self.assertGreater(peak(tape[490:550]), .1)
        x = sine(1000, 1920)
        loud, _ = self.process("delay_pro", x, **settings)
        quiet, _ = self.process("delay_pro", x, duck=1, **settings)
        self.assertLess(rms(quiet[960:]), rms(loud[960:]) * .3)

    def test_feedback_filters_attenuate_both_extremes_on_repeats(self):
        hit = [1.] + [0.] * 3839
        out, _ = self.process("delay_pro", hit, delay_time=.02, hpf_hz=400, lpf_hz=3000, feedback=.8, wet=1)
        first, second = out[960:1920], out[1920:2880]
        for hz in (100, 1000, 10000):
            with self.subTest(hz=hz):
                ratio = abs(spectrum(second, hz) / spectrum(first, hz))
                if hz == 1000:
                    self.assertAlmostEqual(ratio, .8, delta=.04)
                else:
                    self.assertLess(ratio, .1)

    def test_saturator_curves_and_folded_third_harmonic(self):
        x = sine(10000, 4800, .7)
        curves = []
        for mode in ("tape", "tube", "triode", "fuzz"):
            with self.subTest(mode=mode):
                y, _ = self.process("saturator_os", x, mode=mode, drive=5, tone=20000, wet=1, oversample=1)
                self.assertGreater(amplitude(y[-2400:], 10000), .2)
                for other in curves:
                    self.assertGreater(rms([a - b for a, b in zip(y, other)]), .005)
                curves.append(y)
        # The 30 kHz harmonic folds to 18 kHz at 1x. Normalize by the
        # fundamental so simply lowering the output cannot pass this test.
        oversampled, _ = self.process("saturator_os", x, mode="tape", drive=5, tone=20000, wet=1, oversample=4)
        ratios = []
        for y in (curves[0][-2400:], oversampled[-2400:]):
            self.assertGreater(amplitude(y, 10000), .2)
            ratios.append(amplitude(y, SR - 30000) / amplitude(y, 10000))
        self.assertGreater(ratios[0], .1)
        self.assertLess(ratios[1], .05 * ratios[0])

    def test_transient_boost_and_sustain_cut(self):
        hit = [.5] * 480 + [.04] * 7200
        attack, _ = self.process("transient_shaper", hit, attack_db=9)
        sustain, _ = self.process("transient_shaper", hit, sustain_db=-9)
        self.assertGreater(peak(attack[:480]), 1.5 * peak(hit))
        self.assertAlmostEqual(peak(sustain[:480]), peak(hit))
        self.assertLess(rms(sustain[-1200:]), .6 * rms(hit[-1200:]))

    def test_imager_mono_and_frequency_selective_width(self):
        side = [a + b for a, b in zip(sine(40, 9600, .2), sine(3000, 9600, .2))]
        left, right = [v + .1 for v in side], [.1 - v for v in side]
        mono, other = self.process("ms_imager", left, right, width=0)
        self.assertEqual(mono, other)
        self.assertLess(peak([v - .1 for v in mono]), 1e-12)
        a, b = self.process("ms_imager", left, right, mono_below_hz=130)
        result = [(x - y) / 2 for x, y in zip(a[-4800:], b[-4800:])]
        self.assertLess(amplitude(result, 40), .003)
        self.assertAlmostEqual(amplitude(result, 3000), .2, delta=.001)

    def test_deesser_preserves_fundamental_under_sibilance(self):
        x = [a + b for a, b in zip(sine(300, 4800, .3), sine(6500, 4800, .3))]
        y, _ = self.process("deesser", x, freq_hz=4000, threshold_db=-36, ratio=8, range_db=18)
        self.assertLess(amplitude(y[-2400:], 6500), .1)
        self.assertAlmostEqual(amplitude(y[-2400:], 300), .3, delta=.001)

    def test_modulation_delays_phaser_and_equal_power_autopan(self):
        hit = [1.] + [0.] * 1199
        for mode, low, high in (("chorus", 650, 900), ("flanger", 90, 160)):
            with self.subTest(mode=mode):
                out, right = self.process("mod_fx", hit, mode=mode, wet=1)
                self.assertFalse(any(out[:low]))
                self.assertGreater(peak(out[low:high]), .3)
                self.assertNotEqual(out, right)
        phased, _ = self.process("mod_fx", hit, mode="phaser", stages=6)
        self.assertGreater(peak(phased[1:]), .05)
        left, right = self.process("mod_fx", [.5] * 4000, mode="autopan", rate=10, depth=1)
        self.assertLess(abs(left[1200]), 1e-10)
        self.assertLess(abs(right[3600]), 1e-10)
        self.assertLess(peak([a * a + b * b - .5 for a, b in zip(left, right)]), 1e-12)

    def test_amp_models_and_cabinets(self):
        x = sine(250, 768, .3)
        tones = set()
        for model in ("clean", "crunch", "high_gain", "bass"):
            for cab in ("4x12", "1x12", "bass_8x10", "di"):
                with self.subTest(model=model, cab=cab):
                    y, _ = self.process("amp_cab", x, model=model, cab=cab, gain=6)
                    self.assertTrue(.01 < rms(y[-384:]) < 2)
                    tones.add(tuple(round(v, 5) for v in y[-384:]))
        self.assertEqual(len(tones), 16)

    def test_bit_depth_hold_jitter_and_parallel_wet(self):
        x = sine(1200, 256, .85)
        options = dict(bits=3, downsample=4)
        y, _ = self.process("bitcrusher_pro", x, **options)
        expected = [math.floor(x[i - i % 4] * 4 + .5) / 4 for i in range(len(x))]
        self.assertLess(peak([v - e for v, e in zip(y, expected)]), 1e-12)
        blend, _ = self.process("bitcrusher_pro", x, wet=.25, **options)
        self.assertLess(peak([v - .75 * d - .25 * w for v, d, w in zip(blend, x, y)]), 1e-12)
        jittered, _ = self.process("bitcrusher_pro", x, jitter=.9, **options)
        self.assertNotEqual(jittered, y)
        self.assertEqual(jittered, self.process("bitcrusher_pro", x, jitter=.9, **options)[0])


class KernelTests(unittest.TestCase):
    def test_build_refuses_c_drive_before_invoking_gcc(self):
        for path in (Path("C:/rocko-forbidden"), Path("/mnt/c/rocko-forbidden")):
            with self.subTest(path=path), patch.object(kernel.shutil, "which") as compiler:
                with self.assertRaisesRegex(kernel.KernelError, "C: drive"):
                    kernel.compile_library(path)
                compiler.assert_not_called()

    def assert_audio_close(self, expected, actual, tolerance):
        for a, b in zip(expected, actual, strict=True):
            error = [x - y for x, y in zip(a, b, strict=True)]
            self.assertLess(rms(error), tolerance)
            self.assertLess(peak(error), tolerance)

    def test_block_sizes_and_serialized_checkpoint(self):
        chain, signal = studio_chain(), stereo(4096)

        def stream(sizes, restore_at=None):
            rack = fx_dsp.TrackFxChain(chain, SR)
            self.assertEqual(len(rack.slots), 6)
            out = [], []
            start = 0
            for size in cycle(sizes):
                end = min(start + size, 4096)
                if restore_at and start < restore_at <= end:
                    end = restore_at
                audio = rack.process_block(*(x[start:end] for x in signal))
                for dest, block in zip(out, audio):
                    dest.extend(block)
                if end == restore_at:
                    saved = json.loads(json.dumps(rack.snapshot_state()))
                    rack = fx_dsp.TrackFxChain(chain, SR)
                    rack.restore_state(saved)
                    self.assertEqual(rack.snapshot_state(), saved)
                start = end
                if start == 4096:
                    return out

        reference = stream([4096])
        self.assertTrue(.1 < peak(reference[0]) < .16)
        for sizes, checkpoint in (([64], None), ([1, 17, 509, 64, 3, 901], None),
                                  ([4096], 2039), ([31, 256, 169, 2], 2039)):
            with self.subTest(sizes=sizes, checkpoint=checkpoint):
                self.assert_audio_close(reference, stream(sizes, checkpoint), 1e-10)

    @unittest.skipIf(os.name == "nt" and not shutil.which("gcc"), "gcc unavailable on Windows")
    def test_c99_and_python_parity_all_studio_inserts(self):
        library = kernel.compile_library(kernel.APP_DIR)
        self.assertEqual(library.parent, kernel.APP_DIR / "data/cache/kernel")
        self.assertFalse(backends.is_c_drive_path(library))
        self.assertEqual(kernel.status()["backend"], "c", kernel.status())
        self.assertEqual(Path(kernel.load()._name), library)
        cases = [
            *studio_chain(),
            slot("multiband_comp", high_ratio=7, low_gain=-3, highmid_threshold=-12),
            slot("transient_shaper", attack_db=5, sustain_db=-4),
            slot("ms_imager", mono_below_hz=130, width=1.4, balance=-.1),
            slot("deesser", freq_hz=5000),
            slot("amp_cab", model="high_gain", cab="1x12", bass=8),
            slot("bitcrusher_pro", bits=5, jitter=.7, downsample=6, wet=.85),
            slot("vst3_plugin", plugin_path="data/missing.vst3"),
            *(slot("mod_fx", mode=mode) for mode in ("flanger", "chorus", "phaser", "autopan")),
            slot("comp_pro", mode="fet", rms_mix=.3, knee=9, lookahead_ms=1),
            slot("delay_pro", mode="ping_pong", delay_time=.012),
            slot("reverb_pro", mode="shimmer", predelay_ms=0),
            slot("reverb_pro", mode="convolution", predelay_ms=0),
        ]
        self.assertEqual({effect["type"] for effect in cases}, set(fx.PRO_EFFECTS))
        signal, key = stereo(4608), sine(877, 4608)

        def run(effect):
            kind, params = effect["type"], effect["params"]
            if params.get("mode") == "convolution":
                # Separate paths force both backends to prepare the impulse.
                ir = impulse_file(kernel.APP_DIR, kernel.status()["backend"])
                effect = slot(kind, **params, ir_path=ir)
            rack = fx_dsp.TrackFxChain(fx.normalize([effect]), SR, keyed=kind == "comp_pro", app_dir=kernel.APP_DIR)
            out = rack.process_block(*(x.copy() for x in signal), key=key)
            if kind == "vst3_plugin":
                # The optional host lives outside the kernel. Both paths must warn and bypass.
                self.assertEqual([w["code"] for w in rack.warnings], ["fx.vst3_unavailable"])
                self.assertEqual(out, signal)
            else:
                self.assertFalse(rack.warnings)
                self.assertNotEqual(out, signal)
            return out

        with patch.object(fx_dsp, "_vst3_command", return_value=None):
            for effect in cases:
                with self.subTest(kind=effect["type"], mode=effect["params"].get("mode")):
                    self.assertIsNotNone(kernel.load())
                    native = run(effect)
                    with kernel.python_only():
                        self.assertIsNone(kernel.load())
                        fallback = run(effect)
                    self.assert_audio_close(native, fallback, 1e-4)

        # A saved rack may move to a machine without the shared library.
        chain = studio_chain()
        rack = fx_dsp.TrackFxChain(chain, SR)
        rack.process_block(*(x[:2039] for x in signal))
        saved = json.loads(json.dumps(rack.snapshot_state()))
        native_tail = rack.process_block(*(x[2039:] for x in signal))
        with kernel.python_only():
            restored = fx_dsp.TrackFxChain(chain, SR)
            restored.restore_state(saved)
            fallback_tail = restored.process_block(*(x[2039:] for x in signal))
        self.assert_audio_close(native_tail, fallback_tail, 1e-10)


class ProjectCase(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory(dir=kernel.APP_DIR)))
        (self.app / "data").mkdir()
        self.project = dict(id="song", bpm=120, revision=1, tracks=[], clips=[], audio_refs=[], notes=[], automation=[])

    def database(self):
        con = self.enterContext(closing(db.connect(str(self.app / "data/project.db"))))
        con.execute("INSERT INTO daw_projects VALUES ('song','Test',120,1,0,0)")
        for section in ("tracks", "clips", "audio_refs"):
            for record in self.project[section]:
                bounce._put(con, "song", section, record)
        return con


class MasterActionTests(ProjectCase):
    def setUp(self):
        super().setUp()
        self.con = self.database()

    def action(self, action="get_chain", **args):
        return master.master_action(self.app, self.con, self.project, dict(action=action, **args))

    def test_all_six_profiles_persist_then_manual_rack_clears_profile(self):
        profiles = {
            "club_techno": ("vca", 1.1, "tape"), "streaming_balanced": ("vca", 1.05, None),
            "jazz_acoustic": ("opto", 1, None), "rock_metal": ("vca", 1.1, "tube"),
            "orchestral_wide": ("opto", 1.2, None), "hiphop_trap": ("fet", 1.08, "tape"),
        }
        initial = self.action()
        self.assertFalse(initial["exists"])
        self.assertEqual((initial["revision"], initial["chain"], initial["ceiling_dbtp"]), (1, [], -1))
        self.assertEqual(set(initial["profiles"]), set(profiles))
        for rev, (profile, (mode, width, saturation)) in enumerate(profiles.items(), 1):
            with self.subTest(profile=profile):
                args = dict(profile=profile, ceiling_dbtp=-2.5, request_id=profile, expected_revision=rev)
                saved = self.action("auto_master", **args)
                self.assertEqual(self.action("auto_master", **args), saved)
                current = self.action()
                self.assertTrue(current["exists"])
                self.assertEqual(current["track_id"], "t-master")
                self.assertEqual((current["profile"], current["revision"]), (profile, rev + 1))
                self.assertEqual(current["chain"], saved["chain"])
                self.assertEqual(current["ceiling_dbtp"], -2.5)
                order = ["eq_pro", "comp_pro", "ms_imager"]
                if saturation:
                    order.append("saturator_os")
                    self.assertEqual(saved["chain"][3]["params"]["mode"], saturation)
                self.assertEqual([s["type"] for s in saved["chain"]], order + ["limiter_tp"])
                self.assertEqual(saved["chain"][1]["params"]["mode"], mode)
                self.assertEqual(saved["chain"][2]["params"]["width"], width)
                self.assertEqual(saved["chain"][-1]["params"]["ceiling_dbtp"], -2.5)
                self.assertEqual(fx.normalize(saved["chain"]), saved["chain"])
        chain = [slot("limiter_tp", ceiling_dbtp=-5), dict(slot("limiter_tp", ceiling_dbtp=-9), enabled=False)]
        self.action("set_chain", request_id="manual", expected_revision=7, chain=chain)
        result = self.action()
        self.assertIsNone(result["profile"])
        self.assertEqual((result["chain"], result["ceiling_dbtp"]), (fx.normalize(chain), -5))

    def test_request_replay_conflicts_and_no_partial_writes(self):
        args = dict(request_id="save", expected_revision=1, chain=[slot("comp_pro", mode="fet")])
        saved = self.action("set_chain", **args)
        self.assertEqual(saved["revision"], 2)
        self.assertEqual(saved["chain"], fx.normalize(args["chain"]))
        self.assertEqual(self.action("set_chain", **args), saved)
        before = self.action()
        for change, code in (
            (dict(chain=[]), "daw.request_conflict"),
            (dict(request_id="stale"), "daw.revision_conflict"),
            (dict(request_id="invalid", expected_revision=2, chain=[slot("limiter_tp", oversample=3)]),
             "daw.bad_field"),
            (dict(request_id=" ", expected_revision=2), "daw.bad_field"),
        ):
            with self.subTest(change=change):
                with self.assertRaises(master.MasterError) as failure:
                    self.action("set_chain", **{**args, **change})
                self.assertEqual(failure.exception.code, code)
                if code == "daw.revision_conflict":
                    self.assertEqual(failure.exception.extra["current_revision"], 2)
                self.assertEqual(self.action(), before)
        self.action("auto_master", request_id="next", expected_revision=2, profile="rock_metal")
        self.assertEqual(self.action("set_chain", **args), saved)
        self.assertEqual(self.action()["revision"], 3)
        self.assertEqual(self.action()["profile"], "rock_metal")


class RenderTests(ProjectCase):
    def source(self, tid, samples, rate=SR, **options):
        path = write_wav(self.app, tid, samples, rate)
        self.project["audio_refs"].append(dict(id=tid, relative_path=path))
        self.project["tracks"].append(dict(id=tid, kind="audio", gain=1, **options))
        self.project["clips"].append(dict(id=tid, track_id=tid, audio_ref_id=tid, start_tick=0,
                                          length_ticks=round(len(samples) * 960 / rate)))

    def add_master(self, chain):
        self.project["tracks"].append(dict(id="t-master", kind="master", gain=1, fx_chain=fx.normalize(chain)))

    def render(self, **options):
        return ar.render_arrangement(self.app, self.project, {"sample_rate": SR, "master_gain": 1,
                                                             "bit_depth": 24, **options})

    def samples(self, result):
        return sample_prep.read_wav_stereo_float(self.app / result["relative_path"])[0]

    def test_unavailable_vst3_warns_and_bypasses_during_render(self):
        self.source("guitar", sine(440, 2400))
        dry = self.render()
        self.assertGreater(peak(self.samples(dry)), .4)
        plugin = "data/test.vst3"
        self.add_master([slot("vst3_plugin", plugin_path=plugin, params_json='{"drive": 0.4}')])
        # The pack can be absent, lack the requested plugin, or have a stale worker path.
        host = [str(self.app / "absent-python")], {}, self.app / "data"
        for command, code, installed in ((None, "fx.vst3_unavailable", False), (host, "fx.vst3_missing", False),
                                         (host, "fx.vst3_unavailable", True)):
            with (self.subTest(code=code, installed=installed),
                  patch.object(fx_dsp, "_vst3_command", return_value=command)):
                if installed:
                    (self.app / plugin).touch()
                result = self.render()
                self.assertTrue(result["done"])
                self.assertEqual(result["sha256"], dry["sha256"])
                warning, = result["warnings"]
                self.assertEqual((warning["track_id"], warning["type"], warning["slot"], warning["code"]),
                                 ("t-master", "vst3_plugin", 0, code))

    def test_master_processes_sum_and_sets_final_true_peak_ceiling(self):
        low, high = sine(300, 4800, .2), sine(12000, 4800, .22, phase=math.pi / 4)
        for tid in ("a", "b"):
            self.source(tid, [a + b for a, b in zip(low, high)])
        con = self.database()
        chain = [slot("eq_pro", bands=[dict(type="highpass", freq=3000)]),
                 slot("limiter_tp", ceiling_dbtp=-12, oversample=4),
                 # Add 6 dB after the insert to exercise the final stage independently.
                 slot("comp_pro", ratio=1, makeup_db=6)]
        master.master_action(self.app, con, self.project, dict(action="set_chain", request_id="mix",
                                                              expected_revision=1, chain=chain))
        self.project = main._load(con, "song")
        before_final = self.samples(self.render(bypass_master_limiter=True))
        self.assertLess(amplitude(before_final[-2400:], 300), .01)
        self.assertAlmostEqual(true_peak_db(before_final), -6, delta=.25)
        result = self.render()
        measured = audio_meter.analyze_wav(self.app, {"wav_path": result["relative_path"]})["true_peak_dbtp"]
        self.assertLessEqual(measured, -12 + .05)
        self.assertGreater(measured, -12.3)

    def test_stems_freeze_and_bounce_keep_track_inserts_but_skip_master(self):
        self.source("lead", sine(440, 4410, .2, rate=44100), rate=44100,
                    fx_chain=[slot("eq_pro", bands=[dict(freq=440, gain=6)])])
        pre_master = self.render(sample_rate=44100, bypass_master_limiter=True)
        self.assertAlmostEqual(peak(self.samples(pre_master)), .4, delta=.01)
        reference = (self.app / pre_master["relative_path"]).read_bytes()
        self.add_master([slot("eq_pro", bands=[dict(type="highpass", freq=8000)]),
                         slot("saturator_os", drive=16, mode="tube", wet=1)])
        wet = self.samples(self.render(sample_rate=44100, bypass_master_limiter=True))
        self.assertLess(rms(wet[1000:]), .02)
        con = self.database()
        stems = bounce.export_stems(self.app, self.project, {"sample_rate": 44100})["stems"]
        self.assertEqual([stem["track_id"] for stem in stems], ["lead"])
        frozen = bounce.freeze_track(self.app, con, self.project, "lead")
        bounce.unfreeze_track(con, main._load(con, "song"), "lead")
        bounced = bounce.bounce_track_in_place(self.app, con, main._load(con, "song"), "lead")
        for label, result in (("stem", stems[0]), ("freeze", frozen), ("bounce", bounced)):
            with self.subTest(print=label):
                path = self.app / result["relative_path"]
                self.assertEqual(path.read_bytes(), reference)

    def test_parallel_lookahead_tracks_remain_sample_aligned(self):
        # Include both ends of the song and hits straddling subblock boundaries.
        x = [0.] * 2400
        for frame in (0, 255, 256, 1023, 1025, 2399):
            x[frame] = .125
        self.source("dry", x, pan=-1)
        self.source("processed", x, pan=1)
        self.add_master([slot("comp_pro", ratio=1, lookahead_ms=1.5)])
        baseline = self.render(bypass_master_limiter=True)
        reference = self.samples(baseline)
        self.assertEqual([i for i, v in enumerate(reference) if v], [i for i, v in enumerate(x) if v])
        for effect in (slot("comp_pro", ratio=1, lookahead_ms=7), slot("limiter_tp", lookahead_ms=8)):
            with self.subTest(kind=effect["type"]):
                self.project["tracks"][1]["fx_chain"] = [effect]
                result = self.render(bypass_master_limiter=True)
                left, right, _ = sample_prep.read_wav_stereo_float(self.app / result["relative_path"])
                self.assertEqual(left, right)
                self.assertEqual(result["sha256"], baseline["sha256"])

    def test_resumed_pro_rack_and_master_match_single_shot_wav(self):
        chain = studio_chain()
        self.source("keys", sine(317, 6000, .8), fx_chain=chain[:4])
        self.add_master(chain[4:])
        whole = self.render(output_name="whole")
        self.assertTrue(-17 < whole["peak_dbfs"] < -15.9)
        with patch.object(ar, "CHUNK_SECONDS", 1536 / SR), patch.object(ar, "time") as clock:
            clock.monotonic.side_effect = count()
            job = self.render(output_name="resumed", max_wall_seconds=.2)
            progress = [job["progress_pct"]]
            for _ in range(3):
                self.assertFalse(job["done"])
                job = ar.render_arrangement(self.app, self.project, {"job_id": job["job_id"], "max_wall_seconds": .2})
                progress.append(job["progress_pct"])
        self.assertTrue(job["done"])
        self.assertEqual(progress, sorted(set(progress)))
        self.assertEqual(job["sha256"], whole["sha256"])
        expected = (self.app / whole["relative_path"]).read_bytes()
        self.assertEqual((self.app / job["relative_path"]).read_bytes(), expected)
        self.assertEqual(list((self.app / "data/renders/.jobs").iterdir()), [])
