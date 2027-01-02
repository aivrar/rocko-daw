"""Wave 4, Track 4B: Reference-Matched Mastering and Closed-Loop Autonomous Mastery (`auto_produce`)."""
from __future__ import annotations

from array import array
from contextlib import closing
import json
import math
import os
from pathlib import Path
import random
import sys
from tempfile import TemporaryDirectory, gettempdir
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import backends  # noqa: E402
import critic  # noqa: E402
import db  # noqa: E402
import fx  # noqa: E402
import main  # noqa: E402
import master  # noqa: E402
import music_theory as theory  # noqa: E402
import revise  # noqa: E402

SR = 44100


def _off_c_temp_root() -> Path:
    if os.name == "nt":
        root = Path(os.environ.get("TEMP", ""))
        if not root.is_absolute() or backends.is_c_drive_path(root):
            root = Path(r"E:\AgentRocko_tmp\temp")
    else:
        root = Path(gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    backends.assert_off_c_drive(root, "Wave 4 test directory")
    return root


def _write_stereo_wav(path: Path, left: list[float], right: list[float], sr: int = SR) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    interleaved = array("h")
    for a, b in zip(left, right):
        interleaved.append(max(-32767, min(32767, int(round(a * 32767.0)))))
        interleaved.append(max(-32767, min(32767, int(round(b * 32767.0)))))
    with wave.open(str(path), "wb") as wf:
        wf.setparams((2, 2, sr, 0, "NONE", ""))
        wf.writeframes(interleaved.tobytes())


def _tone_mix(
    freqs_amps: list[tuple[float, float]],
    duration_s: float = 1.0,
    sr: int = SR,
    *,
    stereo_spread: float = 0.0,
    seed: int = 7,
) -> tuple[list[float], list[float]]:
    n = int(round(duration_s * sr))
    rng = random.Random(seed)
    left = [0.0] * n
    right = [0.0] * n
    for idx, (hz, amp) in enumerate(freqs_amps):
        phase_l = rng.uniform(0.0, math.tau)
        phase_r = phase_l + stereo_spread * (1.2 if idx % 2 == 0 else -1.2)
        step = math.tau * hz / sr
        for i in range(n):
            left[i] += amp * math.sin(step * i + phase_l)
            right[i] += amp * math.sin(step * i + phase_r)
    peak = max(1e-9, max(max(abs(v) for v in left), max(abs(v) for v in right)))
    if peak > 0.72:
        scale = 0.72 / peak
        left = [v * scale for v in left]
        right = [v * scale for v in right]
    return left, right


class _BaseProjectCase(unittest.TestCase):
    def setUp(self):
        self.app = Path(self.enterContext(TemporaryDirectory(dir=_off_c_temp_root())))
        (self.app / "data").mkdir(parents=True, exist_ok=True)
        self.con = self.enterContext(closing(db.connect(str(self.app / "data/project.db"))))
        self.pid = "proj-w4"
        self.con.execute("INSERT INTO daw_projects VALUES (?,?,?,?,0,0)", (self.pid, "Wave 4 Test", 120, 1))
        self.project = {"id": self.pid, "name": "Wave 4 Test", "bpm": 120, "revision": 1}

    def put_record(self, section: str, record: dict) -> None:
        self.con.execute(
            "INSERT OR REPLACE INTO daw_records (project_id, section, id, record_json) VALUES (?,?,?,?)",
            (self.pid, section, record["id"], json.dumps(record, separators=(",", ":"))),
        )

    def musical_records(self) -> list[tuple[str, str, str]]:
        rows = self.con.execute(
            "SELECT section, id, record_json FROM daw_records "
            "WHERE project_id=? AND NOT (section='meta' AND id='producer') "
            "ORDER BY section, id",
            (self.pid,),
        ).fetchall()
        return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]


class ReferenceMatchedMasteringTests(_BaseProjectCase):
    def _make_references(self) -> tuple[str, str]:
        warm_rel = "data/ref_warm.wav"
        bright_rel = "data/ref_bright.wav"
        # Warm/dark reference: heavy sub_bass (65 Hz) + low_mid (220 Hz), minimal highs.
        wl, wr = _tone_mix([(65.0, 0.45), (110.0, 0.30), (220.0, 0.35), (800.0, 0.08)], duration_s=0.45, stereo_spread=0.1)
        _write_stereo_wav(self.app / warm_rel, wl, wr)
        # Bright reference: strong presence (3800 Hz) + air (9500 Hz) + wider stereo.
        bl, br = _tone_mix(
            [(100.0, 0.06), (900.0, 0.14), (3800.0, 0.42), (9500.0, 0.42)],
            duration_s=0.45,
            stereo_spread=0.95,
            seed=19,
        )
        _write_stereo_wav(self.app / bright_rel, bl, br)
        return warm_rel, bright_rel

    def test_analyze_reference_profile_numpy_and_stdlib_parity(self):
        warm_rel, bright_rel = self._make_references()
        prof_np = master.analyze_reference_profile(self.app, bright_rel)
        with patch.object(master, "_np", None):
            prof_py = master.analyze_reference_profile(self.app, bright_rel)

        self.assertEqual(set(prof_np["bands"]), {"sub_bass", "low_mid", "mid", "presence", "air"})
        for band in prof_np["bands"]:
            self.assertAlmostEqual(prof_np["bands"][band], prof_py["bands"][band], delta=0.05)
        self.assertAlmostEqual(prof_np["stereo_width"], prof_py["stereo_width"], delta=0.002)
        self.assertAlmostEqual(prof_np["integrated_lufs"], prof_py["integrated_lufs"], delta=0.01)

        warm_prof = master.analyze_reference_profile(self.app, warm_rel)
        self.assertGreater(prof_np["bands"]["air"], warm_prof["bands"]["air"] + 15.0)
        self.assertGreater(prof_np["bands"]["presence"], warm_prof["bands"]["presence"] + 15.0)
        self.assertGreater(warm_prof["bands"]["sub_bass"], prof_np["bands"]["sub_bass"] + 10.0)
        self.assertGreater(prof_np["stereo_width"], warm_prof["stereo_width"])

    def test_match_reference_direction_bounds_persistence_and_idempotency(self):
        warm_rel, bright_rel = self._make_references()

        # 1. Bright reference boosts presence/air and stays strictly bounded <= 4.0 dB.
        bright_args = dict(
            action="match_reference",
            project_id=self.pid,
            request_id="match-bright-1",
            expected_revision=1,
            reference_wav_path=bright_rel,
            profile="streaming_balanced",
            ceiling_dbtp=-1.5,
            max_band_db=4.0,
        )
        bright_res = master.master_action(self.app, self.con, self.project, bright_args)
        self.assertEqual(bright_res["revision"], 2)
        self.assertEqual(bright_res["action"], "match_reference")
        self.assertEqual(bright_res["ceiling_dbtp"], -1.5)
        self.assertIn("target_lufs", bright_res)
        self.assertIn("reference_profile", bright_res)
        self.assertGreater(bright_res["eq_deltas_db"]["presence"], 0.0)
        self.assertGreater(bright_res["eq_deltas_db"]["air"], 0.0)
        self.assertLess(bright_res["eq_deltas_db"]["sub_bass"], 0.0)
        for delta in bright_res["eq_deltas_db"].values():
            self.assertLessEqual(abs(delta), 4.0)

        # Verify normalized rack order, mono_below_hz=130, limiter ceiling, and persistence.
        chain = bright_res["chain"]
        self.assertEqual(chain, fx.normalize(chain))
        self.assertEqual([s["type"] for s in chain], ["eq_pro", "comp_pro", "ms_imager", "limiter_tp"])
        self.assertEqual(chain[2]["params"]["mono_below_hz"], 130)
        self.assertEqual(chain[-1]["params"]["ceiling_dbtp"], -1.5)
        for band in chain[0]["params"]["bands"]:
            self.assertLessEqual(abs(band["gain"]), 4.0)

        # Replay with identical request_id returns exact cached response without bumping revision.
        replay = master.master_action(self.app, self.con, self.project, bright_args)
        self.assertEqual(replay, bright_res)
        state = master.master_action(self.app, self.con, self.project, {"action": "get_chain", "project_id": self.pid})
        self.assertEqual(state["revision"], 2)
        self.assertEqual(state["chain"], chain)

        # Conflicting request_id payload raises daw.request_conflict.
        with self.assertRaises(master.MasterError) as conflict_err:
            master.master_action(
                self.app,
                self.con,
                self.project,
                {**bright_args, "max_band_db": 2.5},
            )
        self.assertEqual(conflict_err.exception.code, "daw.request_conflict")

        # Stale expected_revision raises daw.revision_conflict.
        with self.assertRaises(master.MasterError) as rev_err:
            master.master_action(
                self.app,
                self.con,
                self.project,
                {**bright_args, "request_id": "stale-req", "expected_revision": 1},
            )
        self.assertEqual(rev_err.exception.code, "daw.revision_conflict")
        self.assertEqual(rev_err.exception.extra["current_revision"], 2)

        # 2. Warm/dark reference via audio_ref_id attenuates highs and boosts sub/low-mid, bounded <= 3.0 dB.
        self.put_record("audio_refs", {"id": "aref-warm", "name": "Warm Ref", "relative_path": warm_rel})
        warm_res = master.master_action(
            self.app,
            self.con,
            self.project,
            dict(
                action="match_reference",
                project_id=self.pid,
                request_id="match-warm-2",
                expected_revision=2,
                reference_audio_ref_id="aref-warm",
                mix_wav_path=bright_rel,
                max_band_db=3.0,
            ),
        )
        self.assertEqual(warm_res["revision"], 3)
        self.assertLess(warm_res["eq_deltas_db"]["air"], 0.0)
        self.assertLess(warm_res["eq_deltas_db"]["presence"], 0.0)
        self.assertGreater(warm_res["eq_deltas_db"]["sub_bass"], 0.0)
        for delta in warm_res["eq_deltas_db"].values():
            self.assertLessEqual(abs(delta), 3.0)
        self.assertLess(warm_res["chain"][2]["params"]["width"], bright_res["chain"][2]["params"]["width"])

    def test_match_reference_refuses_c_drive(self):
        with self.assertRaises(master.MasterError) as exc:
            master.analyze_reference_profile(self.app, "C:/Windows/win.wav")
        self.assertEqual(exc.exception.code, "audio_meter.c_drive_forbidden")


class AutoProduceTests(_BaseProjectCase):
    def test_end_to_end_two_distinct_genres_and_idempotency(self):
        # Genre 1: jazz (MIDI-composer), fast 4-bar end-to-end compose + render + critique loop.
        jazz_args = dict(
            project_id=self.pid,
            request_id="ap-jazz-1",
            expected_revision=1,
            genre="jazz",
            prompt="warm smoky jazz quartet",
            bpm=280,
            bars=4,
            seed=11,
            max_iterations=1,
            critic_mode="deterministic",
            sample_rate=44100,
            bit_depth=16,
        )
        jazz_res = revise.auto_produce(self.app, self.con, self.project, jazz_args)
        self.assertEqual(jazz_res["project_id"], self.pid)
        self.assertEqual(jazz_res["revision"], 2)
        self.assertEqual(jazz_res["genre"], "jazz")
        self.assertEqual(jazz_res["ears_mode"], "deterministic")
        self.assertIsInstance(jazz_res["draft1_score"], float)
        self.assertIsInstance(jazz_res["final_score"], float)
        self.assertIn(jazz_res["final_verdict"], ("release_ready", "needs_polish", "needs_revision", "reject"))
        self.assertLess(len(json.dumps(jazz_res).encode("utf-8")), 24_000)

        jazz_wav = self.app / jazz_res["final_render_path"]
        self.assertTrue(jazz_wav.is_file(), f"Missing final WAV: {jazz_wav}")
        self.assertGreater(jazz_wav.stat().st_size, 44)

        # Verify request_id idempotency replay returns identical response without double-running.
        with patch.object(revise.arrangement_render, "render_arrangement", side_effect=AssertionError("Must not re-render")):
            replay = revise.auto_produce(self.app, self.con, self.project, jazz_args)
        self.assertEqual(replay, jazz_res)

        # Conflicting request_id raises daw.request_conflict.
        with self.assertRaises(revise.ReviseError) as conflict_err:
            revise.auto_produce(self.app, self.con, self.project, {**jazz_args, "seed": 99})
        self.assertEqual(conflict_err.exception.code, "daw.request_conflict")

        # Genre 2: rock on a fresh project (single-pass max_iterations=0 compose + render + evaluate).
        pid2 = "proj-w4-rock"
        self.con.execute("INSERT INTO daw_projects VALUES (?,?,?,?,0,0)", (pid2, "Rock Test", 280, 1))
        rock_res = revise.auto_produce(
            self.app,
            self.con,
            {"id": pid2, "bpm": 280, "revision": 1},
            dict(
                project_id=pid2,
                request_id="ap-rock-1",
                expected_revision=1,
                genre="rock",
                prompt="driving indie rock anthem",
                bpm=280,
                bars=4,
                seed=23,
                max_iterations=0,
                critic_mode="deterministic",
                sample_rate=44100,
                bit_depth=16,
            ),
        )
        self.assertEqual(rock_res["genre"], "rock")
        self.assertEqual(rock_res["revision"], 2)
        self.assertEqual(rock_res["iterations_run"], 0)
        self.assertTrue((self.app / rock_res["final_render_path"]).is_file())
        self.assertGreater(len(main._load(self.con, pid2)["notes"]), 10)

    def test_planted_out_of_key_fault_autonomous_repair(self):
        # Plant a melodic MIDI track in C major whose notes are ALL out-of-key (F#, C#, D#, G#, A#).
        self.con.execute("UPDATE daw_projects SET bpm=240 WHERE id=?", (self.pid,))
        self.project["bpm"] = 240
        self.put_record(
            "tracks",
            {
                "id": "t-lead",
                "name": "Lead Synth",
                "kind": "midi",
                "role": "lead",
                "voice": "lead",
                "gain": 0.9,
                "pan": 0.0,
                "fx_chain": [],
            },
        )
        self.put_record(
            "tracks",
            {
                "id": master.MASTER_ID,
                "name": "Master",
                "kind": "master",
                "gain": 1.0,
                "pan": 0.0,
                "fx_chain": master.profile_chain("streaming_balanced", -1.0),
            },
        )
        self.put_record(
            "clips",
            {
                "id": "c-lead",
                "track_id": "t-lead",
                "kind": "midi",
                "name": "Clashing Lead",
                "start_tick": 0,
                "length_ticks": 2880,
            },
        )
        bad_pitches = (61, 63, 66, 68, 70, 66)  # C#, D#, F#, G#, A# — all outside C major
        for idx, pitch in enumerate(bad_pitches):
            self.put_record(
                "notes",
                {
                    "id": f"n-bad-{idx}",
                    "clip_id": "c-lead",
                    "pitch": pitch,
                    "start_tick": idx * 480,
                    "length_ticks": 440,
                    "velocity": 100,
                },
            )

        res = revise.auto_produce(
            self.app,
            self.con,
            self.project,
            dict(
                project_id=self.pid,
                request_id="repair-key-1",
                expected_revision=1,
                skip_compose=True,
                genre="pop",
                root="C",
                scale="major",
                max_iterations=2,
                target_score=85.0,
                critic_mode="deterministic",
                sample_rate=44100,
                bit_depth=16,
            ),
        )
        self.assertTrue(res["improved"], res)
        self.assertGreater(res["final_score"], res["draft1_score"], res)
        self.assertGreaterEqual(res["iterations_run"], 1)
        self.assertTrue(res["iterations"][0]["kept"], res)
        self.assertTrue(any("scale_snap" in fx_str for fx_str in res["iterations"][0]["fixes_applied"]), res)
        self.assertNotIn("out_of_key_clash", res["iterations"][0]["fault_codes"])

        # Verify persisted MIDI notes are now 100% in C major.
        c_major_pcs = set(theory.SCALES["major"])
        repaired_notes = main._load(self.con, self.pid)["notes"]
        self.assertEqual(len(repaired_notes), len(bad_pitches))
        self.assertTrue(all((n["pitch"] % 12) in c_major_pcs for n in repaired_notes))

        # Re-evaluate final WAV directly to double-check fault resolution.
        final_eval = critic.evaluate_audio(
            self.app,
            res["final_render_path"],
            genre="pop",
            root="C",
            scale="major",
            mode="deterministic",
        )
        self.assertNotIn("out_of_key_clash", [f["code"] for f in final_eval["faults"]])

    def test_planted_muddy_lowmid_eq_boost_autonomous_repair(self):
        # Balanced multi-band audio clip, corrupted by a planted +16 dB @ 280 Hz EQ mud boost!
        self.con.execute("UPDATE daw_projects SET bpm=240 WHERE id=?", (self.pid,))
        self.project["bpm"] = 240
        rel = "data/balanced_stem.wav"
        l_ch, r_ch = _tone_mix(
            [(75.0, 0.24), (280.0, 0.16), (900.0, 0.22), (2200.0, 0.16), (4800.0, 0.08)],
            duration_s=1.0,
            stereo_spread=0.25,
            seed=31,
        )
        _write_stereo_wav(self.app / rel, l_ch, r_ch)
        self.put_record("audio_refs", {"id": "aref-stem", "name": "Stem", "relative_path": rel})
        self.put_record(
            "tracks",
            {
                "id": "t-pad",
                "name": "Muddy Pad",
                "kind": "audio",
                "role": "pad",
                "gain": 0.9,
                "pan": 0.0,
                "fx_chain": fx.normalize([
                    {"type": "eq_pro", "params": {"bands": [{"type": "peak", "freq": 280.0, "gain": 16.0, "q": 0.9, "mode": "stereo"}]}},
                ]),
            },
        )
        self.put_record(
            "clips",
            {
                "id": "c-pad",
                "track_id": "t-pad",
                "kind": "audio",
                "audio_ref_id": "aref-stem",
                "relative_path": rel,
                "start_tick": 0,
                "length_ticks": 1920,
            },
        )

        res = revise.auto_produce(
            self.app,
            self.con,
            self.project,
            dict(
                project_id=self.pid,
                request_id="repair-mud-1",
                expected_revision=1,
                skip_compose=True,
                genre="ambient",
                max_iterations=2,
                target_score=85.0,
                critic_mode="deterministic",
                sample_rate=44100,
                bit_depth=16,
            ),
        )
        self.assertTrue(res["improved"], res)
        self.assertGreater(res["final_score"], res["draft1_score"], res)
        self.assertTrue(res["iterations"][0]["kept"], res)
        self.assertTrue(any("eq_pro low-mid carve" in s for s in res["iterations"][0]["fixes_applied"]), res)
        self.assertNotIn("muddy_lowmid_buildup", res["iterations"][0]["fault_codes"])

        # Verify t-master now exists and the planted +16 dB mud boost on t-pad was turned into a cut.
        loaded = main._load(self.con, self.pid)
        t_pad = next(t for t in loaded["tracks"] if t["id"] == "t-pad")
        pad_bands = t_pad["fx_chain"][0]["params"]["bands"]
        lowmid_bands = [b for b in pad_bands if b["type"] == "peak" and 140 <= b["freq"] <= 480]
        self.assertTrue(lowmid_bands and all(b["gain"] < 0.0 for b in lowmid_bands))
        self.assertIsNotNone(master.find(loaded["tracks"]))

    def test_atomic_rollback_restores_exact_draft1_state(self):
        # Plant out-of-key notes so iteration 1 genuinely mutates notes/tracks, then force keep_b=False.
        self.con.execute("UPDATE daw_projects SET bpm=240 WHERE id=?", (self.pid,))
        self.project["bpm"] = 240
        self.put_record(
            "tracks",
            {
                "id": "t-synth",
                "name": "Synth",
                "kind": "midi",
                "role": "lead",
                "gain": 0.85,
                "pan": 0.0,
                "fx_chain": [],
            },
        )
        self.put_record(
            "clips",
            {
                "id": "c-synth",
                "track_id": "t-synth",
                "kind": "midi",
                "start_tick": 0,
                "length_ticks": 1920,
            },
        )
        for idx, pitch in enumerate((61, 63, 66, 68)):
            self.put_record(
                "notes",
                {"id": f"n-rb-{idx}", "clip_id": "c-synth", "pitch": pitch, "start_tick": idx * 480, "length_ticks": 420, "velocity": 96},
            )

        before_records = self.musical_records()
        before_bpm = int(self.con.execute("SELECT bpm FROM daw_projects WHERE id=?", (self.pid,)).fetchone()[0])

        rejected_ab = {
            "winner": "A",
            "keep_b": False,
            "score_a": 72.0,
            "score_b": 66.0,
            "delta_score": -6.0,
            "resolved_faults": [],
            "new_faults": ["harsh_resonant_spike"],
            "summary": "Forced rejection for rollback test",
        }
        with patch.object(critic, "compare_ab", return_value=rejected_ab):
            res = revise.auto_produce(
                self.app,
                self.con,
                self.project,
                dict(
                    project_id=self.pid,
                    request_id="rollback-proof-1",
                    expected_revision=1,
                    skip_compose=True,
                    genre="pop",
                    root="C",
                    scale="major",
                    max_iterations=3,
                    critic_mode="deterministic",
                    sample_rate=44100,
                    bit_depth=16,
                ),
            )

        self.assertEqual(res["iterations_run"], 1)
        self.assertFalse(res["iterations"][0]["kept"])
        self.assertFalse(res["improved"])
        self.assertEqual(res["final_score"], res["draft1_score"])
        self.assertTrue((self.app / res["final_render_path"]).is_file())

        # Musical records and BPM in SQLite must match Draft 1 identically!
        after_records = self.musical_records()
        after_bpm = int(self.con.execute("SELECT bpm FROM daw_projects WHERE id=?", (self.pid,)).fetchone()[0])
        self.assertEqual(after_records, before_records)
        self.assertEqual(after_bpm, before_bpm)

    def test_plan_targeted_fixes_covers_all_eight_fault_classes(self):
        rel = "data/clip_src.wav"
        l_ch, r_ch = _tone_mix([(110.0, 0.3), (440.0, 0.2)], duration_s=0.5)
        _write_stereo_wav(self.app / rel, l_ch, r_ch)
        self.put_record("audio_refs", {"id": "aref-1", "name": "Src", "relative_path": rel})
        self.put_record("tracks", {"id": "t-bass", "name": "Bass", "kind": "midi", "role": "bass", "gain": 1.2, "pan": 0.0, "fx_chain": []})
        self.put_record("tracks", {"id": "t-lead", "name": "Lead", "kind": "audio", "role": "lead", "gain": 1.1, "pan": 0.0, "fx_chain": []})
        self.put_record("clips", {"id": "c-b1", "track_id": "t-bass", "kind": "midi", "start_tick": 0, "length_ticks": 1920})
        self.put_record("clips", {"id": "c-l1", "track_id": "t-lead", "kind": "audio", "audio_ref_id": "aref-1", "relative_path": rel, "start_tick": 3840, "length_ticks": 1920, "fade_in_ticks": 0, "fade_out_ticks": 0})
        self.put_record("notes", {"id": "n-1", "clip_id": "c-b1", "pitch": 49, "start_tick": 0, "length_ticks": 480, "velocity": 95})

        all_faults = [{"code": code, "severity": "high", "window_s": [0, 4], "detail": "", "suggested_fix": ""} for code in critic.FAULT_CLASSES]
        eval_fake = {"score": 20.0, "verdict": "reject", "faults": all_faults, "metrics": {"resonance_hz": 3600.0}}

        fixes = revise.plan_targeted_fixes(
            self.con,
            self.pid,
            eval_fake,
            "pop",
            "C",
            "major",
            1,
            app_dir=self.app,
            reference_wav_path=rel,
        )
        self.assertGreaterEqual(len(fixes), 9)
        self.assertTrue(any("master.match_reference" in f for f in fixes))
        main._validate_integrity(self.con, self.pid)

        loaded = main._load(self.con, self.pid)
        m_track = master.find(loaded["tracks"])
        self.assertIsNotNone(m_track)
        self.assertEqual(m_track["fx_chain"][-1]["type"], "limiter_tp")
        self.assertEqual(m_track["fx_chain"][-1]["params"]["ceiling_dbtp"], -1.0)
        types = {s["type"] for s in m_track["fx_chain"]}
        self.assertTrue({"eq_pro", "deesser", "ms_imager", "limiter_tp"} <= types)
        audio_clip = next(c for c in loaded["clips"] if c["id"] == "c-l1")
        self.assertGreaterEqual(audio_clip["fade_in_ticks"], 24)
        self.assertGreaterEqual(audio_clip["fade_out_ticks"], 24)
        # Silence gap between 1920 and 3840 was bridged.
        bass_clip = next(c for c in loaded["clips"] if c["id"] == "c-b1")
        self.assertGreaterEqual(bass_clip["start_tick"] + bass_clip["length_ticks"], 3840)
        # Automation lanes added for monotonous_static_loop.
        self.assertGreaterEqual(len(loaded["automation"]), 2)


if __name__ == "__main__":
    unittest.main()
