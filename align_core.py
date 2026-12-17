"""align_core - the model-independent part of aligning cues onto speech.

Everything here runs without torch: cue text normalisation, the rule that
recognises non-speech cues, the running offset, the plausibility check and the
driver loop that walks the cues in the right order and asks an engine for each
one. The engine (route B, align_compute.py) is the only piece that needs torch;
tests plug in a fake one.

The text rules are shared with tools/align_bench.py, which imports them from
here, so the measurement and the product cannot drift apart.
"""

import re
import statistics
import sys
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Iterable, List, Optional

SR = 16000

# ------------------------------------------------------------------ cue text

# A domain or URL in a cue is an advertisement for the subtitle site, not speech.
URL_RE = re.compile(r"(https?:|www\.|\.(net|com|org|tv|info)\b)", re.I)
TAGS_RE = re.compile(r"<[^>]*>|\{\\[^}]*\}")
# Text in brackets describes a sound ("[door slams]", "(laughs)"); it is not spoken.
DESCR_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)")


@dataclass
class Cue:
    i: int              # identifier the caller uses to find the cue again
    start: int          # ms
    end: int            # ms
    raw: str
    kind: Optional[str] = None     # None = spoken text; otherwise the reason it is skipped
    text: str = ""                 # cleaned text, original case and punctuation
    has_digits: bool = False
    words: List[str] = field(default_factory=list)   # lowercase a-z' words


def clean_text(raw: str) -> str:
    t = TAGS_RE.sub("", raw)
    t = DESCR_RE.sub(" ", t)
    t = t.replace("’", "'").replace("\n", " ")
    # speaker dashes at the start of a line
    t = re.sub(r"(^|\s)-+\s*(?=\w)", r"\1", t)
    return re.sub(r"\s+", " ", t).strip()


def ctc_words(text: str) -> List[str]:
    out = []
    for w in re.split(r"[\s\-–—/]+", text.lower()):
        w = re.sub(r"[^a-z']", "", w).strip("'")
        if w:
            out.append(w)
    return out


def make_cue(i: int, start: int, end: int, raw: str) -> Cue:
    c = Cue(i, start, end, raw)
    if URL_RE.search(raw):
        c.kind = "url"
    elif "♪" in raw or re.match(r"\s*#", TAGS_RE.sub("", raw)):
        c.kind = "music"
    c.text = clean_text(raw)
    if c.kind is None and not re.search(r"[A-Za-z0-9]", c.text):
        c.kind = "empty"
    c.has_digits = bool(re.search(r"\d", c.text))
    c.words = ctc_words(c.text)
    if c.kind is None and not c.words and not c.has_digits:
        c.kind = "empty"
    return c


# ------------------------------------------------------------------ results

@dataclass
class Result:
    status: str                      # ok | niet_gesproken | onzeker | niet_gevonden | fout
    start_s: Optional[float] = None
    end_s: Optional[float] = None
    conf: Optional[float] = None     # mean log-probability; higher (closer to 0) is surer
    reason: str = ""
    source: str = ""


def plausible(cue: Cue, res: Result, shift_ms: int, window_s: float) -> Result:
    """Reject results that cannot be right, whatever the model's confidence."""
    if res.status != "ok":
        return res
    nominal = (cue.start + shift_ms) / 1000
    if abs(res.start_s - nominal) > window_s:
        return Result("onzeker", res.start_s, res.end_s, res.conf, "far_from_nominal", res.source)
    # CTC spans run from the first to the last letter frame, so they are tight:
    # on a test episode the median span is about 20 characters of cue text per second
    # (a first guess of 14 flagged 57 good cues as too short). Floor of 0.4 s
    # for one-word cues.
    expected = max(0.4, len(cue.text) / 20)
    dur = res.end_s - res.start_s
    if dur < 0.4 * expected or dur > 3.0 * expected:
        return Result("onzeker", res.start_s, res.end_s, res.conf, f"duration {dur:.2f}s vs {expected:.2f}s",
                      res.source)
    return res


def slice_f32(pcm, start_s: float, end_s: float):
    import numpy as np
    a, b = max(0, int(round(start_s * SR))), min(len(pcm), int(round(end_s * SR)))
    return pcm[a:b].astype(np.float32) / 32768.0


# ------------------------------------------------------------------ driver

class RunningOffset:
    """Median of (spoken start - nominal start) over the last 5 good cues, so a
    subtitle that drifts away gradually is followed instead of lost."""

    def __init__(self, seed: Iterable[int] = ()):
        self.recent = deque(seed, maxlen=5)

    def value(self) -> int:
        return int(statistics.median(self.recent)) if self.recent else 0

    def add(self, offset_ms: int) -> None:
        self.recent.append(offset_ms)


def order_indices(cues: List[Cue], from_ms: int) -> List[int]:
    """Positions in `cues`: first the cues from `from_ms` on (what the user is about
    to watch is ready first), then the earlier ones, nearest to `from_ms` first.
    Order within each group follows the nominal start."""
    pos = sorted(range(len(cues)), key=lambda k: (cues[k].start, k))
    ahead = [k for k in pos if cues[k].start >= from_ms]
    behind = [k for k in reversed(pos) if cues[k].start < from_ms]
    return ahead + behind


def run_alignment(cues: List[Cue], from_ms: int, window_s: float, duration_s: float, engine,
                  emit: Callable[[int, Result], None], todo: Optional[Iterable[int]] = None,
                  initial_shift_ms: int = 0, should_stop: Callable[[], bool] = lambda: False) -> int:
    """Align the cues one by one with `engine`; `emit(cue.i, result)` is called
    as soon as a cue is done. `engine.align(context, target, ws, we)` returns a
    Result. Returns the number of cues processed.

    Forward and backward passes keep separate running offsets: the offset at
    `from_ms` says nothing about the start of the episode. The backward pass is
    seeded with the first good offsets of the forward pass, which is the
    nearest knowledge we have.
    """
    wanted = None if todo is None else set(todo)
    order = [k for k in order_indices(cues, from_ms) if wanted is None or cues[k].i in wanted]
    forward = [k for k in order if cues[k].start >= from_ms]
    backward = [k for k in order if cues[k].start < from_ms]
    seed = [initial_shift_ms] if initial_shift_ms else []
    first_good: List[int] = []
    done = failures = 0
    for pass_no, group in enumerate((forward, backward)):
        offs = RunningOffset(seed if pass_no == 0 else (first_good or seed))
        for k in group:
            if should_stop():
                return done
            cue = cues[k]
            shift = offs.value()
            if cue.kind:
                res = Result("niet_gesproken", reason=cue.kind, source="rule")
            elif cue.has_digits and not cue.words:
                res = Result("onzeker", reason="digits_only")
            else:
                try:
                    res = _align_one(cues, cue, shift, window_s, duration_s, engine)
                    failures = 0
                except Exception as e:  # noqa: BLE001 - one bad cue must not lose the run
                    res = Result("fout", reason=f"{type(e).__name__}: {e}"[:120])
                    failures += 1
                    print(f"align_core: cue {cue.i} failed: {res.reason}", file=sys.stderr)
                    if failures >= MAX_CONSECUTIVE_FAILURES:
                        # a broken model or a full GPU fails every cue; stop instead of
                        # reporting hundreds of identical errors as results
                        raise RuntimeError(f"{failures} cues failed in a row, last: {res.reason}") from e
            res = plausible(cue, res, shift, window_s)
            if res.status == "ok":
                off = int(res.start_s * 1000) - cue.start
                offs.add(off)
                if pass_no == 0 and len(first_good) < 5:
                    first_good.append(off)
            emit(cue.i, res)
            done += 1
    return done


MAX_CONSECUTIVE_FAILURES = 5

# The model reads at most 35 s of audio per chunk; stay just under so a window
# is never split in two chunks. Same constant as in the measurement.
MAX_WINDOW_S = 34


def _align_one(cues: List[Cue], cue: Cue, shift: int, window_s: float, duration_s: float, engine) -> Result:
    """One chunk holds at most MAX_WINDOW_S of audio, so a wide window (25 s)
    does not fit around one centre. Try the centre first; only when that gives
    no certain answer, look again with the chunk moved later and earlier, so the
    outer edges reach `window_s`. Costs extra model calls only for the unsure cues."""
    dur_s = (cue.end - cue.start) / 1000
    w = max(3.0, min(window_s, (MAX_WINDOW_S - dur_s) / 2))
    res = _align_at(cues, cue, shift, w, duration_s, engine)
    reach_ms = int((window_s - w) * 1000)
    if res.status == "ok" or reach_ms <= 0:
        return res
    for extra in (reach_ms, -reach_ms):
        alt = _align_at(cues, cue, shift + extra, w, duration_s, engine)
        if alt.status == "ok":
            return alt
    return res


def _align_at(cues: List[Cue], cue: Cue, shift: int, w: float, duration_s: float, engine) -> Result:
    ws = max(0.0, (cue.start + shift) / 1000 - w)
    we = min(duration_s, (cue.end + shift) / 1000 + w)
    # Neighbouring cues in the window are aligned together with the target:
    # forced alignment must account for all speech in the audio, or the target
    # text is stretched over its neighbours' words.
    context = [c for c in cues if c.kind is None and c.words and
               c.end + shift > ws * 1000 and c.start + shift < we * 1000]
    if not any(c.i == cue.i for c in context):
        context.append(cue)
    context.sort(key=lambda c: (c.start, c.i))
    return engine.align(context, cue, ws, we)
