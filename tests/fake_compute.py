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


if meta.get("method") == "translate":
    # "Line 3." becomes "Zin 3."; FAKE_TRANSLATE names a JSON file {text: translation} instead.
    # FAKE_SEEN names a file that collects what every run was asked for.
    if os.environ.get("FAKE_SEEN"):
        with open(os.environ["FAKE_SEEN"], "a") as f:
            f.write(json.dumps({k: meta[k] for k in ("source", "target", "todo", "names", "lines")}) + "\n")
    out({"progress": 0, "total": len(meta["todo"])})
    table = json.load(open(os.environ["FAKE_TRANSLATE"])) if os.environ.get("FAKE_TRANSLATE") else {}
    todo = [x for x in meta["lines"] if x["i"] in meta["todo"]]
    if mode == "lost":
        todo = todo[1:]
    if mode == "extra":
        out({"translated": [[10 ** 6, "Zin."]]})
    if mode == "doubt":
        table = {x["text"]: "Zin." * 20 for x in todo}
    for n, x in enumerate(todo):
        out({"translated": [[x["i"], table.get(x["text"], x["text"].replace("Line", "Zin"))]]})
        if n == int(os.environ.get("FAKE_AFTER", "0")) and mode in ("sleep", "crash"):
            if mode == "crash":
                sys.exit(2)
            open(os.environ["FAKE_PIDFILE"], "w").write(str(os.getpid()))
            for _ in range(600):
                time.sleep(0.1)
                out({"progress": n + 1, "total": len(meta["todo"])})
    out({"done": True, "method": "translate", "model": "opus-mt", "lines": len(todo), "retried": 0, "device": "cpu"})
    sys.exit(0)
out({"event": "loaded", "load_s": 0.1, "device": args.device, "rss_mib": 10})
if meta.get("method") == "transcribe":
    # FAKE_WORDS words, half a second apart, in pieces of 1000 like the real child. FAKE_TRANSCRIPT
    # names a JSON file with the words instead.
    for done in (5.0, 10.0):
        out({"progress": done, "total": 20.0})
    if mode in ("sleep", "crash"):
        if mode == "crash":
            sys.exit(2)
        open(os.environ["FAKE_PIDFILE"], "w").write(str(os.getpid()))
        time.sleep(60)
    if mode == "slow":
        # keeps reporting progress, as a real transcription does, until it is stopped
        open(os.environ["FAKE_PIDFILE"], "w").write(str(os.getpid()))
        for n in range(300):
            time.sleep(0.1)
            out({"progress": 10.0 + n / 100, "total": 20.0})
    if os.environ.get("FAKE_TRANSCRIPT"):
        words = json.load(open(os.environ["FAKE_TRANSCRIPT"]))
    else:
        words = [[f" word{n}.", n * 0.5, n * 0.5 + 0.4, 0.9] for n in range(int(os.environ.get("FAKE_WORDS", "6")))]
    for a in range(0, len(words), 1000):
        out({"transcript": words[a:a + 1000]})
    # FAKE_LANGUAGE: what a job with "language" says it heard
    heard = os.environ.get("FAKE_LANGUAGE", "deu")
    if "language" in meta and heard == "ita":
        out({"done": False, "error": "language not supported", "language": "it"})
        sys.exit(0)
    out({"done": True, "method": "transcribe", "device": args.device, "refine": meta.get("refine", True),
         **({"language": heard} if "language" in meta else {}),
         "model": "small.en" if args.device == "cpu" else "large-v3-turbo", "cached": False, "rtf": 0.02,
         "load_s": 0.1, "words": len(words) + int(os.environ.get("FAKE_MISCOUNT", "0")), "peak_rss_mib": 10})
    sys.exit(0)
if meta.get("method") == "global":
    # The global route: progress lines first, then every cue at once, then a final line with its own counters.
    for done in (5.0, 10.0, 20.0):
        out({"progress": done, "total": 20.0})
    if mode in ("sleep", "crash"):
        if mode == "crash":
            sys.exit(2)
        open(os.environ["FAKE_PIDFILE"], "w").write(str(os.getpid()))
        time.sleep(60)
    for c in meta["cues"]:
        out({"i": c["i"], "status": "ok", "spoken_start": c["start"] + 5000, "spoken_end": c["end"] + 5000,
             "confidence": 0.9, "reason": ""})
    out({"done": True, "processed": len(meta["cues"]), "device": args.device, "method": "global",
         "model": "small.en" if args.device == "cpu" else "large-v3-turbo", "refine": meta.get("refine", True),
         "cached": False, "rtf": 0.02, "load_s": 0.1, "words": 12, "ok": len(meta["cues"]), "unsure": 0, "not_found": 0,
         "not_spoken": 0, "matched_share": float(os.environ.get("FAKE_SHARE", "1.0")),
         "loops": json.loads(os.environ.get("FAKE_LOOPS", "[]")), "peak_rss_mib": 10})
    sys.exit(0)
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
