#!/usr/bin/env python3
"""srt_warp.py - make a deliberately distorted copy of a good srt, for testing
the aligner on jumps and frame-rate errors. Test tool, not part of the product.

  srt_warp.py IN.srt OUT.srt [--offset S] [--ratio R] [--jump AT_S:DELTA_S ...] [--truth T.json]

A cue that starts at t (seconds, in IN) moves to

    t * R + OFFSET + sum(DELTA of every --jump with AT <= t)

AT is a time in the *input* subtitle, so the same --jump means the same cut
whatever ratio is used. A negative DELTA would make the cues just before the cut
overlap the cues after it; the cues in that stretch are dropped (a stretch of
audio that is simply not there), and the number is reported.

--truth writes [[output index, input start ms, output start ms], ...], so a
measurement can compare cue by cue even when cues were dropped.

Plain text processing: reads IN, writes OUT, nothing else, and refuses to
overwrite its input.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import subs  # noqa: E402  (the same srt reader and writer as the product)


def parse_jump(s: str) -> Tuple[float, float]:
    at, sep, delta = s.partition(":")
    if not sep:
        raise argparse.ArgumentTypeError(f"--jump wants AT_S:DELTA_S, got {s!r}")
    try:
        return float(at), float(delta)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--jump wants numbers, got {s!r}") from None


def warp(cues: List[dict], offset_s: float = 0.0, ratio: float = 1.0,
         jumps: List[Tuple[float, float]] = ()) -> Tuple[List[dict], List[tuple]]:
    """Returns (new cues, [(input start ms, output start ms) per new cue]).
    The cues' own durations are scaled with the ratio and kept otherwise."""
    dropped_zones = [(at + d, at) for at, d in jumps if d < 0]   # [from, to) in input seconds
    out, truth = [], []
    for c in cues:
        t = c["start"] / 1000
        if any(a <= t < b for a, b in dropped_zones):
            continue
        shift_ms = offset_s * 1000 + sum(d for at, d in jumps if at <= t) * 1000
        start = round(c["start"] * ratio + shift_ms)
        end = round(c["end"] * ratio + shift_ms)
        if start < 0:
            continue                   # shifted before the start of the video: gone
        out.append({"start": start, "end": max(end, start + 1), "text": c["text"]})
        truth.append((c["start"], start))
    return out, truth


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src", type=Path)
    ap.add_argument("dest", type=Path)
    ap.add_argument("--offset", type=float, default=0.0, help="seconds added to every cue")
    ap.add_argument("--ratio", type=float, default=1.0, help="multiplies every time (from 00:00:00)")
    ap.add_argument("--jump", type=parse_jump, action="append", default=[], metavar="AT_S:DELTA_S")
    ap.add_argument("--truth", type=Path)
    args = ap.parse_args(argv)
    if not 0.5 <= args.ratio <= 2.0:
        ap.error("--ratio must be between 0.5 and 2.0")
    # resolve() so a symlink or a "./x/../x" spelling cannot get round the check.
    if args.dest.resolve() == args.src.resolve():
        ap.error("the output path is the input path; refusing to overwrite the original")
    # --truth is written too, so it may not be the original (or the output) either.
    if args.truth and args.truth.resolve() in (args.src.resolve(), args.dest.resolve()):
        ap.error("--truth is the same file as the input or the output; refusing to overwrite it")
    cues = subs.parse_srt(subs.read_text(args.src), str(args.src))
    new, truth = warp(cues, args.offset, args.ratio, args.jump)
    args.dest.write_text(subs.render_srt(new, str(args.dest)), encoding="utf-8")
    if args.truth:
        args.truth.write_text(json.dumps([[n, a, b] for n, (a, b) in enumerate(truth)]))
    print(f"srt_warp: {len(cues)} cues in, {len(new)} out ({len(cues) - len(new)} dropped), wrote {args.dest}",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
