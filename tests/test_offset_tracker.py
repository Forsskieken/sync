"""OffsetTracker: a straight line through the good cues instead of a median."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import align_core as core  # noqa: E402
from fake_engine import FakeEngine  # noqa: E402

RATIO = 1.042708          # 25 fps subtitle on 23.976 fps video


def drift_cues():
    """40 minutes of cues; between 10:00 and 20:00 only ten sparse ones (one a
    minute), the rest dense. The ten are unsure because their audio is missing."""
    cues, missing = [], set()
    t, n = 0, 0
    while t < 2400_000:
        dense = not 600_000 <= t < 1200_000
        cues.append(core.make_cue(n, t, t + 2500, f"some spoken words number {n % 7}"))
        if not dense:
            missing.add(n)
        t += 4000 if dense else 60_000
        n += 1
    return cues, missing


def run(cues, missing, ratio, **kw):
    got = {}
    eng = FakeEngine(lambda c: None if c.i in missing else c.start / 1000 * ratio)
    core.run_alignment(cues, 0, 25.0, 4000.0, eng, lambda i, r: got.update({i: r}), **kw)
    return got, eng


class Tracker(unittest.TestCase):
    def test_constant_offset_is_a_median_as_before(self):
        t = core.OffsetTracker()
        for k in range(10):
            t.add(k * 4000, 5000 + (300 if k == 4 else 0))     # one outlier
        self.assertEqual(t.predict(50_000), 5000)

    def test_a_line_is_followed_over_a_gap(self):
        t = core.OffsetTracker()
        for k in range(12):
            t.add(k * 6000, int(k * 6000 * 0.0427))
        self.assertAlmostEqual(t.predict(700_000), 700_000 * 0.0427, delta=300)

    def test_a_slope_above_5_percent_falls_back_to_the_median(self):
        t = core.OffsetTracker()
        for k in range(12):
            t.add(k * 6000, int(k * 6000 * 0.2))
        # the median of the last five offsets (about 50 s), not the line's 140 s
        self.assertLess(t.predict(700_000), 60_000)

    def test_reset_forgets_the_points_but_keeps_a_long_slope(self):
        t = core.OffsetTracker()
        for k in range(12):
            t.add(k * 30_000, int(k * 30_000 * 0.0427))
        t.reset(1_000_000, 200_000)
        self.assertEqual(len(t.points), 1)
        self.assertAlmostEqual(t.predict(1_100_000), 200_000 + 100_000 * 0.0427, delta=300)

    def test_a_short_slope_is_not_kept(self):
        t = core.OffsetTracker()
        for k in range(12):
            t.add(k * 5000, int(k * 5000 * 0.0427))      # 55 s only
        t.reset(1_000_000, 200_000)
        self.assertEqual(t.predict(1_100_000), 200_000)


class Drift(unittest.TestCase):
    def test_frame_rate_drift_over_a_gap_of_ten_unsure_cues(self):
        cues, missing = drift_cues()
        got, _ = run(cues, missing, RATIO)
        wanted = [c for c in cues if c.i not in missing]
        ok = sum(1 for c in wanted if got[c.i].status == "ok")
        self.assertGreaterEqual(ok / len(wanted), 0.95, f"{ok} of {len(wanted)} ok")


if __name__ == "__main__":
    unittest.main()
