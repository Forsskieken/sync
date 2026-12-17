#!/usr/bin/env python3
"""Stand-in for align_compute.py in the worker tests: same arguments, same output
lines, no torch. FAKE_MODE selects the behaviour."""
import argparse
import json
import os
import sys
import time

ap = argparse.ArgumentParser()
for a in ("--meta", "--audio", "--models", "--device", "--threads", "--parent-pid", "--mode"):
    ap.add_argument(a)
args = ap.parse_args()
mode = args.mode or os.environ.get("FAKE_MODE", "ok")
meta = json.load(open(args.meta))


def out(o):
    print(json.dumps(o), flush=True)


out({"event": "loaded", "load_s": 0.1, "device": args.device, "rss_mib": 10})
if mode == "device-echo":
    out({"i": meta["cues"][0]["i"], "status": "ok", "spoken_start": 1, "spoken_end": 2,
         "confidence": None, "reason": args.device})
cues = [c for c in meta["cues"] if "todo" not in meta or c["i"] in meta["todo"]]
for n, c in enumerate(cues):
    if mode == "bad-cue" and n == 1:      # one cue the compute could not do (not "not found in the audio")
        out({"i": c["i"], "status": "fout", "spoken_start": None, "spoken_end": None,
             "confidence": None, "reason": "RuntimeError: boom"})
        continue
    out({"i": c["i"], "status": "ok", "spoken_start": c["start"] + 5000, "spoken_end": c["end"] + 5000,
         "confidence": -0.1, "reason": ""})
    if mode in ("sleep", "crash") and n == 0:
        if mode == "crash":
            sys.exit(2)
        open(os.environ["FAKE_PIDFILE"], "w").write(str(os.getpid()))
        time.sleep(60)
out({"done": True, "processed": len(cues), "device": args.device, "rtf": 0.01, "load_s": 0.1})
