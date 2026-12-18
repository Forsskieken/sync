#!/usr/bin/env python3
"""The parts of align_transcribe that need neither torch nor a model: the transcript cache, the
environment of the transcription process, and the grouping of the refinement."""
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import align_transcribe as at  # noqa: E402

SHA = "a" * 64


class Cache(unittest.TestCase):
    def test_name_is_built_from_the_hash_and_fixed_words(self):
        self.assertEqual(at.cache_file(Path("/c"), SHA, "small.en", True).name, f"{SHA}.small.en.refine.words.json")
        self.assertEqual(at.cache_file(Path("/c"), SHA, "large-v3-turbo", False).name, f"{SHA}.large-v3-turbo.plain.words.json")

    def test_saved_with_mode_600_and_read_back(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "x.words.json"
            words = [("Hello,", 1.0, 1.4, 0.9), ("world.", 1.4, 1.9, 0.8)]
            at.save_words(f, words, "small.en", True)
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
            self.assertEqual(at.load_words(f), words)
            self.assertEqual([p.name for p in Path(t).iterdir()], ["x.words.json"])      # no part file left

    def test_a_missing_or_damaged_cache_is_recomputed_not_trusted(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "x.words.json"
            self.assertIsNone(at.load_words(f))
            for junk in ("not json", '{"format": 99, "words": []}', '{"format": 1, "words": [["a", "x", 1, 1]]}',
                         '{"format": 1}', '{"format": 1, "words": [[1]]}'):
                f.write_text(junk)
                self.assertIsNone(at.load_words(f), junk)


class Environment(unittest.TestCase):
    def test_cuda12_libraries_go_in_front_of_the_library_path(self):
        with tempfile.TemporaryDirectory() as t:
            for lib in ("cublas", "cudnn"):
                (Path(t) / "nvidia" / lib / "lib").mkdir(parents=True)
            old = os.environ.get("LD_LIBRARY_PATH")
            os.environ["LD_LIBRARY_PATH"] = "/already/there"
            try:
                path = at.cuda12_env(Path(t))["LD_LIBRARY_PATH"].split(os.pathsep)
            finally:
                if old is None:
                    del os.environ["LD_LIBRARY_PATH"]
                else:
                    os.environ["LD_LIBRARY_PATH"] = old
            self.assertEqual(path[-1], "/already/there")
            self.assertEqual(sorted(Path(p).parent.name for p in path[:-1]), ["cublas", "cudnn"])

    def test_without_the_directory_nothing_is_added(self):
        self.assertEqual(at.cuda12_env(Path("/nonexistent")).get("LD_LIBRARY_PATH"), os.environ.get("LD_LIBRARY_PATH"))

    def test_a_failing_transcription_process_is_an_error_that_says_so(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / "a.flac").write_bytes(b"fLaC")
            with self.assertRaisesRegex(RuntimeError, "transcription process failed"):
                at.run_transcription(t / "a.flac", t / "no-models", "small.en", "cpu", 1, t / "out.json", t, lambda s: None)
            self.assertFalse((t / "out.json").exists())


class FakeRefiner:
    """Puts every piece 0.1 s long, starting 0.05 s after the start of the window: easy to predict."""
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def align(self, pcm, start_s, end_s, pieces):
        self.calls.append((start_s, end_s, list(pieces)))
        if self.fail:
            return None
        return [(start_s + 0.05 + 0.1 * n, start_s + 0.15 + 0.1 * n) for n in range(len(pieces))]


class Refinement(unittest.TestCase):
    WORDS = [("Hello,", 10.0, 10.3, 0.9), ("there.", 10.3, 10.7, 0.9),      # one run
             ("Nineteen", 20.0, 20.5, 0.9), ("eighty-four", 20.5, 21.2, 0.9)]  # another one, 9 s later

    def test_words_that_follow_each_other_are_one_window_with_a_margin(self):
        r = FakeRefiner()
        out, done, kept = at.refine_words(r, None, self.WORDS, lambda a, b: None)
        self.assertEqual((done, kept), (2, 0))
        self.assertEqual(r.calls[0], (9.5, 11.2, ["hello", "there"]))
        self.assertEqual(r.calls[1][2], ["nineteen", "eighty", "four"])         # a hyphen is two pieces
        self.assertAlmostEqual(out[0][1], 9.55)
        self.assertAlmostEqual(out[1][1], 9.65)
        # a written word of two pieces gets the span of both
        self.assertAlmostEqual(out[3][1], 19.5 + 0.05 + 0.1)
        self.assertAlmostEqual(out[3][2], 19.5 + 0.15 + 0.2)
        self.assertEqual(out[3][0], "eighty-four")            # the text is untouched

    def test_a_segment_that_cannot_be_aligned_keeps_whispers_times(self):
        out, done, kept = at.refine_words(FakeRefiner(fail=True), None, self.WORDS, lambda a, b: None)
        self.assertEqual((done, kept), (0, 2))
        self.assertEqual(out, self.WORDS)

    def test_progress_is_reported_per_window(self):
        seen = []
        at.refine_words(FakeRefiner(), None, self.WORDS, lambda a, b: seen.append((a, b)))
        self.assertEqual(seen, [(1, 2), (2, 2)])

    def test_a_very_long_stretch_is_cut_into_windows_of_at_most_28_seconds(self):
        words = [("word" + "abcdefghij"[n % 10] * 2, n * 0.5, n * 0.5 + 0.4, 0.9) for n in range(120)]       # 60 s without a pause
        r = FakeRefiner()
        at.refine_words(r, None, words, lambda a, b: None)
        self.assertGreater(len(r.calls), 2)
        self.assertTrue(all(end - start <= 28.0 + 1.0 + 0.5 for start, end, _ in r.calls))


if __name__ == "__main__":
    unittest.main()
