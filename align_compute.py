#!/usr/bin/env python3
"""align_compute - the compute child of the alignment worker (route B).

Started by align_worker.py for one job, never by hand in production:

    align_compute.py --meta job.json --audio audio.flac --models DIR --device cpu|cuda

It loads Cohere Transcribe 2 Nano, aligns the cues of the job, writes one JSON
line per cue on stdout and then exits. The worker waits for this process to be
completely gone before it gives the GPU back: a CUDA context keeps memory on the
card for as long as its process lives, and ga-gate treats a process that is still
on the card 30 s after the release as a foreign program.

This is the only module that imports torch.
"""

import argparse
import ctypes
import json
import os
import re
import resource
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional

from align_core import CPU_MAX_JUMP_SEARCHES, CPU_MAX_SEARCH_CALLS, MAX_JUMP_SEARCHES, SR, Result, make_cue, run_alignment, slice_f32


class CohereEngine:
    """Cohere Transcribe 2 Nano as forced aligner (native transformers >= 5.27)."""

    def __init__(self, models: Path, threads: int, device: str = "cpu", dtype: str = "float32"):
        import torch
        from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor
        torch.set_num_threads(threads)
        # The weight-loading bar redraws on one line; in a journal that is one
        # unreadable line per update.
        from transformers.utils import logging as hf_logging
        hf_logging.disable_progress_bar()
        path = str(models / "cohere-transcribe-2.0-nano")
        # Native architecture in transformers: no trust_remote_code, no auto_map in the config.
        self.torch = torch
        self.proc = AutoProcessor.from_pretrained(path, local_files_only=True)
        # float32 on cpu on purpose: the checkpoint is bfloat16, but the CPU worker's
        # processor (an older Xeon, no AVX2/bf16 units) emulates bf16 very slowly. On cuda the
        # caller passes bfloat16, which is how the checkpoint was saved.
        self.model = AutoModelForSpeechSeq2Seq.from_pretrained(path, dtype=getattr(torch, dtype),
                                                               local_files_only=True).to(device).eval()

    def bind(self, pcm) -> "CohereEngine":
        self.pcm = pcm
        return self

    def align(self, context, target, ws: float, we: float) -> Result:
        torch = self.torch
        words, owner = [], []
        for c in context:
            for w in c.text.split():
                if re.search(r"[A-Za-z0-9]", w):     # punctuation-only "words" get no CTC label
                    words.append(w)
                    owner.append(c.i)
        if not words:
            return Result("niet_gevonden", reason="no_words")
        text = " ".join(words)
        audio = slice_f32(self.pcm, ws, we)
        inputs = self.proc.apply_transcription_request(audio, language="en").to(
            self.model.device, dtype=self.model.dtype)
        with torch.inference_mode():
            enc = self.model.model.encoder(inputs["input_features"],
                                           attention_mask=inputs["attention_mask"],
                                           output_hidden_states=True)
            logits = self.model.get_alignment_logits(enc, inputs["input_features"],
                                                     inputs["attention_mask"])
        out = self.proc.align_word_timestamps(text, logits, inputs["attention_mask"], language="en",
                                              audio_chunk_index=inputs["audio_chunk_index"])
        slots: List[Optional[tuple]] = [None] * len(words)
        missing = {u["index"] for u in out["unaligned_words"]}
        chunks = iter(out["chunks"])
        for n in range(len(words)):
            if n not in missing:
                try:
                    slots[n] = next(chunks)["timestamp"]
                except StopIteration:
                    return Result("fout", reason="fewer chunks than words", source="cohere")
        idx = [n for n, o in enumerate(owner) if o == target.i]
        got = [slots[n] for n in idx if slots[n] is not None]
        if len(got) < max(1, round(0.6 * len(idx))):
            return Result("niet_gevonden", reason=f"aligned {len(got)}/{len(idx)} {out['alignment_error'] or ''}"[:120],
                          source="cohere")
        conf = self._confidence(text, logits, inputs, idx[0], idx[-1])
        return Result("ok", ws + got[0][0], ws + got[-1][1], conf, source="cohere")

    def _confidence(self, text, logits, inputs, first_word, last_word) -> Optional[float]:
        """Mean log-probability of the word-timestamp head over the cue's frames.

        The processor does not return a score, so this repeats its forced
        alignment and reads the frame scores. It leans on two private methods of
        the processor (_alignment_targets and word_start_token); a failure only
        costs the confidence value, not the timing, so it is reported once and
        the cue goes on without it.
        """
        torch = self.torch
        try:
            from torchaudio.functional import forced_align, merge_tokens
            p = self.proc
            blank = p.alignment_tokenizer.convert_tokens_to_ids(p.word_start_token)
            wl, labels, repeats = p._alignment_targets(text, "en")
            frames = -(-int(inputs["attention_mask"][0].sum()) // p.subsampling_factor)
            lp = logits.word_timestamp_logits[0, :frames].detach().float().log_softmax(-1).cpu()
            if frames < len(labels) + repeats:
                lp = lp.repeat_interleave(2, dim=0)
            path, scores = forced_align(lp[None], torch.tensor([labels]), blank=blank)
            spans = merge_tokens(path[0], scores[0], blank=blank)
            lens = [len(l) for _, l in wl]
            a = sum(lens[:first_word])
            b = sum(lens[:last_word + 1])
            return float(scores[0][spans[a].start:spans[b - 1].end].mean())
        except Exception as e:  # noqa: BLE001 - see docstring
            if not getattr(self, "_conf_warned", False):
                self._conf_warned = True
                print(f"align_compute: confidence unavailable ({type(e).__name__}: {e}); "
                      f"further occurrences not repeated", file=sys.stderr)
            return None


# ------------------------------------------------------------------ child plumbing

PR_SET_PDEATHSIG = 1


def die_with_parent(parent_pid: int) -> None:
    """Make the kernel kill this process when the worker dies, so a crashed
    worker cannot leave an orphan holding the GPU. PDEATHSIG follows the *thread*
    that started us; the worker starts us from the thread that serves the job
    and waits for us there, so the two live equally long. The getppid check
    covers a parent that died before this call."""
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
        print(f"align_compute: prctl(PDEATHSIG) failed, errno {ctypes.get_errno()}", file=sys.stderr)
    if os.getppid() != parent_pid:
        print("align_compute: parent already gone, exiting", file=sys.stderr)
        sys.exit(4)


def decode_flac(path: Path):
    """The 16 kHz mono FLAC as int16. Through ffmpeg (an argument list) so no
    torchcodec/soundfile is needed; a wrong rate or channel count is made
    impossible by the flags and then checked by the length."""
    import numpy as np
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-f", "s16le",
                        "-ac", "1", "-ar", str(SR), "-"], capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg could not decode the audio: {r.stderr.decode(errors='replace')[-300:]}")
    return np.frombuffer(r.stdout, dtype="<i2")


def out(obj: dict) -> None:
    print(json.dumps(obj, separators=(",", ":")), flush=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta", required=True)
    ap.add_argument("--audio", required=True)
    ap.add_argument("--models", required=True)
    ap.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--parent-pid", type=int, default=0)
    args = ap.parse_args(argv)
    if args.parent_pid:
        die_with_parent(args.parent_pid)

    # The worker also sets these in our environment; repeated here so a hand
    # run cannot fetch anything from the network either.
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

    meta = json.loads(Path(args.meta).read_text())
    pcm = decode_flac(Path(args.audio))
    duration = len(pcm) / SR

    if args.device == "cuda":
        import torch
        if not torch.cuda.is_available():
            out({"done": False, "error": "cuda requested but not available", "retryable": True})
            return 3
    t0 = time.monotonic()
    engine = CohereEngine(Path(args.models), args.threads, args.device,
                          "bfloat16" if args.device == "cuda" else "float32").bind(pcm)
    load_s = time.monotonic() - t0
    out({"event": "loaded", "load_s": round(load_s, 1), "device": args.device,
         "rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)})

    cues = [make_cue(c["i"], c["start"], c["end"], c["text"]) for c in meta["cues"]]
    t1 = time.monotonic()
    # A cue can be emitted twice (the second try after a jump); count it once.
    seen = set()

    def emit(i, r: Result):
        seen.add(i)
        out({"i": i, "status": r.status,
             "spoken_start": None if r.start_s is None else int(round(r.start_s * 1000)),
             "spoken_end": None if r.end_s is None else int(round(r.end_s * 1000)),
             "confidence": r.conf, "reason": r.reason})

    stats: dict = {}
    run_alignment(cues, meta["from_ms"], meta["window_ms"] / 1000, duration, engine, emit,
                  todo=meta.get("todo"), initial_shift_ms=meta.get("shift_ms", 0),
                  jump_search_s=meta.get("jump_search_ms", 0) / 1000,
                  anchors=[tuple(a) for a in meta.get("anchors", [])], stats=stats,
                  max_jump_searches=MAX_JUMP_SEARCHES if args.device == "cuda" else CPU_MAX_JUMP_SEARCHES,
                  max_search_calls=None if args.device == "cuda" else CPU_MAX_SEARCH_CALLS)
    run_s = time.monotonic() - t1
    covered = (max(c.end for c in cues) - min(c.start for c in cues)) / 1000 if cues else 0
    vram = None
    if args.device == "cuda":
        import torch
        vram = round(torch.cuda.max_memory_reserved() / 2**20)
    out({"done": True, "processed": len(seen), "device": args.device, "run_s": round(run_s, 1),
         "rtf": round(run_s / covered, 4) if covered else None, "load_s": round(load_s, 1),
         "peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024),
         "torch_reserved_mib": vram,
         "jump_searches": stats.get("jump_searches", 0), "jumps_found": stats.get("jumps_found", 0),
         "model_calls": stats.get("model_calls", 0)})
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001 - the worker needs a last line it can pass on
        print(f"align_compute: failed: {type(e).__name__}: {e}", file=sys.stderr)
        out({"done": False, "error": f"{type(e).__name__}: {e}"[:300], "retryable": False})
        sys.exit(1)
