"""align_core - the model-independent part of aligning cues onto speech.

Everything here runs without torch: cue text normalisation, the rule that
recognises non-speech cues, the running offset, the plausibility check and the
driver loop that walks the cues in the right order and asks an engine for each
one. The engine (route B, align_compute.py) is the only piece that needs torch;
tests plug in a fake one.

The text rules are shared with tools/align_bench.py, which imports them from
here, so the measurement and the product cannot drift apart.
"""

import bisect
import itertools
import re
import statistics
import sys
import time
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

# A line steeper than this (5 %) is not a frame-rate error between a subtitle and its
# video: the ones that occur (25 <-> 23.976 and its relatives) are 4.3 % at most. Such a
# line through 24 points is noise, and the median is then the safer guess.
MAX_SLOPE = 0.05
# Good cues the line is drawn through. The blueprint said 12, but twelve cues of
# dense dialogue (one every 4-5 s) span under a minute, and the line needs at least
# FIT_MIN_SPAN_MS to be more than noise; 24 reach that in dense scenes too.
FIT_POINTS = 24
FIT_MIN_POINTS = 6       # fewer than this and a slope is noise
FIT_MIN_SPAN_MS = 60_000  # ... and so are points closer together than this
# Pairs closer than this give slopes dominated by the +-0.1 s timing noise.
FIT_MIN_PAIR_MS = 5_000
KEEP_SLOPE_SPAN_MS = 300_000   # a slope measured over less is not carried across a jump
JUMP_SPLIT_MS = 10_000          # between neighbouring good cues, a step bigger than this is a jump


def theil_sen(points) -> Optional[tuple]:
    """(intercept, slope) of the Theil-Sen line through (x, y) points: the slope
    is the median of the slopes between pairs, so a few wrong points and the
    stretch behind a jump do not tilt it the way a least-squares line would.
    None when no pair is far enough apart."""
    slopes = [(y2 - y1) / (x2 - x1) for (x1, y1), (x2, y2) in itertools.combinations(points, 2)
              if abs(x2 - x1) >= FIT_MIN_PAIR_MS]
    if not slopes:
        return None
    b = statistics.median(slopes)
    a = statistics.median(y - b * x for x, y in points)
    return a, b


class OffsetTracker:
    """Predicts (spoken start - nominal start) for the next cue.

    With enough good cues spread over enough time it draws a straight line
    through the last 24 (offset = a + b * time), so a subtitle made for
    another frame rate is followed even across a stretch of unsure cues; a median
    of the last 5 offsets stood still there and walked away from the truth at
    2.6 s per minute. With fewer points it is that median, as before.
    """

    def __init__(self, prior: Iterable[int] = (), points: Iterable[tuple] = ()):
        self.points = deque(points, maxlen=FIT_POINTS)         # (nominal start ms, offset ms)
        self.recent = deque(prior or [y for _, y in self.points], maxlen=5)   # offsets only, in order of arrival
        self.kept_slope: Optional[float] = None

    def add(self, nominal_ms: int, offset_ms: int) -> None:
        self.points.append((nominal_ms, offset_ms))
        self.recent.append(offset_ms)

    def load(self, points: List[tuple]) -> None:
        """Replace the state by points chosen by the caller (the anchors of a takeover),
        nearest to the cue first."""
        self.points = deque(points, maxlen=FIT_POINTS)
        self.recent = deque((y for _, y in list(points)[:5]), maxlen=5)

    def _line(self) -> Optional[tuple]:
        pts = self.points
        if len(pts) < FIT_MIN_POINTS:
            return None
        xs = [x for x, _ in pts]
        if max(xs) - min(xs) < FIT_MIN_SPAN_MS:
            return None
        fit = theil_sen(pts)
        if fit is None or abs(fit[1]) > MAX_SLOPE:
            return None
        return fit

    def slope(self) -> float:
        """Best knowledge of the drift per ms (0.0 = none known)."""
        line = self._line()
        if line:
            return line[1]
        return self.kept_slope or 0.0

    def predict(self, nominal_ms: int) -> int:
        line = self._line()
        if line:
            return int(round(line[0] + line[1] * nominal_ms))
        if self.points and self.kept_slope is not None:
            # just after a jump: the new level, with the drift of before the jump
            b = self.kept_slope
            return int(round(statistics.median(y - b * x for x, y in self.points) + b * nominal_ms))
        if self.recent:
            return int(statistics.median(self.recent))
        return 0

    def reset(self, anchor_ms: int, offset_ms: int) -> None:
        """After a confirmed jump: forget the points of before it. The slope stays
        when it was measured over 5 minutes or more: a frame-rate error does not
        change because a commercial block was cut out."""
        pts = list(self.points)
        line = self._line()
        if line and pts and max(x for x, _ in pts) - min(x for x, _ in pts) >= KEEP_SLOPE_SPAN_MS:
            self.kept_slope = line[1]
        self.points.clear()
        self.recent.clear()
        self.add(anchor_ms, offset_ms)


def _nearest_same_side(known: List[tuple], nominal_ms: int, n: int) -> List[tuple]:
    """Up to n points of `known` (sorted by nominal time) nearest to nominal_ms,
    nearest first, from the same stretch as the nearest one: a step of more than
    JUMP_SPLIT_MS in offset between neighbours is a jump, and the points behind
    it say nothing about this side."""
    if not known:
        return []
    i = bisect.bisect_left(known, (nominal_ms, -10 ** 12))
    if i == 0:
        start = 0
    elif i == len(known):
        start = len(known) - 1
    else:
        start = i - 1 if nominal_ms - known[i - 1][0] <= known[i][0] - nominal_ms else i
    out = [known[start]]
    lo, hi = start - 1, start + 1
    while len(out) < n:
        can_lo = lo >= 0 and abs(known[lo][1] - known[lo + 1][1]) <= JUMP_SPLIT_MS
        can_hi = hi < len(known) and abs(known[hi][1] - known[hi - 1][1]) <= JUMP_SPLIT_MS
        if not (can_lo or can_hi):
            break
        if can_lo and (not can_hi or nominal_ms - known[lo][0] <= known[hi][0] - nominal_ms):
            out.append(known[lo])
            lo -= 1
        else:
            out.append(known[hi])
            hi += 1
    return out


def order_indices(cues: List[Cue], from_ms: int) -> List[int]:
    """Positions in `cues`: first the cues from `from_ms` on (what the user is about
    to watch is ready first), then the earlier ones, nearest to `from_ms` first.
    Order within each group follows the nominal start."""
    pos = sorted(range(len(cues)), key=lambda k: (cues[k].start, k))
    ahead = [k for k in pos if cues[k].start >= from_ms]
    behind = [k for k in reversed(pos) if cues[k].start < from_ms]
    return ahead + behind


# Three cues with words in a row that give no answer: the subtitle has probably
# jumped (a commercial block of another length). Two is common in a quiet scene
# with an unclear voice; with four the search starts after more than 15 s of
# lost cues for nothing. Chosen by reasoning, not by measurement: step 9 of the
# blueprint measures it.
JUMP_AFTER = 3
# Per run and per place. A subtitle that does not belong to the audio at all
# would otherwise search for ever and eat the 10 minutes the GPU is lent for.
MAX_JUMP_SEARCHES = 8
# On the CPU of the web machine one model call takes about 4.6 s (measured: 207 calls in
# 960 s for 15 minutes of audio) and one search 10-50 calls, so a search costs 1-4 minutes
# there against 1-4 seconds on the GPU. The blueprint's rule: more than a minute extra means
# a lower budget on the CPU. Three searches, each capped by CPU_MAX_SEARCH_CALLS, keep the
# worst case near ten minutes (the cap is what makes that true at the 10 minute distance).
CPU_MAX_JUMP_SEARCHES = 3
# Model calls one search may start on the CPU. Without a cap a search at the largest search
# distance (10 min) scans about 42 blocks of 29 s and costs 3+ minutes, so 3 searches would
# take well over ten minutes. 36 block calls (about 17 blocks each way, so +-8 min at the
# usual block size) plus at most one confirmation that is already running (2 cues, up to 3
# calls each) is 42 calls = 193 s at 4.6 s per call; 3 searches stay near ten minutes (580 s).
# The GPU has no cap: a call is 0.1 s there.
CPU_MAX_SEARCH_CALLS = 36
JUMP_CONFIRM_TOL_MS = 1000
# Two cues this far (seconds) after the search cue confirm a jump. 40 s is more than a
# window (34 s) plus the 4 s between cues, so they share no audio with the search block.
CONFIRM_DISTANCES_S = (40, 80)
# An "ok" result this far (ms) from where the tracker expected the speech is doubted
# while jump search is on. On a measured episode 99 % of the good cues were within 3.1 s
# of the trend and the worst within 4.0 s; a cue pinned in the wrong audio is anywhere
# within the window. Without this, those wrong "ok"s break the run of unsure cues, so the
# search starts late (after 14-25 wrong cues in a row on the test episode).
DOUBT_MS = 5000
DOUBT_MIN_POINTS = 3        # the trend needs a few good cues before it can doubt anything
SEARCH_LOOKAHEAD = 4        # the cue to search with is the first of the next 4 ...
SEARCH_MIN_WORDS = 4        # ... that has this many words: a long sentence is least likely a chance hit
OVERLAP_S = 2.0             # blocks of a jump search overlap, so no position is skipped


def _log(level: str, msg: str) -> None:
    # stderr of the compute child goes to the worker's journal; level is the
    # journal priority word, the same convention as the lines elsewhere here.
    print(f"align_core: {level} {msg}" if level != "INFO" else f"align_core: {msg}", file=sys.stderr, flush=True)


def _speaks(cue: Cue) -> bool:
    return cue.kind is None and bool(cue.words)


def _fmt_time(ms: int) -> str:
    s = abs(int(ms)) // 1000
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def run_alignment(cues: List[Cue], from_ms: int, window_s: float, duration_s: float, engine,
                  emit: Callable[[int, Result], None], todo: Optional[Iterable[int]] = None,
                  initial_shift_ms: int = 0, should_stop: Callable[[], bool] = lambda: False,
                  *, jump_search_s: float = 0.0, anchors: Iterable[tuple] = (),
                  max_jump_searches: int = MAX_JUMP_SEARCHES, max_search_calls: Optional[int] = None,
                  stats: Optional[dict] = None) -> int:
    """Align the cues one by one with `engine`; `emit(cue.i, result)` is called
    as soon as a cue is done (a cue may be emitted twice: after a jump the cues
    in front of it get a second try and the later answer replaces the first).
    `engine.align(context, target, ws, we)` returns a Result. Returns the number
    of cues processed.

    Forward and backward passes keep separate trackers: the offset at `from_ms`
    says nothing about the start of the episode. The backward pass starts with
    the first good points of the forward pass, which is the nearest knowledge we
    have.

    jump_search_s  > 0: after JUMP_AFTER unsure cues in a row, look for the
                   speech up to this far (seconds) from where it was expected
    anchors        [(nominal ms, offset ms)] of cues a previous place already
                   did; each cue starts from the nearest ones (a takeover)
    max_search_calls  hard stop for the block scan of one search (None: no cap)
    stats          if given, filled with jump_searches, jumps_found, model_calls
    """
    drv = _Driver(cues, window_s, duration_s, engine, emit, should_stop, jump_search_s,
                  anchors, max_jump_searches, max_search_calls)
    wanted = None if todo is None else set(todo)
    order = [k for k in order_indices(cues, from_ms) if wanted is None or cues[k].i in wanted]
    forward = [k for k in order if cues[k].start >= from_ms]
    backward = [k for k in order if cues[k].start < from_ms]
    seed = [initial_shift_ms] if initial_shift_ms else []
    try:
        if drv.run_pass(forward, OffsetTracker(seed), collect_first=True):
            drv.run_pass(backward, OffsetTracker(seed, points=drv.first_points))
    finally:
        if stats is not None:
            stats.update(jump_searches=drv.searches, jumps_found=drv.jumps_found, model_calls=drv.calls)
    return len(drv.done)


class _Driver:
    """The state of one run_alignment call: what was emitted, the failure count
    and the jump-search budget are shared by the forward and the backward pass."""

    def __init__(self, cues, window_s, duration_s, engine, emit, should_stop, jump_search_s, anchors,
                 max_jump_searches, max_search_calls=None):
        self.max_search_calls = max_search_calls
        self.doubt_tried = set()               # cue.i of doubts already confirmed once (and failed)
        self.seeded = set()                    # cue.i of far cues already in the tracker, see search_jump
        self.cues, self.window_s, self.duration_s = cues, window_s, duration_s
        self.engine, self.emit_cb, self.should_stop = engine, emit, should_stop
        self.jump_search_ms = int(jump_search_s * 1000)
        self.max_searches = max_jump_searches
        self.known = sorted(anchors)           # [(nominal ms, offset ms)], anchors and our own good cues
        self.use_known = bool(self.known)
        self.status = {}                       # cue.i -> last emitted status
        self.done = set()
        self.failures = 0
        self.searches = self.jumps_found = self.calls = 0
        self.budget_warned = False
        self.first_points: List[tuple] = []

    # ---- bookkeeping
    def emit(self, cue: Cue, res: Result) -> None:
        self.status[cue.i] = res.status
        self.done.add(cue.i)
        self.emit_cb(cue.i, res)

    def good(self, tracker: "OffsetTracker", cue: Cue, res: Result) -> int:
        off = int(res.start_s * 1000) - cue.start
        if cue.i in self.seeded:
            self.seeded.discard(cue.i)       # already in the tracker from the jump confirmation
        else:
            tracker.add(cue.start, off)
        if self.use_known:
            bisect.insort(self.known, (cue.start, off))
        return off

    def predict(self, tracker: "OffsetTracker", nominal_ms: int) -> int:
        if self.use_known:
            near = _nearest_same_side(self.known, nominal_ms, FIT_POINTS)
            if near:
                tracker.load(near)
        return tracker.predict(nominal_ms)

    # ---- one model call (or a few), with the failure rule
    def align_one(self, cue: Cue, shift: int) -> Result:
        """_align_one, but a crash becomes a "fout" result and five in a row end the run."""
        try:
            res = _align_one(self.cues, cue, shift, self.window_s, self.duration_s, self.counted())
            self.failures = 0
            return res
        except Exception as e:  # noqa: BLE001 - one bad cue must not lose the run
            return self._failed(cue, e)

    def align_block(self, cue: Cue, shift: int, w: float) -> Result:
        try:
            res = _align_at(self.cues, cue, shift, w, self.duration_s, self.counted())
            self.failures = 0
            return res
        except Exception as e:  # noqa: BLE001
            return self._failed(cue, e)

    def _failed(self, cue: Cue, e: Exception) -> Result:
        res = Result("fout", reason=f"{type(e).__name__}: {e}"[:120])
        self.failures += 1
        _log("WARN", f"cue {cue.i} failed: {res.reason}")
        if self.failures >= MAX_CONSECUTIVE_FAILURES:
            # a broken model or a full GPU fails every cue; stop instead of
            # reporting hundreds of identical errors as results
            raise RuntimeError(f"{self.failures} cues failed in a row, last: {res.reason}") from e
        return res

    def counted(self):
        drv = self

        class Counting:
            def align(self, *a):
                drv.calls += 1
                return drv.engine.align(*a)
        return Counting()

    # ---- the pass
    def run_pass(self, group: List[int], tracker: "OffsetTracker", collect_first: bool = False) -> bool:
        """False when should_stop ended it early."""
        streak, last_good, idx = 0, -1, 0
        failed = 0                 # searches in a row that found nothing, no good cue in between
        doubts: List[tuple] = []   # (index in group, cue, result) of "ok"s that were doubted
        while idx < len(group):
            if self.should_stop():
                return False
            cue = self.cues[group[idx]]
            shift = self.predict(tracker, cue.start)
            if cue.kind:
                res = Result("niet_gesproken", reason=cue.kind, source="rule")
            elif cue.has_digits and not cue.words:
                res = Result("onzeker", reason="digits_only")
            else:
                res = self.align_one(cue, shift)
            res = plausible(cue, res, shift, self.window_s)
            if (res.status == "ok" and self.jump_search_ms > 0 and self.searches < self.max_searches
                    and len(tracker.points) >= DOUBT_MIN_POINTS
                    and abs(int(res.start_s * 1000) - cue.start - shift) > DOUBT_MS):
                doubts.append((idx, cue, res))
                res = Result("onzeker", res.start_s, res.end_s, res.conf, "off_trend", res.source)
            self.emit(cue, res)
            if res.status == "ok":
                self.good(tracker, cue, res)
                if collect_first and len(self.first_points) < FIT_POINTS:
                    self.first_points.append((cue.start, int(res.start_s * 1000) - cue.start))
                streak, last_good, failed = 0, idx, 0
                doubts.clear()
            elif _speaks(cue) and res.status in ("onzeker", "niet_gevonden"):
                streak += 1
            idx += 1
            # After a search that found nothing, the next one waits for twice as many
            # unsure cues (3, 6, 12, then 12 again): a stretch of audio that is really
            # missing (an inserted scene, music) is searched for the same nothing every
            # 3 cues otherwise, and would use up the budget before the real jump comes.
            if streak >= JUMP_AFTER * min(4, 2 ** failed) and self.jump_search_ms > 0:
                outcome = self.search_jump(group, idx, last_good, tracker, [d for d in doubts if d[0] > last_good])
                # Also on None (no budget / no suitable cue): otherwise every next unsure
                # cue calls search_jump again for nothing. The doubts were used up as well.
                streak = 0
                doubts.clear()
                if outcome is not None:
                    failed = failed + 1 if outcome < 0 else 0
                    if outcome >= 0:                 # confirmed: carry on after the cues it used
                        idx, last_good = outcome + 1, outcome
        return True

    # ---- jump search
    def search_jump(self, group: List[int], idx: int, last_good: int, tracker: "OffsetTracker",
                    doubts: List[tuple]) -> Optional[int]:
        """Look for where the speech went. None: nothing was searched (no budget,
        no suitable cue); -1: searched, nothing confirmed; otherwise the index in
        `group` of the last cue the search handled."""
        if self.searches >= self.max_searches:
            if not self.budget_warned:
                self.budget_warned = True
                _log("WARN", f"jump search budget ({self.max_searches}) used up at cue "
                             f"{self.cues[group[idx - 1]].i}; remaining unsure cues are left as they are. "
                             f"Likely cause: the subtitle does not belong to this audio.")
            return None
        # 1. A doubted "ok" may be a step within the ordinary window (6-25 s): the same
        #    far-away confirmation decides whether that level is real.
        found = None
        t0, calls0 = time.monotonic(), self.calls
        slope = tracker.slope()
        for d_idx, d_cue, d_res in reversed(doubts[-2:]):
            # Once per doubt: a failed confirmation costs up to 6 model calls outside the
            # block budget, and every later search would repeat it for the same cue.
            if d_cue.i in self.doubt_tried:
                continue
            self.doubt_tried.add(d_cue.i)
            found = self._confirm(d_idx, d_cue, d_res, group, slope)
            if found:
                pick, cue, res = d_idx, d_cue, d_res
                break
        # 2. Otherwise look further away with a block of audio at a time.
        if not found:
            pick = next((j for j in range(idx, min(idx + SEARCH_LOOKAHEAD, len(group)))
                         if _speaks(self.cues[group[j]]) and len(self.cues[group[j]].words) >= SEARCH_MIN_WORDS), None)
            if pick is None:
                return None
            cue = self.cues[group[pick]]
        self.searches += 1
        base = tracker.predict(cue.start)
        if not found:
            dur_s = (cue.end - cue.start) / 1000
            w = max(3.0, (MAX_WINDOW_S - dur_s) / 2)
            step_ms = max(5000, int((MAX_WINDOW_S - dur_s - OVERLAP_S) * 1000))
            kmax = -(-self.jump_search_ms // step_ms)
            for k in range(1, kmax + 1):
                for sign in (1, -1):
                    if self.should_stop():
                        return -1
                    if self.max_search_calls is not None and self.calls - calls0 >= self.max_search_calls:
                        _log("INFO", f"jump search at cue {cue.i}: call cap ({self.max_search_calls}) reached, "
                                     f"stopping before +-{k * step_ms // 1000} s")
                        return -1
                    cand = base + sign * k * step_ms
                    if (cue.start + cand) / 1000 - w >= self.duration_s or (cue.end + cand) / 1000 + w <= 0:
                        continue                       # this block lies outside the audio
                    res = plausible(cue, self.align_block(cue, cand, w), cand, self.window_s)
                    if res.status != "ok":
                        continue
                    found = self._confirm(pick, cue, res, group, slope)
                    if found:
                        break
                if found:
                    break
        took = time.monotonic() - t0
        used = self.calls - calls0
        if not found:
            _log("INFO", f"jump search at cue {cue.i} (nominal {_fmt_time(cue.start)}): nothing within "
                         f"+-{self.jump_search_ms // 1000} s, keeping {base / 1000:+.1f} s "
                         f"({used} model calls, {took:.1f} s)")
            return -1
        new_off, far = found
        self.jumps_found += 1
        _log("INFO", f"jump search at cue {cue.i} (nominal {_fmt_time(cue.start)}): found {new_off / 1000:+.1f} s "
                     f"(was {base / 1000:+.1f} s), confirmed by {len(far)} cues {CONFIRM_DISTANCES_S[0]}-"
                     f"{CONFIRM_DISTANCES_S[1]} s further on, {used} model calls, {took:.1f} s")
        tracker.reset(cue.start, new_off)
        self.seeded = {cue.i}                # the tracker was just reset (older marks are void) and holds the anchor
        self.emit(cue, res)
        self.good(tracker, cue, res)
        for c2, r2 in far:                   # not emitted: they come up in their turn, now at the right level
            tracker.add(c2.start, int(r2.start_s * 1000) - c2.start)
            self.seeded.add(c2.i)            # ... and then good() must not add them a second time
        # The cues between the last good one and the anchor lie on one side of the
        # jump or the other; one more try at the new level for those not yet ok
        # (doubted ones included). What really lies before the jump stays unsure,
        # which is correct.
        for j in range(last_good + 1, pick):
            gc = self.cues[group[j]]
            if _speaks(gc) and not (gc.has_digits and not gc.words) and self.status.get(gc.i) != "ok":
                sh = tracker.predict(gc.start)
                r = plausible(gc, self.align_one(gc, sh), sh, self.window_s)
                if r.status == "ok":
                    self.emit(gc, r)
                    self.good(tracker, gc, r)
        return pick

    def _confirm(self, pick: int, cue: Cue, res: Result, group, slope: float):
        """A hit counts only when cues well away from the search cue land on the same
        level, each searched on its own in the ordinary window.

        Neighbouring cues prove nothing: the alignment forces the whole text of a window
        onto the audio in order, so on a measured episode a block of 12 consecutive cues
        was placed in speech of another scene, 100 s from the truth, at levels within
        1 s of each other for the first five. Cues CONFIRM_DISTANCES_S further on share
        no window with the search cue; if their text really lies at the same level they
        are found there, and if the first hit was an accident they are not."""
        o0 = int(res.start_s * 1000) - cue.start
        far = []
        after = pick + 1
        for dist_s in CONFIRM_DISTANCES_S:
            # The second cue must lie after the first: in a long silence both distances
            # reach the same cue, and one cue cannot confirm twice.
            j = next((j for j in range(after, len(group))
                      if _speaks(self.cues[group[j]]) and not (self.cues[group[j]].has_digits and not self.cues[group[j]].words)
                      and abs(self.cues[group[j]].start - cue.start) >= dist_s * 1000), None)
            if j is None:
                return None            # too close to the end of the audio to be sure: leave it unsure
            after = j + 1
            c2 = self.cues[group[j]]
            expected = int(o0 + slope * (c2.start - cue.start))
            r2 = plausible(c2, self.align_one(c2, expected), expected, self.window_s)
            if r2.status != "ok":
                return None
            far.append((c2.start - cue.start, int(r2.start_s * 1000) - c2.start, c2, r2))
        (x1, o1, _, _), (x2, o2, _, _) = far
        # the three levels must lie on one line that is no steeper than a frame-rate error can be
        b = (o2 - o0) / x2
        if abs(b) > MAX_SLOPE or abs(o1 - (o0 + b * x1)) > JUMP_CONFIRM_TOL_MS:
            return None
        return o0, [(c2, r2) for _, _, c2, r2 in far]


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
