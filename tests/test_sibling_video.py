import tempfile, unittest
from pathlib import Path
import app


class SiblingVideo(unittest.TestCase):
    def test_finds_the_one_video_the_srt_name_starts_with(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "Show - S01E19 - Prov.mkv").write_bytes(b"x")
            (d / "Show - S01E18 - Other.mkv").write_bytes(b"x")
            srt = d / "Show - S01E19 - Prov.- 1x19 - Wicked.en.srt"
            srt.write_text("")
            self.assertEqual(app._sibling_video(srt).name, "Show - S01E19 - Prov.mkv")

    def test_none_without_match(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "Other.mkv").write_bytes(b"x")
            srt = d / "Show.en.srt"
            srt.write_text("")
            self.assertIsNone(app._sibling_video(srt))


if __name__ == "__main__":
    unittest.main()
