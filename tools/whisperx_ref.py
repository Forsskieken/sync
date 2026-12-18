#!/usr/bin/env python3
"""Measurement only: the same subtitle laid against the transcript of the real `whisperx` package
(faster-whisper + VAD + wav2vec2 alignment), so that variant X can be compared with our own G1
(align_transcribe.py). Runs in a separate venv that exists only for the measurement; whisperx is
not a dependency of the project. The matching itself is align_global's, so the only difference
between X and G1 is who made the word times.

  whisperx_ref.py --flac A.flac --srt S.srt --model DIR --device cpu|cuda --out run.json

The output has the format of align_measure.py (run.json), so align_compare.py reads it."""

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import align_global  # noqa: E402
import subs  # noqa: E402
from align_compare import text_key  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--flac", required=True)
    ap.add_argument("--srt", required=True)
    ap.add_argument("--model", required=True, help="directory of a faster-whisper model (as downloaded for the worker)")
    ap.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    ap.add_argument("--compute-type", default=None)
    ap.add_argument("--threads", type=int, default=6)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    import whisperx   # only present in the measurement venv

    cues = subs.parse_srt(subs.read_text(Path(args.srt)), args.srt)
    t0 = time.monotonic()
    ctype = args.compute_type or ("float16" if args.device == "cuda" else "int8")
    model = whisperx.load_model(args.model, args.device, compute_type=ctype, language="en", threads=args.threads)
    audio = whisperx.load_audio(args.flac)
    result = model.transcribe(audio, batch_size=8 if args.device == "cuda" else 1, language="en")
    align_model, meta = whisperx.load_align_model(language_code="en", device=args.device)
    result = whisperx.align(result["segments"], align_model, meta, audio, args.device, return_char_alignments=False)
    words = []
    for seg in result["segments"]:
        for w in seg.get("words", []):
            if "start" in w and "end" in w:       # whisperx leaves out words it cannot place (digits, symbols)
                words.append((w["word"], float(w["start"]), float(w["end"]), float(w.get("score", 0.5))))
    results, stats = align_global.align([{"i": n, "start": c["start"], "end": c["end"], "text": c["text"]}
                                         for n, c in enumerate(cues)], words)
    wall = time.monotonic() - t0
    byi = {r["i"]: {k: r.get(k) for k in ("status", "spoken_start", "spoken_end", "confidence", "reason")} for r in results}
    out = {"wall_s": round(wall, 1), "final": {"done": True, "method": "whisperx", "words": len(words), **stats},
           "jump_ms": None, "method": "whisperx", "refine": True,
           "keys": [text_key(c["text"]) for c in cues],
           "cues": [{"i": n, "start": cues[n]["start"], **byi.get(n, {"status": "missing", "spoken_start": None})}
                    for n in range(len(cues))]}
    Path(args.out).write_text(json.dumps(out))
    print(f"whisperx_ref: {sum(1 for c in out['cues'] if c['status'] == 'ok')}/{len(cues)} ok, {wall:.1f} s", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
