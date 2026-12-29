#!/usr/bin/env python3
"""The text side of translating: every row of the table in the blueprint and every check,
both just in and just out. All text is made up."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import translate_engine as te  # noqa: E402
import translate_models  # noqa: E402
import translate_text as tt  # noqa: E402


def cues(*texts, each=3000, gap=200):
    return [{"start": n * each, "end": n * each + each - gap, "text": t} for n, t in enumerate(texts)]


def prep(*texts, sounds=False, source="eng", cast=(), **kw):
    return tt.prepare(cues(*texts, **kw), sounds, source, cast)


def texts(lines):
    return [x["text"] for x in lines]


def back(source_cues, out_texts, sounds=False, target="nld"):
    lines = tt.prepare(source_cues, sounds, "eng")
    return tt.assemble(lines, dict(enumerate(out_texts)), source_cues, target)


def line(i, text, more=False):
    return {"i": i, "text": text, "more": more}


class Prepare(unittest.TestCase):
    def test_two_speakers_are_two_lines_never_joined(self):
        for raw in ("- Hello there\n- Bye now", "- Hello there. - Bye now"):
            got = prep(raw, "and then")
            self.assertEqual([x["cue"] for x in got[:2]], [0, 0])
            self.assertTrue(got[0]["dash"] and got[1]["dash"])
            self.assertFalse(got[0]["more"] or got[1]["more"])

    def test_formatting_goes_off(self):
        got = prep("{\\an8}<i>Up here.</i>", "Some <i>half</i> italic.")
        self.assertEqual(texts(got), ["Up here.", "Some half italic."])
        self.assertEqual([(x["italic"], x["position"]) for x in got], [(True, "{\\an8}"), (False, "")])

    def test_sounds_and_speakers_go_unless_asked_to_stay(self):
        raw = ("[door slams]", "(laughs) Fine.", "JAN: Come here.", "GUARD 2: Halt!", "He said: no.")
        self.assertEqual(texts(prep(*raw)), ["Fine.", "Come here.", "Halt!", "He said: no."])
        self.assertEqual(texts(prep(*raw, sounds=True)), list(raw))

    def test_music(self):
        got = prep("♪ La la my boat ♪", "♪", "♪♪")
        self.assertEqual(texts(got), ["La la my boat"])
        self.assertTrue(got[0]["music"])

    def test_advertisements(self):
        self.assertEqual(texts(prep("Subtitles by Zork", "Visit OpenSubtitles today", "The subtitle was wrong.")),
                         ["The subtitle was wrong."])

    def test_a_sentence_glued_to_the_next(self):
        self.assertEqual(texts(prep("That is normal.why do you ask?", "In the U.S.A now.", "See blorp.com today.")),
                         ["That is normal. why do you ask?", "In the U.S.A now.", "See blorp.com today."])

    def test_more_marks_a_sentence_that_runs_on(self):
        self.assertEqual([x["more"] for x in prep("I walked to", "the shop.", "Then home")], [True, False, False])
        self.assertEqual([x["more"] for x in prep("I walked to", "the shop.", gap=1500)], [True, False])
        self.assertEqual([x["more"] for x in prep("I walked to", "the shop.", gap=1501)], [False, False])

    def test_shouting_becomes_ordinary_letters(self):
        got = prep("WHERE ARE YOU, QUILL?", "I AM HERE. COME ON.", "DR. HOUSE IS IN THE HOUSE.",
                   "HOUSE, I WILL GO.", cast=("Quill", "House", "Will"))
        self.assertEqual(texts(got), ["Where are you, Quill?", "I am here. Come on.", "Dr. House is in the house.",
                                      "House, I will go."])

    def test_sixty_percent_capitals_is_the_border(self):
        self.assertTrue(tt.is_shouting(["AAAAAAbbbb"]))
        self.assertFalse(tt.is_shouting(["AAAAAbbbbb"]))


class Sentences(unittest.TestCase):
    def test_at_most_four_lines(self):
        lines = [line(i, "x", True) for i in range(6)]
        self.assertEqual([len(u) for u in tt.join_sentences(lines)], [4, 2])

    def test_back_in_proportion_and_at_a_comma(self):
        self.assertEqual(tt.split_back("een twee drie, vier vijf zes zeven acht", ["aaaaaaaa", "aaaaaaaa"]),
                         ["een twee drie,", "vier vijf zes zeven acht"])
        self.assertEqual(tt.split_back("een twee drie vier", ["aa", "aa"]), ["een twee", "drie vier"])
        self.assertEqual(tt.split_back("een twee", ["a" * 30, "a"]), ["een", "twee"])

    def test_fewer_words_than_lines(self):
        self.assertIsNone(tt.split_back("weer", ["because of the", "weather."]))


class Names(unittest.TestCase):
    def test_from_the_text(self):
        got = tt.find_names(["Well, I saw Quill on Monday.", "Yeah, Well. The Eighth Air Force, Sir.",
                             "Ask Bramble. The bramble is sharp.", '"Stop," Zed said -- Nobody came.'])
        self.assertEqual(got, {"Quill"})

    def test_the_cast_counts_where_the_text_cannot_tell(self):
        self.assertEqual(tt.find_names(["Quill, come."], ["Quill", "Nobody"]), {"Quill"})

    def test_german_nouns_are_no_names(self):
        self.assertEqual(tt.find_names(["Ich sehe den Hund mit Quill."], ["Quill"], "deu"), {"Quill"})

    def test_roles_become_words(self):
        self.assertEqual(tt.cast_names(["Dr. Ada Quill", "Guard 2 (voice)", "Self", None]), ["Ada", "Quill"])

    def test_stand_in_and_back(self):
        text, pairs = tt.stand_in("Hope saw Peter.", ["Hope"], "Hope saw Peter.")
        self.assertEqual(text, "Thomas saw Peter.")
        self.assertEqual(tt.put_back("Thomas zag Peter.", pairs), "Hope zag Peter.")
        self.assertIsNone(tt.put_back("Hij zag Peter.", pairs))


class Checks(unittest.TestCase):
    def check(self, source, out, names=()):
        return tt.doubtful(source, out, names)

    def test_length(self):
        self.assertIsNone(self.check("a" * 20, "b" * 7))
        self.assertEqual(self.check("a" * 20, "b" * 6), "length")
        self.assertIsNone(self.check("a" * 20, "b" * 60))
        self.assertEqual(self.check("a" * 20, "b" * 61), "length")
        self.assertIsNone(self.check("a" * 14, "b"))

    def test_a_lost_sentence(self):
        self.assertEqual(self.check("People come and go. You should leave.", "Mensen komen en gaan."), "sentence lost")
        self.assertIsNone(self.check("People come and go. You should leave.", "Mensen komen en gaan. Ga weg."))
        self.assertIsNone(self.check("People come and go. You go.", "Mensen komen en gaan, ga ook."))

    def test_not_translated(self):
        self.assertEqual(self.check("we go home now", "We go home now"), "not translated")
        self.assertIsNone(self.check("we go home", "we go home"))

    def test_numbers(self):
        self.assertEqual(self.check("Take 40 of them.", "Neem er veertig van."), "number lost")
        self.assertIsNone(self.check("It costs 1,000 now.", "Het kost nu 1.000."))

    def test_leftovers(self):
        self.assertEqual(self.check("Go now.", "12| Ga nu."), "model leftovers")
        self.assertEqual(self.check("Go now.", "Vertaling: Ga nu."), "model leftovers")

    def test_a_lost_name(self):
        self.assertEqual(self.check("Hope left.", "Ze hopen weg.", ["Hope"]), "name lost")
        self.assertIsNone(self.check("Hope's boat.", "De boot van Hope.", ["Hope"]))

    def test_problems_hard_and_doubt(self):
        lines = [line(0, "Go."), line(1, "Stay."), line(2, "Run.")]
        hard, check = tt.problems(lines, {0: "Ga.", 2: " "}, "nld", ())
        self.assertIn("2 regels", hard[0])
        hard, check = tt.problems(lines, {0: "Ja.", 1: "Ja.", 2: "Ja."}, "nld", ())
        self.assertEqual((hard, check), ([], [2]))
        hard, check = tt.problems(lines, {0: "Ja.", 1: "Ja.", 2: "Nee."}, "nld", ())
        self.assertEqual(check, [])

    def test_the_whole_in_the_wrong_language(self):
        lines = [line(i, f"Line number {i} of the story.") for i in range(10)]
        hard, _ = tt.problems(lines, {i: "I do not know what you are about." for i in range(10)}, "nld", ())
        self.assertTrue(any("taal" in h for h in hard), hard)
        hard, _ = tt.problems(lines, {i: "Ik weet niet wat je van plan bent." for i in range(10)}, "nld", ())
        self.assertEqual(hard, [])


class Assemble(unittest.TestCase):
    def test_layout_comes_back(self):
        got = back(cues("{\\an8}<i>Up here.</i>", "- Hello\n- Bye", "♪ My boat ♪", "[bang]", "Some <i>half</i>."),
                   ["Hierboven.", "Hallo", "Doei", "Mijn boot", "Wat half."])
        self.assertEqual([c["text"] for c in got],
                         ["{\\an8}<i>Hierboven.</i>", "- Hallo\n- Doei", "♪ Mijn boot ♪", "Wat half."])

    def test_one_speaker_left_needs_no_dash(self):
        self.assertEqual(back(cues("- Hello\n- [bang]"), ["Hallo"])[0]["text"], "Hallo")

    def test_two_lines_of_42_and_not_after_an_article(self):
        got = back(cues("x"), ["Ik heb gisteren op de markt de allermooiste rode fiets gezien."], sounds=True)
        rows = got[0]["text"].split("\n")
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(len(r) <= 42 and r.split()[-1] not in ("de", "het", "een") for r in rows), rows)

    def test_too_long_becomes_two_cues_or_three_lines(self):
        long = "En daarom, zei hij, " + "moeten we nu echt naar huis voordat het donker wordt " * 2
        slow = back(cues("x", each=9000), [long])
        self.assertEqual(len(slow), 2)
        self.assertEqual(slow[0]["start"], 0)
        self.assertLessEqual(slow[0]["end"], slow[1]["start"] - 80)
        fast = back(cues("x", "y", each=1500, gap=100), [long, "Ja."])
        self.assertEqual(len(fast), 2)
        self.assertGreaterEqual(fast[0]["text"].count("\n"), 2)

    def test_starts_are_the_source_and_ends_leave_room(self):
        src = cues("One.", "Two.", each=5000, gap=4000)
        got = back(src, [" ".join(["abcdefg"] * 10) + "h", "Twee."])
        self.assertEqual([c["start"] for c in got][0], 0)
        self.assertEqual(got[-1]["start"], 5000)
        self.assertEqual(got[0]["end"], 80 * 1000 // 17)       # 17 characters per second
        near = back(cues("One.", "Two.", each=2000, gap=1000), ["x" * 60, "Twee."])
        self.assertEqual(near[0]["end"], 2000 - 80)


class Pairs(unittest.TestCase):
    def test_directions(self):
        # which models is the table's business (translate_models.py); what must hold for any table
        for source in tt.SOURCES:
            for target in tt.TARGETS:
                steps = translate_models.steps(source, target)
                if source == target:
                    self.assertIsNone(steps)
                    continue
                self.assertIn(len(steps), (1, 2), (source, target))
                for step in steps:
                    self.assertRegex(step.dir, r"^[a-z0-9][a-z0-9_-]*$")
                    self.assertRegex(step.token, r"^(>>[a-z_A-Z]+<<)?$")
        self.assertIsNone(tt.model_dirs("nld", "eng"))
        sums = Path(tt.__file__).with_name("translate-models.sha256").read_text().split()[1::2]
        self.assertEqual({name.split("/")[1] for name in sums}, set(translate_models.ALL_DIRS))
        for name in te.FILES:
            self.assertEqual(sum(x.endswith("/" + name) for x in sums), len(translate_models.ALL_DIRS), name)

    def test_glued_sentences_are_parted_also_in_capitals(self):
        cue = {"start": 0, "end": 1000, "text": "THE RESULT WAS FINE.WHY ASK? SEE WWW.EXAMPLE.COM IN THE U.S.A"}
        text = " ".join(line["text"] for line in tt.prepare([cue], False)).lower()
        self.assertIn("fine. why", text)
        self.assertIn("example.com", text)
        self.assertIn("u.s.a", text)

    def test_the_target_token_goes_before_the_pieces_as_one_token(self):
        seen = []

        class Pieces:
            def encode(self, t, out_type):
                return t.split()

            def decode(self, h):
                return " ".join(h)

        class Model:
            def translate_batch(self, batch, **kw):
                seen.extend(batch)
                return [type("R", (), {"hypotheses": [["x"]]}) for _ in batch]

        model = te.Marian.__new__(te.Marian)
        model.model, model.source, model.target = Model(), Pieces(), Pieces()
        model(["a b"], token=">>nld<<")
        model(["a b"])
        self.assertEqual(seen, [[">>nld<<", "a", "b", "</s>"], ["a", "b", "</s>"]])


if __name__ == "__main__":
    unittest.main()
