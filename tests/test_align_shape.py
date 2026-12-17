import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import align_shape as sh  # noqa: E402


def pts(n=500, step=5000, base=0.0, ratio=1.0, jumps=(), noise=0.15, seed=1):
    """(nominal ms, offset ms) for cues every `step` ms, as the aligner would see them."""
    rnd = random.Random(seed)
    out = []
    for k in range(n):
        x = k * step
        t = x / 1000
        spoken = t * ratio + base + sum(d for at, d in jumps if t >= at)
        out.append((x, int(round((spoken - t) * 1000 + rnd.gauss(0, noise) * 1000))))
    return out


class Match(unittest.TestCase):
    def test_25_to_23976_is_in_the_direction_the_page_applies(self):
        # sync.html fpsFactor: f = from / to, applied as a multiplication of every time
        self.assertEqual(sh.match_fps(25 / 23.976)[0], (25, 23.976))
        self.assertEqual(sh.match_fps(23.976 / 25)[0], (23.976, 25))
        van, naar = sh.match_fps(1.042708)[0]
        self.assertAlmostEqual(van / naar, 1.042708, delta=1e-4)

    def test_24_to_23976_is_recognised(self):
        self.assertIn((24, 23.976), sh.match_fps(24 / 23.976))

    def test_the_video_rate_picks_between_equal_ratios(self):
        self.assertEqual(sh.match_fps(1.001, prefer_to=59.94)[0], (60, 59.94))
        self.assertEqual(sh.match_fps(1.001, prefer_to=23.976)[0], (24, 23.976))

    def test_30_to_2997_has_the_ratio_of_24_to_23976(self):
        # the same 1.001, so the same pairs; the video's frame rate decides which one the page shows
        self.assertIn((30, 29.97), sh.match_fps(30 / 29.97))
        self.assertEqual(sh.match_fps(30 / 29.97, prefer_to=29.97)[0], (30, 29.97))

    def test_a_ratio_under_the_limit_is_not_proposed(self):
        self.assertEqual(sh.match_fps(1.0005), [])
        self.assertEqual(sh.match_fps(1.0), [])

    def test_25_to_24_and_25_to_23976_are_different(self):
        self.assertEqual(sh.match_fps(25 / 24)[0], (25, 24))
        self.assertNotIn((25, 23.976), sh.match_fps(25 / 24))

    def test_no_fit(self):
        self.assertEqual(sh.match_fps(1.02), [])


class Shape(unittest.TestCase):
    def test_a_clean_subtitle_has_one_segment_and_no_rate_change(self):
        s = sh.shape_of(pts(base=5.0))
        self.assertEqual(len(s["segments"]), 1)
        self.assertEqual(s["jumps"], [])
        self.assertIsNone(s["fps_from"])
        self.assertAlmostEqual(s["rate"], 1.0, delta=2e-4)

    def test_a_jump_without_drift_gives_a_segment_but_no_rate(self):
        s = sh.shape_of(pts(base=5.0, jumps=[(1200, 180)]))
        self.assertEqual(len(s["segments"]), 2)
        self.assertEqual(len(s["jumps"]), 1)
        self.assertAlmostEqual(s["jumps"][0]["delta_ms"], 180_000, delta=500)
        self.assertAlmostEqual(s["jumps"][0]["at_ms"], 1_200_000, delta=5000)
        self.assertIsNone(s["fps_from"])

    def test_a_drift_gives_the_frame_rate(self):
        s = sh.shape_of(pts(ratio=25 / 23.976))
        self.assertEqual((s["fps_from"], s["fps_to"]), (25, 23.976))
        self.assertEqual(len(s["segments"]), 1)
        self.assertGreater(s["drift_ms"], 100_000)

    def test_a_jump_plus_a_drift_gives_both(self):
        s = sh.shape_of(pts(ratio=25 / 23.976, jumps=[(1500, 150)]))
        self.assertEqual(len(s["jumps"]), 1)
        self.assertEqual((s["fps_from"], s["fps_to"]), (25, 23.976))

    def test_the_size_of_a_jump_is_not_biased_by_the_drift(self):
        # the speech sits 150 s later after the cut, on top of a 4 % drift
        s = sh.shape_of(pts(ratio=23.976 / 25, jumps=[(1500, 150)]))
        self.assertEqual(len(s["jumps"]), 1)
        self.assertAlmostEqual(s["jumps"][0]["delta_ms"], 150_000, delta=3000)

    def test_too_few_cues_claim_no_rate(self):
        s = sh.shape_of(pts(n=20, ratio=25 / 23.976))
        self.assertIsNone(s["rate"])
        self.assertIsNone(s["fps_from"])

    def test_a_few_wrong_cues_do_not_make_a_jump_or_tilt_the_rate(self):
        p = pts(ratio=25 / 23.976)
        p[100] = (p[100][0], p[100][1] + 40_000)          # one cue pinned in the wrong audio
        p[300] = (p[300][0], p[300][1] - 60_000)
        s = sh.shape_of(p)
        self.assertEqual((s["fps_from"], s["fps_to"]), (25, 23.976))

    def test_sparse_stretch_in_a_drifting_subtitle_is_not_a_jump(self):
        p = [q for q in pts(ratio=25 / 23.976) if not 800_000 < q[0] < 1_100_000]    # 5 minutes without cues
        self.assertEqual(len(sh.segments(p)), 1)

    def test_a_real_subtitle_drifts_a_little_by_itself_and_is_still_recognised(self):
        # measured: a correct subtitle on the test episode has its own drift of 0.3 %
        s = sh.shape_of(pts(ratio=(23.976 / 25) * 1.0028))
        self.assertEqual((s["fps_from"], s["fps_to"]), (23.976, 25))

    def test_the_natural_drift_alone_proposes_nothing(self):
        for r in (1.0028, 1.006, 0.995):
            self.assertIsNone(sh.shape_of(pts(ratio=r))["fps_from"], r)

    def test_cues_pinned_in_the_wrong_audio_are_not_a_list_of_jumps(self):
        rnd = random.Random(3)
        p = [(k * 4000, int(rnd.uniform(-90, 90) * 1000)) for k in range(500)]      # a subtitle of another episode
        s = sh.shape_of(p)
        self.assertEqual(s["jumps"], [])
        self.assertTrue(s["chaotic"])
        self.assertIsNone(s["fps_from"])

    def test_a_stray_cue_is_not_a_segment(self):
        p = pts(base=5.0)
        p[200] = (p[200][0], p[200][1] + 60_000)
        s = sh.shape_of(p)
        self.assertEqual((len(s["segments"]), s["jumps"]), (1, []))

    def test_empty(self):
        self.assertEqual(sh.segments([]), [])
        self.assertIsNone(sh.estimate_rate([]))


if __name__ == "__main__":
    unittest.main()
