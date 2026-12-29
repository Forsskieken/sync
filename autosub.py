"""autosub - a subtitle made from the spoken words, "X.AUTO.en.srt".

The GPU or CPU worker writes the episode out (method "transcribe"); this module turns the words
into readable cues, writes the file and tells Jellyfin. No web code: app.py has the routes.

One place per run and no fallback: a CPU run takes about as long as the episode and gives less,
so it only happens when the user asks for it.

Log lines carry names, counts and reasons, never text from the subtitle.
"""

import asyncio
import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import align_global
import align_job
import lang
import notify
import player
import syncfiles
import translate_text

log = logging.getLogger("autosub")

KEY = syncfiles.Key("eng", False, False)

# What a worker may send. Its answer is input from the network like any other. An episode has
# 3000 to 8000 words and a long film some 20000; 64 characters is far beyond any spoken word.
MAX_WORDS = 200_000
MAX_WORD_CHARS = 64
SLACK_S = 5.0               # a last word may end a little after what the container calls the end
MAX_BACK_S = 5.0            # starts that run back this little are put right, further is an error

# Readable cues: the usual subtitle norms, and the values align_rules uses for margins.
LINE_CHARS = 42
MAX_CUE_MS = 7000
PAUSE_MS = 700              # a longer silence starts a new cue
LEAD_MS, TAIL_MS, MIN_MS, GAP_MS = 150, 400, 1000, 80
CPS = 17
# Two cues never start closer together than this, so that each is on screen at all.
MIN_STEP_MS = 200
# A cut after a comma or before a conjunction is only taken when the first piece is at least
# this long: "Well," on its own helps nobody.
MIN_PIECE_CHARS = 20
# Starting value, to be calibrated against a good subtitle (docs/autosub-meting-2026-12.md).
LOW_CONFIDENCE = 0.25
# A cue shorter than this is a flash; it goes together with the next one when both fit.
SHORT_MS = 1000
# Shortening (_shorten): what is said again at once is written once, up to this many words.
MAX_AGAIN = 4
REPEAT_LIMIT = 3            # this many identical cues in a row: whisper is stuck on music

_ABBREVIATIONS = {"mr.", "mrs.", "ms.", "dr.", "st.", "vs."}
_SENTENCE_END = re.compile(r"""[.?!…]["'”’)\]]*$""")
_COMMA = re.compile(r"""[,;:]["'”’)\]]*$""")
_CONJUNCTIONS = {"and", "but", "or", "that", "to", "of"}
_ARTICLES = {"a", "an", "the"}
# A cue that ends on one of these leaves the reader hanging.
_LEANING = _ARTICLES | _CONJUNCTIONS | set("about with for from in on at by into my your his her our their".split())
# Sounds, not words: nobody misses them in a subtitle.
_FILLERS = {"uh", "um", "uhm", "erm", "er"}
# Said twice these can be correct English ("that that is", "had had").
_MAY_DOUBLE = {"that", "had", "is"}
# "Well, well, well." is an expression of its own.
_SAYINGS = {"well"}
_NUMBERS = set("oh zero one two three four five six seven eight nine ten hundred thousand million".split())
# Pieces whisper gives without a space in front that belong to the word before ("-one", "'s").
_GLUE = "-'’%,."


class BadTranscript(Exception):
    """What the worker sent is not usable; nothing is written."""


class Stopped(Exception):
    """The user tapped Stop. Not a ValueError: align_job takes that for a broken connection."""


class Failed(Exception):
    """The run cannot give a subtitle; the message is what the page shows (Dutch)."""


# ------------------------------------------------------------------ what came in

def _number(v, lo: float, hi: float) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and lo <= v <= hi


def _clean(word: str) -> str:
    """Without control characters and without what a player reads as formatting. The space in
    front stays: it says that this is a word of its own."""
    kept = "".join(" " if c.isspace() else c for c in word
                   if c.isspace() or (unicodedata.category(c)[0] != "C" and c not in "<>{}"))
    text = " ".join(kept.split())
    return (" " + text if kept.startswith(" ") else text) if text else ""


def check_words(raw: list, duration_s: float) -> List[align_global.Word]:
    """[[word, start s, end s, probability]] from a worker, checked and cleaned.
    Raises BadTranscript; its message never holds a word."""
    if not isinstance(raw, list) or len(raw) > MAX_WORDS:
        raise BadTranscript(f"not a list of at most {MAX_WORDS} words")
    limit = duration_s + SLACK_S
    out: List[align_global.Word] = []
    last = 0.0
    for n, item in enumerate(raw):
        if not (isinstance(item, (list, tuple)) and len(item) == 4 and isinstance(item[0], str)):
            raise BadTranscript(f"word {n} is not [word, start, end, probability]")
        word, start, end, p = item
        if len(word) > MAX_WORD_CHARS:
            raise BadTranscript(f"word {n} is longer than {MAX_WORD_CHARS} characters")
        if not (_number(start, 0, limit) and _number(end, 0, limit) and _number(p, 0, 1)):
            raise BadTranscript(f"word {n} has a time or probability that cannot be")
        if end < start:
            raise BadTranscript(f"word {n} ends before it starts")
        if start < last:
            if last - start > MAX_BACK_S:
                raise BadTranscript(f"word {n} starts more than {MAX_BACK_S:g} s before the word before it")
            start, end = last, max(end, last)
        last = start
        text = _clean(word)
        if text:
            out.append((text, float(start), float(end), float(p)))
    return out


# ------------------------------------------------------------------ words to cues

def _text(tokens: list) -> str:
    return " ".join(t[0] for t in tokens)


def _bare(token: str) -> str:
    return token.lower().strip("\"'“”‘’()[]")


def _wrap(tokens: list, articles: frozenset = _ARTICLES) -> Optional[str]:
    """translate_text.wrap on the words of these tokens."""
    return translate_text.wrap([t[0] for t in tokens], articles, LINE_CHARS)


def _cut(tokens: list, articles: frozenset = _ARTICLES, conjunctions: set = _CONJUNCTIONS,
         leaning: set = _LEANING) -> int:
    """How many words of a sentence go in the next cue: all of them when they fit. Otherwise
    the sentence is divided in pieces of about the same length, rather than one full cue and a
    leftover: at the comma or else before the conjunction nearest to that length."""
    fits = []
    for i in range(1, len(tokens) + 1):
        if i > 1 and (len(_text(tokens[:i])) > 2 * LINE_CHARS + 1 or tokens[i - 1][2] - tokens[0][1] > MAX_CUE_MS):
            break
        if _wrap(tokens[:i], articles) is not None:
            fits.append(i)
    longest = fits[-1]
    if longest == len(tokens):
        return longest
    whole = len(_text(tokens))
    goal = whole / math.ceil(whole / (2 * LINE_CHARS + 1))
    if goal > len(_text(tokens[:longest])):
        goal = len(_text(tokens[:longest]))     # slow speech: the time was the limit, not the text

    def off(i):
        return abs(len(_text(tokens[:i])) - goal)

    worth = [i for i in fits if len(_text(tokens[:i])) >= MIN_PIECE_CHARS]
    for good in (lambda i: _COMMA.search(tokens[i - 1][0]), lambda i: _bare(tokens[i][0]) in conjunctions):
        found = [i for i in worth if good(i)]
        if found:
            return min(found, key=off)
    worth = [i for i in worth if _bare(tokens[i - 1][0]) not in leaning] or worth
    return min(worth, key=off) if worth else longest


def _tokens(words: List[align_global.Word]) -> list:
    """[(text, start ms, end ms, probability)], a glued piece joined to the word before it."""
    out: list = []
    for word, start, end, p in words:
        text = word.strip()
        s, e = round(start * 1000), round(end * 1000)
        if out and not word.startswith(" ") and text[0] in _GLUE and s - out[-1][2] <= PAUSE_MS:
            before = out[-1]
            out[-1] = (before[0] + text, before[1], max(before[2], e), min(before[3], p))
        else:
            out.append((text, s, e, p))
    return out


def _plain(token: str) -> str:
    """Only the word, to compare with: "Know," and "know" are the same."""
    return _bare(token).strip(".,;:?!…-")


def _end_like(token: tuple, other: str) -> tuple:
    """token with the punctuation that `other` ends with in place of its own."""
    text = token[0].rstrip(".,;:?!…-")
    return (text + other[len(other.rstrip(".,;:?!…-")):],) + token[1:]


def _shorten(tokens: list) -> list:
    """What is spoken without adding anything is left out, because speech is faster than
    reading: filler sounds, and words said again at once ("I know, I know, I know" is written
    once). Nothing is put in other words, and the first time a word is said keeps its time."""
    out: list = []
    capital = False             # the filler that went began the sentence
    for t in tokens:
        if _plain(t[0]) in _FILLERS:
            if out and _SENTENCE_END.search(t[0]) and not _SENTENCE_END.search(out[-1][0]):
                out[-1] = _end_like(out[-1], t[0])
            capital = capital or t[0][:1].isupper()
            continue
        if capital and t[0][:1].islower():
            t = (t[0][0].upper() + t[0][1:],) + t[1:]
        capital = False
        out.append(t)
        for n in range(1, MAX_AGAIN + 1):
            if _again(out, n):
                out[-n - 1] = _end_like(out[-n - 1], t[0])
                del out[-n:]
                break
    return out


def _again(tokens: list, n: int) -> bool:
    """Whether the last n words say once more what the n before them said, in one breath and
    in one sentence."""
    if len(tokens) < 2 * n:
        return False
    first, second = tokens[-2 * n:-n], tokens[-n:]
    words = [_plain(t[0]) for t in first]
    if words != [_plain(t[0]) for t in second] or not all(words):
        return False
    if any(_SENTENCE_END.search(t[0]) for t in tokens[-2 * n:-1]) or second[0][1] - first[-1][2] > PAUSE_MS:
        return False
    # "five five" is a number, not a stutter
    if any(w in _NUMBERS or w in _SAYINGS or any(c.isdigit() for c in w) for w in words):
        return False
    if _COMMA.search(first[-1][0]):
        return True
    # Without a comma it may be meant: "had had", or a name ("Baden Baden").
    return not (n == 1 and (words[0] in _MAY_DOUBLE or (second[0][0][:1].isupper() and words[0] != "i")))


def _join_flashes(pieces: list) -> list:
    """Pieces that would be on screen for less than SHORT_MS go together with the next one, each
    on its own line, when both are one line and follow each other without a pause."""
    out: list = []
    for tokens, text in pieces:
        if out:
            before, above = out[-1]
            if (tokens[0][1] - before[0][1] < SHORT_MS + GAP_MS and tokens[0][1] - before[-1][2] <= PAUSE_MS
                    and "\n" not in above and "\n" not in text
                    and tokens[-1][2] - before[0][1] <= MAX_CUE_MS - LEAD_MS):
                out[-1] = (before + tokens, f"{above}\n{text}")
                continue
        out.append((tokens, text))
    return out


def _sentences(tokens: list) -> list:
    out, run = [], []
    for n, t in enumerate(tokens):
        run.append(t)
        ends = bool(_SENTENCE_END.search(t[0])) and _bare(t[0]) not in _ABBREVIATIONS
        if ends or n + 1 == len(tokens) or tokens[n + 1][1] - t[2] > PAUSE_MS:
            out.append(run)
            run = []
    return out


def build_cues(words: List[align_global.Word], lang: str = "eng") -> Tuple[List[dict], dict]:
    """(cues [{start, end, text}] in ms, what was counted) from checked words.

    Leaving out filler sounds and repeats, and the word lists for where to cut, are English
    only: "er" and "um" are ordinary words in German."""
    english = lang == "eng"
    articles = translate_text.ARTICLES.get(lang, frozenset())
    cut = (articles, _CONJUNCTIONS, _LEANING) if english else (articles, set(), articles)
    heard, _loops = align_global.drop_loops(words)
    telling = {"words": len(words), "loop_words": len(words) - len(heard), "repeated": 0,
               "low_confidence": 0, "no_speech": 0}
    pieces = []             # (tokens, text)
    said = _tokens(heard)
    tokens = _shorten(said) if english else said
    telling["left_out"] = len(said) - len(tokens)
    for sentence in _sentences(tokens):
        while sentence:
            n = _cut(sentence, *cut)
            part, sentence = sentence[:n], sentence[n:]
            text = _wrap(part, articles)
            if any(c.isalnum() for c in text):
                pieces.append((part, text))
            else:
                telling["no_speech"] += 1          # a lone music note or dots

    same = [" ".join(align_global.norm_words(t)) or t.lower() for _, t in pieces]
    kept, i = [], 0
    while i < len(pieces):
        j = i
        while j + 1 < len(pieces) and same[j + 1] == same[i]:
            j += 1
        if j - i + 1 >= REPEAT_LIMIT:
            kept.append(pieces[i])
            telling["repeated"] += j - i
        else:
            kept.extend(pieces[i:j + 1])
        i = j + 1
    sure = [(part, text) for part, text in kept if sum(t[3] for t in part) / len(part) >= LOW_CONFIDENCE]
    telling["low_confidence"] = len(kept) - len(sure)
    sure = _join_flashes(sure)

    # Starts first: reading time and margins give way to the next cue, never the other way round.
    starts: List[int] = []
    for n, (part, _) in enumerate(sure):
        first = part[0][1]
        start = max(0, first - LEAD_MS)
        if n:
            # the lead gives way to the speech before it, but never past the own first word
            start = max(start, min(sure[n - 1][0][-1][2] + GAP_MS, first), starts[-1] + MIN_STEP_MS)
        starts.append(start)
    cues = []
    for n, (part, text) in enumerate(sure):
        start = starts[n]
        end = max(part[-1][2] + TAIL_MS, start + MIN_MS, start + len(text) * 1000 // CPS)
        end = min(end, start + MAX_CUE_MS)
        if n + 1 < len(sure):
            end = min(end, starts[n + 1] - GAP_MS)
        cues.append({"start": start, "end": end, "text": text})
    return cues, telling


# ------------------------------------------------------------------ the run

def _running_file() -> Path:
    return notify.state_dir() / "autosub-running.json"


def _mark_running(video: Path, place: str, kind: str = "autosub") -> None:
    """What runs now, so that a restart halfway does not go unnoticed. Never fails."""
    try:
        path = _running_file()
        tmp = path.with_name(f".{uuid.uuid4().hex[:12]}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"video": str(video), "place": place, "kind": kind, "started": int(time.time())}, f)
        os.replace(tmp, path)
    except OSError as e:
        log.error("autosub: cannot note what is running (%s); a restart during this run goes unreported", e)


def _unmark() -> None:
    try:
        _running_file().unlink(missing_ok=True)
    except OSError as e:
        log.error("autosub: cannot remove the note of the finished run (%s); the next start will report it", e)


def _tell_phone(name: str, reason: str) -> None:
    """Only for a CPU run: that one takes so long that nobody is watching the page."""
    here = align_job.local_label()
    notify.notify_once("autosub", f"Ondertitel maken van {name} is mislukt: {reason}. Er is niets gewijzigd. "
                                  f"Eerst: op {here} `journalctl -u subtitle-sync -g autosub -n 20 --no-pager`")


def report_interrupted() -> None:
    """At the start of the service: a note that is still there is a run that was cut off."""
    try:
        data = json.loads(_running_file().read_text())
        name, place, kind = Path(data["video"]).name, data["place"], data.get("kind", "autosub")
    except FileNotFoundError:
        return
    except (OSError, ValueError, KeyError, TypeError) as e:
        log.error("autosub: unreadable note of a run that was cut off (%s)", e)
        _unmark()
        return
    if kind == "translate":
        log.error("translate failed: %s: the service stopped during the run. No file written; what was "
                  "translated is kept. Tap the button again on the page.", name)
    else:
        log.error("autosub failed: %s, place %s: the service stopped during the run. No file written. "
                  "Tap \"Maak ondertitel\" again on the page.", name, place)
    # only a subtitle made on the CPU: nobody waits at the page for that one
    if place == align_job.LOCAL and kind != "translate":
        _tell_phone(name, "de dienst werd herstart")
    _unmark()


def refresh_jellyfin(jf: "player.Jellyfin", cfg: "player.Config", video: Path, saved: Path,
                     cues: List[dict]) -> bool:
    """Jellyfin reads the new file, as pending.py does after an embedding. From this thread, so
    that it also happens when the page is closed. Never fails: the file is written."""
    async def refresh():
        item = await player.item_id_for_video(jf, str(video), cfg)
        if not item:
            return {"ok": False, "message": "Jellyfin does not know this file"}
        return await player.refresh_item(jf, player.Request("", item, str(saved), "srt", None), cfg,
                                         [(c["start"], c["end"]) for c in cues])

    try:
        result = asyncio.run(refresh())
    except Exception as e:  # noqa: BLE001 - a server problem must not turn a written file into a failure
        result = {"ok": False, "message": type(e).__name__}
    if not result.get("ok"):
        log.warning("autosub: %s is written, but Jellyfin was not refreshed (%s); it will see the file at "
                    "its next scan", saved.name, str(result.get("message"))[:200])
    return bool(result.get("ok"))


def _why(e: "align_job.PlaceFailed", place: "align_job.Place") -> str:
    if place.name == align_job.REMOTE:
        return align_job._fallback_reason(e)
    return f"{align_job.local_label()}: {e.reason}"


def _transcribe(status: dict, place: "align_job.Place", meta: dict, flac: Path,
                stop: threading.Event) -> Tuple[list, dict]:
    """(words as received, the final line). The stop flag is looked at whenever a line comes
    in; the exception closes the connection, which makes the worker stop and free the GPU."""
    raw: list = []

    def check_stop() -> None:
        if stop.is_set():
            raise Stopped

    def progress(msg: dict) -> None:
        check_stop()
        status["phase"] = "aflevering wordt uitgeschreven"
        total = msg.get("total")
        if _number(total, 1, 1e9) and _number(msg.get("progress"), 0, 1e9):
            status["percent"] = min(99, int(99 * msg["progress"] / total))

    def transcript(chunk) -> None:
        check_stop()
        # counted while receiving, so that an endless answer cannot fill the memory
        if not isinstance(chunk, list) or len(raw) + len(chunk) > MAX_WORDS:
            raise BadTranscript(f"more than {MAX_WORDS} words, or not a list")
        raw.extend(chunk)

    if place.name == align_job.LOCAL:
        # the first request starts the socket-activated worker, which hashes its models first
        align_job.health(place, timeout_s=90.0, check_busy=False)
    else:
        align_job.health(place)
    check_stop()
    final = align_job.stream_align(place, meta, flac, lambda _msg: None, progress, transcript)
    check_stop()
    return raw, final


def hear(status: dict, place: Optional["align_job.Place"], problem: Optional[str], video: Path, flac: Path,
         duration_s: float, stop: threading.Event, extra: Optional[dict] = None) -> Tuple[list, dict]:
    """(checked words, the final line) of a transcription of the whole video. extra: more
    fields for the worker ("language", "hint")."""
    if place is None:
        raise Failed(problem or "geen GPU-machine ingesteld")
    status["phase"] = "audio voorbereiden"

    def audio_progress(frac: float) -> None:
        status["percent"] = int(99 * frac)

    sha = align_job.prepare_flac(video, flac, audio_progress)
    if stop.is_set():
        raise Stopped
    status.update(phase=f"wachten op {status['place_label']}", percent=0)
    meta = {"job_id": status["id"], "audio_sha256": sha, "method": "transcribe", "refine": True, **(extra or {})}
    raw, final = _transcribe(status, place, meta, flac, stop)
    if not final.get("done"):
        if final.get("error") == "language not supported":
            spoken = lang.display(str(final.get("language"))[:8])
            raise Failed(f"Er wordt {spoken} gesproken; dat kan ik niet vertalen.")
        raise Failed(align_job._final_reason(final))
    if final.get("words") != len(raw):
        raise Failed(f"niet alle woorden aangekomen ({len(raw)} van {str(final.get('words'))[:12]})")
    return check_words(raw, duration_s), final


def failure(e: Exception, place: Optional["align_job.Place"], what: str) -> str:
    """What the page shows for a run that ended on `e`."""
    if isinstance(e, align_job.PlaceFailed):
        if e.kind == "token":
            align_job._tell_token_refused("")
        return _why(e, place)
    if isinstance(e, Failed):
        return str(e)
    if isinstance(e, BadTranscript):
        return f"onbruikbaar antwoord: {e}"
    if isinstance(e, OSError):
        return f"schrijven of lezen mislukt: {e.strerror or type(e).__name__}"
    # the page and the journal must hear of every end
    log.error("unexpected error on %s", what, exc_info=e)
    return str(e)[:200] or type(e).__name__


def run(status: dict, *, video: Path, place: Optional["align_job.Place"], place_name: str, problem: Optional[str],
        flac: Path, duration_s: float, redo: bool, roots: List[Path], refresh, stop: threading.Event) -> None:
    """The whole run, in the background task. Fills `status` (state running -> done, failed or
    stopped) and never raises: every end is logged here and shown on the page.

    place is None when the GPU machine cannot be used at all; `problem` says why.
    refresh(video, saved, cues) -> bool is refresh_jellyfin with the server filled in."""
    t0 = time.monotonic()
    notify.clear("autosub")
    _mark_running(video, place_name)
    log.info("autosub start: %s, place %s", video.name, place_name)
    reason = None
    try:
        words, final = hear(status, place, problem, video, flac, duration_s, stop)
        status.update(phase="ondertitel schrijven", percent=99)
        cues, told = build_cues(words)
        if not cues:
            raise Failed("Geen verstaanbare Engelse spraak gevonden")
        wrong = syncfiles.cue_problem(cues)
        if wrong:
            raise Failed(wrong)
        if stop.is_set():
            raise Stopped
        target = syncfiles.auto_path(video, KEY)
        wrote = syncfiles.write(video, target, cues, create_only=not redo, roots=roots)
        if not redo and not wrote["created"]:
            raise Failed(f"{target.name} bestaat al")
        syncfiles.note_release(video, target.name)
        syncfiles.note_made(video, target.name, {"how": "audio"})
        log.info("autosub done: %s, %d cues from %d words (%d low confidence, %d repeated dropped, "
                 "%d looped words, %d fillers and repeats left out, %d without speech), %.0f s, place %s, transcript from cache: %s",
                 target.name, len(cues), told["words"], told["low_confidence"], told["repeated"],
                 told["loop_words"], told["left_out"], told["no_speech"], time.monotonic() - t0, place_name,
                 "yes" if final.get("cached") else "no")
        status.update(phase="Jellyfin bijwerken", file=target.name, path=str(target), cues=len(cues))
        status["jellyfin"] = refresh(video, target, cues)
        status["state"] = "done"
    except Stopped:
        log.info("autosub stopped: %s, place %s, on request. No file written.", video.name, place_name)
        status["state"] = "stopped"
    except Exception as e:  # noqa: BLE001 - every end is reported
        reason = failure(e, place, video.name)
    finally:
        if reason is not None:
            log.error("autosub failed: %s, place %s after %.0f min (%s). No file written. "
                      "Tap \"Maak ondertitel\" again on the page.",
                      video.name, place_name, (time.monotonic() - t0) / 60, reason)
            status.update(state="failed", reason=reason)
            if place_name == align_job.LOCAL:
                _tell_phone(video.name, reason)
        status["phase"] = None
        _unmark()
