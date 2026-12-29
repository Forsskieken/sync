"""align_transcribe - the compute part of the global route (blueprint 2026-12-18).

Writes the whole episode out once, with a time for every word, and lays the subtitle
against it with align_global. Called by align_compute.py when the job says
`method: global`; it is the only other module that imports torch/faster-whisper, and
only inside the functions, so the tests can import this file without them.

It is WhisperX rebuilt from what is already installed, not the `whisperx` package (which
would bring its own torch pin and pyannote, and elsewhere that has proven costly):

  1. faster-whisper (its built-in VAD is off, see USE_VAD)
  2. optional refinement: wav2vec2 forced alignment (torchaudio MMS_FA) of the words whisper
     wrote, per segment, within the segment +- 0.5 s. This is the step WhisperX calls "align".
"""

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import align_global
import lang
import translate_text
from align_core import SR

Word = align_global.Word

# One model per device: the big one where the GPU makes it cheap, the small int8 one on the
# CPU of the web service's machine (a Sandy Bridge Xeon without AVX2; anything larger is
# hopeless there).
# The built-in silero VAD (vad_filter) is OFF. It cuts out quiet dialogue under music and noise,
# and with it the words the subtitle has to be matched against. Measured on large-v3-turbo (GPU,
# the measurement report): of 492 cues in S01E15 445 usable with the VAD
# (default threshold 0.5), 457 at 0.3, 478 without; of 588 in S02E01 473 / 496 / 571, and the real
# whisperx (with its pyannote VAD) found 463 where this found 427 on the CPU. Without the VAD there
# were no loops and the wrong-episode subtitle still gives its warning (matches 12 %). The loops
# that the VAD is known to prevent are caught by condition_on_previous_text=False below and by
# align_global.drop_loops.
USE_VAD = False

GPU_MODEL = "large-v3-turbo"
CPU_MODEL = "small.en"
MODEL_DIRS = {GPU_MODEL: "faster-whisper-large-v3-turbo", CPU_MODEL: "faster-whisper-small.en"}
COMPUTE_TYPE = {"cuda": "float16", "cpu": "int8"}

WINDOW_MARGIN_S = 0.5       # the refinement may move a word this far outside its whisper segment
FRAME_S = 0.02              # one wav2vec2 frame is 320 samples at 16 kHz
CACHE_FORMAT = 1
# The language of the speech is judged on this many pieces of 30 s spread over the episode: one
# piece may be music, or a scene in another language. Five were too few: whisper takes mumbled
# Danish and Norwegian for English in up to half of the pieces.
LANGUAGE_PIECES, LANGUAGE_PIECE_S = 12, 30
# With less than this share of the votes there is doubt, and the label of the audio track decides.
LANGUAGE_SURE = 0.8
# What MMS_FA cannot spell (it knows a to z) and Unicode does not take apart by itself.
_PLAIN_LETTERS = str.maketrans({"ø": "o", "æ": "ae", "ß": "ss", "œ": "oe", "đ": "d", "ł": "l"})


class LanguageNotSupported(Exception):
    """The speech is in a language that is not offered for translating."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def model_name(device: str) -> str:
    return GPU_MODEL if device == "cuda" else CPU_MODEL


def cache_file(cache_dir: Path, audio_sha: str, model: str, refine: bool, language: str = "eng") -> Path:
    """<cache>/<sha256 of the flac>.<model>.<refine|plain>.words.json. The name is built
    from the validated hash and two fixed words, never from anything else that came in."""
    # English keeps the name it always had, so what is kept already stays usable
    spoken = "" if language == "eng" else f".{language}"
    return cache_dir / f"{audio_sha}.{model}.{'refine' if refine else 'plain'}{spoken}.words.json"


def load_words(path: Path) -> Optional[List[Word]]:
    """The cached transcript, or None when there is none or it is not what we wrote. A cache
    file that does not parse is recomputed rather than trusted: it is cheaper than a wrong answer."""
    try:
        data = json.loads(path.read_text())
        if data.get("format") != CACHE_FORMAT:
            return None
        words = [(str(w), float(s), float(e), float(p)) for w, s, e, p in data["words"]]
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"align_transcribe: ignoring unreadable transcript cache {path.name}: {type(e).__name__}", flush=True)
        return None
    os.utime(path)          # recently used = last to be pruned
    return words


def save_words(path: Path, words: List[Word], model: str, refine: bool) -> None:
    """Mode 600 (it is the text of the episode) and renamed into place, so a half-written
    file is never read."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.part")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"format": CACHE_FORMAT, "model": model, "refine": refine,
                   "words": [[w, round(s, 3), round(e, 3), round(p, 3)] for w, s, e, p in words]}, f)
    os.replace(tmp, path)


# ------------------------------------------------------------------ whisper in a process of its own

def cuda12_env(cuda12_dir: Path) -> dict:
    """The environment for the transcription process on the GPU machine: the CUDA 12 libraries
    that CTranslate2 needs, in a directory of their own (see requirements-align-cuda12.txt). The
    directory is part of the installation, never something that comes from a request."""
    libs = sorted(glob.glob(str(cuda12_dir / "nvidia" / "*" / "lib")))
    env = dict(os.environ)
    if libs:
        env["LD_LIBRARY_PATH"] = os.pathsep.join(libs + ([env["LD_LIBRARY_PATH"]] if env.get("LD_LIBRARY_PATH") else []))
    return env


def run_transcription(audio: Path, models: Path, model: str, device: str, threads: int, out: Path,
                      cuda12_dir: Path, on_progress: Callable[[float], None], language: str = "eng",
                      hint: Optional[str] = None, found: Optional[dict] = None) -> Tuple[List[Word], float]:
    """Runs this file as a child process (`transcribe`, below). Returns the words it wrote and
    the seconds it took to load the model.

    A process of its own because of the libraries: CTranslate2 wants CUDA 12, the torch of the
    GPU venv is CUDA 13, and the wav2vec2 refinement that follows needs torch. Apart, each gets
    the libraries it wants and the transcription's GPU memory is back before the refinement
    starts. The child is gone before this function returns, so the claim on the GPU
    still ends only after everything of this job has stopped.

    language "auto": the child listens which it is (hint: the label of the audio track) and
    puts the answer in found["language"]; LanguageNotSupported when it is none we offer."""
    cmd = [sys.executable, str(Path(__file__).resolve()), "transcribe", "--audio", str(audio), "--models", str(models),
           "--model", model, "--device", device, "--threads", str(threads), "--out", str(out),
           "--parent-pid", str(os.getpid())]
    if language != "eng":
        cmd += ["--language", language] + (["--hint", hint] if hint else [])
    # An argument list, no shell: nothing of this passes through one.
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, env=cuda12_env(cuda12_dir) if device == "cuda" else None, text=True)
    final, load_s = None, 0.0
    try:
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "progress" in msg:
                on_progress(float(msg["progress"]))
            elif msg.get("event") == "whisper-loaded":
                load_s = float(msg.get("load_s", 0.0))
            elif "done" in msg:
                final = msg
        code = proc.wait()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    if final and final.get("unsupported"):
        raise LanguageNotSupported(str(final["unsupported"])[:8])
    if code != 0 or not final or not final.get("done"):
        raise RuntimeError(f"the transcription process failed (exit code {code}"
                           f"{': ' + str(final.get('error')) if final and final.get('error') else ''}); "
                           f"its error output is in the journal of the worker")
    words = load_words(out)
    if words is None:
        raise RuntimeError("the transcription process did not leave a readable transcript")
    if found is not None:
        found["language"] = final.get("language") or language
    return words, load_s


def transcribe_main(argv=None) -> int:
    """`align_transcribe.py transcribe ...`: the child of run_transcription. Writes progress
    lines on stdout, the words to --out (mode 600), and a final line."""
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["transcribe"])
    ap.add_argument("--audio", required=True)
    ap.add_argument("--models", required=True)
    ap.add_argument("--model", required=True, choices=sorted(MODEL_DIRS))
    ap.add_argument("--device", required=True, choices=["cpu", "cuda"])
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--out", required=True)
    ap.add_argument("--parent-pid", type=int, default=0)
    ap.add_argument("--language", default="eng", choices=("auto",) + translate_text.SOURCES)
    ap.add_argument("--hint", choices=translate_text.SOURCES)
    args = ap.parse_args(argv)
    if args.language != "eng" and args.model == CPU_MODEL:
        raise RuntimeError(f"{CPU_MODEL} only understands English")
    from align_compute import decode_flac, die_with_parent   # imported here: align_compute imports this module
    if args.parent_pid:
        die_with_parent(args.parent_pid)
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    pcm = decode_flac(Path(args.audio))
    duration = len(pcm) / SR
    t0 = time.monotonic()
    model = load_whisper(Path(args.models), args.model, args.device, args.threads)
    print(json.dumps({"event": "whisper-loaded", "load_s": round(time.monotonic() - t0, 1)}), flush=True)
    language = args.language
    if language == "auto":
        try:
            language = detect_language(model, pcm, args.hint)
        except LanguageNotSupported as e:
            print(json.dumps({"done": False, "unsupported": e.code}), flush=True)
            return 0
    words = transcribe(model, pcm, duration,
                       lambda s: print(json.dumps({"progress": round(s, 1)}, separators=(",", ":")), flush=True),
                       language)
    save_words(Path(args.out), words, args.model, False)
    print(json.dumps({"done": True, "words": len(words), "language": language}), flush=True)
    return 0


# ------------------------------------------------------------------ whisper

def load_whisper(models: Path, model: str, device: str, threads: int):
    from faster_whisper import WhisperModel
    path = models / MODEL_DIRS[model]
    # local_files_only: the directory is checked against SHA256SUMS by the worker; nothing
    # may be fetched from the internet while a job runs.
    return WhisperModel(str(path), device=device, compute_type=COMPUTE_TYPE[device], cpu_threads=threads,
                        local_files_only=True)


def vote(heard: List[Tuple[str, float]], hint: Optional[str] = None) -> str:
    """The language of the pieces together (ISO 639-2/T), from whisper's (code, probability) per
    piece. A piece counts for as much as whisper was sure of it."""
    votes: dict = {}
    for code, p in heard:
        code = lang.normalize(code) or code
        votes[code] = votes.get(code, 0.0) + p
    best = max(votes, key=votes.get)
    if hint in translate_text.SOURCES and votes[best] < LANGUAGE_SURE * sum(votes.values()):
        best = hint
    if best not in translate_text.SOURCES:
        raise LanguageNotSupported(best)
    return best


def detect_language(model, pcm, hint: Optional[str]) -> str:
    import numpy as np
    size = LANGUAGE_PIECE_S * SR
    starts = sorted({max(0, int(len(pcm) * (k + 0.5) / LANGUAGE_PIECES) - size // 2) for k in range(LANGUAGE_PIECES)})
    return vote([model.detect_language(pcm[a:a + size].astype(np.float32) / 32768.0)[:2] for a in starts], hint)


def transcribe(model, pcm, duration_s: float, progress: Callable[[float], None], language: str = "eng") -> List[Word]:
    """Every word with its time. pcm is int16 at 16 kHz."""
    import numpy as np
    audio = pcm.astype(np.float32) / 32768.0
    # condition_on_previous_text=False: whisper otherwise feeds its own previous text back in,
    # and over music or silence that is how it falls into a loop that repeats one phrase for
    # minutes. Each 30 s window is then decided on its own (see USE_VAD for the other known
    # cause of invented text, and why that guard is not used).
    segments, _info = model.transcribe(audio, language=lang.iso1(language), word_timestamps=True, vad_filter=USE_VAD,
                                       condition_on_previous_text=False)
    words: List[Word] = []
    last = 0.0
    for seg in segments:
        for w in seg.words or []:
            words.append((w.word, float(w.start), float(w.end), float(w.probability)))
        if seg.end - last >= 1.0:
            last = seg.end
            progress(min(seg.end, duration_s))
    return words


# ------------------------------------------------------------------ refinement

class Refiner:
    """wav2vec2 forced alignment of the words whisper wrote (torchaudio MMS_FA, the model of
    the measured route A0). The difference with A0: the text it is laid on was just heard in
    exactly this audio, so there is no window that might not contain it."""

    def __init__(self, models: Path, device: str, threads: int):
        import torch
        import torchaudio
        torch.set_num_threads(threads)
        # The weights come from the model directory, never from the internet.
        os.environ["TORCH_HOME"] = str(models / "torch")
        bundle = torchaudio.pipelines.MMS_FA
        self.torch, self.F = torch, torchaudio.functional
        self.device = torch.device(device)
        self.dtype = torch.float16 if device == "cuda" else torch.float32
        self.model = bundle.get_model(with_star=False, dl_kwargs={"weights_only": True}).to(self.device, self.dtype).eval()
        self.ids = {label: n for n, label in enumerate(bundle.get_labels(star=None))}
        self.blank = 0          # the bundle puts the blank label first

    def align(self, pcm, start_s: float, end_s: float, pieces: List[str]) -> Optional[List[Tuple[float, float]]]:
        """(start, end) in seconds for every piece, in order, or None when the segment cannot be
        aligned (more characters than frames, or the model's spans do not add up)."""
        torch = self.torch
        import numpy as np
        a, b = max(0, int(start_s * SR)), min(len(pcm), int(end_s * SR))
        if b - a < SR // 5:
            return None
        wav = pcm[a:b].astype(np.float32) / 32768.0
        # Normalise per window: the level differs a lot between scenes and wav2vec2 was
        # trained on normalised input (measured in route A0).
        wav = (wav - wav.mean()) / (wav.std() + 1e-7)
        ids, owner = [], []
        for n, piece in enumerate(pieces):
            for ch in piece:
                if ch in self.ids:
                    ids.append(self.ids[ch])
                    owner.append(n)
        if not ids:
            return None
        with torch.inference_mode():
            em, _ = self.model(torch.from_numpy(wav)[None].to(self.device, self.dtype))
            em = torch.log_softmax(em[0].float(), dim=-1)
        repeats = sum(1 for x, y in zip(ids, ids[1:]) if x == y)
        if em.shape[0] < len(ids) + repeats:
            return None
        try:
            path, scores = self.F.forced_align(em[None], torch.tensor([ids], dtype=torch.int32, device=em.device),
                                               blank=self.blank)
        except RuntimeError:
            return None
        spans = self.F.merge_tokens(path[0].cpu(), scores[0].cpu(), blank=self.blank)
        if len(spans) != len(ids):
            return None
        base = a / SR
        out: List[Optional[Tuple[float, float]]] = [None] * len(pieces)
        for span, n in zip(spans, owner):
            s, e = base + span.start * FRAME_S, base + span.end * FRAME_S
            out[n] = (s, e) if out[n] is None else (out[n][0], e)
        return out if all(o is not None for o in out) else None


def plain_letters(word: str) -> str:
    """A word of another language spelled with a to z, for MMS_FA. A word with digits gives
    nothing: how it is said differs per language, so it keeps the time whisper gave it."""
    if any(c.isdigit() for c in word):
        return ""
    apart = unicodedata.normalize("NFKD", word.lower().translate(_PLAIN_LETTERS))
    return re.sub(r"[^a-z']", "", apart).strip("'")


def refine_words(refiner: Refiner, pcm, words: List[Word], progress: Callable[[int, int], None],
                 language: str = "eng") -> Tuple[List[Word], int, int]:
    """(words with refined times, segments refined, segments kept as whisper wrote them).
    whisper's own segments are not kept in `words`, so a segment here is a run of words with
    less than 1 s between them: the same neighbourhood, and short enough for one forward pass."""
    runs: List[List[int]] = []
    for n, w in enumerate(words):
        if runs and w[1] - words[runs[-1][-1]][2] < 1.0 and w[2] - words[runs[-1][0]][1] < 28.0:
            runs[-1].append(n)
        else:
            runs.append([n])
    out = list(words)
    done = kept = 0
    for count, run in enumerate(runs, 1):
        pieces, link = [], []
        for n in run:
            if language == "eng":
                spoken = [re.sub(r"[^a-z']", "", p) for p in align_global.norm_words(words[n][0])]
            else:
                spoken = [p for p in [plain_letters(words[n][0])] if p]
            for part in spoken:
                pieces.append(part)
                link.append(n)
        timed = None
        if pieces and all(pieces):
            start = max(0.0, words[run[0]][1] - WINDOW_MARGIN_S)
            end = words[run[-1]][2] + WINDOW_MARGIN_S
            timed = refiner.align(pcm, start, end, pieces)
        if timed is None:
            kept += 1
        else:
            done += 1
            first: dict = {}
            last: dict = {}
            for (s, e), n in zip(timed, link):
                first.setdefault(n, s)
                last[n] = e
            for n in first:
                w = words[n]
                out[n] = (w[0], first[n], max(last[n], first[n]), w[3])
        progress(count, len(runs))
    return out, done, kept


if __name__ == "__main__":
    try:
        sys.exit(transcribe_main())
    except Exception as e:  # noqa: BLE001 - the parent needs a last line and the reason in the journal
        print(f"align_transcribe: failed: {type(e).__name__}: {e}", file=sys.stderr)
        print(json.dumps({"done": False, "error": f"{type(e).__name__}: {e}"[:300]}), flush=True)
        sys.exit(1)
