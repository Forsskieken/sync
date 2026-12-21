#!/usr/bin/env python3
"""
sync - ondertitels bijregelen vanuit de zetel.

Leest de actieve Jellyfin-sessie, laadt de bijhorende .srt van schijf,
schrijft aangepaste tijden terug, en laat de speler het spoor herladen.
"""

import hashlib
import json
import logging
import os
import shutil
import re
import subprocess
import threading
from pathlib import Path
from typing import Dict, List, Literal, Optional, Tuple

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

import align_job
import align_rules
import lang
import mkv
import player
from paths import allowed_roots, resolve_in_roots
from subs import adopt_target, find_srts, parse_srt, read_text, write_srt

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
_OWN = ("sync", "subs", "paths", "lang", "mkv", "convert", "notify", "align")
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

app = FastAPI(title="sync")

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

    subs = []
    try:
        subs = find_srts(safe_path(local), include_sub_dirs=True)
    except HTTPException:
        pass

    return {
        "playing": True,
        "session_id": s.get("Id"),
        "device": s.get("DeviceName") or s.get("Client"),
        "item_id": item.get("Id"),
        "name": name,
        "position_ms": int((state.get("PositionTicks") or 0) / 10_000),
        "runtime_ms": int((item.get("RunTimeTicks") or 0) / 10_000),
        "paused": bool(state.get("IsPaused")),
        "subtitle_index": state.get("SubtitleStreamIndex"),
        "video_path": local,
        "subtitles": subs,
    }


@app.get("/api/subtitle")
def subtitle(path: str):
    f = safe_path(path)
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


class SaveBody(BaseModel):
    path: str
    cues: List[Cue]
    # The video this srt belongs to: when given (and it is an MKV) the saved srt is also
    # embedded as a track (requirement: every subtitle is embedded when saved).
    video_path: Optional[str] = None
    # Embed even without video_path: the server then looks for the video next to the srt. The
    # page only knows the video in TV mode; a srt opened by browsing (the phone) has none.
    embed: bool = False


def _sibling_video(srt: Path) -> Optional[Path]:
    """The one video in the srt's folder whose name the srt starts with ("Show - S01E19.mkv" for
    "Show - S01E19.- 1x19 - Title.en.srt"); None when there is none or more than one."""
    hits = [v for v in srt.parent.iterdir()
            if v.is_file() and not v.is_symlink() and v.suffix.lower() in mkv.VIDEO_EXTENSIONS
            and srt.name.startswith(v.stem + ".")]
    return hits[0] if len(hits) == 1 else None


@app.post("/api/subtitle/save")
def subtitle_save(body: SaveBody):
    f = safe_path(body.path)
    if not f.is_file():
        raise HTTPException(404, f"Niet gevonden: {body.path}")
    adopted = None
    target = adopt_target(f)
    if target is not None:
        # A srt from a Subs folder: saved next to the video under a proper name, so the tool
        # and Jellyfin find it; the original in Subs stays as it was (it is the backup).
        target = safe_path(str(target))
        if target.exists():
            raise HTTPException(409, f"{target.name} bestaat al naast de video; open die in plaats van {f.parent.name}/{f.name}")
        shutil.copyfile(f, target)
        adopted, f = str(f), target
    video = _video_path(body.video_path) if body.video_path else None
    if video is None and body.embed:
        found = _sibling_video(f)
        video = _video_path(str(found)) if found is not None else None
    cues = sorted((c.model_dump() for c in body.cues), key=lambda c: c["start"])
    backup = write_srt(f, cues)
    out = {"saved": str(f), "backup": str(backup), "cues": len(cues)}
    if adopted:
        out["adopted_from"] = adopted
    if video is not None:
        out["video"] = str(video)
        out["embed"] = _embed_after_save(video, f)
    elif body.embed:
        out["embed"] = {"skipped": "geen video naast de srt gevonden om in te bedden"}
    return out


def _embed_after_save(video: Path, srt: Path) -> dict:
    """{"job": id} when embedding started, else {"skipped"|"error": reason}. The srt
    is already saved at this point and stays; a refused or failed embedding is shown
    to the user but never turns the save into an error."""
    if video.suffix.lower() != ".mkv":
        return {"skipped": "geen MKV: inbedden vraagt omzetten (de omzetknop)"}
    try:
        job = mkv.submit_embed_srt(video, srt, CACHE_DIR)
    except mkv.MkvBusy as e:
        log.warning("embed: %s saved but not embedded, busy with %s", srt.name, e)
        return {"error": f"Opgeslagen als srt, maar niet ingebed: er loopt al een taak ({e})"}
    except mkv.MkvLanguageUnknown:
        log.warning("embed: %s saved but not embedded, language unknown", srt.name)
        return {"error": "Opgeslagen als srt, maar niet ingebed: de taal van de srt is niet te bepalen (zet .en of .nl in de naam)"}
    except mkv.MkvError as e:
        log.warning("embed: %s saved but not embedded: %s", srt.name, e)
        return {"error": f"Opgeslagen als srt, maar niet ingebed: {e}"}
    return {"job": job["id"]}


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
            vids.append({"name": f.name, "path": str(f), "subtitles": find_srts(f, include_sub_dirs=True)})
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


class SaveMkvBody(BaseModel):
    path: str
    track_id: int
    cues: List[Cue]
    # Ontbreekt dit veld, dan laat mkv.replace_subtitle taal, spoornaam en de
    # default/forced/hearing-impaired-vlaggen van het OUDE spoor ongemoeid
    # (blueprint §4: "language ontbreekt = taal en vlaggen van het oude spoor
    # behouden").
    language: Optional[str] = None


@app.post("/api/mkv/save")
def mkv_save(body: SaveMkvBody):
    f = _video_path(body.path)
    # Zelfde sortering als /api/subtitle/save: de cues gaan in tijdsorde de
    # mux in, ongeacht in welke volgorde de voorkant ze aanleverde.
    cues = sorted((c.model_dump() for c in body.cues), key=lambda c: c["start"])
    try:
        job = mkv.submit_replace_subtitle(f, body.track_id, cues, CACHE_DIR,
                                          language=body.language)
    except mkv.MkvBusy as e:
        raise HTTPException(409, str(e))
    except mkv.MkvError as e:
        # track_id die niet bestaat, een niet-bewerkbaar spoor (PGS/VobSub) of
        # een taalcode die lang.normalize() niet kent: alle drie afgekeurde
        # invoer voor DIT verzoek, dus 400 - submit_replace_subtitle() heeft
        # dat al synchroon gecontroleerd vóór de achtergrondtaak start
        # (blueprint §4, Veiligheid).
        raise HTTPException(400, str(e))
    return {"job": job}


def _srt_path(path: str) -> Path:
    """safe_path plus de extensiecontrole voor een losse ondertitel - dezelfde
    soort controle als _video_path() hierboven, maar dan voor de srt-kant van
    /api/mkv/ingest (blueprint §4, §5)."""
    f = safe_path(path)
    if not f.is_file():
        raise HTTPException(404, f"Niet gevonden: {path}")
    if f.suffix.lower() != ".srt":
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
    """Framerate van het videospoor - vult het doelveld van de omzetting in."""
    src = safe_path(path)
    if not src.is_file():
        raise HTTPException(404, f"Niet gevonden: {path}")
    r = subprocess.run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=r_frame_rate,avg_frame_rate",
        "-of", "json", str(src)
    ], capture_output=True, text=True)
    if r.returncode != 0:
        raise HTTPException(500, f"ffprobe faalde op {src.name}")
    streams = (json.loads(r.stdout or "{}").get("streams") or [{}])
    s = streams[0] if streams else {}
    fps = _fps(s.get("avg_frame_rate", "")) or _fps(s.get("r_frame_rate", ""))
    return {"fps": fps}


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
    if not body.expect or len(body.expect) > _MAX_CUES or any(
            len(c) != 2 or not (0 <= c[0] <= _MAX_MS and 0 <= c[1] <= _MAX_MS) for c in body.expect):
        raise HTTPException(400, "Ongeldige cuelijst")
    saved, video = safe_path(body.saved_path), safe_path(body.video_path)
    if not saved.is_file() or not video.is_file():
        raise HTTPException(404, f"Niet gevonden: {body.saved_path if not saved.is_file() else body.video_path}")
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


@app.post("/api/player/refresh")
async def player_refresh(body: RefreshBody):
    """Na een geslaagde save: Jellyfin laten zien dat het bestand veranderd is en
    de speler die het afspeelt de ondertitel opnieuw laten laden. De pagina beslist
    of dit aangeroepen wordt (zo kan de gebruiker het per keer uitzetten); dit is dezelfde
    route als de herlaadknop."""
    for ident in (body.session_id, body.item_id):
        if not player.ID_RE.match(ident):
            raise HTTPException(400, "Ongeldig sessie- of item-id")
    saved = safe_path(body.saved_path)
    if not saved.is_file():
        raise HTTPException(404, f"Niet gevonden: {body.saved_path}")
    jf = player.Jellyfin(JELLYFIN_URL, JELLYFIN_API_KEY)
    req = player.Request(body.session_id, body.item_id, str(saved), body.kind, body.track_hint, body.method)
    try:
        return await player.refresh(jf, req, player.Config(reload_by_client=PLAYER_RELOAD, map_path=_resolved_map))
    except player.PlayerError as e:
        if e.kind == "not_seen":
            return {"ok": False, "reason": "not_seen", "message": str(e)}
        raise HTTPException(502, str(e))


# ---------------------------------------------------------------- uitlijnen

# Vaste bereiken van de menu-instellingen (blueprint, Veiligheid): alles wat
# buiten valt is een 400, niet een stille bijsturing.
_ALIGN_RANGES = {
    "lead": (0, 1000), "tail": (0, 2000), "cps": (10, 30), "max_dur": (2000, 15000), "gap": (0, 500),
    "fast_gap": (0, 2000), "fast_lead": (0, 1000), "window_ms": (5000, 60000),
    "jump_search_ms": (0, 600000),     # 0 = off; the menu offers 0, 2, 5 and 10 minutes
}
_MAX_CUES, _MAX_TEXT, _MAX_MS = 5000, 500, 6 * 3600 * 1000

# "window": every cue is looked for in a window (the measured route); "global": the whole episode
# is written out once and the subtitle laid against it (blueprint 2026-12-18). The choice stays
# "window" until the measurement has been judged; the page can ask for the other per run.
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


def _align_source(video: Path, sub_path: Optional[str], track_id: Optional[int]) -> Tuple[Path, str, Optional[List[dict]]]:
    """(path of the original, "orig" | "srt" | "mkv", cues).

    Order (blueprint 2026-12-18): `<srt>.orig` if it exists, else the srt itself, else
    the track in the MKV. For a track the `.orig` is the one that `mkv.track_orig_path` names;
    only when that is missing is the track extracted, and that takes a while on a big
    MKV, so for kind "mkv" the cues are None here and `align_start` extracts them in
    the background task. Nothing is written."""
    if (sub_path is None) == (track_id is None):
        raise HTTPException(400, "Geef precies een ondertitel op: sub_path (losse srt) of track_id (spoor in de MKV)")
    if sub_path is not None:
        srt = _srt_path(sub_path)
        orig = _checked_orig(srt.with_name(srt.name + ORIG_SUFFIX))
        src, kind = (orig, "orig") if orig else (srt, "srt")
        return src, kind, parse_srt(read_text(src), source=str(src))
    try:
        info = mkv.identify(video)
    except mkv.MkvError as e:
        raise HTTPException(500, str(e))
    track = next((t for t in info["tracks"] if t["id"] == track_id), None)
    if track is None:
        raise HTTPException(400, f"Spoor {track_id} bestaat niet in {video.name}")
    if track["editable"] is False:
        raise HTTPException(400, f"Spoor {track_id} is niet bewerkbaar: {track['reason'] or 'onbekende reden'}")
    orig = _checked_orig(mkv.track_orig_path(video, track))
    if orig:
        return orig, "orig", parse_srt(read_text(orig), source=str(orig))
    return video, "mkv", None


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
    source, kind, cues = _align_source(f, body.sub_path, body.track_id)
    flac = CACHE_DIR / f"{cache_key(f)}.align.flac"

    def check(found: List[dict]) -> List[dict]:
        # The same limits as before, now on what is on disk instead of what the browser sent.
        if not 1 <= len(found) <= _MAX_CUES:
            raise RuntimeError(f"Aantal cues moet 1 tot {_MAX_CUES} zijn (gevonden: {len(found)}) in {source.name}")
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
            dest = mkv.cache_path(CACHE_DIR, f, body.track_id)
            if not dest.is_file():
                mkv.extract(f, body.track_id, dest, job=job)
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
