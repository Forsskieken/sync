#!/usr/bin/env python3
"""Tests for align_rules.apply and the model-independent parts of align_core.

Each case in CASES is worked out by hand from the defaults (lead 150, tail 400,
17 chars/s, max 7000, gap 80, fast gap 700, fast lead 250); the comment says how.
All cue text is made up.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import align_core as core  # noqa: E402
import align_rules as rules  # noqa: E402

LONG = "a" * 51          # 51 chars at 17 chars/s = 3000 ms reading time


def cue(start, end, text="Hello there."):
    return {"start": start, "end": end, "text": text}


def ok(a, b):
    return {"status": "ok", "spoken_start": a, "spoken_end": b}


NOT = {"status": "niet_gesproken"}
UNSURE = {"status": "onzeker"}

# name: (cues, results, expected [(start, end, state)])
CASES = {
    # start 1000-150, end 2000+400
    "plain": ([cue(0, 1)], {0: ok(10000, 11000)}, [(9850, 11400, "verschoven")]),
    # 200 ms of speech is stretched to 300; reading time 1000 from the start decides
    "one_word": ([cue(0, 1)], {0: ok(5000, 5200)}, [(4850, 5850, "verschoven")]),
    # 51 characters need 3000 ms: 850 + 3000
    "long_text": ([cue(0, 1, LONG)], {0: ok(1000, 2000)}, [(850, 3850, "verschoven")]),
    # 8 s of speech: the 7 s maximum does not cut the speech itself
    "long_speech": ([cue(0, 1)], {0: ok(1000, 9000)}, [(850, 9000, "verschoven")]),
    # 3 s apart: no interaction
    "two_apart": ([cue(0, 1), cue(2, 3)], {0: ok(1000, 2000), 1: ok(5000, 6000)},
                  [(850, 2400, "verschoven"), (4850, 6400, "verschoven")]),
    # reading time of the first (to 3850) runs into the second (starts 1950): cut in the
    # middle of the silence, (1300+2100)//2 = 1700, with 80 between: 1660 | 1740
    "cut_in_the_middle": ([cue(0, 1, LONG), cue(2, 3)], {0: ok(850 + 150, 1300), 1: ok(2100, 3000)},
                          [(850, 1660, "verschoven"), (1740, 3400, "verschoven")]),
    # fast switch (400 ms): the second gets lead 250 (2150); the first stays up
    # until 2400-250-80 = 2070
    "fast_switch": ([cue(0, 1), cue(2, 3)], {0: ok(1000, 2000), 1: ok(2400, 3000)},
                    [(850, 2070, "verschoven"), (2150, 3400, "verschoven")]),
    # fast switch of 650 ms (just under 700): first until 2650-330 = 2320, second 2400
    "fast_switch_650": ([cue(0, 1), cue(2, 3)], {0: ok(1000, 2000), 1: ok(2650, 3500)},
                        [(850, 2320, "verschoven"), (2400, 3900, "verschoven")]),
    # three in a row, 200 ms apart: the margins do not fit, so every boundary is cut
    # in the middle of the silence ((1800+2000)//2=1900, (2800+3000)//2=2900)
    "fast_chain": ([cue(0, 1), cue(2, 3), cue(4, 5)],
                   {0: ok(1000, 1800), 1: ok(2000, 2800), 2: ok(3000, 3900)},
                   [(850, 1860, "verschoven"), (1940, 2860, "verschoven"), (2940, 4300, "verschoven")]),
    # people talk over each other: the second keeps its spoken start (2000), the first
    # is cut at 2000-80 = 1920, shorter than its speech (ends 2500)
    "overlap": ([cue(0, 1), cue(2, 3)], {0: ok(1000, 2500), 1: ok(2000, 3000)},
                [(850, 1920, "ingekort"), (2000, 3400, "verschoven")]),
    # an untouched cue (4200-5000) follows: the tail stops 80 before it: 4200-80
    "unsure_neighbour": ([cue(0, 1), cue(4200, 5000)], {0: ok(3000, 4000), 1: UNSURE},
                         [(2850, 4120, "verschoven"), (4200, 5000, "onzeker")]),
    # the speech itself lands inside an untouched cue: not moved, flagged conflict
    "conflict": ([cue(1000, 2000), cue(4000, 5000)], {0: ok(3000, 4500), 1: NOT},
                 [(1000, 2000, "conflict"), (4000, 5000, "niet_gesproken")]),
    # advert 0-3000 stays; the first spoken cue's lead (2950) is held back to 3080
    "advert_first": ([cue(0, 3000, "www.example.invalid"), cue(0, 1)],
                     {0: NOT, 1: ok(3100, 4000)},
                     [(0, 3000, "niet_gesproken"), (3080, 4400, "verschoven")]),
}


class RuleTable(unittest.TestCase):
    def test_cases(self):
        for name, (cues, results, expected) in CASES.items():
            with self.subTest(name):
                got = rules.apply(cues, results)
                self.assertEqual([(g["start"], g["end"], g["state"]) for g in got], expected)

    def test_shift_is_new_minus_old_start(self):
        got = rules.apply([cue(100, 900)], {0: ok(5000, 6000)})
        self.assertEqual(got[0]["shift"], 4850 - 100)

    def test_cue_without_result_waits_and_keeps_its_times(self):
        got = rules.apply([cue(100, 900), cue(2000, 3000)], {1: ok(7000, 8000)})
        self.assertEqual((got[0]["start"], got[0]["end"], got[0]["state"]), (100, 900, "wacht"))
        self.assertEqual(got[1]["state"], "verschoven")

    def test_backwards_span_is_unsure_and_untouched(self):
        got = rules.apply([cue(100, 900)], {0: ok(5000, 4000)})
        self.assertEqual((got[0]["start"], got[0]["end"], got[0]["state"]), (100, 900, "onzeker"))

    def test_settings_change_margins(self):
        got = rules.apply([cue(0, 1)], {0: ok(10000, 11000)}, {"lead": 300, "tail": 600})
        self.assertEqual((got[0]["start"], got[0]["end"]), (9700, 11600))

    def test_fast_switch_thresholds_are_settings(self):
        # 400 ms apart is only "fast" when fast_gap is above it
        cues = [cue(0, 1), cue(2, 3)]
        res = {0: ok(1000, 2000), 1: ok(2400, 3000)}
        # not fast: lead 150, but then the 80 ms gap forces the middle cut (2200 + 40)
        self.assertEqual(rules.apply(cues, res, {"fast_gap": 300})[1]["start"], 2240)
        self.assertEqual(rules.apply(cues, res)[1]["start"], 2150)

    def test_never_unordered_or_negative(self):
        got = rules.apply([cue(0, 1)], {0: ok(50, 1500)})
        self.assertEqual(got[0]["start"], 0)

    def test_does_not_modify_input(self):
        cues = [cue(0, 1)]
        rules.apply(cues, {0: ok(10000, 11000)})
        self.assertEqual(cues, [cue(0, 1)])


class CoreDriver(unittest.TestCase):
    class Engine:
        """Finds every cue 5 s later than its nominal start."""

        def __init__(self):
            self.calls = []

        def align(self, context, target, ws, we):
            self.calls.append((target.i, round(ws, 1), round(we, 1), [c.i for c in context]))
            # speech lasts about as long as the text suggests (20 chars/s)
            s = target.start / 1000 + 5.0
            return core.Result("ok", s, s + len(target.text) / 20, -0.1)

    def cues(self):
        texts = ["First line here.", "www.example.invalid", "Second line here.", "(laughs)", "Third one here."]
        return [core.make_cue(n, n * 4000, n * 4000 + 3000, t) for n, t in enumerate(texts)]

    def test_non_speech_never_reaches_the_engine(self):
        eng, got = self.Engine(), {}
        core.run_alignment(self.cues(), 0, 25.0, 100.0, eng, lambda i, r: got.update({i: r}))
        self.assertEqual({i: r.status for i, r in got.items()},
                         {0: "ok", 1: "niet_gesproken", 2: "ok", 3: "niet_gesproken", 4: "ok"})
        self.assertEqual(sorted(c[0] for c in eng.calls), [0, 2, 4])

    def test_from_ms_goes_first_then_earlier_cues_nearest_first(self):
        order = []
        core.run_alignment(self.cues(), 8000, 25.0, 100.0, self.Engine(), lambda i, r: order.append(i))
        self.assertEqual(order, [2, 3, 4, 1, 0])

    def test_todo_limits_the_work_but_context_stays(self):
        eng, got = self.Engine(), []
        core.run_alignment(self.cues(), 0, 25.0, 100.0, eng, lambda i, r: got.append(i), todo=[4])
        self.assertEqual(got, [4])
        self.assertIn(2, eng.calls[0][3])      # neighbours are still context

    def test_running_offset_moves_the_window(self):
        eng = self.Engine()
        core.run_alignment(self.cues(), 0, 25.0, 100.0, eng, lambda i, r: None)
        by_cue = {c[0]: c for c in eng.calls}
        # cue 0 starts without knowledge: window around its nominal start (0 s)
        self.assertEqual(by_cue[0][1], 0.0)
        # after +5 s found, cue 2 (nominal 8-11 s) is searched around 13-16 s:
        # window end = nominal end 11 + offset 5 + 15.5 (not 26.5, which is without the offset)
        self.assertAlmostEqual(by_cue[2][2], 11.0 + 5.0 + 15.5, places=1)

    def test_implausible_far_result_becomes_unsure(self):
        class Far(self.Engine):
            def align(self, context, target, ws, we):
                s = target.start / 1000 + 60
                return core.Result("ok", s, s + len(target.text) / 20, -0.1)
        got = {}
        core.run_alignment(self.cues(), 0, 25.0, 200.0, Far(), lambda i, r: got.update({i: r}))
        self.assertEqual(got[0].status, "onzeker")
        self.assertEqual(got[0].reason, "far_from_nominal")

    def test_one_failing_cue_is_reported_and_the_run_goes_on(self):
        class Flaky(self.Engine):
            def align(self, context, target, ws, we):
                if target.i == 2:
                    raise RuntimeError("boom")
                return super().align(context, target, ws, we)
        got = {}
        core.run_alignment(self.cues(), 0, 25.0, 100.0, Flaky(), lambda i, r: got.update({i: r}))
        self.assertEqual((got[2].status, got[4].status), ("fout", "ok"))
        self.assertIn("boom", got[2].reason)

    def test_a_broken_engine_stops_the_run_instead_of_failing_every_cue(self):
        class Broken:
            def align(self, *a):
                raise RuntimeError("cuda out of memory")
        cues = [core.make_cue(n, n * 4000, n * 4000 + 3000, "Some words here.") for n in range(20)]
        got = []
        with self.assertRaisesRegex(RuntimeError, "in a row"):
            core.run_alignment(cues, 0, 25.0, 100.0, Broken(), lambda i, r: got.append(i))
        self.assertEqual(len(got), core.MAX_CONSECUTIVE_FAILURES - 1)

    def test_stop_flag_ends_early(self):
        got = []
        n = core.run_alignment(self.cues(), 0, 25.0, 100.0, self.Engine(), lambda i, r: got.append(i),
                               should_stop=lambda: len(got) >= 2)
        self.assertEqual((n, len(got)), (2, 2))


if __name__ == "__main__":
    unittest.main()
