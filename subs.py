#!/usr/bin/env python3
"""
subs.py - lezen en schrijven van SubRip-ondertitels.

Staat los van app.py omdat mkv.py en convert.py dezelfde functies nodig hebben
en app.py niet mogen importeren: dat zou een kringimport geven en zou FastAPI
de CLI in trekken. Deze module kent daarom geen HTTP en geen FastAPI; fouten
gaan als gewone uitzonderingen naar boven.
"""

import logging
import re
from pathlib import Path
from typing import List, Optional

import lang

log = logging.getLogger("subs")

# ---------------------------------------------------------------- srt

def tc_to_ms(tc: str) -> int:
    tc = tc.strip().replace(".", ",")
    h, m, rest = tc.split(":")
    s, ms = rest.split(",")
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(ms)


def ms_to_tc(ms: float) -> str:
    ms = max(0, int(round(ms)))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def read_text(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


# De blokscheiding van SubRip: een regelovergang, een regel die niets dan
# witruimte bevat, en weer een regelovergang. \s dekt daarbij meer dan spatie en
# tab - ook \f, \v en Unicode-witruimte zoals U+00A0 - en render_srt moet exact
# hetzelfde patroon inklappen, anders schrijft de ene kant iets weg wat de
# andere kant weer als twee blokken leest.
_BLOCK_SPLIT = re.compile(r"\n\s*\n")
# Losse \r en \r\n worden eerst LF; oude Mac-bestanden en Windows-bestanden
# splitsen daarna op precies dezelfde plaatsen.
_CR = re.compile(r"\r\n?")


def parse_srt(text: str, source: str = "") -> List[dict]:
    """Leest srt-tekst. `source` is alleen een naam voor de logregel.

    Blokken zonder tijdstempel worden weggegooid - dat is bestaand gedrag en
    blijft zo, maar het verlies wordt geteld en gemeld. Hier gebeurt het
    namelijk: een lege regel middenin een cue maakt van de staart een blok
    zonder tijdstempel, en zonder deze meting merkt niemand dat de tekst na die
    lege regel weg is (blueprint, Opbouw 3: "de srt die de mux in gaat").
    """
    text = _CR.sub("\n", text)
    cues = []
    blocks = 0
    for block in _BLOCK_SPLIT.split(text.strip()):
        if not block.strip():
            continue
        blocks += 1
        lines = block.split("\n")
        ti = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if ti is None:
            continue
        try:
            left, right = lines[ti].split("-->")[:2]
            start = tc_to_ms(left)
            end = tc_to_ms(right.strip().split()[0])
        except (ValueError, IndexError):
            continue
        cues.append({
            "start": start,
            "end": end,
            "text": "\n".join(lines[ti + 1:]).strip(),
        })
    if blocks > len(cues):
        log.warning(
            "%s: %d blok(ken) in de bron, %d cues gelezen - %d blok(ken) zonder "
            "bruikbaar tijdstempel weggegooid (meestal een lege regel middenin "
            "een cue; opslaan schrijft de ingekorte tekst terug)",
            source or "<tekst zonder naam>", blocks, len(cues), blocks - len(cues))
    return cues


# Een lege regel binnen een cuetekst is het blokscheidingsteken van SubRip:
# parse_srt splitst er op, en de helft na die lege regel houdt geen tijdstempel
# over en verdwijnt bij het teruglezen. Dat sluimert al sinds het begin; het
# wordt scherper zodra deze srt de invoer van een mux is, want dan zit het
# verlies meteen in het mediabestand zelf.
#
# Dit is bewust _BLOCK_SPLIT zelf en geen eigen, engere regex: wat de leeskant
# als blokgrens ziet moet de schrijfkant inklappen, anders blijft er precies
# tussen de twee patronen in een geval over dat wél breekt. \s* is gulzig, dus
# een rij van meerdere lege regels valt in één keer weg.
#
# Een lege regel meteen ná het tijdstempel breekt het blok net zo goed, maar
# _BLOCK_SPLIT ziet die niet (er staat geen regelovergang vóór). Vandaar _LEAD.
# Aan de staart is een lege regel onschadelijk - daar staat toch de scheiding
# naar het volgende blok - maar hij levert een lege regel extra in het bestand
# op, dus die gaat mee weg. Verder wordt de tekst niet aangeraakt: geen strip(),
# want spaties binnen een regel zijn de tekst van de gebruiker en het weghalen
# ervan is geen onderdeel van deze verharding.
_LEAD = re.compile(r"\A\s*\n")
_TRAIL = re.compile(r"\n\s*\Z")


def render_srt(cues: List[dict], source: str = "") -> str:
    """Bouwt de srt-tekst. Klapt lege regels binnen een cue in tot één overgang.

    `source` staat alleen in de WARN-regel; zonder die naam is bij een bulkrun
    achteraf niet te zeggen om welk bestand het ging.
    """
    blocks = []
    cues_hit = 0   # cues waarin iets ingeklapt is
    lines_hit = 0  # lege stukken in totaal
    blank_only = 0  # cues waarvan de hele tekst alleen witruimte overhield
    for i, c in enumerate(cues, 1):
        # Dezelfde normalisatie als parse_srt: anders komt "regel\r\n\r\nregel"
        # uit een HTTP-verzoek hier ongemoeid doorheen en splitst het blok pas
        # bij het teruglezen, wanneer de \r wél LF geworden is.
        text = _CR.sub("\n", c["text"])
        text, n = _BLOCK_SPLIT.subn("\n", text)
        text, n_lead = _LEAD.subn("", text)
        text, n_trail = _TRAIL.subn("", text)
        n += n_lead + n_trail
        if n:
            cues_hit += 1
            lines_hit += n
        # Een tekst die uitsluitend uit witruimte bestaat ("   ", geen \n erin)
        # is in SRT niet te onderscheiden van de lege regel die twee blokken
        # scheidt: _BLOCK_SPLIT/_LEAD/_TRAIL raken hem niet aan (die vereisen
        # allemaal een \n), dus hij komt letterlijk als "   " op schijf. Bij het
        # eerstvolgende parse_srt valt die spatiereeks samen met de
        # blokscheiding ervoor en erna, en komt de cue terug met text == "" -
        # stil, want het aantal blokken blijft gelijk aan het aantal cues (geen
        # blok gaat verloren, alleen de tekst erin). Door het hier al naar ""
        # te herleiden staat er nooit een bestand op schijf dat een andere
        # tekst toont dan wat een read ervan teruggeeft, en wordt het geteld in
        # plaats van onopgemerkt te blijven.
        if text and not text.strip():
            blank_only += 1
            text = ""
        blocks.append(f"{i}\n{ms_to_tc(c['start'])} --> {ms_to_tc(c['end'])}\n{text}\n")
    if cues_hit:
        log.warning(
            "%s: lege regels binnen een cuetekst ingeklapt, %d stuks in %d van de "
            "%d cues (zonder dat breekt het blok bij het teruglezen in tweeën)",
            source or "<tekst zonder naam>", lines_hit, cues_hit, len(cues))
    if blank_only:
        log.warning(
            "%s: %d cue(s) met tekst die alleen uit witruimte bestond, geschreven "
            "als lege tekst (SRT kan een witruimte-cue niet onderscheiden van de "
            "scheiding tussen blokken; zonder deze stap kwam de cue bij de "
            "eerstvolgende load stilzwijgend leeg terug)",
            source or "<tekst zonder naam>", blank_only)
    return "\n".join(blocks)


# ---------------------------------------------------------------- srt's zoeken

# Release groups (RARBG and others) put subtitles in a sub folder: "Subs/2_English.srt" for a
# film, "Subs/<episode stem>/2_English.srt" for a series. Neither the tool nor Jellyfin found
# those (2026-12-21). They are listed as "found in Subs"; SYNC and SYNCED are written next to
# the video, and the original is never touched.
# Same list as mkv.VIDEO_EXTENSIONS; mkv imports this module, so it cannot be imported here.
VIDEO_SUFFIXES = (".mkv", ".mp4", ".m4v", ".avi", ".ts", ".webm")
SUB_DIRS = ("Subs", "Subtitles", "subs", "subtitles")
_LEADING_NUMBER = re.compile(r"^\d+[_ .-]+")


def _sub_dir_srts(video: Path) -> List[Path]:
    out = []
    videos_here = [v for v in video.parent.iterdir() if v.is_file() and v.suffix.lower() in VIDEO_SUFFIXES]
    for name in SUB_DIRS:
        d = video.parent / name
        if not d.is_dir() or d.is_symlink():
            continue
        per_video = d / video.stem
        if per_video.is_dir() and not per_video.is_symlink():
            out += sorted(f for f in per_video.iterdir() if f.suffix.lower() == ".srt" and f.is_file() and not f.is_symlink())
        elif len(videos_here) == 1:
            # A flat Subs folder only belongs to a video when it is the only one in the folder.
            out += sorted(f for f in d.iterdir() if f.suffix.lower() == ".srt" and f.is_file() and not f.is_symlink())
    return out


def adopt_target(srt: Path) -> Optional[Path]:
    """For a srt inside a Subs folder: the path next to the video it is saved to
    ("<video stem>.<lang>.srt"), else None. Only a language the name makes clear."""
    parent = srt.parent
    base = parent.parent if parent.name in SUB_DIRS else parent.parent.parent if parent.parent.name in SUB_DIRS else None
    if base is None:
        return None
    if parent.name in SUB_DIRS:
        vids = [v for v in base.iterdir() if v.is_file() and v.suffix.lower() in VIDEO_SUFFIXES]
        if len(vids) != 1:
            return None
        video = vids[0]
    else:
        vids = [v for v in base.iterdir() if v.is_file() and v.stem == parent.name and v.suffix.lower() in VIDEO_SUFFIXES]
        if len(vids) != 1:
            return None
        video = vids[0]
    d = lang.detect_srt(video.stem, f"{video.stem}.{_LEADING_NUMBER.sub('', srt.name)}")
    code = lang.iso1(d["language"]) if d["match"] else None
    if not code:
        return None
    extra = (".forced" if d["forced"] else "") + (".sdh" if d["hearing_impaired"] else "")
    return base / f"{video.stem}.{code}{extra}.srt"


def find_srts(video: Path, include_sub_dirs: bool = False) -> List[dict]:
    """De losse .srt-bestanden die bij deze video horen, met hun taaloordeel.

    Every item also has "role" (sync, synced or original) and "key" (syncfiles.key_str, or
    None without a language).

    Staat hier en niet in app.py omdat convert.py precies dezelfde lijst nodig
    heeft en app.py niet mag importeren.
    """
    if not video.parent.is_dir():
        return []
    # Imported here: syncfiles imports mkv, and mkv imports this module.
    import syncfiles

    def role_key(srt_name: str):
        key = syncfiles.key_of_srt(video.stem, srt_name)
        return {"role": syncfiles.role_of(video.stem, srt_name),
                "key": syncfiles.key_str(key) if key else None}

    out = []
    for f in sorted(video.parent.iterdir()):
        name = f.name
        if f.suffix.lower() != ".srt":
            # A hidden SYNC or SYNCED is listed for the page only (like the Subs folders
            # below), and only while no visible one has taken its place.
            if not (include_sub_dirs and syncfiles.is_hidden_work_name(name)
                    and syncfiles.role_of(video.stem, name) != syncfiles.ORIGINAL
                    and syncfiles.current(f) == f):
                continue
            name = syncfiles.visible_name(name)
        d = lang.detect_srt(video.stem, name)
        if not d["match"]:
            # Alleen de grensgevallen loggen: een naam die niet met de stam
            # begint stond hier nooit in de lijst, maar een naam die er wel mee
            # begint en op de grens afvalt is precies het geval waarvan je je
            # later afvraagt "waar is mijn ondertitel gebleven".
            if d["reason_code"] == "boundary":
                log.debug("%s hoort niet bij %s: %s", f.name, video.name, d["reason"])
            continue
        out.append({
            "path": str(f),
            "name": f.name,
            "language": d["language"],
            "lang_source": d["source"],
            "lang_origin": d["origin_text"],
            "display": d["display"],
            "forced": d["forced"],
            "hearing_impaired": d["hearing_impaired"],
            "tag": d["tag"],
            **role_key(f.name),
        })
    if include_sub_dirs:
        # Only for the page: convert.py must never ingest (and maybe drop) these originals.
        for f in _sub_dir_srts(video):
            target = adopt_target(f)
            if target is None:
                continue
            d = lang.detect_srt(video.stem, target.name)
            out.append({
                "path": str(f), "name": f"{f.parent.name}/{f.name}", "language": d["language"],
                "lang_source": d["source"], "lang_origin": "map " + f.parent.name,
                "display": d["display"], "forced": d["forced"],
                "hearing_impaired": d["hearing_impaired"], "tag": d["tag"],
                # a file in Subs is never one of ours; its key is that of the name it
                # would have next to the video
                **role_key(target.name), "role": syncfiles.ORIGINAL,
            })
    return out
