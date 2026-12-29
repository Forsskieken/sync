#!/usr/bin/env python3
"""translate_text - everything about translating a subtitle that is plain text work.

The web service prepares the cues (prepare), the worker joins the prepared lines into whole
sentences, lets the model translate them and spreads the result over the lines again
(join_sentences, split_back), both judge the result (problems) and the web service makes
subtitle cues of it (assemble). No files, no network, no model: the worker imports this
without any package installed.

The model is Opus-MT: one small model per language pair, made for one sentence at a time and
without any context (docs/vertaal-meting-2026-12.md). Most rules here follow from that.
"""

import re
import unicodedata
from collections import Counter
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import textlang

MODEL = "opus-mt"
# Part of the key of kept results: raise it when a change here or in the engine gives another
# translation of the same lines.
VERSION = 1

SOURCES = ("eng", "swe", "nor", "dan", "fin", "deu", "fra", "spa")
TARGETS = ("nld", "eng")
_SHORT = {"eng": "en", "swe": "sv", "nor": "no", "dan": "da", "fin": "fi", "deu": "de", "fra": "fr", "spa": "es", "nld": "nl"}
# Danish and French have no good direct model to Dutch: by way of English.
_VIA_ENGLISH = ("dan", "fra")


def model_dirs(source: str, target: str) -> Optional[Tuple[str, ...]]:
    """The model directories to run one after the other, or None for a pair that is not offered."""
    if source not in SOURCES or target not in TARGETS or source == target:
        return None
    s, t = _SHORT[source], _SHORT[target]
    if target == "nld" and source in _VIA_ENGLISH:
        return (f"opus-{s}-en", "opus-en-nl")
    if target == "eng" and source == "nor":
        return ("opus-gmq-en",)          # the model for the Germanic languages of the north
    return (f"opus-{s}-{t}",)


ALL_DIRS = tuple(sorted({d for s in SOURCES for t in TARGETS for d in model_dirs(s, t) or ()}))

LINE_CHARS = 42
CPS = 17
GAP_MS, MIN_MS, MAX_CUE_MS = 80, 1000, 7000
MAX_UNIT = 4                 # lines in one sentence at most
UNIT_GAP_MS = 1500           # a longer silence ends the sentence
ARTICLES = {"nld": frozenset(("de", "het", "een")), "eng": frozenset(("a", "an", "the")),
            "deu": frozenset("der die das ein eine einen einem einer den dem".split()),
            "fra": frozenset("le la les un une des".split()),
            "spa": frozenset("el la los las un una".split()),
            "swe": frozenset(("en", "ett")), "nor": frozenset(("en", "ei", "et")), "dan": frozenset(("en", "et"))}

_SENTENCE_END = re.compile(r"""[.?!…]["'”’»)\]]*$""")
_SENTENCE_SPLIT = re.compile(r"""(?<=[.?!…])\s+(?=[^\W\d_a-zà-öø-ÿ]|[¿¡"“-])""")
_COMMA = re.compile(r"""[,;:]["'”’)\]]*$""")


def sentences(text: str) -> List[str]:
    return [p for p in _SENTENCE_SPLIT.split(text) if p.strip()] or [text]


def wrap(words: Sequence[str], articles: frozenset = ARTICLES["eng"], line_chars: int = LINE_CHARS) -> Optional[str]:
    """One or two lines of at most line_chars, broken near the middle and never right after an
    article. None when that cannot be done. A single word always fits."""
    whole = " ".join(words)
    if len(whole) <= line_chars or len(words) == 1:
        return whole
    best = None
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        if len(a) <= line_chars and len(b) <= line_chars and words[i - 1].lower().strip("\"'“”‘’()[]") not in articles:
            if best is None or abs(len(a) - len(b)) < best[0]:
                best = (abs(len(a) - len(b)), f"{a}\n{b}")
    return best[1] if best else None


def clean(text: str) -> str:
    """One line without control characters and without what a player reads as formatting."""
    kept = "".join(" " if c.isspace() else c for c in text
                   if c.isspace() or (unicodedata.category(c)[0] != "C" and c not in "<>{}"))
    return " ".join(kept.split())


# ------------------------------------------------------------------ names

# Capitalised in running text and yet to be translated: days, months, languages, peoples,
# countries, ranks, forms of address, exclamations, and the words of institutions. In the
# languages they are written with a capital in (English above all).
_NOT_NAMES = frozenset("""
I I'm I'll I've I'd Monday Tuesday Wednesday Thursday Friday Saturday Sunday January February March
April May June July August September October November December Christmas Easter God Lord Jesus Christ
English German French American British Dutch Danish Swedish Norwegian Finnish Spanish Italian Russian
Chinese Japanese European African Asian Latin Arab Arabic Jewish Christian Muslim
America England Britain Germany France Spain Italy Russia China Japan Europe Africa Asia Holland
Netherlands Denmark Sweden Norway Finland Iceland Greenland Belgium Poland Canada Mexico Australia India
Sverige Norge Danmark Deutschland Espana España Suomi
Mr Mrs Ms Miss Dr Sir Madam Ma'am Doctor Professor Nurse Captain Major General Colonel Lieutenant Sergeant
Corporal Private Commander Admiral Officer Detective Agent King Queen Prince Princess President Minister
Senator Judge Father Mother Brother Sister Mom Dad Mum Uncle Aunt Grandma Grandpa
Well Yeah Yes No Hey Okay OK Oh Ah Uh Um Hi Hello Please Thanks Sorry Wow Right Sure Come Now Why What
Air Force Army Navy Marine Marines Corps Division Squadron Regiment Hospital University College School
Police Department Center Centre Court Church Street Road Park Station Hotel Bank Club Company
First Second Third Fourth Fifth Sixth Seventh Eighth Ninth Tenth
Self Himself Herself Voice Additional Guard Man Woman Boy Girl Young Old The And Of
""".split())
_NOT_LOWER = frozenset(w.lower() for w in _NOT_NAMES)
# Names that are also a word. In a shouted subtitle they only get their capital where it is
# clearly a name. The second group is also a verb or a form of one ("you will"), so for those
# "no article in front" says nothing.
_WORD_NOUNS = frozenset("house foreman masters bishop rose wolf buck penny hope grace dawn frank art "
                        "hunter carter cook baker smith young white black brown green stone king page fox".split())
_WORD_VERBS = frozenset("will may chase burns mark bill pat sue drew trace rob wade".split())
_DETERMINERS = ("a ", "an ", "the ", "my ", "your ", "his ", "her ", "our ", "their ", "this ", "that ")

_WORD = re.compile(r"[^\W\d_][\w'’-]*")
# What starts a sentence, so a capital there says nothing: punctuation, a quote, a dash,
# two dashes, a speaker's "NAME:".
_BREAK = re.compile(r"""[.?!…:"“”«»¿¡]+|--|—|–|(?:^|\s)-\s*""")


def cast_names(roles: Iterable[str]) -> List[str]:
    """The names of characters as Jellyfin lists them ("Dr. Ada Quill") as loose words."""
    out = []
    for role in roles:
        for w in _WORD.findall(role if isinstance(role, str) else ""):
            if 1 < len(w) <= 40 and w[0].isupper() and w.lower() not in _NOT_LOWER and w not in out:
                out.append(w)
    return out[:200]


def find_names(texts: Iterable[str], cast: Sequence[str] = (), source: str = "eng") -> frozenset:
    """The words that must come back as they are: characters from the cast, and words with a
    capital in the middle of a sentence that never appear without one. Not for German, which
    writes every noun with a capital."""
    mid, low, seen = Counter(), Counter(), Counter()
    for text in texts:
        for piece in _BREAK.split(text):
            for n, word in enumerate(_WORD.findall(piece)):
                word = re.sub(r"['’]s$", "", word)
                seen[word] += 1
                if word[0].islower():
                    low[word] += 1
                elif n and len(word) > 1 and word.lower() not in _NOT_LOWER and not word.isupper():
                    mid[word] += 1
    found = {c for c in cast if seen[c] and c.lower() not in _NOT_LOWER}
    if source != "deu":
        found |= {w for w in mid if not low[w.lower()]}
    return frozenset(found)


def missing_names(source: str, out: str, names: Iterable[str]) -> List[str]:
    """The names that are in `source` and not in its translation."""
    return sorted(n for n in names if re.search(rf"\b{re.escape(n)}\b", source)
                  and not re.search(rf"\b{re.escape(n)}", out))


# Names these models copy unchanged; used in place of one they translated.
_STAND_INS = ("Peter", "Thomas", "Robert", "Daniel", "David", "Michael", "Martin", "Simon")


def stand_in(text: str, names: Sequence[str], whole: str) -> Tuple[str, List[Tuple[str, str]]]:
    """text with every name of `names` replaced by a name that occurs nowhere in `whole`, and
    the pairs to put back."""
    free = [s for s in _STAND_INS if s not in whole]
    pairs = list(zip(free, names))
    for sub, name in pairs:
        text = re.sub(rf"\b{re.escape(name)}\b", sub, text)
    return text, pairs


def put_back(out: str, pairs: List[Tuple[str, str]]) -> Optional[str]:
    """out with the real names again, or None when the model lost a stand-in too."""
    if not all(sub in out for sub, _ in pairs):
        return None
    for sub, name in pairs:
        out = out.replace(sub, name)
    return out


# ------------------------------------------------------------------ cues to lines

_AD = re.compile(r"opensubtitles|addic7ed|subscene|podnapisi|yify|yts\.|"
                 r"\b(subtitles?|captions?|sync(ed)?( and corrected)?|ripped|encoded)\s+(by|from|downloaded)\b|"
                 r"\bcaptioned by\b|\b(ondertiteling|ondertiteld|undertext(er|ning)|untertitel|sous-titr\w+)\b.{0,20}\b(door|av|von|par)\b",
                 re.I)
_POSITION = re.compile(r"\{\\an\d\}")
_CURLY = re.compile(r"\{[^{}]*\}")
_TAG = re.compile(r"<[^<>]*>")
_ITALIC = re.compile(r"\s*(?:\{\\an\d\})?\s*<i>((?:(?!</?i>).)*)</i>\s*", re.S | re.I)
_SOUND = re.compile(r"\[[^\[\]]*\]|\([^()]*\)")
# "JAN:" or "GUARD 2:" at the start of a line; only all capitals, so "He said:" stays.
_SPEAKER = re.compile(r"^(\s*(?:[-–—]\s*)?)(?=[^:\n]*[^\W\d_a-zà-öø-ÿ]{2})[^\Wa-zà-öø-ÿ_][^a-zà-öø-ÿ:\n]{0,30}:(?=\s|$)", re.M)
_DASH = re.compile(r"^\s*[-–—](?!-)\s*")
_INLINE_DASH = re.compile(r"(?<=[.?!…\"”])\s+[-–—](?!-)\s*(?=\S)")
_NOTES = re.compile(r"[♪♫♬]+|^\s*#|#\s*$")
# "normal.why do": a sentence glued to the next one. Two letters on both sides, so that
# "U.S.A" stays, and not before what ends a web address. Either case: this runs before a
# file in capitals is lowered.
_GLUED = re.compile(r"(?<=[a-zà-öø-ÿ]{2}[.?!])(?!(?:com|org|net|nl|tv)\b)(?=[^\W\d_]{2})", re.IGNORECASE)


def is_shouting(texts: Iterable[str]) -> bool:
    """At least 60 % of all letters are capitals: the whole subtitle is written that way."""
    letters = [c for t in texts for c in _TAG.sub("", t) if c.isalpha()]
    return bool(letters) and sum(c.isupper() for c in letters) >= 0.6 * len(letters)


def lower_shouting(text: str, cast: Sequence[str], source: str, sentence_start: bool) -> str:
    """Capitals to ordinary letters: a capital at the start of a sentence, for "I", for the
    names of the cast and the form of address in front of a name."""
    text = text.lower()
    if source == "eng":
        text = re.sub(r"\bi\b", "I", text)
    for name in cast:
        low, cap = name.lower(), name[0].upper() + name[1:].lower()
        pattern = re.compile(rf"\b{re.escape(low)}\b")

        def named(m, low=low, cap=cap):
            before, after = text[:m.start()], text[m.end():]
            if low not in _WORD_NOUNS and low not in _WORD_VERBS:
                return cap
            if re.search(r"\b(dr|mr|mrs|ms)\.\s+$", before):
                return cap
            start = not before.strip(" -\"“'") or re.search(r"[.?!…]\s+$", before)
            if start and after.startswith(","):
                return cap
            if low in _WORD_NOUNS and not before.endswith(_DETERMINERS):
                return cap
            return low

        text = pattern.sub(named, text)
    text = re.sub(r"\b(mr|mrs|ms|dr)\.", lambda m: m[1].capitalize() + ".", text)

    def capital(m):
        if m.start() == 0 and not sentence_start:
            return m[0]
        return m[1] + m[2].upper()

    return re.sub(r"""(^["“'¿¡\s-]*|(?<!\bMr\.)(?<!\bDr\.)(?<!\bMs\.)(?<!\bMrs\.)[.?!…]["”']?\s+["“'¿¡]*|\s-\s?|["“])([^\W\d_])""",
                  capital, text)


def _parts(text: str) -> List[Tuple[bool, str]]:
    """[(has a dash, text)]: one per speaker."""
    text = _INLINE_DASH.sub("\n- ", text) if _DASH.match(text) else text
    out: List[Tuple[bool, List[str]]] = []
    for row in text.split("\n"):
        dash = bool(_DASH.match(row))
        row = _DASH.sub("", row).strip()
        if dash or not out:
            out.append((dash, [row]))
        else:
            out[-1][1].append(row)
    return [(dash, " ".join(r for r in rows if r)) for dash, rows in out if any(rows)]


def prepare(cues: List[dict], sounds: bool, source: str = "eng", cast: Sequence[str] = ()) -> List[dict]:
    """The lines to translate, numbered from 0. Per line: i, cue (index in cues), text, more
    (the sentence goes on in the next line) and how it was laid out (assemble puts that back).
    sounds: whether "[door slams]" and "JAN:" stay in."""
    shouting = is_shouting(c["text"] for c in cues)
    lines: List[dict] = []
    ended = True
    for k, cue in enumerate(cues):
        raw = cue["text"].replace("\r", "")
        if _AD.search(_TAG.sub("", raw)):
            continue
        position = _POSITION.search(raw)
        italic = bool(_ITALIC.fullmatch(raw))
        text = _TAG.sub("", _CURLY.sub("", raw))
        # counted before the sounds go: of two speakers one may only be a sound
        speakers = len(_parts(text))
        if not sounds:
            text = _SPEAKER.sub(r"\1", _SOUND.sub(" ", text))
        parts = []
        for dash, part in _parts(text):
            music = bool(_NOTES.search(part))
            part = clean(_GLUED.sub(" ", _NOTES.sub(" ", part) if music else part))
            if not any(c.isalnum() for c in part):
                continue
            if shouting:
                part = lower_shouting(part, cast, source, ended or dash)
            ended = bool(_SENTENCE_END.search(part))
            parts.append((dash, music, part))
        for dash, music, part in parts:
            lines.append({"i": len(lines), "cue": k, "text": part[:500], "more": False, "dash": dash,
                          "speakers": speakers, "music": music, "italic": italic,
                          "position": position[0] if position else ""})
    for a, b in zip(lines, lines[1:]):
        a["more"] = (not _SENTENCE_END.search(a["text"]) and a["cue"] != b["cue"]
                     and not (a["dash"] or b["dash"] or a["music"] or b["music"])
                     and cues[b["cue"]]["start"] - cues[a["cue"]]["end"] <= UNIT_GAP_MS)
    return lines


# ------------------------------------------------------------------ sentences

def join_sentences(lines: List[dict]) -> List[List[dict]]:
    """The lines grouped into units that are translated as one piece."""
    units: List[List[dict]] = []
    run: List[dict] = []
    for line in lines:
        run.append(line)
        if not line["more"] or len(run) >= MAX_UNIT:
            units.append(run)
            run = []
    if run:
        units.append(run)
    return units


def split_back(text: str, sources: Sequence[str]) -> Optional[List[str]]:
    """The translation of joined lines over those lines again: in proportion to their length,
    at a comma when one is near. None when there are fewer words than lines."""
    n = len(sources)
    if n == 1:
        return [text]
    words = text.split()
    if len(words) < n:
        return None
    total, done, cuts = sum(len(s) for s in sources), 0, [0]
    for k, source in enumerate(sources[:-1], 1):
        done += len(source)
        goal = round(len(words) * done / total)
        lo, hi = cuts[-1] + 1, len(words) - (n - k)
        commas = [e for e in range(max(lo, goal - 2), min(hi, goal + 2) + 1) if _COMMA.search(words[e - 1])]
        cuts.append(min(commas, key=lambda e: abs(e - goal)) if commas else max(lo, min(hi, goal)))
    cuts.append(len(words))
    return [" ".join(words[a:b]) for a, b in zip(cuts, cuts[1:])]


# ------------------------------------------------------------------ checks

_NUMBER = re.compile(r"\d+(?:[.,:]\d+)*")
_LEFTOVER = re.compile(r"\d+\s*\||^\s*(vertaling|translation)\s*:", re.I)


def _numbers(text: str) -> List[str]:
    return [re.sub(r"\D", "", n) for n in _NUMBER.findall(text)]


def doubtful(source: str, out: str, names: Iterable[str]) -> Optional[str]:
    """Why the translation of one unit is doubtful, or None."""
    if len(source) >= 15 and not 0.35 * len(source) <= len(out) <= 3 * len(source):
        return "length"
    # the known fault of this kind of model: the second sentence is gone
    if len(sentences(source)) >= 2 and len(sentences(out)) == 1 and len(out) < 0.7 * len(source):
        return "sentence lost"
    if len(source.split()) > 3 and source.lower() == out.lower():
        return "not translated"
    have = "".join(_numbers(out))
    if any(n not in have for n in _numbers(source)):
        return "number lost"
    if _LEFTOVER.search(out):
        return "model leftovers"
    if missing_names(source, out, names):
        return "name lost"
    return None


def problems(lines: List[dict], out: Dict[int, str], target: str, names: Iterable[str]) -> Tuple[List[str], List[int]]:
    """(why no file may be written, the first line of every doubtful unit). Judged per unit,
    since split_back moves words between the lines of one sentence."""
    hard: List[str] = []
    lost = [x["i"] for x in lines if not out.get(x["i"], "").strip()]
    if lost:
        hard.append(f"{len(lost)} regels kwamen niet of leeg terug")
    found = textlang.detect(out.values())
    if not textlang.agrees(target, found):
        hard.append(f"het resultaat is niet in de gevraagde taal (lijkt {found})")
    check: List[int] = []
    previous: List[Tuple[str, str]] = []
    for unit in join_sentences(lines):
        source = " ".join(x["text"] for x in unit)
        got = " ".join(out.get(x["i"], "") for x in unit).strip()
        previous = previous[-2:] + [(source, got)]
        same = len(previous) == 3 and len({g for _, g in previous}) == 1 and len({s for s, _ in previous}) == 3
        if got and (same or doubtful(source, got, names)):
            check.append(unit[0]["i"])
    return hard, check


# ------------------------------------------------------------------ lines to cues

def _lines_of(words: List[str], articles: frozenset) -> str:
    """At most two lines when that can be done, else as many as it takes."""
    two = wrap(words, articles)
    if two is not None:
        return two
    out, row = [], ""
    for w in words:
        if row and len(row) + 1 + len(w) > LINE_CHARS:
            out.append(row)
            row = w
        else:
            row = f"{row} {w}".lstrip()
    return "\n".join(out + [row])


def _dress(text: str, line: dict) -> str:
    if line["music"]:
        text = f"♪ {text} ♪"
    return text


def assemble(lines: List[dict], out: Dict[int, str], cues: List[dict], target: str) -> List[dict]:
    """[{start, end, text}] of the translated lines, at the times of the source. A start is
    never moved; an end may run on to give time to read, up to 80 ms before the next cue."""
    articles = ARTICLES[target]
    per_cue: Dict[int, List[dict]] = {}
    for line in lines:
        if out.get(line["i"], "").strip():
            per_cue.setdefault(line["cue"], []).append(line)
    order = sorted(per_cue, key=lambda k: (cues[k]["start"], k))
    result: List[dict] = []
    for n, k in enumerate(order):
        here = per_cue[k]
        start, end = cues[k]["start"], cues[k]["end"]
        first = here[0]
        texts = [clean(out[x["i"]]) for x in here]
        chars = sum(len(t) for t in texts)
        room = next((cues[j]["start"] - GAP_MS for j in order[n + 1:] if cues[j]["start"] > start), start + MAX_CUE_MS)
        end = max(end, min(start + chars * 1000 // CPS, room, start + MAX_CUE_MS))

        def wrapped(body: str, line: dict = first) -> str:
            if line["italic"]:
                body = f"<i>{body}</i>"
            return line["position"] + body

        if first["speakers"] >= 2 and len(here) >= 2:
            body = "\n".join(_lines_of((("- " if x["dash"] else "") + _dress(t, x)).split(), articles)
                             for x, t in zip(here, texts))
            result.append({"start": start, "end": end, "text": wrapped(body)})
            continue
        # one speaker left (the other was only a sound): no dash needed
        dash = "- " if first["dash"] and first["speakers"] < 2 else ""
        words = (dash + " ".join(texts)).split()
        if wrap(words, articles) is None and len(words) > 1:
            # too long for two lines: two cues when both get at least a second
            half = min(range(1, len(words)), key=lambda i: abs(len(" ".join(words[:i])) - len(" ".join(words)) / 2)
                       - (8 if _COMMA.search(words[i - 1]) else 0))
            a, b = words[:half], words[half:]
            middle = start + (end - start) * len(" ".join(a)) // len(" ".join(words))
            if middle - start >= MIN_MS and end - middle >= MIN_MS:
                result.append({"start": start, "end": middle - GAP_MS,
                               "text": wrapped(_dress(_lines_of(a, articles), first))})
                result.append({"start": middle, "end": end, "text": wrapped(_dress(_lines_of(b, articles), first))})
                continue
        result.append({"start": start, "end": end, "text": wrapped(_dress(_lines_of(words, articles), first))})
    return result
