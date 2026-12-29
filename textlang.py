#!/usr/bin/env python3
"""textlang - which language a subtitle is in, told from common words.

Used where the label is missing or wrong, and to see that a translation is in the language it
was asked in. A guess on purpose: a handful of frequent words per language is enough for a
whole subtitle and says nothing about one line, so it answers None when in doubt.

Pure table work: no files, no network, no other module of this project.
"""

import re
from typing import Iterable, Optional

# About 35 very frequent words per language, chosen to overlap as little as possible.
_WORDS = {
    "nld": "de het een ik je niet dat is en van wat maar met voor zijn hij ze naar ook nog wel geen "
           "hoe waarom moet heb heeft ben hier daar niets iets gaan weet",
    "eng": "the you and that it is of to what this not have are we with for be your know was they "
           "there but just do don't i'm it's can get about here",
    "deu": "der die das ich nicht und ist ein eine du es wir sie mit auf für was aber auch noch "
           "wie warum haben bin hier nichts etwas weiß kein dich mich",
    "fra": "le la les je tu vous nous pas est et un une des que qui ne ce c'est pour dans avec mais "
           "il elle on ça suis très bien oui non",
    "spa": "el los las que de no es y un una por qué con para pero yo tú usted está estoy lo se "
           "me como aquí bien sí muy tiene esto",
    "swe": "och jag det att inte du är en ett som på för med har vi han hon vad så om men kan "
           "ska dig mig här nu bara vill varför något också från",
    "dan": "og jeg det at ikke du er en et som på til med har vi han hun hvad så men kan skal dig "
           "mig her nu bare vil hvorfor noget også fra af",
    "nor": "og jeg det å ikke du er en et som på til med har vi han hun hva så men kan skal deg "
           "meg her nå bare vil hvorfor noe også fra av",
    "fin": "ja on ei se että en olen sinä minä hän me te he mitä miksi niin mutta kun jos tämä "
           "nyt vain voi ole kanssa sitä minun sinun täällä joo",
}
_SETS = {lang: frozenset(words.split()) for lang, words in _WORDS.items()}
# Written Danish and Norwegian are too alike to tell apart this way; there the label decides.
_TWINS = {"dan": "nor", "nor": "dan"}
# Under 20 words is a line or two, not a subtitle.
MIN_WORDS, MIN_HITS, MIN_SHARE, MARGIN = 20, 8, 0.12, 1.2

_TOKEN = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)?")


def detect(texts: Iterable[str]) -> Optional[str]:
    """The ISO 639-2/T code of the language of these texts together, or None."""
    words = [w.lower().replace("’", "'") for t in texts for w in _TOKEN.findall(t)]
    if len(words) < MIN_WORDS:
        return None
    hits = {lang: sum(w in s for w in words) for lang, s in _SETS.items()}
    best = max(hits, key=hits.get)
    other = max(n for lang, n in hits.items() if lang != best and lang != _TWINS.get(best))
    if hits[best] < MIN_HITS or hits[best] < MIN_SHARE * len(words) or hits[best] < MARGIN * other:
        return None
    return best


def agrees(label: Optional[str], found: Optional[str]) -> bool:
    """Whether what was found in the text goes with the label. Nothing found agrees with all."""
    return found is None or found == label or _TWINS.get(found) == label
