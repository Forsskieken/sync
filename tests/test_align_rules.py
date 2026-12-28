#!/usr/bin/env python3
"""Tests for align_rules.apply and the model-independent parts of align_core.

Each case in CASES is worked out by hand from the defaults (lead 150, tail 400,
17 chars/s, max 7000, gap 80, fast gap 700, fast lead 250); the comment says how.
All cue text is made up.
"""
import sys
import time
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
    "fast_chain": ([cue(0, 1), cue(1000, 1001), cue(2000, 2001)],
                   {0: ok(1000, 1800), 1: ok(2000, 2800), 2: ok(3000, 3900)},
                   [(850, 1860, "verschoven"), (1940, 2860, "verschoven"), (2940, 4300, "verschoven")]),
    # people talk over each other: the second keeps its spoken start (2000), the first
    # is cut at 2000-80 = 1920, shorter than its speech (ends 2500)
    "overlap": ([cue(0, 1), cue(2, 3)], {0: ok(1000, 2500), 1: ok(2000, 3000)},
                [(850, 1920, "ingekort"), (2000, 3400, "verschoven")]),
    # a cue without a result follows its (only) neighbour: +3000, so 4200-5000 becomes 7200-8000;
    # lead 150 in front, tail 400 behind
    "unsure_neighbour": ([cue(0, 1), cue(4200, 5000)], {0: ok(3000, 4000), 1: UNSURE},
                         [(2850, 4400, "verschoven"), (7050, 8400, "geschat")]),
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


def line(n, shift, step=4000, text="Some words in a line."):
    """n cues every `step` ms, with an "ok" result `shift` later (1 s of speech)."""
    cues = [cue(i * step, i * step + 2000, text) for i in range(n)]
    res = {i: ok(i * step + shift, i * step + shift + 1000) for i in range(n)}
    return cues, res


class Neighbours(unittest.TestCase):
    """Measured on S02E01: 11 unsure cues in a clean run made 69 cues stay where they were."""

    def test_unsure_cue_follows_its_neighbours(self):
        cues, res = line(9, 6000)
        res[4] = UNSURE
        got = rules.apply(cues, res)
        self.assertEqual(got[4]["state"], "geschat")
        self.assertAlmostEqual(got[4]["shift"], 6000 - 150, delta=500)
        self.assertEqual(sum(1 for g in got if g["state"] == "conflict"), 0)

    def test_unsure_cue_is_not_an_obstacle_at_its_old_place(self):
        # The speech of cue 3 (nominal 12000, +6000 = 18000...) lands on the OLD place of the unsure
        # cue 4 (16000-18000). Before the fix that was a conflict, and the conflicting cue was an
        # untouched cue for cue 2 and 5, and so on down the line.
        cues, res = line(9, 2500)
        res[4] = UNSURE
        got = rules.apply(cues, res)
        self.assertEqual([g["state"] for g in got].count("conflict"), 0, [g["state"] for g in got])
        self.assertTrue(all(g["state"] in ("verschoven", "geschat", "ingekort") for g in got))

    def test_a_run_of_unsure_cues_all_follow(self):
        cues, res = line(12, 6000)
        for k in (4, 5, 6):
            res[k] = {"status": "niet_gevonden"}
        got = rules.apply(cues, res)
        self.assertEqual([g["state"] for g in got[4:7]], ["geschat"] * 3)
        for g in got[4:7]:
            self.assertAlmostEqual(g["shift"], 6000, delta=500)

    def test_estimate_follows_a_drift_between_the_neighbours(self):
        # offset grows from 1000 to 3000 over 40 s (5 %): the guess in the middle is 2000
        cues = [cue(i * 4000, i * 4000 + 2000) for i in range(11)]
        res = {i: ok(i * 4000 + 1000 + i * 200, i * 4000 + 2000 + i * 200) for i in range(11)}
        res[5] = UNSURE
        got = rules.apply(cues, res)
        self.assertEqual(got[5]["state"], "geschat")
        self.assertAlmostEqual(got[5]["start"] - 20000, 2000 - 150, delta=250)

    def test_across_a_jump_the_nearer_side_wins(self):
        cues, res = line(12, 0)
        for i in range(7, 12):
            res[i] = ok(i * 4000 + 90000, i * 4000 + 91000)     # the jump lies between cue 5 and 7
        cues[6] = cue(26000, 27500, "Some words in a line.")      # 6 s from the +90 s side, 10 s from the 0 s side
        res[6] = UNSURE
        got = rules.apply(cues, res)
        self.assertEqual(got[6]["state"], "geschat")
        self.assertAlmostEqual(got[6]["shift"], 90000, delta=500)

    def test_far_from_any_good_cue_it_stays_where_it_is(self):
        cues = [cue(0, 2000), cue(300_000, 302_000)]
        got = rules.apply(cues, {0: ok(6000, 7000), 1: UNSURE})
        self.assertEqual((got[1]["state"], got[1]["start"]), ("onzeker", 300_000))

    def test_nothing_good_anywhere_stays_unsure(self):
        got = rules.apply([cue(0, 1), cue(5, 6)], {0: UNSURE, 1: UNSURE})
        self.assertEqual([g["state"] for g in got], ["onzeker", "onzeker"])

    def test_no_shift_to_follow_leaves_the_cue_alone(self):
        cues, res = line(9, 0)
        res[4] = UNSURE
        self.assertEqual(rules.apply(cues, res)[4]["state"], "onzeker")

    def test_not_spoken_stays_put(self):
        cues, res = line(9, 6000)
        res[4] = NOT
        got = rules.apply(cues, res)
        self.assertEqual((got[4]["state"], got[4]["start"]), ("niet_gesproken", 16000))

    def test_waiting_cue_is_not_guessed(self):
        # a job that is still running: cues without a result keep "wacht"
        cues, res = line(9, 6000)
        del res[4]
        self.assertEqual(rules.apply(cues, res)[4]["state"], "wacht")


class Outliers(unittest.TestCase):
    def test_one_word_cue_far_from_both_neighbours_is_rejected(self):
        cues, res = line(9, 6000)
        cues[4]["text"] = "No."
        res[4] = ok(16000 + 1600, 16000 + 2000)               # +1.6 s where all around says +6 s
        got = rules.apply(cues, res)
        self.assertEqual(got[4]["state"], "geschat")
        self.assertAlmostEqual(got[4]["shift"], 6000, delta=500)

    def test_wild_result_on_a_short_cue_is_rejected(self):
        cues, res = line(9, 6000)
        cues[4]["text"] = "Yeah."
        res[4] = ok(16000 + 329_700, 16000 + 330_000)
        got = rules.apply(cues, res)
        self.assertAlmostEqual(got[4]["shift"], 6000, delta=500)

    def test_long_cue_gets_more_room_than_a_short_one(self):
        cues, res = line(9, 6000)
        res[4] = ok(16000 + 2500, 16000 + 3500)               # 3.5 s off: over the 1.5 s limit for 4+ words
        self.assertEqual(rules.apply(cues, res)[4]["state"], "geschat")
        res[4] = ok(16000 + 4000, 16000 + 5000)               # 2 s off: rejected too
        self.assertEqual(rules.apply(cues, res)[4]["state"], "geschat")
        res[4] = ok(16000 + 6900, 16000 + 7900)               # 0.9 s off: kept
        self.assertEqual(rules.apply(cues, res)[4]["state"], "verschoven")
        cues[4]["text"] = "Yes sir."                            # 2 words: 1.0 s limit
        res[4] = ok(16000 + 6900, 16000 + 7900)
        self.assertEqual(rules.apply(cues, res)[4]["state"], "verschoven")
        res[4] = ok(16000 + 8000, 16000 + 9000)               # 2 s off (the limit grows 5 % of the distance to the neighbours)
        self.assertEqual(rules.apply(cues, res)[4]["state"], "geschat")

    def test_a_cue_a_couple_of_seconds_off_both_neighbours_is_rejected(self):
        # Measured on a clean S02E01 run (orig, 577 of 588 ok): four cues of 6-10 words lay 2.0-3.1 s
        # from the level of both sides (neighbours +2.4 s, the cue -0.2 s; the model had stretched their
        # span over 2-3 times the usual length). They passed the old 3 s limit and stayed wrong.
        cues, res = line(9, 2400)
        res[4] = ok(16000 - 200, 16000 + 3500)                # -0.2 s where all around says +2.4 s
        got = rules.apply(cues, res)
        self.assertEqual(got[4]["state"], "geschat")
        self.assertAlmostEqual(got[4]["shift"], 2400, delta=500)

    def test_first_cue_of_a_jump_is_not_an_outlier(self):
        cues, res = line(12, 0)
        for i in range(6, 12):
            res[i] = ok(i * 4000 + 90000, i * 4000 + 91000)
        got = rules.apply(cues, res)
        self.assertTrue(all(g["state"] == "verschoven" for g in got), [g["state"] for g in got])
        self.assertAlmostEqual(got[6]["shift"], 90000, delta=500)

    def test_a_steady_drift_is_not_flagged(self):
        # 4.3 % (25 to 23.976 fps): neighbours a minute apart differ by 2.6 s
        cues = [cue(i * 30000, i * 30000 + 2000, "One more line again.") for i in range(10)]
        res = {i: ok(i * 30000 + int(i * 30000 * 0.043), i * 30000 + 1000 + int(i * 30000 * 0.043)) for i in range(10)}
        got = rules.apply(cues, res)
        self.assertTrue(all(g["state"] == "verschoven" for g in got), [g["state"] for g in got])

    def test_edge_cue_is_judged_by_calm_neighbours_only(self):
        cues, res = line(6, 6000)
        res[0] = ok(0 + 60000, 61000)                          # the first cue, 54 s off its three neighbours
        self.assertEqual(rules.apply(cues, res)[0]["state"], "geschat")
        # neighbours disagree, so they cannot call it an outlier; but it now lands after the
        # cues that follow it, and the order proves it wrong
        res[1] = ok(4000 + 20000, 4000 + 21000)
        self.assertEqual(rules.apply(cues, res)[0]["state"], "geschat")


# The shape of the real case (times from the log, end times chosen; the text is made up):
# the last line was found 12 s too early and its neighbours differ 2 s among themselves.
FIVE_CUES = [
    cue(1034920, 1036300, "Over here."),
    cue(1037440, 1040900, "We should take the other road home."),
    cue(1042680, 1048000, "Nobody told me the bridge was closed until the morning."),
    cue(1050440, 1051600, "Not yet."),
    cue(1051800, 1052800, "Fine."),
]
FIVE_RESULTS = {0: ok(1062859, 1063900), 1: ok(1064524, 1068000), 2: ok(1071770, 1076600),
                3: ok(1079370, 1079980), 4: ok(1068570, 1068920)}


class Order(unittest.TestCase):
    """A cue may never come to stand before the cue that preceded it."""

    def moved(self, cues, res):
        """The order rule on its own, on the "ok" results."""
        return rules._out_of_order(cues, {k: (r["spoken_start"], r["spoken_end"]) for k, r in res.items()})

    def test_the_last_line_that_jumped_back(self):
        got = rules.apply(FIVE_CUES, FIVE_RESULTS)
        self.assertEqual([(g["start"], g["end"], g["state"]) for g in got], [
            (1062709, 1064194, "verschoven"), (1064274, 1068400, "verschoven"),
            (1071620, 1077000, "verschoven"), (1079220, 1080380, "verschoven"),
            (1080580, 1082130, "geschat")])
        self.assertIn("out of order with its neighbours", got[4]["reason"])

    def test_overlapping_or_simultaneous_originals_have_no_order(self):
        for second in (0, 1000):                        # same start, or starts inside the first
            cues = [cue(0, 2000), cue(second, 3000)]
            self.assertEqual(self.moved(cues, {0: ok(9000, 10000), 1: ok(5000, 6000)}), {}, second)

    def test_a_file_that_is_not_sorted_by_time(self):
        cues, res = line(9, 6000)
        mix = [4, 0, 8, 2, 6, 1, 7, 3, 5]
        got = rules.apply([cues[i] for i in mix], {n: res[i] for n, i in enumerate(mix)})
        self.assertEqual({g["state"] for g in got}, {"verschoven"})

    def test_a_small_inversion_is_noise(self):
        cues = [cue(0, 1000), cue(1100, 2000)]
        self.assertEqual(self.moved(cues, {0: ok(5000, 5100), 1: ok(4600, 4700)}), {})

    def test_a_real_jump_is_not_touched(self):
        cues, res = line(12, 0)
        for i in range(6, 12):
            res[i] = ok(i * 4000 + 90000, i * 4000 + 91000)
        self.assertEqual({g["state"] for g in rules.apply(cues, res)}, {"verschoven"})

    def test_two_blocks_that_really_changed_places_stay(self):
        cues, res = line(10, 0)
        for i in range(10):
            a = i * 4000 + (20000 if i < 5 else -20000)
            res[i] = ok(a, a + 1000)
        got = rules.apply(cues, res)
        self.assertEqual({g["state"] for g in got}, {"verschoven"})
        self.assertGreater(got[0]["start"], got[9]["start"])

    def test_only_the_wrong_line_goes_whether_first_middle_or_long(self):
        for k, text in ((0, "Some words in a line."), (4, "Some words in a line."),
                        (4, "A much longer line between short ones, with many more words in it.")):
            with self.subTest(k=k, text=text):
                cues, res = line(9, 6000, text="Yes.")
                cues[k]["text"] = text
                res[k] = ok(k * 4000 + 40000, k * 4000 + 41000)
                self.assertEqual(list(self.moved(cues, res)), [k])
                got = rules.apply(cues, res)
                self.assertEqual([i for i, g in enumerate(got) if g["state"] == "geschat"], [k])
                starts = [g["start"] for g in got]
                self.assertEqual(starts, sorted(starts))

    def test_two_cues_the_wrong_way_round(self):
        for texts, rejected in ((("Hello there.", "Hello there."), 2), (("No.", "Come with me now."), 1)):
            with self.subTest(texts):
                cues = [cue(0, 1000, texts[0]), cue(2000, 3000, texts[1])]
                res = {0: ok(9000, 10000), 1: ok(5000, 6000)}
                self.assertEqual(len(self.moved(cues, res)), rejected)
                got = rules.apply(cues, res)
                self.assertLess(got[0]["start"], got[1]["start"])

    def test_the_guess_stays_between_its_neighbours(self):
        cues = [cue(0, 1000), cue(4000, 5000), cue(8000, 9000)]
        spoken = {0: (10000, 11000), 2: (16000, 17000)}

        def fit(offset):
            return rules._fit_in_order(cues, spoken, [0, 2], {1: offset}, 80)[1]

        self.assertEqual(fit(9000), (13000, 14000))     # fits where it was guessed
        self.assertEqual(fit(0), (11080, 12080))        # not before the end of the cue before
        self.assertEqual(fit(30000), (14920, 15920))    # not into the cue after
        spoken[2] = (11300, 12000)                      # 140 ms of room is less than any speech
        self.assertIsNone(fit(9000))

    def test_no_room_leaves_the_cue_unchanged(self):
        # the first cue is found far too late; the next one is spoken right at the start
        cues = [cue(0, 1500), cue(2000, 3500), cue(4000, 5500), cue(6000, 7500)]
        got = rules.apply(cues, {0: ok(50000, 51000), 1: ok(300, 1300), 2: ok(3400, 4400),
                                 3: ok(5400, 6400)})
        self.assertEqual((got[0]["state"], got[0]["start"], got[0]["end"]), ("onzeker", 0, 1500))
        self.assertIn("does not fit", got[0]["reason"])

    def test_cues_without_a_result_keep_waiting(self):
        res = {k: v for k, v in FIVE_RESULTS.items() if k not in (1, 3)}
        got = rules.apply(FIVE_CUES, res)
        self.assertEqual([got[k]["state"] for k in (1, 3)], ["wacht", "wacht"])

    def test_a_large_file_in_a_hopeless_order_still_finishes(self):
        cues = [cue(i * 4000, i * 4000 + 2000) for i in range(3000)]
        res = {i: ok((2999 - i) * 9000, (2999 - i) * 9000 + 1000) for i in range(3000)}
        began = time.monotonic()
        rules.apply(cues, res)
        self.assertLess(time.monotonic() - began, 20)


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
