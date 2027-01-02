"""Wave 20 / v2.1.0 Track 6B Final Zero-Defect Regression Suite.

Covers every P0/P1/P2 defect across src/critic.py, src/revise.py, src/composer.py,
src/producer.py, src/worker.py, src/backends.py, and src/instrument_packs.py.
"""
from __future__ import annotations

from array import array
from contextlib import closing
import json
import math
import os
from pathlib import Path
import socket
import struct
import sys
from tempfile import TemporaryDirectory, gettempdir
import threading
import unittest
from unittest.mock import patch
import wave

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TESTS = ROOT / "tests"
for _p in (str(SRC), str(TESTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import automation  # noqa: E402
import backends  # noqa: E402
import composer  # noqa: E402
import critic  # noqa: E402
import db  # noqa: E402
import fx  # noqa: E402
import instrument_packs  # noqa: E402
import main  # noqa: E402
import master  # noqa: E402
import music_theory as theory  # noqa: E402
import producer  # noqa: E402
import revise  # noqa: E402
import worker  # noqa: E402

SR = 44100
_DUAL_CARDS = [
    dict(index=0, uuid="GPU-3060-aux", name="NVIDIA GeForce RTX 3060", vram_total_mb=12288, vram_free_mb=11000),
    dict(index=1, uuid="GPU-3090-pri", name="NVIDIA GeForce RTX 3090", vram_total_mb=24576, vram_free_mb=20000),
]


def _off_c_temp() -> Path:
    if os.name == "nt":
        root = Path(os.environ.get("TEMP", ""))
        if not root.is_absolute() or backends.is_c_drive_path(root):
            root = Path(r"E:\AgentRocko_tmp\temp")
    else:
        root = Path(gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    backends.assert_off_c_drive(root, "Wave 20 test temp")
    return root


def _c_major_chord(amp: float = 0.30, duration_s: float = 1.0, sr: int = 8000) -> tuple[list[float], list[float]]:
    n = int(round(duration_s * sr))
    left: list[float] = []
    right: list[float] = []
    for i in range(n):
        t = math.tau * i / sr
        mid = amp * (0.45 * math.sin(110.0 * t) + 0.55 * math.sin(659.255 * t) + 0.20 * math.sin(987.767 * t))
        side = amp * 0.12 * math.sin(1318.51 * t)
        left.append(mid + side)
        right.append(mid - side)
    return left, right


def _write_pcm16_wav(path: Path, left: list[float], right: list[float], sr: int = SR) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = array("h")
    for a, b in zip(left, right):
        buf.append(max(-32767, min(32767, int(round(a * 32767.0)))))
        buf.append(max(-32767, min(32767, int(round(b * 32767.0)))))
    with wave.open(str(path), "wb") as wf:
        wf.setparams((2, 2, sr, 0, "NONE", ""))
        wf.writeframes(buf.tobytes())


def _write_float_wav(
    path: Path,
    left: list[float],
    right: list[float],
    sr: int = 8000,
    *,
    bits: int = 32,
    extensible: bool = False,
) -> None:
    """Write a compliant IEEE float WAV (format_tag=3 or 0xFFFE extensible, 32- or 64-bit)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    width = bits // 8
    fmt_char = "f" if bits == 32 else "d"
    interleaved: list[float] = []
    for a, b in zip(left, right):
        interleaved.append(float(a))
        interleaved.append(float(b))
    data = struct.pack(f"<{len(interleaved)}{fmt_char}", *interleaved)
    channels = 2
    stride = channels * width
    byte_rate = sr * stride
    if extensible:
        subformat = struct.pack("<I", 3) + bytes.fromhex("00001000800000aa00389b71")
        fmt_body = struct.pack("<HHIIHHHHI", 0xFFFE, channels, sr, byte_rate, stride, bits, 22, bits, 0x3) + subformat
    else:
        fmt_body = struct.pack("<HHIIHHH", 3, channels, sr, byte_rate, stride, bits, 0)
    fact_chunk = b"fact" + struct.pack("<II", 4, len(left))
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body + fact_chunk + b"data" + struct.pack("<I", len(data)) + data
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)


class _ProjectCase(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory(dir=_off_c_temp())))
        (self.app / "data").mkdir(parents=True, exist_ok=True)
        self.con = self.enterContext(closing(db.connect(str(self.app / "data/project.db"))))
        self.pid = "proj-w20"
        self.con.execute("INSERT INTO daw_projects VALUES (?,?,?,?,0,0)", (self.pid, "Wave 20 Test", 120, 1))
        self.project = {"id": self.pid, "name": "Wave 20 Test", "bpm": 120, "revision": 1}

    def put_record(self, section: str, record: dict) -> None:
        self.con.execute(
            "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
            (self.pid, section, record["id"], json.dumps(record, separators=(",", ":"))),
        )


# ---------------------------------------------------------------------------
# Defect 1: P0 Float WAV Critic Corruption
# ---------------------------------------------------------------------------
class FloatWavCriticTests(_ProjectCase):
    def test_float32_float64_and_extensible_wavs_zero_dc_and_no_false_clicks(self):
        left, right = _c_major_chord(amp=0.32, duration_s=1.0, sr=8000)
        pcm_path = self.app / "data/ref_pcm16.wav"
        f32_path = self.app / "data/ref_f32.wav"
        f64_path = self.app / "data/ref_f64.wav"
        ext_path = self.app / "data/ref_ext_f32.wav"
        _write_pcm16_wav(pcm_path, left, right, sr=8000)
        _write_float_wav(f32_path, left, right, sr=8000, bits=32, extensible=False)
        _write_float_wav(f64_path, left, right, sr=8000, bits=64, extensible=False)
        _write_float_wav(ext_path, left, right, sr=8000, bits=32, extensible=True)

        rep_pcm = critic.evaluate_audio(self.app, pcm_path, root="C", scale="major", mode="deterministic")
        for label, path in (("f32", f32_path), ("f64", f64_path), ("ext_f32", ext_path)):
            with self.subTest(fmt=label):
                rep = critic.evaluate_audio(self.app, path, root="C", scale="major", mode="deterministic")
                self.assertEqual(rep["faults"], [], rep)
                self.assertEqual(rep["verdict"], "release_ready")
                self.assertLess(abs(rep["metrics"]["dc_offset"]), 1e-4, rep["metrics"])
                self.assertEqual(rep["metrics"]["click_events"], 0)
                self.assertEqual(rep["metrics"]["silence_dropouts"], 0)
                self.assertAlmostEqual(rep["metrics"]["integrated_lufs"], rep_pcm["metrics"]["integrated_lufs"], delta=0.1)
                self.assertAlmostEqual(rep["metrics"]["in_key_ratio"], rep_pcm["metrics"]["in_key_ratio"], delta=0.01)

    def test_float32_still_detects_real_dropout_and_click(self):
        sr = 4000
        seg_l, seg_r = _c_major_chord(amp=0.25, duration_s=0.5, sr=sr)
        # 1.75 s internal dropout + isolated impulse click inside 32-bit IEEE float WAV.
        drop_l = seg_l + [0.0] * int(sr * 1.75) + seg_l
        drop_r = seg_r + [0.0] * int(sr * 1.75) + seg_r
        drop_l[sr // 4] = 0.92
        p = self.app / "data/faulted_f32.wav"
        _write_float_wav(p, drop_l, drop_r, sr=sr, bits=32)

        rep = critic.evaluate_audio(self.app, p, root="C", scale="major", mode="deterministic")
        codes = {f["code"] for f in rep["faults"]}
        self.assertIn("dead_silence_dropout", codes)
        self.assertIn("boundary_click_dc_offset", codes)
        self.assertEqual(rep["metrics"]["silence_dropouts"], 1)
        self.assertGreaterEqual(rep["metrics"]["click_events"], 1)


# ---------------------------------------------------------------------------
# Defect 2: P0 Composer Preserves Existing Master Rack & Tempo Map
# ---------------------------------------------------------------------------
class ComposerPreservationTests(_ProjectCase):
    def test_commit_composition_preserves_existing_12_slot_master_and_tempo_map(self):
        user_master_chain = fx.normalize([
            {"type": "chorus", "params": {"rate": round(0.4 + 0.15 * i, 2), "depth": 0.003, "wet": 0.2}}
            for i in range(fx.MAX_CHAIN)
        ])
        user_timeline = {
            "id": "timeline",
            "tempo_map": [
                {"tick": 0, "bpm": 112, "curve": "step"},
                {"tick": 1920, "bpm": 134, "curve": "linear"},
            ],
            "meter_map": [
                {"tick": 0, "numerator": 4, "denominator": 4},
                {"tick": 3840, "numerator": 3, "denominator": 4},
            ],
        }
        self.put_record(
            "tracks",
            {
                "id": master.MASTER_ID,
                "name": "Master",
                "kind": "master",
                "gain": 1.0,
                "pan": 0.0,
                "fx_chain": user_master_chain,
            },
        )
        self.put_record("meta", user_timeline)
        self.con.execute("UPDATE daw_projects SET bpm=112 WHERE id=?", (self.pid,))

        proj = main._load(self.con, self.pid, sections=main.SECTIONS)
        rec = composer.commit_composition(
            self.app,
            self.con,
            proj,
            {
                "project_id": self.pid,
                "expected_revision": 1,
                "request_id": "comp-preserve-1",
                "genre": "jazz",
                "bars": 4,
                "seed": 5,
            },
        )
        self.assertEqual(rec["revision"], 2)
        loaded = main._load(self.con, self.pid, sections=main.SECTIONS)
        m_track = master.find(loaded["tracks"])
        self.assertEqual(m_track["fx_chain"], user_master_chain, "Existing 12-slot t-master rack must be preserved")
        tl = next(m for m in loaded["meta"] if m["id"] == "timeline")
        self.assertEqual(tl["tempo_map"], user_timeline["tempo_map"], "Existing multi-point tempo map must be preserved")
        self.assertEqual(tl["meter_map"], user_timeline["meter_map"], "Existing multi-point meter map must be preserved")
        self.assertEqual(loaded["bpm"], 112)

        # Explicit bpm override updates tick-0 while keeping downstream tempo point AND still preserving t-master.
        rec2 = composer.commit_composition(
            self.app,
            self.con,
            loaded,
            {
                "project_id": self.pid,
                "expected_revision": 2,
                "request_id": "comp-override-bpm",
                "genre": "rock",
                "bpm": 128,
                "bars": 4,
                "seed": 9,
            },
        )
        self.assertEqual(rec2["revision"], 3)
        loaded2 = main._load(self.con, self.pid, sections=main.SECTIONS)
        self.assertEqual(master.find(loaded2["tracks"])["fx_chain"], user_master_chain)
        tl2 = next(m for m in loaded2["meta"] if m["id"] == "timeline")
        self.assertEqual(tl2["tempo_map"][0]["bpm"], 128)
        self.assertEqual(tl2["tempo_map"][1], {"tick": 1920, "bpm": 134, "curve": "linear"})


# ---------------------------------------------------------------------------
# Defect 3: Revision Rack Protection, EQ Eviction & Honest Reports
# ---------------------------------------------------------------------------
class RevisionProtectionTests(_ProjectCase):
    def test_ensure_master_limiter_never_shrinks_12_slot_rack_with_two_limiters(self):
        ten_user = [
            {"type": "chorus", "params": {"rate": round(0.5 + 0.1 * i, 2), "depth": 0.002, "wet": 0.2}}
            for i in range(10)
        ]
        chain_12 = fx.normalize([
            *ten_user[:5],
            {"type": "limiter_tp", "params": {"ceiling_dbtp": -0.5, "lookahead_ms": 5.0, "release_ms": 60.0, "oversample": 4}},
            *ten_user[5:],
            {"type": "limiter_tp", "params": {"ceiling_dbtp": -0.1, "lookahead_ms": 5.0, "release_ms": 60.0, "oversample": 4}},
        ])
        track = {"id": master.MASTER_ID, "kind": "master", "fx_chain": chain_12}
        ok = revise._ensure_master_limiter(track, ceiling_dbtp=-1.0)
        self.assertTrue(ok)
        self.assertEqual(len(track["fx_chain"]), fx.MAX_CHAIN, "12-slot rack must NOT shrink to 11")
        self.assertEqual(track["fx_chain"][5]["params"]["ceiling_dbtp"], -0.5, "First limiter must remain untouched")
        self.assertEqual(track["fx_chain"][11]["params"]["ceiling_dbtp"], -1.0, "Last limiter updated in-place")

    def test_upsert_eq_pro_band_never_evicts_user_highpass_when_8_bands_full(self):
        eight_bands = [
            {"type": "highpass", "freq": 30.0, "gain": 0.0, "q": 0.707, "mode": "stereo"},
            {"type": "lowpass", "freq": 16500.0, "gain": 0.0, "q": 0.707, "mode": "stereo"},
            {"type": "peak", "freq": 120.0, "gain": 1.5, "q": 1.0, "mode": "stereo"},
            {"type": "peak", "freq": 600.0, "gain": -1.0, "q": 1.0, "mode": "stereo"},
            {"type": "peak", "freq": 1200.0, "gain": 1.2, "q": 1.0, "mode": "stereo"},
            {"type": "peak", "freq": 2100.0, "gain": -1.5, "q": 1.0, "mode": "stereo"},
            {"type": "peak", "freq": 5500.0, "gain": 2.0, "q": 1.0, "mode": "stereo"},
            {"type": "highshelf", "freq": 10000.0, "gain": 1.0, "q": 0.707, "mode": "stereo"},
        ]
        track = {
            "id": master.MASTER_ID,
            "kind": "master",
            "fx_chain": fx.normalize([{"type": "eq_pro", "params": {"bands": eight_bands}}]),
        }
        before = json.dumps(track["fx_chain"])
        # Request a non-matching peak at 300 Hz (no existing peak in 140..480 Hz).
        applied = revise._upsert_eq_pro_band(
            track,
            band_type="peak",
            freq=300.0,
            gain=-3.0,
            q=1.1,
            match_range=(140.0, 480.0),
            match_types=("peak",),
        )
        self.assertFalse(applied)
        self.assertEqual(json.dumps(track["fx_chain"]), before)
        bands_after = track["fx_chain"][0]["params"]["bands"]
        self.assertTrue(any(b["type"] == "highpass" and b["freq"] == 30.0 for b in bands_after))
        self.assertTrue(any(b["type"] == "lowpass" and b["freq"] == 16500.0 for b in bands_after))

    def test_reference_match_merges_without_clobbering_master_and_loudness_report_is_honest(self):
        ref_rel = "data/ref_bright.wav"
        rl, rr = _c_major_chord(amp=0.32, duration_s=0.5, sr=SR)
        _write_pcm16_wav(self.app / ref_rel, rl, rr, sr=SR)

        # Case A: 12-slot full master rack -> reference match AND loudness_out_of_target must NOT clobber or lie.
        full_chain = fx.normalize([
            {"type": "chorus", "params": {"rate": round(0.5 + 0.1 * i, 2), "depth": 0.002, "wet": 0.2}}
            for i in range(fx.MAX_CHAIN)
        ])
        self.put_record("tracks", {"id": master.MASTER_ID, "name": "Master", "kind": "master", "gain": 1.0, "pan": 0.0, "fx_chain": full_chain})
        eval_loud = {
            "score": 60.0,
            "verdict": "needs_revision",
            "faults": [{"code": "loudness_out_of_target", "severity": "high", "window_s": [0, 4], "detail": "", "suggested_fix": ""}],
            "metrics": {"integrated_lufs": -34.0, "target_lufs": -14.0},
        }
        fixes_full = revise.plan_targeted_fixes(
            self.con, self.pid, eval_loud, "pop", "C", "major", 1, app_dir=self.app, reference_wav_path=ref_rel
        )
        loaded = main._load(self.con, self.pid)
        self.assertEqual(master.find(loaded["tracks"])["fx_chain"], full_chain)
        self.assertIn("skipped_full_rack:t-master", fixes_full)
        self.assertFalse(any("comp_pro makeup" in f for f in fixes_full), fixes_full)
        self.assertFalse(any("limiter_tp=-1.0dBTP" in f for f in fixes_full), fixes_full)
        self.assertFalse(any("master.match_reference" in f for f in fixes_full), fixes_full)

        # Case B: Master rack with user inserts + free slots -> merges ONLY eq_pro/ms_imager/limiter_tp, preserving user inserts!
        custom_chain = fx.normalize([
            {"type": "saturator_os", "params": {"mode": "tape", "drive": 2.0, "tone": 12000.0, "wet": 0.3}},
            {"type": "reverb_pro", "params": {"mode": "hall", "decay": 2.2, "lowcut_hz": 200.0, "wet": 0.15}},
        ])
        self.put_record("tracks", {"id": master.MASTER_ID, "name": "Master", "kind": "master", "gain": 1.0, "pan": 0.0, "fx_chain": custom_chain})
        fixes_merge = revise.plan_targeted_fixes(
            self.con, self.pid, {"score": 100.0, "verdict": "release_ready", "faults": [], "metrics": {}},
            "pop", "C", "major", 1, app_dir=self.app, reference_wav_path=ref_rel,
        )
        self.assertIn("master.match_reference(t-master)", fixes_merge)
        merged_chain = master.find(main._load(self.con, self.pid)["tracks"])["fx_chain"]
        merged_types = [s["type"] for s in merged_chain]
        self.assertIn("saturator_os", merged_types, "User saturator_os must be preserved")
        self.assertIn("reverb_pro", merged_types, "User reverb_pro must be preserved")
        self.assertIn("eq_pro", merged_types)
        self.assertIn("ms_imager", merged_types)
        self.assertEqual(merged_types[-1], "limiter_tp")


# ---------------------------------------------------------------------------
# Defect 4: Harmony Damage, User Automation & Key Check Reliability
# ---------------------------------------------------------------------------
class HarmonyAndAutomationProtectionTests(_ProjectCase):
    def test_jazz_funk_experimental_no_false_key_clash_and_real_clash_caught(self):
        import arrangement_render

        for g in ("jazz", "funk_soul", "experimental"):
            with self.subTest(genre=g):
                pid = f"p-{g}"
                self.con.execute("INSERT INTO daw_projects VALUES (?,?,?,?,0,0)", (pid, g, 240, 1))
                proj = main._load(self.con, pid, sections=main.SECTIONS)
                rec = composer.commit_composition(
                    self.app, self.con, proj,
                    {"project_id": pid, "expected_revision": 1, "request_id": f"req-{g}", "genre": g, "bars": 4, "bpm": 240, "seed": 7},
                )
                loaded = main._load(self.con, pid, sections=main.SECTIONS)
                ren = arrangement_render.render_arrangement(
                    self.app, loaded, {"format": "wav", "sample_rate": 44100, "bit_depth": 16, "output_name": f"key-{g}"}
                )
                ev = critic.evaluate_audio(self.app, ren["relative_path"], genre=g, root=rec["root"], scale=rec["scale"], mode="deterministic")
                self.assertNotIn("out_of_key_clash", [f["code"] for f in ev["faults"]], ev)

        # Real planted dissonant clash inside a jazz evaluation MUST still be caught!
        sr = 8000
        n = sr
        clashing = [0.35 * math.sin(math.tau * 622.254 * i / sr) + 0.35 * math.sin(math.tau * 739.989 * i / sr) for i in range(n)]
        p = self.app / "data/jazz_clash.wav"
        _write_pcm16_wav(p, clashing, clashing, sr=sr)
        ev_bad = critic.evaluate_audio(self.app, p, genre="jazz", root="C", scale="major", mode="deterministic")
        self.assertIn("out_of_key_clash", [f["code"] for f in ev_bad["faults"]])

    def test_surgical_harmony_repair_preserves_jazz_passing_notes_and_fixes_real_clash(self):
        # Track 1: Valid jazz walking bass with short chromatic passing tones (should NOT be touched!).
        self.put_record("tracks", {"id": "t-jazz-bass", "name": "Upright Bass", "kind": "midi", "role": "bass", "gain": 0.85, "pan": 0.0, "fx_chain": []})
        self.put_record("clips", {"id": "c-jb", "track_id": "t-jazz-bass", "kind": "midi", "start_tick": 0, "length_ticks": 3840})
        jazz_notes = [
            # C major notes + short 180-tick chromatic passing tone C#(49) -> D(50) + 240-tick passing Eb(51) -> E(52).
            {"id": "nj-0", "clip_id": "c-jb", "pitch": 48, "start_tick": 0, "length_ticks": 480, "velocity": 90},
            {"id": "nj-1", "clip_id": "c-jb", "pitch": 49, "start_tick": 480, "length_ticks": 180, "velocity": 80},
            {"id": "nj-2", "clip_id": "c-jb", "pitch": 50, "start_tick": 660, "length_ticks": 480, "velocity": 92},
            {"id": "nj-3", "clip_id": "c-jb", "pitch": 51, "start_tick": 1140, "length_ticks": 240, "velocity": 78},
            {"id": "nj-4", "clip_id": "c-jb", "pitch": 52, "start_tick": 1380, "length_ticks": 480, "velocity": 94},
            {"id": "nj-5", "clip_id": "c-jb", "pitch": 55, "start_tick": 1920, "length_ticks": 480, "velocity": 90},
            {"id": "nj-6", "clip_id": "c-jb", "pitch": 57, "start_tick": 2400, "length_ticks": 480, "velocity": 90},
            {"id": "nj-7", "clip_id": "c-jb", "pitch": 60, "start_tick": 2880, "length_ticks": 480, "velocity": 92},
        ]
        for n in jazz_notes:
            self.put_record("notes", n)

        # Track 2: Genuinely clashing sustained pad (100% off-scale whole notes).
        self.put_record("tracks", {"id": "t-bad-pad", "name": "Bad Pad", "kind": "midi", "role": "pad", "gain": 0.85, "pan": 0.0, "fx_chain": []})
        self.put_record("clips", {"id": "c-bp", "track_id": "t-bad-pad", "kind": "midi", "start_tick": 0, "length_ticks": 3840})
        bad_notes = [
            {"id": f"nb-{i}", "clip_id": "c-bp", "pitch": p, "start_tick": i * 960, "length_ticks": 900, "velocity": 95}
            for i, p in enumerate((61, 66, 68, 70))
        ]
        for n in bad_notes:
            self.put_record("notes", n)

        eval_clash = {
            "score": 55.0,
            "verdict": "needs_revision",
            "faults": [{"code": "out_of_key_clash", "severity": "high", "window_s": [0, 4], "detail": "", "suggested_fix": ""}],
            "metrics": {},
        }
        fixes = revise.plan_targeted_fixes(self.con, self.pid, eval_clash, "jazz", "C", "major", 1)
        self.assertTrue(any("scale_snap(4 notes across 1 tracks" in f for f in fixes), fixes)

        after = {n["id"]: n for n in main._load(self.con, self.pid)["notes"]}
        for orig in jazz_notes:
            self.assertEqual(after[orig["id"]]["pitch"], orig["pitch"], f"Valid jazz note {orig['id']} was damaged!")
        c_major_pcs = set(theory.SCALES["major"])
        for orig in bad_notes:
            self.assertIn(after[orig["id"]]["pitch"] % 12, c_major_pcs)

    def test_monotonous_loop_never_overwrites_user_automation_lanes(self):
        self.put_record("tracks", {"id": "t-lead", "name": "Lead", "kind": "midi", "role": "lead", "gain": 0.85, "pan": 0.0, "fx_chain": []})
        self.put_record("clips", {"id": "c-l", "track_id": "t-lead", "kind": "midi", "start_tick": 0, "length_ticks": 7680})
        user_lanes = {
            "gain_db": [{"tick": 0, "value": -1.0, "curve": "linear"}, {"tick": 7680, "value": 0.5, "curve": "linear"}],
            "lowpass_hz": [{"tick": 0, "value": 4000.0, "curve": "linear"}, {"tick": 7680, "value": 9000.0, "curve": "linear"}],
            "reverb_wet": [{"tick": 0, "value": 0.15, "curve": "linear"}, {"tick": 7680, "value": 0.45, "curve": "linear"}],
        }
        for param, pts in user_lanes.items():
            self.put_record("automation", automation.normalize_lane({"track_id": "t-lead", "param": param, "points": pts}))

        eval_mono = {
            "score": 78.0,
            "verdict": "needs_polish",
            "faults": [{"code": "monotonous_static_loop", "severity": "medium", "window_s": [0, 16], "detail": "", "suggested_fix": ""}],
            "metrics": {},
        }
        fixes = revise.plan_targeted_fixes(self.con, self.pid, eval_mono, "pop", "C", "major", 1)
        self.assertIn("preserved_user_automation:t-lead", fixes)
        loaded_lanes = {lane["param"]: lane["points"] for lane in main._load(self.con, self.pid)["automation"]}
        for param, pts in user_lanes.items():
            self.assertEqual(loaded_lanes[param], pts, f"User automation lane {param} was overwritten!")


# ---------------------------------------------------------------------------
# Defect 5 & 6: Loudness/Reference Keep Gate & Full-Song Final Verdict
# ---------------------------------------------------------------------------
class KeepGateAndFullSongVerdictTests(_ProjectCase):
    def test_compare_ab_keeps_60_to_90_loudness_repair_and_rejects_degraded_louder_mix(self):
        eval_a = {
            "score": 60.0,
            "verdict": "needs_revision",
            "metrics": {"matched_score": 100.0, "integrated_lufs": -34.0, "target_lufs": -14.0},
            "faults": [{"code": "loudness_out_of_target", "severity": "high"}],
        }
        eval_b = {
            "score": 90.0,
            "verdict": "release_ready",
            "metrics": {"matched_score": 100.0, "integrated_lufs": -14.5, "target_lufs": -14.0},
            "faults": [],
        }
        ab = critic.compare_ab(eval_a, eval_b)
        self.assertEqual(ab["winner"], "B")
        self.assertTrue(ab["keep_b"])
        self.assertIn("loudness_out_of_target", ab["resolved_faults"])

        # Louder but clipped/degraded candidate MUST still be rejected!
        eval_clipped = {
            "score": 81.0,
            "verdict": "needs_polish",
            "metrics": {"matched_score": 81.0, "integrated_lufs": -14.0, "target_lufs": -14.0},
            "faults": [{"code": "clipping_true_peak", "severity": "high"}],
        }
        ab_bad = critic.compare_ab(eval_a, eval_clipped)
        self.assertEqual(ab_bad["winner"], "A")
        self.assertFalse(ab_bad["keep_b"])

    def test_auto_produce_keeps_loudness_only_repair_and_clean_mix_reference_match(self):
        # Part A: Quiet -34 LUFS mix where draft1 has loudness_out_of_target (rendered without target_lufs),
        # and iteration 1 resolves loudness_out_of_target -> MUST be KEPT!
        self.con.execute("UPDATE daw_projects SET bpm=240 WHERE id=?", (self.pid,))
        self.project["bpm"] = 240
        quiet_rel = "data/quiet_stem.wav"
        ql, qr = _c_major_chord(amp=0.03, duration_s=1.0, sr=SR)
        _write_pcm16_wav(self.app / quiet_rel, ql, qr, sr=SR)
        self.put_record("audio_refs", {"id": "aref-q", "name": "Quiet", "relative_path": quiet_rel})
        self.put_record("tracks", {"id": "t-q", "name": "Quiet Track", "kind": "audio", "role": "pad", "gain": 0.9, "pan": 0.0, "fx_chain": []})
        self.put_record("clips", {"id": "c-q", "track_id": "t-q", "kind": "audio", "audio_ref_id": "aref-q", "relative_path": quiet_rel, "start_tick": 0, "length_ticks": 1920})

        orig_render = revise._render_candidate
        call_idx = {"n": 0}

        def render_first_without_norm(*args, **kwargs):
            call_idx["n"] += 1
            if call_idx["n"] == 1:
                kwargs = {**kwargs, "target_lufs": None}
            return orig_render(*args, **kwargs)

        with patch.object(revise, "_render_candidate", side_effect=render_first_without_norm):
            res_loud = revise.auto_produce(
                self.app, self.con, self.project,
                dict(
                    project_id=self.pid,
                    request_id="ap-keep-loud",
                    expected_revision=1,
                    skip_compose=True,
                    genre="pop",
                    root="C",
                    scale="major",
                    target_lufs=-14.0,
                    max_iterations=1,
                    critic_mode="deterministic",
                    sample_rate=44100,
                    bit_depth=16,
                ),
            )
        self.assertEqual(res_loud["iterations_run"], 1)
        self.assertTrue(res_loud["iterations"][0]["kept"], res_loud)
        self.assertTrue(res_loud["improved"], res_loud)
        self.assertGreater(res_loud["final_score"], res_loud["draft1_score"])
        self.assertEqual(res_loud["final_verdict"], "release_ready")

        # Part B: Clean 100-pt warm mix matched against an explicitly requested bright reference -> MUST be KEPT!
        pid2 = "proj-ref-keep"
        self.con.execute("INSERT INTO daw_projects VALUES (?,?,?,?,0,0)", (pid2, "Ref Keep", 240, 1))
        n = SR
        # Warm clean C-major chord (heavy bass/low-mid, modest highs).
        wl = [0.22 * math.sin(math.tau * 130.813 * i / SR) + 0.16 * math.sin(math.tau * 261.626 * i / SR) + 0.04 * math.sin(math.tau * 3135.96 * i / SR) for i in range(n)]
        wr = [0.22 * math.sin(math.tau * 130.813 * i / SR) + 0.15 * math.sin(math.tau * 261.626 * i / SR) + 0.05 * math.sin(math.tau * 3135.96 * i / SR + 0.2) for i in range(n)]
        warm_rel = "data/warm_clean.wav"
        _write_pcm16_wav(self.app / warm_rel, wl, wr, sr=SR)
        # Bright wide reference.
        bl = [0.06 * math.sin(math.tau * 130.813 * i / SR) + 0.14 * math.sin(math.tau * 523.251 * i / SR) + 0.25 * math.sin(math.tau * 4186.01 * i / SR) + 0.24 * math.sin(math.tau * 9000.0 * i / SR) for i in range(n)]
        br = [0.06 * math.sin(math.tau * 130.813 * i / SR) + 0.14 * math.sin(math.tau * 523.251 * i / SR + 0.5) + 0.25 * math.sin(math.tau * 4186.01 * i / SR + 1.1) + 0.24 * math.sin(math.tau * 9000.0 * i / SR - 1.0) for i in range(n)]
        bright_rel = "data/bright_ref.wav"
        _write_pcm16_wav(self.app / bright_rel, bl, br, sr=SR)

        def put2(sec, rec):
            self.con.execute(
                "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
                (pid2, sec, rec["id"], json.dumps(rec, separators=(",", ":"))),
            )

        put2("audio_refs", {"id": "aref-w", "name": "Warm", "relative_path": warm_rel})
        put2("tracks", {"id": "t-w", "name": "Warm", "kind": "audio", "role": "pad", "gain": 0.9, "pan": 0.0, "fx_chain": []})
        put2("tracks", {
            "id": master.MASTER_ID, "name": "Master", "kind": "master", "gain": 1.0, "pan": 0.0,
            "fx_chain": fx.normalize([{"type": "saturator_os", "params": {"mode": "tape", "drive": 1.4, "tone": 16000.0, "wet": 0.15}}]),
        })
        put2("clips", {"id": "c-w", "track_id": "t-w", "kind": "audio", "audio_ref_id": "aref-w", "relative_path": warm_rel, "start_tick": 0, "length_ticks": 1920})

        res_ref = revise.auto_produce(
            self.app, self.con, {"id": pid2, "bpm": 240, "revision": 1},
            dict(
                project_id=pid2,
                request_id="ap-ref-keep",
                expected_revision=1,
                skip_compose=True,
                genre="pop",
                root="C",
                scale="major",
                reference_wav_path=bright_rel,
                max_iterations=1,
                critic_mode="deterministic",
                sample_rate=44100,
                bit_depth=16,
            ),
        )
        self.assertEqual(res_ref["iterations_run"], 1)
        self.assertTrue(res_ref["iterations"][0]["kept"], res_ref)
        self.assertTrue(res_ref["improved"], res_ref)
        # User saturator_os on t-master must still be preserved!
        m_types = [s["type"] for s in master.find(main._load(self.con, pid2)["tracks"])["fx_chain"]]
        self.assertIn("saturator_os", m_types)
        self.assertIn("eq_pro", m_types)
        self.assertIn("ms_imager", m_types)

    def test_full_song_final_render_is_actually_evaluated_by_critic(self):
        # 5-second song with a 2-second internal dropout AFTER the 1.5s preview cutoff!
        self.con.execute("UPDATE daw_projects SET bpm=120 WHERE id=?", (self.pid,))
        self.project["bpm"] = 120
        seg_l, seg_r = _c_major_chord(amp=0.30, duration_s=1.5, sr=SR)
        rel = "data/seg_15s.wav"
        _write_pcm16_wav(self.app / rel, seg_l, seg_r, sr=SR)
        self.put_record("audio_refs", {"id": "aref-s", "name": "Seg", "relative_path": rel})
        self.put_record("tracks", {"id": "t-s", "name": "Seg", "kind": "audio", "role": "pad", "gain": 0.9, "pan": 0.0, "fx_chain": []})
        # Clip 1: 0..1.5s (0..1440 ticks at 120 BPM); Gap: 1.5s..3.5s (2.0s dropout!); Clip 2: 3.5s..5.0s (3360..4800 ticks).
        self.put_record("clips", {"id": "c-1", "track_id": "t-s", "kind": "audio", "audio_ref_id": "aref-s", "relative_path": rel, "start_tick": 0, "length_ticks": 1440})
        self.put_record("clips", {"id": "c-2", "track_id": "t-s", "kind": "audio", "audio_ref_id": "aref-s", "relative_path": rel, "start_tick": 3360, "length_ticks": 1440})

        with patch.object(revise, "MAX_PREVIEW_SECONDS", 1.5):
            res_full = revise.auto_produce(
                self.app, self.con, self.project,
                dict(
                    project_id=self.pid,
                    request_id="ap-eval-full",
                    expected_revision=1,
                    skip_compose=True,
                    genre="pop",
                    root="C",
                    scale="major",
                    max_iterations=0,
                    critic_mode="deterministic",
                    sample_rate=44100,
                    bit_depth=16,
                ),
            )
            self.assertTrue(res_full["full_song_evaluated"])
            self.assertGreater(res_full["evaluated_duration_s"], 4.5)
            final_codes = [f["code"] for f in res_full["final_faults"]]
            self.assertIn("dead_silence_dropout", final_codes, "Late dropout after preview window MUST be caught!")
            self.assertNotEqual(res_full["final_verdict"], "release_ready")

            # preview_only=True clearly sets full_song_evaluated=False.
            pid_prev = "proj-eval-prev"
            self.con.execute("INSERT INTO daw_projects VALUES (?,?,?,?,0,0)", (pid_prev, "Prev", 120, 1))
            for sec, rec in (
                ("audio_refs", {"id": "aref-s", "name": "Seg", "relative_path": rel}),
                ("tracks", {"id": "t-s", "name": "Seg", "kind": "audio", "role": "pad", "gain": 0.9, "pan": 0.0, "fx_chain": []}),
                ("clips", {"id": "c-1", "track_id": "t-s", "kind": "audio", "audio_ref_id": "aref-s", "relative_path": rel, "start_tick": 0, "length_ticks": 1440}),
                ("clips", {"id": "c-2", "track_id": "t-s", "kind": "audio", "audio_ref_id": "aref-s", "relative_path": rel, "start_tick": 3360, "length_ticks": 1440}),
            ):
                self.con.execute(
                    "INSERT OR REPLACE INTO daw_records VALUES (?,?,?,?)",
                    (pid_prev, sec, rec["id"], json.dumps(rec, separators=(",", ":"))),
                )
            res_prev = revise.auto_produce(
                self.app, self.con, {"id": pid_prev, "bpm": 120, "revision": 1},
                dict(
                    project_id=pid_prev,
                    request_id="ap-eval-prev",
                    expected_revision=1,
                    skip_compose=True,
                    genre="pop",
                    root="C",
                    scale="major",
                    max_iterations=0,
                    critic_mode="deterministic",
                    preview_only=True,
                    sample_rate=44100,
                    bit_depth=16,
                ),
            )
            self.assertFalse(res_prev["full_song_evaluated"])
            self.assertLessEqual(res_prev["evaluated_duration_s"], 1.6)


# ---------------------------------------------------------------------------
# Defect 7: Gap Repair Sync Protection
# ---------------------------------------------------------------------------
class GapRepairSyncTests(_ProjectCase):
    def test_gap_repair_never_shifts_clip_start_tick(self):
        self.put_record("tracks", {"id": "t-a", "name": "Track A", "kind": "midi", "role": "pad", "gain": 0.8, "pan": 0.0, "fx_chain": []})
        self.put_record("tracks", {"id": "t-b", "name": "Track B", "kind": "midi", "role": "lead", "gain": 0.8, "pan": 0.0, "fx_chain": []})
        # Both tracks intentionally start at tick 960 (2-beat pickup/lead-in), with an internal gap 1920..3840.
        self.put_record("clips", {"id": "c-a1", "track_id": "t-a", "kind": "midi", "start_tick": 960, "length_ticks": 960})
        self.put_record("clips", {"id": "c-b1", "track_id": "t-b", "kind": "midi", "start_tick": 960, "length_ticks": 960})
        self.put_record("clips", {"id": "c-a2", "track_id": "t-a", "kind": "midi", "start_tick": 3840, "length_ticks": 960})

        eval_gap = {
            "score": 50.0,
            "verdict": "needs_revision",
            "faults": [{"code": "dead_silence_dropout", "severity": "high", "window_s": [1.0, 3.0], "detail": "", "suggested_fix": ""}],
            "metrics": {},
        }
        revise.plan_targeted_fixes(self.con, self.pid, eval_gap, "pop", "C", "major", 1)
        clips_after = {c["id"]: c for c in main._load(self.con, self.pid)["clips"]}
        self.assertEqual(clips_after["c-a1"]["start_tick"], 960, "Lead-in start_tick MUST NOT move to 0")
        self.assertEqual(clips_after["c-b1"]["start_tick"], 960, "Parallel track start_tick MUST remain synced at 960")
        self.assertEqual(clips_after["c-a2"]["start_tick"], 3840)
        # Mid-song gap 1920..3840 was bridged by extending c-a1's length_ticks!
        self.assertGreaterEqual(clips_after["c-a1"]["start_tick"] + clips_after["c-a1"]["length_ticks"], 3840)


# ---------------------------------------------------------------------------
# Defect 8: Daemon Fallback, Hardening, GPU Leases, Omni Readiness & Zero Confidence
# ---------------------------------------------------------------------------
class WorkerCriticLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory(dir=_off_c_temp())))
        (self.app / "data").mkdir(parents=True, exist_ok=True)
        self.enterContext(patch.dict(os.environ, ROCKO_STATE_ROOT=str(self.app / "state"),
                                     AR_MODEL_ROOT=str(self.app / "models"), HF_HOME=str(self.app / "hub"),
                                     ROCKO_CLAP_MODEL=""))

    def test_real_critic_runner_daemon_fallback_preserves_src(self):
        # End-to-end test using actual critic._RUNNER! Fallback MUST still have "src" in payload!
        mod_dir = self.app / "fake_src"
        mod_dir.mkdir(parents=True)
        (mod_dir / "critic.py").write_text(
            "def _infer(ear, path, checkpoint, prompt, sample_rate, duration_s=None):\n"
            "    return {'similarity': 0.5, 'ear': ear, 'via': 'fallback_ok'}\n",
            encoding="utf-8",
        )
        payload = {
            "ear": "clap",
            "src": str(mod_dir),
            "path": "x.wav",
            "checkpoint": "ckpt",
            "prompt": "jazz",
            "sample_rate": 44100,
            "duration_s": 1.0,
        }
        with (
            patch("worker.discover_gpus", return_value=[]),
            patch.object(worker, "ensure_worker_daemon", side_effect=worker.WorkerError("worker.daemon_unavailable", "boom")),
        ):
            res = worker.run_isolated_python(
                self.app,
                sys.executable,
                critic._RUNNER,
                payload,
                role="aux_12g",
                daemon_name="critic-clap",
                daemon_module="critic",
                daemon_func="_infer",
            )
        self.assertEqual(res, {"similarity": 0.5, "ear": "clap", "via": "fallback_ok"})
        # Caller payload dict was never mutated!
        self.assertEqual(payload["src"], str(mod_dir))

    def test_daemon_silent_client_resilience_and_concurrent_single_spawn(self):
        mod_dir = self.app / "wmod"
        mod_dir.mkdir(parents=True)
        (mod_dir / "probe_mod.py").write_text(
            "import os\ndef ping_val(v):\n    return {'v': v, 'pid': os.getpid()}\n",
            encoding="utf-8",
        )
        with patch("worker.discover_gpus", return_value=_DUAL_CARDS):
            try:
                # Spawn concurrently from 4 threads on same role -> MUST share ONE PID!
                results: list[dict] = []
                errors: list[Exception] = []

                def worker_call(idx: int):
                    try:
                        out = worker.request_worker_daemon(
                            self.app,
                            sys.executable,
                            {"v": idx},
                            role="aux_12g",
                            daemon_name="concurrent-test",
                            module="probe_mod",
                            func="ping_val",
                            src_dir=mod_dir,
                            idle_timeout_s=20.0,
                        )
                        results.append(out)
                    except Exception as exc:  # pragma: no cover
                        errors.append(exc)

                threads = [threading.Thread(target=worker_call, args=(i,)) for i in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=20.0)
                self.assertEqual(errors, [])
                self.assertEqual(len(results), 4)
                pids = {r["pid"] for r in results}
                self.assertEqual(len(pids), 1, f"Concurrent calls spawned duplicate daemons: {pids}")

                # Connect and drop immediately (silent/EOF client) -> daemon MUST stay alive!
                info = worker.ensure_worker_daemon(
                    self.app, sys.executable, role="aux_12g", daemon_name="concurrent-test",
                    src_dir=mod_dir, allowed_modules=("probe_mod",), idle_timeout_s=20.0,
                )
                with socket.create_connection(("127.0.0.1", info["port"]), timeout=2.0):
                    pass
                after = worker.request_worker_daemon(
                    self.app, sys.executable, {"v": 99}, role="aux_12g", daemon_name="concurrent-test",
                    module="probe_mod", func="ping_val", src_dir=mod_dir,
                )
                self.assertEqual(after["pid"], next(iter(pids)))
                self.assertEqual(after["v"], 99)
            finally:
                worker.stop_worker_daemon(self.app, role="aux_12g", daemon_name="concurrent-test")

    def test_gpu_lease_stops_idle_daemon_on_same_device_and_canonicalizes_ordinal(self):
        mod_dir = self.app / "dmod"
        mod_dir.mkdir(parents=True)
        (mod_dir / "echo_d.py").write_text("def f():\n    return {'ok': True}\n", encoding="utf-8")

        with patch("worker.discover_gpus", return_value=_DUAL_CARDS):
            try:
                pri_info = worker.ensure_worker_daemon(
                    self.app, sys.executable, role="primary_24g", daemon_name="critic-omni",
                    src_dir=mod_dir, allowed_modules=("echo_d",), idle_timeout_s=30.0,
                )
                aux_info = worker.ensure_worker_daemon(
                    self.app, sys.executable, role="aux_12g", daemon_name="critic-clap",
                    src_dir=mod_dir, allowed_modules=("echo_d",), idle_timeout_s=30.0,
                )
                self.assertTrue(worker._alive(pri_info["pid"]))
                self.assertTrue(worker._alive(aux_info["pid"]))

                # Another owner (ace_step) taking primary_24g MUST stop critic-omni on GPU-3090-pri
                # while leaving critic-clap on GPU-3060-aux alive!
                with worker.gpu_lease(self.app, role="primary_24g", owner="ace_step"):
                    self.assertFalse(worker._alive(pri_info["pid"]), "Idle daemon on same GPU must be stopped")
                    self.assertTrue(worker._alive(aux_info["pid"]), "Daemon on separate GPU must stay alive")

                # Canonical lease keys: ordinal "0" == "GPU-3060-aux" lock the EXACT same lease file!
                with worker.gpu_lease(self.app, role="aux_12g", owner="ace_step", device_uuid="0") as lease_info:
                    self.assertEqual(lease_info["uuid"], "GPU-3060-aux")
                    with self.assertRaises(worker.WorkerError) as caught:
                        with worker.gpu_lease(self.app, role="aux_12g", owner="critic", timeout_s=0.01, device_uuid="GPU-3060-aux"):
                            self.fail("Ordinal '0' and 'GPU-3060-aux' must lock the same GPU!")
                    self.assertEqual(caught.exception.code, "worker.lease_timeout")

                # backends._select_cuda_device also canonicalizes explicit ordinal "0" -> "GPU-3060-aux".
                env = {"CUDA_VISIBLE_DEVICES": "0"}
                dev_map = backends._select_cuda_device(env, role="aux_12g")
                self.assertEqual(dev_map["roles"]["aux_12g"], "GPU-3060-aux")
                self.assertEqual(env["CUDA_VISIBLE_DEVICES"], "0")
            finally:
                worker.stop_worker_daemon(self.app, role="primary_24g", daemon_name="critic-omni")
                worker.stop_worker_daemon(self.app, role="aux_12g", daemon_name="critic-clap")

    def test_aux_critic_inference_uses_gpu_lease_when_gpu_present(self):
        left, right = _c_major_chord(amp=0.30, duration_s=0.5, sr=8000)
        wav_path = self.app / "data/clean_gpu.wav"
        _write_pcm16_wav(wav_path, left, right, sr=8000)
        ears = {"clap": self.app, "audiobox_aesthetics": self.app, "omni_critic": self.app}
        with (
            patch("worker.discover_gpus", return_value=_DUAL_CARDS),
            patch.object(worker, "ear_paths", return_value=ears),
            patch.object(worker, "run_isolated_python") as run,
        ):
            run.side_effect = [{"similarity": 0.4}, dict(PQ=7.5, PC=7.0, CE=6.5, CU=7.0), {"caption": "Clean"}]
            critic.evaluate_audio(self.app, wav_path, root="C", scale="major", prompt="jazz")
            self.assertEqual([c.kwargs["role"] for c in run.call_args_list], ["aux_12g", "aux_12g", "primary_24g"])
            self.assertEqual([c.kwargs["exclusive_lease"] for c in run.call_args_list], [True, True, True])

    def test_omni_readiness_rejects_gguf_only_and_zero_confidence_not_inflated(self):
        # 1. Pack catalog honesty
        aes_spec = instrument_packs.PACK_CATALOG["ai-critic-aesthetics"]
        self.assertIn("staged", aes_spec["summary"].lower())
        self.assertIn("ai_critic", aes_spec["summary"])
        omni_spec = instrument_packs.PACK_CATALOG["ai-critic-omni"]
        self.assertFalse(instrument_packs._matches({"model.gguf": {"size": 100}}, omni_spec))
        self.assertTrue(
            instrument_packs._matches({"config.json": {"size": 10}, "model.safetensors": {"size": 100}}, omni_spec)
        )
        self.assertTrue(
            instrument_packs._matches({"config.json": {"size": 10}, "pytorch_model.bin": {"size": 100}}, omni_spec)
        )

        # 2. worker_status requires config.json + safetensors/bin for omni_critic ready=True!
        omni_dir = instrument_packs.pack_storage_root(self.app) / "ai-critic-omni"
        omni_dir.mkdir(parents=True)
        (omni_dir / "qwen.gguf").write_bytes(b"gguf")
        packs = [{"pack_id": "ai-critic-omni"}]
        with patch("instrument_packs.list_packs", return_value=packs), patch("worker.discover_gpus", return_value=[]):
            st_gguf = worker.worker_status(self.app)
        self.assertFalse(st_gguf["ear_details"]["omni_critic"]["ready"])

        (omni_dir / "config.json").write_text("{}", encoding="utf-8")
        (omni_dir / "model.safetensors").write_bytes(b"st")
        with patch("instrument_packs.list_packs", return_value=packs), patch("worker.discover_gpus", return_value=[]):
            st_ok = worker.worker_status(self.app)
        self.assertTrue(st_ok["ear_details"]["omni_critic"]["ready"])

        # 3. Explicit confidence=0.0 MUST stay 0.0 (never inflated to 0.75!) and emit zero neural faults.
        parsed = critic._parse_omni_response({
            "caption": "Uncertain audio",
            "musicality_1_10": 1.0,
            "confidence": 0.0,
            "defects": [{"code": "fake_clip", "detail": "guess", "severity": "high"}],
        })
        self.assertEqual(parsed["confidence"], 0.0)
        self.assertEqual(parsed["defects"][0]["confidence"], 0.0)

        left, right = _c_major_chord(amp=0.30, duration_s=0.5, sr=8000)
        wav_path = self.app / "data/zero_conf.wav"
        _write_pcm16_wav(wav_path, left, right, sr=8000)
        with (
            patch.object(worker, "ear_paths", return_value={"omni_critic": self.app}),
            patch.object(worker, "run_isolated_python", return_value={
                "caption": "Uncertain", "musicality_1_10": 1.0, "confidence": 0.0,
                "defects": [{"code": "fake_clip", "detail": "guess", "severity": "high"}],
            }),
        ):
            rep = critic.evaluate_audio(self.app, wav_path, root="C", scale="major", prompt="jazz")
        self.assertEqual(rep["neural"]["omni_critic"]["confidence"], 0.0)
        self.assertNotIn("neural_fake_clip", [f["code"] for f in rep["faults"]])
        self.assertNotIn("omni_adjustment", rep["metrics"])

    def test_release_read_cache_helper_safe_and_invokes_fadvise_on_large_files(self):
        small = self.app / "data/small.bin"
        small.write_bytes(b"1234")
        called: list[tuple[int, int, int, int]] = []

        def fake_fadvise(fd, offset, length, advice):
            called.append((fd, offset, length, advice))

        with (
            patch.object(instrument_packs.os, "posix_fadvise", fake_fadvise, create=True),
            patch.object(instrument_packs.os, "POSIX_FADV_DONTNEED", 4, create=True),
        ):
            instrument_packs._release_read_cache(small)
            self.assertEqual(called, [])
            with patch.object(instrument_packs, "_PAGE_CACHE_DROP_MIN_BYTES", 2):
                instrument_packs._release_read_cache(small)
            self.assertEqual(len(called), 1)
            self.assertEqual(called[0][1:], (0, 0, 4))


# ---------------------------------------------------------------------------
# Defect 9: Genre Honesty, Conflicting Style/Genre, Synth Meter, Take Swap & Whisper LCS
# ---------------------------------------------------------------------------
class GenreMeterSwapAndWhisperTests(_ProjectCase):
    def test_expanded_unsupported_genres_refused_and_waltz_still_allowed(self):
        proj = {"id": self.pid, "name": "Test", "bpm": 120, "revision": 1, "tracks": [], "clips": []}
        # Waltz in 3/4 MUST still match orchestral!
        waltz_plan = producer.build_session_plan(self.app, proj, {"prompt": "3/4 orchestral waltz", "bars": 8})
        self.assertEqual(waltz_plan["style"], "orchestral")
        self.assertEqual(waltz_plan["meter"], [3, 4])

        new_unsupported = (
            "indonesian gamelan ensemble",
            "uk grime instrumental",
            "dreamy shoegaze wall",
            "south african amapiano log drum",
            "brazilian samba carnival",
            "dominican bachata guitar",
            "cuban salsa brass",
            "colombian cumbia rhythm",
            "mexican mariachi trumpet",
            "punjabi bhangra dhol",
            "portuguese fado guitar",
            "klezmer clarinet dance",
            "zydeco accordion",
            "italian opera aria",
            "gregorian chant choir",
            "classic country ballad",
            "roots reggae dub",
            "trinidad calypso steelpan",
            "merengue dance",
            "argentine tango bandoneon",
        )
        for idx, bad_prompt in enumerate(new_unsupported):
            with self.subTest(prompt=bad_prompt):
                with self.assertRaises(producer.ProducerError) as perr:
                    producer.build_session_plan(self.app, proj, {"prompt": bad_prompt})
                self.assertEqual(perr.exception.code, "producer.unsupported_style")

                with self.assertRaises(composer.ComposerError) as cerr:
                    composer.commit_composition(
                        self.app, self.con, proj,
                        {"project_id": self.pid, "expected_revision": 1, "request_id": f"cu-{idx}", "prompt": bad_prompt},
                    )
                self.assertEqual(cerr.exception.code, "composer.unsupported_style")

                with self.assertRaises(revise.ReviseError) as rerr:
                    revise.auto_produce(
                        self.app, self.con, proj,
                        {"project_id": self.pid, "expected_revision": 1, "request_id": f"ru-{idx}", "prompt": bad_prompt, "critic_mode": "deterministic"},
                    )
                self.assertEqual(rerr.exception.code, "producer.unsupported_style")

    def test_conflicting_style_and_genre_refused_everywhere(self):
        proj = {"id": self.pid, "name": "Test", "bpm": 120, "revision": 1, "tracks": [], "clips": []}
        with self.assertRaises(producer.ProducerError) as perr:
            producer.build_session_plan(self.app, proj, {"style": "jazz", "genre": "rock"})
        self.assertEqual(perr.exception.code, "daw.bad_field")
        self.assertIn("Conflicting style", str(perr.exception))

        with self.assertRaises(composer.ComposerError) as cerr:
            composer.commit_composition(
                self.app, self.con, proj,
                {"project_id": self.pid, "expected_revision": 1, "request_id": "conf-c", "style": "jazz", "genre": "rock"},
            )
        self.assertEqual(cerr.exception.code, "daw.bad_field")

        with self.assertRaises(revise.ReviseError) as rerr:
            revise.auto_produce(
                self.app, self.con, proj,
                {"project_id": self.pid, "expected_revision": 1, "request_id": "conf-r", "style": "jazz", "genre": "rock", "critic_mode": "deterministic"},
            )
        self.assertEqual(rerr.exception.code, "daw.bad_field")

    def test_compose_mode_synth_and_synth_meter_exact_ticks(self):
        proj = {"id": self.pid, "name": "Meter", "bpm": 126, "revision": 1, "tracks": [], "clips": []}
        # Both compose_mode="synth" and compose_mode="synth_kit" route to synth_kit cleanly.
        for cmode in ("synth", "synth_kit"):
            plan_78 = producer.build_session_plan(
                self.app, proj, {"style": "house", "bars": 16, "meter": "7/8", "compose_mode": cmode}
            )
            self.assertEqual(plan_78["meter"], [7, 8])
            self.assertEqual(plan_78["bar_ticks"], 1680)
            max_end_78 = max(c["start_tick"] + c["length_ticks"] for c in plan_78["clips"])
            self.assertEqual(max_end_78, 26_880)

        plan_128 = producer.build_session_plan(
            self.app, proj, {"style": "house", "bars": 16, "meter": "12/8", "compose_mode": "synth"}
        )
        self.assertEqual(plan_128["meter"], [12, 8])
        self.assertEqual(plan_128["bar_ticks"], 2880)
        max_end_128 = max(c["start_tick"] + c["length_ticks"] for c in plan_128["clips"])
        self.assertEqual(max_end_128, 46_080)

        plan_34 = producer.build_session_plan(
            self.app, proj, {"style": "house", "bars": 16, "meter": "3/4", "compose_mode": "synth"}
        )
        self.assertEqual(plan_34["bar_ticks"], 1440)
        self.assertEqual(max(c["start_tick"] + c["length_ticks"] for c in plan_34["clips"]), 16 * 1440)

        plan_54 = producer.build_session_plan(
            self.app, proj, {"style": "house", "bars": 16, "meter": "5/4", "compose_mode": "synth"}
        )
        self.assertEqual(plan_54["bar_ticks"], 2400)
        self.assertEqual(max(c["start_tick"] + c["length_ticks"] for c in plan_54["clips"]), 16 * 2400)

    def test_promote_take_swaps_active_and_muted_alt_a_b_to_b_a(self):
        proj = main._load(self.con, self.pid, sections=main.SECTIONS)
        res = producer.generate_and_rank_takes(
            self.app,
            self.con,
            proj,
            dict(
                project_id=self.pid,
                request_id="takes-swap-ab",
                expected_revision=1,
                engine="synth_kit",
                num_takes=3,
                preset="techno_kick_4x4",
                prompt="punchy kick",
                bars=2,
                base_seed=201,
                start_tick=480,
            ),
        )
        group_id = res["take_group_id"]
        loaded1 = main._load(self.con, self.pid, sections=main.SECTIONS)
        clips1 = [c for c in loaded1["clips"] if c.get("take_group_id") == group_id]
        active1 = next(c for c in clips1 if not c.get("muted"))
        alts1 = [c for c in clips1 if c.get("muted")]
        ref_a = active1["audio_ref_id"]
        alt_b = alts1[0]
        ref_b = alt_b["audio_ref_id"]
        self.assertNotEqual(ref_a, ref_b)

        # Promote B into active -> active becomes B, and alt_b swaps to hold A (zero duplication!).
        promoted = producer.promote_take(
            self.con,
            loaded1,
            dict(
                project_id=self.pid,
                request_id="promote-b",
                expected_revision=loaded1["revision"],
                active_clip_id=active1["id"],
                audio_ref_id=ref_b,
            ),
        )
        self.assertEqual(promoted["audio_ref_id"], ref_b)
        self.assertEqual(promoted["swapped_alt_clip_id"], alt_b["id"])

        loaded2 = main._load(self.con, self.pid, sections=main.SECTIONS)
        clips2 = {c["id"]: c for c in loaded2["clips"] if c.get("take_group_id") == group_id}
        self.assertEqual(clips2[active1["id"]]["audio_ref_id"], ref_b)
        self.assertEqual(clips2[alt_b["id"]]["audio_ref_id"], ref_a)
        self.assertTrue(clips2[alt_b["id"]].get("muted"))
        # All 3 unique takes remain preserved across the 3 lane clips with zero duplicates!
        all_refs = [c["audio_ref_id"] for c in clips2.values()]
        self.assertEqual(len(all_refs), 3)
        self.assertEqual(len(set(all_refs)), 3)

    def test_whisper_align_lyrics_monotone_lcs_timestamps_and_order_honesty(self):
        whisper_data = {
            "engine": "faster-whisper",
            "segments": [
                {
                    "start": 0.5,
                    "end": 2.0,
                    "text": "Hello neon city",
                    "words": [
                        {"word": "Hello", "start": 0.5, "end": 0.9},
                        {"word": "neon", "start": 1.0, "end": 1.4},
                        {"word": "city", "start": 1.5, "end": 2.0},
                    ],
                },
                {
                    "start": 2.5,
                    "end": 4.2,
                    "text": "Lights fade into night",
                },
            ],
        }
        lyrics = "[Verse]\nHello neon city\nMissing line here\nLights fade into night"
        res = backends._alignment_result(whisper_data, "faster-whisper", lyrics)
        self.assertTrue(res["available"])
        self.assertEqual(res["alignment_method"], "whisper_monotone_lcs")
        self.assertEqual(len(res["aligned_lines"]), 3)
        self.assertTrue(res["aligned_lines"][0]["matched"])
        self.assertEqual(res["aligned_lines"][0]["start_s"], 0.5)
        self.assertEqual(res["aligned_lines"][0]["end_s"], 2.0)
        self.assertEqual(res["aligned_lines"][0]["coverage"], 1.0)
        self.assertFalse(res["aligned_lines"][1]["matched"])
        self.assertIsNone(res["aligned_lines"][1]["start_s"])
        self.assertTrue(res["aligned_lines"][2]["matched"])
        self.assertGreaterEqual(res["aligned_lines"][2]["start_s"], 2.5)
        self.assertLessEqual(res["aligned_lines"][2]["end_s"], 4.2)
        self.assertAlmostEqual(res["coverage"], 7 / 10)
        self.assertEqual(res["word_coverage"], res["coverage"])

        # Reversed word order MUST NOT receive 100% alignment coverage!
        reversed_res = backends._alignment_result(
            {"segments": [{"start": 0.0, "end": 2.0, "text": "city neon hello"}]},
            "whisper",
            "hello neon city",
        )
        self.assertAlmostEqual(reversed_res["coverage"], 1 / 3)


if __name__ == "__main__":
    unittest.main()
