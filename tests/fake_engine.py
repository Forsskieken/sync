"""A stand-in for the model that knows where every cue really is.

`truth(cue)` gives the true start of a cue in seconds (None = that stretch of
audio does not exist). The engine says "ok" at the true time when it lies inside
the audio window [ws, we] it is given, and "niet_gevonden" otherwise. That is
what the real model does in the good case, and it lets a test say exactly what
the answer should be. `calls` lists the model calls (`n` counts them), which is what a budget
test needs. `rogue(call_no, target, ws, we)` may return a Result to impersonate
the one thing CTC does that no honest engine does: pin a sentence somewhere in
the wrong audio.
"""
from typing import Callable, Optional

from align_core import Cue, Result


class FakeEngine:
    def __init__(self, truth: Callable[[Cue], Optional[float]], rogue: Optional[Callable] = None):
        self.truth, self.rogue = truth, rogue
        # (cue i, ws, we, ids of the context cues): the shape the older driver tests read
        self.calls = []

    @property
    def n(self) -> int:
        return len(self.calls)

    def align(self, context, target, ws, we):
        self.calls.append((target.i, round(ws, 1), round(we, 1), [c.i for c in context]))
        if self.rogue is not None:
            r = self.rogue(self.n, target, ws, we)
            if r is not None:
                return r
        t = self.truth(target)
        dur = max(0.4, len(target.text) / 20)       # same expectation as plausible()
        if t is not None and ws <= t and t + dur <= we:
            return Result("ok", t, t + dur, -0.1, source="fake")
        return Result("niet_gevonden", reason="not_in_window", source="fake")


def make_cues(n: int, step_ms: int = 4000, words: int = 6):
    """n spoken cues of `words` words each, one every `step_ms`."""
    from align_core import make_cue
    return [make_cue(k, k * step_ms, k * step_ms + 2500, " ".join(f"word{chr(97 + (k + j) % 26)}" for j in range(words)) + ".")
            for k in range(n)]
