"""player - the Jellyfin side of "save, and the player shows it now".

After a subtitle is saved there are two things to do: make the server see the
new file (a refresh of the item, and finding the subtitle's index again, since
indexes can shift), and make the client that is playing it load it again.

What a client does with a command from the server is not documented, and it
differs per client. So the client side is a ladder of methods, tried in order
until one of them is *seen* to work on GET /Sessions:

  toggle       subtitle off, on again with the new index, one second back.
               Only when the session lists SetSubtitleStreamIndex.
  replay       PlayNow of the same item at (position - 2 s) with the new index:
               a new play session, which fetches the subtitle again, for certain.
  stop-resume  stop the session, wait until it is gone, PlayNow again; when the
               client does not start by remote command, Jellyfin's own resume
               point holds and the page tells the user to press Resume.

`auto` starts at the method that PLAYER_RELOAD names for the client (default
replay) and goes on down the ladder. The saved file is never touched here.
"""

import asyncio
import bisect
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional

import httpx

import lang as languages

log = logging.getLogger("sync")

TICKS_PER_MS = 10_000
LADDER = ["toggle", "replay", "stop-resume"]
METHODS = set(LADDER) | {"auto"}
ID_RE = re.compile(r"^[0-9a-fA-F-]{1,64}$")


class PlayerError(Exception):
    """A failure the page should show as it is. `kind`: auth | jellyfin | not_seen."""

    def __init__(self, kind: str, message: str):
        self.kind = kind
        super().__init__(message)


def norm_id(v: Optional[str]) -> str:
    """Jellyfin shows the same id with and without dashes, in any case."""
    return (v or "").replace("-", "").lower()


class Jellyfin:
    def __init__(self, base_url: str, api_key: str, transport: Optional[httpx.AsyncBaseTransport] = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self.base_url, self.api_key, self.transport, self.sleep = base_url.rstrip("/"), api_key, transport, sleep

    async def call(self, method: str, path: str, params: Optional[dict] = None, body: Optional[dict] = None,
                   text: bool = False):
        """One request; a 5xx or network error is tried twice more after 1 s and 3 s.
        401/403 is not retried: the key lacks the right and waiting does not give it."""
        if not self.api_key:
            raise PlayerError("auth", "JELLYFIN_API_KEY is niet ingesteld")
        last: Optional[Exception] = None
        for delay in (0, 1, 3):
            if delay:
                await self.sleep(delay)
            try:
                async with httpx.AsyncClient(timeout=10, transport=self.transport) as c:
                    r = await c.request(method, f"{self.base_url}{path}", params=params, json=body,
                                        headers={"X-Emby-Token": self.api_key})
            except httpx.TransportError as e:
                last = e
                log.warning("jellyfin %s %s: %s (retrying)", method, path.split("?")[0], type(e).__name__)
                continue
            if r.status_code in (401, 403):
                log.error("jellyfin refused %s %s with %d: the API key lacks the right for this", method, path, r.status_code)
                raise PlayerError("auth", "API-sleutel mist rechten")
            if r.status_code >= 500:
                last = RuntimeError(f"HTTP {r.status_code}")
                log.warning("jellyfin %s %s: HTTP %d (retrying)", method, path.split("?")[0], r.status_code)
                continue
            if r.status_code >= 400:
                raise PlayerError("jellyfin", f"Jellyfin gaf HTTP {r.status_code} op {method} {path.split('?')[0]}")
            if text:
                return r.text
            if r.content and "json" in r.headers.get("content-type", ""):
                return r.json()
            return None
        raise PlayerError("jellyfin", f"Jellyfin onbereikbaar of foutmelding ({type(last).__name__}: {last})")


@dataclass
class Request:
    session_id: str
    item_id: str
    saved_path: str                 # local path of the saved subtitle or of the mkv
    kind: str                       # "srt" | "mkv"
    track_hint: Optional[dict] = None   # mkv: {"language": "eng", "codec": "subrip", "ordinal": 0}
    method: str = "auto"


@dataclass
class Config:
    reload_by_client: Dict[str, str] = field(default_factory=dict)   # PLAYER_RELOAD
    map_path: Callable[[str], str] = lambda p: p
    verify_s: float = 10.0          # how long a step gets before it is judged
    stream_wait_s: float = 15.0     # how long the server gets to see the subtitle
    position_tolerance_ms: int = 10_000
    stop_wait_s: float = 10.0
    embed_stop_wait_s: float = 40.0  # longer than the 30 s between two signs of life of a browser tab; how long "Opslaan" and "Inbedden" wait for the players of that file to be gone
    loading_margin_ms: int = 5000    # on top of verify_s: how far a reloading player may lag, see _verify
    item_timeout_s: float = 75.0    # longer than the 60 s of Jellyfin's file watcher, see refresh_item
    item_retry_s: float = 5.0       # a new Refresh this often until the times are right
    time_tol_ms: int = 50
    rename_wait_s: float = 150.0    # a converted video: Jellyfin collects changes for 60 s, then scans the folder
    rename_poll_s: float = 3.0


def find_index(streams: List[dict], req: Request, map_path: Callable[[str], str]) -> Optional[int]:
    """The (new) index of the subtitle stream that was saved.

    External file: by its path (Jellyfin's path through map_path equals the
    saved path). In an mkv the stream has no path of its own, so by language,
    codec and the n-th of that kind, which is how the page numbers them.
    """
    subs = [s for s in streams if s.get("Type") == "Subtitle"]
    if req.kind == "srt":
        for s in subs:
            p = s.get("Path")
            if s.get("IsExternal") and p and map_path(p) == req.saved_path:
                return s.get("Index")
        return None
    hint = req.track_hint or {}
    lang, codec = (hint.get("language") or "").lower(), (hint.get("codec") or "").lower()

    def code(value) -> str:
        # "dut" and "nld" are the same language, and either side may use either one
        return languages.normalize(value) or (value or "").lower()

    same = [s for s in subs if not s.get("IsExternal")
            and (not lang or code(s.get("Language")) == code(lang))
            and (not codec or (s.get("Codec") or "").lower() == codec)]
    n = hint.get("ordinal", 0)
    if isinstance(n, int) and 0 <= n < len(same):
        return same[n].get("Index")
    return None


async def _item(jf: Jellyfin, item_id: str) -> dict:
    """The item with its media sources. GET /Items/{id} answers 400 to an API key without a user
    (Jellyfin 10.11, measured), so the item is asked for through the list endpoint."""
    d = await jf.call("GET", "/Items", params={"ids": item_id, "fields": "MediaSources"}) or {}
    items = d.get("Items") or []
    return items[0] if items else {}


def _streams_of(item: dict) -> List[dict]:
    sources = item.get("MediaSources") or []
    return item.get("MediaStreams") or (sources[0].get("MediaStreams") if sources else []) or []


async def refresh_metadata(jf: Jellyfin, item_id: str) -> None:
    """Has Jellyfin look at the files of the item again, without waiting for the outcome."""
    await jf.call("POST", f"/Items/{item_id}/Refresh",
                  params={"metadataRefreshMode": "Default", "imageRefreshMode": "None",
                          "replaceAllMetadata": "false", "replaceAllImages": "false"})


async def _stream_index(jf: Jellyfin, req: Request, cfg: Config) -> Optional[int]:
    """Refresh the item, then wait (at most stream_wait_s) until its subtitle is listed."""
    await refresh_metadata(jf, req.item_id)
    waited = 0.0
    while True:
        idx = await asyncio.to_thread(find_index, _streams_of(await _item(jf, req.item_id)), req, cfg.map_path)
        if idx is not None:
            return idx
        if waited >= cfg.stream_wait_s:
            return None
        await jf.sleep(1)
        waited += 1


# ---- the item itself: does Jellyfin serve the new times? (no player needed)

CUE_TIME_RE = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{1,3})")


def cue_times(srt: str) -> List[tuple]:
    """(start_ms, end_ms) per cue of an srt text; only the times, since that is what goes stale."""
    out = []
    for m in CUE_TIME_RE.finditer(srt):
        g = m.groups()
        t = lambda h, mi, s, ms: ((int(h) * 60 + int(mi)) * 60 + int(s)) * 1000 + int(ms.ljust(3, "0"))
        out.append((t(*g[:4]), t(*g[4:])))
    return out


def serves_times(expect: List[tuple], got: List[tuple], tol_ms: int) -> bool:
    """Every expected cue is in what Jellyfin serves, within tol_ms on both start and end.
    Jellyfin may serve extra or merged lines, so the count is not compared; a stale subtitle
    differs in the cues themselves. tol_ms: ffmpeg's extraction from an mkv moved a cue by 23 ms
    in a measurement, so an exact match would call a correct subtitle stale."""
    if not expect:
        return False
    pool = sorted(got)
    for s, e in expect:
        i = bisect.bisect_left(pool, (s - tol_ms, -1))
        ok = False
        while i < len(pool) and pool[i][0] <= s + tol_ms:
            if abs(pool[i][1] - e) <= tol_ms:
                ok = True
                break
            i += 1
        if not ok:
            return False
    return True


async def refresh_item(jf: Jellyfin, req: Request, cfg: Config, expect: List[tuple]) -> dict:
    """After a save, without any player: make Jellyfin re-read the item and see that
    /Videos/{id}/{source}/Subtitles/{index}/Stream.srt serves the saved times.

    Why the loop: Jellyfin reads a replaced file only when it is told to or when its file
    watcher fires, which was measured at 60 s after the change (a Refresh in the first second
    sometimes missed the new file). So: refresh, look, and refresh again every few seconds until
    the times are right, for longer than that watcher delay. Returns {"ok": True, "verified": True,
    "waited_s": n}; or ok False with a reason the page shows as it is."""
    if not ID_RE.match(req.item_id):
        raise PlayerError("jellyfin", "ongeldig item-id")
    waited, attempt, seen_stream, last = 0.0, 0, False, "nog niets gezien"
    while True:
        attempt += 1
        await refresh_metadata(jf, req.item_id)
        for _ in range(int(cfg.item_retry_s)):
            await jf.sleep(1)
            waited += 1
            item = await _item(jf, req.item_id)
            idx = await asyncio.to_thread(find_index, _streams_of(item), req, cfg.map_path)
            sources = item.get("MediaSources") or []
            if idx is None or not sources:
                last = "Jellyfin lijst de ondertitel niet"
                continue
            seen_stream = True
            srt = await jf.call("GET", f"/Videos/{req.item_id}/{sources[0]['Id']}/Subtitles/{idx}/Stream.srt", text=True)
            if serves_times(expect, cue_times(srt or ""), cfg.time_tol_ms):
                log.info("item refresh: item=%s serves the saved times after %d s (%d refreshes)",
                         req.item_id[:8], int(waited), attempt)
                return {"ok": True, "verified": True, "waited_s": int(waited), "index": idx}
            last = "Jellyfin geeft nog de oude tijden"
            if waited >= cfg.item_timeout_s:
                break
        if waited >= cfg.item_timeout_s:
            break
    log.warning("item refresh: item=%s did not serve the saved times within %d s (%s); the file is saved",
                req.item_id[:8], int(waited), last)
    return {"ok": False, "reason": "not_seen" if not seen_stream else "stale", "waited_s": int(waited),
            "message": f"{last} na {int(waited)} s"}


_ids: Dict[str, str] = {}
_ids_at = 0.0


async def item_id_for_video(jf: Jellyfin, video: str, cfg: Config, now: Callable[[], float] = None) -> Optional[str]:
    """The Jellyfin item whose file is `video` (our path, symlinks resolved), for the case that
    nobody is playing. Jellyfin's /Items ignores a path filter (measured: it returns everything),
    so the list of ids per path is read once and kept for ten minutes; a miss re-reads it
    once, since the file may be new."""
    global _ids, _ids_at
    clock = now or time.monotonic
    for fresh in (False, True):
        if fresh or not _ids or clock() - _ids_at > 600:
            d = await jf.call("GET", "/Items", params={
                "recursive": "true", "includeItemTypes": "Episode,Movie,Video", "fields": "Path",
                "enableImages": "false", "enableUserData": "false", "enableTotalRecordCount": "false"}) or {}
            # map_path resolves symlinks on the share, for every item: not on the event loop
            found = [(i["Path"], i["Id"]) for i in d.get("Items") or [] if i.get("Path") and i.get("Id")]
            _ids = await asyncio.to_thread(lambda: {cfg.map_path(p): item for p, item in found})
            _ids_at = clock()
        if video in _ids:
            return _ids[video]
    return None


RESCAN_MAX = 200         # items in a folder that is looked at again right away


async def video_renamed(jf: Jellyfin, old: str, new: str, cfg: Config) -> Optional[str]:
    """A video was converted: to Jellyfin that is one file gone and another one there. Tells it
    which (the call Sonarr and Radarr use) and waits until it has an item for the new one.
    Returns that item, or None when it does not in time: its next scan finds it.

    Looks in the folder of the old item, not in the list of everything as item_id_for_video
    does: that list takes seconds, and together the looks took two minutes (measured 2026-12-29)."""
    began = time.monotonic()
    old_id = await item_id_for_video(jf, old, cfg)
    d = await jf.call("GET", "/Items", params={"ids": old_id, "fields": "Path,ParentId"}) if old_id else None
    item = next(iter((d or {}).get("Items") or []), {})
    path, folder = item.get("Path"), str(item.get("ParentId") or "")
    if not path or not ID_RE.match(folder):
        return await item_id_for_video(jf, new, cfg)
    # Jellyfin's own spelling of the path; only the extension differs
    theirs = path[:len(path) - len(Path(old).suffix)] + Path(new).suffix
    await jf.call("POST", "/Library/Media/Updated", body={"Updates": [
        {"Path": theirs, "UpdateType": "Created"}, {"Path": path, "UpdateType": "Deleted"}]})

    async def in_folder() -> list:
        d = await jf.call("GET", "/Items", params={"parentId": folder, "fields": "Path", "enableImages": "false"})
        return (d or {}).get("Items") or []

    # That call is only acted on after a minute. A season, or a film in a folder of its own, is
    # small enough to look at now; the folder of a film can also be the whole library.
    beside = await in_folder()
    if len(beside) <= RESCAN_MAX and not any(i.get("IsFolder") for i in beside):
        await refresh_metadata(jf, folder)
    waited = 0.0
    while True:
        found = next((i.get("Id") for i in await in_folder() if i.get("Path") == theirs), None)
        if found:
            _ids[new] = found
            log.info("converted video: Jellyfin has it after %.0f s", time.monotonic() - began)
            return found
        if waited >= cfg.rename_wait_s:
            return None
        await jf.sleep(cfg.rename_poll_s)
        waited += cfg.rename_poll_s


async def _session(jf: Jellyfin, session_id: str) -> Optional[dict]:
    for s in await jf.call("GET", "/Sessions") or []:
        if s.get("Id") == session_id:
            return s
    return None


def _snapshot(s: dict) -> dict:
    st = s.get("PlayState") or {}
    item = s.get("NowPlayingItem") or {}
    return {"item": norm_id(item.get("Id")), "position_ms": int((st.get("PositionTicks") or 0) / TICKS_PER_MS),
            "index": st.get("SubtitleStreamIndex"), "audio_index": st.get("AudioStreamIndex"),
            "media_source": st.get("MediaSourceId"), "paused": bool(st.get("IsPaused"))}


def _supports(s: dict, command: str) -> bool:
    cmds = s.get("SupportedCommands") or (s.get("Capabilities") or {}).get("SupportedCommands") or []
    return command in cmds


async def _play_now(jf: Jellyfin, session_id: str, req: Request, snap: dict, index: int, start_ms: int) -> None:
    params = {"playCommand": "PlayNow", "itemIds": req.item_id,
              "startPositionTicks": max(0, start_ms) * TICKS_PER_MS, "subtitleStreamIndex": index,
              "mediaSourceId": snap["media_source"] or req.item_id}
    if snap["audio_index"] is not None:
        params["audioStreamIndex"] = snap["audio_index"]       # do not change the language of the sound
    await jf.call("POST", f"/Sessions/{session_id}/Playing", params=params)


async def _do_toggle(jf, req, snap, s, index, cfg) -> bool:
    if not _supports(s, "SetSubtitleStreamIndex"):
        return False
    for idx in (-1, index):
        await jf.call("POST", f"/Sessions/{req.session_id}/Command",
                      body={"Name": "SetSubtitleStreamIndex", "Arguments": {"Index": str(idx)}})
    await jf.call("POST", f"/Sessions/{req.session_id}/Playing/Seek",
                  params={"seekPositionTicks": max(0, snap["position_ms"] - 1000) * TICKS_PER_MS})
    return True


async def _do_replay(jf, req, snap, s, index, cfg) -> bool:
    await _play_now(jf, req.session_id, req, snap, index, snap["position_ms"] - 2000)
    return True


async def _do_stop_resume(jf, req, snap, s, index, cfg) -> bool:
    await jf.call("POST", f"/Sessions/{req.session_id}/Playing/Stop")
    waited = 0.0
    while waited < cfg.stop_wait_s:
        cur = await _session(jf, req.session_id)
        if cur is None or not cur.get("NowPlayingItem"):
            break
        await jf.sleep(1)
        waited += 1
    else:
        raise PlayerError("jellyfin", "de speler stopte niet binnen 10 s")
    await _play_now(jf, req.session_id, req, snap, index, snap["position_ms"] - 2000)
    return True


_DO = {"toggle": _do_toggle, "replay": _do_replay, "stop-resume": _do_stop_resume}


# ---- "Inbedden": stop the players of one file, and tell them why

MESSAGE_MS = 12_000     # long enough to read two sentences from the couch, then it goes by itself


async def stop_players(jf: Jellyfin, look: Callable[[], dict], cfg: Config) -> dict:
    """Stops the sessions that play one file and waits until Jellyfin no longer says so.

    `look` is inuse.players bound to that file: nothing that plays something else is ever in
    its answer, and it is asked right before the Stop.

    The Stop is repeated until it works. Jellyfin sends a command to one connection of a session:
    the one it heard from last. With Jellyfin open in two tabs of a browser (one session) that is
    often the tab that plays nothing, and one Stop was lost (measured 2026-12-29). Every tab
    gives a sign of life each 30 s, so each has its turn. Returns {"stop": "none"|"stopped"|
    "failed"|"unknown", "device", "tell": [ids that can show a message]}."""
    r = await asyncio.to_thread(look)
    if r["state"] != "playing":
        return {"stop": "none" if r["state"] == "free" else "unknown", "device": None, "tell": []}
    device, targets, tell = r["device"], set(), []
    for s in r["sessions"]:
        sid = str(s.get("Id") or "")
        if not ID_RE.match(sid):
            log.warning("stop: a session with an unusable id plays the file; it cannot be stopped")
            return {"stop": "failed", "device": device, "tell": []}
        targets.add(sid)
        if _supports(s, "DisplayMessage"):
            tell.append(sid)
    try:
        for sid in targets:
            await jf.call("POST", f"/Sessions/{sid}/Playing/Stop")
    except PlayerError as e:
        log.warning("stop: %s failed: %s", device, e)
        return {"stop": "failed", "device": device, "tell": []}
    waited = 0.0
    while waited < cfg.embed_stop_wait_s:
        await jf.sleep(1)
        waited += 1
        r = await asyncio.to_thread(look)
        # "unknown" is not "stopped": keep asking
        left = targets & {str(s.get("Id")) for s in r.get("sessions") or []}
        if r["state"] == "free" or (r["state"] == "playing" and not left):
            log.info("stop: %s stopped after %d s", device, int(waited))
            return {"stop": "stopped", "device": device, "tell": tell}
        # every other second: the web client drops a second Stop within one second
        if waited % 2 == 0:
            for sid in left:
                try:
                    await jf.call("POST", f"/Sessions/{sid}/Playing/Stop")
                except PlayerError as e:
                    log.warning("stop: again on %s failed: %s", device, e)
    log.warning("stop: %s still plays the file %d s after Stop", device, int(waited))
    return {"stop": "failed", "device": device, "tell": []}


async def show_message(jf: Jellyfin, session_ids: List[str], text: str) -> None:
    """Best effort: a message that does not arrive changes nothing about the work."""
    for sid in session_ids:
        if not ID_RE.match(sid):
            continue
        try:
            await jf.call("POST", f"/Sessions/{sid}/Message",
                          body={"Header": "Ondertitel", "Text": text, "TimeoutMs": MESSAGE_MS})
        except PlayerError as e:
            log.warning("message to session %s not shown: %s", sid[:8], e)


def start_method(client: str, req: Request, cfg: Config) -> str:
    """Where on the ladder to begin: what was asked, else what PLAYER_RELOAD says
    for this client, else replay. An mkv is replaced as a new file (new inode), and
    a player that keeps reading with range requests can get bytes of the new file
    at offsets of the old one, so toggle is never used for it."""
    asked = req.method
    if asked == "auto":
        known = {k.lower(): v for k, v in cfg.reload_by_client.items()}
        asked = known.get((client or "").lower(), "replay")
    if req.kind == "mkv" and asked == "toggle":
        asked = "replay"
    return asked


async def refresh(jf: Jellyfin, req: Request, cfg: Config) -> dict:
    """Everything after a save. Returns what the page needs to tell the user."""
    if not ID_RE.match(req.session_id) or not ID_RE.match(req.item_id):
        raise PlayerError("jellyfin", "ongeldig sessie- of item-id")
    if req.method not in METHODS:
        raise PlayerError("jellyfin", f"onbekende methode {req.method!r}")

    idx = await _stream_index(jf, req, cfg)
    if idx is None:
        log.warning("jellyfin did not pick up the saved subtitle within %d s; the file is saved, "
                    "restart playback by hand", int(cfg.stream_wait_s))
        raise PlayerError("not_seen", "Jellyfin zag de ondertitel niet")

    s = await _session(jf, req.session_id)
    snap = _snapshot(s) if s else None
    if s is None or snap["item"] != norm_id(req.item_id):
        # The user went on to something else meanwhile; a command now would hit the wrong thing.
        log.info("player refresh: session %s is not playing item %s any more, nothing done", req.session_id[:8], req.item_id[:8])
        return {"ok": True, "skipped": "other_item", "index": idx, "method_used": None}

    client = s.get("Client") or ""
    first = start_method(client, req, cfg)
    if first not in LADDER:
        first = "replay"
    ladder = LADDER[LADDER.index(first):]
    old_index = snap["index"]
    tried = []
    for step, method in enumerate(ladder):
        if step:
            # A lower rung is more drastic (stop-resume stops the player). The
            # verification took a while: look again at who is playing what
            # before escalating, or we stop whatever the user started meanwhile.
            cur = await _session(jf, req.session_id)
            if cur is None or not cur.get("NowPlayingItem") or _snapshot(cur)["item"] != norm_id(req.item_id):
                return _gave_way(idx, old_index, client, snap, tried, "other_item" if cur and cur.get("NowPlayingItem")
                                 else "session_not_playing", method)
            s = cur
        started = await _DO[method](jf, req, snap, s, idx, cfg)
        if not started:
            tried.append(f"{method}:unsupported")
            continue
        await jf.sleep(cfg.verify_s)
        now = await _session(jf, req.session_id)
        ok, info = _verify(now, req, idx, snap, cfg)
        log.info("player refresh: item=%s, client=%s, method=%s, index %s→%s, %s", req.item_id[:8], client,
                 method, old_index, idx, "seen" if ok else info)
        tried.append(f"{method}:{'ok' if ok else info}")
        if method != "stop-resume" and info in ("other_item", "session_not_playing"):
            # The user stopped or switched while we worked: that is not a failure of
            # the method, and trying a harder one would hit their new playback.
            return _gave_way(idx, old_index, client, snap, tried, info, method)
        if ok:
            return {"ok": True, "method_used": method, "index": idx, "old_index": old_index, "client": client,
                    "position_ms": snap["position_ms"], "verified": True, "tried": tried}
        if method == "stop-resume":
            # Nothing is left to try. The player is stopped at Jellyfin's resume point.
            return {"ok": True, "method_used": method, "index": idx, "old_index": old_index, "client": client,
                    "position_ms": snap["position_ms"], "verified": False, "stopped": now is None or not (now or {}).get("NowPlayingItem"),
                    "tried": tried}
    log.warning("player refresh: no method worked for client %s (%s); the subtitle is saved, "
                "restart playback by hand", client, ", ".join(tried))
    return {"ok": False, "method_used": None, "index": idx, "client": client, "tried": tried,
            "reason": "no_method_worked"}


def _gave_way(idx, old_index, client, snap, tried, why, method) -> dict:
    log.info("player refresh: %s after %s; no further methods tried (%s)", why, method, ", ".join(tried))
    return {"ok": True, "skipped": why, "method_used": None, "index": idx, "old_index": old_index,
            "client": client, "position_ms": snap["position_ms"], "tried": tried}


def _verify(now: Optional[dict], req: Request, idx: int, before: dict, cfg: Config):
    """Same item, the new subtitle index and a position within the tolerance of
    where it was. Whether the client really shows the new times, the server cannot see."""
    if now is None or not now.get("NowPlayingItem"):
        return False, "session_not_playing"
    cur = _snapshot(now)
    if cur["item"] != norm_id(req.item_id):
        return False, "other_item"
    if cur["index"] != idx:
        return False, f"index_is_{cur['index']}"
    # The picture went on while we waited, unless it is paused.
    expected = before["position_ms"] + (0 if cur["paused"] else int(cfg.verify_s * 1000))
    off = cur["position_ms"] - expected
    # Behind and ahead are not the same thing. A player that was told to start again is often
    # still loading and has not moved on: measured about 10 s behind in Jellyfin Web, which a
    # symmetric limit called a failure and then stopped the playback that was fine. So it may
    # lag the whole waiting time plus a margin, but not be at the start of a long video or
    # far ahead.
    if off > cfg.position_tolerance_ms or -off > cfg.verify_s * 1000 + cfg.loading_margin_ms:
        return False, f"position_off_{abs(off) // 1000}s"
    return True, "ok"
