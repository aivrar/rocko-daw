"""Tests for Rocko DAW v0.5.0: sample prep, loop clips, automation, 3-hour arrangement planning/apply, streaming render & UI engines."""
from __future__ import annotations

import base64
import hashlib
import json
import math
from pathlib import Path
import shutil
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import automation as auto_mod  # noqa: E402
import sample_prep as sp  # noqa: E402
from test_backend import call, make_context  # noqa: E402


def _read_wav_pcm16_stereo(path: Path) -> tuple[list[int], list[int], int]:
    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        n = wf.getnframes()
        raw = wf.readframes(n)
    vals = struct.unpack(f"<{n * 2}h", raw)
    return list(vals[0::2]), list(vals[1::2]), sr


class V05LoopsAutomationRenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.app = self.tmp / "apps" / "rocko-daw"
        self.app.mkdir(parents=True)
        self.ctx = make_context(self.app)
        created = call(self.ctx, "project_create", name="Dark Minimal 3H", bpm=130)
        self.assertTrue(created["ok"], created)
        self.pid = created["project_id"]
        self.rev = created["revision"]

    def _seed_full_techno_bank(self, bars_scale: float = 1.0, long_names: bool = False) -> dict[str, dict]:
        specs = [
            ("techno_kick_4x4", 1.0 * bars_scale),
            ("sub_rumble", 1.0 * bars_scale),
            ("minimal_hats", 1.0 * bars_scale),
            ("industrial_perc", 1.0 * bars_scale),
            ("phrygian_stab", 2.0 * bars_scale),
            ("acid_ostinato", 1.0 * bars_scale),
            ("dark_drone", 2.0 * bars_scale),
            ("noise_riser", 2.0 * bars_scale),
            ("sub_impact", 1.0 * bars_scale),
        ]
        bank = {}
        for idx, (preset, bars) in enumerate(specs):
            kwargs = {}
            if long_names:
                kwargs["name"] = (f"{preset}_warehouse_berlin_analog_stem_take_{idx}_" + "x" * 60)[:78]
            r = call(
                self.ctx,
                "sample_prep",
                project_id=self.pid,
                synth_preset=preset,
                bpm=130,
                target_bars=bars,
                root="F",
                scale="phrygian",
                seed=100 + idx,
                seamless_loop_ms=0 if preset in ("noise_riser", "sub_impact") else 12,
                normalize_peak_db=-1.5,
                **kwargs,
            )
            self.assertTrue(r["ok"], f"{preset}: {r}")
            self.rev = r["revision"]
            bank[r["role"]] = r
        return bank

    def test_sample_prep_synth_conditioning_resampling_and_atomicity(self):
        # 1. Generate a 2-bar acid ostinato @ 130 BPM
        r1 = call(
            self.ctx,
            "sample_prep",
            project_id=self.pid,
            synth_preset="acid_ostinato",
            bpm=130,
            target_bars=2,
            root="F",
            scale="phrygian",
            seed=7,
            sample_rate=48000,
            seamless_loop_ms=15,
            normalize_peak_db=-1.0,
        )
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(r1["role"], "synth")
        self.assertEqual(r1["sample_rate"], 48000)
        wav_path = self.app / r1["relative_path"]
        self.assertEqual(hashlib.sha256(wav_path.read_bytes()).hexdigest(), r1["sha256"])

        # 2. Condition existing 48 kHz sample down to 44.1 kHz + reverse + HPF + pitch -2st + place on track
        tr = call(
            self.ctx,
            "project_edit",
            project_id=self.pid,
            expected_revision=r1["revision"],
            request_id="tr-1",
            edits=[{
                "op": "put",
                "section": "tracks",
                "id": "t-acid",
                "record": json.dumps({"id": "t-acid", "name": "Acid", "kind": "audio", "gain": 0.8}),
            }],
        )
        self.assertTrue(tr["ok"], tr)

        r2 = call(
            self.ctx,
            "sample_prep",
            project_id=self.pid,
            audio_ref_id=r1["audio_ref_id"],
            name="Acid Rev 1bar",
            bpm=130,
            target_bars=1,
            sample_rate=44100,
            pitch_semitones=-2.0,
            reverse=True,
            highpass_hz=180.0,
            lowpass_hz=4200.0,
            seamless_loop_ms=10,
            fade_in_ms=5,
            fade_out_ms=5,
            normalize_peak_db=-2.0,
            place_on_track_id="t-acid",
        )
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r2["sample_rate"], 44100)
        self.assertIn("resample:44100hz", r2["dsp_applied"])
        self.assertIn("reverse", r2["dsp_applied"])
        self.assertTrue(r2["clip_id"])

        # 3. Missing place_on_track_id fails BEFORE writing any orphan WAV to disk!
        samples_dir = self.app / "data" / "samples"
        before_files = sorted(p.name for p in samples_dir.glob("*.wav"))
        orphan_try = call(
            self.ctx,
            "sample_prep",
            project_id=self.pid,
            synth_preset="techno_kick_4x4",
            place_on_track_id="track-does-not-exist",
        )
        self.assertFalse(orphan_try["ok"])
        self.assertEqual(orphan_try["error"]["code"], "sample.dangling_track")
        after_files = sorted(p.name for p in samples_dir.glob("*.wav"))
        self.assertEqual(before_files, after_files)

        # 4. Security checks: path traversal, read-only refusal, dangling audio_ref_id
        bad_path = call(self.ctx, "sample_prep", project_id=self.pid, relative_path="../secret.wav")
        self.assertFalse(bad_path["ok"])
        self.assertEqual(bad_path["error"]["code"], "sample.unsafe_path")

        ro_ctx = {**self.ctx, "read_only": True}
        ro_res = call(ro_ctx, "sample_prep", project_id=self.pid, synth_preset="techno_kick_4x4")
        self.assertFalse(ro_res["ok"])
        self.assertEqual(ro_res["error"]["code"], "daw.read_only")

    def test_seamless_loop_wrap_periodic_sines_have_no_click(self):
        # Regression for P1 #6: periodic 110 Hz and 440 Hz sines must wrap smoothly on BOTH channels
        samples_dir = self.app / "data" / "samples"
        samples_dir.mkdir(parents=True, exist_ok=True)
        for freq in (110.0, 440.0):
            sr = 44100
            n = sr  # 1.0s exact integer cycles
            left = [0.75 * math.sin(2.0 * math.pi * freq * i / sr) for i in range(n)]
            right = [0.75 * math.cos(2.0 * math.pi * freq * i / sr) for i in range(n)]
            raw_wav = samples_dir / f"sine_{int(freq)}.wav"
            sp.write_wav_stereo_pcm16(raw_wav, left, right, sr)
            res = call(
                self.ctx,
                "sample_prep",
                project_id=self.pid,
                relative_path=f"data/samples/sine_{int(freq)}.wav",
                lowpass_hz=1000.0,
                seamless_loop_ms=12.0,
            )
            self.assertTrue(res["ok"], res)
            pl, pr, _ = sp.read_wav_stereo_float(self.app / res["relative_path"])
            seam_l = abs(pl[-1] - pl[0])
            seam_r = abs(pr[-1] - pr[0])
            self.assertLess(seam_l, 0.08, f"{freq}Hz L seam click: {seam_l}")
            self.assertLess(seam_r, 0.08, f"{freq}Hz R seam click: {seam_r}")

    def test_automation_readback_budget_bounded_lane_ids_and_uniqueness(self):
        # Verify log-Hz, exp, and step curve evaluation directly
        pts = [
            {"tick": 0, "value": 200.0, "curve": "exp"},
            {"tick": 1920, "value": 8000.0, "curve": "linear"},
            {"tick": 3840, "value": 400.0, "curve": "step"},
        ]
        self.assertAlmostEqual(auto_mod.evaluate_lane(pts, 960, "lowpass_hz"), math.sqrt(200.0 * 8000.0), delta=2.0)
        self.assertAlmostEqual(auto_mod.evaluate_lane(pts, 2880, "lowpass_hz"), math.sqrt(8000.0 * 400.0), delta=2.0)

        # Create a track with a maximum-length 120-char track_id (regression for P2 #28)
        long_tid = "t-" + "a" * 118
        tr = call(
            self.ctx,
            "project_edit",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="t-long",
            edits=[{
                "op": "put",
                "section": "tracks",
                "id": long_tid,
                "record": json.dumps({"id": long_tid, "name": "Long Track", "kind": "audio"}),
            }],
        )
        self.assertTrue(tr["ok"], tr)
        self.rev = tr["revision"]

        # P0 #2: >500 breakpoints MUST be rejected before commit so projects never become unloadable
        too_many = [{"tick": i * 120, "value": 400.0 + (i % 50) * 20.0} for i in range(600)]
        bad = call(
            self.ctx,
            "automation_set",
            project_id=self.pid,
            track_id=long_tid,
            param="lowpass_hz",
            expected_revision=self.rev,
            points=too_many,
        )
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"]["code"], "daw.bad_field")

        # Valid 500-point lane MUST commit AND read back cleanly inside 36 KB bridge budget!
        valid_500 = [{"tick": i * 1920, "value": 250.0 + (i % 100) * 40.0, "curve": "linear"} for i in range(500)]
        ok500 = call(
            self.ctx,
            "automation_set",
            project_id=self.pid,
            track_id=long_tid,
            param="lowpass_hz",
            expected_revision=self.rev,
            points=valid_500,
        )
        self.assertTrue(ok500["ok"], ok500)
        self.assertLessEqual(len(ok500["lane_id"]), 80)
        self.rev = ok500["revision"]

        rd = call(self.ctx, "project_read", project_id=self.pid, section="automation")
        self.assertTrue(rd["ok"], rd)
        self.assertEqual(rd["total"], 1)
        self.assertLess(len(json.dumps(rd)), 36000)

        # P2 #25: Writing another lane_id for the same (track_id, param) replaces the duplicate cleanly
        ok_dup = call(
            self.ctx,
            "automation_set",
            project_id=self.pid,
            track_id=long_tid,
            param="lowpass_hz",
            lane_id="custom-lp-lane",
            expected_revision=self.rev,
            points=[{"tick": 0, "value": 1200.0}],
        )
        self.assertTrue(ok_dup["ok"], ok_dup)
        rd2 = call(self.ctx, "project_read", project_id=self.pid, section="automation")
        self.assertEqual(rd2["total"], 1)
        self.assertEqual(json.loads(rd2["records"][0])["id"], "custom-lp-lane")

        # P0 #2 legacy recovery: even a 700-point legacy lane with 120-char Unicode IDs recovers < 36 KB!
        from contextlib import closing
        import sqlite3 as _sq
        uni_tid = "t-" + "é" * 118
        uni_lid = "l-" + "é" * 118
        with closing(_sq.connect(self.ctx["db_path"])) as _con:
            _con.execute(
                "INSERT OR REPLACE INTO daw_records VALUES (?,?,?,?)",
                (self.pid, "tracks", uni_tid, json.dumps({"id": uni_tid, "name": "U", "kind": "audio"})),
            )
            big_pts = [{"tick": i * 120, "value": 400.0 + (i % 50) * 10.0, "curve": "linear"} for i in range(700)]
            _con.execute(
                "INSERT OR REPLACE INTO daw_records VALUES (?,?,?,?)",
                (self.pid, "automation", uni_lid, json.dumps({"id": uni_lid, "track_id": uni_tid, "param": "lowpass_hz", "enabled": True, "points": big_pts})),
            )
            _con.commit()
        rd_uni = call(self.ctx, "project_read", project_id=self.pid, section="automation")
        self.assertTrue(rd_uni["ok"], rd_uni)
        self.assertLess(len(json.dumps(rd_uni)), 36000)

    def test_arrangement_plan_byte_budget_all_limits_and_page_independent_variants(self):
        # Verify BOTH production names (long_names=False) AND long names pass EVERY page under 36 KB!
        for use_long in (False, True):
            sub_proj = call(self.ctx, "project_create", name=f"P180-{use_long}", bpm=130)
            self.assertTrue(sub_proj["ok"])
            sub_pid = sub_proj["project_id"]
            orig_pid, orig_rev = self.pid, self.rev
            self.pid, self.rev = sub_pid, sub_proj["revision"]
            try:
                self._seed_full_techno_bank(bars_scale=1.0, long_names=use_long)
                k2 = call(
                    self.ctx,
                    "sample_prep",
                    project_id=self.pid,
                    synth_preset="techno_kick_4x4",
                    name=("Kick_Alt_Variant_Warehouse_Heavy_" + "k" * 40) if use_long else "Kick Alt",
                    bpm=130,
                    target_bars=1.0,
                    seed=999,
                )
                self.assertTrue(k2["ok"], k2)
                self.rev = k2["revision"]

                clip_signatures = {}
                for sec_limit in (12, 14, 40):
                    offset = 0
                    clips_seen = []
                    while True:
                        plan = call(
                            self.ctx,
                            "arrangement_plan",
                            project_id=self.pid,
                            genre="dark_minimal_techno",
                            duration_minutes=180.0,
                            bpm=130,
                            root="F",
                            scale="phrygian",
                            seed=42,
                            section_offset=offset,
                            section_limit=sec_limit,
                        )
                        self.assertTrue(plan["ok"], f"long={use_long} limit={sec_limit} offset={offset}: {plan}")
                        self.assertLess(len(json.dumps(plan)), 36000)
                        clips_seen.extend((c["id"], c["audio_ref_id"]) for c in plan["clips"])
                        if plan.get("next_section_offset") is None:
                            break
                        self.assertGreater(plan["next_section_offset"], offset)
                        offset = plan["next_section_offset"]
                    self.assertGreater(len(clips_seen), 400)
                    clip_signatures[sec_limit] = clips_seen

                # Page boundaries MUST NOT change variant selection!
                self.assertEqual(clip_signatures[12], clip_signatures[14])
                self.assertEqual(clip_signatures[12], clip_signatures[40])
            finally:
                self.pid, self.rev = orig_pid, orig_rev
        self._seed_full_techno_bank(bars_scale=1.0, long_names=True)

        # P2 #23: 240-min (4-hour) plan MUST NOT exceed 14,400 s renderer ceiling!
        p4h = call(
            self.ctx,
            "arrangement_plan",
            project_id=self.pid,
            genre="dark_minimal_techno",
            duration_minutes=240.0,
            bpm=130,
            section_limit=4,
        )
        self.assertTrue(p4h["ok"], p4h)
        self.assertLessEqual(p4h["duration_s"], 14400.0)

        # P2 #24: Distinct genre profiles produce distinct arrangements
        p_amb = call(self.ctx, "arrangement_plan", project_id=self.pid, genre="ambient_electronic", duration_minutes=4.0, bpm=130)
        p_ind = call(self.ctx, "arrangement_plan", project_id=self.pid, genre="industrial_techno", duration_minutes=4.0, bpm=130)
        self.assertTrue(p_amb["ok"] and p_ind["ok"])
        self.assertNotIn("kick", p_amb["sections"][0]["active_roles"])
        self.assertIn("kick", p_ind["sections"][0]["active_roles"])

        # Seamless transition regression: continuing kick across intro -> groove MUST have zero boundary dip (fo=0, fi=0)!
        k_clips = [c for c in p_ind["clips"] if c["track_id"] == "t-arr-kick"]
        self.assertGreaterEqual(len(k_clips), 2)
        self.assertEqual(k_clips[0]["fade_out_ticks"], 0)
        self.assertEqual(k_clips[1]["fade_in_ticks"], 0)
        # Newly entering perc layer in groove MUST fade in smoothly (>= 1 bar)!
        perc_clips = [c for c in p_ind["clips"] if c["track_id"] == "t-arr-perc"]
        self.assertTrue(perc_clips)
        self.assertGreaterEqual(perc_clips[0]["fade_in_ticks"], 1920)

    def test_atomic_arrangement_apply_replaces_stale_3h_clips_and_replays_idempotently(self):
        # P1 #16: Atomic apply of 180-min set, idempotent replay, then atomic replacement with 2-min set
        self._seed_full_techno_bank(bars_scale=1.0)

        r3h = call(
            self.ctx,
            "arrangement_apply",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="apply-3h-once",
            genre="dark_minimal_techno",
            duration_minutes=180.0,
            bpm=130,
            root="F",
            scale="phrygian",
            seed=42,
        )
        self.assertTrue(r3h["ok"], r3h)
        self.assertGreater(r3h["clips_applied"], 400)
        # Idempotent replay returns exact same result
        r3h_replay = call(
            self.ctx,
            "arrangement_apply",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="apply-3h-once",
            genre="dark_minimal_techno",
            duration_minutes=180.0,
            bpm=130,
            root="F",
            scale="phrygian",
            seed=42,
        )
        self.assertEqual(r3h, r3h_replay)
        self.rev = r3h["revision"]

        # Add user-created pan AND highpass_hz (which overlaps a planner-generated param!) on t-arr-kick -> BOTH MUST survive!
        user_pan = call(
            self.ctx,
            "automation_set",
            project_id=self.pid,
            track_id="t-arr-kick",
            param="pan",
            expected_revision=self.rev,
            points=[{"tick": 0, "value": -0.25}, {"tick": 1920, "value": 0.25}],
        )
        self.assertTrue(user_pan["ok"], user_pan)
        self.rev = user_pan["revision"]
        user_hp = call(
            self.ctx,
            "automation_set",
            project_id=self.pid,
            track_id="t-arr-kick",
            param="highpass_hz",
            expected_revision=self.rev,
            points=[{"tick": 0, "value": 1111.0}],
        )
        self.assertTrue(user_hp["ok"], user_hp)
        self.rev = user_hp["revision"]

        # Empty sample_bank MUST be rejected BEFORE wiping existing generated clips!
        empty_try = call(
            self.ctx,
            "arrangement_apply",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="apply-empty-fail",
            sample_bank=[],
        )
        self.assertFalse(empty_try["ok"])
        self.assertEqual(empty_try["error"]["code"], "arrangement.empty_bank")

        # Now replace the 3-hour set with a 2-minute set: ALL stale 3-hour clips MUST be pruned, user pan preserved!
        r2m = call(
            self.ctx,
            "arrangement_apply",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="apply-2m-replace",
            genre="dub_techno",
            duration_minutes=2.0,
            bpm=126,
            replace_generated=True,
        )
        self.assertTrue(r2m["ok"], r2m)
        self.assertEqual(r2m["removed_stale_clips"], r3h["clips_applied"])
        self.assertLess(r2m["clips_applied"], 80)

        clips_after = call(self.ctx, "project_read", project_id=self.pid, section="clips", limit=500)
        self.assertEqual(clips_after["total"], r2m["clips_applied"])
        autos_after = [json.loads(x) for x in call(self.ctx, "project_read", project_id=self.pid, section="automation", limit=500)["records"]]
        self.assertTrue(any(a["track_id"] == "t-arr-kick" and a["param"] == "pan" for a in autos_after))
        kick_hp = [a for a in autos_after if a["track_id"] == "t-arr-kick" and a["param"] == "highpass_hz"]
        self.assertEqual(len(kick_hp), 1)
        self.assertEqual(kick_hp[0]["points"][0]["value"], 1111.0)

    def test_tpt_svf_stability_and_delay_reverb_tail_drain(self):
        # P0 #4 & P1 #7: Single unit impulse with stepped cutoff + Q=18 AND closing delay/reverb sends
        samples_dir = self.app / "data" / "samples"
        samples_dir.mkdir(parents=True, exist_ok=True)
        sr = 48000
        imp = [0.0] * sr
        imp[10] = 0.9
        sp.write_wav_stereo_pcm16(samples_dir / "impulse.wav", imp, imp, sr)
        prep = call(self.ctx, "sample_prep", project_id=self.pid, relative_path="data/samples/impulse.wav", sample_rate=48000)
        self.assertTrue(prep["ok"], prep)
        self.rev = prep["revision"]

        ed = call(
            self.ctx,
            "project_edit",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="imp-setup",
            edits=[
                {"op": "put", "section": "tracks", "id": "t-imp", "record": json.dumps({"id": "t-imp", "name": "Imp", "kind": "audio", "gain": 0.9})},
                {"op": "put", "section": "clips", "id": "c-imp", "record": json.dumps({
                    "id": "c-imp", "track_id": "t-imp", "kind": "audio", "audio_ref_id": prep["audio_ref_id"],
                    "start_tick": 0, "length_ticks": 3840, "loop_enabled": False,
                })},
            ],
        )
        self.assertTrue(ed["ok"], ed)
        self.rev = ed["revision"]

        # 1. Stepped cutoff jump with Q=18.0 -> MUST stay bounded and decay!
        for param, pts in (
            ("lowpass_hz", [
                {"tick": 0, "value": 120.0, "curve": "step"},
                {"tick": 240, "value": 16000.0, "curve": "step"},
                {"tick": 480, "value": 80.0, "curve": "step"},
                {"tick": 720, "value": 14000.0, "curve": "step"},
            ]),
            ("lowpass_q", [{"tick": 0, "value": 18.0, "curve": "step"}]),
        ):
            ar = call(self.ctx, "automation_set", project_id=self.pid, track_id="t-imp", param=param, expected_revision=self.rev, points=pts)
            self.assertTrue(ar["ok"], ar)
            self.rev = ar["revision"]

        r_svf = call(self.ctx, "arrangement_render", project_id=self.pid, sample_rate=48000, start_seconds=0.0, end_seconds=1.0, output_name="svf_stability")
        self.assertTrue(r_svf["ok"], r_svf)
        self.assertEqual(r_svf["pre_limiter_overload_samples"], 0)
        pcm_l, _, _ = _read_wav_pcm16_stereo(self.app / r_svf["relative_path"])
        tail_max = max(abs(x) for x in pcm_l[36000:])
        self.assertLess(tail_max, 500, f"Filter failed to decay cleanly: tail_max={tail_max}")

        # 2. Delay & Reverb tail drain after send closes immediately to 0!
        for param in ("lowpass_hz", "lowpass_q"):
            d = call(self.ctx, "automation_set", project_id=self.pid, track_id="t-imp", param=param, expected_revision=self.rev, delete=True)
            self.rev = d["revision"]

        ar_del = call(
            self.ctx,
            "automation_set",
            project_id=self.pid,
            track_id="t-imp",
            param="delay_wet",
            expected_revision=self.rev,
            points=[{"tick": 0, "value": 0.85, "curve": "step"}, {"tick": 40, "value": 0.0, "curve": "step"}],
        )
        self.rev = ar_del["revision"]
        r_del = call(self.ctx, "arrangement_render", project_id=self.pid, sample_rate=48000, start_seconds=0.0, end_seconds=1.2, output_name="delay_tail")
        self.assertTrue(r_del["ok"], r_del)
        dl_pcm, _, _ = _read_wav_pcm16_stereo(self.app / r_del["relative_path"])
        echo_peak = max(abs(x) for x in dl_pcm[8000:40000])
        self.assertGreater(echo_peak, 1500, f"Dub delay echo dropped after send closed: {echo_peak}")

        # Reverb tail drain
        d_del = call(self.ctx, "automation_set", project_id=self.pid, track_id="t-imp", param="delay_wet", expected_revision=self.rev, delete=True)
        self.rev = d_del["revision"]
        ar_rev = call(
            self.ctx,
            "automation_set",
            project_id=self.pid,
            track_id="t-imp",
            param="reverb_wet",
            expected_revision=self.rev,
            points=[{"tick": 0, "value": 0.9, "curve": "step"}, {"tick": 40, "value": 0.0, "curve": "step"}],
        )
        self.rev = ar_rev["revision"]
        r_rev = call(self.ctx, "arrangement_render", project_id=self.pid, sample_rate=48000, start_seconds=0.0, end_seconds=1.0, output_name="reverb_tail")
        self.assertTrue(r_rev["ok"], r_rev)
        rv_pcm, _, _ = _read_wav_pcm16_stereo(self.app / r_rev["relative_path"])
        rev_peak = max(abs(x) for x in rv_pcm[2000:30000])
        self.assertGreater(rev_peak, 500, f"Reverb tail dropped after send closed: {rev_peak}")

    def test_audition_preroll_continuity_filename_safety_resumable_job_and_flac(self):
        # P0 #5, P1 #8, P1 #20, P2 #23: Audition pre-roll matches continuous render + resumable multi-step parity!
        self._seed_full_techno_bank(bars_scale=1.0)
        ap = call(
            self.ctx,
            "arrangement_apply",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="apply-cont",
            genre="dub_techno",
            duration_minutes=1.0,
            bpm=130,
        )
        self.assertTrue(ap["ok"], ap)
        self.rev = ap["revision"]

        # Pre-clamp ceiling rejection (> 14,400 s)
        too_long = call(self.ctx, "arrangement_render", project_id=self.pid, start_seconds=0.0, end_seconds=15000.0)
        self.assertFalse(too_long["ok"])
        self.assertEqual(too_long["error"]["code"], "render.too_long")

        # Continuous [0..2.5s] vs direct pre-rolled audition [1.0..2.0s]
        r_cont = call(self.ctx, "arrangement_render", project_id=self.pid, start_seconds=0.0, end_seconds=2.5, output_name="cont_0_25")
        r_slice = call(self.ctx, "arrangement_render", project_id=self.pid, start_seconds=1.0, end_seconds=2.0)
        r_full_name = call(self.ctx, "arrangement_render", project_id=self.pid, start_seconds=0.0, end_seconds=1.5)
        self.assertTrue(r_cont["ok"] and r_slice["ok"] and r_full_name["ok"])
        # Non-clobbering default filenames for different windows!
        self.assertNotEqual(r_slice["relative_path"], r_full_name["relative_path"])

        c_l, c_r, sr = _read_wav_pcm16_stereo(self.app / r_cont["relative_path"])
        s_l, s_r, _ = _read_wav_pcm16_stereo(self.app / r_slice["relative_path"])
        off = sr  # 1.0 second
        diffs = [abs(c_l[off + i] - s_l[i]) for i in range(len(s_l))]
        mean_diff = sum(diffs) / float(len(diffs) * 32767.0)
        self.assertLess(mean_diff, 0.005, f"Audition pre-roll diverged from continuous render: mean_diff={mean_diff}")

        # Resumable multi-step render job + simulated interrupted tail produces bit-for-bit identical WAV!
        r_single = call(self.ctx, "arrangement_render", project_id=self.pid, start_seconds=0.0, end_seconds=12.5, output_name="single_125s")
        self.assertTrue(r_single["ok"], r_single)
        step_res = call(
            self.ctx,
            "arrangement_render",
            project_id=self.pid,
            start_seconds=0.0,
            end_seconds=12.5,
            output_name="resumed_125s",
            max_wall_seconds=0.2,
        )
        self.assertTrue(step_res["ok"], step_res)
        jid = step_res.get("job_id")
        if not step_res.get("done") and jid:
            # Simulate BOTH crash points: uncommitted PCM tail AND an orphan next-generation state file written before meta.json!
            jobs_dir = self.app / "data" / "renders" / ".jobs"
            part = jobs_dir / f"{jid}.wav.part"
            if part.is_file():
                with part.open("ab") as fh:
                    fh.write(b"\x11\x22" * 50000)
            (jobs_dir / f"{jid}.state-9999999.bin").write_bytes(b"orphan-uncommitted-state")
        while not step_res.get("done"):
            self.assertTrue(jid)
            step_res = call(
                self.ctx,
                "arrangement_render",
                project_id=self.pid,
                job_id=jid,
                max_wall_seconds=0.2,
            )
            self.assertTrue(step_res["ok"], step_res)
        self.assertEqual(step_res["bytes"], r_single["bytes"])
        self.assertEqual(step_res["sha256"], r_single["sha256"])

        # Round 2 regression: accelerated DSP subblock coalescing MUST NOT skip a short stepped gain dip!
        sr_dip = 44100
        dc_wav = self.app / "data" / "samples" / "tone_dip.wav"
        dc_wav.parent.mkdir(parents=True, exist_ok=True)
        tone = [0.6 * math.sin(2.0 * math.pi * 440.0 * i / sr_dip) for i in range(sr_dip)]
        sp.write_wav_stereo_pcm16(dc_wav, tone, tone, sr_dip)
        dip_proj = call(self.ctx, "project_create", name="DipCheck", bpm=130)
        dpid = dip_proj["project_id"]
        prep_d = call(self.ctx, "sample_prep", project_id=dpid, relative_path="data/samples/tone_dip.wav")
        ed_d = call(
            self.ctx, "project_edit", project_id=dpid, expected_revision=prep_d["revision"], request_id="dip1",
            edits=[
                {"op": "put", "section": "tracks", "id": "t-dip", "record": json.dumps({"id": "t-dip", "name": "D", "kind": "audio", "gain": 0.9})},
                {"op": "put", "section": "clips", "id": "c-dip", "record": json.dumps({"id": "c-dip", "track_id": "t-dip", "kind": "audio", "audio_ref_id": prep_d["audio_ref_id"], "start_tick": 0, "length_ticks": 1920})},
            ],
        )
        call(
            self.ctx, "automation_set", project_id=dpid, track_id="t-dip", param="gain_db", expected_revision=ed_d["revision"],
            points=[
                {"tick": 0, "value": 0.0, "curve": "step"},
                {"tick": 10, "value": -60.0, "curve": "step"},
                {"tick": 20, "value": 0.0, "curve": "step"},
            ],
        )
        r_dip = call(self.ctx, "arrangement_render", project_id=dpid, start_seconds=0.0, end_seconds=0.2, output_name="dip_check")
        self.assertTrue(r_dip["ok"], r_dip)
        dip_l, _, _ = _read_wav_pcm16_stereo(self.app / r_dip["relative_path"])
        # At tick 15 (~frame 636 @ 130 BPM, 44.1kHz) gain_db is -60 dB -> amplitude MUST be tiny!
        self.assertLess(max(abs(x) for x in dip_l[580:720]), 300)
        # P1 #20: 1-frame-shorter 48 kHz slice MUST NOT overwrite full 48 kHz export!
        r48_full = call(self.ctx, "arrangement_render", project_id=dpid, sample_rate=48000)
        r48_minus1 = call(self.ctx, "arrangement_render", project_id=dpid, sample_rate=48000, start_seconds=0.0, end_seconds=r48_full["duration_s"] - (1.0 / 48000.0))
        self.assertTrue(r48_full["ok"] and r48_minus1["ok"])
        self.assertNotEqual(r48_full["relative_path"], r48_minus1["relative_path"])

        # Lossless FLAC streaming render when ffmpeg is available
        if shutil.which("ffmpeg"):
            fl = call(
                self.ctx,
                "arrangement_render",
                project_id=self.pid,
                format="flac",
                sample_rate=44100,
                start_seconds=0.0,
                end_seconds=5.0,
                output_name="intro_flac",
            )
            self.assertTrue(fl["ok"], fl)
            fl_path = self.app / fl["relative_path"]
            self.assertTrue(fl_path.read_bytes().startswith(b"fLaC"))

    def test_midi_clip_offset_mute_and_clip_filters_reverse(self):
        # P1 #9: Muted MIDI clip must produce silence; offset MIDI clip starts at clip.start_tick!
        ed = call(
            self.ctx,
            "project_edit",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="midi-off-mute",
            edits=[
                {"op": "put", "section": "tracks", "id": "t-m", "record": json.dumps({"id": "t-m", "name": "M", "kind": "midi", "voice": "synth", "gain": 0.9})},
                {"op": "put", "section": "clips", "id": "c-muted", "record": json.dumps({"id": "c-muted", "track_id": "t-m", "start_tick": 0, "length_ticks": 1920, "muted": True})},
                {"op": "put", "section": "notes", "id": "n-muted", "record": json.dumps({"id": "n-muted", "clip_id": "c-muted", "pitch": 60, "start_tick": 0, "length_ticks": 480, "velocity": 120})},
                {"op": "put", "section": "clips", "id": "c-off", "record": json.dumps({"id": "c-off", "track_id": "t-m", "start_tick": 1920, "length_ticks": 1920, "muted": False})},
                {"op": "put", "section": "notes", "id": "n-off", "record": json.dumps({"id": "n-off", "clip_id": "c-off", "pitch": 60, "start_tick": 0, "length_ticks": 480, "velocity": 120})},
            ],
        )
        self.assertTrue(ed["ok"], ed)
        self.rev = ed["revision"]
        r_m = call(self.ctx, "arrangement_render", project_id=self.pid, start_seconds=0.0, end_seconds=2.5, output_name="midi_offset_check")
        self.assertTrue(r_m["ok"], r_m)
        ml, _, sr = _read_wav_pcm16_stereo(self.app / r_m["relative_path"])
        # First 1.5s (before bar 2 @ 130 BPM = 1.846s) MUST be completely silent!
        self.assertEqual(max(abs(x) for x in ml[: int(1.5 * sr)]), 0)
        # After 1.846s MUST be audible!
        self.assertGreater(max(abs(x) for x in ml[int(1.85 * sr) : int(2.3 * sr)]), 2000)

        # P1 #14: Per-clip lp_hz measurably attenuates a 4 kHz tone, and reverse flips an attack burst!
        samples_dir = self.app / "data" / "samples"
        samples_dir.mkdir(parents=True, exist_ok=True)
        n = 44100
        tone_4k = [0.6 * math.sin(2.0 * math.pi * 4000.0 * i / 44100.0) for i in range(n)]
        sp.write_wav_stereo_pcm16(samples_dir / "tone4k.wav", tone_4k, tone_4k, 44100)
        burst = [0.8 * math.exp(-i / 1500.0) for i in range(n)]
        sp.write_wav_stereo_pcm16(samples_dir / "burst.wav", burst, burst, 44100)
        p_t = call(self.ctx, "sample_prep", project_id=self.pid, relative_path="data/samples/tone4k.wav")
        p_b = call(self.ctx, "sample_prep", project_id=self.pid, relative_path="data/samples/burst.wav")
        self.rev = p_b["revision"]

        ed2 = call(
            self.ctx,
            "project_edit",
            project_id=self.pid,
            expected_revision=self.rev,
            request_id="clip-flt-rev",
            edits=[
                {"op": "put", "section": "tracks", "id": "t-m", "record": json.dumps({"id": "t-m", "name": "M", "kind": "midi", "mute": True})},
                {"op": "put", "section": "tracks", "id": "t-a", "record": json.dumps({"id": "t-a", "name": "A", "kind": "audio", "gain": 0.9})},
                {"op": "put", "section": "clips", "id": "c-dry", "record": json.dumps({"id": "c-dry", "track_id": "t-a", "kind": "audio", "audio_ref_id": p_t["audio_ref_id"], "start_tick": 0, "length_ticks": 960})},
                {"op": "put", "section": "clips", "id": "c-lp", "record": json.dumps({"id": "c-lp", "track_id": "t-a", "kind": "audio", "audio_ref_id": p_t["audio_ref_id"], "start_tick": 1920, "length_ticks": 960, "lp_hz": 250.0})},
                {"op": "put", "section": "clips", "id": "c-rev", "record": json.dumps({"id": "c-rev", "track_id": "t-a", "kind": "audio", "audio_ref_id": p_b["audio_ref_id"], "start_tick": 3840, "length_ticks": 1040, "reverse": True})},
            ],
        )
        self.assertTrue(ed2["ok"], ed2)
        r_f = call(self.ctx, "arrangement_render", project_id=self.pid, start_seconds=0.0, end_seconds=4.7, output_name="clip_flt_rev_check")
        self.assertTrue(r_f["ok"], r_f)
        fl_l, _, sr = _read_wav_pcm16_stereo(self.app / r_f["relative_path"])
        dry_rms = math.sqrt(sum(x * x for x in fl_l[2000:18000]) / 16000.0)
        bar2 = int(round((1920 / ((130 / 60) * 480)) * sr))
        lp_rms = math.sqrt(sum(x * x for x in fl_l[bar2 + 2000 : bar2 + 18000]) / 16000.0)
        self.assertLess(lp_rms, dry_rms * 0.1, f"Per-clip lp_hz did not attenuate 4kHz: lp={lp_rms}, dry={dry_rms}")
        bar3 = int(round((3840 / ((130 / 60) * 480)) * sr))
        rev_first = max(abs(x) for x in fl_l[bar3 : bar3 + 4000])
        rev_end = max(abs(x) for x in fl_l[bar3 + 36000 : bar3 + 44000])
        self.assertGreater(rev_end, rev_first * 5.0, "Reversed clip peak did not move to end")

    def test_audio_read_chunked_base64_matches_exact_sha256(self):
        r = call(
            self.ctx,
            "sample_prep",
            project_id=self.pid,
            synth_preset="techno_kick_4x4",
            bpm=130,
            target_bars=1,
        )
        self.assertTrue(r["ok"], r)
        buf = bytearray()
        off = 0
        pages = 0
        while True:
            page = call(
                self.ctx,
                "audio_read",
                project_id=self.pid,
                audio_ref_id=r["audio_ref_id"],
                offset=off,
                limit=18000,
            )
            self.assertTrue(page["ok"], page)
            buf.extend(base64.b64decode(page["base64"]))
            pages += 1
            if page["done"]:
                break
            off = page["next_offset"]
        self.assertGreater(pages, 2)
        self.assertEqual(hashlib.sha256(bytes(buf)).hexdigest(), r["sha256"])

        # Fast preview=True returns compact Ogg Opus in 1-2 chunks when ffmpeg is available!
        p_prev = call(
            self.ctx,
            "audio_read",
            project_id=self.pid,
            audio_ref_id=r["audio_ref_id"],
            offset=0,
            limit=25500,
            preview=True,
        )
        self.assertTrue(p_prev["ok"], p_prev)
        if shutil.which("ffmpeg") and p_prev.get("encoding") == "ogg-opus":
            self.assertTrue(base64.b64decode(p_prev["base64"]).startswith(b"OggS"))
            self.assertLess(p_prev["total_bytes"], r["bytes"] // 4)

        bad = call(self.ctx, "audio_read", project_id=self.pid, relative_path="../../etc/passwd")
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"]["code"], "sample.unsafe_path")

    def test_ui_virtualized_canvas_rolling_scheduler_and_css_hidden(self):
        # P2 #27: Verify CSS hidden guard and strict CSP
        css = (ROOT / "ui" / "daw.css").read_text(encoding="utf-8")
        self.assertIn(".roll-wrap [hidden]", css)
        html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn("style-src 'self'", html)
        self.assertNotIn("style=", html)

        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js not available")
        arr_uri = (ROOT / "ui" / "arrangement.js").as_uri()
        eng_uri = (ROOT / "ui" / "audio_engine.js").as_uri()
        js = r"""
const arrMod = await import(process.argv[1]);
const engMod = await import(process.argv[2]);

// 1. P0 #3: Virtualized 3-hour (5856 bars) timeline canvas MUST stay viewport-sized (<= 8192 px at DPR 2)!
globalThis.window = { devicePixelRatio: 2 };
const spacer = { style: {} };
const canvas = {
  width: 0, height: 0, style: {}, offsetParent: {},
  addEventListener() {},
  getContext() {
    return {
      setTransform() {}, fillRect() {}, strokeRect() {}, beginPath() {}, moveTo() {}, lineTo() {},
      stroke() {}, fill() {}, arc() {}, save() {}, restore() {}, clip() {}, rect() {}, setLineDash() {}, fillText() {},
    };
  },
};
const scrollEl = {
  hidden: false, clientWidth: 1200, clientHeight: 420, scrollLeft: 100000, scrollTop: 0,
  addEventListener() {}, querySelector() { return spacer; },
};
const tl = new arrMod.ArrangementTimeline(canvas, scrollEl, {});
tl.setState({
  tracks: [{ id: 't1', name: 'Kick', color: '#f43f5e' }],
  clips: [{ id: 'c1', track_id: 't1', audio_ref_id: 'a1', start_tick: 0, length_ticks: 5856 * 1920, loop_enabled: true, loop_length_ticks: 1920 }],
  automation: [{ id: 'au1', track_id: 't1', param: 'lowpass_hz', enabled: true, points: [{ tick: 0, value: 300, curve: 'step' }, { tick: 1920, value: 6000, curve: 'exp' }] }],
  selectedTrackId: 't1', bpm: 130, totalBars: 5856,
});
if (canvas.width > 8192 || canvas.height > 8192) throw new Error('Canvas exceeded viewport cap: ' + canvas.width + 'x' + canvas.height);
if (parseInt(spacer.style.width, 10) < 200000) throw new Error('Spacer width missing: ' + spacer.style.width);

// 2. P1 #10, #11, #13, #19 + Round 2 MIDI stop & first-frame automation checks!
let mockNow = 0;
let scheduledSources = 0;
let activeOscCount = 0;
const makeParam = (v = 0) => ({
  value: v,
  setValueAtTime(x) { this.value = x; },
  setTargetAtTime(x) { this.value = x; },
  linearRampToValueAtTime(x) { this.value = x; },
  exponentialRampToValueAtTime(x) { this.value = x; },
});
const makeNode = (extra = {}) => ({ connect(dst) { return dst; }, disconnect() {}, ...extra });
class MockAC {
  get currentTime() { return mockNow; }
  get sampleRate() { return 44100; }
  get state() { return 'running'; }
  get destination() { return makeNode(); }
  createGain() { return makeNode({ gain: makeParam(1) }); }
  createOscillator() {
    let stopped = false;
    activeOscCount += 1;
    return makeNode({
      type: 'sine',
      frequency: makeParam(440),
      start() {},
      stop() { if (!stopped) { stopped = true; activeOscCount -= 1; } },
      onended: null,
    });
  }
  createBiquadFilter() { return makeNode({ type: 'lowpass', frequency: makeParam(20000), Q: makeParam(0) }); }
  createDelay() { return makeNode({ delayTime: makeParam(0.3) }); }
  createConvolver() { return makeNode({ buffer: null }); }
  createStereoPanner() { return makeNode({ pan: makeParam(0) }); }
  createDynamicsCompressor() { return makeNode({ threshold: makeParam(-3), knee: makeParam(6), ratio: makeParam(8), attack: makeParam(0.003), release: makeParam(0.14) }); }
  createChannelSplitter() { return makeNode(); }
  createAnalyser() { return makeNode({ fftSize: 256, smoothingTimeConstant: 0.78, getFloatTimeDomainData() {}, getByteFrequencyData() {} }); }
  createBuffer(ch, len, sr) {
    const chs = Array.from({ length: ch }, () => new Float32Array(len));
    return { numberOfChannels: ch, length: len, sampleRate: sr, duration: len / sr, getChannelData: (i) => chs[i] };
  }
  createBufferSource() {
    scheduledSources += 1;
    return makeNode({ buffer: null, start() {}, stop() {}, onended: null });
  }
  resume() { return Promise.resolve(); }
}
globalThis.window.AudioContext = MockAC;
const eng = new engMod.DawAudioEngine();
eng.ensureCtx();
eng.bpm = 130;
eng.totalSteps = 5856 * 16;
const tracks = [{ id: 't1', gain: 0.8, pan: 0, mute: false, solo: false }];
eng.setTrackRacks(tracks);
eng.setAutomationLanes([
  { id: 'au0', track_id: 't1', param: 'gain_db', enabled: true, points: [{ tick: 0, value: -60 }] },
  { id: 'au1', track_id: 't1', param: 'lowpass_q', enabled: true, points: [{ tick: 0, value: 10 }] },
  { id: 'au2', track_id: 't1', param: 'delay_wet', enabled: true, points: [{ tick: 0, value: 0.6 }] },
]);
eng.audioBuffers.set('a1', { sha256: 'x', buffer: eng.ctx.createBuffer(2, 44100, 44100), revBuffer: null, bytes: 352800, lastUsed: 0 });
const manyClips = Array.from({ length: 583 }, (_, i) => ({
  id: 'c' + i, track_id: 't1', audio_ref_id: 'a1', start_tick: i * 1920 * 10, length_ticks: 1920 * 4, loop_enabled: true, loop_length_ticks: 1920,
}));
eng.start((s) => (s === 0 ? [{ trackId: 't1', voice: 'synth', pitch: 60, lengthTicks: 480, velocity: 100, gain: 0.8 }] : []), 0, () => ({ clips: manyClips, tracks }));
if (scheduledSources > 5) throw new Error('Scheduled too many future sources upfront: ' + scheduledSources);

// First playback MUST eagerly instantiate strip and apply -60 dB automation immediately!
const strip = eng.trackStrips.get('t1');
if (!strip || strip.autoGain.gain.value > 0.002) throw new Error('First-frame automation missed: ' + strip?.autoGain?.gain?.value);
if (Math.abs(strip.autoLp.Q.value - 20) > 0.05) throw new Error('Linear Q not converted to dB: ' + strip.autoLp.Q.value);
if (Math.abs(strip.delaySend.gain.value - 0.6) > 0.01) throw new Error('delay_wet ignored: ' + strip.delaySend.gain.value);

// Live mute via setTrackRacks must zero persistent mixGain immediately!
eng.setTrackRacks([{ id: 't1', gain: 0.8, pan: 0, mute: true, solo: false }]);
if (strip.mixGain.gain.value !== 0) throw new Error('Mute did not zero mixGain: ' + strip.mixGain.gain.value);

// Simulated 2-second stall: getFractionalStep derives directly from AudioContext.currentTime (zero drift)!
mockNow = 2.015;
const expectedSteps = 2.0 / (eng.getStepDurationMs() / 1000);
if (Math.abs(eng.getFractionalStep() - expectedSteps) > 0.1) throw new Error('Playhead drifted from audio clock');

// Fractional reload at step 1.84 MUST NOT rewind to step 1 and retrigger step 1!
let step1Calls = 0;
eng.start((s) => { if (s === 1) step1Calls += 1; return []; }, 1.84, () => ({ clips: [], tracks }));
if (step1Calls !== 0) throw new Error('Fractional reschedule rewound and retriggered step 1');

// Stop MUST stop all scheduled MIDI oscillators immediately!
eng.stop();
if (activeOscCount !== 0) throw new Error('Stop left scheduled MIDI oscillators active: ' + activeOscCount);
eng.clearAudioBuffers();
if (eng.audioBuffers.size !== 0) throw new Error('clearAudioBuffers failed');
console.log('UI_V05_HARDENING_OK');
"""
        proc = subprocess.run([node, "--input-type=module", "-e", js, arr_uri, eng_uri], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("UI_V05_HARDENING_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
