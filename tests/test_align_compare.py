#!/usr/bin/env python3
"""tools/align_compare.py: pairing by text, islands, stability."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import align_compare as ac  # noqa: E402


class Islands(unittest.TestCase):
    def test_good_wrong_good_is_an_island(self):
        self.assertEqual(ac.islands([5, 5, 5, 11, 11, 5, 5]), [(3, 4)])

    def test_a_jump_is_not_an_island(self):
        self.assertEqual(ac.islands([5, 5, 5, 11, 11, 11, 11]), [])

    def test_a_long_stretch_is_not_an_island(self):
        self.assertEqual(ac.islands([5] + [12] * 21 + [5]), [])
        self.assertEqual(ac.islands([5] + [12] * 20 + [5]), [(1, 20)])

    def test_small_differences_and_missing_cues_are_ignored(self):
        self.assertEqual(ac.islands([5, 5.8, None, 6.5, 5.2, 4.9]), [])
        self.assertEqual(ac.islands([5, None, 11, None, 5]), [(2, 2)])

    def test_several_islands(self):
        self.assertEqual(ac.islands([5, 9, 5, 5, 0, 0, 5, 5]), [(1, 1), (4, 5)])


def write_run(path, texts, spoken, status=None, keys=True):
    """spoken: the spoken start of every cue in seconds, absolute (the same audio in both runs)."""
    cues = [{"i": n, "start": 1000 * n, "status": (status or {}).get(n, "ok"),
             "spoken_start": int(spoken[n] * 1000), "spoken_end": int(spoken[n] * 1000) + 900}
            for n in range(len(texts))]
    d = {"wall_s": 10.0, "final": {"done": True, "run_s": 9.0, "model_calls": 7}, "cues": cues}
    if keys:
        d["keys"] = [ac.text_key(t) for t in texts]
    Path(path).write_text(json.dumps(d))


class Compare(unittest.TestCase):
    def test_cues_are_paired_by_text_not_by_number(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            # the second subtitle has an advertisement cue in front: every number is one off
            write_run(t / "a.json", ["Hello.", "What?", "Goodbye."], [5, 6, 7])
            write_run(t / "b.json", ["www.ad.net", "Hello.", "What?", "Goodbye."], [0.5, 5.2, 6.0, 11.0])
            a, b = ac.load(str(t / "a.json"), None), ac.load(str(t / "b.json"), None)
            diffs = sorted(abs(x["spoken_start"] - y["spoken_start"]) / 1000 for x, y in ac.pair(a, b))
            self.assertEqual(len(diffs), 3)
            self.assertEqual([round(d, 1) for d in diffs], [0.0, 0.2, 4.0])

    def test_repeated_text_is_paired_in_order(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            write_run(t / "a.json", ["What?", "Yes.", "What?"], [1, 2, 3])
            write_run(t / "b.json", ["What?", "Yes.", "What?"], [1, 2, 7])
            a, b = ac.load(str(t / "a.json"), None), ac.load(str(t / "b.json"), None)
            self.assertEqual([round((y["spoken_start"] - x["spoken_start"]) / 1000, 1) for x, y in ac.pair(a, b)], [0, 0, 4.0])

    def test_a_run_without_keys_needs_its_srt(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            write_run(t / "a.json", ["Hello.", "Bye."], [1, 1], keys=False)
            with self.assertRaises(SystemExit):
                ac.load(str(t / "a.json"), None)
            (t / "a.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHello.\n\n2\n00:00:01,000 --> 00:00:02,000\nBye.\n")
            self.assertEqual(len(ac.load(str(t / "a.json"), str(t / "a.srt"))["by_key"]), 2)
            (t / "b.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHello.\n")
            with self.assertRaises(SystemExit):
                ac.load(str(t / "a.json"), str(t / "b.srt"))


if __name__ == "__main__":
    unittest.main()
