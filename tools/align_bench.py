#!/usr/bin/env python3
"""align_bench.py - measure ways to snap subtitle cues onto the spoken words.

Four routes, all given the same audio (16 kHz mono wav) and the same srt:

  A0   CTC forced alignment, torchaudio MMS_FA (multilingual)
  A0e  CTC forced alignment, torchaudio WAV2VEC2_ASR_LARGE_LV60K_960H (English only)
  A1   A0, plus faster-whisper small.en as a fallback for cues A0 is unsure of
  B    Cohere Transcribe 2 Nano in "align an existing text" mode (transformers)

Every route yields one CSV row per cue, with the same columns, so a later
scoring step can compare routes cue by cue. The CSV holds times and numbers
only, never subtitle text.

  align_bench.py run       --route A0 --wav W --srt S --models M --out OUT.csv
  align_bench.py fragments --srt S --out fragments.json
  align_bench.py compare   --a A.csv --b B.csv
  align_bench.py labels    --srt S --csv A0.csv --fragments fragments.json --out-dir D

`labels` writes an Audacity label track per fragment (File > Import > Labels).
The heavy libraries (torch, transformers, faster-whisper) are imported inside
the engines, so everything else - and the unit tests - runs without them.
"""

import argparse
import csv
import json
import os
import re
import resource
import statistics
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import List, Optional

# subs.py in the repo root already parses srt (encodings, broken blocks); reuse it.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import subs  # noqa: E402
from align_compute import CohereEngine  # noqa: E402  (the product's route B; the bench measures the same code)
from align_core import (SR, Cue, Result, clean_text, ctc_words, make_cue, plausible,  # noqa: E402,F401
                        slice_f32, URL_RE as _URL, TAGS_RE as _TAGS, DESCR_RE as _DESCR)

CSV_COLUMNS = ["route", "i", "nom_start_ms", "nom_end_ms", "status", "spoken_start_ms",
               "spoken_end_ms", "confidence", "reason", "source", "shift_ms", "elapsed_ms"]

# ------------------------------------------------------------------ device and precision

def pick_precision(device: str, whisper_compute: Optional[str] = None) -> dict:
    """Numeric precision per engine for a device. Pure, so it is testable without a GPU.

    CPU keeps float32 / int8 exactly as measured on the CPU worker (this CPU has no bf16
    units). On cuda:
      ctc      float16: wav2vec2 timing depends on fine emission detail, and fp16 has
               3 more mantissa bits than bf16. The log-softmax is done in float32.
      cohere   bfloat16: that is how the checkpoint was saved, so no conversion at all.
      whisper  float16 (CTranslate2 has no bf16 on Ampere for this path).
    """
    if device == "cpu":
        if whisper_compute not in (None, "int8"):
            raise SystemExit(f"--whisper-compute {whisper_compute}: only int8 is used on cpu")
        return dict(ctc="float32", cohere="float32", whisper="int8")
    if device == "cuda":
        wc = whisper_compute or "float16"
        if wc not in ("float16", "int8_float16"):
            raise SystemExit(f"--whisper-compute {wc}: on cuda use float16 or int8_float16")
        return dict(ctc="float16", cohere="bfloat16", whisper=wc)
    raise SystemExit(f"--device {device}: use cpu or cuda")


class VramSampler:
    """Peak GPU memory of this process, as nvidia-smi sees it.

    torch.cuda.max_memory_allocated only covers PyTorch's allocator; CTranslate2
    (faster-whisper) and the CUDA context itself live outside it. nvidia-smi
    counts everything the process holds, which is what has to fit next to other
    users of the card. Also tracks the card's total, to show the headroom left
    for the others (ga-llm shares this GPU). A failed sample is counted, not hidden.
    """

    def __init__(self, interval_s: float = 0.5):
        self.interval, self.own_peak, self.total_peak = interval_s, 0, 0
        self.failures = 0
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)

    @staticmethod
    def _smi(*query):
        out = subprocess.run(["nvidia-smi", *query, "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10, check=True).stdout
        return [ln.split(",") for ln in out.strip().splitlines() if ln.strip()]

    def sample(self):
        try:
            me = os.getpid()
            self.own_peak = max([self.own_peak] + [int(r[1]) for r in
                                self._smi("--query-compute-apps=pid,used_memory") if int(r[0]) == me])
            self.total_peak = max(self.total_peak, int(self._smi("--query-gpu=memory.used")[0][0]))
        except (subprocess.SubprocessError, OSError, ValueError, IndexError) as e:
            self.failures += 1
            if self.failures == 1:
                print(f"align_bench: nvidia-smi sample failed ({type(e).__name__}: {e})", file=sys.stderr)

    def _loop(self):
        while not self._stop.wait(self.interval):
            self.sample()

    def start(self):
        self._t.start()
        return self

    def stop(self):
        self._stop.set()
        self._t.join()
        self.sample()


# ------------------------------------------------------------------ cue text
# (the rules live in align_core; the product uses the same ones)

def load_cues(srt: Path) -> List[Cue]:
    parsed = subs.parse_srt(subs.read_text(srt), str(srt))
    return [make_cue(n, c["start"], c["end"], c["text"]) for n, c in enumerate(parsed, 1)]


# ------------------------------------------------------------------ audio

def read_wav(path: Path):
    """16 kHz mono 16-bit wav as an int16 array; anything else is refused loudly,
    because a wrong sample rate would silently shift every time."""
    import wave
    import numpy as np
    with wave.open(str(path), "rb") as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (SR, 1, 2):
            raise SystemExit(f"{path}: expected 16 kHz mono 16-bit, got "
                             f"{w.getframerate()} Hz, {w.getnchannels()} ch, {8 * w.getsampwidth()} bit")
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")


# ------------------------------------------------------------------ engines

class CtcEngine:
    """Forced alignment on wav2vec2 emissions.

    Emissions are computed per 20 s block (plus 2 s of context on both sides)
    and cached: the per-cue windows overlap heavily, and running the 300M-1B
    network over every window again would cost ~7x the audio length. The block
    edges are multiples of the 320-sample frame, so frame numbers are global.
    """
    BLOCK_S, CTX_S = 20, 2
    FRAME_S = 0.02

    def __init__(self, models: Path, pcm, which: str, threads: int, device: str = "cpu",
                 dtype: str = "float32"):
        import torch
        import torchaudio
        torch.set_num_threads(threads)
        # Weights are read from the model directory; nothing may be fetched.
        os.environ["TORCH_HOME"] = str(models / "torch")
        pipelines = torchaudio.pipelines
        self.torch, self.F = torch, torchaudio.functional
        self.pcm = pcm
        self.cache = {}
        if which == "MMS_FA":
            bundle = pipelines.MMS_FA
            self.model = bundle.get_model(with_star=False, dl_kwargs={"weights_only": True})
            labels = bundle.get_labels(star=None)
            self.upper, self.sep = False, None      # MMS_FA has no word-separator label
        else:
            bundle = pipelines.WAV2VEC2_ASR_LARGE_LV60K_960H
            self.model = bundle.get_model(dl_kwargs={"weights_only": True})
            labels = bundle.get_labels()
            self.upper, self.sep = True, "|"
        self.device, self.dtype = torch.device(device), getattr(torch, dtype)
        self.model = self.model.to(self.device, self.dtype).eval()
        self.ids = {l: n for n, l in enumerate(labels)}
        self.blank = 0       # both bundles put the blank first ("-")

    def _block(self, k: int):
        if k in self.cache:
            return self.cache[k]
        torch = self.torch
        bs, cs = self.BLOCK_S * SR, self.CTX_S * SR
        a = max(0, k * bs - cs)
        b = min(len(self.pcm), (k + 1) * bs + cs)
        wav = slice_f32(self.pcm, a / SR, b / SR)
        # Normalise per block: levels differ a lot between scenes (centre channel
        # is quiet, mean about -39 dB), and wav2vec2 was trained on normalised input.
        wav = (wav - wav.mean()) / (wav.std() + 1e-7)
        with torch.inference_mode():
            em, _ = self.model(torch.from_numpy(wav)[None].to(self.device, self.dtype))
            # log_softmax in float32 even when the network ran in fp16
            em = torch.log_softmax(em[0].float(), dim=-1)
        first = a // 320                       # global frame number of em[0]
        lo, hi = k * 1000, (k + 1) * 1000      # frames this block owns
        em = em[max(lo - first, 0):max(hi - first, 0)]
        self.cache[k] = (max(lo, first), em)
        return self.cache[k]

    def emission(self, ws: float, we: float):
        """(first_frame, tensor[T, C]) covering [ws, we]."""
        torch = self.torch
        f0, f1 = int(ws / self.FRAME_S), int(we / self.FRAME_S) + 1
        k0, k1 = f0 // 1000, min(f1 // 1000, (len(self.pcm) // SR) // self.BLOCK_S)
        parts = [self._block(k) for k in range(k0, k1 + 1)]
        parts = [p for p in parts if len(p[1])]
        if not parts:
            return f0, torch.zeros(0, len(self.ids), device=self.device)
        base = parts[0][0]
        em = torch.cat([p[1] for p in parts])
        start = max(f0 - base, 0)
        return base + start, em[start:max(f1 - base, 0)]

    def token_ids(self, words: List[str]):
        ids, word_of = [], []
        for n, w in enumerate(words):
            w = w.upper() if self.upper else w
            if self.sep and n:
                ids.append(self.ids[self.sep])
                word_of.append(-1)
            for ch in w:
                if ch in self.ids:
                    ids.append(self.ids[ch])
                    word_of.append(n)
        return ids, word_of

    def align(self, context: List[Cue], target: Cue, ws: float, we: float) -> Result:
        torch = self.torch
        words, owner = [], []
        for c in context:
            for w in c.words:
                words.append(w)
                owner.append(c.i)
        ids, word_of = self.token_ids(words)
        if not ids:
            return Result("niet_gevonden", reason="no_tokens")
        base, em = self.emission(ws, we)
        repeats = sum(1 for a, b in zip(ids, ids[1:]) if a == b)
        if em.shape[0] < len(ids) + repeats:
            return Result("niet_gevonden", reason="window_too_short")
        tgt = torch.tensor([ids], dtype=torch.int32, device=self.device)
        try:
            path, scores = self.F.forced_align(em[None], tgt, blank=self.blank)
        except RuntimeError as e:
            return Result("fout", reason=f"forced_align: {e}"[:120])
        # merge_tokens and the scoring below work on cpu tensors
        path, scores = path.cpu(), scores.cpu()
        spans = self.F.merge_tokens(path[0], scores[0], blank=self.blank)
        if len(spans) != len(ids):
            return Result("fout", reason=f"spans {len(spans)} != tokens {len(ids)}")
        mine = [s for s, w in zip(spans, word_of) if w >= 0 and owner[w] == target.i]
        if not mine:
            return Result("niet_gevonden", reason="no_target_tokens")
        a, b = mine[0].start, mine[-1].end
        conf = float(scores[0][a:b].mean())
        return Result("ok", (base + a) * self.FRAME_S, (base + b) * self.FRAME_S, conf, source="ctc")


class WhisperEngine:
    def __init__(self, models: Path, threads: int, device: str = "cpu", compute_type: str = "int8"):
        from faster_whisper import WhisperModel
        # int8 on CPU: the CTranslate2 default for small models, and what keeps
        # RSS low. local_files_only so the call cannot reach the network.
        self.model = WhisperModel(str(models / "faster-whisper-small.en"), device=device,
                                  compute_type=compute_type, cpu_threads=threads, local_files_only=True)

    @staticmethod
    def norm(w: str) -> str:
        return re.sub(r"[^a-z0-9]", "", w.lower())

    def align(self, pcm, context: List[Cue], target: Cue, ws: float, we: float) -> Result:
        audio = slice_f32(pcm, ws, we)
        segs, _ = self.model.transcribe(audio, language="en", word_timestamps=True, beam_size=1,
                                        condition_on_previous_text=False, vad_filter=False)
        heard = [(self.norm(w.word), w.start + ws, w.end + ws, w.probability)
                 for s in segs for w in (s.words or []) if self.norm(w.word)]
        want = [n for n in (self.norm(w) for w in target.text.split()) if n]
        if not want or not heard:
            return Result("niet_gevonden", reason="whisper_empty", source="whisper")
        sm = SequenceMatcher(None, want, [h[0] for h in heard], autojunk=False)
        pairs = [(a + k, b + k) for a, b, n in sm.get_matching_blocks() for k in range(n)]
        if len(pairs) < max(1, round(0.5 * len(want))):
            return Result("niet_gevonden", reason=f"matched {len(pairs)}/{len(want)}", source="whisper")
        # common words ("the", "I") also match inside neighbouring speech; a real
        # hit is compact, so refuse a match that spreads over far more words than the cue has.
        if pairs[-1][1] - pairs[0][1] + 1 > 2 * len(want) + 3:
            return Result("niet_gevonden", reason="match_spread", source="whisper")
        hit = [heard[b] for _, b in pairs]
        prob = sum(h[3] for h in hit) / len(hit)
        import math
        return Result("ok", hit[0][1], hit[-1][2], math.log(max(prob, 1e-6)), source="whisper")


# ------------------------------------------------------------------ driver

def run(args) -> int:
    cues = load_cues(Path(args.srt))
    pcm = read_wav(Path(args.wav))
    duration = len(pcm) / SR
    models = Path(args.models)
    route = args.route
    dev = args.device
    prec = pick_precision(dev, args.whisper_compute)
    vram = cuda_init_s = None
    if dev == "cuda":
        import torch
        if not torch.cuda.is_available():
            raise SystemExit("align_bench: --device cuda, but torch.cuda.is_available() is False")
        # Time the CUDA context separately: it is part of a cold start on the GPU
        # but not of the model load, and it takes seconds on its own.
        tc = time.monotonic()
        torch.cuda.init()
        torch.zeros(1, device="cuda")
        cuda_init_s = time.monotonic() - tc
        free0, total0 = torch.cuda.mem_get_info()
        print(f"align_bench: cuda {torch.cuda.get_device_name(0)}, {free0 // 2**20} of {total0 // 2**20} MiB free "
              f"before loading; precision {prec}", file=sys.stderr)
        if free0 < args.min_free_vram_mib * 2**20:
            raise SystemExit(f"align_bench: only {free0 // 2**20} MiB VRAM free, --min-free-vram-mib is "
                             f"{args.min_free_vram_mib}; not starting so the card's other users are left alone")
        vram = VramSampler().start()
    t0 = time.monotonic()
    ctc = whisper = cohere = None
    if route in ("A0", "A1"):
        ctc = CtcEngine(models, pcm, "MMS_FA", args.threads, dev, prec["ctc"])
    if route == "A0e":
        ctc = CtcEngine(models, pcm, "LV60K", args.threads, dev, prec["ctc"])
    if route == "A1":
        whisper = WhisperEngine(models, args.threads, dev, prec["whisper"])
    if route == "B":
        cohere = CohereEngine(models, args.threads, dev, prec["cohere"])
    load_s = time.monotonic() - t0
    rss_loaded = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(f"align_bench: {route} loaded in {load_s:.1f} s, RSS {rss_loaded:.0f} MiB, "
          f"{len(cues)} cues, {duration:.0f} s audio", file=sys.stderr)

    lo = int(args.from_s * 1000)
    hi = int(args.to_s * 1000) if args.to_s else 10 ** 12
    todo = [c for c in cues if lo <= c.start < hi]
    if args.limit:
        todo = todo[:args.limit]
    offsets = deque(maxlen=5)       # (spoken start - nominal start) of recent good cues
    rows = []
    t_run = time.monotonic()
    W = args.window
    for n, cue in enumerate(todo, 1):
        t1 = time.monotonic()
        shift = int(statistics.median(offsets)) if offsets else 0
        row = dict(route=route, i=cue.i, nom_start_ms=cue.start, nom_end_ms=cue.end, shift_ms=shift)
        if cue.kind:
            res = Result("niet_gesproken", reason=cue.kind, source="rule")
        else:
            try:
                res = align_one(route, cue, cues, shift, W, duration, pcm, ctc, whisper, cohere, args)
            except Exception as e:  # noqa: BLE001 - one bad cue must not lose the run
                res = Result("fout", reason=f"{type(e).__name__}: {e}"[:120])
                print(f"align_bench: cue {cue.i} failed: {res.reason}", file=sys.stderr)
        res = plausible(cue, res, shift, W)
        if res.status == "ok" and (res.conf is None or res.conf >= args.fallback_conf):
            offsets.append(int(res.start_s * 1000) - cue.start)
        row.update(status=res.status,
                   spoken_start_ms="" if res.start_s is None else int(round(res.start_s * 1000)),
                   spoken_end_ms="" if res.end_s is None else int(round(res.end_s * 1000)),
                   confidence="" if res.conf is None else f"{res.conf:.4f}",
                   reason=res.reason, source=res.source,
                   elapsed_ms=int((time.monotonic() - t1) * 1000))
        rows.append(row)
        if n % 25 == 0:
            print(f"align_bench: {route} {n}/{len(todo)} cues, {time.monotonic() - t_run:.0f} s", file=sys.stderr)
    run_s = time.monotonic() - t_run
    gpu = {}
    if vram:
        vram.stop()
        gpu = dict(device="cuda", precision=prec, cuda_init_s=round(cuda_init_s, 1),
                   first_cue_s=round(rows[0]["elapsed_ms"] / 1000, 1) if rows else None,
                   torch_peak_allocated_mib=round(torch.cuda.max_memory_allocated() / 2**20),
                   torch_peak_reserved_mib=round(torch.cuda.max_memory_reserved() / 2**20),
                   vram_free_before_mib=free0 // 2**20,
                   smi_peak_own_mib=vram.own_peak, smi_peak_card_total_mib=vram.total_peak,
                   smi_sample_failures=vram.failures)

    out = Path(args.out)
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    os.chmod(out, 0o644)
    covered = (todo[-1].end - todo[0].start) / 1000 if todo else 0
    summary = dict(route=route, cues=len(rows), audio_s=duration, covered_s=covered, load_s=round(load_s, 1),
                   run_s=round(run_s, 1), rtf=round(run_s / covered, 3) if covered else None,
                   rss_after_load_mib=round(rss_loaded), peak_rss_mib=round(
                       resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024),
                   threads=args.threads, window_s=W, **gpu,
                   statuses={s: sum(1 for r in rows if r["status"] == s) for s in sorted({r["status"] for r in rows})})
    out.with_suffix(".summary.json").write_text(json.dumps(summary, indent=1) + "\n")
    os.chmod(out.with_suffix(".summary.json"), 0o644)
    print(json.dumps(summary), file=sys.stderr)
    return 0


def align_one(route, cue, cues, shift, W, duration, pcm, ctc, whisper, cohere, args) -> Result:
    dur_s = (cue.end - cue.start) / 1000
    w = W if route != "B" else max(3.0, min(W, (CohereEngine.MAX_WINDOW_S - dur_s) / 2))
    ws = max(0.0, (cue.start + shift) / 1000 - w)
    we = min(duration, (cue.end + shift) / 1000 + w)
    # Neighbouring cues that fall in the window are aligned together with the
    # target: forced alignment must account for all speech in the audio, or the
    # target text is stretched over its neighbours' words.
    context = [c for c in cues if c.kind is None and c.words and
               c.end + shift > ws * 1000 and c.start + shift < we * 1000]
    if not any(c.i == cue.i for c in context):
        context.append(cue)
        context.sort(key=lambda c: c.i)
    if route in ("A0", "A0e"):
        if not cue.words:
            return Result("onzeker", reason="digits_only", source="ctc")
        res = ctc.align([c for c in context], cue, ws, we) if not cue.has_digits else \
            Result("onzeker", reason="digits", source="ctc")
        return res
    if route == "A1":
        res = Result("onzeker", reason="digits", source="ctc")
        if not cue.has_digits and cue.words:
            res = ctc.align(context, cue, ws, we)
        if res.status == "ok" and res.conf >= args.fallback_conf:
            return res
        fb = whisper.align(pcm, context, cue, ws, we)
        if fb.status == "ok":
            fb.reason = f"fallback({res.reason or 'low_conf'})"
        return fb
    return cohere.align(pcm, context, cue, ws, we)


# ------------------------------------------------------------------ fragments and labels

def read_rows(path: Path):
    with path.open(newline="") as f:
        return {int(r["i"]): r for r in csv.DictReader(f)}


def pick_fragments(cues: List[Cue], per: int = 28):
    """Three non-overlapping runs of `per` consecutive cues.

    a: fast exchange     the run with the shortest time span (most cues per second)
    b: calm dialogue     the run with the longest median cue duration, no gap over 8 s
    c: music/advert      the run that starts at the first cue and so contains the
                         advertisement cue; its largest gap is reported, since a
                         long gap in the subtitles is where music sits.
    """
    n = len(cues)
    runs = [(s, s + per) for s in range(0, n - per + 1)]

    def span(r):
        return cues[r[1] - 1].end - cues[r[0]].start

    def spoken(r):
        return sum(1 for c in cues[r[0]:r[1]] if c.kind is None)

    def gaps(r):
        return [cues[k + 1].start - cues[k].end for k in range(r[0], r[1] - 1)]

    adv = next((k for k, c in enumerate(cues) if c.kind in ("url", "music")), 0)
    c_run = (max(0, min(adv - 3, n - per)), max(0, min(adv - 3, n - per)) + per)
    taken = [c_run]

    def free(r):
        return all(r[1] <= t[0] or r[0] >= t[1] for t in taken)

    a_run = min((r for r in runs if free(r) and spoken(r) >= per - 2), key=span)
    taken.append(a_run)
    calm = [r for r in runs if free(r) and spoken(r) >= per - 2 and max(gaps(r), default=0) <= 8000]
    b_run = max(calm, key=lambda r: statistics.median(c.end - c.start for c in cues[r[0]:r[1]]))
    out = []
    for name, why, r in (("a", "fast exchange", a_run), ("b", "calm dialogue", b_run),
                         ("c", "advert cue and music/gaps", c_run)):
        cs = cues[r[0]:r[1]]
        g = gaps(r)
        out.append(dict(name=name, why=why, first_cue=cs[0].i, last_cue=cs[-1].i, cues=len(cs),
                        start_ms=cs[0].start, end_ms=cs[-1].end,
                        median_cue_ms=int(statistics.median(c.end - c.start for c in cs)),
                        largest_gap_ms=max(g) if g else 0,
                        not_spoken=sum(1 for c in cs if c.kind)))
    return out


def label_lines(cues: List[Cue], rows: dict, frag: dict, pad_ms: int = 0) -> List[str]:
    """Audacity label lines: start<TAB>end<TAB>text, seconds with 3 decimals.

    Text is the cue number, with " NIET" appended for cues that are not spoken.
    Spoken cues use the route's spoken times when it found any; otherwise the
    nominal cue times, so the user always has something to drag.
    """
    out = []
    for c in cues:
        if not frag["first_cue"] <= c.i <= frag["last_cue"]:
            continue
        r = rows.get(c.i)
        s, e = c.start, c.end
        if r and r["status"] in ("ok", "onzeker") and r["spoken_start_ms"] != "":
            s, e = int(r["spoken_start_ms"]), int(r["spoken_end_ms"])
        text = f"{c.i} NIET" if (c.kind or (r and r["status"] == "niet_gesproken")) else str(c.i)
        out.append(f"{s / 1000:.3f}\t{e / 1000:.3f}\t{text}")
    return out


def cmd_fragments(args) -> int:
    cues = load_cues(Path(args.srt))
    frags = pick_fragments(cues, args.cues)
    Path(args.out).write_text(json.dumps(frags, indent=1) + "\n")
    os.chmod(args.out, 0o644)
    for f in frags:
        print(f"{f['name']}: cues {f['first_cue']}-{f['last_cue']}  {f['start_ms'] / 1000:.1f}-{f['end_ms'] / 1000:.1f} s  "
              f"({f['why']}, {f['not_spoken']} not spoken, largest gap {f['largest_gap_ms'] / 1000:.1f} s)")
    return 0


def cmd_labels(args) -> int:
    cues = load_cues(Path(args.srt))
    rows = read_rows(Path(args.csv))
    frags = json.loads(Path(args.fragments).read_text())
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for f in frags:
        p = out_dir / f"labels-{f['name']}.txt"
        p.write_text("\n".join(label_lines(cues, rows, f)) + "\n")
        os.chmod(p, 0o644)
        print(f"{p}  ({f['cues']} labels, {f['start_ms'] / 1000:.1f}-{f['end_ms'] / 1000:.1f} s)")
    return 0


def compare_rows(a: dict, b: dict, limit_ms: int = 50) -> dict:
    """Cue-by-cue difference of two runs of the same route (e.g. CPU against GPU).

    Only cues where both runs produced times are compared; cues whose status
    differs are counted apart, since a flip from ok to onzeker is a difference
    too, just not one in milliseconds.
    """
    def pct(v, q):
        v = sorted(v)
        return v[min(len(v) - 1, int(q * len(v)))] if v else None

    out = dict(cues_a=len(a), cues_b=len(b), compared=0, status_differs=0)
    ds, de = [], []
    for i in sorted(set(a) & set(b)):
        ra, rb = a[i], b[i]
        if ra["status"] != rb["status"]:
            out["status_differs"] += 1
        if ra["spoken_start_ms"] != "" and rb["spoken_start_ms"] != "":
            ds.append(abs(int(ra["spoken_start_ms"]) - int(rb["spoken_start_ms"])))
            de.append(abs(int(ra["spoken_end_ms"]) - int(rb["spoken_end_ms"])))
    out["compared"] = len(ds)
    for name, v in (("start", ds), ("end", de)):
        out[name] = dict(median_ms=statistics.median(v) if v else None, p90_ms=pct(v, 0.9),
                         max_ms=max(v) if v else None, over_limit=sum(1 for x in v if x > limit_ms))
    out["limit_ms"] = limit_ms
    return out


def cmd_compare(args) -> int:
    res = compare_rows(read_rows(Path(args.a)), read_rows(Path(args.b)), args.limit_ms)
    print(json.dumps(res, indent=1))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="align every cue with one route")
    r.add_argument("--route", required=True, choices=["A0", "A0e", "A1", "B"])
    r.add_argument("--wav", required=True)
    r.add_argument("--srt", required=True)
    r.add_argument("--models", required=True, help="model directory made by install-align.sh")
    r.add_argument("--out", required=True)
    r.add_argument("--threads", type=int, default=4)
    r.add_argument("--device", choices=["cpu", "cuda"], default="cpu",
                   help="cpu: float32/int8 as measured on the CPU worker. cuda: fp16/bf16 (see pick_precision)")
    r.add_argument("--whisper-compute", choices=["float16", "int8_float16", "int8"], default=None,
                   help="A1 on cuda: CTranslate2 compute type (default float16)")
    r.add_argument("--min-free-vram-mib", type=int, default=1500,
                   help="cuda: refuse to start with less free VRAM than this (the card is shared)")
    r.add_argument("--window", type=float, default=15.0, help="seconds either side of the cue")
    r.add_argument("--fallback-conf", type=float, default=-1.0,
                   help="A1: mean log-prob below which whisper takes over; also gates the running offset")
    r.add_argument("--from-s", type=float, default=0.0, help="only cues starting at or after this time")
    r.add_argument("--to-s", type=float, default=0.0, help="only cues starting before this time")
    r.add_argument("--limit", type=int, default=0, help="only the first N cues (testing)")
    r.set_defaults(fn=run)
    f = sub.add_parser("fragments", help="choose the three fragments to label by hand")
    f.add_argument("--srt", required=True)
    f.add_argument("--out", required=True)
    f.add_argument("--cues", type=int, default=28, help="cues per fragment")
    f.set_defaults(fn=cmd_fragments)
    c = sub.add_parser("compare", help="cue-by-cue time difference of two CSVs of one route")
    c.add_argument("--a", required=True)
    c.add_argument("--b", required=True)
    c.add_argument("--limit-ms", type=int, default=50)
    c.set_defaults(fn=cmd_compare)
    l = sub.add_parser("labels", help="write Audacity label tracks from a route's CSV")
    l.add_argument("--srt", required=True)
    l.add_argument("--csv", required=True)
    l.add_argument("--fragments", required=True)
    l.add_argument("--out-dir", required=True)
    l.set_defaults(fn=cmd_labels)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
