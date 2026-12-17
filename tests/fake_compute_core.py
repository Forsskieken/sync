#!/usr/bin/env python3
"""Stand-in for align_compute.py that runs the real run_alignment against the
fake engine (tests/fake_engine.py), so a worker test sees real jump searches and
real final counters without torch.

FAKE_TRUTH   JSON {"base": s, "jumps": [[at_s, delta_s], ...], "ratio": r}: where the speech is
--mode stop:0.4   exit with code 2 after that share of the cues (a GPU that dropped out)
"""
import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import align_core as core  # noqa: E402
from fake_engine import FakeEngine  # noqa: E402

ap = argparse.ArgumentParser()
for a in ("--meta", "--audio", "--models", "--device", "--threads", "--parent-pid", "--mode"):
    ap.add_argument(a)
args = ap.parse_args()
meta = json.load(open(args.meta))
truth = json.loads(os.environ.get("FAKE_TRUTH", "{}"))


def true_start(c):
    t = c.start / 1000
    return t * truth.get("ratio", 1.0) + truth.get("base", 0.0) + sum(d for at, d in truth.get("jumps", []) if t >= at)


def out(o):
    print(json.dumps(o), flush=True)


cues = [core.make_cue(c["i"], c["start"], c["end"], c["text"]) for c in meta["cues"]]
mode = args.mode or ""
stop_after = (float(mode.split(":")[1]) if mode.startswith("stop:") else 1.0) * len(cues)
seen, stats = set(), {}


def emit(i, r):
    out({"i": i, "status": r.status, "spoken_start": None if r.start_s is None else round(r.start_s * 1000),
         "spoken_end": None if r.end_s is None else round(r.end_s * 1000), "confidence": r.conf, "reason": r.reason})
    seen.add(i)


out({"event": "loaded", "load_s": 0.1, "device": args.device, "rss_mib": 10})
try:
    core.run_alignment(cues, meta["from_ms"], meta["window_ms"] / 1000, 100000.0, FakeEngine(true_start), emit,
                       todo=meta.get("todo"), initial_shift_ms=meta.get("shift_ms", 0),
                       jump_search_s=meta.get("jump_search_ms", 0) / 1000,
                       anchors=[tuple(a) for a in meta.get("anchors", [])], stats=stats,
                       should_stop=lambda: len(seen) >= stop_after)
except Exception as e:  # noqa: BLE001
    out({"done": False, "error": str(e)[:200], "retryable": True})
    sys.exit(1)
if len(seen) >= stop_after < len(cues):
    sys.exit(2)
out({"done": True, "processed": len(seen), "device": args.device, "rtf": 0.01, "load_s": 0.1, **stats})
