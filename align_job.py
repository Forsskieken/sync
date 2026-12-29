"""align_job - the web service's side of aligning: make the audio, choose where
to compute, stream the answers in, take over halfway when the GPU drops out.

Plain functions and one job dict (the same shape as the mkv jobs, so the page
polls it the same way); app.py wires them to the endpoints and to mkv's
one-task-at-a-time slot.

Where to compute (blueprint 2026-12-16): the GPU machine first, behind a 1 s
health check; anything wrong before or during the job sends the rest to the CPU
worker on this machine, once, without a loop. The page is told where and why.

The names shown to the user come from the environment (ALIGN_REMOTE_LABEL,
ALIGN_LOCAL_LABEL) so no machine name is built into the code.
"""

import hashlib
import json
import logging
import os
import statistics
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

import httpx

import align_rules
import align_shape
import notify

log = logging.getLogger("align")

# Same limits as the worker's validate_meta; a longer list is refused there.
MAX_ANCHORS = 2000
MAX_TEXT = 500                    # the worker refuses a longer cue text; the page still keeps the whole text
DEFAULT_JUMP_SEARCH_MS = 5 * 60 * 1000

REMOTE = "remote-gpu"
LOCAL = "local-cpu"


def remote_label() -> str:
    # Read per call, not at import: the environment of the service is final by
    # then, and tests can set it.
    return os.environ.get("ALIGN_REMOTE_LABEL", "").strip()[:40] or "GPU machine"


def local_label() -> str:
    return os.environ.get("ALIGN_LOCAL_LABEL", "").strip()[:40] or "this machine"


# Fault key for notify_once: a refused token stays refused until someone fixes it.
TOKEN_KEY = "align-token"


@dataclass
class Place:
    name: str                       # REMOTE or LOCAL
    base_url: str                   # "http://host:8092", or "http://worker" with uds
    token: Optional[str] = None
    uds: Optional[str] = None       # path of the Unix socket (the local CPU worker)
    read_timeout_s: float = 120.0   # longest silence between two answers


class PlaceFailed(Exception):
    """The place could not (finish) the job. `kind`: unreachable | busy | token |
    unavailable | dropped | failed; `reason` is what the page shows."""

    def __init__(self, kind: str, reason: str):
        self.kind, self.reason = kind, reason
        super().__init__(f"{kind}: {reason}")


def _client(place: Place, timeout: httpx.Timeout) -> httpx.Client:
    transport = httpx.HTTPTransport(uds=place.uds) if place.uds else None
    headers = {"Authorization": f"Bearer {place.token}"} if place.token else {}
    return httpx.Client(base_url=place.base_url, transport=transport, timeout=timeout, headers=headers)


# ------------------------------------------------------------------ audio

def prepare_flac(src: Path, dest: Path,
                 on_progress: Optional[Callable[[float], None]] = None) -> str:
    """16 kHz mono FLAC of the first audio track at `dest`; returns its sha256.

    With 5.1 the dialogue is almost always in the centre channel, and music and
    effects are mostly gone there; the measurement showed that matters more than
    the choice of model. Everything else is a plain downmix. FLAC is lossless
    and about a third of the size of wav, which is what has to cross the network.
    """
    if not dest.is_file():
        probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0",
                                "-show_entries", "stream=channels:format=duration", "-of", "json", str(src)],
                               capture_output=True, text=True, timeout=60)
        if probe.returncode != 0:
            raise RuntimeError(f"ffprobe failed on {src.name}: {probe.stderr.strip()[-200:]}")
        streams = json.loads(probe.stdout or "{}").get("streams") or []
        if not streams:
            raise RuntimeError(f"no audio track in {src.name}")
        channels = int(streams[0].get("channels") or 2)
        try:
            duration_s = float((json.loads(probe.stdout).get("format") or {}).get("duration") or 0)
        except ValueError:
            duration_s = 0.0
        mix = ["-af", "pan=mono|c0=FC"] if channels >= 6 else ["-ac", "1"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        # -progress pipe:1 gives "out_time_us=..." lines on stdout, so the page can show how far
        # the audio is (reading a whole episode over SMB takes a minute or more). stderr goes to a
        # temp file instead of a pipe: two pipes read one after the other can deadlock.
        cmd = ["ffmpeg", "-y", "-nostdin", "-v", "error", "-nostats", "-progress", "pipe:1",
               "-i", str(src), "-vn", "-sn", "-dn",
               "-map", "0:a:0", *mix, "-ar", "16000", "-c:a", "flac", "-f", "flac", str(tmp)]
        with tempfile.TemporaryFile(mode="w+") as err:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, text=True)
            assert proc.stdout is not None
            for line in proc.stdout:
                if on_progress and duration_s > 0 and line.startswith("out_time_us="):
                    try:
                        done_s = int(line.split("=", 1)[1]) / 1e6
                    except ValueError:  # ffmpeg writes "N/A" before the first packet
                        continue
                    on_progress(max(0.0, min(1.0, done_s / duration_s)))
            rc = proc.wait()
            err.seek(0)
            err_text = err.read()
        if rc != 0 or not tmp.is_file():
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"ffmpeg could not make the alignment audio: {err_text.strip()[-300:]}")
        tmp.replace(dest)
    h = hashlib.sha256()
    with dest.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------------ talking to a worker

def health(place: Place, timeout_s: float = 1.0, check_busy: bool = True) -> None:
    """Raises PlaceFailed unless the worker is there and usable. The 1 s limit is
    the whole point: a switched-off GPU machine must cost the page a second, not a minute."""
    try:
        with _client(place, httpx.Timeout(timeout_s)) as c:
            r = c.get("/healthz")
    except httpx.HTTPError as e:
        raise PlaceFailed("unreachable", f"onbereikbaar ({type(e).__name__})") from e
    if r.status_code != 200:
        try:
            why = r.json().get("reason", "")
        except ValueError:
            why = ""
        raise PlaceFailed("unavailable", f"niet bruikbaar: {why or 'HTTP ' + str(r.status_code)}")
    try:
        body = r.json()
    except ValueError:
        body = {}
    if check_busy and body.get("busy"):
        raise PlaceFailed("busy", "bezet met een andere uitlijning")


def stream_align(place: Place, meta: dict, flac: Path, on_result: Callable[[dict], None],
                 on_progress: Optional[Callable[[dict], None]] = None,
                 on_transcript: Optional[Callable[[list], None]] = None) -> dict:
    """POST /align and hand every cue line to `on_result` (and every {"progress": ...} line of
    the global route to `on_progress`, every {"transcript": ...} piece of a transcribe job to
    `on_transcript`). Returns the final line. An exception of a callback that is not a
    ValueError passes through, after the connection is closed: that is how a run is stopped.

    Raises PlaceFailed when the worker refuses before the first line (nothing
    computed) or the connection breaks midway ("dropped"; the lines that came
    in before that were already passed on).
    """
    timeout = httpx.Timeout(connect=3.0, read=place.read_timeout_s, write=120.0, pool=5.0)
    try:
        with _client(place, timeout) as c:
            have = c.head(f"/audio/{meta['audio_sha256']}")
            if have.status_code == 401:
                raise PlaceFailed("token", "token geweigerd")
            # meta always goes as a file part: with only `data=` httpx sends a
            # urlencoded body, which the worker refuses (it happened as soon as the
            # audio was already cached, i.e. on every second run of an episode).
            files = {"meta": (None, json.dumps(meta), "application/json")}
            if have.status_code != 200:
                files["audio"] = ("audio.flac", flac.open("rb"), "audio/flac")
            try:
                with c.stream("POST", "/align", files=files) as r:
                    if r.status_code != 200:
                        r.read()
                        raise _refusal(r)
                    final = None
                    for line in r.iter_lines():
                        if not line.strip():
                            continue
                        msg = json.loads(line)
                        if "done" in msg:
                            final = msg
                        elif "i" in msg:
                            on_result(msg)
                        elif "transcript" in msg and on_transcript is not None:
                            on_transcript(msg["transcript"])
                        elif "progress" in msg and on_progress is not None:
                            on_progress(msg)
            finally:
                if "audio" in files:
                    files["audio"][1].close()
    except (httpx.HTTPError, ValueError) as e:
        # ValueError: a line that is not JSON; the stream is not trustworthy any more.
        raise PlaceFailed("dropped", f"verbinding verbroken ({type(e).__name__})") from e
    return final or {"done": False, "error": "stream ended without a final line", "retryable": True}


def translate(place: Place, body: dict, on_message: Callable[[dict], None]) -> dict:
    """POST /translate and hand every line but the last to `on_message`; returns the last.
    An exception of the callback passes through after the connection is closed (Stop).
    PlaceFailed kinds beside those of stream_align: "model_missing", "model_corrupt", "old"."""
    timeout = httpx.Timeout(connect=3.0, read=place.read_timeout_s, write=120.0, pool=5.0)
    try:
        with _client(place, timeout) as c:
            with c.stream("POST", "/translate", json=body) as r:
                if r.status_code != 200:
                    r.read()
                    if r.status_code == 404:
                        raise PlaceFailed("old", "kent vertalen nog niet")
                    try:
                        code = r.json().get("code")
                    except (ValueError, AttributeError):
                        code = None
                    if code in ("model_missing", "model_corrupt"):
                        raise PlaceFailed(code, str(r.json().get("reason", ""))[:200])
                    raise _refusal(r)
                final = None
                for line in r.iter_lines():
                    if not line.strip():
                        continue
                    msg = json.loads(line)
                    if not isinstance(msg, dict):
                        raise ValueError("not an object")
                    if "done" in msg:
                        final = msg
                    else:
                        on_message(msg)
    except (httpx.HTTPError, ValueError) as e:
        raise PlaceFailed("dropped", f"verbinding verbroken ({type(e).__name__})") from e
    return final or {"done": False, "error": "stream ended without a final line"}


def _refusal(r: httpx.Response) -> PlaceFailed:
    try:
        body = r.json()
    except ValueError:
        body = {}
    reason = str(body.get("reason", ""))[:200]
    if r.status_code == 401:
        return PlaceFailed("token", "token geweigerd")
    if r.status_code == 409:
        holder = body.get("holder", "")
        if reason == "busy":
            return PlaceFailed("busy", "bezet met een andere uitlijning")
        return PlaceFailed("busy", f"GPU bezet: {holder}" if holder else "GPU bezet")
    return PlaceFailed("unavailable", reason or f"HTTP {r.status_code}")


# ------------------------------------------------------------------ the job

def _label(place: Place, fallback_reason: Optional[str]) -> str:
    if place.name == REMOTE:
        return remote_label()
    return f"{local_label()} ({fallback_reason})" if fallback_reason else local_label()


def execute(job: dict, *, src: Path, cues: List[dict], from_ms: int, window_ms: int, settings: dict,
            flac: Path, remote: Optional[Place], local: Place, remote_problem: Optional[str] = None) -> None:
    """Runs the whole job and fills `job`: place, place_label, reason, results
    ({position: result dict}), percent, state. Raises nothing the caller must
    handle apart from errors it wants to turn into state=error."""
    t0 = time.monotonic()
    job.update(phase="audio voorbereiden", total=len(cues), results={}, percent=0, place=None,
               place_label="", reason=None)
    def audio_progress(frac: float) -> None:
        job["percent"] = int(99 * frac)

    sha = prepare_flac(src, flac, audio_progress)
    job["percent"] = 0
    meta = {"job_id": job["id"][:32], "audio_sha256": sha, "from_ms": from_ms, "window_ms": window_ms,
            "jump_search_ms": int(settings.get("jump_search_ms", DEFAULT_JUMP_SEARCH_MS)),
            "cues": [{"i": n, "start": c["start"], "end": c["end"], "text": c["text"][:MAX_TEXT]} for n, c in enumerate(cues)]}
    method = settings.get("method", "window")
    job["method"] = job["method_used"] = method
    if method == "global":
        # Only sent for the global route: a worker that has not been upgraded refuses unknown meta fields.
        meta.update(method="global", refine=bool(settings.get("refine", True)))

    def take(msg: dict) -> None:
        job["results"][msg["i"]] = msg
        # The global route sends all cues at the end, after its progress lines: the bar then
        # stays where the transcription left it until the cues arrive.
        if not job.get("global_progress"):
            job["percent"] = min(99, int(100 * len(job["results"]) / max(1, len(cues))))

    def progress(msg: dict) -> None:
        total = msg.get("total") or 0
        job["global_progress"] = True
        job["phase"] = "hele aflevering wordt uitgeschreven"
        if total:
            job["percent"] = min(99, int(100 * float(msg["progress"]) / float(total)))

    finals = {}
    reason = remote_problem       # e.g. the token file is missing: the GPU machine is configured but unusable
    if remote is not None:
        job.update(phase=f"rekenen op {remote_label()}", place=REMOTE, place_label=_label(remote, None))
        log.info("align start: %s, %d cues, place %s", src.name, len(cues), REMOTE)
        try:
            health(remote)
            final = stream_align(remote, meta, flac, take, progress)
            finals[REMOTE] = final
            if final.get("done"):
                notify.clear(TOKEN_KEY)
            else:
                raise PlaceFailed("failed", _final_reason(final))
        except PlaceFailed as e:
            reason = _fallback_reason(e)
            log.warning("align: %s did not finish (%s); %s takes over %d of %d cues. reason=%s",
                        REMOTE, e, local_label(), len(cues) - len(job["results"]), len(cues), reason)
            if meta.get("method") == "global":
                # Any GPU failure (busy, unreachable, token, time limit, crash): a global
                # transcript on the CPU takes far too long, so the CPU takes the per-cue
                # window route instead (decided 2026-12-19: global default, window fallback).
                log.warning("align: global route did not finish on gpu; local cpu takes over with the window method")
                meta = {k: v for k, v in meta.items() if k not in ("method", "refine")}
                job["global_progress"] = False
                job["method_used"] = "window"
            if e.kind == "token":
                _tell_token_refused()
    else:
        log.info("align start: %s, %d cues, place %s (%s)", src.name, len(cues), LOCAL,
                 remote_problem or "no remote worker configured")
        if meta.get("method") == "global":
            # No GPU at all: same fallback as above, the window route on the CPU.
            meta = {k: v for k, v in meta.items() if k not in ("method", "refine")}
            job["method_used"] = "window"

    # A cue the GPU answered with status "fout" (a compute error on that one cue,
    # not "not found in the audio") is not done: the CPU gets it again. Other
    # statuses are real answers, even when the answer is "unsure".
    pending = [n for n in range(len(cues)) if n not in job["results"] or job["results"][n].get("status") == "fout"]
    if pending:
        if reason is None and remote is not None:
            reason = f"{len(pending)} regels mislukten op {remote_label()}"
        job.update(place=LOCAL, place_label=_label(local, reason), reason=reason,
                   phase=f"rekenen op {local_label()}")
        meta_local = dict(meta)
        if job["results"]:
            # Cues already done stay as they are; the CPU only does the rest but
            # still gets all cues as context, and what the first place learned: one
            # anchor (nominal start, offset) per good cue. A single median would be
            # wrong for every stretch once the subtitle jumped or drifted.
            meta_local["todo"] = pending
            meta_local["anchors"] = _anchors(cues, job["results"])
        try:
            # The first request starts the socket-activated worker, which checks
            # its model files (about 1 GB of sha256) before it answers: be patient.
            health(local, timeout_s=90.0, check_busy=False)
            final = stream_align(local, meta_local, flac, take, progress)
        except PlaceFailed as e:
            log.error("align: local CPU worker failed (%s) after %d of %d cues. Nothing was written. "
                      "Check: journalctl -u subtitle-sync-align -n 50 --no-pager on %s", e,
                      len(job["results"]), len(cues), local_label())
            raise RuntimeError(f"Lokaal rekenproces ({local_label()}) onbereikbaar of mislukt: {e.reason}. "
                               f"Op {local_label()}: journalctl -u subtitle-sync-align -n 50") from e
        finals[LOCAL] = final
        if not final.get("done"):
            log.error("align: local CPU worker reported %s after %d of %d cues. Nothing was written.",
                      final.get("error"), len(job["results"]), len(cues))
            raise RuntimeError(f"rekenproces stopte: {final.get('error')}. "
                               f"Op {local_label()}: journalctl -u subtitle-sync-align -n 50")

    applied = align_rules.apply(cues, job["results"], settings)
    moved = sum(1 for a in applied if a["state"] in ("verschoven", "ingekort"))
    notspoken = sum(1 for a in applied if a["state"] == "niet_gesproken")
    estimated = sum(1 for a in applied if a["state"] == "geschat")
    # A guessed cue has no result of its own: for "does this subtitle belong to the audio" it counts as unsure.
    unsure = sum(1 for a in applied if a["state"] in ("onzeker", "conflict", "geschat"))
    searches = sum(f.get("jump_searches") or 0 for f in finals.values())
    jumps = sum(f.get("jumps_found") or 0 for f in finals.values())
    shifts = [a["shift"] for a in applied if a["state"] in ("verschoven", "ingekort")]
    median = statistics.median(shifts) / 1000 if shifts else 0.0
    used = job["method_used"]
    log.info("aligned: %d moved (%d of them estimated from neighbours), %d not spoken, %d unsure, "
             "median shift %+.1f s, %.0f s, device %s, method %s",
             moved + estimated, estimated, notspoken, unsure, median, time.monotonic() - t0, job["place"] or LOCAL, used)
    _describe_shape(job, cues)
    if len(cues) and unsure > 0.3 * len(cues) and used == "global":
        log.warning("align: more than 30%% of the cues (%d of %d) are unsure; the subtitle probably does not "
                    "belong to this audio", unsure, len(cues))
    elif len(cues) and unsure > 0.3 * len(cues):
        log.warning("align: more than 30%% of the cues (%d of %d) are unsure; the subtitle may not belong "
                    "to this audio or may drift more than the search window (%d jump searches, %d confirmed)",
                    unsure, len(cues), searches, jumps)
    job["finals"] = finals


def _anchors(cues: List[dict], results: dict) -> List[list]:
    """[nominal start, spoken - nominal] of every good cue, in time order, thinned to
    at most MAX_ANCHORS by taking every n-th (a worker refuses more)."""
    pts = sorted([cues[n]["start"], r["spoken_start"] - cues[n]["start"]]
                 for n, r in results.items() if r.get("status") == "ok" and r.get("spoken_start") is not None)
    step = -(-len(pts) // MAX_ANCHORS) or 1
    return pts[::step]


def _describe_shape(job: dict, cues: List[dict]) -> None:
    """job["shape"]: jumps and the frame-rate proposal, from the good cues of all places."""
    points = [(cues[n]["start"], r["spoken_start"] - cues[n]["start"]) for n, r in job["results"].items()
              if r.get("status") == "ok" and r.get("spoken_start") is not None]
    shape = align_shape.shape_of(points)
    job["shape"] = shape
    if shape["chaotic"]:
        log.info("shape: the good cues do not form consistent stretches (%d cues); the subtitle probably does "
                 "not belong to this audio, no jumps or frame rate reported", len(points))
        return
    jumps = ", ".join(f"{_mmss(j['at_ms'])} ({j['delta_ms'] / 1000:+.1f} s)" for j in shape["jumps"])
    head = f"shape: {len(shape['segments'])} segments" + (f", jumps at {jumps}" if jumps else "")
    if shape["rate"] is None:
        tail = "rate not estimated (too few good cues)"
    elif shape["fps_from"]:
        tail = (f"rate {shape['rate']:.5f} over {shape['rate_cues']} cues -> fps "
                f"{shape['fps_from']:g} -> {shape['fps_to']:g} suggested")
    elif not shape["rate_reliable"]:
        tail = f"rate {shape['rate']:.5f} over {shape['rate_cues']} cues is not steady, no conversion"
    else:
        tail = f"rate {shape['rate']:.5f}, no conversion"
    log.info("%s; %s", head, tail)


def _mmss(ms: int) -> str:
    s = int(ms) // 1000
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _final_reason(final: dict) -> str:
    err = str(final.get("error", "onbekende fout"))
    return {"gpu time limit": "GPU-tijdslimiet (10 min) bereikt",
            "gpu claim lost": "GPU-claim kwijtgeraakt"}.get(err, err[:200])


def _fallback_reason(e: PlaceFailed) -> str:
    return {"unreachable": f"{remote_label()} onbereikbaar", "token": "token geweigerd",
            "dropped": f"{remote_label()} viel weg"}.get(e.kind, e.reason)


def _tell_token_refused(then: str = "; computing locally instead") -> None:
    log.error("%s refused the token of this machine%s", remote_label(), then)
    notify.notify_once(TOKEN_KEY, f"{remote_label()} weigert het token van {local_label()}. Eerst: vergelijk "
                                  f"het tokenbestand op {local_label()} (ALIGN_REMOTE_TOKEN_FILE) met het "
                                  f"tokenbestand van de uitlijndienst op {remote_label()} (--token-file).")
