"""Wave 3 / Track 3B tests: 19 Declarative Genre Packs, Universal MIDI-First Composer,
and Producer + Arrangement Plan integration."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
import wave

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TESTS = ROOT / "tests"
for p in (str(SRC), str(TESTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import arrangement_plan  # noqa: E402
import arrangement_render  # noqa: E402
import audio_meter  # noqa: E402
import composer  # noqa: E402
import db  # noqa: E402
import fx  # noqa: E402
import genres  # noqa: E402
import groove  # noqa: E402
import harmony  # noqa: E402
import instruments  # noqa: E402
import main  # noqa: E402
import master  # noqa: E402
import music_theory as theory  # noqa: E402
import producer  # noqa: E402
from test_backend import call, make_context  # noqa: E402
from timemap import PPQ, TimeMap  # noqa: E402


EXPECTED_19_GENRES = (
    "dark_minimal_techno",
    "melodic_techno",
    "dub_techno",
    "house",
    "dnb",
    "dubstep",
    "trap_808",
    "boom_bap",
    "lofi_hiphop",
    "synthwave",
    "rock",
    "metal",
    "jazz",
    "funk_soul",
    "orchestral",
    "pop",
    "ambient",
    "cinematic",
    "experimental",
)


def _temp_root() -> Path:
    """Keep all test temp directories strictly off C: when running on E:."""
    candidate = Path(os.environ.get("TEMP") or os.environ.get("TMP") or str(ROOT / "data" / "runtime" / ".tmp"))
    if candidate.drive.upper() == "C:":
        candidate = Path(ROOT.anchor) / "AgentRocko_tmp" / "temp"
    candidate.mkdir(parents=True, exist_ok=True)
    return candidate


def _section_note_signature(comp: dict, sec_idx: int) -> tuple:
    """Canonical tuple of (track_id, pitch, start_tick, length_ticks) for one section."""
    clips = [c for c in comp["clips"] if c.get("section") == sec_idx]
    by_clip = {}
    for n in comp["notes"]:
        by_clip.setdefault(n["clip_id"], []).append((n["pitch"], n["start_tick"], n["length_ticks"]))
    sig = []
    for c in sorted(clips, key=lambda x: x["track_id"]):
        sig.append((c["track_id"], tuple(sorted(by_clip.get(c["id"], [])))))
    return tuple(sig)


def _composition_note_signature(comp: dict) -> tuple:
    by_clip = {}
    for n in comp["notes"]:
        by_clip.setdefault(n["clip_id"], []).append((n["pitch"], n["start_tick"], n["length_ticks"], n["velocity"]))
    return tuple(
        (c["track_id"], c["start_tick"], c["length_ticks"], tuple(sorted(by_clip.get(c["id"], []))))
        for c in sorted(comp["clips"], key=lambda x: (x["track_id"], x["start_tick"]))
    )


def _has_four_on_the_floor_kick(comp: dict) -> bool:
    """Return True if any drum/perc track places kick (35/36) on beats 1, 2, 3, and 4 of any bar."""
    tracks = {t["id"]: t for t in comp["tracks"]}
    clips = {c["id"]: c for c in comp["clips"]}
    num, den = comp["meter"]
    beat_ticks = (4 * PPQ) // den
    bar_ticks = num * beat_ticks
    if num != 4:
        return False

    kicks_by_bar: dict[tuple[str, int], set[int]] = {}
    for n in comp["notes"]:
        clip = clips.get(n["clip_id"])
        if not clip:
            continue
        tr = tracks.get(clip["track_id"])
        if not tr:
            continue
        is_drum = tr.get("channel") == 9 or tr.get("voice") == "drums" or tr.get("role") == "drums"
        if not is_drum:
            continue
        if n["pitch"] not in (35, 36):
            continue
        abs_tick = clip["start_tick"] + n["start_tick"]
        bar = abs_tick // bar_ticks
        pos = abs_tick % bar_ticks
        beat = round(pos / beat_ticks)
        if abs(pos - beat * beat_ticks) <= beat_ticks // 5 and 0 <= beat <= 3:
            kicks_by_bar.setdefault((tr["id"], bar), set()).add(beat)
    return any(beats == {0, 1, 2, 3} for beats in kicks_by_bar.values())


class GenreCatalogTests(unittest.TestCase):
    def test_all_19_genres_declared_and_valid(self):
        self.assertEqual(len(genres.GENRE_PACKS), 19)
        self.assertEqual(tuple(genres.GENRE_PACKS.keys()), EXPECTED_19_GENRES)
        summary_list = genres.list_genres()
        self.assertEqual(len(summary_list), 19)
        self.assertEqual([g["id"] for g in summary_list], list(EXPECTED_19_GENRES))

        required_fields = (
            "id", "name", "family", "keywords", "bpm_range", "default_bpm", "default_meter",
            "default_root", "default_scale", "voicing_style", "groove_style", "drum_style",
            "bass_style", "melody_style", "progressions", "form", "ensemble",
            "master_profile", "target_lufs", "avoid_rules",
        )
        valid_families = {"electronic", "hiphop", "band", "acoustic", "cinematic", "experimental"}

        for gid, pack in genres.GENRE_PACKS.items():
            with self.subTest(genre=gid):
                for field in required_fields:
                    self.assertIn(field, pack)
                self.assertEqual(pack["id"], gid)
                self.assertIn(pack["family"], valid_families)
                self.assertTrue(pack["keywords"])
                lo, hi = pack["bpm_range"]
                self.assertLessEqual(lo, pack["default_bpm"])
                self.assertLessEqual(pack["default_bpm"], hi)
                self.assertIn(pack["default_root"], theory.ROOT_TO_PC)
                self.assertIn(pack["default_scale"], harmony.SCALES)
                self.assertIn(pack["voicing_style"], harmony.VOICING_STYLES)
                self.assertIn(pack["groove_style"], groove.GROOVE_TEMPLATES)
                self.assertIn(pack["drum_style"], groove.DRUM_STYLES)
                self.assertIn(pack["bass_style"], groove.BASS_STYLES)
                self.assertIn(pack["master_profile"], master.PROFILES)
                self.assertTrue(pack["avoid_rules"])
                self.assertGreaterEqual(len(pack["form"]), 4)
                self.assertGreaterEqual(len(pack["progressions"]), 4)

                # Every chord numeral in every section parses cleanly.
                for sec_type, numerals in pack["progressions"].items():
                    self.assertTrue(numerals, f"{gid}.{sec_type} progression empty")
                    for numeral in numerals:
                        parsed = harmony.parse_chord_symbol(numeral, pack["default_root"], pack["default_scale"])
                        self.assertIn("symbol", parsed)

                # Every track's FX chain passes fx.normalize() and instrument presets are valid.
                self.assertGreaterEqual(len(pack["ensemble"]), 3)
                for tr in pack["ensemble"]:
                    normalized = fx.normalize(tr["fx_chain"])
                    self.assertEqual(len(normalized), len(tr["fx_chain"]))
                    inst = tr["instrument"]
                    self.assertIn(inst["engine"], ("native_va", "fluidsynth"))
                    if inst["engine"] == "native_va":
                        self.assertIn(inst["patch_id"], instruments.NATIVE_PRESETS)
                    else:
                        prog = (inst.get("params") or {}).get("program", tr.get("program"))
                        self.assertIsInstance(prog, int)
                        self.assertTrue(0 <= prog <= 127)

                # get_genre returns an isolated deep copy.
                copy = genres.get_genre(gid)
                copy["keywords"].append("__mutated__")
                self.assertNotIn("__mutated__", genres.GENRE_PACKS[gid]["keywords"])

                # Every genre plans cleanly with distinct sections and fits producer plan budget.
                comp = composer.plan_composition(gid, bars=16, seed=1)
                self.assertTrue(comp["notes"])
                self.assertTrue(comp["clips"])
                sec_sigs = [_section_note_signature(comp, s["index"]) for s in comp["sections"]]
                self.assertEqual(len(sec_sigs), len(set(sec_sigs)), f"Duplicate section in {gid}")
                plan = producer.build_session_plan(
                    ROOT,
                    {"id": "p", "revision": 1, "bpm": 120, "tracks": [], "clips": []},
                    {"style": gid, "engine": "midi_composer", "bars": 32},
                )
                self.assertLess(len(json.dumps(plan).encode("utf-8")), 30000)

        with self.assertRaises(KeyError):
            genres.get_genre("nonexistent_genre")

    def test_prompt_matching_and_meter_inference(self):
        cases = (
            ("jazz trio", "jazz", None),
            ("3/4 orchestral waltz", "orchestral", (3, 4)),
            ("heavy thrash metal", "metal", None),
            ("chill lofi hip hop", "lofi_hiphop", None),
            ("liquid drum and bass", "dnb", None),
            ("90s boom bap", "boom_bap", None),
            ("funky slap soul", "funk_soul", None),
            ("7/8 experimental", "experimental", (7, 8)),
            ("waltz in D minor", "orchestral", (3, 4)),
            ("5/4 jazz quartet", "jazz", (5, 4)),
            ("6/8 cinematic trailer", "cinematic", (6, 8)),
            ("lo-fi study beats", "lofi_hiphop", None),
            ("drum & bass roller", "dnb", None),
            ("punk rock anthem", "rock", None),
            ("deep dubstep drop", "dubstep", None),
            ("melodic techno journey", "melodic_techno", None),
            ("jazz-tinged deep dub techno", "dub_techno", None),
            ("synthwave with a rock edge", "synthwave", None),
            ("dark trap beat", "trap_808", None),
        )
        for prompt, expected_genre, expected_meter in cases:
            with self.subTest(prompt=prompt):
                self.assertEqual(genres.match_genre_from_prompt(prompt), expected_genre)
                self.assertEqual(genres.infer_meter_from_prompt(prompt), expected_meter)

        # Lookalikes and unsupported genres MUST return None (never silently become techno).
        for prompt in (
            "metallic warehouse percussion",
            "popping bassline by Rocko",
            "medieval_polka_kazoo",
            "bossa nova guitar",
            "acoustic folk ballad",
            "R&B slow jam",
            "",
        ):
            with self.subTest(non_match=prompt):
                self.assertIsNone(genres.match_genre_from_prompt(prompt))


class ComposerAndRenderTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory(dir=_temp_root())))
        self.ctx = make_context(self.folder)
        created = call(self.ctx, "project_create", name="Wave3 Composer", bpm=120)
        self.assertTrue(created["ok"], created)
        self.pid, self.rev = created["project_id"], created["revision"]

    def _new_project(self, name: str, bpm: int = 120) -> tuple[str, int]:
        created = call(self.ctx, "project_create", name=name, bpm=bpm)
        self.assertTrue(created["ok"], created)
        return created["project_id"], created["revision"]

    def test_plan_and_commit_diverse_genres_and_section_uniqueness(self):
        scenarios = (
            ("jazz", dict(bars=24, prompt="smoky jazz trio", seed=7)),
            ("orchestral", dict(bars=24, prompt="dramatic orchestral symphony", seed=11)),
            ("orchestral", dict(bars=24, prompt="3/4 orchestral waltz", seed=19)),
            ("rock", dict(bars=24, prompt="driving rock anthem", seed=5)),
            ("metal", dict(bars=24, prompt="heavy thrash metal", seed=13)),
            ("boom_bap", dict(bars=24, prompt="90s boom bap", seed=3)),
            ("dnb", dict(bars=24, prompt="liquid drum and bass", seed=17)),
            ("dark_minimal_techno", dict(bars=24, prompt="dark minimal techno", seed=23)),
            ("experimental", dict(bars=20, prompt="7/8 experimental", seed=29)),
        )
        for gid, kwargs in scenarios:
            with self.subTest(genre=gid, prompt=kwargs["prompt"]):
                comp = composer.plan_composition(gid, **kwargs)
                self.assertEqual(comp["genre"], gid)
                self.assertGreaterEqual(len(comp["sections"]), 4)
                self.assertTrue(comp["notes"])
                self.assertTrue(comp["clips"])
                self.assertTrue(comp["markers"])
                self.assertTrue(comp["automation"])

                # Validate exact meter in TimeMap meta.
                timeline = next(m for m in comp["meta"] if m["id"] == "timeline")
                tm = TimeMap(comp["bpm"], timeline["tempo_map"], timeline["meter_map"])
                if "3/4" in kwargs["prompt"]:
                    self.assertEqual(comp["meter"], (3, 4))
                    self.assertEqual(tm.meter_at_tick(0), (3, 4))
                elif "7/8" in kwargs["prompt"]:
                    self.assertEqual(comp["meter"], (7, 8))
                    self.assertEqual(tm.meter_at_tick(0), (7, 8))

                # Master Bus present with exact genre profile.
                master_tr = next(t for t in comp["tracks"] if t["id"] == master.MASTER_ID)
                self.assertEqual(master_tr["master_profile"], genres.GENRE_PACKS[gid]["master_profile"])
                self.assertTrue(master_tr["fx_chain"])

                # ZERO verbatim duplication across distinct sections!
                sec_sigs = [_section_note_signature(comp, s["index"]) for s in comp["sections"]]
                self.assertEqual(len(sec_sigs), len(set(sec_sigs)), f"Duplicate section detected in {gid}")

                # Expressive CC events present on melodic/harmonic clips.
                self.assertTrue(any(c.get("cc_events") for c in comp["clips"]))

                # Orchestral & Jazz MUST have zero 4-on-the-floor techno kicks.
                if gid in ("orchestral", "jazz"):
                    self.assertFalse(_has_four_on_the_floor_kick(comp), f"4x4 kick leaked into {gid}")
                if gid == "orchestral":
                    self.assertFalse(any(t.get("channel") == 9 for t in comp["tracks"]))

                # Atomic commit + replay idempotency + revision guard.
                pid, rev = self._new_project(f"Commit {gid}", comp["bpm"])
                with closing(db.connect(self.ctx["db_path"])) as con:
                    proj = main._load(con, pid, sections=main.SECTIONS)
                    commit_args = {
                        "project_id": pid,
                        "expected_revision": rev,
                        "request_id": f"req-{gid}-{kwargs['seed']}",
                        "genre": gid,
                        **kwargs,
                    }
                    receipt = composer.commit_composition(self.folder, con, proj, commit_args)
                    self.assertEqual(receipt["revision"], rev + 1)
                    self.assertEqual(receipt["genre"], gid)
                    self.assertEqual(receipt["notes_created"], len(comp["notes"]))
                    self.assertEqual(receipt["clips_created"], len(comp["clips"]))
                    # Idempotent replay returns exact same receipt without bumping revision.
                    replay = composer.commit_composition(self.folder, con, proj, commit_args)
                    self.assertEqual(replay, receipt)
                    # Stale revision fails cleanly.
                    with self.assertRaises(main.DawError) as err:
                        composer.commit_composition(
                            self.folder, con, proj, {**commit_args, "request_id": "new-req-stale"}
                        )
                    self.assertEqual(err.exception.code, "daw.revision_conflict")

                # Persisted SQLite state integrity & timeline meta round-trip.
                with closing(db.connect(self.ctx["db_path"])) as con:
                    loaded = main._load(con, pid, sections=main.SECTIONS)
                self.assertTrue(any(t["id"] == master.MASTER_ID for t in loaded["tracks"]))
                self.assertEqual(len(loaded["clips"]), len(comp["clips"]))
                self.assertEqual(len(loaded["notes"]), len(comp["notes"]))
                tm_loaded = TimeMap.from_project(loaded)
                self.assertEqual(tm_loaded.meter_at_tick(0), comp["meter"])

    def test_five_seeds_produce_five_distinct_deterministic_compositions(self):
        for gid in ("jazz", "orchestral", "rock", "dark_minimal_techno", "experimental"):
            with self.subTest(genre=gid):
                sigs = []
                for seed in range(5):
                    a = composer.plan_composition(gid, bars=16, seed=seed)
                    b = composer.plan_composition(gid, bars=16, seed=seed)
                    sig_a = _composition_note_signature(a)
                    sig_b = _composition_note_signature(b)
                    self.assertEqual(sig_a, sig_b, "Same seed must be 100% deterministic")
                    sigs.append(sig_a)
                self.assertEqual(len(set(sigs)), 5, f"5 seeds must produce 5 distinct compositions for {gid}")

    def test_arrangement_render_jazz_orchestral_and_rock_audio_quality(self):
        for gid, prompt in (
            ("jazz", "smoky jazz trio"),
            ("orchestral", "3/4 orchestral waltz"),
            ("rock", "classic rock band"),
        ):
            with self.subTest(genre=gid):
                pid, rev = self._new_project(f"Render {gid}", 120)
                with closing(db.connect(self.ctx["db_path"])) as con:
                    proj = main._load(con, pid, sections=main.SECTIONS)
                    receipt = composer.commit_composition(
                        self.folder,
                        con,
                        proj,
                        {
                            "project_id": pid,
                            "expected_revision": rev,
                            "request_id": f"render-{gid}",
                            "genre": gid,
                            "bars": 12,
                            "prompt": prompt,
                            "seed": 42,
                        },
                    )
                    self.assertEqual(receipt["genre"], gid)
                    loaded = main._load(con, pid, sections=main.SECTIONS)

                rendered = arrangement_render.render_arrangement(
                    self.folder,
                    loaded,
                    {
                        "format": "wav",
                        "sample_rate": 44100,
                        "bit_depth": 24,
                        "start_seconds": 0.0,
                        "end_seconds": 6.0,
                        "output_name": f"wave3_{gid}",
                    },
                )
                self.assertTrue(rendered["done"], rendered)
                wav_path = self.folder / rendered["relative_path"]
                self.assertTrue(wav_path.is_file())
                with wave.open(str(wav_path), "rb") as wf:
                    self.assertEqual(wf.getnchannels(), 2)
                    self.assertEqual(wf.getframerate(), 44100)
                    self.assertGreater(wf.getnframes(), 44100 * 4)
                meter = audio_meter.analyze_wav(self.folder, {"wav_path": rendered["relative_path"]})
                self.assertLessEqual(meter["true_peak_dbtp"], -1.0)
                self.assertGreater(meter["rms_dbfs"], -55.0, f"{gid} rendered audio is unexpectedly silent: {meter}")


class ProducerAndArrangementIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory(dir=_temp_root())))
        self.ctx = make_context(self.folder)
        created = call(self.ctx, "project_create", name="Producer Wave3", bpm=124)
        self.assertTrue(created["ok"], created)
        self.pid, self.rev = created["project_id"], created["revision"]

    def test_producer_status_and_new_genres_plan_commit_audition(self):
        status = producer.producer_status(self.folder)
        self.assertEqual(len(status["genres"]), 19)
        self.assertEqual(set(status["genres"]), set(EXPECTED_19_GENRES))
        self.assertEqual(len(status["styles"]), 7)
        self.assertIn({"name": "midi_composer", "ready": True}, status["engines"])

        # Genuinely unsupported genres are still refused cleanly!
        proj = {"id": self.pid, "revision": self.rev, "bpm": 124, "tracks": [], "clips": []}
        for bad_prompt in ("medieval_polka_kazoo", "bossa nova", "acoustic folk", "R&B slow jam"):
            with self.assertRaises(producer.ProducerError) as err:
                producer.build_session_plan(self.folder, proj, {"prompt": bad_prompt})
            self.assertEqual(err.exception.code, "producer.unsupported_style")

        with self.assertRaises(producer.ProducerError) as err:
            producer.build_session_plan(self.folder, proj, {"style": "medieval_polka_kazoo"})
        self.assertEqual(err.exception.code, "producer.bad_field")

        # Plan & commit a new genre (jazz) AND an original genre with engine="midi_composer".
        for label, extra in (
            ("jazz", {"prompt": "smoky jazz trio", "bars": 16}),
            ("techno_midi", {"style": "dark_minimal_techno", "engine": "midi_composer", "bars": 16}),
        ):
            with self.subTest(case=label):
                created = call(self.ctx, "project_create", name=f"PS {label}", bpm=124)
                pid, rev = created["project_id"], created["revision"]
                with closing(db.connect(self.ctx["db_path"])) as con:
                    p = main._load(con, pid, sections=main.SECTIONS)
                    plan = producer.build_session_plan(self.folder, p, extra)
                    self.assertEqual(plan["engine"], "midi_composer")
                    self.assertLess(len(json.dumps(plan).encode("utf-8")), 30000)

                    receipt = producer.commit_session_plan(
                        self.folder,
                        con,
                        p,
                        {"expected_revision": rev, "request_id": f"ps-{label}", **extra},
                    )
                    self.assertEqual(receipt["engine"], "midi_composer")
                    self.assertGreater(receipt["notes_created"], 0)
                    p_after = main._load(con, pid, sections=main.SECTIONS)
                    audit = producer.audition_session(self.folder, p_after, {})
                    self.assertGreater(audit["audition_metrics"]["total_bars"], 0)

    def test_arrangement_plan_supports_all_19_genres_and_band_orchestral_roles(self):
        for gid in EXPECTED_19_GENRES:
            self.assertIn(gid, arrangement_plan.GENRES)

        # Every acoustic/band/orchestral/vocal role is preserved cleanly.
        for role in ("vocals", "guitar", "piano", "strings", "brass", "woodwinds", "lead", "drums", "bass", "pad", "synth", "fx"):
            self.assertEqual(arrangement_plan._sample_role({"role": role}), role)

        bank = [
            {"audio_ref_id": f"ref-{r}", "role": r, "bars": 2, "name": f"Stem {r}"}
            for r in ("vocals", "guitar", "piano", "strings", "brass", "woodwinds", "lead", "drums", "bass", "pad", "synth", "fx")
        ]
        with closing(db.connect(self.ctx["db_path"])) as con:
            proj = {"id": self.pid, "name": "Arr Wave3", "bpm": 110, "revision": self.rev}
            for gid in ("jazz", "rock", "orchestral", "boom_bap", "experimental"):
                plan = arrangement_plan.build_plan(con, proj, {"genre": gid, "duration_minutes": 3.0, "sample_bank": bank})
                self.assertEqual(plan["genre"], gid)
                self.assertTrue(plan["clips"])
                self.assertLess(len(json.dumps(plan).encode("utf-8")), 36000)
                if gid == "orchestral":
                    for sec in plan["sections"]:
                        self.assertNotIn("kick", sec["active_roles"])


if __name__ == "__main__":
    unittest.main()
