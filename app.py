#!/usr/bin/env python3
"""
sync - ondertitels bijregelen vanuit de zetel.

Leest de actieve Jellyfin-sessie, laadt de bijhorende .srt van schijf,
schrijft aangepaste tijden terug, en laat de speler het spoor herladen.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Literal, Optional, Tuple

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, StrictBool

import align_job
import align_rules
import autosub
import inuse
import lang
import mkv
import pending
import player
import syncfiles
import translate
import translate_text
from paths import allowed_roots, resolve_in_roots
from subs import adopt_target, find_srts, parse_srt, read_text

# ---------------------------------------------------------------- logging

# Naar stderr, want journald vangt dat op: journalctl -u subtitle-sync -f.
# LOG_LEVEL bestaat omdat de DEBUG-regels van find_srts ("waarom staat mijn srt
# niet in de lijst") anders nooit te zien zijn; standaard blijft het INFO.
_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
_want = os.environ.get("LOG_LEVEL", "INFO").strip().upper()

# Het niveau gaat op onze eigen loggers, niet op de root. httpx logt namelijk
# elk voltooid verzoek op INFO, en de pagina pollt /api/session elke seconde:
# met INFO op de root zijn dat ~86 000 regels per dag waarin onze eigen regels
# verdrinken, en met DEBUG komen httpcore en asyncio er nog bij. De root blijft
# daarom op WARNING staan - waarschuwingen en fouten uit bibliotheken wil je wél
# zien, alleen hun gebabbel niet.
_OWN = ("sync", "subs", "paths", "lang", "mkv", "convert", "notify", "align",
        "syncfiles", "inuse", "pending", "autosub", "translate")
logging.basicConfig(level=logging.WARNING,
                    format="%(levelname)s %(name)s %(message)s")
for _name in _OWN:
    logging.getLogger(_name).setLevel(_want if _want in _LEVELS else "INFO")
log = logging.getLogger("sync")
if _want not in _LEVELS:
    # Afgekapt: de waarde komt uit de omgeving en een onzinwaarde van een
    # kilobyte hoort niet ongefilterd in het journaal te belanden.
    log.warning("LOG_LEVEL %r is onbekend, INFO gebruikt", _want[:20])

# ---------------------------------------------------------------- config

JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "http://jellyfin.example.net:8096").rstrip("/")
JELLYFIN_API_KEY = os.environ.get("JELLYFIN_API_KEY", "")

# Jellyfin ziet /mnt/jellyfin/Serie/..., deze host ziet /mnt/Serie/...
PATH_MAP = json.loads(os.environ.get("PATH_MAP", '{"/mnt/jellyfin": "/mnt"}'))

# Buiten deze mappen wordt niets gelezen of geschreven.
ALLOWED_ROOTS = allowed_roots()

CACHE_DIR = Path(os.environ.get("CACHE_DIR", "/tmp/subtitle-sync"))
HERE = Path(__file__).parent

# Uitlijnen: eerst de GPU-worker op de desktop, dan de CPU-worker op deze machine
# (blueprint 2026-12-16). Het token staat in een bestand met mode 600, nooit in de omgeving.
ALIGN_REMOTE_URL = os.environ.get("ALIGN_REMOTE_URL", "").strip().rstrip("/")
ALIGN_REMOTE_TOKEN_FILE = os.environ.get("ALIGN_REMOTE_TOKEN_FILE", "").strip()
ALIGN_LOCAL_SOCKET = os.environ.get("ALIGN_LOCAL_SOCKET", "/run/subtitle-sync/align.sock")


def _load_player_reload() -> Dict[str, str]:
    """PLAYER_RELOAD: per Jellyfin-client de methode waar het herladen mee begint.
    Een onbekende waarde wordt met een WARN genegeerd (dan geldt replay), niet
    stilzwijgend gebruikt: een typfout hier zou elk herladen stil laten mislukken."""
    raw = os.environ.get("PLAYER_RELOAD", "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("moet een JSON-object zijn")
    except (json.JSONDecodeError, ValueError) as e:
        log.warning("PLAYER_RELOAD %r is ongeldig (%s), standaard replay gebruikt", raw[:200], e)
        return {}
    ok = {}
    for client, method in value.items():
        if method in player.LADDER:
            ok[str(client)] = method
        else:
            log.warning("PLAYER_RELOAD: %r voor client %r is onbekend (toggle, replay of stop-resume), genegeerd",
                        str(method)[:30], str(client)[:40])
    return ok


PLAYER_RELOAD = _load_player_reload()

# ------------------------------------------------------------ taalknoppen

# Standaard nld/eng (blueprint §3b, "De configuratie"): de collectie is
# grotendeels Nederlands, soms Engels. Puur een bedieningsvoorkeur - bepaalt
# alleen welke twee tegels de pagina meteen toont, labelt zelf nooit iets.
_SUB_LANG_BUTTONS_DEFAULT = ["nld", "eng"]

# Zes vaste tegels voor de tweede taalrij ("Andere…", blueprint §3b). Deze
# lijst wisselt nooit mee met SUB_LANG_BUTTONS - letterlijk de zes codes uit
# de blueprinttekst, zodat een admin die de eerste rij aanpast niet ook nog
# de "vaste" rij kan laten verschuiven.
_LANG_MORE_CODES = ["fra", "deu", "spa", "ita", "por", "und"]


def _load_sub_lang_buttons() -> List[str]:
    """SUB_LANG_BUTTONS uit de omgeving: welke taalcodes de eerste knoppenrij
    toont. Een lege, ongeldige of onbekende waarde valt terug op de standaard
    met een WARN-regel (blueprint §3b): een verkeerde waarde hier mag nooit
    een taal in stilte fout labelen, dus liever de veilige standaard dan een
    onbruikbare configuratie laten doorwerken.
    """
    raw = os.environ.get("SUB_LANG_BUTTONS", "").strip()
    if not raw:
        return list(_SUB_LANG_BUTTONS_DEFAULT)
    try:
        value = json.loads(raw)
        if not isinstance(value, list) or not value:
            raise ValueError("moet een niet-lege JSON-lijst zijn")
    except (json.JSONDecodeError, ValueError) as e:
        log.warning("SUB_LANG_BUTTONS %r is ongeldig (%s), standaard %s gebruikt",
                   raw[:200], e, _SUB_LANG_BUTTONS_DEFAULT)
        return list(_SUB_LANG_BUTTONS_DEFAULT)
    codes = []
    for item in value:
        norm = lang.normalize(item) if isinstance(item, str) else None
        if norm is None:
            log.warning("SUB_LANG_BUTTONS bevat een onbekende taalcode %r, overgeslagen", item)
            continue
        codes.append(norm)
    if not codes:
        log.warning("SUB_LANG_BUTTONS leverde geen enkele geldige taalcode op, "
                   "standaard %s gebruikt", _SUB_LANG_BUTTONS_DEFAULT)
        return list(_SUB_LANG_BUTTONS_DEFAULT)
    return codes


SUB_LANG_BUTTONS = _load_sub_lang_buttons()


def _lang_tiles(codes: List[str]) -> List[dict]:
    """[{code, display}, ...] - display() is de enige bron voor de naam, dus
    de voorkant hoeft de taaltabel niet in JavaScript te dupliceren."""
    return [{"code": c, "display": lang.display(c)} for c in codes]

# Chrome speelt deze audiocodecs af; al de rest moet naar AAC.
PLAYABLE = {"aac", "mp3", "opus", "vorbis", "flac"}

@contextlib.asynccontextmanager
async def _lifespan(_app):
    # Here and not at import: tests import this module without wanting a worker thread or a
    # guard that asks a Jellyfin that is not there.
    mkv.set_in_use_check(inuse.playing)
    autosub.report_interrupted()
    pending.start_worker(CACHE_DIR, ALLOWED_ROOTS, player.Jellyfin(JELLYFIN_URL, JELLYFIN_API_KEY),
                         player.Config(reload_by_client=PLAYER_RELOAD, map_path=_resolved_map))
    yield


app = FastAPI(title="sync", lifespan=_lifespan)

# ---------------------------------------------------------------- paden

def safe_path(p: str) -> Path:
    """resolve_in_roots met de HTTP-fout eromheen; de voorkant merkt niets."""
    q = resolve_in_roots(p, ALLOWED_ROOTS)
    if q is None:
        raise HTTPException(403, f"Pad ligt buiten de toegelaten mappen: {p}")
    return q


def map_path(jf_path: str) -> str:
    for src, dst in PATH_MAP.items():
        if jf_path.startswith(src):
            return dst + jf_path[len(src):]
    return jf_path

# ---------------------------------------------------------------- jellyfin

async def jf_get(path: str, params: Optional[dict] = None):
    if not JELLYFIN_API_KEY:
        raise HTTPException(500, "JELLYFIN_API_KEY is niet ingesteld")
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"{JELLYFIN_URL}{path}", params=params,
                        headers={"X-Emby-Token": JELLYFIN_API_KEY})
        r.raise_for_status()
        return r.json()


async def jf_post(path: str, params: Optional[dict] = None, body: Optional[dict] = None):
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(f"{JELLYFIN_URL}{path}", params=params, json=body,
                         headers={"X-Emby-Token": JELLYFIN_API_KEY})
        r.raise_for_status()
        return True

# ---------------------------------------------------------------- api

@app.get("/")
def index():
    # no-cache: without it browsers reuse an old page after an update by
    # heuristic caching, and an old page talks an outdated API to the server.
    return FileResponse(HERE / "sync.html", headers={"Cache-Control": "no-cache"})


def _list_subs(local: str) -> list:
    try:
        video = safe_path(local)
        return _with_sync_info(video, find_srts(video, include_sub_dirs=True))
    except HTTPException:
        return []


# Reading the folder of the video goes to the share, and a share can hang. Not on the event
# loop, not in the pool that serves the other requests, and one call per video at a time, so
# that a page that polls every second cannot pile them up.
_listing_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="listing")
_listings: Dict[str, "asyncio.Future"] = {}
_LISTING_TIMEOUT_S = 5


async def _session_subs(local: str) -> list:
    loop = asyncio.get_running_loop()
    future = _listings.get(local)
    if future is None or future.get_loop() is not loop:
        future = _listings[local] = loop.run_in_executor(_listing_pool, _list_subs, local)
    done, _ = await asyncio.wait({future}, timeout=_LISTING_TIMEOUT_S)
    if not done:
        log.warning("session: the folder of %s does not answer within %g s", Path(local).name, _LISTING_TIMEOUT_S)
        raise HTTPException(503, "de map van de video reageert niet")
    _listings.pop(local, None)
    return future.result()


@app.get("/api/session")
async def session():
    sessions = await jf_get("/Sessions")
    playing = [s for s in sessions if s.get("NowPlayingItem")]
    if not playing:
        return {"playing": False}

    s = playing[0]
    item = s["NowPlayingItem"]
    state = s.get("PlayState") or {}

    jf_path = item.get("Path") or ""
    local = map_path(jf_path)

    name = item.get("Name") or ""
    if item.get("SeriesName"):
        se = f"S{item.get('ParentIndexNumber', 0):02d}E{item.get('IndexNumber', 0):02d}"
        name = f"{item['SeriesName']} {se} - {name}"

    subs = await _session_subs(local)

    return {
        "playing": True,
        "session_id": s.get("Id"),
        "device": s.get("DeviceName") or s.get("Client"),
        "client": s.get("Client"),
        "item_id": item.get("Id"),
        "name": name,
        "position_ms": int((state.get("PositionTicks") or 0) / 10_000),
        "runtime_ms": int((item.get("RunTimeTicks") or 0) / 10_000),
        "paused": bool(state.get("IsPaused")),
        "subtitle_index": state.get("SubtitleStreamIndex"),
        "video_path": local,
        "subtitles": subs,
    }


def _work_file(path: str) -> Path:
    """safe_path, following a work file that was hidden, or written anew, since the page
    listed it."""
    f = safe_path(path)
    now = syncfiles.current(f)
    return f if now == f else safe_path(str(now))


@app.get("/api/subtitle")
def subtitle(path: str):
    f = _work_file(path)
    if not f.is_file():
        raise HTTPException(404, f"Niet gevonden: {path}")
    # Het pad meegeven zodat de WARN-regel over weggegooide blokken zegt om
    # welk bestand het gaat.
    cues = parse_srt(read_text(f), source=str(f))
    return {"path": str(f), "name": f.name, "cues": cues}


class Cue(BaseModel):
    start: int
    end: int
    text: str


# path -> ((mtime, size, inode), sha256): the page asks every second and hashing reads the
# whole file over the share.
_hashes: Dict[str, tuple] = {}


def _synced_hash(srt: Path) -> Optional[str]:
    st = srt.stat()
    stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
    known = _hashes.get(str(srt))
    if known and known[0] == stamp:
        return known[1]
    sha = syncfiles.sha256_file(srt)
    if sha:
        if len(_hashes) >= 1000:
            _hashes.clear()
        _hashes[str(srt)] = (stamp, sha)
    return sha


def _embed_status(video: Path, key: str, srt: Path) -> Tuple[Optional[str], Optional[str]]:
    """(status, error) of the embedding of one SYNCED file, for the list on the page."""
    try:
        got = pending.status_for(video, key, _synced_hash(srt))
    except Exception as e:  # noqa: BLE001 - a status in a list must never make the list fail
        log.error("cannot read the embedding queue (%s); the list shows no status for %s", e, srt.name)
        return None, None
    if not got and video.suffix.lower() != ".mkv":
        return "not_mkv", None
    status, error = (got["status"], got["error"]) if got else (None, None)
    # "in the MKV" only when it is noted that SYNCED belongs to the video that is there now
    if status == "in_mkv" and syncfiles.release_state(video, srt.name) != "same":
        status = "unknown"
    return status, error


def _synced_name(video: Path, key: "syncfiles.Key") -> Optional[str]:
    """The name Save will write, so the page never has to build one itself."""
    try:
        return syncfiles.synced_path(video, key).name
    except syncfiles.SyncNameError:
        return None


def _key_from_str(key: str) -> "syncfiles.Key":
    code, forced, sdh = key.split("|")
    return syncfiles.Key(code, forced == "1", sdh == "1")


def _sync_unsure(video: Path, name: str, key: "syncfiles.Key") -> bool:
    noted = syncfiles.unsure_note(video, name)
    if noted is None:
        # A SYNC from before this was noted: an unsure copy next to the video may be its source,
        # so rather warn once too often.
        return mkv.is_unsure_copy(mkv.orig_path(video, key.lang3, key.forced, key.sdh))
    return noted


def _with_sync_info(video: Path, items: List[dict]) -> List[dict]:
    for item in items:
        if not item["key"]:
            continue
        key = _key_from_str(item["key"])
        item["synced_name"] = _synced_name(video, key)
        if item["role"] in (syncfiles.SYNC, syncfiles.SYNCED, syncfiles.AUTO):
            item["stale"] = syncfiles.release_state(video, item["name"]) == "stale"
        if item["role"] in (syncfiles.SYNCED, syncfiles.AUTO):
            # a translated AUTO is not one "made from the audio": the page tells them apart
            item["made"] = syncfiles.made_note(video, item["name"])
        if item["role"] == syncfiles.SYNCED:
            # the page opens this one by itself when there is no single subtitle to open
            item["from_auto"] = syncfiles.is_from_auto(video, item["name"])
        if item["role"] == syncfiles.SYNC:
            item["unsure"] = _sync_unsure(video, item["name"], key)
        if item["role"] == syncfiles.SYNCED:
            item["embed_status"], item["embed_error"] = _embed_status(video, item["key"], Path(item["path"]))
    return items


# Gone on purpose, without a redirect: a tab that was still open on the phone must never
# overwrite an original or mux right away again. To be removed one release later.
@app.post("/api/subtitle/save")
@app.post("/api/mkv/save")
def old_save():
    log.warning("an old page tried to save; it was told to reload")
    raise HTTPException(410, "deze pagina is verouderd; herlaad ze")


@app.get("/api/browse")
def browse(path: str):
    """Bladeren door de toegelaten mappen, voor de lokale modus."""
    d = safe_path(path)
    if not d.is_dir():
        raise HTTPException(400, f"Geen map: {path}")
    dirs, vids = [], []
    for f in sorted(d.iterdir()):
        if f.name.startswith("."):
            continue
        if f.is_dir():
            dirs.append({"name": f.name, "path": str(f)})
        elif f.suffix.lower() in mkv.VIDEO_EXTENSIONS:
            vids.append({"name": f.name, "path": str(f),
                         "subtitles": _with_sync_info(f, find_srts(f, include_sub_dirs=True))})
    return {"path": str(d), "parent": str(d.parent), "dirs": dirs, "videos": vids}

# ---------------------------------------------------------------- mkv

def _video_path(path: str) -> Path:
    """safe_path plus de containercontrole die identify()/extract() nodig
    hebben - dezelfde extensielijst als browse() (blueprint, Veiligheid:
    "alleen bekende extensies")."""
    f = safe_path(path)
    if not f.is_file():
        raise HTTPException(404, f"Niet gevonden: {path}")
    if f.suffix.lower() not in mkv.VIDEO_EXTENSIONS:
        raise HTTPException(400, f"Geen ondersteund videobestand: {path}")
    return f


@app.get("/api/mkv/tracks")
def mkv_tracks(path: str):
    f = _video_path(path)
    try:
        info = mkv.identify(f)
    except mkv.MkvError as e:
        # Hier altijd 500: dit endpoint doet niets anders dan mkvmerge -J
        # aanroepen en teruggeven, dus een fout hier is een falend extern
        # programma, geen afgekeurde invoer - zelfde afspraak als probe()
        # hierboven bij ffprobe.
        raise HTTPException(500, str(e))
    # De taaltegels meesturen met de sporenlijst in plaats van er een zesde
    # endpoint voor te maken: de voorkant vraagt dit toch alleen op het moment
    # dat ze de taalkeuze voor dit bestand moet tekenen (blueprint §3b, "De
    # voorkant").
    for t in info["tracks"]:
        if t["type"] != "subtitles":
            continue
        key = syncfiles.key_of_track(t)
        t["own"] = syncfiles.is_own_track(t)
        t["key"] = syncfiles.key_str(key) if key else None
        # Replacing it would lose its styling.
        t["ass"] = t["codec_id"] in ("S_TEXT/ASS", "S_TEXT/SSA")
        t["synced_name"] = _synced_name(f, key) if key else None
        t["unsure"] = bool(t["own"] and key and mkv.is_unsure_copy(mkv.track_orig_path(f, t)))
    info["lang_buttons"] = _lang_tiles(SUB_LANG_BUTTONS)
    info["lang_more"] = _lang_tiles(_LANG_MORE_CODES)
    return info


class ExtractBody(BaseModel):
    path: str
    track_id: int


@app.post("/api/mkv/extract")
def mkv_extract(body: ExtractBody):
    f = _video_path(body.path)
    try:
        job = mkv.submit_extract(f, body.track_id, CACHE_DIR)
    except mkv.MkvBusy as e:
        raise HTTPException(409, str(e))
    except mkv.MkvError as e:
        # track_id bestaat niet in dit bestand, of het spoor is niet
        # bewerkbaar (PGS/VobSub): dat is afgekeurde invoer, geen tool-fout.
        raise HTTPException(400, str(e))
    return {"job": job}


@app.get("/api/mkv/job")
def mkv_job(id: str):
    job = mkv.get_job(id)
    if job is None:
        raise HTTPException(404, "Onbekende taak")
    return job


def _srt_path(path: str, hidden_ok: bool = False) -> Path:
    """safe_path plus de extensiecontrole voor een losse ondertitel - dezelfde
    soort controle als _video_path() hierboven, maar dan voor de srt-kant van
    /api/mkv/ingest (blueprint §4, §5)."""
    f = safe_path(path)
    if not f.is_file():
        raise HTTPException(404, f"Niet gevonden: {path}")
    # hidden_ok: a hidden work file can be opened, but never goes to the convert button.
    if f.suffix.lower() != ".srt" and not (hidden_ok and syncfiles.is_hidden_work_name(f.name)):
        raise HTTPException(400, f"Geen .srt-bestand: {path}")
    return f


class IngestBody(BaseModel):
    video_path: str
    srt_path: str
    language: Optional[str] = None
    drop_srt: bool = False


@app.post("/api/mkv/ingest")
def mkv_ingest(body: IngestBody):
    video = _video_path(body.video_path)
    srt = _srt_path(body.srt_path)

    # Blueprint, Veiligheid: "het MKV-pad, het srt-pad, én het AFGELEIDE
    # doelpad ... worden elk apart gecontroleerd, en bovendien wordt
    # gecontroleerd dat de doelmap gelijk is aan de bronmap." mkv.ingest()
    # berekent hetzelfde doelpad (video met .mkv-extensie) zelf nog een keer
    # uit dezelfde, al gevalideerde `video` - dit is een extra, goedkope
    # verdedigingslaag hier, niet de enige controle: _execute_transaction()
    # weigert zelf ook als doel- en bronmap uiteenlopen.
    derived_target = video if video.suffix.lower() == ".mkv" else video.with_suffix(".mkv")
    target = safe_path(str(derived_target))
    if target.parent != video.parent:
        raise HTTPException(403, "Doelmap wijkt af van de bronmap")

    # Asked here as well as in the transaction, to answer this tap with the reason at once.
    # Unknown goes ahead (the guard logs a WARN): the user asked for it on the page.
    state = inuse.playing(video)
    if state["state"] == inuse.PLAYING:
        raise HTTPException(409, f"speelt nu op {state['device']}; probeer het na het kijken")

    try:
        job = mkv.submit_ingest(video, srt, CACHE_DIR, language=body.language,
                                drop_srt=body.drop_srt)
    except mkv.MkvBusy as e:
        raise HTTPException(409, str(e))
    except mkv.MkvLanguageUnknown as e:
        # De afgesproken foutvorm (blueprint §4): de voorkant herkent "code"
        # en klapt de taaltegels open in plaats van een rode melding te tonen.
        raise HTTPException(422, {"code": "language_unknown", "tag": e.tag, "reason": e.reason})
    except mkv.MkvError as e:
        # Onbekende opgelegde taalcode: afgekeurde invoer voor DIT verzoek,
        # dus 400 - submit_ingest() heeft dat al synchroon gecontroleerd vóór
        # de achtergrondtaak start (blueprint §4, Veiligheid).
        raise HTTPException(400, str(e))
    return {"job": job}

# ---------------------------------------------------------------- SYNC and SYNCED

class SyncSource(BaseModel):
    srt_path: Optional[str] = None
    track_id: Optional[int] = None


class SyncBeginBody(BaseModel):
    video_path: str
    source: SyncSource
    # For an embedded track: overrides its label. For a loose srt: only when the name has none.
    language: Optional[str] = None


class SyncSaveBody(SyncBeginBody):
    cues: List[Cue]
    # Only there to be noticed and ignored: a page from before "Inbedden" was a button of its
    # own may still be open and send true. Refusing it would lose the user's work, and obeying
    # it would mux after a tap that only said "save".
    embed: bool = False
    stale_ok: bool = False              # saving from a file of an older release, confirmed


class EmbedNowBody(SyncBeginBody):
    confirm: Optional[str] = None       # "ass_loss"


class Opened:
    """What the page has open, checked: either a loose srt or a track of the video."""

    def __init__(self, video: Path, key: "syncfiles.Key", srt: Optional[Path] = None,
                 name: Optional[str] = None, track_id: Optional[int] = None, tracks: Optional[list] = None):
        self.video, self.key, self.srt, self.name = video, key, srt, name
        self.track_id, self.tracks = track_id, tracks

    @property
    def kind(self) -> str:
        return "srt" if self.track_id is None else "track"

    def __str__(self) -> str:
        return self.name if self.track_id is None else f"embedded track {self.track_id}"


def _identify(video: Path) -> list:
    try:
        return mkv.identify(video)["tracks"]
    except mkv.MkvError as e:
        raise HTTPException(500, str(e))


def _opened(body: SyncBeginBody) -> Opened:
    video = _video_path(body.video_path)
    if (body.source.srt_path is None) == (body.source.track_id is None):
        raise HTTPException(400, "Geef precies een bron op: srt_path of track_id")
    override = None
    if body.language is not None:
        override = lang.normalize(body.language)
        if override is None or override == "und":
            raise HTTPException(400, "Onbekende taalcode")
    if body.source.srt_path is not None:
        given = syncfiles.current(Path(body.source.srt_path))
        srt = _srt_path(str(given), hidden_ok=True)
        # Belongs to this video: next to it under its stem, or in a Subs folder that
        # adopt_target maps to it.
        judged_as = syncfiles.visible_name(given.name)
        if not (given.parent.resolve() == video.parent and lang.detect_srt(video.stem, judged_as)["match"]):
            target = adopt_target(srt)
            if target is None or target.parent != video.parent or not target.name.startswith(video.stem + "."):
                raise HTTPException(400, f"{given.name} hoort niet bij {video.name}")
            judged_as = target.name
        key = syncfiles.key_of_srt(video.stem, judged_as)
        if key is None and override:
            tag = lang.detect_srt(video.stem, judged_as)
            key = syncfiles.Key(override, tag["forced"], tag["hearing_impaired"])
        opened = Opened(video, key, srt=srt, name=given.name)
    else:
        tracks = _identify(video)
        track = next((t for t in tracks if t["id"] == body.source.track_id and t["type"] == "subtitles"), None)
        if track is None:
            raise HTTPException(400, f"Spoor {body.source.track_id} bestaat niet in {video.name}")
        if track["editable"] is False:
            raise HTTPException(400, f"Spoor {track['id']} is niet bewerkbaar: {track['reason'] or 'onbekende reden'}")
        key = syncfiles.key_of_track(track, override)
        opened = Opened(video, key, track_id=track["id"], tracks=tracks)
    if opened.key is None:
        raise HTTPException(422, {"code": "language_unknown"})
    return opened


def _original_cues(opened: Opened) -> Tuple[List[dict], str]:
    """(cues, what they came from) for SYNC: the original of what is open, always from
    disk or the cache, never from the browser."""
    video, key = opened.video, opened.key
    own = opened.kind == "track" and syncfiles.is_own_track(
        next(t for t in opened.tracks if t["id"] == opened.track_id))
    track_id = opened.track_id
    if opened.kind == "srt" and syncfiles.role_of(video.stem, opened.name) in (syncfiles.ORIGINAL, syncfiles.AUTO):
        backup = _checked_orig(opened.srt.with_name(opened.srt.name + ORIG_SUFFIX))
        path = backup or opened.srt
    elif opened.kind == "track" and not own:
        path = None                              # what is open is the original itself
    else:
        try:
            source = syncfiles.files_for(video, key, opened.tracks, prefer=opened.kind)["original"]
        except mkv.MkvError as e:
            raise HTTPException(500, str(e))
        if source is not None:
            path, track_id = source.path, source.track_id
        elif own and not syncfiles.has_original_copy(video, key):
            # Nothing else to start from: this track, kept as a copy that is marked unsure
            # (the convert button names the tracks it adds like ours).
            if not mkv.cache_path(CACHE_DIR, video, track_id).is_file():
                raise HTTPException(409, f"Haal eerst spoor {track_id} uit (open het op de pagina)")
            try:
                path = mkv.keep_original(video, next(t for t in opened.tracks if t["id"] == track_id),
                                         CACHE_DIR, {})
            except mkv.MkvError as e:
                raise HTTPException(500, str(e))
        else:                                    # none, or more than one
            # What is open is our own work; SYNC is never made from changed text.
            raise HTTPException(422, "geen eenduidig origineel voor deze ondertitel gevonden; geen SYNC gemaakt")
    if path is None:
        dest = mkv.cache_path(CACHE_DIR, video, track_id)
        if not dest.is_file():
            if opened.kind == "track" and track_id == opened.track_id:
                raise HTTPException(409, f"Haal eerst spoor {track_id} uit (open het op de pagina)")
            # The original sits in another track than what is open (or a loose work file is
            # open): nothing has extracted that track, and it only reads.
            try:
                mkv.extract(video, track_id, dest)
            except mkv.MkvError as e:
                raise HTTPException(500, str(e))
        path, origin = dest, f"embedded track {track_id}"
    else:
        real = resolve_in_roots(str(path), ALLOWED_ROOTS)
        if real is None or not real.is_file():
            raise HTTPException(400, f"{path.name} wijst buiten de toegelaten mappen of naar niets")
        path, origin = real, real.name
    cues = parse_srt(read_text(path), source=str(path))
    problem = syncfiles.cue_problem(cues)
    if problem:
        raise HTTPException(422, f"bron heeft geen leesbare cues; geen SYNC gemaakt ({problem})")
    return cues, origin


def _write_work_file(video: Path, path: Path, cues: List[dict], create_only: bool = False) -> dict:
    try:
        return syncfiles.write(video, path, cues, create_only=create_only, roots=ALLOWED_ROOTS)
    except syncfiles.SyncPathError as e:
        raise HTTPException(400, str(e))
    except OSError as e:
        log.error("cannot write %s: %s; nothing was changed", path, e)
        raise HTTPException(500, f"{path.name} kon niet geschreven worden: {e.strerror or e}")


def _begin(opened: Opened) -> dict:
    """Makes SYNC if it is not there yet, under its hidden name: nobody is meant to watch it.
    An existing SYNC is never touched, also a visible one from before."""
    try:
        sync = syncfiles.current(syncfiles.sync_path(opened.video, opened.key))
    except syncfiles.SyncNameError as e:
        raise HTTPException(400, str(e))
    if not (sync.exists() or sync.is_symlink()):
        sync = syncfiles.hidden_path(sync)
    out = {"sync": str(sync), "created": False, "key": syncfiles.key_str(opened.key), "from": None}
    if not (sync.is_file() and not sync.is_symlink()):
        cues, origin = _original_cues(opened)
        out["created"] = _write_work_file(opened.video, sync, cues, create_only=True)["created"]
        out["from"] = origin
        if out["created"]:
            syncfiles.note_release(opened.video, sync.name)
            # "embedded track N" is no file and so never an unsure copy
            syncfiles.note_unsure(opened.video, sync.name, mkv.is_unsure_copy(opened.video.with_name(origin)))
            log.info("begin: %s created from %s (%d cues)", sync.name, origin, len(cues))
    return out


@app.post("/api/sync/begin")
def sync_begin(body: SyncBeginBody):
    opened = _opened(body)
    out = _begin(opened)
    out["unsure"] = _sync_unsure(opened.video, Path(out["sync"]).name, opened.key)
    return {**out, "synced_name": _synced_name(opened.video, opened.key)}


def _timing_change(before: Optional[Path], cues: List[dict]) -> str:
    """For the log line of a save: what moved compared with the previous SYNCED, else SYNC."""
    if before is None:
        return "nothing to compare with"
    try:
        old = parse_srt(read_text(before), source=str(before))
    except OSError:
        return "nothing to compare with"
    if len(old) != len(cues):
        return f"cue count {len(old)} -> {len(cues)}"
    first = next((i for i, (a, b) in enumerate(zip(old, cues)) if a["start"] != b["start"]), None)
    if first is None:
        return "no start time changed"
    return f"net {cues[-1]['start'] - old[-1]['start']:+d} ms from cue {first + 1}"


@app.post("/api/sync/save")
async def sync_save(body: SyncSaveBody):
    """Writes SYNCED, then stops whoever plays this video: a player keeps the times it loaded at
    the start, so going on would show the old ones (the user's choice, 2026-12-29). Nothing goes
    in the embedding queue."""
    video, out = await run_in_threadpool(_save_files, body)
    jf = player.Jellyfin(JELLYFIN_URL, JELLYFIN_API_KEY)
    try:
        result = await player.stop_players(jf, lambda: inuse.players(video), player.Config(map_path=_resolved_map))
        if result["stop"] == "stopped":
            await player.show_message(jf, result["tell"], TV_SAVED)
    except Exception as e:  # noqa: BLE001 - the file is written; trouble with a player must not call that a failure
        log.error("save: stopping the player failed (%s)", type(e).__name__)
        result = {"stop": "failed", "device": None}
    if result["stop"] != "none":
        log.info("save: stop: %s%s", result["stop"], f" ({result['device']})" if result["device"] else "")
    return {**out, "stop": result["stop"], "device": result["device"]}


TV_SAVED = "De ondertitel is opgeslagen. Start opnieuw en kies SYNCED."


def _save_files(body: SyncSaveBody) -> Tuple[Path, dict]:
    """Writes SYNCED (and SYNC when it is missing) and nothing else."""
    opened = _opened(body)
    video, key = opened.video, opened.key
    cues = syncfiles.clamp_to_zero(sorted((c.model_dump() for c in body.cues), key=lambda c: c["start"]))
    problem = syncfiles.cue_problem(cues)
    if problem:
        raise HTTPException(400, problem)
    try:
        synced = syncfiles.synced_path(video, key)
    except syncfiles.SyncNameError as e:
        raise HTTPException(400, str(e))
    if (opened.kind == "srt" and not body.stale_ok
            and syncfiles.release_state(video, opened.name) == "stale"):
        raise HTTPException(409, {"code": "stale_confirm"})
    if body.embed:
        log.warning("save: an old page asked to embed along with saving; ignored, only %s is written "
                    "(reload the page)", synced.name)

    # Safety net: SYNC missing for whatever reason. A SYNC that cannot be made must not hold
    # the work back: the original itself is not written by this save.
    sync, sync_error = None, None
    try:
        sync = _begin(opened)["sync"]
    except (HTTPException, OSError) as e:
        sync_error = str(getattr(e, "detail", e))
        log.warning("save: no SYNC for %s (%s); saving SYNCED anyway", synced.name, sync_error)
    before = syncfiles.current(synced)
    change = _timing_change(before if before.is_file() else Path(sync) if sync else None, cues)
    _write_work_file(video, synced, cues)
    syncfiles.note_release(video, synced.name)
    # Saving from SYNCED, loose or embedded, keeps what is noted about it; from anything else
    # it is decided anew.
    if opened.kind == "srt":
        role = syncfiles.role_of(video.stem, opened.name)
    else:
        own = syncfiles.is_own_track(next(t for t in opened.tracks if t["id"] == opened.track_id))
        role = syncfiles.SYNCED if own else None
    if role != syncfiles.SYNCED:
        syncfiles.note_from_auto(video, synced.name, role == syncfiles.AUTO)
    # Whether SYNCED is a translation goes along with what it was saved from: from AUTO it
    # is what AUTO is, from somebody's original it is none. SYNC and SYNCED keep it.
    if role == syncfiles.AUTO:
        syncfiles.note_made(video, synced.name, syncfiles.made_note(video, opened.name) if opened.kind == "srt" else None)
    elif role not in (syncfiles.SYNC, syncfiles.SYNCED):
        syncfiles.note_made(video, synced.name, None)
    if syncfiles.is_from_auto(video, synced.name):
        pending.hide_auto_later(video, key)
    log.info("save: %s (opened: %s), %d cues, %s", synced.name, opened, len(cues), change)
    return video, {"saved": str(synced), "sync": sync, "sync_error": sync_error, "role": syncfiles.SYNCED,
                   "key": syncfiles.key_str(key), "synced_name": synced.name,
                   # a page that was still open reads this field; "off" is what is true for it
                   "embed": {"skipped": "off"}}


# ---------------------------------------------------------------- embed now

def _queue_now(body: EmbedNowBody) -> Tuple[Path, dict]:
    """Every check, then the item in the queue; nothing is stopped here. In the queue first: a
    restart between the two then loses nothing, and a full disk stops no playback for nothing."""
    opened = _opened(body)
    video, key = opened.video, opened.key
    # Any other container becomes an MKV on the way (mkv.submit_embed_srt).
    if video.suffix.lower() != ".mkv" and os.path.lexists(video.with_suffix(".mkv")):
        raise HTTPException(409, f"er staat al een {video.stem}.mkv naast; die wordt niet overschreven")
    try:
        synced = syncfiles.checked_target(video, syncfiles.synced_path(video, key), ALLOWED_ROOTS)
        # the queue keeps the visible name; the content may be in the hidden file
        content = syncfiles.checked_target(video, syncfiles.current(synced), ALLOWED_ROOTS)
    except (syncfiles.SyncNameError, syncfiles.SyncPathError) as e:
        raise HTTPException(400, str(e))
    if not content.is_file():
        raise HTTPException(409, "eerst opslaan: er is nog geen SYNCED voor deze ondertitel")
    # The queue never embeds these, so say it before anything is stopped. No "tap again" as
    # with saving: there is nothing a confirmation could change.
    if syncfiles.release_state(video, synced.name) == "stale":
        raise HTTPException(409, "SYNCED hoort bij een vorige versie van de video; eerst opnieuw opslaan")
    if syncfiles.is_translated(video, synced.name):
        refusal = translate.embed_refusal(video, key, synced.name, _identify(video))
        if refusal:
            raise HTTPException(409, refusal)
    try:
        plan = mkv.embed_plan(video, key)
    except mkv.MkvError as e:
        raise HTTPException(500, str(e))
    matches = plan["matches"]
    if len(matches) > 1:
        raise HTTPException(409, "twee sporen van deze taal ({}); niet te zeggen welk vervangen moet worden"
                            .format(", ".join(str(t["id"]) for t in matches)))
    confirmed = body.confirm == "ass_loss"
    if plan["ass_loss"] and not confirmed:
        raise HTTPException(409, {"code": "ass_confirm", "track": matches[0]["id"]})
    sha = syncfiles.sha256_file(content)
    if sha is None:
        raise HTTPException(500, f"{synced.name} is niet te lezen")
    name = pending.track_name(matches[0]["name"] if matches else None, key.lang3)
    try:
        status = pending.status_for(video, syncfiles.key_str(key), sha)
        if status and status["status"] == "in_mkv" and syncfiles.release_state(video, synced.name) == "same":
            raise HTTPException(409, "zit al in de aflevering")
        if status and status["status"] == "running":
            raise HTTPException(409, "wordt al in de aflevering geplaatst")
        item = pending.enqueue(video, syncfiles.key_str(key), synced, sha, ass_ok=confirmed, now=True,
                               name_of_track=name)
    except OSError as e:
        log.error("embed: cannot use the embedding queue (%s); nothing stopped, nothing embedded", e)
        raise HTTPException(500, "de wachtrij kon niet geschreven worden")
    log.info("embed: %s asked for %s (pending %s), %s", synced.name, video.name, item["id"][:8],
             f"replaces track {matches[0]['id']}" if matches else "as a new track")
    return video, item


@app.post("/api/embed/now")
async def embed_now(body: EmbedNowBody):
    """Stops the players of this video, only because the user tapped "Inbedden"."""
    video, item = await run_in_threadpool(_queue_now, body)
    jf = player.Jellyfin(JELLYFIN_URL, JELLYFIN_API_KEY)
    cfg = player.Config(map_path=_resolved_map)
    result = await player.stop_players(jf, lambda: inuse.players(video), cfg)
    try:
        await run_in_threadpool(pending.stopped, item["id"], result["stop"] in ("none", "stopped"),
                                result["tell"])
    except OSError as e:
        # The item is queued already; only the later messages to the tv are lost.
        log.error("embed: cannot note the stopped sessions (%s)", e)
    if result["stop"] == "stopped":
        await player.show_message(jf, result["tell"], pending.TV_STARTED.format(item["track_name"]))
    log.info("embed: pending %s, stop: %s%s", item["id"][:8], result["stop"],
             f" ({result['device']})" if result["device"] else "")
    return {"pending": item["id"], "stop": result["stop"], "device": result["device"],
            "track_name": item["track_name"]}


@app.get("/api/pending")
def pending_list():
    try:
        items = pending.list_items()
    except OSError as e:
        log.error("cannot read the embedding queue: %s", e)
        raise HTTPException(500, "de wachtrij is niet te lezen")
    for item in items:
        job = mkv.get_job(item["job"]) if item["state"] == "running" and item["job"] else None
        item["percent"] = job["percent"] if job else None
    return {"items": items}


class CancelBody(BaseModel):
    id: str


@app.post("/api/pending/cancel")
def pending_cancel(body: CancelBody):
    if not pending.ID_RE.match(body.id):
        raise HTTPException(400, "Ongeldig id")
    try:
        cancelled = pending.cancel(body.id)
    except OSError as e:
        log.error("cannot write the embedding queue: %s", e)
        raise HTTPException(500, "de wachtrij is niet te lezen")
    if not cancelled:
        raise HTTPException(409, "dit wacht niet meer; er valt niets te annuleren")
    return {"ok": True}


# ---------------------------------------------------------------- audio

def probe(src: Path) -> dict:
    """Codec en duur van het eerste audiospoor."""
    r = subprocess.run([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_name:format=duration",
        "-of", "json", str(src)
    ], capture_output=True, text=True)
    if r.returncode != 0:
        raise HTTPException(500, f"ffprobe faalde op {src.name}")
    d = json.loads(r.stdout or "{}")
    streams = d.get("streams") or []
    if not streams:
        raise HTTPException(400, f"Geen audiospoor in {src.name}")
    codec = streams[0].get("codec_name", "")
    try:
        dur = float((d.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    return {"codec": codec, "duration_ms": int(dur * 1000)}


def cache_key(src: Path) -> str:
    return hashlib.sha1(f"{src}:{src.stat().st_mtime_ns}".encode()).hexdigest()[:16]


def _fps(val: str) -> Optional[float]:
    """ffprobe geeft '24000/1001'; daar willen we 23.976 uit."""
    try:
        num, den = val.split("/")
        den = float(den)
        return round(float(num) / den, 3) if den else None
    except (ValueError, ZeroDivisionError, AttributeError):
        return None


@app.get("/api/video/info")
def video_info(path: str):
    """Framerate van het videospoor - vult het doelveld van de omzetting in - en de duur,
    waaraan de pagina ziet dat een ondertitel veel te weinig regels heeft."""
    src = safe_path(path)
    if not src.is_file():
        raise HTTPException(404, f"Niet gevonden: {path}")
    r = subprocess.run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=r_frame_rate,avg_frame_rate:format=duration",
        "-of", "json", str(src)
    ], capture_output=True, text=True)
    if r.returncode != 0:
        raise HTTPException(500, f"ffprobe faalde op {src.name}")
    found = json.loads(r.stdout or "{}")
    streams = (found.get("streams") or [{}])
    s = streams[0] if streams else {}
    fps = _fps(s.get("avg_frame_rate", "")) or _fps(s.get("r_frame_rate", ""))
    try:
        duration_ms = round(float((found.get("format") or {}).get("duration") or 0) * 1000) or None
    except ValueError:      # ffprobe writes "N/A" when the container does not say
        duration_ms = None
    return {"fps": fps, "duration_ms": duration_ms}


# key -> {state, percent, codec, copy, error, duration_ms}
JOBS: Dict[str, dict] = {}
JOBS_LOCK = threading.Lock()


def run_extract(key: str, src: Path, out: Path, info: dict):
    tmp = out.with_suffix(".tmp.m4a")
    can_copy = info["codec"] in PLAYABLE
    dur = max(1, info["duration_ms"])

    with JOBS_LOCK:
        JOBS[key].update(state="running", percent=0)

    cmd = ["ffmpeg", "-y", "-nostdin", "-i", str(src),
           "-vn", "-sn", "-dn", "-map", "0:a:0"]
    cmd += ["-c:a", "copy"] if can_copy else ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]
    cmd += ["-movflags", "+faststart", "-progress", "pipe:1", "-loglevel", "error", str(tmp)]

    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for line in p.stdout:
            if line.startswith("out_time_ms="):
                try:
                    done = int(line.split("=", 1)[1]) / 1000  # microseconden -> ms
                except ValueError:
                    continue
                with JOBS_LOCK:
                    JOBS[key]["percent"] = min(99, int(done / dur * 100))
        p.wait()
        if p.returncode != 0 or not tmp.exists():
            err = (p.stderr.read() or "").strip()[-300:]
            raise RuntimeError(err or "ffmpeg gaf een fout")
        tmp.rename(out)
        with JOBS_LOCK:
            JOBS[key].update(state="done", percent=100)
    except Exception as e:
        tmp.unlink(missing_ok=True)
        with JOBS_LOCK:
            JOBS[key].update(state="error", error=str(e))


class PrepareBody(BaseModel):
    path: str


@app.post("/api/audio/prepare")
def audio_prepare(body: PrepareBody):
    src = safe_path(body.path)
    if not src.is_file():
        raise HTTPException(404, f"Niet gevonden: {body.path}")

    key = cache_key(src)
    out = CACHE_DIR / f"{key}.m4a"
    if out.exists():
        return {"key": key, "state": "done", "percent": 100, "cached": True}

    with JOBS_LOCK:
        job = JOBS.get(key)
        if job and job["state"] in ("queued", "running"):
            return {"key": key, **job}

    info = probe(src)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    can_copy = info["codec"] in PLAYABLE

    with JOBS_LOCK:
        JOBS[key] = {"state": "queued", "percent": 0, "codec": info["codec"],
                     "copy": can_copy, "error": None,
                     "duration_ms": info["duration_ms"]}

    threading.Thread(target=run_extract, args=(key, src, out, info), daemon=True).start()
    return {"key": key, "state": "queued", "percent": 0,
            "codec": info["codec"], "copy": can_copy}


@app.get("/api/audio/progress")
def audio_progress(key: str):
    if (CACHE_DIR / f"{key}.m4a").exists():
        return {"key": key, "state": "done", "percent": 100}
    with JOBS_LOCK:
        job = JOBS.get(key)
    if not job:
        raise HTTPException(404, "Onbekende taak")
    return {"key": key, **job}


def range_response(f: Path, request: Request, media_type: str):
    size = f.stat().st_size
    rng = request.headers.get("range")
    if not rng:
        return FileResponse(f, media_type=media_type,
                            headers={"Accept-Ranges": "bytes"})
    m = re.match(r"bytes=(\d*)-(\d*)", rng)
    start = int(m.group(1)) if m and m.group(1) else 0
    end = int(m.group(2)) if m and m.group(2) else size - 1
    end = min(end, size - 1)
    length = end - start + 1

    def chunks():
        with open(f, "rb") as fh:
            fh.seek(start)
            left = length
            while left > 0:
                data = fh.read(min(65536, left))
                if not data:
                    break
                left -= len(data)
                yield data

    return StreamingResponse(chunks(), status_code=206, media_type=media_type, headers={
        "Content-Range": f"bytes {start}-{end}/{size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
    })


@app.get("/api/audio")
def audio(key: str, request: Request):
    f = CACHE_DIR / f"{key}.m4a"
    if not f.is_file():
        raise HTTPException(404, "Audio is nog niet uitgepakt")
    return range_response(f, request, "audio/mp4")

# ---------------------------------------------------------------- speler

class SeekBody(BaseModel):
    session_id: str
    position_ms: int


@app.post("/api/player/seek")
async def player_seek(body: SeekBody):
    await jf_post(f"/Sessions/{body.session_id}/Playing/Seek",
                  params={"seekPositionTicks": max(0, body.position_ms) * 10_000})
    return {"ok": True}


# ---------------------------------------------------------------- herladen

class RefreshBody(BaseModel):
    session_id: str
    item_id: str
    saved_path: str
    kind: Literal["srt", "mkv"]
    track_hint: Optional[dict] = None
    method: Literal["auto", "toggle", "replay", "stop-resume"] = "auto"
    manual: bool = False        # sent by the TV Sync button


def _resolved_map(jf_path: str) -> str:
    """Jellyfin's pad naar ons pad, met symlinks opgelost: safe_path() levert een
    opgelost pad, dus de vergelijking moet dat ook zijn."""
    try:
        return str(Path(map_path(jf_path)).resolve())
    except OSError:
        return map_path(jf_path)


class ItemRefreshBody(BaseModel):
    item_id: Optional[str] = None       # known when a session is playing it; else found by video_path
    video_path: str
    saved_path: str                     # the saved srt or the mkv
    kind: Literal["srt", "mkv"]
    track_hint: Optional[dict] = None
    expect: List[List[int]]             # [start_ms, end_ms] of every saved cue


@app.post("/api/item/refresh")
async def item_refresh(body: ItemRefreshBody):
    """Na elke geslaagde save, ook zonder speler: Jellyfin het item laten herlezen en
    wachten tot de ondertitel-URL de opgeslagen tijden geeft. Jellyfin zag een vervangen
    bestand anders pas na ongeveer 60 s (zie player.refresh_item)."""
    if body.item_id is not None and not player.ID_RE.match(body.item_id):
        raise HTTPException(400, "Ongeldig item-id")
    if not body.expect or len(body.expect) > syncfiles.MAX_CUES or any(
            len(c) != 2 or not (0 <= c[0] <= _MAX_MS and 0 <= c[1] <= _MAX_MS) for c in body.expect):
        raise HTTPException(400, "Ongeldige cuelijst")
    def look():
        saved, video = safe_path(body.saved_path), safe_path(body.video_path)
        return saved, video, saved.is_file(), video.is_file()

    saved, video, has_saved, has_video = await run_in_threadpool(look)
    if not has_saved or not has_video:
        raise HTTPException(404, f"Niet gevonden: {body.saved_path if not has_saved else body.video_path}")
    jf = player.Jellyfin(JELLYFIN_URL, JELLYFIN_API_KEY)
    cfg = player.Config(reload_by_client=PLAYER_RELOAD, map_path=_resolved_map)
    try:
        item_id = body.item_id or await player.item_id_for_video(jf, str(video), cfg)
        if not item_id:
            log.warning("item refresh: Jellyfin has no item for %s; the file is saved", video.name)
            return {"ok": False, "reason": "no_item", "message": "Jellyfin kent dit bestand niet (zit het in een bibliotheek?)"}
        req = player.Request("", item_id, str(saved), body.kind, body.track_hint)
        return await player.refresh_item(jf, req, cfg, [(c[0], c[1]) for c in body.expect])
    except player.PlayerError as e:
        raise HTTPException(502, str(e))


# Sessions that are being reloaded right now. No await between the check and the add, so on
# the one event loop this is as good as a lock per session, without a dict that only grows.
_refreshing = set()


@app.post("/api/player/refresh")
async def player_refresh(body: RefreshBody):
    """TV Sync: Jellyfin laten zien dat het bestand veranderd is en de speler die het
    afspeelt de ondertitel opnieuw laten laden. Alleen op een tik op die knop."""
    if not body.manual:
        # A page from before this was a tap-only action may still be open and calls this by
        # itself after saving, which closed the app on an Android TV (measured).
        log.warning("player refresh: refused for an old page; nothing sent to the player")
        raise HTTPException(409, "deze pagina is verouderd; herlaad ze")
    for ident in (body.session_id, body.item_id):
        if not player.ID_RE.match(ident):
            raise HTTPException(400, "Ongeldig sessie- of item-id")
    def look():
        saved = safe_path(body.saved_path)
        return saved, saved.is_file()

    saved, there = await run_in_threadpool(look)
    if not there:
        raise HTTPException(404, f"Niet gevonden: {body.saved_path}")
    jf = player.Jellyfin(JELLYFIN_URL, JELLYFIN_API_KEY)
    req = player.Request(body.session_id, body.item_id, str(saved), body.kind, body.track_hint, body.method)
    if body.session_id in _refreshing:
        raise HTTPException(409, "de tv wordt nog herladen")
    _refreshing.add(body.session_id)
    try:
        return await player.refresh(jf, req, player.Config(reload_by_client=PLAYER_RELOAD, map_path=_resolved_map))
    except player.PlayerError as e:
        if e.kind == "not_seen":
            return {"ok": False, "reason": "not_seen", "message": str(e)}
        raise HTTPException(502, str(e))
    finally:
        _refreshing.discard(body.session_id)


# ---------------------------------------------------------------- uitlijnen

# Vaste bereiken van de menu-instellingen (blueprint, Veiligheid): alles wat
# buiten valt is een 400, niet een stille bijsturing.
_ALIGN_RANGES = {
    "lead": (0, 1000), "tail": (0, 2000), "cps": (10, 30), "max_dur": (2000, 15000), "gap": (0, 500),
    "fast_gap": (0, 2000), "fast_lead": (0, 1000), "window_ms": (5000, 60000),
    "jump_search_ms": (0, 600000),     # 0 = off; the menu offers 0, 2, 5 and 10 minutes
}
# Aligning computes per cue and keeps its own limit; saving and SYNC allow more (syncfiles).
_MAX_CUES, _MAX_MS = 5000, syncfiles.MAX_MS

# "window": every cue is looked for in a window (the measured route); "global": the whole episode
# is written out once and the subtitle laid against it (blueprint 2026-12-18). The choice stays
# "window" until the measurement has decided it; the page can ask for the other per run.
ALIGN_METHODS = ("window", "global")


def _load_align_method() -> str:
    raw = os.environ.get("ALIGN_METHOD", "global").strip() or "global"
    if raw not in ALIGN_METHODS:
        log.warning("ALIGN_METHOD %r is not one of %s, using window", raw[:30], list(ALIGN_METHODS))
        return "window"
    return raw


ALIGN_METHOD = _load_align_method()


def _align_settings(raw: Optional[dict]) -> dict:
    s = {**align_rules.DEFAULTS, "window_ms": 25000, "jump_search_ms": align_job.DEFAULT_JUMP_SEARCH_MS,
         "method": ALIGN_METHOD, "refine": True}
    for key, value in (raw or {}).items():
        if key == "method":
            if value not in ALIGN_METHODS:
                raise HTTPException(400, f"method moet een van {list(ALIGN_METHODS)} zijn")
            s[key] = value
            continue
        if key == "refine":
            if not isinstance(value, bool):
                raise HTTPException(400, "refine moet true of false zijn")
            s[key] = value
            continue
        if key not in _ALIGN_RANGES:
            raise HTTPException(400, f"Onbekende instelling: {str(key)[:30]}")
        lo, hi = _ALIGN_RANGES[key]
        if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
            raise HTTPException(400, f"Instelling {key} moet een geheel getal van {lo} tot {hi} zijn")
        s[key] = value
    return s


class AlignStartBody(BaseModel):
    path: str                              # the video
    # Which subtitle: a loose srt next to the video, or a track in the MKV. The
    # server reads the cues itself (blueprint 2026-12-18, "Origineel van schijf").
    sub_path: Optional[str] = None
    track_id: Optional[int] = None
    # Still accepted for one release so that a page that was opened before the
    # upgrade does not break; ignored, with a WARN.
    cues: Optional[List[Cue]] = None
    from_ms: int = 0
    lang: str
    # Frame-rate conversion (factor on the original's times), for "convert and align
    # again": the page used to scale its own cues, which now no longer reach the server.
    scale: Optional[float] = None
    settings: Optional[dict] = None


ORIG_SUFFIX = ".orig"


def _checked_orig(candidate: Path) -> Optional[Path]:
    """The `.orig` file at `candidate`, or None when there is none. A symlink that
    leaves the media directories (or a dangling one) is refused with a 400: this is
    read as input for a computation, and what it points to was not vetted. Only read."""
    if not (candidate.exists() or candidate.is_symlink()):
        return None
    real = resolve_in_roots(str(candidate), ALLOWED_ROOTS)
    if real is None or not real.is_file():
        raise HTTPException(400, f"{candidate.name} wijst buiten de toegelaten mappen of naar niets")
    return real


def _align_work_file(video: Path, srt: Path) -> Optional[Tuple[Path, str, Optional[List[dict]], Optional[int]]]:
    """For a SYNC or SYNCED file that is open: its original, else SYNC. None means: use
    what is open."""
    key = syncfiles.key_of_srt(video.stem, srt.name)
    if key is None:
        return None
    try:
        found = syncfiles.files_for(video, key)
    except mkv.MkvError as e:
        raise HTTPException(500, str(e))
    original = found["original"]
    if original is not None:
        if original.kind == "track":
            return video, "mkv", None, original.track_id
        path = _checked_orig(original.path)
        if path:
            kind = "orig" if path.name.endswith((ORIG_SUFFIX, ".mkvtrack.orig")) else "srt"
            return path, kind, parse_srt(read_text(path), source=str(path)), None
    sync = _checked_orig(found["sync"]) if found["sync"] else None
    if sync and sync != srt:
        log.warning("align: no single original for %s; aligning from %s", srt.name, sync.name)
        return sync, "sync", parse_srt(read_text(sync), source=str(sync)), None
    log.warning("align: no single original for %s and no SYNC; aligning from the file itself", srt.name)
    return None


def _align_source(video: Path, sub_path: Optional[str], track_id: Optional[int]
                  ) -> Tuple[Path, str, Optional[List[dict]], Optional[int]]:
    """(path of the original, "orig" | "srt" | "mkv" | "sync", cues, track id).

    A SYNC or SYNCED file is never the starting point when its original can be found.

    Order (blueprint 2026-12-18): `<srt>.orig` if it exists, else the srt itself, else
    the track in the MKV. For a track the `.orig` is the one that `mkv.track_orig_path` names;
    only when that is missing is the track extracted, and that takes a while on a big
    MKV, so for kind "mkv" the cues are None here and `align_start` extracts them in
    the background task. Nothing is written."""
    if (sub_path is None) == (track_id is None):
        raise HTTPException(400, "Geef precies een ondertitel op: sub_path (losse srt) of track_id (spoor in de MKV)")
    if sub_path is not None:
        srt = _srt_path(str(syncfiles.current(Path(sub_path))), hidden_ok=True)
        if syncfiles.role_of(video.stem, srt.name) not in (syncfiles.ORIGINAL, syncfiles.AUTO):
            found = _align_work_file(video, srt)
            if found:
                return found
        orig = _checked_orig(srt.with_name(srt.name + ORIG_SUFFIX))
        src, kind = (orig, "orig") if orig else (srt, "srt")
        return src, kind, parse_srt(read_text(src), source=str(src)), None
    try:
        info = mkv.identify(video)
    except mkv.MkvError as e:
        raise HTTPException(500, str(e))
    track = next((t for t in info["tracks"] if t["id"] == track_id), None)
    if track is None:
        raise HTTPException(400, f"Spoor {track_id} bestaat niet in {video.name}")
    if track["editable"] is False:
        raise HTTPException(400, f"Spoor {track_id} is niet bewerkbaar: {track['reason'] or 'onbekende reden'}")
    # A track that is not ours is the original itself (a kept .orig may be of an older release).
    if syncfiles.is_own_track(track):
        key = syncfiles.key_of_track(track)
        source = syncfiles.files_for(video, key, info["tracks"], prefer="track")["original"] if key else None
        orig = _checked_orig(source.path) if source and source.path else None
        if orig is None:
            orig = _checked_orig(mkv.track_orig_path(video, track))
        if orig:
            kind = "orig" if orig.name.endswith((ORIG_SUFFIX, ".mkvtrack.orig")) else "srt"
            return orig, kind, parse_srt(read_text(orig), source=str(orig)), None
        sync = syncfiles.current(syncfiles.sync_path(video, key)) if key else None
        sync = _checked_orig(sync) if sync else None
        if sync:
            return sync, "sync", parse_srt(read_text(sync), source=str(sync)), None
    return video, "mkv", None, track_id


def _remote_place():
    """(Place of None, reden waarom niet). Het token wordt per taak gelezen, zodat een
    vervangen token zonder herstart werkt; een bestand dat voor anderen leesbaar is, telt niet."""
    if not ALIGN_REMOTE_URL:
        return None, None
    try:
        p = Path(ALIGN_REMOTE_TOKEN_FILE)
        if p.stat().st_mode & 0o077:
            log.error("align: %s is readable by others (mode %o); not using the GPU machine. Fix: chmod 600 %s",
                      p, p.stat().st_mode & 0o777, p)
            return None, "tokenbestand te ruim leesbaar"
        token = p.read_text().strip()
    except OSError as e:
        log.error("align: cannot read the token file %r (%s); not using the GPU machine", ALIGN_REMOTE_TOKEN_FILE, e.strerror)
        return None, "tokenbestand ontbreekt"
    return align_job.Place(align_job.REMOTE, ALIGN_REMOTE_URL, token), None


def _local_place():
    return align_job.Place(align_job.LOCAL, "http://worker", uds=ALIGN_LOCAL_SOCKET, read_timeout_s=300)


@app.get("/api/align/where")
def align_where():
    """Waar zou nu gerekend worden? Dezelfde controle als bij het starten (1 s)."""
    remote, problem = _remote_place()
    # `method`: what the server uses when the page does not choose (ALIGN_METHOD). On the CPU
    # that is always the window route: the global route there falls back to it (align_job.execute).
    if remote is None:
        local = align_job.local_label()
        return {"place": align_job.LOCAL, "label": f"{local} ({problem})" if problem else local, "method": "window"}
    try:
        align_job.health(remote)
    except align_job.PlaceFailed as e:
        return {"place": align_job.LOCAL, "label": f"{align_job.local_label()} ({align_job._fallback_reason(e)})",
                "method": "window"}
    return {"place": align_job.REMOTE, "label": align_job.remote_label(), "method": ALIGN_METHOD}


@app.post("/api/align/start")
def align_start(body: AlignStartBody):
    f = _video_path(body.path)
    if lang.normalize(body.lang) != "eng":
        raise HTTPException(400, "Uitlijnen werkt alleen op Engelse ondertitels")
    if body.cues is not None:
        log.warning("align: the request carries %d cues; they are ignored, the cues are read from disk "
                    "(an old page is open; reload it)", len(body.cues))
    if not 0 <= body.from_ms <= _MAX_MS:
        raise HTTPException(400, "from_ms buiten bereik")
    if body.scale is not None and not 0.8 <= body.scale <= 1.25:
        raise HTTPException(400, "scale moet tussen 0,8 en 1,25 liggen")
    settings = _align_settings(body.settings)
    source, kind, cues, track_id = _align_source(f, body.sub_path, body.track_id)
    flac = CACHE_DIR / f"{cache_key(f)}.align.flac"

    def check(found: List[dict]) -> List[dict]:
        # The same limits as before, now on what is on disk instead of what the browser sent.
        if not 1 <= len(found) <= _MAX_CUES:
            raise RuntimeError(f"Uitlijnen kan 1 tot {_MAX_CUES} cues aan; {source.name} heeft er {len(found)}. "
                               f"Verschuiven en opslaan werken wel.")
        if any(not (0 <= c["start"] <= _MAX_MS and 0 <= c["end"] <= _MAX_MS) for c in found):
            raise RuntimeError(f"{source.name} heeft een cue met een tijd buiten 0 tot 6 uur")
        if body.scale:
            found = [{**c, "start": round(c["start"] * body.scale), "end": round(c["end"] * body.scale)} for c in found]
        return found

    if cues is not None:
        # Fail now, with a 400, not as a task that turns into an error a second later.
        try:
            cues = check(cues)
        except RuntimeError as e:
            raise HTTPException(400, str(e))

    def work(job: dict) -> None:
        nonlocal cues
        if cues is None:
            job["phase"] = "ondertitel uit de MKV halen"
            dest = mkv.cache_path(CACHE_DIR, f, track_id)
            if not dest.is_file():
                mkv.extract(f, track_id, dest, job=job)
            cues = check(parse_srt(read_text(dest), source=str(dest)))
        job["align_cues"], job["align_settings"] = cues, settings
        remote, problem = _remote_place()
        align_job.execute(job, src=f, cues=cues, from_ms=body.from_ms, window_ms=settings["window_ms"],
                          settings=settings, flac=flac, remote=remote, remote_problem=problem,
                          local=_local_place())

    try:
        job = mkv.submit_task("align", f, CACHE_DIR, work)
    except mkv.MkvBusy as e:
        raise HTTPException(409, str(e))
    log.info("align: %s, subtitle from %s (%s)", f.name, source.name, kind)
    return {"job": job["id"], "source": kind}


@app.get("/api/align/job")
def align_job_state(id: str, rows: bool = False):
    job = mkv.get_job(id)
    if job is None or job.get("kind") != "align":
        raise HTTPException(404, "Onbekende taak")
    results = dict(job.get("results") or {})
    out = {k: job.get(k) for k in ("id", "state", "percent", "phase", "error", "started", "finished",
                                   "place", "place_label", "reason", "total", "shape")}
    out["done"] = len(results)
    # De regels kosten werk (en 60 kB) per aanroep; de pagina vraagt ze alleen als ze ze nodig heeft,
    # in elk geval bij het einde ("Gedeeltelijk overnemen" ook na een fout).
    if (rows or job["state"] in ("done", "error")) and job.get("align_cues"):
        out["rows"] = align_rules.apply(job["align_cues"], results, job.get("align_settings"))
        # The cues the rows belong to: the page shows and takes over these, not its own.
        out["cues"] = job["align_cues"]
    return out

# ---------------------------------------------------------------- ondertitel uit geluid

# The worker ends a CPU job after 3 hours, and a CPU run takes about 1.2 times the duration.
_AUTO_CPU_MAX_MS = (2 * 60 + 15) * 60 * 1000
# The status of the last run per video, for the page; kept in memory, so gone after a restart.
_AUTO_KEEP = 50
_auto_runs: Dict[str, dict] = {}
_auto_stops: Dict[str, threading.Event] = {}
_auto_lock = threading.Lock()


class AutosubStartBody(BaseModel):
    path: str
    place: Literal["gpu", "cpu"]
    redo: StrictBool = False


class AutosubStopBody(BaseModel):
    path: str


def _first_audio(video: Path) -> Tuple[Optional[str], float]:
    """(language tag of the first audio track, duration in s), from the file, never the request."""
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                        "stream=index:stream_tags=language:format=duration", "-of", "json", str(video)],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise HTTPException(500, f"ffprobe faalde op {video.name}")
    found = json.loads(r.stdout or "{}")
    streams = found.get("streams") or []
    if not streams:
        raise HTTPException(400, f"Geen audiospoor in {video.name}")
    try:
        duration_s = float((found.get("format") or {}).get("duration") or 0)
    except ValueError:      # "N/A"
        duration_s = 0.0
    if not duration_s > 0:
        raise HTTPException(400, f"De duur van {video.name} is niet te lezen")
    return (streams[0].get("tags") or {}).get("language"), duration_s


@app.post("/api/autosub/start")
def autosub_start(body: AutosubStartBody):
    video = _video_path(body.path)
    tag, duration_s = _first_audio(video)
    if tag and tag.lower() != "und" and lang.normalize(tag) != "eng":
        raise HTTPException(400, "Het eerste geluidsspoor is niet Engels")
    try:
        target = syncfiles.auto_path(video, autosub.KEY)
        syncfiles.checked_target(video, target, ALLOWED_ROOTS)
    except (syncfiles.SyncNameError, syncfiles.SyncPathError) as e:
        raise HTTPException(400, str(e))
    if syncfiles.current(target).exists() and not body.redo:
        raise HTTPException(409, "Er is al een automatische ondertitel")
    cpu = body.place == "cpu"
    if cpu and duration_s * 1000 > _AUTO_CPU_MAX_MS:
        raise HTTPException(400, "Op CPU kan dit alleen tot 2 uur en 15 minuten")
    if cpu:
        place, problem = _local_place(), None
    else:
        place, problem = _remote_place()
    status = {"id": "", "kind": "autosub", "state": "running", "place": align_job.LOCAL if cpu else align_job.REMOTE,
              "place_label": align_job.local_label() if cpu else align_job.remote_label(), "phase": "starten",
              "percent": 0, "reason": None, "file": None, "path": None, "cues": None, "jellyfin": None}
    stop = threading.Event()
    jf = player.Jellyfin(JELLYFIN_URL, JELLYFIN_API_KEY)
    cfg = player.Config(map_path=_resolved_map)

    def work(job: dict) -> None:
        status["id"] = job["id"][:32]
        autosub.run(status, video=video, place=place, place_name=status["place"], problem=problem,
                    flac=CACHE_DIR / f"{cache_key(video)}.align.flac", duration_s=duration_s, redo=body.redo,
                    roots=ALLOWED_ROOTS, stop=stop,
                    refresh=lambda v, saved, cues: autosub.refresh_jellyfin(jf, cfg, v, saved, cues))

    return _start_run("autosub", video, status, stop, work)


def _start_run(kind: str, video: Path, status: dict, stop: threading.Event, work) -> dict:
    """One task at a time; its status is kept per video for /api/autosub/job."""
    with _auto_lock:
        try:
            mkv.submit_task(kind, video, CACHE_DIR, work)
        except mkv.MkvBusy:
            raise HTTPException(409, "Er loopt al een taak")
        _auto_runs.pop(str(video), None)
        while len(_auto_runs) >= _AUTO_KEEP:
            oldest = next(iter(_auto_runs))
            _auto_runs.pop(oldest)
            _auto_stops.pop(oldest, None)
        _auto_runs[str(video)], _auto_stops[str(video)] = status, stop
    return {"job": dict(status)}


@app.get("/api/autosub/job")
def autosub_job(path: str):
    video = safe_path(path)
    with _auto_lock:
        status = _auto_runs.get(str(video))
    return dict(status) if status else {"state": None}


@app.post("/api/autosub/stop")
def autosub_stop(body: AutosubStopBody):
    video = safe_path(body.path)
    with _auto_lock:
        status, stop = _auto_runs.get(str(video)), _auto_stops.get(str(video))
    if not status or status["state"] != "running":
        raise HTTPException(409, "Er loopt niets voor deze video")
    stop.set()
    return {"ok": True}

# ---------------------------------------------------------------- vertalen

class TranslateSource(BaseModel):
    srt_path: Optional[str] = None
    track_id: Optional[int] = None
    audio: Optional[StrictBool] = None


class TranslateStartBody(BaseModel):
    path: str
    target: Literal["nld", "eng"]
    source: Optional[TranslateSource] = None        # None: the server chooses
    redo: StrictBool = False
    sounds: StrictBool = False                      # True: keep "[door slams]" and "NAME:"


def _translate_facts(video: Path) -> Tuple[float, Optional[str], bool, list]:
    """(duration in s, spoken language of ours or None, whether there is audio, tracks)."""
    try:
        tag, duration_s = _first_audio(video)
        has_audio = True
    except HTTPException as e:
        if e.status_code != 400:
            raise
        tag, duration_s, has_audio = None, 0.0, False
    spoken = lang.normalize(tag) if tag else None
    tracks = _identify(video) if video.suffix.lower() == ".mkv" else []
    return duration_s, None if spoken == "und" else spoken, has_audio, tracks


def _audio_problem() -> Tuple[Optional["align_job.Place"], Optional[str]]:
    """The GPU machine, and why it cannot write audio out now. One second at most."""
    remote, problem = _remote_place()
    if remote is None:
        return None, problem or "geen GPU-machine ingesteld"
    try:
        align_job.health(remote, check_busy=False)
    except align_job.PlaceFailed as e:
        return remote, align_job._fallback_reason(e)
    return remote, None


def _cast_of(video: Path) -> List[str]:
    """The role names of this video and its series, for the names in a translation. Only
    reads; [] when Jellyfin cannot say, the text itself then has to do."""
    jf = player.Jellyfin(JELLYFIN_URL, JELLYFIN_API_KEY)
    cfg = player.Config(map_path=_resolved_map)

    async def look() -> List[str]:
        item = await player.item_id_for_video(jf, str(video), cfg)
        roles: List[str] = []
        for _ in range(2):          # the episode, then its series: the regulars are listed there
            if not item or not player.ID_RE.match(str(item)):
                break
            d = await jf.call("GET", "/Items", params={"ids": item, "fields": "People"}) or {}
            found = next(iter(d.get("Items") or []), {})
            roles += [str(p.get("Role") or "") for p in found.get("People") or []]
            item = found.get("SeriesId")
        return roles[:1000]

    try:
        return asyncio.run(look())
    except Exception as e:  # noqa: BLE001 - without a cast the translation still works
        log.info("translate: no cast from Jellyfin for %s (%s)", video.name, type(e).__name__)
        return []


def _source_item(s: "translate.Source") -> dict:
    return {"id": s.id, "label": s.label, "lang": s.lang, "role": s.role, "reason": s.reason, "late": s.late,
            "srt_path": str(s.path) if s.path else None, "track_id": s.track_id, "audio": s.kind == "audio"}


@app.get("/api/translate/options")
def translate_options(path: str):
    """Reads only."""
    video = _video_path(path)
    duration_s, spoken, has_audio, tracks = _translate_facts(video)
    _, problem = _audio_problem() if has_audio else (None, None)
    found = translate.sources(video, duration_s, spoken, tracks, CACHE_DIR, ALLOWED_ROOTS, problem, has_audio)
    targets = {}
    for target in translate_text.TARGETS:
        offered = [s for s in found if s.lang != target]
        targets[target] = {**translate.state_of(video, target, duration_s, tracks),
                           "sources": [_source_item(s) for s in offered],
                           "best": next((s.id for s in offered if translate.usable_for(s, target)), None)}
    return {"targets": targets}


@app.post("/api/translate/start")
def translate_start(body: TranslateStartBody):
    video = _video_path(body.path)
    try:
        syncfiles.checked_target(video, translate.auto_name(video, body.target), ALLOWED_ROOTS)
    except (syncfiles.SyncNameError, syncfiles.SyncPathError) as e:
        raise HTTPException(400, str(e))
    duration_s, spoken, has_audio, tracks = _translate_facts(video)
    state = translate.state_of(video, body.target, duration_s, tracks)
    if state["blocked"]:
        raise HTTPException(409, state["blocked"])
    if state["auto"] and not body.redo:
        raise HTTPException(409, "Er is al een AUTO-ondertitel in die taal")

    wanted = None
    if body.source is not None:
        given = [k for k, v in body.source.model_dump().items() if v is not None and v is not False]
        if len(given) != 1:
            raise HTTPException(400, "Geef precies een bron op: srt_path, track_id of audio")
        if body.source.srt_path is not None:
            wanted = f"srt:{safe_path(str(syncfiles.current(Path(body.source.srt_path))))}"
        elif body.source.track_id is not None:
            wanted = f"track:{body.source.track_id}"
        else:
            wanted = "audio"
    remote, problem = _audio_problem() if has_audio else (None, None)
    found = translate.sources(video, duration_s, spoken, tracks, CACHE_DIR, ALLOWED_ROOTS, problem, has_audio)
    if wanted:
        source = next((s for s in found if s.id == wanted), None)
        if source is None:
            raise HTTPException(400, f"Die bron hoort niet bij {video.name}")
        if source.reason or source.lang == body.target:
            raise HTTPException(400, f"{source.label}: {source.reason or 'al in die taal'}")
    else:
        source = next((s for s in found if translate.usable_for(s, body.target)), None)
        if source is None:
            raise HTTPException(400, "Geen bruikbare bron" + (f" ({problem})" if problem else ""))

    here = align_job.local_label()
    status = {"id": "", "kind": "translate", "state": "running", "place": align_job.LOCAL, "place_label": here,
              "phase": "starten", "percent": 0, "reason": None, "file": None, "path": None, "cues": None,
              "jellyfin": None, "target": body.target, "source_label": source.label, "check": [], "check_total": 0}
    stop = threading.Event()
    jf = player.Jellyfin(JELLYFIN_URL, JELLYFIN_API_KEY)
    cfg = player.Config(map_path=_resolved_map)
    job = translate.Job(
        video=video, target=body.target, chosen=wanted, redo=body.redo, sounds=body.sounds, duration_s=duration_s,
        spoken=spoken, cache_dir=CACHE_DIR, roots=ALLOWED_ROOTS, flac=CACHE_DIR / f"{cache_key(video)}.align.flac",
        local=_local_place(), remote=remote, remote_problem=problem, cast=_cast_of,
        refresh=lambda v, saved, cues: autosub.refresh_jellyfin(jf, cfg, v, saved, cues))

    def work(task: dict) -> None:
        status["id"] = task["id"][:32]
        translate.run(status, job, stop)

    return _start_run("translate", video, status, stop, work)
