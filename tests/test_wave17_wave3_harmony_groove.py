"""Fast, stdlib-only regression checks for the Wave 3 MIDI engines."""

from collections import defaultdict
from copy import deepcopy
from itertools import combinations
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import groove as g  # noqa: E402
import harmony as h  # noqa: E402
import midi_tools as midi  # noqa: E402
import music_theory as mt  # noqa: E402

SCALES = (
    "major",
    "minor",
    "dorian",
    "mixolydian",
    "phrygian",
    "lydian",
    "harmonic_minor",
    "melodic_minor",
    "pentatonic_minor",
    "pentatonic_major",
    "blues",
    "whole_tone",
    "diminished_hw",
    "diminished_wh",
    "hirajoshi",
    "double_harmonic",
    "locrian",
    "lydian_dominant",
)
VOICINGS = (
    "close",
    "open",
    "seventh",
    "bass_and_triad",
    "satb",
    "jazz_rootless_a",
    "jazz_rootless_b",
    "drop2",
    "power",
    "orchestral_divisi",
    "guitar_open",
    "guitar_barre",
)
CADENCE = ("ii7", "V7", "Imaj7")
POP = ("I", "V", "vi", "IV")


def progression(numerals=POP, voicing="satb", **kwargs):
    return h.voice_progression("C", "major", numerals, voicing=voicing, **kwargs)["chords"]


def motion(shapes):
    distances = [abs(a - b) for left, right in zip(shapes, shapes[1:]) for a, b in zip(left, right)]
    return sum(distances) / len(distances)


class HarmonyTests(unittest.TestCase):
    def test_scales_snap_bounds_and_ties(self):
        self.assertEqual(tuple(mt.SCALES), SCALES)
        self.assertIs(h.SCALES, mt.SCALES)
        self.assertEqual(midi.SCALES, mt.SCALES)
        for scale in SCALES:
            with self.subTest(scale=scale):
                pitches = h.scale_pitches("Db", scale, 0, 127)
                self.assertEqual(pitches, [p for p in range(128) if (p - 1) % 12 in mt.SCALES[scale]])
                self.assertEqual(h.scale_pitches("Db", scale), [p for p in pitches if 24 <= p <= 108])
                original = [{"pitch": p} for p in range(128)]
                snapped = midi.transform_notes(original, "scale_snap", dict(root="Db", scale=scale))
                self.assertEqual(
                    [n["pitch"] for n in snapped], [h.snap_to_scale(p, "Db", scale) for p in range(128)]
                )
                result = mt.generate_progression(dict(root="C", scale=scale, numerals=["I", "V", "VII"]))
                self.assertEqual(result["scale_notes"], [60 + i for i in mt.SCALES[scale]])
        self.assertEqual(h.snap_to_scale(61, "C", "major"), 60)

    def test_legacy_shortcut_and_explicit_key(self):
        with self.assertRaises(mt.MusicTheoryError):
            mt.generate_progression({"scale": "locrian"})
        for scale in SCALES:
            self.assertEqual(mt.generate_progression(dict(root="C", scale=scale))["scale"], scale)
        self.assertEqual(
            mt.generate_progression(dict(scale="locrian", numerals=["i°"]))["chords"][0]["label"], "Cdim"
        )

    def test_applied_chords_and_alterations_leave_parent_key_intact(self):
        expected = {
            "I": (0, "C"),
            "ii": (2, "Dm"),
            "V7/ii": (9, "A7"),
            "V/V": (2, "D"),
            "V/vi": (4, "E"),
            "V7/IV": (0, "C7"),
            "vii°/V": (6, "F#dim"),
            "bII7": (1, "Db7"),
            "subV7": (1, "Db7"),
            "subV7/ii": (3, "Eb7"),
            "bIII": (3, "Eb"),
            "bVI": (8, "Ab"),
            "bVII": (10, "Bb"),
        }
        original = deepcopy(mt.SCALES)
        for token, (pc, name) in expected.items():
            parsed = h.parse_chord_symbol(token, "C", "major")
            self.assertEqual((parsed["root_pc"], parsed["symbol"]), (pc, name), token)
        self.assertEqual(h.parse_chord_symbol("V7/vi", "Eb", "major")["root_pc"], 7)
        self.assertEqual(h.parse_chord_symbol("vii°/V", "A", "minor")["root_pc"], 3)
        self.assertEqual(h.parse_chord_symbol("bVII", "C", "minor")["root_pc"], 10)
        self.assertEqual([c["root_pc"] for c in progression(["V7/ii", "ii", "V/V", "V", "I"])], [9, 2, 2, 7, 0])
        self.assertEqual(original, mt.SCALES)
        for token in ("", "xyz", "IVgarbage", "V7/", "V/ii/V"):
            with self.assertRaises(mt.MusicTheoryError):
                h.parse_chord_symbol(token, "C", "major")

    def test_chord_quality_intervals(self):
        qualities = {
            "5": [0, 7],
            "m": [0, 3, 7],
            "dim": [0, 3, 6],
            "o": [0, 3, 6],
            "°": [0, 3, 6],
            "dim7": [0, 3, 6, 9],
            "ø": [0, 3, 6, 10],
            "m7b5": [0, 3, 6, 10],
            "aug": [0, 4, 8],
            "sus2": [0, 2, 7],
            "sus4": [0, 5, 7],
            "add9": [0, 4, 7, 14],
            "6": [0, 4, 7, 9],
            "m6": [0, 3, 7, 9],
            "7": [0, 4, 7, 10],
            "maj7": [0, 4, 7, 11],
            "m7": [0, 3, 7, 10],
            "maj9": [0, 4, 7, 11, 14],
            "m9": [0, 3, 7, 10, 14],
            "9": [0, 4, 7, 10, 14],
            "m11": [0, 3, 7, 10, 14, 17],
            "11": [0, 4, 7, 10, 14, 17],
            "13": [0, 4, 7, 10, 14, 17, 21],
            "7b9": [0, 4, 7, 10, 13],
            "7#9": [0, 4, 7, 10, 15],
            "7alt": [0, 4, 8, 10, 13, 15],
            "7#11": [0, 4, 7, 10, 18],
        }
        for suffix, intervals in qualities.items():
            with self.subTest(suffix=suffix):
                parsed = h.parse_chord_symbol("V" + suffix, "C", "major")
                self.assertEqual(parsed["intervals"], intervals)
                self.assertEqual(parsed["pitch_classes"], [(7 + i) % 12 for i in intervals])
        self.assertEqual(h.parse_chord_symbol("ii9", "D", "major")["symbol"], "Em9")

    def test_voicings_and_legacy_event_format(self):
        self.assertEqual(h.VOICING_STYLES, VOICINGS)
        for style in VOICINGS:
            with self.subTest(style=style):
                rendered = h.voice_progression(
                    "C", "major", CADENCE, voicing=style, beats_per_chord=0.5, ppq=97, start_tick=42, velocity=78
                )
                chords = rendered["chords"]
                self.assertEqual([c["start_tick"] for c in chords], [42, 90, 139])
                self.assertEqual([c["length_ticks"] for c in chords], [48, 49, 49])
                for chord in chords:
                    pitches = chord["pitches"]
                    self.assertEqual(pitches, sorted(set(pitches)))
                    self.assertEqual(chord["bass_pitch"], pitches[0])
                self.assertEqual(
                    rendered["notes"],
                    [
                        dict(pitch=p, start_tick=c["start_tick"], length_ticks=c["length_ticks"], velocity=78)
                        for c in chords
                        for p in c["pitches"]
                    ],
                )
                legacy = mt.generate_progression(dict(preset="jazz_ii_V_I", voicing=style))
                self.assertEqual([c["label"] for c in legacy["chords"]], ["Dm7", "G7", "Cmaj7"])
                self.assertEqual(
                    [e["pitch"] for e in legacy["events"]], [p for c in legacy["chords"] for p in c["midi_notes"]]
                )
                if style not in VOICINGS[:4]:
                    self.assertEqual([c["midi_notes"] for c in legacy["chords"]], [c["pitches"] for c in chords])
        self.assertEqual(mt.generate_progression({})["chords"][1]["midi_notes"], [67, 71, 74])
        self.assertEqual(
            mt.generate_progression(dict(voicing="bass_and_triad"))["chords"][0]["midi_notes"], [48, 60, 64, 67]
        )

    def test_shapes_and_instrument_registers(self):
        def shape(style, chord="Imaj7"):
            return progression([chord], style)[0]["pitches"]

        self.assertEqual(shape("drop2"), [55, 60, 64, 71])
        self.assertEqual(shape("power"), [60, 67, 72])
        self.assertEqual([p % 12 for p in shape("jazz_rootless_a")], [4, 7, 11, 2])
        self.assertEqual([p % 12 for p in shape("jazz_rootless_b")], [11, 2, 4, 7])
        self.assertEqual(len(shape("jazz_rootless_b", "Isus2")), 4)
        strings = shape("orchestral_divisi", "I")
        self.assertGreaterEqual(strings[-1] - strings[0], 28)
        self.assertGreaterEqual(strings[1] - strings[0], 12)
        self.assertEqual(shape("guitar_open", "I"), [48, 52, 55, 60, 64])
        for style in ("guitar_open", "guitar_barre"):
            for chord in progression(POP + CADENCE, style):
                pitches = chord["pitches"]
                self.assertTrue(3 <= len(pitches) <= 6)
                tunings = combinations((40, 45, 50, 55, 59, 64), len(pitches))
                fingerings = [[p - s for p, s in zip(pitches, strings)] for strings in tunings]
                self.assertTrue(
                    any(min(f) >= int(style == "guitar_barre") and max(f) - min(f) <= 3 for f in fingerings), chord
                )

    def test_minimal_motion_and_parallel_perfect_intervals(self):
        naive = [[62, 65, 69, 72], [67, 71, 74, 77], [60, 64, 67, 71]]
        for style in ("satb", "jazz_rootless_a"):
            shapes = [c["pitches"] for c in progression(CADENCE, style)]
            self.assertTrue(all(len(shape) == 4 for shape in shapes))
            self.assertLess(motion(shapes), motion(naive) / 2)
        chords = progression(POP + CADENCE)
        for left, right in zip(chords, chords[1:]):
            a, b = left["pitches"], right["pitches"]
            for i, j in combinations(range(4), 2):
                if (a[i] - b[i]) * (a[j] - b[j]) > 0 and (a[j] - a[i]) % 12 in (0, 7):
                    self.assertNotEqual((a[j] - a[i]) % 12, (b[j] - b[i]) % 12)


class GrooveTests(unittest.TestCase):
    def test_bjorklund_patterns_and_rotation(self):
        for pulses, steps, expected in ((3, 8, "10010010"), (5, 8, "10110110"), (5, 16, "1001001001001000")):
            pattern = g.euclidean_pattern(pulses, steps)
            self.assertEqual(pattern, [int(c) for c in expected])
            self.assertEqual(g.euclidean_pattern(pulses, steps, 1), pattern[-1:] + pattern[:-1])
            self.assertEqual(g.euclidean_pattern(pulses, steps, -2), pattern[2:] + pattern[:2])
        self.assertEqual(g.euclidean_pattern(0, 4), [0] * 4)
        self.assertEqual(g.euclidean_pattern(4, 4), [1] * 4)
        with self.assertRaises(ValueError):
            g.euclidean_pattern(5, 4)

    def test_pockets_scale_to_ppq_and_preserve_metadata(self):
        pockets = (
            "straight",
            "mpc_16th",
            "dilla_drunk",
            "jazz_triplet",
            "funk_16th",
            "bossa_clave",
            "reggae_one_drop",
            "dnb_break",
            "trap_triplet",
            "waltz_3_4",
            "odd_5_4",
            "odd_7_8",
        )
        notes = [
            dict(id=i, pitch=p, start_tick=i * 120, velocity=1 if i % 2 else 127)
            for i, p in enumerate([36, 42, 60, 42, 38] * 4)
        ]
        original = deepcopy(notes)
        for pocket in pockets:
            with self.subTest(pocket=pocket):
                swung = g.apply_groove(notes, pocket, seed=38)
                self.assertEqual(swung, g.apply_groove(notes, pocket, seed=38))
                self.assertEqual(swung, midi.transform_notes(notes, "apply_groove", dict(groove=pocket, seed=38)))
                self.assertEqual(g.apply_groove(notes, pocket, amount=0), notes)
                self.assertIsNot(swung[0], notes[0])
                self.assertEqual([n["id"] for n in swung], list(range(len(notes))))
                self.assertTrue(all(n["start_tick"] >= 0 and 1 <= n["velocity"] <= 127 for n in swung))
        self.assertEqual(g.apply_groove(notes), original)
        self.assertGreater(g.apply_groove(notes, "dilla_drunk")[4]["start_tick"], 480)
        self.assertGreater(g.apply_groove(notes, "mpc_16th")[1]["start_tick"], 120)
        self.assertEqual(g.apply_groove(notes, "mpc_16th")[2]["start_tick"], 240)
        self.assertEqual(g.apply_groove(notes, "jazz_triplet")[2]["start_tick"], 320)
        self.assertEqual(g.apply_groove([{"start_tick": 120}], "jazz_triplet", ppq=240)[0]["start_tick"], 160)
        self.assertEqual(notes, original)

    def test_every_drummer_in_simple_compound_and_odd_meter(self):
        styles = (
            "techno",
            "house",
            "dnb",
            "dubstep",
            "trap",
            "boom_bap",
            "lofi",
            "rock",
            "metal",
            "jazz",
            "funk",
            "bossa",
            "reggae",
            "waltz",
            "orchestral_perc",
            "pop",
            "straight",
            "synthwave",
            "odd_meter",
        )
        for style in styles:
            for num, den in ((4, 4), (3, 4), (6, 8), (5, 4), (7, 8), (12, 8)):
                with self.subTest(style=style, meter=(num, den)):
                    bar = round(num * 97 * 4 / den)
                    hits = g.generate_drums(
                        8, style=style, numerator=num, denominator=den, ppq=97, start_tick=29, seed=9
                    )
                    grouped = defaultdict(list)
                    for hit in hits:
                        t = hit["start_tick"] - 29
                        self.assertTrue(0 <= t < 8 * bar)
                        self.assertTrue(1 <= hit["length_ticks"] <= 8 * bar - t)
                        self.assertTrue(1 <= hit["velocity"] <= 127)
                        grouped[t].append(hit["pitch"])
                    self.assertEqual(set(t // bar for t in grouped), set(range(8)))
                    for pitches in grouped.values():
                        self.assertLessEqual(len(pitches), 4)
                        self.assertLessEqual(len(set(pitches) - {36, 44}), 2)
                        self.assertFalse({42, 46} <= set(pitches))
                        self.assertEqual(len(pitches), len(set(pitches)))
                    self.assertTrue(any(h["pitch"] == 38 and h["velocity"] < 50 for h in hits))
                    self.assertIn(49, grouped[4 * bar])
                    fills = [
                        [
                            (t % bar, p)
                            for t, ps in grouped.items()
                            if t // bar == b
                            for p in ps
                            if p in (41, 43, 45, 48)
                        ]
                        for b in (3, 7)
                    ]
                    self.assertTrue(all(fills))
                    self.assertNotEqual(*fills)

    def test_drum_determinism_meter_and_style_signatures(self):
        hits = g.generate_drums(8, style="rock", seed=3)
        self.assertEqual(hits, g.generate_drums(8, style="rock", seed=3))
        self.assertNotEqual(hits, g.generate_drums(8, style="rock", seed=4))
        self.assertFalse(any(n["pitch"] == 49 for n in g.generate_drums(8, fill_every_bars=0)))
        for style, expected in (("techno", [0, 480, 960, 1440]), ("reggae", [960]), ("straight", [0, 960])):
            self.assertEqual(
                [n["start_tick"] for n in g.generate_drums(1, style=style) if n["pitch"] == 36], expected
            )
        for style in ("lofi", "dnb", "funk"):
            for seed in range(5):
                crashes = [n["start_tick"] for n in g.generate_drums(5, style=style, seed=seed) if n["pitch"] == 49]
                self.assertEqual(crashes, [4 * 1920])
        compound = g.generate_drums(1, style="rock", numerator=12, denominator=8)
        self.assertEqual(
            [n["start_tick"] for n in compound if n["pitch"] == 38 and n["velocity"] > 60], [720, 2160]
        )

    def test_bass_styles_inversions_and_approaches(self):
        chords = progression(CADENCE)
        for style in (
            "walking_jazz",
            "sub_808",
            "acid_303",
            "funk_slap",
            "rock_picked",
            "metal_gallop",
            "pulse",
            "pedal_drone",
            "orchestral_arco",
            "reggae_dub",
            "boom_bap",
            "dnb_reese",
        ):
            with self.subTest(style=style):
                for octave in (0, 2, 6):
                    notes = g.generate_bass(chords, style=style, scale="major", octave=octave, seed=10)
                    self.assertTrue(notes)
                    self.assertTrue(all(28 <= n["pitch"] <= 55 and n["length_ticks"] > 0 for n in notes))
                    if style != "walking_jazz":
                        for chord in chords:
                            first = next(n for n in notes if n["start_tick"] == chord["start_tick"])
                            self.assertEqual(first["pitch"] % 12, chord["bass_pitch"] % 12)
        walking = g.generate_bass(chords, style="walking_jazz", scale="major")
        self.assertEqual([n["start_tick"] for n in walking], list(range(0, 3 * 1920, 480)))
        for bar, chord in enumerate(chords):
            group = walking[bar * 4 : bar * 4 + 4]
            self.assertEqual(group[0]["pitch"] % 12, chord["root_pc"])
            self.assertEqual(abs(group[-1]["pitch"] - walking[(bar + 1) * 4 % 12]["pitch"]), 1)
            self.assertTrue(all(n["pitch"] % 12 in {p % 12 for p in chord["pitches"]} for n in group[:3]))

    def test_motif_tonal_anchors_breaths_and_development(self):
        chords = progression()
        notes = g.generate_motif(chords, scale="major", seed=42)
        self.assertEqual(notes, g.generate_motif(chords, scale="major", seed=42))
        self.assertNotEqual(
            [n["pitch"] for n in notes], [n["pitch"] for n in g.generate_motif(chords, scale="major", seed=25)]
        )
        for note in notes:
            pitch = note["pitch"] % 12
            tick = note["start_tick"]
            self.assertIn(pitch, mt.SCALES["major"])
            if tick % 480 == 0:
                chord = chords[(tick // 1920) % 4]
                self.assertIn(pitch, {p % 12 for p in chord["pitches"]})
        phrases = [
            [(n["start_tick"] % 7680, n["pitch"]) for n in notes if n["start_tick"] // 7680 == i] for i in (0, 1)
        ]
        self.assertNotEqual(*phrases)
        self.assertEqual({n["start_tick"] // 1920 for n in notes}, set(range(8)))
        self.assertLessEqual(max(abs(a["pitch"] - b["pitch"]) for a, b in zip(notes, notes[1:])), 7)
        self.assertTrue(
            any(b["start_tick"] - a["start_tick"] - a["length_ticks"] >= 240 for a, b in zip(notes, notes[1:]))
        )
        variants = {
            tuple(
                (n["pitch"], n["start_tick"])
                for n in g.generate_motif(chords, scale="major", variation=form, seed=42)
            )
            for form in ("original", "sequence", "inversion", "displacement", "fragment", "climax")
        }
        self.assertEqual(len(variants), 6)

    def test_arpeggios_and_strums(self):
        chords = progression(["I", "V"], "close", beats_per_chord=1.5)
        for pattern, expected in (
            ("up", [60, 64, 67, 60]),
            ("down", [67, 64, 60, 67]),
            ("updown", [60, 64, 67, 64]),
            ("downup", [67, 64, 60, 64]),
        ):
            arp = g.arpeggiate(chords, pattern=pattern)
            self.assertEqual([n["pitch"] for n in arp[:4]], expected)
            self.assertTrue(all(n["length_ticks"] == 102 for n in arp))
        self.assertEqual(
            g.arpeggiate(chords, pattern="random", seed=8), g.arpeggiate(chords, pattern="random", seed=8)
        )
        self.assertEqual(len(g.arpeggiate(chords, pattern="chordal", octaves=2)), 72)
        strum = g.strum_chords(chords, spread_ticks=12)
        self.assertEqual([n["start_tick"] for n in strum], [0, 12, 24, 720, 732, 744])
        self.assertEqual([n["pitch"] for n in strum], [60, 64, 67, 67, 62, 59])
        self.assertEqual([n["length_ticks"] for n in strum], [720, 708, 696] * 2)

    def test_expression_ramps(self):
        curves = set()
        for curve in ("linear", "exp", "arch", "swell", "fade"):
            events = g.cc_expression_ramp(24, 984, cc=1, curve=curve, steps=17)
            self.assertEqual(events[0], dict(cc=1, tick=24, value=64))
            self.assertEqual(events[-1], dict(cc=1, tick=984, value=64 if curve == "arch" else 112))
            self.assertEqual([e["tick"] for e in events], list(range(24, 985, 60)))
            self.assertTrue(all(64 <= e["value"] <= 112 for e in events))
            curves.add(tuple(e["value"] for e in events))
        self.assertEqual(len(curves), 5)


class MidiToolsTests(unittest.TestCase):
    def test_transform_ids_clip_bounds_and_simultaneous_onsets(self):
        notes = [
            dict(clip_id=clip, channel=ch, id=i, start_tick=tick, pitch=pitch, length_ticks=80)
            for i, (clip, ch, tick, pitch) in enumerate(
                [
                    ("a", 1, 0, 67),
                    ("a", 1, 480, 67),
                    ("a", 1, 0, 60),
                    ("a", 1, 480, 60),
                    ("a", 2, 60, 60),
                    ("b", 1, 90, 60),
                    ("a", 1, 1200, 55),
                ]
            )
        ]
        original = deepcopy(notes)
        bounds = {"a": (0, 1240), "b": (0, 120)}
        legato = midi.transform_notes(notes, "legato", dict(gap_ticks=10, max_length_ticks=500), clip_bounds=bounds)
        self.assertEqual([n["length_ticks"] for n in legato], [470, 500, 470, 500, 80, 30, 40])
        strum = midi.transform_notes(notes, "strum", dict(spread_ticks=15, pattern="down_up"))
        self.assertEqual([n["start_tick"] for n in strum], [15, 480, 0, 495, 60, 90, 1200])
        self.assertEqual([n["length_ticks"] for n in strum], [65, 80, 80, 65, 80, 80, 80])
        self.assertEqual([n["id"] for n in strum], list(range(len(notes))))
        clipped = midi.transform_notes(notes, "apply_groove", dict(groove="mpc_16th"), clip_bounds=bounds)
        self.assertEqual(clipped[5]["start_tick"], 119)
        self.assertEqual(notes, original)

    def test_legacy_transforms_and_pads(self):
        note = dict(pitch=61, velocity=64, start_tick=119, length_ticks=180, id="old")
        for action, params, fields in (
            ("quantize", {}, dict(start_tick=0)),
            ("humanize", dict(timing_ticks=0, velocity_range=0), {}),
            ("scale_snap", {}, dict(pitch=60)),
            ("transpose", dict(semitones=4), dict(pitch=65)),
            ("velocity_curve", dict(min_velocity=1, max_velocity=127), {}),
        ):
            result = midi.transform_notes([note], action, params)
            self.assertEqual(result, [{**note, **fields}])
            self.assertIsNot(result[0], note)
        pads = midi.build_default_drum_pads([dict(role="hats", id="hat-sample")])
        self.assertEqual([p["note"] for p in pads], list(range(36, 52)))
        self.assertEqual(midi.validate_sampler_pad(pads[6])["audio_ref_id"], "hat-sample")
        self.assertEqual(midi.normalize_sampler_pads({"36": {"name": "Kick"}}), [dict(note=36, name="Kick")])
        with self.assertRaises(midi.MidiToolsError):
            midi.normalize_sampler_pads([pads[0], pads[0]])

    def test_generation_dispatch_and_legacy_chord_input(self):
        params = dict(root="C", scale="major", numerals=list(CADENCE), voicing="satb", start_tick=100)
        rendered = midi.generate_midi("generate_chords", params)
        self.assertEqual(set(rendered), {"notes", "cc_events", "chords"})
        chords = rendered["chords"]
        self.assertEqual(chords, progression(CADENCE, start_tick=100))
        self.assertEqual(len(rendered["notes"]), 12)
        for action, args, expected in (
            ("generate_drums", dict(bars=2, style="house"), g.generate_drums(2, style="house")),
            ("generate_bass", dict(chords=chords, scale="major"), g.generate_bass(chords, scale="major")),
            ("generate_motif", dict(chords=chords, scale="major"), g.generate_motif(chords, scale="major")),
            ("arpeggiate", dict(chords=chords, pattern="downup"), g.arpeggiate(chords, pattern="downup")),
            ("cc_ramp", dict(start_tick=3, end_tick=777), g.cc_expression_ramp(3, 777)),
        ):
            with self.subTest(action=action):
                original = deepcopy(args)
                r = midi.generate_midi(action, args)
                self.assertEqual(set(r), set(rendered))
                self.assertEqual(r["cc_events" if action == "cc_ramp" else "notes"], expected)
                self.assertEqual(args, original)
        legacy = mt.generate_progression(dict(root="A", preset="cinematic_i_VI_III_VII"))["chords"]
        self.assertEqual(midi.generate_midi("arpeggiate", {"chords": legacy})["notes"], g.arpeggiate(legacy))
        self.assertEqual(midi.generate_midi("generate_bass", params)["chords"], chords)

    def test_bad_fields_even_on_empty_transforms(self):
        for action, params in (
            ("apply_groove", dict(amount=float("nan"))),
            ("apply_groove", dict(groove="invalid")),
            ("strum", dict(spread_ticks=-1)),
            ("legato", dict(max_length_ticks=0)),
            ("strum", dict(seed=True)),
            ("legato", dict(gap_ticks=1.25)),
        ):
            with self.assertRaises(midi.MidiToolsError):
                midi.transform_notes([], action, params)
        for action, params in (
            ("generate_chords", {"scale": "invalid"}),
            ("generate_chords", {"numerals": ["V//V"]}),
            ("generate_chords", {"velocity": True}),
            ("generate_bass", {"chords": [None]}),
            ("generate_bass", {"style": "invalid"}),
            ("generate_drums", {"intensity": float("inf")}),
            ("generate_drums", {"denominator": 0}),
            ("generate_drums", {"bars": -1}),
            ("generate_motif", {"style": "invalid"}),
            ("generate_motif", {"density": 1.1}),
            ("generate_motif", {"variation": "invalid"}),
            ("arpeggiate", {"chords": []}),
            ("arpeggiate", {"rate_ticks": 0}),
            ("arpeggiate", {"chords": [dict(pitches=[60], start_tick=0, length_ticks=2**60)]}),
            ("cc_ramp", {"cc": 128}),
            ("cc_ramp", {"start_tick": 8, "end_tick": 8}),
            ("other", {}),
        ):
            with self.subTest(action=action, params=params), self.assertRaises(midi.MidiToolsError) as caught:
                midi.generate_midi(action, params)
            self.assertEqual(caught.exception.code, "daw.bad_field")


if __name__ == "__main__":
    unittest.main()
