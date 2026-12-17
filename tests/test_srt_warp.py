import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import srt_warp  # noqa: E402


def cues(n=1200, step=3000):
    return [{"start": k * step, "end": k * step + 2000, "text": f"line {k}"} for k in range(n)]


class Warp(unittest.TestCase):
    def test_jump_moves_only_cues_from_the_cut(self):
        out, _ = srt_warp.warp(cues(), jumps=[(600, 120)])
        for a, b in zip(cues(), out):
            moved = b["start"] - a["start"]
            self.assertEqual(moved, 120_000 if a["start"] >= 600_000 else 0, a)

    def test_ratio_stretches_an_hour(self):
        out, _ = srt_warp.warp([{"start": 3_600_000, "end": 3_601_000, "text": "x"}], ratio=1.042708)
        self.assertAlmostEqual(out[0]["start"] / 1000, 3753.75, delta=0.01)

    def test_negative_jump_drops_the_overlapping_stretch(self):
        out, truth = srt_warp.warp(cues(), jumps=[(900, -120)])
        starts = [b["start"] for b in out]
        self.assertEqual(starts, sorted(starts))
        self.assertEqual(len(set(starts)), len(starts))
        self.assertTrue(all(not (780_000 <= a < 900_000) for a, _ in truth))
        self.assertEqual(len(cues()) - len(out), 40)

    def test_two_jumps_add_up(self):
        out, truth = srt_warp.warp(cues(), jumps=[(900, -120), (1800, 240)])
        a, b = truth[-1]
        self.assertEqual(b - a, 120_000)

    def test_refuses_to_overwrite_its_input(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.srt"
            p.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n")
            link = Path(d) / "link.srt"
            link.symlink_to(p)
            with self.assertRaises(SystemExit):
                srt_warp.main([str(p), str(link), "--offset", "1"])
            self.assertIn("hi", p.read_text())

    def test_refuses_truth_equal_to_input_or_output(self):
        with tempfile.TemporaryDirectory() as d:
            p, out = Path(d) / "a.srt", Path(d) / "b.srt"
            p.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n")
            link = Path(d) / "link.json"
            link.symlink_to(p)
            for truth in (p, link, out):
                with self.assertRaises(SystemExit):
                    srt_warp.main([str(p), str(out), "--offset", "1", "--truth", str(truth)])
            self.assertIn("hi", p.read_text())

    def test_roundtrip_through_files(self):
        with tempfile.TemporaryDirectory() as d:
            src, dst, tr = Path(d) / "a.srt", Path(d) / "b.srt", Path(d) / "t.json"
            src.write_text("1\n00:10:00,000 --> 00:10:02,000\nhi\n\n2\n00:00:01,000 --> 00:00:02,000\nyo\n")
            self.assertEqual(srt_warp.main([str(src), str(dst), "--jump", "600:120", "--truth", str(tr)]), 0)
            self.assertIn("00:12:00,000 --> 00:12:02,000", dst.read_text())
            self.assertTrue(tr.is_file())


if __name__ == "__main__":
    unittest.main()
