#!/usr/bin/env python3
"""translate_engine - lets Opus-MT translate the lines of one job. Runs in the compute child of
the alignment worker on the CPU (align_compute.py, method "translate"), never on the GPU.

Output on stdout, one JSON object per line: {"progress": n, "total": n} every two seconds,
also while the models load (that is how the worker notices a client that left),
{"translated": [[i, text], ...]} per batch of sentences, and a last {"done": ...} line.
Nothing on stderr ever holds subtitle text.
"""

import functools
import json
import sys
import threading
from pathlib import Path
from typing import Callable, List, Sequence

import translate_models
import translate_text as tt

SUBDIR = "translate"            # under the model directory of the worker
# What every model has. The vocabulary files differ per model (one shared, or two); they are
# checked through SHA256SUMS like the rest.
FILES = ("model.bin", "config.json", "source.spm", "target.spm")
# The machine of the web service also runs Jellyfin: never more than this, whatever the worker may use.
MAX_THREADS = 4
BATCH_UNITS = 40                # sentences per batch: the grain of the progress and of what is kept
HEARTBEAT_S = 2
# For a doubtful sentence: the next best translations. Asking the same again would give the same.
NBEST = 4


class Marian:
    """One direction. Imported late: the worker itself and the tests need no packages."""

    def __init__(self, path: Path, threads: int):
        import ctranslate2
        import sentencepiece
        self.model = ctranslate2.Translator(str(path), device="cpu", compute_type="int8",
                                            inter_threads=1, intra_threads=threads)
        self.source, self.target = (sentencepiece.SentencePieceProcessor(model_file=str(path / f"{n}.spm"))
                                    for n in ("source", "target"))

    def __call__(self, texts: Sequence[str], n: int = 1, token: str = "") -> List[List[str]]:
        """The n best translations of every sentence. token: the target language, for a model
        that knows several."""
        if not texts:
            return []
        # The values of the measurement (docs/vertaal-meting-2026-12.md); the small penalty
        # stops the model from repeating itself.
        results = self.model.translate_batch(
            # added as a token of its own: sentencepiece would cut ">>nld<<" to pieces
            [([token] if token else []) + self.source.encode(t, out_type=str) + ["</s>"] for t in texts],
            beam_size=max(4, n),
            num_hypotheses=n, max_batch_size=1500, batch_type="tokens", repetition_penalty=1.1,
            max_decoding_length=200)
        return [[self.target.decode(h) for h in r.hypotheses] for r in results]


class Chain:
    """One model, or two by way of English."""

    def __init__(self, steps: list):
        self.steps = steps

    def __call__(self, texts: Sequence[str], n: int = 1) -> List[List[str]]:
        for step in self.steps[:-1]:
            texts = [hyps[0] for hyps in step(texts)]
        return self.steps[-1](texts, n)

    def texts(self, texts: Sequence[str]) -> List[str]:
        """The best translation of each text, fed to the model one sentence at a time."""
        parts = [tt.sentences(t) for t in texts]
        flat = iter(self([s for p in parts for s in p]))
        return [tt.clean(" ".join(next(flat)[0] for _ in p)) for p in parts]

    def others(self, text: str) -> List[str]:
        """The second best and further translations of a text."""
        hyps = self(tt.sentences(text), NBEST)
        return [tt.clean(" ".join(h[min(k, len(h) - 1)] for h in hyps)) for k in range(1, NBEST)]


def _one_unit(chain: Chain, unit: List[dict], best: str, names: frozenset, whole: str):
    """(text per line, whether something had to be done again)."""
    sources = [x["text"] for x in unit]
    source = " ".join(sources)
    again = False
    lost = tt.missing_names(source, best, names)
    if lost:
        # every name of the sentence gets a stand-in, not only the lost one: the model
        # treats them as a set
        here = [n for n in sorted(names) if tt.missing_names(source, "", [n])]
        swapped, pairs = tt.stand_in(source, here, whole)
        got = tt.put_back(chain.texts([swapped])[0], pairs)
        again = True
        if got and not tt.missing_names(source, got, names):
            best = got
    if tt.doubtful(source, best, names):
        again = True
        best = next((c for c in chain.others(source) if not tt.doubtful(source, c, names)), best)
    parts = tt.split_back(best, sources)
    if parts is None:           # fewer words than lines: each line on its own
        parts, again = chain.texts(sources), True
    return parts, again


def run(job: dict, chain: Chain, emit: Callable[[dict], None], progress: Callable[[int], None]) -> dict:
    """Translates the units that hold a line of job["todo"]. Returns the closing line."""
    lines, todo = job["lines"], set(job["todo"])
    units = [u for u in tt.join_sentences(lines) if any(x["i"] in todo for x in u)]
    texts = [x["text"] for x in lines]
    names = tt.find_names(texts, job.get("names") or (), job["source"])
    whole = " ".join(texts)
    done = retried = 0
    for a in range(0, len(units), BATCH_UNITS):
        batch = units[a:a + BATCH_UNITS]
        translated = []
        for unit, best in zip(batch, chain.texts([" ".join(x["text"] for x in u) for u in batch])):
            parts, again = _one_unit(chain, unit, best, names, whole)
            retried += again
            translated += [[x["i"], part] for x, part in zip(unit, parts) if x["i"] in todo]
        emit({"translated": translated})
        done += len(translated)
        progress(done)
    return {"done": True, "method": "translate", "model": tt.MODEL, "lines": done, "retried": retried, "device": "cpu"}


def main(job: dict, models: Path, threads: int) -> int:
    lock = threading.Lock()
    state = {"done": 0}

    def emit(obj: dict) -> None:
        with lock:
            print(json.dumps(obj, separators=(",", ":")), flush=True)

    def beat(done=None) -> None:
        if done is not None:
            state["done"] = done
        emit({"progress": state["done"], "total": len(job["todo"])})

    stop = threading.Event()

    def heartbeat() -> None:
        while not stop.wait(HEARTBEAT_S):
            beat()

    beat()
    threading.Thread(target=heartbeat, daemon=True).start()
    try:
        threads = max(1, min(MAX_THREADS, threads))
        loaded, steps = {}, []
        for step in translate_models.steps(job["source"], job["target"]):
            if step.dir not in loaded:          # one model may do both steps
                loaded[step.dir] = Marian(models / SUBDIR / step.dir, threads)
            steps.append(functools.partial(loaded[step.dir], token=step.token))
        chain = Chain(steps)
        final = run(job, chain, emit, beat)
    except Exception as e:  # noqa: BLE001 - the worker needs a last line it can pass on
        # only the kind of error: a message could quote the text that was being translated
        print(f"translate_engine: failed: {type(e).__name__}", file=sys.stderr)
        emit({"done": False, "error": f"{type(e).__name__}", "retryable": False})
        return 1
    finally:
        stop.set()
    emit(final)
    return 0
