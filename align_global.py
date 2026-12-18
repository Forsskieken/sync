"""align_global - lay a whole subtitle against a whole transcript, in one go.

Pure Python, no torch: the transcript (a time for every spoken word, from
align_transcribe.py) goes in, the answer per cue comes out in the same shape the
per-cue route produces (`status`, `spoken_start`, `spoken_end`), so align_rules
(guessing from the neighbours, outliers), align_shape (jumps, frame rate), the page
and the saving work on it unchanged.

Why this should avoid "good - wrong - good": the per-cue route looks for every cue on
its own in a window, so one cue that scores "ok" in the wrong place breaks the row. Here
the words of the subtitle and of the transcript are matched once, as two sequences, and a
match is always in order: a cue can never end up before its predecessor, and a jump or a
frame-rate error is simply a different offset per stretch, nothing has to be searched.

The matching is difflib.SequenceMatcher from the standard library with autojunk off
(autojunk would throw away the most frequent words, "the" and "you", which is exactly
what carries a sentence). If it ever turns out to go wrong on repeated short lines
("Dean!", "What?") the next step is Needleman-Wunsch with numpy, but not before.
"""

import difflib
import re
from typing import Dict, List, Optional, Sequence, Tuple

from align_core import clean_text, make_cue

# (word, start s, end s, probability) as faster-whisper gives it.
Word = Tuple[str, float, float, float]

# ok: a cue of one or two words must be matched completely; a longer one needs at least two
# words and half of them. Below that the cue is "unsure": something matched, not enough.
MIN_OK_WORDS = 2
MIN_OK_RATIO = 0.5
SHORT_CUE_WORDS = 2
# A result shorter than this, or longer than this many times the cue, is not believed: the
# cue keeps its own duration at the new start. (Blueprint 2026-12-18.)
MIN_SPOKEN_S = 0.5
MAX_STRETCH = 2.0
# Whisper sometimes falls into a loop on music or silence and writes the same word over and
# over. Such a stretch is not speech and must not become an anchor.
LOOP_MIN_REPEATS = 30
# Below this share of matched cues the subtitle very probably is not the one for this audio.
MIN_MATCHED_SHARE = 0.20

_ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
         "sixteen seventeen eighteen nineteen").split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def number_words(n: int) -> Optional[List[str]]:
    """0-100 and the years 1100-2099 as words; None for anything else (such a word then
    does not count, on either side, rather than being guessed at)."""
    if 0 <= n < 20:
        return [_ONES[n]]
    if n < 100:
        return [_TENS[n // 10]] + ([_ONES[n % 10]] if n % 10 else [])
    if n == 100:
        return ["one", "hundred"]
    if 1100 <= n <= 2099:
        if n % 1000 == 0:
            return [_ONES[n // 1000], "thousand"]
        if 2000 < n < 2010:
            return ["two", "thousand"] + number_words(n % 100)
        hi, lo = divmod(n, 100)
        head = number_words(hi)
        if lo == 0:
            return head + ["hundred"]
        tail = number_words(lo) if lo >= 10 else ["oh"] + number_words(lo)
        return head + tail
    return None


_SPLIT = re.compile(r"[\s\-–—/]+")


def norm_words(text: str) -> List[str]:
    """The words that count as speech, lower case, no punctuation. The same function for the
    subtitle and for the transcript, or they would not match each other. A bracketed sound
    ("[door slams]") is not speech, digits become words when the table has them."""
    out: List[str] = []
    for tok in _SPLIT.split(clean_text(text).lower()):
        tok = re.sub(r"[^a-z0-9']", "", tok).strip("'")
        if not tok:
            continue
        if tok.isdigit():
            out.extend(number_words(int(tok)) or [])
        elif not re.search(r"\d", tok):
            out.append(tok)
        # a mix of letters and digits ("3rd", "5pm") is dropped: it cannot be said from a table
    return out


def transcript_words(words: Sequence[Word]) -> Tuple[List[str], List[Tuple[float, float, float]]]:
    """Normalised words with their times. One written word can become several ("twenty-one",
    "1984"); they share the time of the original, divided evenly."""
    toks: List[str] = []
    times: List[Tuple[float, float, float]] = []
    for w, s, e, p in words:
        parts = norm_words(w)
        if not parts:
            continue
        step = max(0.0, e - s) / len(parts)
        for n, part in enumerate(parts):
            toks.append(part)
            times.append((s + n * step, s + (n + 1) * step, p))
    return toks, times


def drop_loops(words: Sequence[Word]) -> Tuple[List[Word], List[float]]:
    """Removes runs of the same word of LOOP_MIN_REPEATS or more (whisper's repetition loop);
    returns the rest and the start time of every run removed, for the log."""
    keep: List[Word] = []
    loops: List[float] = []
    i = 0
    norm = [" ".join(norm_words(w[0])) for w in words]
    while i < len(words):
        j = i
        while j + 1 < len(words) and norm[j + 1] == norm[i] and norm[i]:
            j += 1
        if j - i + 1 >= LOOP_MIN_REPEATS:
            loops.append(words[i][1])
        else:
            keep.extend(words[i:j + 1])
        i = j + 1
    return keep, loops


def align(cues: Sequence[dict], words: Sequence[Word]) -> Tuple[List[dict], dict]:
    """(results, stats). `cues` is [{i, start, end, text}] (ms); `results` has one dict per
    cue: {i, status, spoken_start, spoken_end, confidence, reason} with ms integers, the same
    protocol the per-cue route uses. `stats` is for the log line and the callers' WARNs."""
    clean, loops = drop_loops(words)
    tr_words, tr_times = transcript_words(clean)

    # Flatten the subtitle: every spoken word with the position of its cue.
    sub_words: List[str] = []
    owner: List[int] = []
    kinds: Dict[int, Optional[str]] = {}
    per_cue: Dict[int, int] = {}
    for n, c in enumerate(cues):
        made = make_cue(n, c["start"], c["end"], c["text"])
        ws = [] if made.kind else norm_words(c["text"])
        kinds[n] = made.kind or (None if ws else "empty")
        per_cue[n] = len(ws)
        sub_words.extend(ws)
        owner.extend([n] * len(ws))

    # sub index -> transcript index, from the matching blocks
    link: Dict[int, int] = {}
    if sub_words and tr_words:
        sm = difflib.SequenceMatcher(None, sub_words, tr_words, autojunk=False)
        for a, b, size in sm.get_matching_blocks():
            for k in range(size):
                link[a + k] = b + k

    first_index: Dict[int, int] = {}
    for idx, n in enumerate(owner):
        first_index.setdefault(n, idx)

    results: List[dict] = []
    counts = {"ok": 0, "onzeker": 0, "niet_gevonden": 0, "niet_gesproken": 0}
    for n, c in enumerate(cues):
        i = c.get("i", n)
        total = per_cue[n]
        if kinds[n] is not None or total == 0:
            results.append({"i": i, "status": "niet_gesproken", "spoken_start": None, "spoken_end": None,
                            "confidence": None, "reason": kinds[n] or "empty"})
            counts["niet_gesproken"] += 1
            continue
        base = first_index[n]
        hits = [(p, link[base + p]) for p in range(total) if (base + p) in link]
        if not hits:
            results.append({"i": i, "status": "niet_gevonden", "spoken_start": None, "spoken_end": None,
                            "confidence": None, "reason": "no_match"})
            counts["niet_gevonden"] += 1
            continue
        matched = len(hits)
        good = (matched == total) if total <= SHORT_CUE_WORDS else (matched >= MIN_OK_WORDS and matched / total >= MIN_OK_RATIO)
        start_s, end_s = _span(hits, total, tr_times)
        conf = sum(tr_times[t][2] for _, t in hits) / matched
        if not good:
            results.append({"i": i, "status": "onzeker", "spoken_start": _ms(start_s), "spoken_end": _ms(end_s),
                            "confidence": round(conf, 3), "reason": f"matched {matched}/{total} words"})
            counts["onzeker"] += 1
            continue
        dur_s = max(0.0, end_s - start_s)
        orig_s = max(0, c["end"] - c["start"]) / 1000
        if dur_s < MIN_SPOKEN_S or (orig_s > 0 and dur_s > MAX_STRETCH * orig_s):
            end_s = start_s + orig_s
        results.append({"i": i, "status": "ok", "spoken_start": _ms(start_s), "spoken_end": _ms(end_s),
                        "confidence": round(conf, 3), "reason": ""})
        counts["ok"] += 1

    spoken_cues = len(cues) - counts["niet_gesproken"]
    matched_cues = counts["ok"] + counts["onzeker"]
    stats = {"words": len(tr_words), "ok": counts["ok"], "unsure": counts["onzeker"],
             "not_found": counts["niet_gevonden"], "not_spoken": counts["niet_gesproken"],
             "matched_cues": matched_cues, "spoken_cues": spoken_cues, "loops": loops,
             "matched_share": matched_cues / spoken_cues if spoken_cues else 1.0}
    return results, stats


def _ms(seconds: float) -> int:
    return int(round(seconds * 1000))


def _span(hits: List[Tuple[int, int]], total: int, times: List[Tuple[float, float, float]]) -> Tuple[float, float]:
    """Start and end in seconds of a cue from its matched words. Words of the cue that did not
    match are given the average duration of a word in this cue, in front of the first match and
    behind the last one, so the span covers the whole line and not only what was recognised."""
    p_first, t_first = hits[0]
    p_last, t_last = hits[-1]
    s0, e_last = times[t_first][0], times[t_last][1]
    covered = p_last - p_first + 1
    avg = (e_last - s0) / covered if e_last > s0 else 0.0
    if avg <= 0:
        avg = sum(times[t][1] - times[t][0] for _, t in hits) / len(hits)
    # A word is never faster than 0.1 s nor slower than 1 s on average: the matched words of a cue
    # can be far apart (a long pause in the middle), which would put the guess for the missing
    # ones seconds before the first match.
    avg = min(1.0, max(0.1, avg))
    return s0 - p_first * avg, e_last + (total - 1 - p_last) * avg
