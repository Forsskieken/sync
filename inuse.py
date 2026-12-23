#!/usr/bin/env python3
"""inuse - is this video being played right now?

One GET /Sessions on Jellyfin. Used by the MKV transaction (never replace a file under a
player), the embedding queue and the page. Any session counts, paused ones too: whoever
has the file open reads it with range requests, and a replaced file under those offsets is
the most likely cause of the player crash of 2026-12-21.
"""

import json
import logging
import os
from pathlib import Path

import httpx

log = logging.getLogger("inuse")

_TIMEOUT_S = 5
_DEVICE_MAX = 40     # it ends up in a log line, a message and on the page

PLAYING, FREE, UNKNOWN = "playing", "free", "unknown"


def _map_path(jf_path: str, path_map: dict) -> str:
    for src, dst in path_map.items():
        if jf_path.startswith(src):
            return dst + jf_path[len(src):]
    return jf_path


def _clean(device) -> str:
    text = "".join(c for c in str(device or "") if c.isprintable()).strip()
    return text[:_DEVICE_MAX] or "an unknown device"


def _unknown(detail: str) -> dict:
    return {"state": UNKNOWN, "device": None, "detail": detail}


def playing(video) -> dict:
    """{"state": "playing"|"free"|"unknown", "device", "detail"}. Never raises for trouble
    with Jellyfin: "unknown" is an answer, and the caller decides what it means."""
    r = players(video)
    r.pop("sessions", None)
    return r


def players(video) -> dict:
    """Like playing(), plus "sessions": every Jellyfin session that plays this file, as
    Jellyfin gave it. The "Inbedden" tap stops exactly these, so the one rule for "plays
    this file" lives here."""
    url = os.environ.get("JELLYFIN_URL", "http://jellyfin.example.net:8096").rstrip("/")
    key = os.environ.get("JELLYFIN_API_KEY", "")
    if not key:
        return _unknown("JELLYFIN_API_KEY is not set")
    try:
        path_map = json.loads(os.environ.get("PATH_MAP", '{"/mnt/jellyfin": "/mnt"}'))
        r = httpx.get(f"{url}/Sessions", headers={"X-Emby-Token": key}, timeout=_TIMEOUT_S)
        r.raise_for_status()
        sessions = r.json()
        if not isinstance(sessions, list):
            raise ValueError("answer is not a list")
        wanted = Path(video).resolve()
        found = []
        for s in sessions:
            path = (s.get("NowPlayingItem") or {}).get("Path")
            if path and Path(_map_path(path, path_map)).resolve() == wanted:
                found.append(s)
        if found:
            device = _clean(found[0].get("DeviceName"))
            return {"state": PLAYING, "device": device, "detail": f"playing on {device}", "sessions": found}
    except (httpx.HTTPError, ValueError, OSError, AttributeError, TypeError) as e:
        # type name only: an httpx message carries the URL, and nothing here needs it
        return _unknown(type(e).__name__)
    return {"state": FREE, "device": None, "detail": "not playing"}
