#!/usr/bin/env python3
"""align_global on synthetic transcripts: the words of the subtitle with times, then disturbed."""
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import align_global as ag  # noqa: E402
import align_rules  # noqa: E402
import align_shape  # noqa: E402

VOCAB = ("river mountain window garden mother father brother doctor winter summer morning evening candle "
         "shadow whisper silver golden forest bridge letter engine master captain island harbour thunder "
         "marble velvet lantern orchard pilgrim quarter ribbon saddle tunnel vessel wander yellow zephyr").split()


def make_script(n_cues, seed=1, gap=2.0):
    """[(start s, end s, text)]: cues of 3-8 distinct-ish words, `gap` s apart, speech at 3 words/s."""
    rnd = random.Random(seed)
    out, t = [], 5.0
    for k in range(n_cues):
        n = rnd.randint(3, 8)
        words = [rnd.choice(VOCAB) for _ in range(n)]
        words[0] = f"{words[0]}{'abcdefghijklmnopqrstuvwxyz'[k % 26]}{'abcdefghijklmnopqrstuvwxyz'[k // 26 % 26]}"
        dur = n / 3
        out.append((t, t + dur, " ".join(words).capitalize() + "."))
        t += dur + gap
    return out


def cues_of(script, mapping=lambda t: t):
    """The subtitle: the script's times passed through `mapping` (e.g. an offset), in ms."""
    return [{"i": k, "start": round(mapping(s) * 1000), "end": round(mapping(e) * 1000), "text": tx}
            for k, (s, e, tx) in enumerate(script)]


def transcript_of(script):
    words = []
    for s, e, tx in script:
        ws = ag.norm_words(tx)
        step = (e - s) / len(ws)
        words += [(w, s + n * step, s + (n + 1) * step - 0.05, 0.9) for n, w in enumerate(ws)]
    return words


class Global(unittest.TestCase):
    def test_constant_shift_is_found_within_50_ms(self):
        script = make_script(80)
        results, stats = ag.align(cues_of(script, lambda t: t - 6.5), transcript_of(script))
        self.assertEqual(stats["ok"], 80)
        for r, (s, e, _) in zip(results, script):
            self.assertEqual(r["status"], "ok")
            self.assertLessEqual(abs(r["spoken_start"] - round(s * 1000)), 50)
            self.assertLessEqual(abs(r["spoken_end"] - round(e * 1000)), 80)    # words end 0.05 s early

    def test_a_jump_is_just_a_different_offset(self):
        script = make_script(120)
        jump_at = script[60][0]
        sub = cues_of(script, lambda t: t - 6.0 if t < jump_at else t - 186.0)
        results, _ = ag.align(sub, transcript_of(script))
        for r, (s, _, _) in zip(results, script):
            self.assertEqual(r["status"], "ok")
            self.assertLessEqual(abs(r["spoken_start"] - round(s * 1000)), 50)

    def test_ratio_0959_gives_the_proposal_25_to_23976(self):
        script = make_script(260, gap=3.0)
        results, stats = ag.align(cues_of(script, lambda t: t * 0.959040), transcript_of(script))
        self.assertEqual(stats["ok"], 260)
        points = [(c["start"], r["spoken_start"] - c["start"]) for c, r in zip(cues_of(script, lambda t: t * 0.959040), results)]
        shape = align_shape.shape_of(points, prefer_to=23.976)
        self.assertEqual(shape["jumps"], [])
        self.assertEqual((shape["fps_from"], shape["fps_to"]), (25, 23.976))

    def test_a_cue_that_is_not_in_the_audio_is_not_found_and_does_not_hurt_the_others(self):
        script = make_script(40)
        sub = cues_of(script, lambda t: t - 3.0)
        sub.insert(20, {"i": 20, "start": sub[19]["end"] + 100, "end": sub[19]["end"] + 1500, "text": "Nobody said this at all."})
        for k, c in enumerate(sub):
            c["i"] = k
        results, stats = ag.align(sub, transcript_of(script))
        self.assertIn(results[20]["status"], ("niet_gevonden", "onzeker"))
        self.assertEqual(stats["ok"], 40)
        truth = [round(s * 1000) for s, _, _ in script]
        got = [r["spoken_start"] for k, r in enumerate(results) if k != 20]
        self.assertTrue(all(abs(a - b) <= 50 for a, b in zip(got, truth)))

    def test_repeated_short_lines_do_not_change_order(self):
        # "Dean!" "What?" "Sam." over and over, with a real line now and then, spoken at +4 s.
        rnd = random.Random(5)
        script, t = [], 3.0
        for k in range(150):
            text = rnd.choice(["Dean!", "What?", "Sam.", "Yeah.", "No.", "Okay."]) if k % 5 else f"Unique{k} sentence about {VOCAB[k % len(VOCAB)]} now."
            n = len(text.split())
            script.append((t, t + n / 3 + 0.3, text))
            t += n / 3 + 1.2
        sub = cues_of(script, lambda x: x - 4.0)
        results, _ = ag.align(sub, transcript_of(script))
        starts = [r["spoken_start"] for r in results if r["status"] == "ok"]
        self.assertEqual(starts, sorted(starts))
        for r, (s, _, _) in zip(results, script):
            if r["status"] == "ok":
                self.assertLessEqual(abs(r["spoken_start"] - round(s * 1000)), 50, r)
        self.assertGreater(len(starts), 140)

    def test_extra_words_in_the_transcript_background_tv_do_not_matter(self):
        script = make_script(60)
        words = transcript_of(script)
        rnd = random.Random(9)
        extra = []
        for w in words:
            extra.append(w)
            if rnd.random() < 0.3:
                extra.append((rnd.choice(["news", "weather", "tonight", "buy", "now"]), w[2], w[2] + 0.2, 0.5))
        results, stats = ag.align(cues_of(script, lambda t: t - 2.0), extra)
        self.assertEqual(stats["ok"], 60)
        for r, (s, _, _) in zip(results, script):
            self.assertLessEqual(abs(r["spoken_start"] - round(s * 1000)), 50)

    def test_an_empty_transcript_finds_nothing_and_does_not_fail(self):
        script = make_script(10)
        sub = cues_of(script)
        sub[3]["text"] = "[door slams]"
        results, stats = ag.align(sub, [])
        self.assertEqual(stats["ok"], 0)
        self.assertEqual(results[3]["status"], "niet_gesproken")
        self.assertEqual({r["status"] for k, r in enumerate(results) if k != 3}, {"niet_gevonden"})
        self.assertEqual(stats["matched_share"], 0.0)

    def test_no_cues_at_all(self):
        results, stats = ag.align([], transcript_of(make_script(3)))
        self.assertEqual((results, stats["matched_share"]), ([], 1.0))

    # ---- details
    def test_non_speech_cues(self):
        sub = [{"i": 0, "start": 0, "end": 1000, "text": "[music]"},
               {"i": 1, "start": 1000, "end": 2000, "text": "♪ la la ♪"},
               {"i": 2, "start": 2000, "end": 3000, "text": "www.example.net"},
               {"i": 3, "start": 3000, "end": 4000, "text": "(laughs)"}]
        results, _ = ag.align(sub, [("la", 1.0, 1.2, 0.9)])
        self.assertEqual({r["status"] for r in results}, {"niet_gesproken"})

    def test_numbers_become_words_on_both_sides(self):
        self.assertEqual(ag.norm_words("In 1984 he was 42, not 7."), ["in", "nineteen", "eighty", "four", "he", "was", "forty", "two", "not", "seven"])
        self.assertEqual(ag.norm_words("2005 and 1900 and 2000"), ["two", "thousand", "five", "and", "nineteen", "hundred", "and", "two", "thousand"])
        self.assertEqual(ag.norm_words("In 1907."), ["in", "nineteen", "oh", "seven"])
        self.assertEqual(ag.norm_words("It cost 12,345 or 3rd"), ["it", "cost", "or"])        # not in the table: does not count
        sub = [{"i": 0, "start": 0, "end": 3000, "text": "He was born in 1984."}]
        words = [("He", 1.0, 1.2, .9), ("was", 1.2, 1.4, .9), ("born", 1.4, 1.7, .9), ("in", 1.7, 1.8, .9), ("nineteen", 1.8, 2.1, .9),
                 ("eighty-four.", 2.1, 2.6, .9)]
        results, _ = ag.align(sub, words)
        self.assertEqual(results[0]["status"], "ok")
        self.assertLessEqual(abs(results[0]["spoken_start"] - 1000), 50)

    def test_a_whisper_repetition_loop_is_dropped_and_reported(self):
        script = make_script(10)
        words = transcript_of(script)
        loop = [("you", 100.0 + k * 0.1, 100.1 + k * 0.1, 0.5) for k in range(40)]
        kept, loops = ag.drop_loops(words + loop)
        self.assertEqual(len(kept), len(words))
        self.assertEqual(loops, [100.0])
        self.assertEqual(ag.drop_loops([("no", 1, 2, .9)] * 29)[1], [])        # 29 times is still speech

    def test_unsure_when_less_than_half_of_a_long_cue_is_matched(self):
        sub = [{"i": 0, "start": 0, "end": 4000, "text": "alpha beta gamma delta epsilon zeta"}]
        words = [("alpha", 1.0, 1.3, .9), ("zzz", 1.3, 1.6, .9), ("beta", 1.6, 1.9, .9), ("yyy", 1.9, 2.2, .9)]
        results, _ = ag.align(sub, words)
        self.assertEqual(results[0]["status"], "onzeker")                # 2 of 6
        self.assertEqual(results[0]["reason"], "matched 2/6 words")

    def test_a_two_word_cue_must_be_matched_completely(self):
        sub = [{"i": 0, "start": 0, "end": 1000, "text": "Hello there"}]
        self.assertEqual(ag.align(sub, [("hello", 5.0, 5.3, .9)])[0][0]["status"], "onzeker")
        self.assertEqual(ag.align(sub, [("hello", 5.0, 5.3, .9), ("there", 5.3, 5.7, .9)])[0][0]["status"], "ok")

    def test_an_unrealistic_duration_keeps_the_original_duration(self):
        sub = [{"i": 0, "start": 0, "end": 2000, "text": "Hello"}]
        r = ag.align(sub, [("hello", 5.0, 5.2, .9)])[0][0]       # 0.2 s < 0.5 s
        self.assertEqual((r["spoken_start"], r["spoken_end"]), (5000, 7000))

    def test_the_result_feeds_align_rules(self):
        script = make_script(30)
        sub = cues_of(script, lambda t: t - 6.0)
        results, _ = ag.align(sub, transcript_of(script))
        applied = align_rules.apply(sub, {r["i"]: r for r in results})
        self.assertEqual({a["state"] for a in applied}, {"verschoven"})
        self.assertTrue(all(abs(a["shift"] - 6000) < 400 for a in applied))

    def test_speed_on_an_episode_sized_input(self):
        # 600 cues, ~5000 words: pure Python difflib must not take minutes.
        import time
        script = make_script(600, seed=3, gap=0.5)
        t0 = time.monotonic()
        results, stats = ag.align(cues_of(script, lambda t: t - 5.0), transcript_of(script))
        self.assertLess(time.monotonic() - t0, 30)
        self.assertEqual(stats["ok"], 600)


if __name__ == "__main__":
    unittest.main()
