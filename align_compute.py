#!/usr/bin/env python3
"""align_compute - the compute child of the alignment worker (route B).

Started by align_worker.py for one job, never by hand in production:

    align_compute.py --meta job.json --audio audio.flac --models DIR --device cpu|cuda

It loads Cohere Transcribe 2 Nano, aligns the cues of the job, writes one JSON
line per cue on stdout and then exits. With `method: global` in the job it does
something else (run_global): it writes the whole episode out with faster-whisper and
lays the subtitle against that transcript; see align_transcribe.py. With `method:
transcribe` it only writes it out and hands the words back (run_transcribe). The worker waits for this process to be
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

import align_global
import align_transcribe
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


def exit_on_sigterm() -> None:
    """Turn SIGTERM into an exception in the main thread. The worker stops us with SIGTERM
    (cancel, timeout); with the default action we died on the spot and the whisper
    grandchild was only killed afterwards by the kernel (PDEATHSIG), so the worker could
    release the GPU claim while that process still held the memory. As an exception it
    runs `run_transcription`'s `except BaseException: kill(); wait()`, so the grandchild is
    dead and waited for before we exit."""
    def handler(signum, frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, handler)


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


def cuda12_dir() -> Path:
    """Where install-align.sh --gpu put the CUDA 12 libraries for CTranslate2 (next to the code
    directory, or ALIGN_CUDA12_DIR). Only looked at on the GPU."""
    return Path(os.environ.get("ALIGN_CUDA12_DIR") or Path(__file__).resolve().parent.parent / "cuda12")


# Words per line of a transcribe answer: a line stays small enough to parse and forward as
# one piece (about 40 kB), and an episode (3000 to 8000 words) takes only a few of them.
TRANSCRIPT_CHUNK = 1000


def episode_words(args, meta: dict, pcm, duration: float) -> Optional[dict]:
    """The words of the whole episode, from the cache or transcribed (and refined) now and
    cached. Both routes that need them use this, so they share the cache: after a sync of the
    whole episode, a subtitle from the audio needs no second transcription.

    Returns {words, model, refine, cached, load_s, run_s, refined_runs, kept_runs}, or None
    after having written the error line."""
    import time as _time
    device = args.device
    model = align_transcribe.model_name(device)
    refine = bool(meta.get("refine", True))
    models = Path(args.models)
    audio = Path(args.audio)
    # "eng" without the field: the old protocol. "auto": what was kept under any language counts.
    language, hint = meta.get("language", "eng"), meta.get("hint")
    # the worker names the audio file after its sha256, so the cache key needs no second hash
    key = align_transcribe.cache_file(audio.parent, audio.stem, model, refine, language)
    if not re.fullmatch(r"[0-9a-f]{64}", audio.stem):
        raise RuntimeError("audio file name is not a sha256; refusing to build a cache name from it")
    t0 = _time.monotonic()
    words = None
    if language == "auto":
        for code in ([hint] if hint else []) + [c for c in align_transcribe.translate_text.SOURCES if c != hint]:
            kept_file = align_transcribe.cache_file(audio.parent, audio.stem, model, refine, code)
            words = align_transcribe.load_words(kept_file)
            if words is not None:
                language, key = code, kept_file
                break
    else:
        words = align_transcribe.load_words(key)
    cached = words is not None
    load_s = 0.0
    refined = kept = 0
    if not cached:
        if device == "cuda":
            import torch
            if not torch.cuda.is_available():
                out({"done": False, "error": "cuda requested but not available", "retryable": True})
                return None
        t1 = _time.monotonic()
        # Transcribing is nine tenths of the work when refining; the last tenth is the refinement.
        share = 0.9 if refine else 1.0
        # In a process of its own (see align_transcribe.run_transcription for why); its words land in a
        # part file in the worker's cache, which is removed again whatever happens.
        part = key.with_name(f".{key.name}.{os.getpid()}.whisper")
        heard: dict = {}
        more = {} if language == "eng" else {"language": language, "hint": hint, "found": heard}
        try:
            words, load_s = align_transcribe.run_transcription(
                audio, models, model, device, args.threads, part, cuda12_dir(),
                lambda s: out({"progress": round(s * share, 1), "total": round(duration, 1)}), **more)
        except align_transcribe.LanguageNotSupported as e:
            out({"done": False, "error": "language not supported", "language": e.code, "retryable": False})
            return None
        finally:
            part.unlink(missing_ok=True)
        if language == "auto":
            language = heard["language"]
            key = align_transcribe.cache_file(audio.parent, audio.stem, model, refine, language)
        out({"event": "loaded", "load_s": round(load_s, 1), "device": device,
             "rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)})
        if refine:
            t2 = _time.monotonic()
            refiner = align_transcribe.Refiner(models, device, args.threads)
            load_s += _time.monotonic() - t2

            def step(done_runs, total_runs):
                if done_runs % 20 == 0:
                    out({"progress": round(duration * (share + (1 - share) * done_runs / total_runs), 1),
                         "total": round(duration, 1)})
            words, refined, kept = align_transcribe.refine_words(refiner, pcm, words, step, language)
        align_transcribe.save_words(key, words, model, refine)
        run_s = _time.monotonic() - t1
    else:
        out({"event": "cached", "words": len(words)})
        run_s = 0.0
    out({"progress": round(duration, 1), "total": round(duration, 1)})
    return {"words": words, "language": language, "model": model, "refine": refine, "cached": cached, "load_s": load_s,
            "run_s": run_s, "refined_runs": refined, "kept_runs": kept}


def vram_mib(args, got: dict) -> Optional[int]:
    if args.device != "cuda" or got["cached"]:
        return None
    import torch
    return round(torch.cuda.max_memory_reserved() / 2**20)


def closing(args, got: dict, duration: float) -> dict:
    """What the final line of both whole-episode routes says about the run."""
    return {"done": True, "device": args.device, "model": got["model"], "refine": got["refine"],
            "cached": got["cached"], "run_s": round(got["run_s"], 1),
            "rtf": round(got["run_s"] / duration, 4) if duration else None, "load_s": round(got["load_s"], 1),
            "refined_runs": got["refined_runs"], "kept_runs": got["kept_runs"],
            "peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024),
            "torch_reserved_mib": vram_mib(args, got)}


def run_transcribe(args, meta: dict, pcm, duration: float) -> int:
    """method == "transcribe": the words of the episode, for a subtitle made from the audio.
    Output lines: progress as in run_global, then {"transcript": [[word, start s, end s,
    probability]]} in pieces and a final line with the total number of words."""
    got = episode_words(args, meta, pcm, duration)
    if got is None:
        return 3
    words = got["words"]
    for a in range(0, len(words), TRANSCRIPT_CHUNK):
        out({"transcript": [[w, round(s, 3), round(e, 3), round(p, 3)] for w, s, e, p in words[a:a + TRANSCRIPT_CHUNK]]})
    # only when asked for: a job without "language" answers byte for byte as it always did
    spoken = {"language": got["language"]} if "language" in meta else {}
    out({**closing(args, got, duration), "method": "transcribe", "words": len(words), **spoken})
    return 0


def run_global(args, meta: dict, pcm, duration: float) -> int:
    """method == "global": write the whole episode out once and lay the subtitle against it.
    Output lines: {"progress": s, "total": s} while transcribing, then one line per cue and a
    final line. The transcript itself stays in the worker's cache (mode 600) and never leaves
    this machine; only the answers per cue do."""
    got = episode_words(args, meta, pcm, duration)
    if got is None:
        return 3
    results, st = align_global.align(meta["cues"], got["words"])
    todo = set(meta["todo"]) if "todo" in meta else None
    sent = 0
    for r in results:
        if todo is None or r["i"] in todo:
            out(r)
            sent += 1
    out({**closing(args, got, duration), "processed": sent, "method": "global", "words": st["words"], "ok": st["ok"],
         "unsure": st["unsure"], "not_found": st["not_found"], "not_spoken": st["not_spoken"],
         "matched_share": round(st["matched_share"], 4), "loops": [round(t, 1) for t in st["loops"]],
         "jump_searches": 0, "jumps_found": 0, "model_calls": 0})
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta", required=True)
    ap.add_argument("--audio")                 # not for method "translate": there is none
    ap.add_argument("--models", required=True)
    ap.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--parent-pid", type=int, default=0)
    args = ap.parse_args(argv)
    if args.parent_pid:
        die_with_parent(args.parent_pid)
    exit_on_sigterm()

    # The worker also sets these in our environment; repeated here so a hand
    # run cannot fetch anything from the network either.
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

    meta = json.loads(Path(args.meta).read_text())
    if meta.get("method") == "translate":
        import translate_engine      # no torch, no audio: text in, text out
        os.nice(5)                   # on top of the unit's own: Jellyfin goes first
        return translate_engine.main(meta, Path(args.models), args.threads)
    if not args.audio:
        ap.error("--audio is required")
    pcm = decode_flac(Path(args.audio))
    duration = len(pcm) / SR

    if meta.get("method") == "global":
        return run_global(args, meta, pcm, duration)
    if meta.get("method") == "transcribe":
        return run_transcribe(args, meta, pcm, duration)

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
