#!/usr/bin/env python3
"""Speech in other languages: the choice of language, the spelling for the refinement, the
cues made of the words, and what the worker accepts. All words are made up."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import align_transcribe as at  # noqa: E402
import align_worker as aw  # noqa: E402
import autosub  # noqa: E402


def heard(*codes, p=0.9):
    return [(c, p) for c in codes]


class Language(unittest.TestCase):
    def test_the_majority_wins(self):
        self.assertEqual(at.vote(heard("de", "de", "en", "de", "fr")), "deu")
        self.assertEqual(at.vote(heard("nn", "no", "no", "nn", "no")), "nor")

    def test_a_sure_piece_counts_for_more(self):
        self.assertEqual(at.vote([("en", 0.5), ("en", 0.6), ("en", 0.5), ("da", 0.99), ("da", 0.98)]), "dan")

    def test_in_doubt_the_label_decides(self):
        self.assertEqual(at.vote(heard("no", "no", "no", "da", "da"), "dan"), "dan")
        # mumbled Danish that whisper mostly takes for English
        self.assertEqual(at.vote(heard("en", "en", "en", "da", "da"), "dan"), "dan")
        self.assertEqual(at.vote(heard("no", "no", "no", "no", "no", "da"), "dan"), "nor")
        # a label we do not offer says nothing
        self.assertEqual(at.vote(heard("de", "de", "en"), "ita"), "deu")

    def test_a_language_that_is_not_offered(self):
        with self.assertRaises(at.LanguageNotSupported) as e:
            at.vote(heard("it", "it", "it", "en", "it"))
        self.assertEqual(e.exception.code, "ita")

    def test_letters_the_refiner_knows(self):
        self.assertEqual([at.plain_letters(w) for w in (" Blåbær.", "Straße", "søn", "l'été", "3rd")],
                         ["blabaer", "strasse", "son", "l'ete", ""])

    def test_english_keeps_its_file_name(self):
        d = Path("/x")
        self.assertEqual(at.cache_file(d, "a", "m", True).name, "a.m.refine.words.json")
        self.assertEqual(at.cache_file(d, "a", "m", False, "deu").name, "a.m.plain.deu.words.json")


class Cues(unittest.TestCase):
    words = [(" er", 1.0, 1.2, 0.9), (" um", 1.3, 1.5, 0.9), (" um", 1.6, 1.8, 0.9), (" geht.", 1.9, 2.1, 0.9)]

    def test_german_keeps_er_and_um(self):
        self.assertEqual(autosub.build_cues(self.words, "deu")[0][0]["text"], "er um um geht.")
        self.assertEqual(autosub.build_cues(self.words)[0][0]["text"], "geht.")


class Meta(unittest.TestCase):
    base = {"job_id": "j", "audio_sha256": "0" * 64, "method": "transcribe"}

    def test_language_and_hint(self):
        got = aw.validate_meta({**self.base, "language": "auto", "hint": "dan"})
        self.assertEqual((got["language"], got["hint"]), ("auto", "dan"))
        self.assertNotIn("language", aw.validate_meta(self.base))

    def test_anything_else_is_refused(self):
        for bad in ({"language": "ita"}, {"language": "nld"}, {"hint": "auto"}, {"language": ["deu"]}):
            with self.assertRaises(aw.BadRequest):
                aw.validate_meta({**self.base, **bad})


if __name__ == "__main__":
    unittest.main()
