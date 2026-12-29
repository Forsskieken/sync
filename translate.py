"""translate - a Dutch or English subtitle translated from another one, or from the audio.

The sources of a video in the order they are taken (sources), what the page may offer
(options), and the whole run (run): load the source, let the worker on this machine translate
its lines (translate_engine.py, on the processor), check the result and write "X.AUTO.nl.srt".
Nothing is written next to the video until every line is in and has passed the checks.

What was translated so far is kept in CACHE_DIR/translate/, so that a run that was stopped
goes on where it was. No web code: app.py has the routes. Log lines never hold subtitle text.
"""

import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

import align_job
import autosub
import lang
import mkv
import notify
import syncfiles
import textlang
import translate_models
import translate_text as tt
from paths import resolve_in_roots
from subs import find_srts, parse_srt, read_text

log = logging.getLogger("translate")

MODEL_KEY = "translate-model"
# A subtitle with less than a cue a minute over a long video only has the foreign lines.
MIN_CUES_PER_MIN, FEW_FROM_S = 1, 600
# More doubtful lines than this share and no file is written (blueprint; calibrated in step 8).
MAX_DOUBT_SHARE = 0.05
MAX_CHECK_TIMES = 20        # times shown on the page
MAX_ANSWER_CHARS = 1000     # per line: what comes back from the worker is input from outside
LATE_MS = 60_000            # a source that ends this much after the video is probably of another cut

_ROLE_LABEL = {"synced": "SYNCED", "original": "ondertitel", "auto": "AUTO uit geluid"}


@dataclass
class Source:
    id: str                         # "srt:<path>", "track:<id>" or "audio"
    kind: str                       # "srt" | "track" | "audio"
    role: str                       # "synced" | "original" | "auto" | "audio"
    lang: Optional[str]             # None: not recognised, or not known before it is heard
    sdh: bool = False
    path: Optional[Path] = None
    track_id: Optional[int] = None
    reason: Optional[str] = None    # why it cannot be used; None when it can
    late: bool = False

    @property
    def label(self) -> str:
        if self.kind == "audio":
            return "Geluid" + (f" · {lang.display(self.lang)}" if self.lang else "")
        name = lang.display(self.lang) if self.lang else "Taal onbekend"
        what = "ingebed" if self.kind == "track" and self.role == "original" else _ROLE_LABEL[self.role]
        return f"{name} · {what}" + (", SDH" if self.sdh else "")


def too_few(cues: int, duration_s: float) -> bool:
    return duration_s >= FEW_FROM_S and cues < MIN_CUES_PER_MIN * duration_s / 60


def _language(label: Optional[str], cues: List[dict]) -> Optional[str]:
    """The label, unless the text clearly says something else (or there is none)."""
    found = textlang.detect(c["text"] for c in cues)
    if label and textlang.agrees(label, found):
        return label
    return found or label


def _srt_source(video: Path, item: dict, duration_s: float, roots: List[Path]) -> Optional[Source]:
    role = item["role"]
    if role == syncfiles.SYNC or item["forced"] or syncfiles.is_translated(video, item["name"]):
        return None
    # never a file of an older release of the video
    if syncfiles.release_state(video, item["name"]) == "stale":
        return None
    path = Path(item["path"])
    real = resolve_in_roots(str(path), roots)
    if real is None or not real.is_file():
        return None
    try:
        cues = parse_srt(read_text(real), source=path.name)
    except OSError as e:
        log.warning("cannot read %s (%s); not offered as a source", path.name, e.strerror)
        return None
    language = _language(item["language"], cues)
    if language and language not in tt.SOURCES:
        return None
    source = Source(f"srt:{path}", "srt", role, language, item["hearing_impaired"], path=real)
    if too_few(len(cues), duration_s):
        source.reason = "te weinig regels"
    elif not cues:
        source.reason = "geen leesbare regels"
    elif not language:
        source.reason = "taal niet herkend"
    else:
        source.late = max(c["end"] for c in cues) > duration_s * 1000 + LATE_MS
    return source


def _track_source(video: Path, track: dict, duration_s: float, cache_dir: Path) -> Optional[Source]:
    # forced is only the foreign lines; a picture track (not editable) cannot be read
    if track["type"] != "subtitles" or track["forced"] or not track["editable"]:
        return None
    language = track["language"] if track["language"] != "und" else None
    role = "original"
    if syncfiles.is_own_track(track):
        key = syncfiles.key_of_track(track)
        try:
            if key and syncfiles.is_translated(video, syncfiles.synced_path(video, key).name):
                return None
        except syncfiles.SyncNameError:
            pass
        role = "synced"
    cues = None
    kept = mkv.cache_path(cache_dir, video, track["id"])
    if kept.is_file():          # taken out before: then the text can be looked at
        cues = parse_srt(read_text(kept), source=video.name)
        language = _language(language, cues)
    if language and language not in tt.SOURCES:
        return None
    source = Source(f"track:{track['id']}", "track", role, language, track["hearing_impaired"],
                    track_id=track["id"])
    count = len(cues) if cues is not None else track.get("cues")
    if count is not None and too_few(count, duration_s):
        source.reason = "te weinig regels"
    elif cues is not None and not language:
        source.reason = "taal niet herkend"
    return source


def sources(video: Path, duration_s: float, spoken: Optional[str], tracks: List[dict], cache_dir: Path,
            roots: List[Path], audio_problem: Optional[str], has_audio: bool = True) -> List[Source]:
    """Every source of this video, the best first. Written text goes before the audio; within
    it English, then the spoken language, then the others; within a language SYNCED, a loose
    file, an embedded track, and ordinary before SDH.

    spoken: the label of the first audio track as a code of ours, or None. audio_problem: why
    the GPU machine cannot write the audio out now."""
    found: List[Source] = []
    for item in find_srts(video, include_sub_dirs=True):
        source = _srt_source(video, item, duration_s, roots)
        if source:
            found.append(source)
    if video.suffix.lower() == ".mkv":          # text in an MP4 cannot be taken out
        found += filter(None, (_track_source(video, t, duration_s, cache_dir) for t in tracks))
    if has_audio:
        found.append(Source("audio", "audio", "audio", spoken if spoken in tt.SOURCES else None,
                            reason=audio_problem))

    def order(s: Source):
        tier = {"audio": 2, "auto": 1}.get(s.role, 0)
        if s.lang == "eng":
            language = 0
        elif s.lang == spoken:
            language = 1
        else:
            language = 2 + tt.SOURCES.index(s.lang) if s.lang else 99
        kind = 0 if s.role == "synced" else 1 if s.kind == "srt" else 2
        return tier, language, kind, s.sdh, s.id

    return sorted(found, key=order)


def usable_for(source: Source, target: str) -> bool:
    """Whether the automatic choice may take it."""
    return (source.reason is None and source.lang != target
            and (source.kind == "audio" or source.lang is not None))


def _checked_text_of(video: Path, target: str, tracks: List[dict]) -> bool:
    """Whether there is a SYNCED of the target language that does not come from AUTO: that
    one a person has checked, and a translation must not take its place."""
    for item in find_srts(video, include_sub_dirs=True):
        if (item["role"] == syncfiles.SYNCED and item["language"] == target and not item["forced"]
                and not syncfiles.is_from_auto(video, item["name"])):
            return True
    for track in tracks:
        if (track["type"] == "subtitles" and track["language"] == target and not track["forced"]
                and syncfiles.is_own_track(track)):
            try:
                name = syncfiles.synced_path(video, syncfiles.key_of_track(track)).name
            except syncfiles.SyncNameError:
                continue
            if not syncfiles.is_from_auto(video, name):
                return True
    return False


def auto_name(video: Path, target: str) -> Path:
    return syncfiles.auto_path(video, syncfiles.Key(target, False, False))


def state_of(video: Path, target: str, duration_s: float, tracks: List[dict]) -> dict:
    """What there already is in the target language: {"exists", "complete", "auto", "blocked"}.
    complete: a subtitle that is more than the foreign lines."""
    exists = complete = False
    for item in find_srts(video, include_sub_dirs=True):
        if item["language"] == target and not item["forced"] and item["role"] != syncfiles.SYNC:
            exists = True
            try:
                complete |= not too_few(len(parse_srt(read_text(Path(item["path"])), source=item["name"])), duration_s)
            except OSError:
                pass
    for track in tracks:
        if track["type"] == "subtitles" and track["language"] == target and not track["forced"]:
            exists = True
            complete |= track.get("cues") is None or not too_few(track["cues"], duration_s)
    try:
        auto = syncfiles.current(auto_name(video, target)).is_file()
    except syncfiles.SyncNameError:
        auto = False
    blocked = None
    if _checked_text_of(video, target, tracks):
        word = {"nld": "Nederlandse", "eng": "Engelse"}[target]
        blocked = f"Er is al een nagekeken {word} ondertitel"
    return {"exists": exists, "complete": complete, "auto": auto, "blocked": blocked}


def human_track(video: Path, language: str, tracks: List[dict]) -> bool:
    """A text track of this language that this tool did not make."""
    return any(t["type"] == "subtitles" and t["language"] == language and t["editable"]
               and not t["forced"] and not syncfiles.is_own_track(t) for t in tracks)


HUMAN_TRACK_TEXT = ("Er zit al een {} ondertitel in. De vertaling blijft als los bestand.")


def embed_refusal(video: Path, key: "syncfiles.Key", synced_name: str, tracks: List[dict]) -> Optional[str]:
    """Why a SYNCED may not go into the video: it comes from a translation and the video has
    a subtitle of that language made by people."""
    if not syncfiles.is_translated(video, synced_name) or not human_track(video, key.lang3, tracks):
        return None
    return HUMAN_TRACK_TEXT.format({"nld": "Nederlandse", "eng": "Engelse"}.get(key.lang3, lang.display(key.lang3)))


# ------------------------------------------------------------------ what was translated so far

def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def cache_key(lines: List[dict], source: str, target: str, names: List[str]) -> str:
    """Of the text and everything that changes the translation, not of the times."""
    # the models of this pair too: after a switch the lines of the old one are not taken over
    return _digest([tt.MODEL, tt.VERSION, translate_models.steps(source, target), source, target, [[x["text"], x["more"]] for x in lines], sorted(names)])


def load_cache(path: Path, times: str) -> Dict[int, str]:
    """The lines kept from an earlier run. Nothing after a run that succeeded on these very
    times: asking again then means "translate again"."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["done"] and data["times"] == times:
            return {}
        return {int(i): str(t) for i, t in data["lines"].items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        log.warning("translate: unreadable kept lines in %s (%s); translating again", path.name, type(e).__name__)
        return {}


def save_cache(path: Path, lines: Dict[int, str], times: str, done: bool) -> None:
    """Mode 600 (it is the text of the episode) and renamed into place. A failure only costs
    the next run some time."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{uuid.uuid4().hex[:12]}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"done": done, "times": times, "lines": lines}, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError as e:
        log.warning("translate: cannot keep the translated lines (%s); a run after this one starts over", e.strerror)


# ------------------------------------------------------------------ the worker

def _ask_worker(status: dict, place: "align_job.Place", body: dict, got: Dict[int, str],
                total: int, save: Callable[[], None], stop: threading.Event) -> None:
    wanted = set(body["todo"])
    before = len(got)

    def take(msg: dict) -> None:
        if stop.is_set():
            raise autosub.Stopped
        if "translated" not in msg:
            return
        chunk = msg["translated"]
        # counted while receiving: only what was asked for, once, and not endless
        if not isinstance(chunk, list) or len(chunk) > len(wanted):
            raise autosub.BadTranscript("geen lijst van gevraagde regels")
        for item in chunk:
            if not (isinstance(item, list) and len(item) == 2 and type(item[0]) is int and isinstance(item[1], str)
                    and item[0] in wanted and len(item[1]) <= MAX_ANSWER_CHARS):
                raise autosub.BadTranscript("een regel die niet gevraagd was, dubbel is of te lang")
            wanted.remove(item[0])
            got[item[0]] = tt.clean(item[1])
        save()
        status["percent"] = min(99, int(100 * (len(got) - before + (total - len(body["todo"]))) / max(1, total)))

    status["phase"] = "vertalen"
    final = align_job.translate(place, body, take)
    if stop.is_set():
        raise autosub.Stopped
    if not final.get("done"):
        error = str(final.get("error", ""))[:100]
        if error == "cpu time limit":
            raise autosub.Failed("Tijdslimiet bereikt. Tik opnieuw: wat vertaald is, blijft bewaard")
        raise autosub.Failed(f"het vertalen stopte ({error}); op {align_job.local_label()}: "
                             "journalctl -u subtitle-sync-align -n 30")


def _worker_reason(e: "align_job.PlaceFailed") -> str:
    here = align_job.local_label()
    if e.kind == "busy":
        return "De werker op deze machine is met een andere taak bezig. Probeer straks opnieuw"
    if e.kind == "old":
        return f"De werker op {here} kent vertalen nog niet; herstart subtitle-sync-align"
    if e.kind == "model_missing":
        return f"Het vertaalmodel is niet geïnstalleerd op {here}"
    if e.kind == "model_corrupt":
        log.error("translate: the model on %s is damaged (%s)", here, e.reason)
        notify.notify_once(MODEL_KEY, f"Vertalen staat uit: het model op {here} is beschadigd. Eerst: op {here} "
                                      "`journalctl -u subtitle-sync-align -n 20 --no-pager`")
        return f"Het vertaalmodel op {here} is beschadigd"
    return f"{here}: {e.reason}"


# ------------------------------------------------------------------ the run

@dataclass
class Job:
    video: Path
    target: str
    chosen: Optional[str]           # the id of the source the user picked, else None
    redo: bool
    sounds: bool
    duration_s: float
    spoken: Optional[str]
    cache_dir: Path
    roots: List[Path]
    flac: Path
    local: "align_job.Place"
    remote: Optional["align_job.Place"]
    remote_problem: Optional[str]
    cast: Callable[[Path], List[str]]           # role names from Jellyfin, [] when not known
    refresh: Callable[[Path, Path, List[dict]], bool]


def _cues_of_source(status: dict, job: Job, source: Source, stop: threading.Event) -> tuple:
    """(cues, language). Raises autosub.Failed with why this source cannot be used."""
    if source.kind == "audio":
        status.update(phase="wachten op " + align_job.remote_label(), place=align_job.REMOTE,
                      place_label=align_job.remote_label())
        # Without "language" the worker does what it always did (English), so that a video
        # marked as English works with a worker that was not upgraded yet.
        extra = None
        if job.spoken != "eng":
            extra = {"language": "auto"}
            if job.spoken in tt.SOURCES:
                extra["hint"] = job.spoken
        try:
            words, final = autosub.hear(status, job.remote, job.remote_problem, job.video, job.flac,
                                        job.duration_s, stop, extra)
        except align_job.PlaceFailed as e:
            if "language" in e.reason:
                raise autosub.Failed(f"De werker op {align_job.remote_label()} kent vertalen nog niet") from e
            raise autosub.Failed(autosub.failure(e, job.remote, job.video.name)) from e
        language = "eng" if extra is None else lang.normalize(str(final.get("language"))[:8])
        if language not in tt.SOURCES:
            raise autosub.Failed("de werker zegt niet welke taal er gesproken wordt")
        cues = autosub.build_cues(words, language)[0]
        if not cues:
            raise autosub.Failed("Geen verstaanbare spraak gevonden")
        return cues, language
    if source.kind == "track":
        dest = mkv.cache_path(job.cache_dir, job.video, source.track_id)
        if not dest.is_file():
            status["phase"] = "ondertitel uit de video halen"
            try:
                mkv.extract(job.video, source.track_id, dest)
            except mkv.MkvError as e:
                raise autosub.Failed(str(e)) from e
        path = dest
    else:
        path = source.path
    cues = parse_srt(read_text(path), source=path.name)
    if too_few(len(cues), job.duration_s):
        raise autosub.Failed("te weinig regels")
    language = _language(source.lang, cues)
    if language not in tt.SOURCES:
        raise autosub.Failed("taal niet herkend")
    return sorted(cues, key=lambda c: c["start"]), language


def _load(status: dict, job: Job, tracks: List[dict], stop: threading.Event) -> tuple:
    """(cues, language, source). The chosen source, or the first of the list that turns out
    to be usable; a choice of the user is never replaced by another."""
    audio_problem = job.remote_problem if job.remote is None else None
    found = sources(job.video, job.duration_s, job.spoken, tracks, job.cache_dir, job.roots, audio_problem)
    if job.chosen:
        candidates = [s for s in found if s.id == job.chosen]
        if not candidates:
            raise autosub.Failed("de gekozen bron is er niet meer")
    else:
        candidates = [s for s in found if usable_for(s, job.target)]
    why = "geen bruikbare bron" + (f" ({audio_problem})" if audio_problem else "")
    for source in candidates:
        status["source_label"] = source.label
        try:
            cues, language = _cues_of_source(status, job, source, stop)
            if language == job.target:
                raise autosub.Failed(f"de bron is al in het {lang.display(language)}")
            return cues, language, source
        except autosub.Failed as e:
            why = f"{source.label}: {e}"
            if job.chosen or source.kind == "audio":
                break
            log.info("translate: %s is not usable (%s), trying the next source", source.label, e)
    raise autosub.Failed(why)


def _clock(ms: int) -> str:
    s = ms // 1000
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def run(status: dict, job: Job, stop: threading.Event) -> None:
    """The whole run, in the background task. Fills `status` (state running -> done, failed or
    stopped) and never raises: every end is logged here and shown on the page."""
    t0 = time.monotonic()
    video, target = job.video, job.target
    autosub._mark_running(video, align_job.LOCAL, "translate")
    reason = None
    source_lang = "?"
    kept = total = 0
    try:
        tracks = mkv.identify(video)["tracks"] if video.suffix.lower() == ".mkv" else []
        cues, source_lang, source = _load(status, job, tracks, stop)
        status["source_label"] = source.label
        log.info("translate start: %s, %s -> %s, source %s, place %s", video.name, source_lang, target,
                 source.role, align_job.LOCAL)
        names = tt.cast_names(job.cast(video))
        lines = tt.prepare(cues, job.sounds, source_lang, names)
        if not lines:
            raise autosub.Failed("er blijft geen tekst over om te vertalen")
        total = len(lines)
        times = _digest([[c["start"], c["end"]] for c in cues])
        path = job.cache_dir / "translate" / f"{cache_key(lines, source_lang, target, names)}.json"
        got = {i: t for i, t in load_cache(path, times).items() if 0 <= i < total}
        kept = len(got)

        def save(done: bool = False) -> None:
            save_cache(path, got, times, done)

        # whole sentences only: a sentence is translated as one piece
        todo = [x["i"] for unit in tt.join_sentences(lines) if any(x["i"] not in got for x in unit) for x in unit]
        for i in todo:
            got.pop(i, None)
        if todo:
            status.update(place=align_job.LOCAL, place_label=align_job.local_label(), percent=0,
                          phase="wachten op de vertaler")
            body = {"job_id": status["id"], "source": source_lang, "target": target,
                    "lines": [{"i": x["i"], "text": x["text"], "more": x["more"]} for x in lines],
                    "todo": todo, "names": names}
            try:
                _ask_worker(status, job.local, body, got, total, save, stop)
            except align_job.PlaceFailed as e:
                raise autosub.Failed(_worker_reason(e)) from e
            finally:
                kept = len(got)
        notify.clear(MODEL_KEY)
        status.update(phase="controleren", percent=99)
        hard, check = tt.problems(lines, got, target, tt.find_names([x["text"] for x in lines], names, source_lang))
        if hard:
            raise autosub.Failed("Vertaling onvolledig: " + "; ".join(hard))
        if len(check) > MAX_DOUBT_SHARE * total:
            raise autosub.Failed(f"Te veel twijfel: {len(check)} van {total} regels")
        out = tt.assemble(lines, got, cues, target)
        wrong = syncfiles.cue_problem(out)
        if wrong:
            raise autosub.Failed(wrong)
        if stop.is_set():
            raise autosub.Stopped
        # again: a SYNCED may have been saved while this ran
        blocked = state_of(video, target, job.duration_s, tracks)["blocked"]
        if blocked:
            raise autosub.Failed(blocked)
        dest = auto_name(video, target)
        wrote = syncfiles.write(video, dest, out, create_only=not job.redo, roots=job.roots)
        if not job.redo and not wrote["created"]:
            raise autosub.Failed(f"{dest.name} bestaat al")
        syncfiles.note_release(video, dest.name)
        syncfiles.note_made(video, dest.name, {"how": "translation", "from": source_lang, "model": tt.MODEL})
        save(done=True)
        times_to_check = [_clock(cues[lines[i]["cue"]]["start"]) for i in check[:MAX_CHECK_TIMES]]
        log.info("translate done: %s, %d cues from %d lines, %d to check, %.0f s, model %s",
                 dest.name, len(out), total, len(check), time.monotonic() - t0, tt.MODEL)
        status.update(phase="Jellyfin bijwerken", file=dest.name, path=str(dest), cues=len(out),
                      check=times_to_check, check_total=len(check))
        status["jellyfin"] = job.refresh(video, dest, out)
        status["state"] = "done"
    except autosub.Stopped:
        log.info("translate stopped: %s, %s -> %s, on request. No file written, %d of %d lines kept.",
                 video.name, source_lang, target, kept, total)
        status["state"] = "stopped"
    except Exception as e:  # noqa: BLE001 - every end is reported
        reason = autosub.failure(e, job.remote, video.name)
    finally:
        if reason is not None:
            log.error("translate failed: %s, %s -> %s (%s). No file written, %d of %d lines kept. Tap the button "
                      "again on the page.", video.name, source_lang, target, reason, kept, total)
            status.update(state="failed", reason=reason)
        status["phase"] = None
        autosub._unmark()
