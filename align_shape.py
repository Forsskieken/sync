"""align_shape - what the aligned cues say about the *shape* of the error: jumps
(the subtitle is moved by a block from some point on) and a frame-rate error
(the shift grows evenly over the whole episode).

Pure functions on lists of (nominal start ms, offset ms) points - the good cues -
so they are tested without audio and do not care where the cues were computed.
align_job calls them after align_rules.apply; the page shows the result.
"""

import statistics
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from align_core import MAX_SLOPE, theil_sen

Point = Tuple[int, int]            # (nominal start ms, spoken - nominal ms)

# The same list as FPS in sync.html. Keep them in step: a pair offered here must
# be one the page's "Van" and "Naar" selects can show.
FPS = (23.976, 24, 25, 29.97, 30, 50, 59.94, 60)

JUMP_SPLIT_MS = 10_000      # a step of more than this between neighbours is a jump ...
SPLIT_DRIFT = MAX_SLOPE     # ... beyond what a frame-rate error alone adds over the distance
MIN_SEG_CUES = 10           # a segment with fewer cues says nothing about a slope
MIN_SEG_SPAN_MS = 60_000
MIN_CUES = 30               # the blueprint: 30 good cues over 10 minutes before a rate is claimed
MIN_SPAN_MS = 10 * 60_000
MAX_FIT_POINTS = 200        # Theil-Sen looks at all pairs; 200 points are 20 000, 900 would be 400 000
RATE_TOLERANCE = 0.0005     # 0.05 % relative: 25/24 and 25/23.976 differ by 0.1 %, so they stay apart
# Below this the error is under 3 s per hour and the tracker follows it itself.
# 24 -> 23.976 and 30 -> 29.97 are both 1.001, so they cannot be told apart by the
# ratio and both pass this limit (the blueprint lists 24/23.976 as recognised and
# 30/29.97 as not proposed, which no ratio test can do); match_fps returns every
# pair and the page prefers the one whose "naar" is the video's frame rate.
MIN_RATE_DEVIATION = 0.0008
MAX_SPREAD = 0.0003         # slopes of the segments may differ this much before we do not trust the rate


@dataclass
class Segment:
    from_ms: int        # nominal time of the first and the last good cue
    to_ms: int
    offset_ms: int      # median offset
    cues: int


@dataclass
class RateGuess:
    ratio: float            # 1 + slope: spoken time / nominal time
    spread: float           # weighted spread of the slopes of the segments
    cues: int
    span_ms: int            # nominal time the cues cover
    start_offset_ms: int    # offset at the first good cue, from the line
    drift_ms: int           # how much the offset grows over `span_ms`

    @property
    def reliable(self) -> bool:
        return self.spread <= MAX_SPREAD


def _split(points: Sequence[Point]) -> List[List[Point]]:
    """The good cues in stretches of one level. A step in offset bigger than
    JUMP_SPLIT_MS between two neighbouring cues is a jump; over a long gap the
    steady growth of a frame-rate error is allowed on top, or a sparse stretch
    would be cut in two for nothing."""
    segs, cur = [], []
    for p in sorted(points):
        if cur and abs(p[1] - cur[-1][1]) > JUMP_SPLIT_MS + SPLIT_DRIFT * (p[0] - cur[-1][0]):
            segs.append(cur)
            cur = []
        cur.append(p)
    return segs + [cur] if cur else segs


def segments(points: Sequence[Point]) -> List[Segment]:
    return [Segment(c[0][0], c[-1][0], int(statistics.median(y for _, y in c)), len(c)) for c in _split(points)]


def estimate_rate(points: Sequence[Point]) -> Optional[RateGuess]:
    """Theil-Sen slope per segment, averaged weighted by the number of cues. None
    when there are too few good cues, over too short a time, to claim anything."""
    parts = [s for s in _split(points) if len(s) >= MIN_SEG_CUES and s[-1][0] - s[0][0] >= MIN_SEG_SPAN_MS]
    cues = sum(len(s) for s in parts)
    span = sum(s[-1][0] - s[0][0] for s in parts)
    if cues < MIN_CUES or span < MIN_SPAN_MS:
        return None
    fits = []
    for s in parts:
        step = -(-len(s) // MAX_FIT_POINTS)
        fit = theil_sen(s[::step])
        if fit is not None:
            fits.append((fit, len(s), s))
    if not fits:
        return None
    total = sum(n for _, n, _ in fits)
    slope = sum(f[1] * n for f, n, _ in fits) / total
    spread = (sum(n * (f[1] - slope) ** 2 for f, n, _ in fits) / total) ** 0.5
    first = fits[0]
    x0 = first[2][0][0]
    pts_all = sorted(points)
    return RateGuess(ratio=1 + slope, spread=spread, cues=total, span_ms=pts_all[-1][0] - pts_all[0][0],
                     start_offset_ms=int(first[0][0] + first[0][1] * x0),
                     drift_ms=int(slope * (pts_all[-1][0] - pts_all[0][0])))


def match_fps(ratio: float, prefer_to: Optional[float] = None) -> List[Tuple[float, float]]:
    """The (van, naar) pairs from FPS that the page's "Framerate omzetten" would apply
    as exactly this ratio. Empty when none fits or the ratio is too close to 1.

    Direction: the page multiplies every time by from / to (fpsFactor in sync.html:
    `f = from / to`). A subtitle made for 25 fps on a 23.976 fps video has to be
    stretched: its spoken time is later than its nominal time by 25 / 23.976 =
    1.0427, so the pair is (25, 23.976), not the other way round.

    Several pairs share a ratio (24/23.976, 30/29.97 and 60/59.94 are all 1.001);
    the one whose `naar` is the video's frame rate, when given, comes first.
    """
    if abs(ratio - 1) < MIN_RATE_DEVIATION:
        return []
    hits = [(a, b) for a in FPS for b in FPS if a != b and abs(ratio / (a / b) - 1) <= RATE_TOLERANCE]
    hits.sort(key=lambda p: (p[1] != prefer_to, abs(ratio / (p[0] / p[1]) - 1)))
    return hits


def shape_of(points: Sequence[Point], prefer_to: Optional[float] = None) -> dict:
    """Everything the job and the page need: the segments, the jumps between them,
    and the frame-rate proposal (None when the rate is not clear)."""
    segs = segments(points)
    jumps = [{"at_ms": b.from_ms, "delta_ms": b.offset_ms - a.offset_ms} for a, b in zip(segs, segs[1:])]
    guess = estimate_rate(points)
    pairs = match_fps(guess.ratio, prefer_to) if guess and guess.reliable else []
    return {"segments": [s.__dict__ for s in segs], "jumps": jumps,
            "rate": None if guess is None else round(guess.ratio, 5),
            "rate_reliable": bool(guess and guess.reliable),
            "rate_cues": guess.cues if guess else 0,
            "start_offset_ms": guess.start_offset_ms if guess else None,
            "drift_ms": guess.drift_ms if guess else None,
            "fps_from": pairs[0][0] if pairs else None, "fps_to": pairs[0][1] if pairs else None,
            "fps_pairs": [list(p) for p in pairs]}
