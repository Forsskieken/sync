#!/usr/bin/env python3
"""pending - the queue that puts SYNCED into the MKV, once nobody is playing the video.

Only a tap on "Inbedden" puts something in it (saving does not). Such an item is marked
"now": it does not sit out the grace time, since the tap already stopped the playback and the
user is waiting. Items without the mark (from before there was a button) wait as they did.
This module never stops a player: that is done once, by the request of that tap, so that a
restart or a retry can never stop anything.

A video that is no MKV becomes one: from then on the item is about the new file, under the
same id, with the old path in renamed_from.

One item per video and subtitle key, as a JSON file under $STATE_DIRECTORY/pending/ (not
under CACHE_DIR: that one is emptied every night). No cues in it: the SYNCED file next to
the video is the content. synced_path is always its visible name; after a checked embedding
the file is renamed to the hidden one (syncfiles.current finds either).

    waiting -> running -> done
                       -> failed     (not retried; one message)
    waiting -> cancelled             (by the user, or SYNCED removed by hand)

The same thread hides AUTO from Jellyfin once SYNCED was saved from it (hide_auto_later).

One daemon thread does the work. Everything that changes an item goes through _lock, because
a save (request thread) can arrive while the worker is busy with the same item.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import List, Optional

import inuse
import lang
import mkv
import notify
import player
import syncfiles
import translate
from paths import allowed_roots, resolve_in_roots
from subs import parse_srt, read_text

log = logging.getLogger("pending")

WAITING, RUNNING, DONE, FAILED, CANCELLED = "waiting", "running", "done", "failed", "cancelled"
_STATES = (WAITING, RUNNING, DONE, FAILED, CANCELLED)
_OPEN = (WAITING, RUNNING)

ID_RE = re.compile(r"^[0-9a-f]{16}$")
_KEY_RE = re.compile(r"^([a-z]{3})\|([01])\|([01])$")
_MAX_ATTEMPTS = 3               # for errors nobody foresaw
_KEEP_S = 14 * 86400            # a finished item whose SYNCED is gone is forgotten after this
_IDLE_WAIT_S = 3600             # nothing open: only the housekeeping needs a round
_SETTLE_S = 5                   # "now" items: a player that stopped a moment ago may still have the file open
_NOW_WAIT_S = 3                 # and the user is watching the page, so look often
_RUNNING_WAIT_S = 2             # a mux takes seconds; do not leave "done" lying for half a minute
_RENOTIFY_S = 3600              # Home Assistant was down when a failure had to be reported
_MAX_DISK_WAIT_S = 900          # state folder unwritable: soon enough to resume, quiet in the journal
_HIDE_AFTER_S = 10              # the page has Jellyfin re-read the item right after a save; do not shift its list then
MISSING = "missing"             # waiting_reason: the folder of the video is out of reach

_lock = threading.RLock()
_wake = threading.Event()
_thread: Optional[threading.Thread] = None
_auto_played: set = set()       # notes of hide_auto_later whose video was being played in the last round
_started: dict = {}             # item id -> what its mux job is, in case that cannot be written
_disk_failures, _disk_reported = 0, False
_cfg = {"cache_dir": None, "roots": None, "jellyfin": None, "player": None}
clock = time.time               # tests replace it


def _env_number(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
        if not 0 <= value <= 1e6:
            raise ValueError
    except ValueError:
        log.warning("%s=%r is not a usable number, using %g", name, raw[:20], default)
        return default
    return value


def grace_s() -> float:
    return _env_number("PENDING_GRACE_S", 120)


def check_s() -> float:
    return max(1.0, _env_number("PENDING_CHECK_S", 30))


def stuck_h() -> float:
    return _env_number("PENDING_STUCK_H", 24)


def configure(cache_dir: Path, roots: Optional[List[Path]] = None, jellyfin=None, player_config=None) -> None:
    """jellyfin and player_config are a player.Jellyfin and player.Config; without them the
    server is not told about a finished embedding (it finds it at its next scan)."""
    _cfg.update(cache_dir=Path(cache_dir), roots=roots, jellyfin=jellyfin, player=player_config)


# ---------------------------------------------------------------- storage

def _private_dir(d: Path) -> Path:
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def _dir() -> Path:
    return _private_dir(notify.state_dir() / "pending")


def _work_dir(item_id: str) -> Path:
    return _dir() / "work" / item_id


def _private_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _save(item: dict) -> None:
    item["updated"] = clock()
    _private_write(_dir() / f"{item['id']}.json", json.dumps(item).encode("utf-8"))


def _valid(item, item_id: str) -> bool:
    return (isinstance(item, dict) and item.get("id") == item_id and item.get("state") in _STATES
            and all(isinstance(item.get(k), str) for k in ("video", "key", "synced_path", "name"))
            # "" only for the stand-in of a damaged item (_quarantine), which nothing acts on
            and bool(_KEY_RE.match(item["key"]) or (item["key"] == "" and item["state"] == FAILED)))


def _complete(item: dict) -> dict:
    """Fields that are missing or of the wrong kind (a file of an older version, or edited by
    hand) get their default, so that nothing further on trips over them."""
    base = _fresh(item["id"], item["video"], item["key"], item["synced_path"], None)
    for field in ("created", "updated", "waiting_since", "attempts"):
        if not isinstance(item.get(field), (int, float)):
            item.pop(field, None)
    for field in ("free_since", "started", "finished"):
        if not isinstance(item.get(field), (int, float, type(None))):
            item.pop(field, None)
    if not isinstance(item.get("renamed_from"), (str, type(None))):
        item.pop("renamed_from")
    for field in ("now", "stop_failed"):
        if not isinstance(item.get(field), bool):
            item.pop(field, None)
    tv = item.get("tv")
    if not (isinstance(tv, list) and all(isinstance(s, str) and player.ID_RE.match(s) for s in tv)):
        item.pop("tv", None)
    return {**base, **item}


def _load(item_id: str) -> Optional[dict]:
    """None when there is no such item. OSError when it cannot be read right now: that says
    nothing about its contents, so it is left alone."""
    path = _dir() / f"{item_id}.json"
    try:
        item = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except ValueError as e:
        return _quarantine(path, item_id, type(e).__name__)
    if _valid(item, item_id):
        return _complete(item)
    return _quarantine(path, item_id, "unexpected contents")


def _load_all() -> List[dict]:
    """Every item that can be read now."""
    out = []
    for iid in _ids():
        try:
            item = _load(iid)
        except OSError as e:
            log.warning("pending %s: cannot read it now (%s)", iid[:8], e)
            continue
        if item:
            out.append(item)
    return out


def _quarantine(path: Path, item_id: str, why: str) -> dict:
    """A damaged item is put aside and nothing in it is acted on."""
    bad = path.with_suffix(".bad")
    log.error("pending %s: %s is not a valid queue item (%s); moved to %s, nothing is embedded. "
              "Open the episode on the page and tap Inbedden again.", item_id[:8], path.name, why, bad.name)
    try:
        os.replace(path, bad)
    except OSError as e:
        log.error("pending %s: cannot move %s aside: %s", item_id[:8], path.name, e)
    stub = _fresh(item_id, "", "", "", None)
    stub.update(state=FAILED, name=item_id, error="het wachtrijbestand was beschadigd", finished=clock())
    _save(stub)
    return stub


def _ids() -> List[str]:
    return sorted(p.stem for p in _dir().glob("*.json") if ID_RE.match(p.stem))


def _fresh(item_id: str, video: str, key: str, synced_path: str, sha256: Optional[str]) -> dict:
    now = clock()
    return {"id": item_id, "video": video, "key": key, "synced_path": synced_path, "sha256": sha256,
            "embedded_sha256": None, "embedding_sha256": None, "tried_save": None, "ass_ok": False, "state": WAITING,
            "created": now, "updated": now, "waiting_since": now, "waiting_for": None,
            "waiting_reason": None, "seen_playing": False, "free_since": None, "attempts": 0,
            "job": None, "started": None, "error": None, "name": Path(video).stem, "track_name": None,
            "replaced": None, "verified": None, "finished": None, "notified": None,
            "now": False, "stop_failed": False, "tv": [], "renamed_from": None}


# ---------------------------------------------------------------- the outside

def _as_mkv(video: Path) -> Path:
    """What the video is called once it is an MKV."""
    return video if video.suffix.lower() == ".mkv" else video.with_suffix(".mkv")


def item_id(video, key: str) -> str:
    """The same for a video and for the MKV it is converted to: the item outlives the change."""
    return hashlib.sha1(f"{_as_mkv(Path(os.path.realpath(video)))}\0{key}".encode("utf-8", "surrogateescape")).hexdigest()[:16]


def track_name(old_name: Optional[str], lang3: str) -> str:
    """What the embedded track will be called, so that the messages can name it beforehand."""
    return syncfiles.own_track_name(old_name or lang.display(lang3))


def enqueue(video: Path, key: str, synced_path: Path, sha256: str, ass_ok: bool = False,
            now: bool = False, name_of_track: Optional[str] = None) -> dict:
    """Puts SYNCED in the queue, or tells the item there is that it has changed. ass_ok: the
    user confirmed that the styling of an ASS/SSA track may be lost. now: asked for with the
    button, so no grace time (also for an item that was already waiting)."""
    iid = item_id(video, key)
    with _lock:
        item = _load(iid)
        if item is None or item["state"] not in _OPEN:
            previous = item["embedded_sha256"] if item else None
            item = _fresh(iid, os.path.realpath(video), key, str(synced_path), sha256)
            item["embedded_sha256"] = previous
        # seen_playing and free_since of an open item stay: playback goes on whether or
        # not the user saves again. A running item only learns the new content; the worker
        # sees the difference after the mux.
        item.update(sha256=sha256, synced_path=str(synced_path), ass_ok=item["ass_ok"] or ass_ok)
        if item["state"] == WAITING:
            item["video"] = os.path.realpath(video)     # the user may have put another one there
        if now:
            # free_since again from scratch: it may be from before the playback that is about
            # to be stopped.
            item.update(now=True, stop_failed=False, free_since=None, track_name=name_of_track)
        _save(item)
    # saved again: a failure of this new attempt is news again
    for flag in (f"embed-{iid[:8]}", f"embed-gone-{iid[:8]}"):
        notify.clear(flag)
    _wake.set()
    return item


def stopped(iid: str, ok: bool, tv: List[str]) -> None:
    """What came of stopping the players: tv are the sessions that were stopped and can show a
    message. Kept in the item, so that "done" reaches them after a restart too."""
    with _lock:
        item = _load(iid)
        if item is None or item["state"] not in _OPEN:
            return
        item.update(stop_failed=not ok, tv=tv)
        _save(item)
    _wake.set()


def list_items(since_hours: float = 24) -> List[dict]:
    """Open items and those that ended recently, oldest first."""
    now, out = clock(), []
    with _lock:
        for item in _load_all():
            if item["state"] not in _OPEN and now - (item["finished"] or 0) > since_hours * 3600:
                continue
            eta = None
            if (item["state"] == WAITING and item["free_since"] is not None and item["seen_playing"]
                    and not item["now"]):
                eta = max(0, round(grace_s() - (now - item["free_since"])))
            # age_s: the page shows "done" for a few seconds only, and its own clock may differ
            age = None if item["finished"] is None else max(0, round(now - item["finished"]))
            out.append({**{k: item[k] for k in ("id", "video", "key", "name", "state", "error", "track_name",
                                                "replaced", "verified", "finished", "waiting_for",
                                                "waiting_reason", "job", "created", "now", "stop_failed", "renamed_from")},
                        "eta_s": eta, "age_s": age})
    return sorted(out, key=lambda i: i["created"])


def status_for(video: Path, key: str, synced_sha: Optional[str]) -> Optional[dict]:
    """{"status": "in_mkv"|"waiting"|"running"|"failed"|"cancelled", "error"} for the
    SYNCED file as it is now, or None when the queue knows nothing about it."""
    with _lock:
        item = _load(item_id(video, key))
    # The id is shared by X.mp4 and X.mkv, and both may be there.
    if item is None or (item["video"] and item["video"] != os.path.realpath(video)):
        return None
    if item["state"] == DONE:
        if synced_sha and item["embedded_sha256"] == synced_sha:
            return {"status": "in_mkv", "error": None}
        return None             # changed after it was embedded and not queued again
    if item["state"] in (FAILED, CANCELLED) and item["sha256"] and synced_sha and item["sha256"] != synced_sha:
        return None             # that was about an earlier save
    return {"status": item["state"], "error": item["error"]}


def cancel(iid: str) -> bool:
    """Only an item that is waiting; SYNCED stays next to the video."""
    with _lock:
        item = _load(iid)
        if item is None or item["state"] != WAITING:
            return False
        item.update(state=CANCELLED, finished=clock(), error="niet inbedden gekozen")
        _save(item)
    log.info("pending %s: cancelled from the page, SYNCED stays next to the video", iid[:8])
    return True


# ---------------------------------------------------------------- the work

def _short(text, limit: int = 200) -> str:
    return " ".join(str(text).split())[:limit]


def _here() -> str:
    return os.environ.get("ALIGN_LOCAL_LABEL", "").strip()[:40] or "this machine"


TV_STARTED = "De ondertitel wordt in de aflevering geplaatst. Kies straks de versie '{}'."
_TV_DONE = "Klaar. Start de aflevering opnieuw en kies '{}'."
# Jellyfin did not show the new track yet: do not promise that it can be chosen already.
_TV_DONE_UNSEEN = "Klaar. Jellyfin toont '{}' mogelijk pas na een scan van de bibliotheek."
_TV_FAILED = "De ondertitel kon niet geplaatst worden; de aflevering is ongewijzigd."


def _tell(iid: str, text: str) -> None:
    """One last message to the sessions that were stopped for this item."""
    with _lock:
        item = _load(iid)
        if item is None or not item["tv"]:
            return
        sessions = item["tv"]
        item["tv"] = []
        _save(item)
    jf = _cfg["jellyfin"]
    if jf is None:
        return
    try:
        asyncio.run(player.show_message(jf, sessions, text))
    except Exception as e:  # noqa: BLE001 - a message must never change the outcome of the work
        log.warning("pending %s: message to the player not shown (%s)", iid[:8], type(e).__name__)


def _report(item: dict) -> None:
    video = Path(item["video"])
    log_hint = f"op {_here()} `journalctl -u subtitle-sync -g {item['id'][:8]} --no-pager`"
    if item.get("catastrophic"):
        key = f"embed-gone-{item['id'][:8]}"
        text = (f"DRINGEND: {video.name} staat niet meer in {video.parent.name}; het inbedden is halverwege "
                f"mislukt. Het origineel staat daar als .{video.name}.syncold, de nieuwe versie als "
                f".{video.name}.syncpart. Niets is gewist en er volgt geen nieuwe poging. Eerst: .syncold "
                f"terug hernoemen naar {video.name}; {log_hint}.")
    else:
        key = f"embed-{item['id'][:8]}"
        text = (f"Ondertitel van {item['name']} staat als SYNCED naast de video en werkt op de tv, maar kon "
                f"niet in de MKV: {_short(item['error'])}. Eerst: {log_hint}.")
    sent = notify.notify_once(key, text)
    with _lock:
        current = _load(item["id"])
        if current and current["state"] == FAILED:
            # True: delivered (now or before). Else the time of the attempt, to try again later.
            current["notified"] = True if sent or notify.is_reported(key) else clock()
            _save(current)


def _fail(iid: str, reason: str, catastrophic: bool = False) -> None:
    """The end of an item. Except when the user saved again since this attempt started: the
    failure was of the old content, so the new one gets its own attempts."""
    with _lock:
        item = _load(iid)
        if item is None or item["state"] not in _OPEN:
            return              # cancelled or ended meanwhile
        # 6: only for a failed attempt. Failing before one (in _wait) would start over for
        # ever, without a message.
        newer = bool(not catastrophic and item["state"] == RUNNING and item["tried_save"]
                     and item["sha256"] != item["tried_save"])
        if newer:
            item.update(state=WAITING, job=None, embedding_sha256=None, attempts=0, waiting_since=clock())
        else:
            item.update(state=FAILED, error=_short(reason, 500), finished=clock(), job=None, notified=None,
                        catastrophic=catastrophic)
        _save(item)
    if newer:
        log.warning("pending %s: embedding failed (%s), but it was saved again meanwhile; trying the new "
                    "version", iid[:8], _short(reason, 500))
        return
    outcome = ("THE VIDEO IS NOT IN ITS PLACE, see the .syncold and .syncpart files next to it"
               if catastrophic else
               "the MKV is untouched, SYNCED stays next to the video. Open the episode on the page and tap Inbedden again")
    log.error("pending %s: embedding %s failed (%s); %s; nothing retried.",
              iid[:8], Path(item["synced_path"]).name, _short(reason, 500), outcome)
    shutil.rmtree(_work_dir(iid), ignore_errors=True)
    if not catastrophic:        # "unchanged" would not be true then
        _tell(iid, _TV_FAILED)
    _report(item)


def _update(iid: str, **fields) -> dict:
    with _lock:
        item = _load(iid)
        item.update(fields)
        _save(item)
    return item


def _back_to_waiting(iid: str, **fields) -> None:
    _update(iid, state=WAITING, job=None, **fields)


def _cues_of(path: Path) -> list:
    cues = parse_srt(read_text(path), source=str(path))
    problem = syncfiles.cue_problem(cues)
    if problem:
        raise mkv.MkvError(f"{path.name}: {problem}")
    return cues


def _unreachable(video: Path) -> Optional[str]:
    """Why the folder of the video says nothing about the video right now: it is gone, cannot
    be read, or is empty (a mountpoint without its share). None when it can be trusted."""
    try:
        with os.scandir(video.parent) as entries:
            return None if next(entries, None) else "the folder is empty (share not mounted?)"
    except OSError as e:
        return f"the folder cannot be read ({e.strerror or e})"


def _wait_for_share(item: dict) -> bool:
    """True when the folder is out of reach: wait, without counting an attempt."""
    why = _unreachable(Path(item["video"]))
    if why is None:
        return False
    # Loaded again: looking at a share can take long, and a cancel may have come in.
    with _lock:
        current = _load(item["id"])
        if current is None or current["state"] != item["state"]:
            return True
        if current["waiting_reason"] != MISSING:
            log.warning("pending %s: waiting, %s: %s", item["id"][:8], why, Path(item["video"]).parent)
        _update(item["id"], state=WAITING, job=None, free_since=None, waiting_reason=MISSING, waiting_for=None)
    return True


def _wait(item: dict) -> None:
    iid = item["id"]
    if _wait_for_share(item):
        return
    roots = _cfg["roots"] or allowed_roots()
    video = resolve_in_roots(item["video"], roots)
    # The stored path is a resolved one: if it resolves to something else now, a symlink
    # has been put in its place.
    if video is None or str(video) != item["video"]:
        _fail(iid, "de video ligt buiten de toegelaten mappen of is een symlink geworden")
        return
    if item["started"] and not os.path.lexists(video) and _as_mkv(video).is_file():
        # The service stopped right after the conversion. Embedding once more replaces the track.
        video = _converted(iid, video, _as_mkv(video))
    if not video.is_file():
        mkv.tidy(video.parent, _cfg["cache_dir"])     # a replacement may have been cut off
    state = inuse.playing(video)
    if state["state"] != inuse.FREE:
        if (item["waiting_reason"], item["waiting_for"]) != (state["state"], state["device"]):
            log.info("pending %s: waiting, %s", iid[:8],
                     state["detail"] if state["state"] == inuse.PLAYING
                     else f"Jellyfin unreachable ({state['detail']})")
        _update(iid, seen_playing=True, free_since=None, waiting_reason=state["state"],
                waiting_for=state["device"])
        return
    now = clock()
    if item["free_since"] is None:
        item = _update(iid, free_since=now, waiting_reason=None, waiting_for=None)
        if item["seen_playing"] and not item["now"]:
            log.info("pending %s: free since %s, embedding after %g s", iid[:8],
                     time.strftime("%H:%M", time.localtime(now)), grace_s())
    if item["now"]:
        if now - item["free_since"] < _SETTLE_S:
            return
    elif item["seen_playing"] and now - item["free_since"] < grace_s():
        return
    _start(iid, video)


def _converted(iid: str, old: Path, new: Path) -> Path:
    """The video has become an MKV. The files next to it were of the old one, so of this one."""
    item = _update(iid, video=str(new), renamed_from=str(old))
    log.info("pending %s: %s is now %s", iid[:8], old.name, new.name)
    lang3, forced, sdh = _KEY_RE.match(item["key"]).groups()
    key = syncfiles.Key(lang3, forced == "1", sdh == "1")
    for make in (syncfiles.sync_path, syncfiles.synced_path, syncfiles.auto_path):
        path = make(new, key)
        if syncfiles.current(path).is_file():
            syncfiles.note_release(new, path.name)
    return new


def _start(iid: str, video: Path) -> None:
    with _lock:
        item = _load(iid)
        if item["state"] != WAITING:
            return              # cancelled a moment ago
        # "running" before anything else, so that the cancel button cannot hit an item
        # whose mux is being started.
        # tried_save: the save this attempt is for. A different sha256 later means the user
        # saved again (not comparable with the file: that may have been edited by hand).
        _started.pop(iid, None)
        item.update(state=RUNNING, job=None, tried_save=item["sha256"])
        _save(item)
    try:
        if not video.is_file():
            # Not "cancelled": an unmounted share looks like this too. Counts as an attempt.
            raise OSError(f"{video.name} is er niet")
        synced = syncfiles.checked_target(video, Path(item["synced_path"]), _cfg["roots"])
        content = syncfiles.current(synced)
        lang3, forced, sdh = _KEY_RE.match(item["key"]).groups()
        if lang.normalize(lang3) != lang3:
            raise mkv.MkvError("onbekende taalcode in de wachtrij")
        key = syncfiles.Key(lang3, forced == "1", sdh == "1")
        # A hidden SYNCED only counts when it is what was asked for: removing the visible one
        # by hand must not bring back an older version.
        if not content.exists() or (content != synced and syncfiles.sha256_file(content) != item["sha256"]):
            _update(iid, state=CANCELLED, finished=clock(), error="SYNCED is met de hand verwijderd")
            log.info("pending %s: SYNCED removed by hand, nothing to embed", iid[:8])
            _tell(iid, _TV_FAILED)
            return
        # A copy under the same name (language and flags are read from it), so that a save
        # during the mux cannot change what goes in.
        data = syncfiles.checked_target(video, content, _cfg["roots"]).read_bytes()
        work = _work_dir(iid)
        shutil.rmtree(work, ignore_errors=True)
        _private_dir(work.parent)
        _private_dir(work)
        copy = work / synced.name
        _private_write(copy, data)
        _update(iid, embedding_sha256=hashlib.sha256(data).hexdigest())
        _cues_of(copy)
        if syncfiles.release_state(video, synced.name) == "stale":
            raise mkv.MkvError("de video is intussen vervangen; SYNCED hoort bij de vorige versie")
        if syncfiles.is_translated(video, synced.name):
            # checked at the tap too, but there can be hours between the two
            refusal = translate.embed_refusal(video, key, synced.name, mkv.identify(video)["tracks"])
            if refusal:
                raise mkv.MkvError(refusal)
        plan = mkv.embed_plan(video, key)
        matches = plan["matches"]
        if len(matches) > 1:
            raise mkv.MkvError("twee passende sporen: " + ", ".join(str(t["id"]) for t in matches))
        if plan["ass_loss"] and not item["ass_ok"]:
            raise mkv.MkvError("het spoor is intussen ASS/SSA en de opmaak zou verloren gaan")
        job = mkv.submit_embed_srt(video, copy, _cfg["cache_dir"],
                                   track_name_fn=syncfiles.own_track_name, on_unknown="refuse")
    except mkv.MkvBusy:
        _back_to_waiting(iid)   # another task has the machine; next round
        return
    except (mkv.MkvError, syncfiles.SyncPathError) as e:
        if not _wait_for_share(_load(iid)):
            _fail(iid, str(e))
        return
    old = matches[0] if matches else None
    # Kept in memory as well: if this cannot be written, the item on disk has no job and
    # would be muxed a second time.
    _started[iid] = {"job": job["id"], "started": clock(), "embedding_sha256": hashlib.sha256(data).hexdigest(),
                     "replaced": old["id"] if old else "added",
                     "track_name": track_name(old and old["name"], key.lang3)}
    try:
        _update(iid, **_started[iid])
    except OSError as e:
        # The mux runs: stay "running" on disk and take the job from memory next round.
        log.error("pending %s: mux started but cannot be recorded (%s)", iid[:8], e)
    log.info("pending %s: embedding %s (%s)", iid[:8], synced.name,
             f"replaces track {old['id']}" if old else "as a new track")


def _refresh_jellyfin(iid: str, video: Path, lang3: str, srt: Path, renamed_from: Optional[str] = None) -> bool:
    """Tells Jellyfin about the new track and waits until it serves the new times."""
    jf, cfg = _cfg["jellyfin"], _cfg["player"]
    if jf is None:
        return False
    try:
        expect = [(c["start"], c["end"]) for c in _cues_of(srt)]
        # Ours is the last subrip track of its language (the mux appends it).
        same = [t for t in mkv.identify(video)["tracks"]
                if t["type"] == "subtitles" and t["language"] == lang3 and t["codec_id"] == "S_TEXT/UTF8"]
        hint = {"language": lang3, "codec": "subrip", "ordinal": len(same) - 1}

        async def refresh():
            if renamed_from:
                jellyfin_item = await player.video_renamed(jf, renamed_from, str(video), cfg)
            else:
                jellyfin_item = await player.item_id_for_video(jf, str(video), cfg)
            if not jellyfin_item:
                return {"ok": False, "message": "Jellyfin does not know this file"}
            req = player.Request("", jellyfin_item, str(video), "mkv", hint)
            return await player.refresh_item(jf, req, cfg, expect)

        result = asyncio.run(refresh())
    except Exception as e:  # noqa: BLE001 - the embedding succeeded; a server problem must not undo that verdict
        result = {"ok": False, "message": f"{type(e).__name__}: {e}"}
    if not result.get("ok"):
        log.warning("pending %s: embedded, but Jellyfin did not show the new times (%s); it will at its "
                    "next scan", iid[:8], _short(result.get("message")))
    return bool(result.get("ok"))


def _hide_work_files(iid: str, video: Path, item: dict) -> None:
    """The new track is in the video and checked, so the loose SYNCED would only show twice in
    Jellyfin, and SYNC was never meant to be watched. Both are kept, under a name Jellyfin does
    not list. Never fails: the embedding has succeeded whatever happens here."""
    lang3, forced, sdh = _KEY_RE.match(item["key"]).groups()
    synced = Path(item["synced_path"])
    hidden = 0
    for name, path, sha in (
            ("SYNC", lambda: syncfiles.sync_path(video, syncfiles.Key(lang3, forced == "1", sdh == "1")), None),
            # "" matches no file: without a noted content SYNCED is left alone
            ("SYNCED", lambda: synced, item["embedded_sha256"] or "")):
        try:
            hidden += syncfiles.hide(video, path(), sha256=sha, roots=_cfg["roots"])
        except (OSError, syncfiles.SyncNameError, syncfiles.SyncPathError) as e:
            log.warning("pending %s: embedded, but the loose %s of %s could not be hidden from Jellyfin (%s); "
                        "it stays next to the video and in Jellyfin's list", iid[:8], name, video.name, e)
    if hidden:
        _forget_loose(f"pending {iid[:8]}", video)


def _forget_loose(who: str, video: Path) -> None:
    """Tells Jellyfin that loose subtitles of this video are gone. Never fails."""
    jf, cfg = _cfg["jellyfin"], _cfg["player"]
    if jf is None:
        return

    async def forget():
        jellyfin_item = await player.item_id_for_video(jf, str(video), cfg)
        if jellyfin_item:
            await player.refresh_metadata(jf, jellyfin_item)

    try:
        asyncio.run(forget())
    except Exception as e:  # noqa: BLE001 - only the list in Jellyfin is late; its next scan does the same
        log.warning("%s: Jellyfin not told that loose subtitles of %s are gone (%s); it will see "
                    "that at its next scan", who, video.name, type(e).__name__)


# ---------------------------------------------------------------- AUTO out of Jellyfin's list

def _hide_dir() -> Path:
    return _private_dir(notify.state_dir() / "hide-auto")


def hide_auto_later(video: Path, key: "syncfiles.Key") -> None:
    """SYNCED was saved from AUTO, so Jellyfin would list the same text twice. Noted on disk and
    left to the worker: saving must not take a file away under a player that shows it. Never
    fails: the save stands, AUTO then merely stays in the list."""
    try:
        auto = syncfiles.auto_path(video, key)
        sha = syncfiles.sha256_file(auto) if auto.is_file() else None
        if sha is None:
            return                  # hidden before, or there is none
        note = {"video": str(video), "key": syncfiles.key_str(key), "sha256": sha, "created": clock()}
        with _lock:
            _private_write(_hide_dir() / f"{item_id(video, note['key'])}.json", json.dumps(note).encode("utf-8"))
    except (OSError, syncfiles.SyncNameError) as e:
        log.warning("auto: cannot note that AUTO of %s is to be hidden (%s); it stays in Jellyfin's list",
                    video.name, e)
        return
    _wake.set()


def _hide_auto(note_id: str, note: dict) -> bool:
    """One note. True when it is dealt with, False to look again next round."""
    video = Path(note["video"])
    if not video.is_file() and _as_mkv(video).is_file():
        video = _as_mkv(video)      # converted since
    if clock() - note["created"] > _KEEP_S:
        log.warning("auto: AUTO of %s could not be hidden for two weeks; it stays in Jellyfin's list", video.name)
        return True
    if clock() - note["created"] < _HIDE_AFTER_S or _unreachable(video):
        return False
    state = inuse.playing(video)["state"]
    if state == inuse.PLAYING:
        _auto_played.add(note_id)
        return False
    if state != inuse.FREE:
        return False
    if note_id in _auto_played:     # one more round: TV Sync stops and starts again
        _auto_played.discard(note_id)
        return False
    lang3, forced, sdh = _KEY_RE.match(note["key"]).groups()
    key = syncfiles.Key(lang3, forced == "1", sdh == "1")
    synced = syncfiles.current(syncfiles.synced_path(video, key))
    # Saved from something else since, or SYNCED was removed: then AUTO is what there is.
    if not synced.is_file() or not syncfiles.is_from_auto(video, synced.name):
        return True
    # With other content by now (made again) it is not what SYNCED was saved from: left alone.
    if syncfiles.hide(video, syncfiles.auto_path(video, key), sha256=note["sha256"], roots=_cfg["roots"]):
        log.info("auto: AUTO of %s hidden from Jellyfin, SYNCED was saved from it", video.name)
        _forget_loose("auto", video)
    return True


def _hide_autos() -> Optional[float]:
    """All notes; how long the next look may wait, None when there is nothing left."""
    pause = None
    for path in sorted(_hide_dir().glob("*.json")):
        try:
            with _lock:
                data = path.read_bytes()
            done = _hide_auto(path.stem, json.loads(data))
        except (ValueError, KeyError, TypeError, AttributeError, syncfiles.SyncNameError, syncfiles.SyncPathError) as e:
            log.warning("auto: note %s cannot be carried out (%s); dropped, AUTO stays in Jellyfin's list",
                        path.stem[:8], e)
            done = True
        except OSError as e:
            log.warning("auto: cannot hide AUTO now (%s); trying again", e)
            done = False
        with _lock:
            # unless a save wrote a new note meanwhile
            if done and path.exists() and path.read_bytes() == data:
                path.unlink()
            if path.exists():
                fresh = clock() - path.stat().st_mtime < _HIDE_AFTER_S
                pause = min(pause or check_s(), _HIDE_AFTER_S if fresh else check_s())
    return pause


def _follow(item: dict) -> None:
    iid = item["id"]
    if not item["job"] and iid in _started:
        item = _update(iid, **_started[iid])
    job = mkv.get_job(item["job"]) if item["job"] else None
    if job is None:
        _back_to_waiting(iid)
        return
    if job["state"] in mkv.JOB_STATES_ACTIVE:
        return
    if job["state"] == "error":
        if job.get("in_use"):
            log.warning("mkv guard: refused to replace %s, %s; original untouched, stays pending %s",
                        Path(item["video"]).name, job["error"], iid[:8])
            # Someone started watching again: that playback is left alone, and the item
            # waits the ordinary way.
            _back_to_waiting(iid, seen_playing=True, free_since=None, now=False, stop_failed=False)
        elif job.get("catastrophic"):
            _fail(iid, job["error"], catastrophic=True)
        elif _wait_for_share(item):
            pass
        elif job.get("unexpected"):
            raise RuntimeError(job["error"])
        else:
            _fail(iid, job["error"])
        return

    video, synced = Path(item["video"]), Path(item["synced_path"])
    embedded = item["embedding_sha256"]

    def changed() -> bool:
        now = syncfiles.sha256_file(synced)
        return now is not None and now != embedded

    item = _update(iid, embedded_sha256=embedded)
    made = (job.get("result") or {}).get("path")
    if made and Path(made) != video:
        video = _converted(iid, video, Path(made))
    verified = False
    if not changed():
        # from the file: _converted, now or before a restart, has written it there
        verified = _refresh_jellyfin(iid, video, item["key"][:3], _work_dir(iid) / synced.name,
                                     _load(iid)["renamed_from"])
    # The file is read outside the lock (a share can hang); under it only what a save that
    # came in meanwhile has noted in the item. Either that save is seen here or it reopens
    # the item.
    edited = changed()
    with _lock:
        if edited or _load(iid)["sha256"] != item["tried_save"]:
            log.info("pending %s: SYNCED changed during embedding (saved again); embedding the new "
                     "version next", iid[:8])
            _back_to_waiting(iid)
            return
        item = _update(iid, state=DONE, finished=clock(), verified=verified, error=None, attempts=0, job=None)
    # Not retried after a restart that comes right here: the files then merely stay visible.
    if verified:
        _hide_work_files(iid, video, item)
    log.info('pending %s: done, track "%s" in %s, mux %d s, waited %d min, jellyfin %s', iid[:8],
             item["track_name"], video.name, item["finished"] - (item["started"] or item["finished"]),
             ((item["started"] or item["finished"]) - item["waiting_since"]) / 60,
             "verified" if verified else "not verified")
    notify.clear(f"embed-{iid[:8]}")
    shutil.rmtree(_work_dir(iid), ignore_errors=True)
    unseen = _cfg["jellyfin"] is not None and not verified
    _tell(iid, (_TV_DONE_UNSEEN if unseen else _TV_DONE).format(item["track_name"]))


def _advance(iid: str) -> None:
    try:
        with _lock:
            item = _load(iid)
    except OSError as e:
        log.warning("pending %s: cannot read it now (%s); next round", iid[:8], e)
        return                  # not an attempt: nothing is known to be wrong with the item
    if item is None:
        return
    if item["state"] == WAITING:
        _wait(item)
    elif item["state"] == RUNNING:
        _follow(item)
    elif item["state"] == FAILED and item["notified"] is not True:
        if item["notified"] is None or clock() - item["notified"] >= _RENOTIFY_S:
            _report(item)


def _check_stuck(items: List[dict]) -> None:
    """One message per item that waits too long, once."""
    limit = stuck_h() * 3600
    for item in items:
        flag = f"stuck-{item['id'][:8]}"
        if item["state"] != WAITING or clock() - item["waiting_since"] <= limit:
            notify.clear(flag)
            continue
        if notify.is_reported(flag):
            continue
        if item["waiting_reason"] == inuse.PLAYING:
            why = f"Jellyfin meldt dat {item['waiting_for']} het nog afspeelt"
        elif item["waiting_reason"] == inuse.UNKNOWN:
            why = "Jellyfin onbereikbaar"
        elif item["waiting_reason"] == MISSING:
            why = f"de map {Path(item['video']).parent.name} is niet bereikbaar"
        else:
            why = "er loopt steeds een andere taak"
        notify.notify_once(
            flag,
            f"Inbedden van {item['name']} wacht al {stuck_h():g} u: {why}. Eerst: in Jellyfin, Dashboard → "
            f"Actieve apparaten, kijken of er een vastgelopen sessie op dat toestel staat; anders op {_here()} "
            f"`journalctl -u subtitle-sync -g {item['id'][:8]} --no-pager`.")


def _expire(items: List[dict]) -> None:
    for item in items:
        if item["state"] in _OPEN or clock() - (item["finished"] or 0) < _KEEP_S:
            continue
        synced = Path(item["synced_path"])
        # only when its folder is there: an unmounted share must not empty the queue
        if item["synced_path"] and (syncfiles.current(synced).exists() or not synced.parent.is_dir()):
            continue
        with _lock:
            (_dir() / f"{item['id']}.json").unlink(missing_ok=True)
        (_dir() / f"{item['id']}.bad").unlink(missing_ok=True)


def _probe() -> None:
    """OSError when the queue cannot be written. A few KB and an fsync, so that a full disk
    shows too."""
    probe = _dir() / "probe"
    _private_write(probe, b"\0" * 8192)
    probe.unlink()


def step() -> float:
    """One round over all items. Returns how long the next round may wait. While the state
    folder cannot be written nothing is done (no mux whose outcome cannot be recorded), the
    wait doubles and one message goes out, without needing that folder."""
    global _disk_failures, _disk_reported
    try:
        _probe()
        pause = _round()
        pause = min(pause, _hide_autos() or pause)
    except OSError as e:
        _disk_failures += 1
        pause = min(check_s() * 2 ** min(_disk_failures - 1, 16), _MAX_DISK_WAIT_S)
        if _disk_failures == 1:
            log.error("pending: the state folder cannot be used (%s); nothing is embedded until it can, "
                      "trying again with longer pauses up to %g s", e, _MAX_DISK_WAIT_S)
        if not _disk_reported:
            _disk_reported = notify.notify_ha(
                f"Ondertitels worden niet meer ingebed: de toestandsmap van subtitle-sync is niet te "
                f"beschrijven ({_short(e)}). Eerst: op {_here()} de vrije ruimte en de rechten nakijken "
                f"(`df -h`, `journalctl -u subtitle-sync -n 20 --no-pager`).", False)
        return pause
    _disk_failures, _disk_reported = 0, False
    return pause


def _round() -> float:
    for iid in _ids():
        try:
            _advance(iid)
        except Exception as e:  # noqa: BLE001 - one broken item must not stop the queue
            if isinstance(e, OSError):
                _probe()        # the state folder itself: leave the round, count nothing
            log.exception("pending %s: unexpected error", iid[:8])
            try:
                item = _update(iid, attempts=_load(iid)["attempts"] + 1)
                if item["state"] in _OPEN:
                    if item["attempts"] >= _MAX_ATTEMPTS:
                        _fail(iid, f"onverwachte fout: {e}")
                    else:
                        _back_to_waiting(iid)
            except Exception:  # noqa: BLE001 - e.g. a full disk: say so and go on
                log.exception("pending %s: cannot record that error either", iid[:8])
    with _lock:
        items = _load_all()
    _check_stuck(items)
    _expire(items)
    states = {i["state"] for i in items}
    if RUNNING in states:
        return _RUNNING_WAIT_S
    if any(i["state"] == WAITING and i["now"] and i["waiting_reason"] != MISSING for i in items):
        return min(_NOW_WAIT_S, check_s())
    if WAITING in states or any(i["state"] == FAILED and i["notified"] is not True for i in items):
        return check_s()
    return _IDLE_WAIT_S


def recover() -> None:
    """After a restart. "running" becomes "waiting": the MKV is whole until the last step of
    the transaction, and if that step did happen, the same track is replaced once more."""
    parents, cut_off = set(), set()
    with _lock:
        for item in _load_all():
            iid = item["id"]
            if item["state"] == RUNNING:
                log.info("pending %s: was running when the service stopped; waiting again", iid[:8])
                item.update(state=WAITING, job=None)
                _save(item)
            if item["state"] == WAITING and item["now"] and not item["stop_failed"]:
                # The request that was to stop the players may have died with the service,
                # and nothing will stop them now: the page must not claim otherwise.
                item["stop_failed"] = True
                _save(item)
            if item["state"] == WAITING:
                parents.add(Path(item["video"]).parent)
            if item["state"] in (WAITING, FAILED) and item["video"]:
                cut_off.add(Path(item["video"]).parent)
    shutil.rmtree(_dir() / "work", ignore_errors=True)
    for parent in parents:
        syncfiles.cleanup_parts(parent)
    for parent in cut_off:
        if parent.is_dir():
            mkv.tidy(parent, _cfg["cache_dir"])


def _loop() -> None:
    while True:
        _wake.clear()
        try:
            pause = step()
        except Exception:  # noqa: BLE001 - e.g. the state directory is unreadable; try again later
            log.exception("pending: the round failed; trying again in %g s", check_s())
            pause = check_s()
        _wake.wait(pause)


def start_worker(cache_dir: Path, roots: Optional[List[Path]] = None, jellyfin=None, player_config=None) -> None:
    global _thread
    configure(cache_dir, roots, jellyfin, player_config)
    if _thread is not None and _thread.is_alive():
        return
    try:
        recover()
    except OSError as e:
        # The page keeps working; only embedding needs the queue.
        log.error("pending: cannot use the queue directory (%s); nothing will be embedded until it is "
                  "writable. Check StateDirectory= in the unit.", e)
    _thread = threading.Thread(target=_loop, daemon=True, name="pending")
    _thread.start()
