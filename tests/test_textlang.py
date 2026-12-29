#!/usr/bin/env python3
"""The language of a subtitle from its common words. All text is made up."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import lang  # noqa: E402
import textlang  # noqa: E402

TEXTS = {
    "nld": ["Ik weet niet wat je bedoelt.", "Dat is niet waar.", "Waarom ben je hier?", "Hij heeft geen fiets.",
            "We moeten nog naar de winkel."],
    "eng": ["I don't know what you mean.", "That is not the point.", "Why are you here?", "We have to get the boat.",
            "It's about your garden."],
    "deu": ["Ich weiß nicht, was du meinst.", "Das ist kein Problem.", "Warum bist du hier?",
            "Wir haben auch noch etwas für dich.", "Sie kommt mit dem Zug."],
    "fra": ["Je ne sais pas ce que tu veux.", "C'est très bien pour nous.", "Vous êtes avec elle dans la maison?",
            "Il ne veut pas le voir.", "Oui, mais on est là."],
    "spa": ["No sé lo que quieres.", "Esto está muy bien para usted.", "¿Por qué estás aquí con el perro?",
            "Yo estoy como tú.", "Sí, pero no tiene una casa."],
    "swe": ["Jag vet inte vad du menar.", "Det är inte så här.", "Varför är du här nu?",
            "Vi ska också ha något från dig.", "Hon vill bara gå med mig."],
    "dan": ["Jeg ved ikke hvad du mener.", "Det er ikke noget af det.", "Hvorfor er du her nu?",
            "Vi skal også have noget fra dig.", "Hun vil bare gå med mig."],
    "nor": ["Jeg vet ikke hva du mener.", "Det er ikke noe av det.", "Hvorfor er du her nå?",
            "Vi skal også ha noe fra deg.", "Hun vil bare gå med meg."],
    "fin": ["En tiedä mitä sinä tarkoitat.", "Se ei ole niin.", "Miksi sinä olet täällä nyt?",
            "Me voimme tulla jos on aikaa.", "Hän on vain minun kanssa mutta ei nyt."],
}


class Detect(unittest.TestCase):
    def test_twenty_lines_of_every_language(self):
        for code, lines in TEXTS.items():
            with self.subTest(code=code):
                self.assertEqual(textlang.detect(lines * 4), code)

    def test_one_line_says_nothing(self):
        for code, lines in TEXTS.items():
            self.assertIsNone(textlang.detect(lines[:1]), code)

    def test_noise_says_nothing(self):
        self.assertIsNone(textlang.detect(["Blorp zang vrrm kadoef."] * 20))

    def test_twins_agree_with_each_other_only(self):
        self.assertTrue(textlang.agrees("dan", "nor"))
        self.assertTrue(textlang.agrees("swe", None))
        self.assertFalse(textlang.agrees("swe", "dan"))

    def test_the_written_forms_of_norwegian(self):
        for code in ("nb", "nn", "nob", "nno"):
            self.assertEqual(lang.normalize(code), "nor")


if __name__ == "__main__":
    unittest.main()
