"""Jump search in run_alignment, with the fake engine that knows the truth."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import align_core as core  # noqa: E402
from align_core import Result  # noqa: E402
from fake_engine import FakeEngine  # noqa: E402

N = 600                      # 40 minutes at one cue per 4 s


def cues_of(n=N):
    return [core.make_cue(k, k * 4000, k * 4000 + 2500, f"this line has plenty of words {k}") for k in range(n)]


def truth_fn(base_s=5.0, jumps=(), ratio=1.0, missing=()):
    """True start of a cue: nominal * ratio + base + every jump at or before it."""
    def f(c):
        if c.i in missing:
            return None
        t = c.start / 1000
        return t * ratio + base_s + sum(d for at, d in jumps if t >= at)
    return f


def run(truth, cues=None, from_ms=0, jump_search_s=300, **kw):
    cues = cues or cues_of()
    got, stats = {}, {}
    eng = FakeEngine(truth, rogue=kw.pop("rogue", None))
    core.run_alignment(cues, from_ms, 25.0, 4000.0, eng, lambda i, r: got.update({i: r}),
                       jump_search_s=jump_search_s, stats=stats, **kw)
    return cues, got, eng, stats


class JumpCase(unittest.TestCase):
    def check(self, truth, cues, got, minimum=0.95):
        """>= 95 % of the cues ok, and every ok cue within 0.1 s of the truth."""
        want = [c for c in cues if truth(c) is not None]
        ok = [c for c in want if got[c.i].status == "ok"]
        self.assertGreaterEqual(len(ok) / len(want), minimum, f"{len(ok)} of {len(want)} ok")
        for c in ok:
            self.assertAlmostEqual(got[c.i].start_s, truth(c), delta=0.1, msg=f"cue {c.i}")


class Jumps(JumpCase):
    def test_forward_jump_of_plus_180_at_20_minutes(self):
        t = truth_fn(jumps=[(1200, 180)])
        cues, got, eng, st = run(t)
        self.check(t, cues, got)
        self.assertEqual(st["jumps_found"], 1)

    def test_a_search_costs_nothing_without_a_jump(self):
        t = truth_fn()
        _, _, eng, st = run(t)
        self.assertEqual((st["jump_searches"], eng.n), (0, N))

    def test_jump_of_minus_150(self):
        t = truth_fn(base_s=160, jumps=[(900, -150)])
        cues, got, _, st = run(t)
        self.check(t, cues, got)

    def test_two_jumps(self):
        t = truth_fn(jumps=[(900, -120), (1800, 240)])
        cues, got, _, st = run(t)
        self.check(t, cues, got)
        self.assertEqual(st["jumps_found"], 2)

    def test_jump_before_from_ms_is_found_by_the_backward_pass(self):
        t = truth_fn(jumps=[(600, 200)])
        cues, got, _, st = run(t, from_ms=1500_000, initial_shift_ms=205_000)
        self.check(t, cues, got)
        self.assertEqual(st["jumps_found"], 1)

    def test_jump_with_a_frame_rate_drift(self):
        t = truth_fn(ratio=1.042708, jumps=[(1500, 150)])
        cues, got, _, st = run(t)
        self.check(t, cues, got)

    def test_search_off_leaves_the_cues_unsure(self):
        t = truth_fn(jumps=[(1200, 180)])
        cues, got, _, st = run(t, jump_search_s=0)
        self.assertEqual(st["jump_searches"], 0)
        self.assertLess(sum(1 for r in got.values() if r.status == "ok"), N * 0.6)

    def test_a_subtitle_that_fits_nowhere_stops_at_the_budget(self):
        t = truth_fn(missing=set(range(N)))
        cues, got, eng, st = run(t)
        self.assertEqual(st["jump_searches"], core.MAX_JUMP_SEARCHES)
        self.assertEqual(st["jumps_found"], 0)
        # ordinary calls (up to 3 per cue) plus at most ~22 per search
        self.assertLess(eng.n, 3 * N + core.MAX_JUMP_SEARCHES * 25)

    def test_budget_warning_is_logged_once(self):
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            run(truth_fn(missing=set(range(N))))
        self.assertEqual(buf.getvalue().count("jump search budget (8) used up"), 1)
        self.assertIn("does not belong to this audio", buf.getvalue())

    def test_a_false_hit_is_not_confirmed(self):
        t = truth_fn(jumps=[(1200, 180)])
        fired = []

        def rogue(call_no, target, ws, we):
            # CTC pins the sentence somewhere in the wrong audio: the first block of
            # the first search "finds" it 7 s after the start of the block
            if target.start >= 1200_000 and not fired and ws > target.start / 1000 + 60:
                fired.append(1)
                return Result("ok", ws + 7, ws + 8.4, -0.1)
            return None
        cues, got, _, st = run(t, rogue=rogue)
        self.assertTrue(fired)
        self.check(t, cues, got)

    def test_a_missing_stretch_does_not_eat_the_whole_budget(self):
        missing = set(range(300, 330))
        t = truth_fn(jumps=[(800, 100)], missing=missing)
        _, _, _, st = run(t)
        self.assertLessEqual(st["jump_searches"], 5)

    def test_a_phantom_level_that_holds_for_neighbouring_cues_is_not_a_jump(self):
        """Measured on a real episode: forcing a block of text onto speech of another scene
        gave 12 consecutive cues at levels within a second of each other, 100 s from the truth.
        Here the phantom level (+80 s) holds for the cues in the 45 s after the jump; cues
        further on are not fooled, so only a confirmation from far away can tell."""
        t = truth_fn(jumps=[(1200, 180)])

        def rogue(call_no, target, ws, we):
            x = target.start / 1000
            if 1200 <= x < 1245 and ws <= x + 80 and x + 82 <= we:
                return Result("ok", x + 80, x + 81.5, -0.1)
            return None
        cues, got, _, st = run(t, rogue=rogue)
        self.check(t, cues, got, minimum=0.9)
        wrong = [c.i for c in cues if got[c.i].status == "ok" and abs(got[c.i].start_s - t(c)) > 0.1]
        self.assertEqual(wrong, [])

    def test_wrong_oks_after_a_jump_do_not_delay_the_search(self):
        """Measured: right after a jump the aligner pinned cues in the wrong audio and called
        them ok, 12 s off the trend; each such "ok" cancelled the count of unsure cues, so
        the search began 14-25 cues late and those cues stayed wrong."""
        t = truth_fn(jumps=[(1200, 180)])

        def rogue(call_no, target, ws, we):
            x = target.start / 1000
            if 1200 <= x < 1245 and ws <= x + 17 and x + 19 <= we and not (ws <= x + 185 <= we):
                return Result("ok", x + 17, x + 18.5, -0.1)       # a wrong place near the old level
            return None
        cues, got, _, st = run(t, rogue=rogue)
        self.check(t, cues, got)
        wrong = [c.i for c in cues if got[c.i].status == "ok" and abs(got[c.i].start_s - t(c)) > 0.1]
        self.assertEqual(wrong, [])

    def test_a_step_inside_the_ordinary_window_is_adopted_through_the_doubted_cues(self):
        t = truth_fn(jumps=[(1200, 8)])          # 8 s: inside the 25 s window, over the 5 s doubt limit
        cues, got, _, st = run(t)
        self.check(t, cues, got)
        self.assertEqual(st["jumps_found"], 1)

    def test_with_search_off_a_step_is_taken_as_before(self):
        t = truth_fn(jumps=[(1200, 8)])
        cues, got, _, st = run(t, jump_search_s=0)
        self.check(t, cues, got, minimum=0.99)

    def test_missing_audio_stretch_stays_unsure(self):
        # 30 cues of a block that is not in the audio, after a jump: unsure, and the rest is fine
        missing = set(range(300, 330))
        t = truth_fn(jumps=[(800, 100)], missing=missing)
        cues, got, _, _ = run(t)
        self.check(t, cues, got)


if __name__ == "__main__":
    unittest.main()
