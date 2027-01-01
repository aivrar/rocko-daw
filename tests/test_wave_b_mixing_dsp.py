"""Signal-level regressions for offline mixing, metering and immutable track prints."""
from array import array
from contextlib import closing
import hashlib
from itertools import count
import json
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import arrangement_render as ar  # noqa: E402
import audio_meter  # noqa: E402
import bounce  # noqa: E402
import db  # noqa: E402
import main  # noqa: E402


SR = 48000


def tone(freq=440, rate=SR, amp=0.2):
    return [round(32767 * amp * math.sin(math.tau * freq * i / rate)) for i in range(rate)]


def rms(data):
    return math.sqrt(sum(x * x for x in data) / len(data))


class MixingTests(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory()))
        (self.app / "data").mkdir()
        self.proj = {"id": "song", "revision": 1, "bpm": 120, "tracks": [], "clips": [], "audio_refs": []}

    def wav(self, name, data, channels=1, rate=SR):
        path = f"data/{name}.wav"
        with wave.open(str(self.app / path), "wb") as wf:
            wf.setparams((channels, 2, rate, 0, "NONE", ""))
            pcm = array("h", data)
            if sys.byteorder != "little":
                pcm.byteswap()
            wf.writeframes(pcm.tobytes())
        return path

    def source(self, tid, data, **options):
        path = self.wav(tid, data)
        self.proj["audio_refs"].append({"id": tid, "relative_path": path})
        track = {"id": tid, "kind": "audio", "gain": 1, **options}
        self.proj["tracks"].append(track)
        self.proj["clips"].append({"id": tid, "track_id": tid, "audio_ref_id": tid, "length_ticks": 960})
        return track

    def mix(self, **args):
        opts = {"master_gain": 1, "sample_rate": SR, **args}
        result = ar.render_arrangement(self.app, self.proj, opts)
        with wave.open(str(self.app / result["relative_path"]), "rb") as wf:
            self.assertEqual(wf.getsampwidth(), opts.get("bit_depth", 16) // 8)
            return ar._decode_pcm(wf.readframes(wf.getnframes()), wf.getsampwidth(), 2)

    def test_lufs_gates_and_correlation(self):
        def meter(data, channels=1, rate=SR):
            path = self.wav("meter", data, channels, rate)
            return audio_meter.analyze_wav(self.app, {"wav_path": path})

        for rate in (44100, SR):
            signal = tone(997, rate, 0.5)
            mono = meter(signal, rate=rate)
            self.assertAlmostEqual(mono["integrated_lufs"], -9.03, delta=0.04)
            self.assertEqual(mono["stereo_correlation"], 1)
        for sign in (1, -1):
            stereo = meter([v for s in signal for v in (s, sign * s)], 2)
            self.assertEqual(stereo["stereo_correlation"], sign)
            self.assertAlmostEqual(stereo["integrated_lufs"], -6.02, delta=0.04)
        decorrelated = meter([v for pair in zip(signal, tone(500)) for v in pair], 2)
        self.assertAlmostEqual(decorrelated["stereo_correlation"], 0, delta=0.001)
        self.assertEqual(meter([0] * SR)["integrated_lufs"], -70)
        self.assertEqual(meter(tone(997, amp=0.0001))["integrated_lufs"], -70)
        # Seven complete loud blocks and three partial transitions survive both gates.
        gated = meter(signal + tone(997, amp=0.005) * 2)
        self.assertAlmostEqual(gated["integrated_lufs"], -9.03 + 10 * math.log10(0.85), delta=0.05)
        self.assertLess(meter(tone(30, amp=0.5))["integrated_lufs"], -15)

    def test_true_peak_across_pcm_reads(self):
        # A quarter-rate sinusoid sampled 45 degrees off its extrema.
        data = [22000, 22000, -22000, -22000] * 1000
        path = self.wav("inter", data)
        with patch.object(audio_meter, "CHUNK_FRAMES", 13):
            result = audio_meter.analyze_wav(self.app, {"wav_path": path})
        self.assertGreater(result["true_peak_dbtp"], result["peak_dbfs"] + 2.9)
        self.assertAlmostEqual(result["true_peak_dbtp"], -0.45, delta=0.3)
        self.assertEqual(result, audio_meter.analyze_wav(self.app, {"wav_path": path}))

    def test_nested_bus_sum_inserts_and_solo(self):
        group = {"id": "group", "kind": "bus", "output_bus_id": "parent", "gain": 0.5}
        self.proj["tracks"].extend([{"id": "parent", "kind": "bus", "gain": 0.5}, group])
        first = self.source("one", tone(), output_bus_id="group")
        self.source("two", tone(), output_bus_id="group")
        left, _ = self.mix()
        self.assertAlmostEqual(max(left), 0.1, delta=0.001)
        first["solo"] = True
        self.assertAlmostEqual(max(self.mix()[0]), 0.05, delta=0.001)
        first["solo"] = False
        group["solo"] = True
        self.assertEqual(list(left), list(self.mix()[0]))
        group["solo"] = False
        group["fx_chain"] = [{"type": "lowpass", "params": {"frequency": 60}}]
        self.assertLess(rms(self.mix()[0][5000:]), 0.005)
        group["mute"] = True
        self.assertFalse(any(self.mix()[0]))

    def test_shared_aux_pre_and_post(self):
        self.proj["tracks"].append({"id": "aux", "kind": "aux", "gain": 0.5})
        send = {"bus_id": "aux", "level": 0.8, "pre_fader": True}
        self.source("a", tone(), gain=0, sends=[send])
        self.source("b", tone(), gain=0, sends=[dict(send)])
        self.proj["automation"] = [{"track_id": "a", "param": "gain_db", "points": [{"tick": 0, "value": -6}]}]
        self.assertAlmostEqual(max(self.mix()[0]), 0.12, delta=0.001)
        send["pre_fader"] = False
        self.assertAlmostEqual(max(self.mix()[0]), 0.08, delta=0.001)

    def test_routing_cycles(self):
        self.proj["tracks"] = [{"id": "a", "kind": "bus", "output_bus_id": "b"},
                               {"id": "b", "kind": "aux", "sends": [{"bus_id": "a", "level": 1}]}]
        for direction in ("send", "key"):
            if direction == "key":
                self.proj["tracks"][1].pop("sends")
                self.proj["tracks"][0]["sidechain_source_track_id"] = "b"
            with self.assertRaises(ar.ArrangementRenderError) as error:
                self.mix()
            self.assertEqual(error.exception.code, "render.routing_cycle")

    def keyed_project(self):
        self.source("pad", tone(), sidechain_source_track_id="kick", fx_chain=[
            {"type": "compressor", "params": {"threshold": -24, "ratio": 10, "attack": 0.001, "release": 0.015}},
        ])
        kick = [x if 0.23 < i / SR < 0.32 or 0.67 < i / SR < 0.76 else 0
                for i, x in enumerate(tone(60, amp=0.8))]
        self.source("kick", kick, pan=1)

    def test_keyed_compressor_ducks_only_on_hits(self):
        self.keyed_project()
        left, _ = self.mix()
        for start in (0.25, 0.69):
            self.assertLess(rms(left[round(SR * start):round(SR * (start + 0.05))]), 0.03)
        for start in (0.03, 0.49, 0.88):
            self.assertAlmostEqual(rms(left[round(SR * start):round(SR * (start + 0.05))]), 0.1414, delta=0.001)
        self.proj["tracks"][0]["solo"] = True
        solo_left, solo_right = self.mix()
        self.assertLess(max(abs(a - b) for a, b in zip(solo_left, solo_right)), 0.0001)
        self.assertEqual(list(left), list(solo_left))
        for track in self.proj["tracks"]:
            track["sends"] = [{"bus_id": "shared", "level": 0.5}]
        self.proj["tracks"].append({"id": "shared", "kind": "aux"})
        solo_left, solo_right = self.mix()
        self.assertLess(max(abs(a - b) for a, b in zip(solo_left, solo_right)), 0.0001)
        self.assertAlmostEqual(rms(solo_left), rms(left) * 1.5, delta=0.0001)

    def test_equal_power_overlap(self):
        self.source("a", tone(400))
        self.proj["audio_refs"].append({"id": "b", "relative_path": self.wav("b", tone(800))})
        self.proj["clips"].insert(0, {"id": "b", "track_id": "a", "start_tick": 480,
                                      "length_ticks": 960, "audio_ref_id": "b"})
        for backend in (ar._np, None):
            with patch.object(ar, "_np", backend), patch.object(ar, "CHUNK_SECONDS", 0.13):
                left, _ = self.mix()
                for i in range(10, 20):
                    self.assertAlmostEqual(rms(left[i * 2400:(i + 1) * 2400]), 0.1414, delta=0.002)
        self.proj["clips"][0]["fade_in_ticks"] = 480
        self.proj["clips"][1]["fade_out_ticks"] = 480
        # Linear edge fades must not turn the equal-power overlap into a 3 dB dip.
        left, _ = self.mix()
        self.assertAlmostEqual(rms(left[34800:37200]), 0.1414, delta=0.002)

    def test_multiple_contained_takes_fade_out_and_back(self):
        self.source("bed", [8192] * SR)
        self.proj["audio_refs"].append({"id": "silent", "relative_path": self.wav("silent", [0] * SR)})
        for tick in (120, 600):
            self.proj["clips"].append(dict(id=str(tick), track_id="bed", audio_ref_id="silent",
                                           start_tick=tick, length_ticks=240))
        for backend in (ar._np, None):
            with patch.object(ar, "_np", backend), patch.object(ar, "CHUNK_SECONDS", 0.09):
                left, _ = self.mix()
                for start in (6000, 30000):
                    for offset, gain in ((0, 1), (3000, 2**-0.5), (6000, 0), (9000, 2**-0.5), (12000, 1)):
                        self.assertAlmostEqual(left[start + offset], 0.25 * gain, delta=0.0002)

    def test_sampler_uses_stereo_wav_velocity_loop_and_drum_fallback(self):
        path = self.wav("hit", [8192, -4096] * 4800, channels=2)
        self.proj.update(
            tracks=[dict(id="rack", kind="sampler", gain=1, drum_pads=[dict(note=50, audio_ref_id="hit")])],
            audio_refs=[dict(id="hit", relative_path=path)],
            clips=[dict(id="c", track_id="rack", start_tick=60, length_ticks=960,
                        loop_enabled=True, loop_length_ticks=480)],
            notes=[dict(clip_id="c", pitch=50, velocity=64, start_tick=60, length_ticks=1),
                   dict(clip_id="c", pitch=38, velocity=127, start_tick=240, length_ticks=1)],
        )
        for backend in (ar._np, None):
            with patch.object(ar, "_np", backend), patch.object(ar, "CHUNK_SECONDS", 0.06):
                left, right = self.mix()
                self.assertFalse(any(left[:6000]))
                for index in (6000, 10500, 30000):
                    self.assertAlmostEqual(left[index], 0.25 * 64 / 127, delta=0.0001)
                    self.assertAlmostEqual(right[index], -0.125 * 64 / 127, delta=0.0001)
                self.assertGreater(rms(left[15000:17000]), 0.01)
                self.assertEqual(list(left[15000:17000]), list(right[15000:17000]))

    def test_print_preserves_clean_and_over_unity_peaks_and_redirects_keys(self):
        con = self.enterContext(closing(db.connect(str(self.app / "data" / "print.db"))))
        con.execute("INSERT INTO daw_projects VALUES ('song','Test',120,1,0,0)")
        path = self.wav("key", [30704] * 44100, rate=44100)
        self.proj["audio_refs"].append(dict(id="key", relative_path=path))
        self.proj["tracks"].append(dict(id="key", kind="audio", gain=0.25))
        self.proj["clips"].append(dict(id="key", track_id="key", audio_ref_id="key", length_ticks=960))
        self.proj["tracks"].extend(dict(id=tid, kind="audio", sidechain_source_track_id="key")
                                  for tid in ("one", "two"))
        for section in ("tracks", "clips", "audio_refs"):
            for rec in self.proj[section]:
                bounce._put(con, "song", section, rec)
        for gain_db, backend in ((0, ar._np), (12, ar._np), (12, None)):
            with patch.object(ar, "_np", backend):
                self.proj = main._load(con, "song")
                clip = next(c for c in self.proj["clips"] if c["id"] == "key")
                clip["gain_db"] = gain_db
                bounce._put(con, "song", "clips", clip)
                before = max(self.mix(sample_rate=44100)[0])
                if gain_db:
                    self.assertGreater(before, 0.85)
                frozen = bounce.freeze_track(self.app, con, self.proj, "key")
                self.proj = main._load(con, "song")
                if not gain_db:
                    with wave.open(str(self.app / frozen["relative_path"]), "rb") as wf:
                        peak = max(ar._decode_pcm(wf.readframes(44100), 3, 2)[0])
                        self.assertAlmostEqual(peak, 0.937, delta=0.002)
                self.assertLess(abs(20 * math.log10(max(self.mix(sample_rate=44100)[0]) / before)), 0.2)
                bounce.unfreeze_track(con, self.proj, "key")
        self.proj = main._load(con, "song")
        result = bounce.bounce_track_in_place(self.app, con, self.proj, "key")
        self.proj = main._load(con, "song")
        self.assertLess(abs(20 * math.log10(max(self.mix(sample_rate=44100)[0]) / before)), 0.2)
        tracks = {t["id"]: t for t in self.proj["tracks"]}
        self.assertTrue(tracks["key"]["mute"])
        for tid in ("one", "two"):
            self.assertEqual(tracks[tid]["sidechain_source_track_id"], result["new_track_id"])

    def test_stems_include_routed_inputs_and_keep_the_project_span(self):
        self.source("short", tone(), output_bus_id="group")
        self.proj["clips"][0]["length_ticks"] = 480
        self.source("long", tone(550), sends=[{"bus_id": "return", "level": 0.25}])
        self.proj["tracks"].extend([{"id": "group", "kind": "bus", "gain": 0.5},
                                    {"id": "return", "kind": "aux"}, {"id": "empty", "kind": "audio"}])
        stems = bounce.export_stems(self.app, self.proj, {"sample_rate": SR})["stems"]
        # Default stems form a mutually exclusive pre-master partition (short runs through group, avoiding double-counting).
        self.assertEqual([s["track_id"] for s in stems], ["short", "long", "return"])
        for stem, peak in zip(stems, (0.1, 0.2, 0.05)):
            with wave.open(str(self.app / stem["relative_path"]), "rb") as wf:
                self.assertEqual(wf.getnframes(), SR)
                values = ar._decode_pcm(wf.readframes(SR), wf.getsampwidth(), 2)[0]
                self.assertAlmostEqual(max(values), peak, delta=0.002)
                if stem["track_id"] == "short":
                    self.assertFalse(any(values[SR // 2:]))
        subset = bounce.export_stems(self.app, self.proj, {"track_ids": ["short"], "sample_rate": SR})
        self.assertEqual(len(subset["stems"]), 1)
        self.assertEqual(subset["stems"][0]["track_id"], "short")

    def test_pcm24_resume_and_stdlib_parity(self):
        self.keyed_project()
        opts = {"sample_rate": SR, "bit_depth": 24}
        full = ar.render_arrangement(self.app, self.proj, opts)
        self.assertEqual(full["bytes"], 44 + SR * 6)
        with wave.open(str(self.app / full["relative_path"]), "rb") as wf:
            self.assertEqual(wf.getsampwidth(), 3)
            raw = wf.readframes(SR)
            self.assertGreater(len(set(raw[::6])), 100)
            self.assertLess(min(ar._decode_pcm(raw, 3, 2)[0]), -0.18)
        with patch.object(ar, "_np", None), patch.object(ar, "CHUNK_SECONDS", 0.25), patch.object(ar, "time") as clock:
            clock.monotonic.side_effect = count()
            job = ar.render_arrangement(self.app, self.proj, dict(opts, max_wall_seconds=0.2))
            self.assertFalse(job["done"])
            while not job["done"]:
                job = ar.render_arrangement(self.app, self.proj, {"job_id": job["job_id"], "max_wall_seconds": 0.2})
            self.assertEqual(job["sha256"], full["sha256"])

    def test_freeze_unfreeze_bounce_and_stems(self):
        con = self.enterContext(closing(db.connect(str(self.app / "data" / "song.db"))))
        con.execute("INSERT INTO daw_projects VALUES ('song','Test',120,1,0,0)")
        self.proj.update(
            tracks=[{"id": "m", "kind": "midi", "name": "Lead", "gain": 0.4, "pan": -0.5,
                     "fx_chain": [{"type": "lowpass", "params": {"frequency": 600}}]},
                    {"id": "n", "kind": "midi", "name": "Bass", "gain": 0.7}],
            clips=[{"id": t, "track_id": t, "length_ticks": ticks} for t, ticks in (("m", 480), ("n", 960))],
            notes=[{"id": t, "clip_id": t, "pitch": pitch, "length_ticks": 400} for t, pitch in (("m", 71), ("n", 40))],
            automation=[{"id": "gain", "track_id": "m", "param": "gain_db", "points": [{"tick": 0, "value": -6}]}],
        )
        for section in ("tracks", "clips", "notes", "automation"):
            for record in self.proj[section]:
                con.execute("INSERT INTO daw_records VALUES (?,?,?,?)", ("song", section, record["id"], json.dumps(record)))
        original = self.proj
        before = self.mix(sample_rate=44100)[0]
        with db.tx(con):
            frozen = bounce.freeze_track(self.app, con, original, "m")
        self.assertEqual(frozen["revision"], 2)
        self.assertTrue(frozen["relative_path"].startswith("data/renders/freeze/"))
        self.proj = main._load(con, "song")
        self.assertEqual(self.proj["tracks"][0]["frozen_at_revision"], 1)
        self.assertEqual(self.proj["notes"], original["notes"])
        self.assertEqual(self.proj["clips"], original["clips"])
        self.assertEqual(len(self.proj["audio_refs"][0]["peaks"]), 128)
        with self.assertRaises(bounce.BounceError):
            bounce.unfreeze_track(con, original, "m")
        self.assertEqual(main._load(con, "song"), self.proj)
        after = self.mix(sample_rate=44100)[0]
        self.assertLess(max(abs(a - b) for a, b in zip(before, after)), 0.00004)
        self.proj["tracks"][0].update(gain=0, solo=True)
        with patch.object(ar, "_mix_midi_chunk", side_effect=AssertionError("synth ran on frozen track")):
            self.assertFalse(any(self.mix(sample_rate=44100)[0]))
        restored = bounce.unfreeze_track(con, main._load(con, "song"), "m")
        self.assertEqual(restored["revision"], 3)
        self.proj = main._load(con, "song")
        self.assertFalse(self.proj["tracks"][0]["frozen"])
        self.assertNotIn("frozen_audio_ref_id", self.proj["tracks"][0])
        printed = bounce.bounce_track_in_place(self.app, con, self.proj, "m")
        self.assertEqual(printed["revision"], 4)
        self.assertTrue(printed["relative_path"].startswith("data/renders/bounce/"))
        self.proj = main._load(con, "song")
        self.assertTrue(self.proj["tracks"][0]["mute"])
        self.assertEqual(self.proj["tracks"][-1]["name"], "Lead (Bounce)")
        self.assertEqual(len(self.proj["audio_refs"][0]["peaks"]), 128)
        self.assertLess(max(abs(a - b) for a, b in zip(before, self.mix(sample_rate=44100)[0])), 0.00004)
        for depth in (16, 24):
            result = bounce.export_stems(self.app, self.proj, {"bit_depth": depth})
            self.assertEqual({s["track_id"] for s in result["stems"]}, {"n", printed["new_track_id"]})
            for stem in result["stems"]:
                path = self.app / stem["relative_path"]
                self.assertEqual(path.parent, self.app / "data/renders/stems/song-r4")
                self.assertEqual(stem["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
                with wave.open(str(path), "rb") as wf:
                    self.assertEqual(wf.getnframes(), 44100)
                    self.assertEqual(wf.getsampwidth(), depth // 8)
                    self.assertTrue(any(wf.readframes(44100)))
        self.assertEqual(main._load(con, "song"), self.proj)
