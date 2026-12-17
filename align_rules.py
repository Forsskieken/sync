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

import re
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


def _chars(text: str) -> int:
    return len(re.sub(r"\s+", " ", _TAGS.sub("", text)).strip())


def apply(cues: List[dict], results: Dict[int, dict], settings: Optional[dict] = None) -> List[dict]:
    """New times for every cue.

    cues     [{start, end, text}] as the page has them
    results  {position in cues: {status, spoken_start, spoken_end, reason}}
    returns  one dict per cue: {i, start, end, state, shift, reason} where state is
             verschoven | ingekort | conflict | niet_gesproken | onzeker | wacht
             ("wacht": no result for this cue yet, it keeps its times).
    """
    s = {**DEFAULTS, **(settings or {})}
    n = len(cues)
    out = [{"i": k, "start": c["start"], "end": c["end"], "state": "wacht", "shift": 0, "reason": ""}
           for k, c in enumerate(cues)]
    spoken: Dict[int, tuple] = {}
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
                obstacles.append((cues[k]["start"], cues[k]["end"]))
                continue
            spoken[k] = (a, max(b, a + MIN_SPOKEN_MS))
        elif status == "niet_gesproken":
            out[k]["state"] = "niet_gesproken"
            obstacles.append((cues[k]["start"], cues[k]["end"]))
        else:
            out[k]["state"] = "onzeker"
            obstacles.append((cues[k]["start"], cues[k]["end"]))

    conflicts: set = set()
    # A conflict turns a cue into an obstacle for its neighbours, so the plan is
    # redone; at most one extra pass per conflict, and conflicts are rare.
    while True:
        active = sorted((k for k in spoken if k not in conflicts), key=lambda k: (spoken[k][0], k))
        plan, bad = _plan(cues, spoken, active, obstacles + [(cues[k]["start"], cues[k]["end"]) for k in conflicts], s)
        if bad is None:
            break
        conflicts.add(bad)
    for k in conflicts:
        out[k].update(state="conflict", reason="speech inside an untouched cue")
    for k, (ns, ne, short) in plan.items():
        out[k].update(start=ns, end=ne, shift=ns - cues[k]["start"],
                      state="ingekort" if short else "verschoven")
    return out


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
