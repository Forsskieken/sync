#!/usr/bin/env python3
"""align_worker - HTTP front of the alignment compute (route B).

One program, two places, one protocol:

  local    CPU. Socket-activated by systemd on a Unix socket, stops itself after
           10 minutes without work. No token: the socket's file mode decides.
  remote   GPU. Listens on one LAN address (TCP) behind a token, runs all the
           time (the process is small), takes the GPU through ga-gate for the
           duration of a job.

  GET  /healthz            {"ok", "device", "busy", "version"}; never needs the token
  HEAD /audio/<sha256>     200 when that audio is in the cache, else 404
  POST /align              multipart: `meta` (JSON) and optionally `audio` (FLAC);
                           the answer is a stream of JSON lines, one per cue, and
                           a last line {"done": true|false, ...}. With `method:
                           transcribe` there are no cues: the words that were heard
                           come back, in {"transcript": [[word, start, end, p]]} lines
  POST /translate          (local worker only) JSON: subtitle lines; the answer streams
                           {"progress"} and {"translated": [[i, text]]} lines

This process never imports torch. The computing happens in a child
(align_compute.py) that has stopped completely before the GPU is given back:
a CUDA context holds memory for as long as its process lives, even after
empty_cache(), and ga-gate treats a process still on the card 30 s after the
release as a foreign program and stops ga-llm for it.

Only the standard library: the venv on the GPU machine has no web framework, and one
endpoint with one job at a time does not need one.
"""

import argparse
import email.policy
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

import align_global
import align_transcribe
import gpu_claim
import notify
import translate_engine
import translate_text

log = logging.getLogger("subtitle-align")

VERSION = "1"
# Audio of 42 min is ~30 MB as FLAC, a film of 2 h over 100 MB (2026-12-21). 320 MB covers
# MAX_MS (6 h) with room. The body is read into memory (about 3x its size while parsing),
# which fits the 5 GB memory limit of the CPU unit.
MAX_BODY = 320 * 1024 * 1024
MAX_MS = 6 * 3600 * 1000            # nothing we align is longer than 6 hours
MAX_CUES = 5000
MAX_TEXT = 500
MAX_ANCHORS = 2000                  # one per good cue of a previous place, thinned; an episode has 600-900 cues
MAX_JUMP_SEARCH_MS = 15 * 60 * 1000  # the page offers at most 10 min; the worker accepts a bit more
DEFAULT_JUMP_SEARCH_MS = 5 * 60 * 1000
# "transcribe" has no subtitle to lay anything on: it hands back the words themselves.
METHODS = ("window", "global", "transcribe")
# Fault key for notify_once: a model that does not match its hash stays wrong until someone fixes it.
MODEL_KEY = "align-model"
# A transcript that matches fewer cues than this does not belong to the subtitle (blueprint 2026-12-18).
MIN_MATCHED_SHARE = 0.20
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
JOB_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
HOLDER = "subtitle-sync"            # fixed in ga-gate's holder list
CACHE_MAX_BYTES = 2 * 1024 ** 3
# ga-gate ends a claim after 12 minutes whatever we say. Stop at 10 (room for a whole
# film written out by whisper) so that we are the ones who end the job, with a clear
# reason, and not ga-gate.
GPU_MAX_S = 10 * 60
CPU_MAX_S = 3 * 3600
RENEW_EVERY_S = 10                  # the lease lasts 30 s: three tries fit in it
CLAIM_TIMEOUT_S = 60                # ga-gate has to stop ga-llm first, which takes a while

# A translate request: a whole subtitle as text, so far above any real one.
MAX_TRANSLATE_BODY = 4 * 1024 * 1024
MAX_LINES = 6000
MAX_NAMES, MAX_NAME_CHARS = 200, 40
TRANSLATE_KEYS = ("source", "target", "lines", "todo", "names", "method")


class BadRequest(ValueError):
    pass


def _int(v, lo, hi, what):
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise BadRequest(f"{what} must be an integer {lo}..{hi}")
    return v


def validate_meta(m) -> dict:
    """The meta field comes from the network: check every field, refuse unknown ones."""
    if not isinstance(m, dict):
        raise BadRequest("meta must be an object")
    allowed = {"job_id", "audio_sha256", "from_ms", "window_ms", "cues", "todo", "shift_ms",
               "jump_search_ms", "anchors", "method", "refine"}
    if m.get("method") == "transcribe":
        allowed |= {"language", "hint"}
    extra = set(m) - allowed
    if extra:
        raise BadRequest(f"unknown meta field(s): {sorted(extra)[:3]}")
    if not isinstance(m.get("job_id"), str) or not JOB_RE.match(m["job_id"]):
        raise BadRequest("job_id must match [A-Za-z0-9-]{1,64}")
    if not isinstance(m.get("audio_sha256"), str) or not SHA_RE.match(m["audio_sha256"]):
        raise BadRequest("audio_sha256 must be 64 hex characters")
    if m.get("method") == "transcribe":
        # Nothing about cues makes sense here; a field that would be ignored is refused.
        extra = set(m) - {"job_id", "audio_sha256", "method", "refine", "language", "hint"}
        if extra:
            raise BadRequest(f"meta field(s) not used by transcribe: {sorted(extra)[:3]}")
        if not isinstance(m.get("refine", True), bool):
            raise BadRequest("refine must be true or false")
        out = {"job_id": m["job_id"], "audio_sha256": m["audio_sha256"], "method": "transcribe",
               "refine": m.get("refine", True)}
        for key, allowed_codes in (("language", ("auto",) + translate_text.SOURCES), ("hint", translate_text.SOURCES)):
            if key in m:
                if m[key] not in allowed_codes:
                    raise BadRequest(f"{key} must be one of {list(allowed_codes)}")
                out[key] = m[key]
        return out
    out = {"job_id": m["job_id"], "audio_sha256": m["audio_sha256"],
           "from_ms": _int(m.get("from_ms"), 0, MAX_MS, "from_ms"),
           "window_ms": _int(m.get("window_ms"), 1000, 60000, "window_ms"),
           "shift_ms": _int(m.get("shift_ms", 0), -MAX_MS, MAX_MS, "shift_ms"),
           # 0 switches the jump search off
           "jump_search_ms": _int(m.get("jump_search_ms", DEFAULT_JUMP_SEARCH_MS), 0, MAX_JUMP_SEARCH_MS,
                                  "jump_search_ms")}
    method = m.get("method", "window")
    if method not in METHODS:
        raise BadRequest(f"method must be one of {list(METHODS)}")
    refine = m.get("refine", True)
    if not isinstance(refine, bool):
        raise BadRequest("refine must be true or false")
    out["method"], out["refine"] = method, refine
    cues = m.get("cues")
    if not isinstance(cues, list) or not 1 <= len(cues) <= MAX_CUES:
        raise BadRequest(f"cues must be a list of 1..{MAX_CUES}")
    seen, clean = set(), []
    for c in cues:
        if not isinstance(c, dict) or set(c) != {"i", "start", "end", "text"}:
            raise BadRequest("every cue needs exactly i, start, end, text")
        i = _int(c["i"], 0, 10 ** 6, "cue i")
        if i in seen:
            raise BadRequest(f"duplicate cue i {i}")
        seen.add(i)
        if not isinstance(c["text"], str) or len(c["text"]) > MAX_TEXT:
            raise BadRequest(f"cue text must be a string of at most {MAX_TEXT} characters")
        clean.append({"i": i, "start": _int(c["start"], 0, MAX_MS, "cue start"),
                      "end": _int(c["end"], 0, MAX_MS, "cue end"), "text": c["text"]})
    out["cues"] = clean
    if "anchors" in m:
        anchors = m["anchors"]
        if not isinstance(anchors, list) or len(anchors) > MAX_ANCHORS:
            raise BadRequest(f"anchors must be a list of at most {MAX_ANCHORS} pairs")
        out["anchors"] = []
        for a in anchors:
            if not isinstance(a, (list, tuple)) or len(a) != 2:
                raise BadRequest("every anchor must be a [nominal_ms, offset_ms] pair")
            out["anchors"].append([_int(a[0], 0, MAX_MS, "anchor nominal_ms"),
                                   _int(a[1], -MAX_MS, MAX_MS, "anchor offset_ms")])
    if "todo" in m:
        todo = m["todo"]
        if not isinstance(todo, list) or len(todo) > MAX_CUES:
            raise BadRequest("todo must be a list")
        out["todo"] = [_int(t, 0, 10 ** 6, "todo entry") for t in todo]
        if not set(out["todo"]) <= seen:
            raise BadRequest("todo names a cue that is not in cues")
    return out


def validate_translate(m) -> dict:
    """The body of /translate: check every field, refuse unknown ones."""
    if not isinstance(m, dict) or set(m) != {"job_id", "source", "target", "lines", "todo", "names"}:
        raise BadRequest("the request needs exactly job_id, source, target, lines, todo, names")
    if not isinstance(m["job_id"], str) or not JOB_RE.match(m["job_id"]):
        raise BadRequest("job_id must match [A-Za-z0-9-]{1,64}")
    if not (isinstance(m["source"], str) and isinstance(m["target"], str)
            and translate_text.model_dirs(m["source"], m["target"])):
        raise BadRequest("this pair of languages is not offered")
    lines = m["lines"]
    if not isinstance(lines, list) or not 1 <= len(lines) <= MAX_LINES:
        raise BadRequest(f"lines must be a list of 1..{MAX_LINES}")
    seen, clean = set(), []
    for x in lines:
        if not isinstance(x, dict) or set(x) != {"i", "text", "more"}:
            raise BadRequest("every line needs exactly i, text, more")
        i = _int(x["i"], 0, 10 ** 6, "line i")
        if i in seen:
            raise BadRequest(f"duplicate line i {i}")
        seen.add(i)
        if not isinstance(x["text"], str) or len(x["text"]) > MAX_TEXT or not isinstance(x["more"], bool):
            raise BadRequest(f"a line needs a text of at most {MAX_TEXT} characters and more true or false")
        clean.append({"i": i, "text": x["text"], "more": x["more"]})
    todo = m["todo"]
    if not isinstance(todo, list) or not 1 <= len(todo) <= MAX_LINES:
        raise BadRequest("todo must be a list with at least one line")
    todo = [_int(t, 0, 10 ** 6, "todo entry") for t in todo]
    if not set(todo) <= seen:
        raise BadRequest("todo names a line that is not in lines")
    names = m["names"]
    if not (isinstance(names, list) and len(names) <= MAX_NAMES
            and all(isinstance(n, str) and 0 < len(n) <= MAX_NAME_CHARS for n in names)):
        raise BadRequest(f"names must be at most {MAX_NAMES} strings of at most {MAX_NAME_CHARS} characters")
    return {"job_id": m["job_id"], "method": "translate", "source": m["source"], "target": m["target"],
            "lines": clean, "todo": todo, "names": names}


def translate_status(models: Path) -> dict:
    """For /healthz: which languages can be translated here, by the files that are there. No
    hashing: this answer has to come within a second."""
    have = {d for d in translate_text.ALL_DIRS
            if all((models / translate_engine.SUBDIR / d / f).is_file() for f in translate_engine.FILES)}
    pairs = [(s, t) for s in translate_text.SOURCES for t in translate_text.TARGETS
             if translate_text.model_dirs(s, t) and set(translate_text.model_dirs(s, t)) <= have]
    if not pairs:
        return {"reason": "no complete set of translation models (install-align.sh --translate)"}
    return {"model": translate_text.MODEL, "sources": sorted({s for s, _ in pairs}),
            "targets": sorted({t for _, t in pairs})}


def parse_multipart(content_type: str, body: bytes) -> dict:
    """{field name: bytes}. The standard `email` parser instead of the removed
    `cgi` module; the header is untrusted, so only a multipart type is passed on."""
    if not content_type.lower().startswith("multipart/form-data"):
        raise BadRequest("Content-Type must be multipart/form-data")
    msg = BytesParser(policy=email.policy.HTTP).parsebytes(
        b"MIME-Version: 1.0\r\nContent-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n" + body)
    if not msg.is_multipart():
        raise BadRequest("no multipart body")
    fields = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if name not in ("meta", "audio"):
            raise BadRequest("unknown multipart field")
        if name in fields:
            raise BadRequest(f"duplicate field {name}")
        fields[name] = part.get_payload(decode=True) or b""
    return fields


def verify_models(models: Path, needles=("cohere-transcribe-2.0-nano",)) -> Optional[str]:
    """None when every model file whose SHA256SUMS line contains one of `needles` matches its
    hash (and each needle has at least one line), else why not. Only the entries asked for:
    the file also lists models that only another route or a measurement uses."""
    sums = models / "SHA256SUMS"
    try:
        lines = sums.read_text().splitlines()
    except OSError as e:
        return f"cannot read {sums}: {e.strerror}"
    for needle in needles:
        wanted = [ln.split(None, 1) for ln in lines if needle in ln]
        if not wanted:
            return f"{sums} lists no {needle} file; run install-align.sh"
        for digest, rel in wanted:
            f = (models / rel.strip().lstrip("*")).resolve()
            if models.resolve() not in f.parents:
                return f"{sums} names a file outside the model directory"
            try:
                h = hashlib.sha256()
                with f.open("rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
            except OSError as e:
                return f"model file {f.name} unreadable: {e.strerror}; run install-align.sh"
            if h.hexdigest() != digest:
                return f"model file {f.name} does not match SHA256SUMS; run install-align.sh"
    return None


def global_model_needles(gpu: bool, refine: bool) -> tuple:
    """What a global job loads: the whisper model of this device, and the wav2vec2 weights when refining."""
    return (align_transcribe.MODEL_DIRS[align_transcribe.GPU_MODEL if gpu else align_transcribe.CPU_MODEL],
            # torchaudio's MMS_FA checkpoint has the file name model.pt (install-align.sh puts it under TORCH_HOME)
            *(("torch/hub/checkpoints/model.pt",) if refine else ()))


class Config:
    def __init__(self, **kw):
        self.gpu = False
        self.token: Optional[str] = None
        self.models = Path(".")
        self.cache = Path(".")
        self.threads = 8
        self.idle_exit = 0
        self.compute_cmd = [sys.executable, str(Path(__file__).with_name("align_compute.py"))]
        self.gpu_max_s = GPU_MAX_S
        self.cpu_max_s = CPU_MAX_S
        self.renew_every_s = RENEW_EVERY_S
        self.claim_timeout_s = CLAIM_TIMEOUT_S
        self.model_error: Optional[str] = None
        self.__dict__.update(kw)


class State:
    """What the handler threads share."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.job_lock = threading.Lock()        # one job at a time, GPU or not
        self.last_activity = time.monotonic()
        self._model_checks: dict = {}           # needles -> error text or None; the files are 1-2 GB, hash them once

    def global_model_error(self, refine: bool) -> Optional[str]:
        """Checked at the first global job, not at start: the window route must keep working on
        a machine that has not installed the whisper models yet. Remembered until the worker
        restarts (a model that changes under a running worker is not a case we guard against)."""
        needles = global_model_needles(self.cfg.gpu, refine)
        if needles not in self._model_checks:
            err = verify_models(self.cfg.models, needles)
            self._model_checks[needles] = err
            if err:
                log.error("global route model check failed: %s. Jobs with method global or transcribe are "
                          "refused (503) until this is fixed; the window route is not affected.", err)
                notify.notify_once(MODEL_KEY, f"De uitlijndienst weigert de globale methode: {err}")
            else:
                notify.clear(MODEL_KEY)
        return self._model_checks[needles]

    def translate_model_error(self, dirs: tuple) -> Optional[tuple]:
        """(code, reason) or None. Hashed at the first job that needs a model, as above."""
        base = self.cfg.models / translate_engine.SUBDIR
        if not all((base / d / f).is_file() for d in dirs for f in translate_engine.FILES):
            return "model_missing", "translation model not installed; run install-align.sh --translate"
        needles = tuple(f"{translate_engine.SUBDIR}/{d}/" for d in dirs)
        if needles not in self._model_checks:
            err = verify_models(self.cfg.models, needles)
            if err:
                # No message from here: this worker has no network. The web service sends it.
                log.error("translation model check failed: %s. Translating is refused (503) until this is fixed.", err)
            self._model_checks[needles] = err
        err = self._model_checks[needles]
        return ("model_corrupt", err) if err else None

    def touch(self):
        self.last_activity = time.monotonic()


def prune_cache(cache: Path, keep: Path) -> None:
    """Oldest first, until under the limit: the GPU machine keeps at most 2 GB. The transcripts
    (`*.words.json`) are pruned with the audio they were made from, by age like the rest.

    Also removes the leftovers of a job that was killed (`.*.whisper`, `.*.part`: a hard kill
    or power loss skips the `finally` that deletes them) once they are older than the longest
    a job may run; younger ones can belong to the job that is running right now."""
    stale = time.time() - max(GPU_MAX_S, CPU_MAX_S)
    for f in (f for pattern in (".*.whisper", ".*.part") for f in cache.glob(pattern)):
        try:
            if f.is_file() and not f.is_symlink() and f.stat().st_mtime < stale:
                f.unlink()
                log.info("cache: removed %s, left behind by a job that did not finish", f.name)
        except OSError as e:
            log.warning("cache: could not remove %s: %s", f.name, e.strerror)
    files = sorted((f for pattern in ("*.flac", "*.words.json") for f in cache.glob(pattern) if f != keep),
                   key=lambda f: f.stat().st_mtime)
    total = sum(f.stat().st_size for f in files) + (keep.stat().st_size if keep.exists() else 0)
    while files and total > CACHE_MAX_BYTES:
        f = files.pop(0)
        try:
            total -= f.stat().st_size
            f.unlink()
            log.info("cache: removed %s to stay under %d MB", f.name, CACHE_MAX_BYTES >> 20)
        except OSError as e:
            log.warning("cache: could not remove %s: %s", f.name, e.strerror)


def stop_child(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


class Handler(BaseHTTPRequestHandler):
    server_version = "align-worker/" + VERSION
    timeout = 120                      # a client that stops sending does not hold a thread forever
    state: State

    def log_message(self, fmt, *args):   # noqa: A003 - base class API
        # The default writes client_address[0], which does not exist on a Unix
        # socket, and puts every request in the journal. Our own lines say more.
        log.debug("http: " + fmt, *args)

    # ---- helpers
    def _json(self, status: int, obj: dict, close: bool = False) -> None:
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _authorized(self) -> bool:
        token = self.state.cfg.token
        if token is None:
            return True
        got = self.headers.get("Authorization", "")
        ok = got.startswith("Bearer ") and hmac.compare_digest(got[7:].encode(), token.encode())
        if not ok:
            log.warning("request refused: missing or wrong token (%s %s)", self.command, self.path.split("?")[0][:40])
            self._json(401, {"reason": "token missing or wrong"}, close=True)
        return ok

    # ---- routes
    def do_GET(self):  # noqa: N802
        self.state.touch()
        if self.path != "/healthz":
            return self._json(404, {"reason": "not found"})
        cfg = self.state.cfg
        body = {"ok": cfg.model_error is None, "device": "cuda" if cfg.gpu else "cpu",
                "busy": self.state.job_lock.locked(), "version": VERSION}
        if cfg.model_error:
            body["reason"] = cfg.model_error
        # absent where translating was never installed
        if not cfg.gpu and (cfg.models / translate_engine.SUBDIR).is_dir():
            body["translate"] = translate_status(cfg.models)
        self._json(200 if body["ok"] else 503, body)

    def do_HEAD(self):  # noqa: N802
        self.state.touch()
        if not self._authorized():
            return
        m = re.fullmatch(r"/audio/([0-9a-f]{64})", self.path)
        if not m:
            return self._json(400, {"reason": "bad audio hash"})
        f = self.state.cfg.cache / f"{m.group(1)}.flac"
        if f.is_file():
            os.utime(f)                    # recently used = last to be pruned
            self.send_response(200)
            self.send_header("Content-Length", str(f.stat().st_size))
            self.end_headers()
        else:
            self._json(404, {"reason": "not cached"})

    def do_POST(self):  # noqa: N802
        self.state.touch()
        try:
            # translating is for the processor of the web service's own machine only
            translate = self.path == "/translate" and not self.state.cfg.gpu
            if self.path != "/align" and not translate:
                return self._json(404, {"reason": "not found"})
            if not self._authorized():
                return
            self._translate() if translate else self._align()
        finally:
            self.state.touch()

    def _align(self):
        st, cfg = self.state, self.state.cfg
        if cfg.model_error:
            return self._json(503, {"reason": cfg.model_error}, close=True)
        # Take the job slot before reading 30 MB of audio that would only be thrown away.
        if not st.job_lock.acquire(blocking=False):
            return self._json(409, {"reason": "busy", "holder": "another alignment job"}, close=True)
        try:
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return self._json(400, {"reason": "Content-Length required"}, close=True)
            if length <= 0 or length > MAX_BODY:
                return self._json(413 if length > MAX_BODY else 400,
                                  {"reason": f"body must be 1..{MAX_BODY} bytes"}, close=True)
            body = self.rfile.read(length)
            if len(body) != length:
                return self._json(400, {"reason": "body shorter than Content-Length"}, close=True)
            try:
                fields = parse_multipart(self.headers.get("Content-Type", ""), body)
                if "meta" not in fields:
                    raise BadRequest("meta field missing")
                try:
                    meta = validate_meta(json.loads(fields["meta"]))
                except (ValueError, UnicodeDecodeError) as e:
                    raise BadRequest(f"meta: {e}") from e
                audio = self._store_audio(meta["audio_sha256"], fields.get("audio"))
            except BadRequest as e:
                log.warning("bad request refused: %s", e)
                return self._json(400, {"reason": str(e)}, close=True)
            except FileNotFoundError:
                return self._json(404, {"reason": "audio not cached; send it with the request"}, close=True)
            if meta["method"] in ("global", "transcribe"):
                # Before the claim: a broken model must not cost the GPU a stop of ga-llm.
                err = st.global_model_error(meta["refine"])
                if err:
                    return self._json(503, {"reason": err}, close=True)
            self._run(meta, audio)
        finally:
            st.job_lock.release()

    def _translate(self):
        st = self.state
        if not st.job_lock.acquire(blocking=False):
            return self._json(409, {"reason": "busy", "holder": "another job"}, close=True)
        try:
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return self._json(400, {"reason": "Content-Length required"}, close=True)
            if length <= 0 or length > MAX_TRANSLATE_BODY:
                return self._json(413 if length > MAX_TRANSLATE_BODY else 400,
                                  {"reason": f"body must be 1..{MAX_TRANSLATE_BODY} bytes"}, close=True)
            body = self.rfile.read(length)
            try:
                meta = validate_translate(json.loads(body))
            except (ValueError, UnicodeDecodeError, RecursionError) as e:
                # a JSON error says where, not what; BadRequest texts hold no subtitle text
                log.warning("bad translate request refused: %s", e)
                return self._json(400, {"reason": str(e)[:200]}, close=True)
            err = st.translate_model_error(translate_text.model_dirs(meta["source"], meta["target"]))
            if err:
                return self._json(503, {"code": err[0], "reason": err[1]}, close=True)
            self._run(meta, None)
        finally:
            st.job_lock.release()

    def _store_audio(self, sha: str, data: Optional[bytes]) -> Path:
        cache = self.state.cfg.cache
        dest = cache / f"{sha}.flac"            # the name is the validated hash, never a path from outside
        if data is None:
            if not dest.is_file():
                raise FileNotFoundError(dest.name)
            os.utime(dest)
            return dest
        if hashlib.sha256(data).hexdigest() != sha:
            raise BadRequest("audio does not match audio_sha256")
        if not data.startswith(b"fLaC"):
            raise BadRequest("audio is not FLAC")
        tmp = cache / f".{sha}.{os.getpid()}.part"
        tmp.write_bytes(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dest)
        prune_cache(cache, dest)
        return dest

    # ---- the job
    def _run(self, meta: dict, audio: Optional[Path]) -> None:
        cfg, job = self.state.cfg, meta["job_id"]
        claimed = lost = False
        waited = 0.0
        # A cue job that fails here is taken over by the CPU worker of the web service; a
        # transcription never is, so the journal must not say so.
        takes_over = cfg.gpu and meta["method"] != "transcribe"
        if cfg.gpu:
            t0 = time.monotonic()
            try:
                gpu_claim.claim(HOLDER, job, cfg.claim_timeout_s)
            except gpu_claim.GateBusy as e:
                log.warning("claim refused (409) job=%s holder=%s: %s", job, e.holder or e.pid, e)
                return self._json(409, {"reason": "gpu busy", "holder": e.holder or (f"pid {e.pid}" if e.pid else ""),
                                        "since": e.since}, close=True)
            except gpu_claim.GateError as e:
                log.error("claim failed job=%s: %s. Nothing was written%s.", job, e,
                          "; the CPU worker takes over" if takes_over else "")
                return self._json(503, {"reason": f"gpu claim failed: {e}"}, close=True)
            claimed, waited = True, time.monotonic() - t0
            log.info("claim granted job=%s after %.1f s", job, waited)

        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        workdir = Path(tempfile.mkdtemp(prefix="job-", dir=cfg.cache))
        proc = None
        stop = threading.Event()
        flags = {"limit": False, "lost": False, "gone": False}

        def kill(why: str) -> None:
            flags[why] = True
            if proc is not None:
                stop_child(proc)

        timer = threading.Timer(cfg.gpu_max_s if cfg.gpu else cfg.cpu_max_s, kill, args=("limit",))
        timer.daemon = True
        renewer = None
        final = None
        try:
            meta_file = workdir / "job.json"
            keys = TRANSLATE_KEYS if meta["method"] == "translate" else (
                "from_ms", "window_ms", "cues", "todo", "shift_ms", "jump_search_ms", "anchors", "method", "refine",
                "language", "hint")
            meta_file.write_text(json.dumps({k: meta[k] for k in keys if k in meta}))
            os.chmod(meta_file, 0o600)
            threads = min(cfg.threads, translate_engine.MAX_THREADS) if meta["method"] == "translate" else cfg.threads
            env = dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                       OMP_NUM_THREADS=str(threads))
            cmd = cfg.compute_cmd + ["--meta", str(meta_file)] + (["--audio", str(audio)] if audio else []) + [
                "--models", str(cfg.models), "--device", "cuda" if cfg.gpu else "cpu",
                "--threads", str(threads), "--parent-pid", str(os.getpid())]
            # Argument list, no shell: the job id and paths never pass through one.
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, env=env, text=True, bufsize=1)
            timer.start()
            if claimed:
                renewer = threading.Thread(target=self._renew_loop, args=(job, stop, kill, flags), daemon=True)
                renewer.start()
            final = self._pump(proc, job, flags)
        except BaseException as e:  # noqa: BLE001 - the stream must end with a line whatever happened
            log.exception("job=%s failed in the worker itself", job)
            final = {"done": False, "error": f"worker error: {type(e).__name__}: {e}"[:300], "retryable": True}
            if proc is not None:
                stop_child(proc)
        finally:
            timer.cancel()
            stop.set()
            if proc is not None:
                stop_child(proc)        # no-op when it already ended; guarantees "gone" before the release
                proc.stdout.close()
            if renewer is not None:
                renewer.join(15)
            shutil.rmtree(workdir, ignore_errors=True)
            if claimed and not flags["lost"]:
                try:
                    gpu_claim.release(HOLDER, job)
                    log.info("claim released job=%s", job)
                except gpu_claim.GateError as e:
                    log.error("release failed job=%s: %s. ga-gate ends the claim by itself after the lease (30 s).", job, e)
        if flags["limit"]:
            final = {"done": False, "error": "gpu time limit" if cfg.gpu else "cpu time limit", "retryable": True}
        elif flags["lost"]:
            final = {"done": False, "error": "gpu claim lost", "retryable": True}
        if final.get("done") is False:
            log.error("job=%s failed: %s. Nothing was written%s.", job, final.get("error"),
                      "; the CPU worker takes over" if takes_over else "")
        elif final.get("method") == "translate":
            log.info("job=%s done: method translate, %s -> %s, %s lines, %s sentences done again, model %s", job,
                     meta["source"], meta["target"], final.get("lines"), final.get("retried"), final.get("model"))
        elif final.get("method") == "transcribe":
            log.info("job=%s done: method transcribe, model %s, refine %s, transcript from cache: %s, %s words, "
                     "rtf %s, load %s s, peak rss %s MiB, device %s", job, final.get("model"),
                     str(final.get("refine")).lower(), "yes" if final.get("cached") else "no", final.get("words"),
                     final.get("rtf"), final.get("load_s"), final.get("peak_rss_mib"), final.get("device"))
        elif final.get("method") == "global":
            # One closing line per job, with no subtitle text and no transcript in it.
            log.info("job=%s done: %s cues, method global, model %s, refine %s%s, %s words, %s ok, %s unsure, "
                     "%s not found, rtf %s, load %s s, peak rss %s MiB, device %s", job, final.get("processed"),
                     final.get("model"), str(final.get("refine")).lower(), ", transcript from cache" if final.get("cached") else "",
                     final.get("words"), final.get("ok"), final.get("unsure"), final.get("not_found"),
                     final.get("rtf"), final.get("load_s"), final.get("peak_rss_mib"), final.get("device"))
            share = final.get("matched_share")
            if isinstance(share, (int, float)) and share < MIN_MATCHED_SHARE:
                log.warning("job=%s: transcript matches only %d%% of the cues; the subtitle probably does not "
                            "belong to this audio", job, round(100 * share))
            for t in final.get("loops") or []:
                log.warning("job=%s: whisper repeated one word more than %d times in a row at %d:%02d; "
                            "that stretch is not used as an anchor", job, align_global.LOOP_MIN_REPEATS, int(t) // 60, int(t) % 60)
        else:
            log.info("job=%s done: %s cues, rtf %s, load %s s, peak rss %s MiB, device %s, "
                     "%s jump searches (%s confirmed), %s model calls", job,
                     final.get("processed"), final.get("rtf"), final.get("load_s"),
                     final.get("peak_rss_mib"), final.get("device"),
                     final.get("jump_searches"), final.get("jumps_found"), final.get("model_calls"))
        if not flags["gone"]:
            self._line(final, flags)

    def _line(self, obj: dict, flags: dict) -> None:
        try:
            self.wfile.write(json.dumps(obj, separators=(",", ":")).encode() + b"\n")
            self.wfile.flush()
        except OSError:
            flags["gone"] = True

    def _pump(self, proc: subprocess.Popen, job: str, flags: dict) -> dict:
        """Forward the child's cue lines to the client until the child ends; return the last line."""
        last_done = None
        for raw in proc.stdout:
            try:
                msg = json.loads(raw)
            except ValueError:
                log.warning("job=%s: unreadable line from the compute process, ignored (%d bytes)", job, len(raw))
                continue
            if ("i" in msg and "status" in msg) or "transcript" in msg or "translated" in msg:
                self._line(msg, flags)
                if flags["gone"]:
                    # The client left (the web service gave up or restarted): nobody wants the rest.
                    log.warning("job=%s: client went away, stopping the compute process", job)
                    stop_child(proc)
                    break
            elif "progress" in msg:
                # global route: seconds of audio written out so far; the page shows it as a bar
                self._line({"progress": msg["progress"], "total": msg.get("total")}, flags)
                if flags["gone"]:
                    log.warning("job=%s: client went away, stopping the compute process", job)
                    stop_child(proc)
                    break
            elif msg.get("event") == "loaded":
                log.info("job=%s model loaded in %s s on %s, rss %s MiB", job, msg.get("load_s"),
                         msg.get("device"), msg.get("rss_mib"))
            elif "done" in msg:
                last_done = msg
        code = proc.wait()
        if last_done is not None and (last_done.get("done") or code != 0):
            return last_done
        if code != 0:
            return {"done": False, "error": f"compute process exited with code {code}", "retryable": True}
        return last_done or {"done": False, "error": "compute process ended without a result line", "retryable": True}

    def _renew_loop(self, job: str, stop: threading.Event, kill, flags: dict) -> None:
        failures = 0
        while not stop.wait(self.state.cfg.renew_every_s):
            try:
                gpu_claim.renew(HOLDER, job)
                failures = 0
            except gpu_claim.GateBusy as e:
                # A 409 on a renewal means the card is gone; releasing would be wrong.
                log.error("renewal refused job=%s (%s): the claim is lost, stopping the compute process", job, e)
                kill("lost")
                return
            except gpu_claim.GateError as e:
                failures += 1
                log.warning("renewal failed job=%s (%d in a row): %s", job, failures, e)
                if failures >= 2:
                    # The lease (30 s) is about to run out; better to stop than to keep computing without a claim.
                    log.error("job=%s: two renewals failed, stopping the compute process", job)
                    kill("lost")
                    return


# ------------------------------------------------------------------ servers

class _Mixin:
    daemon_threads = True
    block_on_close = False


class TcpServer(_Mixin, ThreadingHTTPServer):
    pass


class UnixServer(_Mixin, socketserver.ThreadingMixIn, HTTPServer):
    address_family = socket.AF_UNIX

    def __init__(self, handler, path: Optional[str] = None, fd: Optional[int] = None):
        super().__init__(path or "", handler, bind_and_activate=False)
        if fd is not None:
            self.socket.close()
            self.socket = socket.socket(fileno=fd)       # systemd already bound and listens
        else:
            if os.path.exists(path):
                os.unlink(path)
            old = os.umask(0o117)                         # socket mode 660: owner and group
            try:
                self.socket.bind(path)
            finally:
                os.umask(old)
            self.socket.listen(8)
        self.server_name, self.server_port = "unix", 0

    def server_bind(self):
        pass

    def server_activate(self):
        pass


def read_token(path: Path) -> str:
    """The token file must be private: a world-readable one is as good as none."""
    st = path.stat()
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise SystemExit(f"align_worker: {path} has mode {stat.S_IMODE(st.st_mode):o}; it must be 600")
    token = path.read_text().strip()
    if len(token) < 32:
        raise SystemExit(f"align_worker: the token in {path} is shorter than 32 characters")
    return token


def serve(cfg: Config, server, state: State, idle_exit: int) -> int:
    Handler.state = state
    server.RequestHandlerClass = Handler
    server.timeout = 5
    while True:
        server.handle_request()
        if idle_exit and not state.job_lock.locked() and time.monotonic() - state.last_activity > idle_exit:
            log.info("idle for %d s, stopping (socket activation starts me again)", idle_exit)
            return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gpu", action="store_true", help="compute on the GPU through ga-gate (the GPU machine)")
    ap.add_argument("--bind", default=os.environ.get("ALIGN_BIND"), help="HOST:PORT for TCP (needs --token-file)")
    ap.add_argument("--unix-socket", help="bind this Unix socket myself (tests, manual runs)")
    ap.add_argument("--token-file", default=os.environ.get("ALIGN_TOKEN_FILE"))
    ap.add_argument("--models", default=os.environ.get("ALIGN_MODELS"), required=not os.environ.get("ALIGN_MODELS"))
    ap.add_argument("--cache-dir", default=os.environ.get("CACHE_DIRECTORY") or os.environ.get("ALIGN_CACHE"))
    ap.add_argument("--threads", type=int, default=int(os.environ.get("OMP_NUM_THREADS", "8")))
    ap.add_argument("--idle-exit", type=int, default=0, help="stop after this many idle seconds (0 = never)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(levelname)s %(name)s %(message)s")

    if not args.cache_dir:
        raise SystemExit("align_worker: no cache directory (--cache-dir, ALIGN_CACHE or CACHE_DIRECTORY)")
    cache = Path(args.cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    os.chmod(cache, 0o700)
    cfg = Config(gpu=args.gpu, models=Path(args.models), cache=cache, threads=args.threads)

    # systemd passes a ready socket as fd 3 when LISTEN_PID is us.
    activated = os.environ.get("LISTEN_PID") == str(os.getpid()) and os.environ.get("LISTEN_FDS") == "1"
    if args.bind:
        host, _, port = args.bind.rpartition(":")
        if host in ("", "0.0.0.0", "::", "*") or not port.isdigit():
            raise SystemExit(f"align_worker: --bind {args.bind!r}: give one LAN address as HOST:PORT, not a wildcard")
        if not args.token_file:
            raise SystemExit("align_worker: TCP needs --token-file; there is no token-less network mode")
        cfg.token = read_token(Path(args.token_file))
        server = TcpServer((host, int(port)), Handler)
        where = f"tcp {host}:{port}"
    elif activated:
        server, where = UnixServer(Handler, fd=3), "systemd socket (fd 3)"
    elif args.unix_socket:
        server, where = UnixServer(Handler, path=args.unix_socket), f"unix {args.unix_socket}"
    else:
        raise SystemExit("align_worker: nothing to listen on: --bind, --unix-socket or socket activation")

    cfg.model_error = verify_models(cfg.models)
    if cfg.model_error:
        # Keep running: /healthz says why, so the page shows a reason and the CPU worker takes over.
        log.error("model check failed: %s. /align will answer 503 until this is fixed.", cfg.model_error)
    log.info("align worker %s on %s, device %s, models %s", VERSION, where, "cuda" if cfg.gpu else "cpu", cfg.models)
    return serve(cfg, server, State(cfg), args.idle_exit)


if __name__ == "__main__":
    sys.exit(main())
