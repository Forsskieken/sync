"""align_rules - turn "when was it spoken" into "when should the cue show".

Pure functions, no torch, no I/O: app.py runs them on the results of the
worker, and the tests run them on hand-made cases. All times are integer ms.

Input per cue is the spoken start S and end E that the model found, plus the
status (anything but "ok" leaves the cue exactly as it was). The settings are
the page's menu values; the server checks their ranges before they get here.

Order of precedence, heaviest first:
    spoken words  >  gap between cues  >  minimum reading time  >  lead and tail margins
so margins and reading time give way when two cues meet, and the words never do.
"""

import bisect
import re
import statistics
from typing import Dict, List, Optional

DEFAULTS = {
    "lead": 150,        # ms before the first spoken word
    "tail": 400,        # ms after the last spoken word
    "cps": 17,          # reading speed in characters per second (usual subtitle norm)
    "max_dur": 7000,    # ms; longer only when the speech itself is longer
    "gap": 80,          # ms between cues, about two video frames
    "fast_gap": 700,    # ms: below this silence between two speakers it is "fast"
    "fast_lead": 250,   # ms lead in front of a cue that follows a fast switch
}
# One word like "No." is spoken in well under a second but must stay readable.
MIN_READ_MS = 1000
# CTC spans are tight around the letters; a span under this is stretched to it
# so a one-word cue does not get a zero-length speech core.
MIN_SPOKEN_MS = 300

_TAGS = re.compile(r"<[^>]*>|\{\\[^}]*\}")

# --- neighbours decide about cues the model could not place -------------------------
# Measured on a real episode (S02E01): a clean run found 577 of 588 cues, but the 11 unsure
# ones stayed where they were, and speech of their neighbours (moved 6 s) then landed "inside"
# them: a conflict. A conflicting cue is an untouched cue for its own neighbours, so one unsure
# cue turned a stretch of 50 good results into 69 cues that did not move at all.
# Two rules prevent that: a cue without a trustworthy result follows its neighbours, and a
# result that contradicts both neighbours is not trusted.
NEIGHBOURS = 3                    # good cues per side that decide (their median, one stray cannot)
# An "ok" more than this from the offset of BOTH sides is rejected. Good cues of a corrected
# subtitle lie within 0.3 s of their neighbours (the worst of 557 in a clean S02E01 run: 0.7 s);
# one-word cues are the ones the model places in a wrong sentence, so they get the tighter limit.
# The limits were 1.5 and 3 s at first; a clean S02E01 run then still had four cues of 6-10 words
# that lay 2.0-3.1 s from the level of both sides (the model had stretched their span over
# another cue's speech), and those stayed wrong. Nothing correct lies between 0.7 and 2.0 s.
OUTLIER_SHORT_MS = 1000           # cues of one or two words
OUTLIER_MS = 1500
# A frame-rate error is a slope of at most 4.3 %: neighbours further away may differ that much
# without anything being wrong. 5 % is the same ceiling align_core uses (MAX_SLOPE).
DRIFT = 0.05
# --- cues must not overtake each other ----------------------------------------------
# Seen on a real episode: the last line of a five-line file moved 16.8 s where the others moved
# 27-29 s, and so came to stand before its predecessors. _outliers could not reject it: it had
# neighbours on one side only and those differed 2 s among themselves. Loosening that would
# also reject good cues at a real jump and would still not guard the order, hence a rule of
# its own.
# Good cues compared with each cue, per side, in original time. Eight reaches past a short run
# of wrong results and keeps the work linear on a file of thousands of cues.
ORDER_NEIGHBOURS = 8
# Spoken starts this much "the wrong way round" are still measurement noise of the model.
ORDER_TOL_MS = 500
# Further from the nearest good cue than this, a guess is a guess: such a cue stays untouched
# (a stretch of audio that is really missing, or a subtitle that does not fit).
ESTIMATE_MAX_GAP_MS = 120_000
# Below this the estimate is "no shift" and the cue is simply left as it is.
ESTIMATE_MIN_SHIFT_MS = 100


def _chars(text: str) -> int:
    return len(re.sub(r"\s+", " ", _TAGS.sub("", text)).strip())


def apply(cues: List[dict], results: Dict[int, dict], settings: Optional[dict] = None) -> List[dict]:
    """New times for every cue.

    cues     [{start, end, text}] as the page has them
    results  {position in cues: {status, spoken_start, spoken_end, reason}}
    returns  one dict per cue: {i, start, end, state, shift, reason} where state is
             verschoven | ingekort | geschat | conflict | niet_gesproken | onzeker | wacht
             ("wacht": no result for this cue yet, it keeps its times; "geschat": no usable
             result, moved by the offset of its neighbours).
    """
    s = {**DEFAULTS, **(settings or {})}
    n = len(cues)
    out = [{"i": k, "start": c["start"], "end": c["end"], "state": "wacht", "shift": 0, "reason": ""}
           for k, c in enumerate(cues)]
    spoken: Dict[int, tuple] = {}
    unsure: List[int] = []              # no usable result: follow the neighbours
    obstacles = []                      # [start, end] of cues that stay where they are
    for k in range(n):
        r = results.get(k)
        if r is None:
            continue
        status = r.get("status")
        out[k]["reason"] = r.get("reason") or ""
        if status == "ok":
            a, b = r["spoken_start"], r["spoken_end"]
            if b <= a:
                # A span that runs backwards is a model error, not a cue to move.
                out[k].update(state="onzeker", reason="bad_span")
                unsure.append(k)
                continue
            spoken[k] = (a, max(b, a + MIN_SPOKEN_MS))
        elif status == "niet_gesproken":
            out[k]["state"] = "niet_gesproken"
            obstacles.append((cues[k]["start"], cues[k]["end"]))
        else:
            out[k]["state"] = "onzeker"
            unsure.append(k)

    for k, why in _outliers(cues, spoken).items():
        del spoken[k]
        out[k].update(state="onzeker", reason=why)
        unsure.append(k)
    overtaking = _out_of_order(cues, spoken)
    for k, why in overtaking.items():
        del spoken[k]
        out[k].update(state="onzeker", reason=why)
        unsure.append(k)
    estimated: Dict[int, int] = {}      # cue -> offset guessed from the neighbours
    good = sorted(spoken)               # a snapshot: a guess is never the basis of another guess
    for k in unsure:
        off = _estimate(cues, spoken, good, k)
        if off is None:
            obstacles.append((cues[k]["start"], cues[k]["end"]))
        else:
            estimated[k] = off
    for k, off in estimated.items():
        if k not in overtaking:
            spoken[k] = (cues[k]["start"] + off, max(cues[k]["end"] + off, cues[k]["start"] + off + MIN_SPOKEN_MS))
    # A cue rejected for its order gets a guess that cannot overtake either.
    for k, span in _fit_in_order(cues, spoken, good, {k: estimated[k] for k in overtaking if k in estimated},
                                 s["gap"]).items():
        if span is None:
            del estimated[k]
            out[k].update(state="onzeker", reason="estimate does not fit between its neighbours")
        else:
            spoken[k] = span

    conflicts: set = set()
    # A conflict turns a cue into an obstacle for its neighbours, so the plan is
    # redone; at most one extra pass per conflict, and conflicts are rare.
    # A guessed cue never becomes one: its place is a guess anyway, and an obstacle at the
    # old place is what started the cascade described at the top.
    while True:
        active = sorted((k for k in spoken if k not in conflicts), key=lambda k: (spoken[k][0], k))
        plan, bad = _plan(cues, spoken, active, obstacles + [(cues[k]["start"], cues[k]["end"]) for k in conflicts], s)
        if bad is None:
            break
        if bad in estimated:
            del spoken[bad], estimated[bad]
            out[bad].update(state="onzeker", reason="estimate does not fit between its neighbours")
        else:
            conflicts.add(bad)
    for k in conflicts:
        out[k].update(state="conflict", reason="speech inside an untouched cue")
    for k, (ns, ne, short) in plan.items():
        if k in estimated:
            out[k].update(start=ns, end=ne, shift=ns - cues[k]["start"], state="geschat",
                          reason=f"no usable result: moved {estimated[k] / 1000:+.1f} s like its neighbours"
                                 + (f" ({out[k]['reason']})" if out[k]["reason"] else ""))
        else:
            out[k].update(start=ns, end=ne, shift=ns - cues[k]["start"],
                          state="ingekort" if short else "verschoven")
    return out


def _words(text: str) -> int:
    return len(re.findall(r"\w+", _TAGS.sub("", text)))


def _side(cues, spoken, good: List[int], k: int, left: bool):
    """(median start, median offset) of the NEIGHBOURS nearest good cues on one side of k,
    or None. `good` is the sorted list of good cue positions."""
    pos = bisect.bisect_left(good, k)
    near = good[max(0, pos - NEIGHBOURS):pos] if left else good[pos + (1 if pos < len(good) and good[pos] == k else 0):][:NEIGHBOURS]
    if not near:
        return None
    return (statistics.median(cues[j]["start"] for j in near),
            statistics.median(spoken[j][0] - cues[j]["start"] for j in near))


def _outliers(cues, spoken) -> Dict[int, str]:
    """{cue: reason} for "ok" results that disagree with both sides. A cue on the edge of a
    real jump agrees with the side it belongs to, and is kept. At the start or end of the
    list there is one side only; then the three neighbours must agree among themselves, or
    there is nothing to judge by."""
    good = sorted(spoken)
    bad: Dict[int, str] = {}
    for k in good:
        c = cues[k]
        off = spoken[k][0] - c["start"]
        limit = OUTLIER_SHORT_MS if _words(c["text"]) <= 2 else OUTLIER_MS
        verdicts = []
        for left in (True, False):
            side = _side(cues, spoken, good, k, left)
            if side is None:
                continue
            t, o = side
            tol = limit + DRIFT * abs(c["start"] - t)
            verdicts.append(abs(off - o) > tol)
        if verdicts and all(verdicts) and (len(verdicts) == 2 or _calm(cues, spoken, good, k)):
            bad[k] = "result contradicts both neighbours"
    return bad


def _calm(cues, spoken, good, k) -> bool:
    """The (single side of) neighbours agree among themselves within 1.5 s."""
    pos = bisect.bisect_left(good, k)
    near = good[max(0, pos - NEIGHBOURS):pos] or good[pos + 1:pos + 1 + NEIGHBOURS]
    offs = [spoken[j][0] - cues[j]["start"] for j in near]
    return len(offs) >= 2 and max(offs) - min(offs) <= OUTLIER_SHORT_MS


def _out_of_order(cues, spoken) -> Dict[int, str]:
    """{cue: reason} for "ok" results that would overtake another cue. Order is the order of
    the original start times (not of the file); cues that overlap in the original have none.
    A cue that moved like the cues around it is never rejected: if both cues of a swapped pair
    did, the audio really has the scenes in another order."""
    order = sorted(spoken, key=lambda k: (cues[k]["start"], k))
    offset = {k: spoken[k][0] - cues[k]["start"] for k in order}
    suspects: Dict[int, set] = {}       # unsupported cue -> the cues it is inverted with

    def inverted(a, b):                 # a comes first in the original
        return (cues[b]["start"] >= cues[a]["end"] and cues[b]["start"] > cues[a]["start"]
                and spoken[a][0] - spoken[b][0] > ORDER_TOL_MS)

    def supported(pos):
        k = order[pos]
        for side in (order[max(0, pos - NEIGHBOURS):pos], order[pos + 1:pos + 1 + NEIGHBOURS]):
            same = sum(1 for j in side if abs(offset[k] - offset[j])
                       <= OUTLIER_MS + DRIFT * abs(cues[k]["start"] - cues[j]["start"]))
            if same >= 2:
                return True
        return False

    def look(pos):
        k = order[pos]
        partners = {j for j in order[max(0, pos - ORDER_NEIGHBOURS):pos] if inverted(j, k)}
        partners |= {j for j in order[pos + 1:pos + 1 + ORDER_NEIGHBOURS] if inverted(k, j)}
        if partners and not supported(pos):
            suspects[k] = partners
        else:
            suspects.pop(k, None)

    def rank(k):
        """Higher is more suspect: distance from what the neighbours did, then fewer words."""
        pos = order.index(k)
        near = [offset[j] for j in order[max(0, pos - NEIGHBOURS):pos] + order[pos + 1:pos + 1 + NEIGHBOURS]
                if j not in suspects[k]]
        away = abs(offset[k] - statistics.median(near)) if near else 0
        return away, -_words(cues[k]["text"])

    for pos in range(len(order)):
        look(pos)
    bad: Dict[int, str] = {}
    while suspects:
        most = max(len(p) for p in suspects.values())
        ranks = {k: rank(k) for k, p in suspects.items() if len(p) == most}
        worst = max(ranks, key=ranks.get)
        # Nothing tells a tied pair apart: reject both rather than pick by file position.
        drop = [worst] + [j for j in suspects[worst] if ranks.get(j) == ranks[worst]]
        for k in drop:
            pos = order.index(k)
            del order[pos]
            suspects.pop(k, None)       # the first of a tied pair may already have cleared it
            bad[k] = "out of order with its neighbours"
            # only cues this close can have had k as a partner or as support
            for near in range(max(0, pos - ORDER_NEIGHBOURS), min(len(order), pos + ORDER_NEIGHBOURS)):
                look(near)
    return bad


def _fit_in_order(cues, spoken, good: List[int], offsets: Dict[int, int], gap: int) -> dict:
    """{cue: (spoken start, end) or None} for the guesses of cues that were out of order:
    after the good cue before them, before the good cue after them, both taken in original
    order. None: there is not even room for the shortest possible speech."""
    def key(k):
        return cues[k]["start"], k

    ordered = sorted(good, key=key)
    keys = [key(k) for k in ordered]
    out, taken = {}, {}                 # taken: position in `ordered` -> end of the last guess there
    for k in sorted(offsets, key=key):
        pos = bisect.bisect_left(keys, key(k))
        start = cues[k]["start"] + offsets[k]
        length = max(cues[k]["end"] - cues[k]["start"], MIN_SPOKEN_MS)
        ends = [taken[pos]] if pos in taken else []
        if pos:
            ends.append(spoken[ordered[pos - 1]][1])
        low = max(ends) + gap if ends else 0
        high = spoken[ordered[pos]][0] - gap if pos < len(ordered) else None
        if high is not None:
            if high - low < MIN_SPOKEN_MS:
                out[k] = None
                continue
            start = min(start, high - length)
        start = max(start, low)
        end = start + length if high is None else min(start + length, high)
        out[k] = (start, end)
        taken[pos] = end
    return out


def _estimate(cues, spoken, good: List[int], k: int) -> Optional[int]:
    """Offset (ms) for a cue without a usable result, from the good cues around it, or None.
    Both sides agree: a straight line between them in time (a frame-rate drift continues
    through the gap). They disagree: a jump lies between them, and the nearer side wins."""
    sides = []
    for left in (True, False):
        side = _side(cues, spoken, good, k, left)
        if side is not None and abs(cues[k]["start"] - side[0]) <= ESTIMATE_MAX_GAP_MS:
            sides.append(side)
    if not sides:
        return None
    if len(sides) == 2:
        (t1, o1), (t2, o2) = sides
        if abs(o1 - o2) <= OUTLIER_SHORT_MS + DRIFT * (t2 - t1) and t2 > t1:
            off = o1 + (o2 - o1) * (cues[k]["start"] - t1) / (t2 - t1)
        else:
            off = min(sides, key=lambda x: abs(cues[k]["start"] - x[0]))[1]
    else:
        off = sides[0][1]
    off = int(round(off))
    return off if abs(off) >= ESTIMATE_MIN_SHIFT_MS else None


def _plan(cues, spoken, active, obstacles, s):
    """(plan, conflicting cue or None). plan: {k: (start, end, shortened)}."""
    new = {}
    for pos, k in enumerate(active):
        S, E = spoken[k]
        prev_k = active[pos - 1] if pos else None
        next_k = active[pos + 1] if pos + 1 < len(active) else None
        lead = s["fast_lead"] if prev_k is not None and S - spoken[prev_k][1] < s["fast_gap"] else s["lead"]
        ns = max(0, S - lead)
        ne = E + s["tail"]
        ne = max(ne, ns + max(MIN_READ_MS, _chars(cues[k]["text"]) * 1000 // s["cps"]))
        ne = max(E, min(ne, ns + s["max_dur"]))
        if next_k is not None and spoken[next_k][0] - E < s["fast_gap"]:
            # Fast switch: stay up until just before the next cue instead of
            # disappearing for a moment and flashing back.
            ne = max(E, spoken[next_k][0] - s["fast_lead"] - s["gap"])
        # Untouched cues: speech inside one is a conflict; otherwise margins stop at them.
        for fs, fe in obstacles:
            if S < fe and E > fs:
                return None, k
            if fe <= S:
                ns = max(ns, min(fe + s["gap"], S))
            elif fs >= E:
                ne = min(ne, max(fs - s["gap"], E))
        new[k] = [ns, ne, False]

    for a, b in zip(active, active[1:]):
        Ea, Sb = spoken[a][1], spoken[b][0]
        if Sb - Ea < s["gap"]:
            # Speakers talk over each other, or so close that the gap does not
            # fit: both cues keep their spoken start, the earlier one is cut to
            # make room. It may end up shorter than its speech.
            cut = Sb - s["gap"]
            new[b][0] = Sb
            if cut < new[a][1]:
                new[a][1] = cut
            if cut < Ea:
                new[a][2] = True
            if new[a][1] - new[a][0] < MIN_SPOKEN_MS:
                return None, a
        elif new[a][1] + s["gap"] > new[b][0]:
            mid = (Ea + Sb) // 2
            new[a][1] = mid - s["gap"] // 2
            new[b][0] = mid + (s["gap"] - s["gap"] // 2)
    return {k: tuple(v) for k, v in new.items()}, None
