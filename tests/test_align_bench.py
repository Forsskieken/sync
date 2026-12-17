#!/usr/bin/env python3
"""Tests for the pure parts of tools/align_bench.py (no torch, no audio).

Run:  python3 -m unittest discover -s tests -v
All cue text below is made up.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import align_bench as ab  # noqa: E402


def cue(i, start, end, text):
    return ab.make_cue(i, start, end, text)


class CueText(unittest.TestCase):
    def test_advert_and_music_are_not_speech(self):
        self.assertEqual(cue(1, 0, 1000, '<font color="#ff0">www.example.net</font>').kind, "url")
        self.assertEqual(cue(2, 0, 1000, "♪ la la ♪").kind, "music")
        self.assertEqual(cue(3, 0, 1000, "# la la").kind, "music")
        self.assertEqual(cue(4, 0, 1000, "[door slams]").kind, "empty")
        self.assertEqual(cue(5, 0, 1000, "<i></i>").kind, "empty")

    def test_speech_is_kept(self):
        c = cue(1, 0, 1000, "<i>Don't go -</i>\n- Why not?")
        self.assertIsNone(c.kind)
        self.assertEqual(c.words, ["don't", "go", "why", "not"])

    def test_description_inside_speech_is_dropped(self):
        c = cue(1, 0, 1000, "Well (laughs) fine.")
        self.assertEqual(c.words, ["well", "fine"])

    def test_digits_flagged(self):
        c = cue(1, 0, 1000, "10 after 4:00.")
        self.assertTrue(c.has_digits)
        self.assertIsNone(c.kind)


class Plausible(unittest.TestCase):
    def test_far_from_nominal_is_unsure(self):
        c = cue(1, 10000, 12000, "Take your brother outside now")
        r = ab.plausible(c, ab.Result("ok", 40.0, 42.0), 0, 15)
        self.assertEqual(r.status, "onzeker")

    def test_absurd_duration_is_unsure(self):
        c = cue(1, 10000, 12000, "Take your brother outside now")
        self.assertEqual(ab.plausible(c, ab.Result("ok", 10.0, 10.1), 0, 15).status, "onzeker")
        self.assertEqual(ab.plausible(c, ab.Result("ok", 10.0, 30.0), 0, 15).status, "onzeker")

    def test_good_result_passes_and_shift_is_honoured(self):
        c = cue(1, 10000, 12000, "Take your brother outside now")
        self.assertEqual(ab.plausible(c, ab.Result("ok", 10.2, 12.0), 0, 15).status, "ok")
        self.assertEqual(ab.plausible(c, ab.Result("ok", 40.2, 42.0), 30000, 15).status, "ok")


class Fragments(unittest.TestCase):
    def make(self):
        cues, t = [cue(1, 0, 1000, "www.example.net")], 5000
        for i in range(2, 200):
            fast = 60 <= i < 100
            dur = 700 if fast else 3000
            cues.append(cue(i, t, t + dur, f"word number {i}"))
            t += dur + (100 if fast else 1500)
        return cues

    def test_three_disjoint_runs_with_the_expected_character(self):
        cues = self.make()
        a, b, c = ab.pick_fragments(cues, 28)
        self.assertEqual((a["name"], b["name"], c["name"]), ("a", "b", "c"))
        self.assertLessEqual(c["first_cue"], 1)
        self.assertTrue(60 <= a["first_cue"] and a["last_cue"] < 100)
        self.assertGreater(b["median_cue_ms"], a["median_cue_ms"])
        spans = sorted((f["first_cue"], f["last_cue"]) for f in (a, b, c))
        for (_, e1), (s2, _) in zip(spans, spans[1:]):
            self.assertLess(e1, s2)


class DevicePrecision(unittest.TestCase):
    def test_cpu_is_unchanged(self):
        self.assertEqual(ab.pick_precision("cpu"), dict(ctc="float32", cohere="float32", whisper="int8"))

    def test_cuda_uses_half_precision(self):
        p = ab.pick_precision("cuda")
        self.assertEqual((p["ctc"], p["cohere"], p["whisper"]), ("float16", "bfloat16", "float16"))
        self.assertEqual(ab.pick_precision("cuda", "int8_float16")["whisper"], "int8_float16")

    def test_nonsense_is_refused(self):
        for dev, wc in (("tpu", None), ("cpu", "float16"), ("cuda", "int8")):
            with self.assertRaises(SystemExit):
                ab.pick_precision(dev, wc)


class Compare(unittest.TestCase):
    @staticmethod
    def row(status, s, e):
        return dict(status=status, spoken_start_ms=s, spoken_end_ms=e)

    def test_differences_and_status_flips(self):
        a = {1: self.row("ok", "1000", "2000"), 2: self.row("ok", "3000", "4000"),
             3: self.row("ok", "5000", "6000"), 4: self.row("niet_gevonden", "", "")}
        b = {1: self.row("ok", "1010", "2000"), 2: self.row("ok", "3100", "4020"),
             3: self.row("onzeker", "5000", "6000"), 4: self.row("niet_gevonden", "", "")}
        r = ab.compare_rows(a, b)
        self.assertEqual((r["compared"], r["status_differs"]), (3, 1))
        self.assertEqual(r["start"]["over_limit"], 1)      # only cue 2 (100 ms)
        self.assertEqual(r["start"]["median_ms"], 10)
        self.assertEqual(r["end"]["max_ms"], 20)


class Labels(unittest.TestCase):
    def test_audacity_format(self):
        cues = [cue(1, 1000, 2000, "Hello there"), cue(2, 2500, 3500, "www.example.net"),
                cue(3, 4000, 5000, "Odd one")]
        rows = {1: dict(status="ok", spoken_start_ms="1250", spoken_end_ms="1900"),
                2: dict(status="niet_gesproken", spoken_start_ms="", spoken_end_ms=""),
                3: dict(status="niet_gevonden", spoken_start_ms="", spoken_end_ms="")}
        frag = dict(first_cue=1, last_cue=3)
        self.assertEqual(ab.label_lines(cues, rows, frag),
                         ["1.250\t1.900\t1", "2.500\t3.500\t2 NIET", "4.000\t5.000\t3"])

    def test_only_cues_of_the_fragment(self):
        cues = [cue(1, 0, 1000, "One"), cue(2, 1000, 2000, "Two")]
        self.assertEqual(len(ab.label_lines(cues, {}, dict(first_cue=2, last_cue=2))), 1)


if __name__ == "__main__":
    unittest.main()
