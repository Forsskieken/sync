import tempfile, unittest
from pathlib import Path
import subs

SRT = "1\n00:00:01,000 --> 00:00:02,000\nhi\n"


class SubDirs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_film_with_flat_subs_folder(self):
        v = self.d / "Film.1989.mp4"; v.write_bytes(b"x")
        (self.d / "Subs").mkdir()
        s = self.d / "Subs" / "2_English.srt"; s.write_text(SRT)
        self.assertEqual(subs.find_srts(v), [])
        found = subs.find_srts(v, include_sub_dirs=True)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["language"], "eng")
        self.assertEqual((found[0]["role"], found[0]["key"]), ("original", "eng|0|0"))
        self.assertNotIn("adopt_to", found[0])
        self.assertEqual(subs.adopt_target(s), self.d / "Film.1989.en.srt")

    def test_series_with_per_episode_folder(self):
        v = self.d / "Show.S01E01.mkv"; v.write_bytes(b"x")
        (self.d / "Show.S01E02.mkv").write_bytes(b"x")
        (self.d / "Subs" / "Show.S01E01").mkdir(parents=True)
        s = self.d / "Subs" / "Show.S01E01" / "3_Dutch.srt"; s.write_text(SRT)
        found = subs.find_srts(v, include_sub_dirs=True)
        self.assertEqual([f["key"] for f in found], ["nld|0|0"])

    def test_flat_subs_folder_with_two_videos_is_ambiguous(self):
        for n in ("A.mkv", "B.mkv"):
            (self.d / n).write_bytes(b"x")
        (self.d / "Subs").mkdir()
        (self.d / "Subs" / "2_English.srt").write_text(SRT)
        self.assertEqual(subs.find_srts(self.d / "A.mkv", include_sub_dirs=True), [])

    def test_no_language_in_name_is_skipped(self):
        v = self.d / "F.mp4"; v.write_bytes(b"x")
        (self.d / "Subs").mkdir()
        (self.d / "Subs" / "2_Track.srt").write_text(SRT)
        self.assertEqual(subs.find_srts(v, include_sub_dirs=True), [])


if __name__ == "__main__":
    unittest.main()
