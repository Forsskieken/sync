#!/usr/bin/env python3
"""align_compare.py - compare alignment runs with each other, on the TEXT of the cues.

Test tool for the measurement of blueprint 2026-12-18, not part of the product. Reads the
`runs/*.json` files that `align_measure.py run` writes and pairs the cues of two runs by what
they say, not by their number: an advertisement cue at the start of one subtitle and at the end
of another moves every number by one (found on S02E01). A text that occurs more than once
("What?") is paired in order of occurrence.

A run file holds times, statuses and counters, never subtitle text, only a short hash of the
normalised text per cue ("keys"). A file from before that was added needs --srt, the subtitle it
was run on.

  align_compare.py compare REF.json RUN.json [RUN.json ...] [--srt SRT] [--thresholds 0.3,0.5,1]
      per run: the share of the cues that are within each threshold of the reference (only cues
      that are ok in both), the cues that are ok in one and not in the other, the "goed-fout-goed"
      islands, the processing time and the model calls
  align_compare.py disagree REF.json RUN.json [--srt SRT] [--min 0.5] [--max 30] [--show-text]
      the cues that differ by more than --min seconds, for someone to listen to
  align_compare.py stability A.json B.json [--srt SRT]
      the same cue computed twice (on another machine, or on its own output): how many differ by
      more than 50 ms, and by how much at most
  align_compare.py score BASE.json BASE.srt RUN.json RUN.srt --truth T.json
      the measure of the jump/frame-rate measurements (the earlier jump and frame-rate measurements):
      srt_warp.py disturbed BASE.srt into RUN.srt and wrote T.json (which cue became which). Both runs
      go through align_rules.apply, as the page does; per cue that was "ok" in BASE, the start of the
      disturbed run must be where the start of the undisturbed one is. Prints the share within 0.3 and
      0.5 s, and what align_shape makes of the run (jumps, frame rate)

An "island" is a stretch of 1 to 20 cues that lies more than 2 s from the cue before it AND from the
cue after it while those two agree with each other: good - wrong - good. A jump in the subtitle is
not an island (the two sides differ). Islands are counted on the raw results and on what the page
would show after align_rules.apply.
"""

import argparse
import json
import re
import statistics
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import align_rules  # noqa: E402
import subs  # noqa: E402

ISLAND_MIN_S = 2.0
ISLAND_MAX_CUES = 20


def text_key(text: str) -> str:
    """Short hash of the normalised text (no markup, lower case, letters and digits only)."""
    import hashlib
    norm = re.sub(r"[^a-z0-9]+", " ", re.sub(r"<[^>]+>|\{\\[^}]*\}", "", text).lower()).strip()
    return hashlib.sha1(norm.encode()).hexdigest()[:12]


def add_keys(run: dict, srt: Optional[str]) -> List[str]:
    if run.get("keys"):
        return run["keys"]
    if not srt:
        raise SystemExit("align_compare: this run file has no text keys; give --srt, the subtitle it was run on")
    cues = subs.parse_srt(subs.read_text(Path(srt)), srt)
    if len(cues) != len(run["cues"]):
        raise SystemExit(f"align_compare: {srt} has {len(cues)} cues but the run has {len(run['cues'])}; wrong --srt")
    return [text_key(c["text"]) for c in cues]


def load(path: str, srt: Optional[str]) -> dict:
    run = json.loads(Path(path).read_text())
    keys = add_keys(run, srt)
    seen: Dict[str, int] = {}
    by_key: Dict[Tuple[str, int], dict] = {}
    for c, k in zip(run["cues"], keys):
        n = seen.get(k, 0)
        seen[k] = n + 1
        by_key[(k, n)] = c
    run["by_key"] = by_key
    run["name"] = Path(path).stem
    return run


def spoken(c: Optional[dict]) -> Optional[int]:
    return c["spoken_start"] if c and c.get("status") == "ok" and c.get("spoken_start") is not None else None


def pair(a: dict, b: dict) -> List[Tuple[dict, dict]]:
    return [(a["by_key"][k], b["by_key"][k]) for k in a["by_key"] if k in b["by_key"]]


def islands(offsets: List[Optional[float]]) -> List[Tuple[int, int]]:
    """(first, last) index of every island in a list of offsets in seconds (None = no usable result)."""
    good = [(n, o) for n, o in enumerate(offsets) if o is not None]
    found: List[Tuple[int, int]] = []
    i = 1
    while i < len(good) - 1:
        before = good[i - 1][1]
        if abs(good[i][1] - before) <= ISLAND_MIN_S:
            i += 1
            continue
        # good[i] is away from the cue before it: find where the level comes back
        j = i + 1
        while j < len(good) and abs(good[j][1] - before) > ISLAND_MIN_S and j - i <= ISLAND_MAX_CUES:
            j += 1
        # a real island: the level comes back within the limit, and the stretch is away from the cue
        # after it as well (a jump has a different level on the two sides, so it does not qualify)
        if (j < len(good) and j - i <= ISLAND_MAX_CUES and abs(good[j][1] - before) <= ISLAND_MIN_S
                and all(abs(o - good[j][1]) > ISLAND_MIN_S for _, o in good[i:j])):
            found.append((good[i][0], good[j - 1][0]))
            i = j
        else:
            i += 1
    return found


def offsets_raw(run: dict) -> List[Optional[float]]:
    return [None if spoken(c) is None else (c["spoken_start"] - c["start"]) / 1000 for c in run["cues"]]


def applied(run: dict, srt: Optional[str]) -> List[dict]:
    """What the page would show: align_rules.apply on the raw results. The rules need cue durations
    and text length; a run file has neither, so the nominal end is taken as start + 2 s and the text
    length is taken from --srt when given."""
    cues = []
    texts = None
    if srt:
        texts = [c["text"] for c in subs.parse_srt(subs.read_text(Path(srt)), srt)]
    for n, c in enumerate(run["cues"]):
        cues.append({"start": c["start"], "end": c["start"] + 2000, "text": texts[n] if texts else "x" * 30})
    results = {n: {"status": c["status"], "spoken_start": c.get("spoken_start"),
                   "spoken_end": c.get("spoken_end") if c.get("spoken_end") is not None else (c.get("spoken_start") or 0) + 1500,
                   "reason": c.get("reason", "")} for n, c in enumerate(run["cues"])}
    return align_rules.apply(cues, results)


def offsets_applied(run: dict, srt: Optional[str]) -> List[Optional[float]]:
    return [None if r["state"] in ("wacht", "onzeker", "conflict", "niet_gesproken") else r["shift"] / 1000
            for r in applied(run, srt)]


def counts(run: dict) -> dict:
    out: Dict[str, int] = {}
    for c in run["cues"]:
        out[c["status"]] = out.get(c["status"], 0) + 1
    return out


def compare(args) -> int:
    ref = load(args.ref, args.srt)
    ths = [float(x) for x in args.thresholds.split(",")]
    for path in args.runs:
        run = load(path, args.srt)
        both = [(a, b) for a, b in pair(ref, run) if spoken(a) is not None and spoken(b) is not None]
        diffs = [abs(a["spoken_start"] - b["spoken_start"]) / 1000 for a, b in both]
        only_ref = sum(1 for a, b in pair(ref, run) if spoken(a) is not None and spoken(b) is None)
        only_run = sum(1 for a, b in pair(ref, run) if spoken(a) is None and spoken(b) is not None)
        f = run.get("final") or {}
        res = {"run": run["name"], "paired": len(pair(ref, run)), "ok_in_both": len(both),
               **{f"within_{t:g}s_pct": round(100 * sum(1 for d in diffs if d <= t) / len(both), 1) if both else None for t in ths},
               "max_diff_s": round(max(diffs), 2) if diffs else None,
               "ok_only_in_ref": only_ref, "ok_only_in_run": only_run,
               "islands_raw": len(islands(offsets_raw(run))), "islands_after_rules": len(islands(offsets_applied(run, args.srt))),
               "statuses": counts(run), "wall_s": run.get("wall_s"), "run_s": f.get("run_s"),
               "rtf": f.get("rtf"), "model_calls": f.get("model_calls"), "torch_reserved_mib": f.get("torch_reserved_mib"),
               "method": run.get("method", "window")}
        print(json.dumps(res))
    return 0


def disagree(args) -> int:
    ref, run = load(args.ref, args.srt), load(args.run, args.srt)
    texts: Dict[Tuple[str, int], str] = {}
    if args.show_text and args.srt:
        seen: Dict[str, int] = {}
        for c in subs.parse_srt(subs.read_text(Path(args.srt)), args.srt):
            k = text_key(c["text"])
            texts[(k, seen.get(k, 0))] = c["text"].replace("\n", " ")
            seen[k] = seen.get(k, 0) + 1
    rows = []
    for k in ref["by_key"]:
        b = run["by_key"].get(k)
        a = ref["by_key"][k]
        if b is None or spoken(a) is None or spoken(b) is None:
            continue
        d = (b["spoken_start"] - a["spoken_start"]) / 1000
        if abs(d) > args.min:
            rows.append((a["start"], k, a["spoken_start"], b["spoken_start"], d))
    rows.sort()
    print(f"{len(rows)} cues differ by more than {args.min:g} s; the first {min(len(rows), args.max)}:")
    step = max(1, len(rows) // args.max) if len(rows) > args.max else 1
    for start, k, sa, sb, d in rows[::step][:args.max]:
        mm = lambda ms: f"{ms // 60000}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"   # noqa: E731
        print(f"  nominal {mm(start)}  ref {mm(sa)}  run {mm(sb)}  diff {d:+.2f} s" +
              (f"  | {texts.get(k, '')[:70]}" if args.show_text else ""))
    return 0


def stability(args) -> int:
    a, b = load(args.a, args.srt), load(args.b, args.srt)
    both = [(x, y) for x, y in pair(a, b) if spoken(x) is not None and spoken(y) is not None]
    diffs = sorted(abs(x["spoken_start"] - y["spoken_start"]) / 1000 for x, y in both)
    print(json.dumps({"paired": len(pair(a, b)), "ok_in_both": len(both),
                      "over_50ms": sum(1 for d in diffs if d > 0.05), "over_100ms": sum(1 for d in diffs if d > 0.1),
                      "over_1s": sum(1 for d in diffs if d > 1.0), "max_diff_s": round(diffs[-1], 3) if diffs else None,
                      "median_diff_s": round(statistics.median(diffs), 3) if diffs else None}))
    return 0


def _apply_run(srt: str, run_path: str) -> Tuple[List[dict], List[dict], List[dict]]:
    cues = subs.parse_srt(subs.read_text(Path(srt)), srt)
    run = json.loads(Path(run_path).read_text())
    if len(cues) != len(run["cues"]):
        raise SystemExit(f"align_compare: {srt} has {len(cues)} cues, {run_path} has {len(run['cues'])}")
    res = {n: {k: c.get(k) for k in ("status", "spoken_start", "spoken_end", "reason")} for n, c in enumerate(run["cues"])}
    return cues, run["cues"], align_rules.apply(cues, res)


def score(args) -> int:
    import align_shape
    bcues, braw, bout = _apply_run(args.base_srt, args.base)
    rcues, rraw, rout = _apply_run(args.run_srt, args.run)
    by_start = {c["start"]: k for k, c in enumerate(bcues)}
    errs = []
    for ri, ostart, _new in json.loads(Path(args.truth).read_text()):
        k = by_start.get(ostart)
        if k is None or braw[k].get("status") != "ok":
            continue
        errs.append(abs(rout[ri]["start"] - bout[k]["start"]) / 1000)
    points = [(c["start"], r["spoken_start"] - c["start"]) for c, r in zip(rcues, rraw)
              if r.get("status") == "ok" and r.get("spoken_start") is not None]
    shape = align_shape.shape_of(points, prefer_to=args.prefer_to)
    fin = json.loads(Path(args.run).read_text()).get("final") or {}
    print(json.dumps({
        "run": Path(args.run).stem, "judged": len(errs),
        "within_0.3s_pct": round(100 * sum(1 for e in errs if e <= 0.3) / len(errs), 1) if errs else None,
        "within_0.5s_pct": round(100 * sum(1 for e in errs if e <= 0.5) / len(errs), 1) if errs else None,
        "max_err_s": round(max(errs), 1) if errs else None,
        "states": {st: sum(1 for x in rout if x["state"] == st) for st in sorted({x["state"] for x in rout})},
        "jumps": [{"at_s": round(j["at_ms"] / 1000), "delta_s": round(j["delta_ms"] / 1000)} for j in shape["jumps"]],
        "rate": shape["rate"], "fps": [shape["fps_from"], shape["fps_to"]] if shape["fps_from"] else None,
        "chaotic": shape["chaotic"], "wall_s": json.loads(Path(args.run).read_text()).get("wall_s"),
        "matched_share": fin.get("matched_share")}))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("compare")
    c.add_argument("ref")
    c.add_argument("runs", nargs="+")
    c.add_argument("--srt")
    c.add_argument("--thresholds", default="0.3,0.5,1")
    d = sub.add_parser("disagree")
    d.add_argument("ref")
    d.add_argument("run")
    d.add_argument("--srt")
    d.add_argument("--min", type=float, default=0.5)
    d.add_argument("--max", type=int, default=30)
    d.add_argument("--show-text", action="store_true")
    s = sub.add_parser("stability")
    s.add_argument("a")
    s.add_argument("b")
    s.add_argument("--srt")
    sc = sub.add_parser("score")
    sc.add_argument("base")
    sc.add_argument("base_srt")
    sc.add_argument("run")
    sc.add_argument("run_srt")
    sc.add_argument("--truth", required=True)
    sc.add_argument("--prefer-to", type=float, default=23.976, help="the video's frame rate, for the frame-rate proposal")
    args = ap.parse_args(argv)
    return {"compare": compare, "disagree": disagree, "stability": stability, "score": score}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
