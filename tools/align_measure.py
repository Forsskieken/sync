#!/usr/bin/env python3
"""align_measure.py - run one alignment job against a worker and judge it against
a baseline. Test tool for the jump/frame-rate measurements, not part of the product.

  align_measure.py run --flac A.flac --srt S.srt (--url http://HOST:PORT | --uds SOCK)
                       [--token-file F] [--jump-ms N] [--from-ms N] --out RUN.json
  align_measure.py compare --baseline BASE.json --run RUN.json [--truth T.json]

Standard library only, so it runs on a machine that has nothing but python3. The
output holds times, statuses and counters, never subtitle text.

`compare` pairs a run's cue with the baseline's cue by the truth file written by
srt_warp.py (`--truth`); without one the cues are paired by number. A cue counts
as right when the baseline had it ok, the run has it ok, and the two spoken times
differ by at most --tol seconds (default 0.3).
"""

import argparse
import hashlib
import http.client
import json
import secrets
import socket
import statistics
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import subs  # noqa: E402
from align_compare import text_key  # noqa: E402


class _Unix(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def _conn(args):
    if args.uds:
        return _Unix(args.uds, args.timeout)
    u = args.url.split("://", 1)[1].rstrip("/")
    host, _, port = u.partition(":")
    return http.client.HTTPConnection(host, int(port or 80), timeout=args.timeout)


def run(args) -> int:
    flac = Path(args.flac).read_bytes()
    sha = hashlib.sha256(flac).hexdigest()
    cues = subs.parse_srt(subs.read_text(Path(args.srt)), args.srt)
    meta = {"job_id": uuid.uuid4().hex[:32], "audio_sha256": sha, "from_ms": args.from_ms, "window_ms": args.window_ms,
            "cues": [{"i": n, "start": c["start"], "end": c["end"], "text": c["text"]} for n, c in enumerate(cues)]}
    if args.jump_ms is not None:
        meta["jump_search_ms"] = args.jump_ms
    if args.method != "window":
        # only sent for the global route: a worker that has not been upgraded refuses unknown fields
        meta.update(method=args.method, refine=not args.no_refine)
    headers = {}
    if args.token_file:
        tok = Path(args.token_file).read_text().strip()      # never printed
        headers["Authorization"] = f"Bearer {tok}"
    c = _conn(args)
    c.request("HEAD", f"/audio/{sha}", headers=headers)
    have = c.getresponse()
    have.read()
    boundary = "b" + secrets.token_hex(12)
    parts = [(b'Content-Disposition: form-data; name="meta"\r\nContent-Type: application/json\r\n\r\n',
              json.dumps(meta).encode())]
    if have.status != 200:
        parts.append((b'Content-Disposition: form-data; name="audio"; filename="a.flac"\r\nContent-Type: audio/flac\r\n\r\n', flac))
    body = b"".join(b"--" + boundary.encode() + b"\r\n" + h + d + b"\r\n" for h, d in parts) + b"--" + boundary.encode() + b"--\r\n"
    c = _conn(args)
    t0 = time.monotonic()
    c.request("POST", "/align", body=body, headers={**headers, "Content-Type": f"multipart/form-data; boundary={boundary}",
                                                   "Content-Length": str(len(body))})
    r = c.getresponse()
    if r.status != 200:
        print(f"align_measure: worker answered {r.status}: {r.read()[:300]!r}", file=sys.stderr)
        return 1
    results, final = {}, None
    for line in r:
        if not line.strip():
            continue
        m = json.loads(line)
        if "i" in m:
            results[m["i"]] = {k: m.get(k) for k in ("status", "spoken_start", "spoken_end", "confidence", "reason")}
        elif "done" in m:
            final = m
    wall = time.monotonic() - t0
    out = {"wall_s": round(wall, 1), "final": final, "jump_ms": args.jump_ms, "method": args.method,
           "refine": not args.no_refine if args.method == "global" else None,
           # a short hash of every cue's text, so runs can be paired by what the cue says (align_compare.py)
           "keys": [text_key(c["text"]) for c in cues],
           "cues": [{"i": n, "start": cues[n]["start"], **results.get(n, {"status": "missing", "spoken_start": None})}
                    for n in range(len(cues))]}
    Path(args.out).write_text(json.dumps(out))
    ok = sum(1 for x in out["cues"] if x["status"] == "ok")
    print(f"align_measure: {ok}/{len(cues)} ok, {wall:.1f} s, final {final}", file=sys.stderr)
    return 0 if final and final.get("done") else 2


def compare(args) -> int:
    base = json.loads(Path(args.baseline).read_text())["cues"]
    runj = json.loads(Path(args.run).read_text())
    run_cues = runj["cues"]
    # truth: [[run index, original start ms, new start ms]]; maps a run cue to the baseline cue with that start
    by_start = {c["start"]: c for c in base}
    if args.truth:
        pairs = [(run_cues[n], by_start.get(orig)) for n, orig, _ in json.loads(Path(args.truth).read_text())]
    else:
        pairs = list(zip(run_cues, base))
    ref_ok = [(r, b) for r, b in pairs if b and b["status"] == "ok"]
    good = [(r, b) for r, b in ref_ok if r["status"] == "ok"]
    diffs = [abs(r["spoken_start"] - b["spoken_start"]) / 1000 for r, b in good]
    right = [d for d in diffs if d <= args.tol]
    f = runj.get("final") or {}
    res = {"run_ok": sum(1 for r, _ in pairs if r["status"] == "ok"), "run_cues": len(pairs),
           "baseline_ok_cues": len(ref_ok), "ok_among_baseline_ok": len(good),
           "pct_ok_vs_baseline": round(100 * len(good) / len(ref_ok), 1) if ref_ok else None,
           "pct_within_tol": round(100 * len(right) / len(ref_ok), 1) if ref_ok else None,
           "median_diff_s": round(statistics.median(diffs), 3) if diffs else None,
           "max_diff_s": round(max(diffs), 2) if diffs else None,
           "searches": f.get("jump_searches"), "jumps_found": f.get("jumps_found"),
           "model_calls": f.get("model_calls"), "wall_s": runj.get("wall_s"), "run_s": f.get("run_s")}
    print(json.dumps(res))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--flac", required=True)
    r.add_argument("--srt", required=True)
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("--url")
    g.add_argument("--uds")
    r.add_argument("--token-file")
    r.add_argument("--jump-ms", type=int)
    r.add_argument("--from-ms", type=int, default=0)
    r.add_argument("--method", choices=("window", "global"), default="window")
    r.add_argument("--no-refine", action="store_true", help="global route without the MMS_FA refinement (G0)")
    r.add_argument("--window-ms", type=int, default=25000)
    r.add_argument("--timeout", type=float, default=1800)
    r.add_argument("--out", required=True)
    c = sub.add_parser("compare")
    c.add_argument("--baseline", required=True)
    c.add_argument("--run", required=True)
    c.add_argument("--truth")
    c.add_argument("--tol", type=float, default=0.3)
    args = ap.parse_args(argv)
    return run(args) if args.cmd == "run" else compare(args)


if __name__ == "__main__":
    sys.exit(main())
