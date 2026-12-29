#!/usr/bin/env python3
"""syncfiles - the files this tool writes next to a video, and where their original is.

    SYNC    a copy of the original subtitle, made when work starts, never written again
    SYNCED  the result, written by Save
    AUTO    a subtitle made from the audio; never written by Save

Jellyfin picks up external subtitles by their extension, so a work file that must not show in
its list carries HIDDEN_SUFFIX behind its name: SYNC from the start, SYNCED once its cues are
in the video, AUTO once SYNCED was saved from it. It is the same file to everything here, and the visible one wins.

Pure Python: no HTTP, no Jellyfin. Imported by app.py, pending.py, subs.py and convert.py.
"""

import hashlib
import json
import subprocess
import logging
import os
import re
import threading
import time
import uuid
from collections import namedtuple
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

import lang
import mkv
import notify
import subs
from paths import allowed_roots, resolve_in_roots

log = logging.getLogger("syncfiles")

# THE naming pattern, and the only place it exists (the page gets finished names from the
# server). The role goes before the language because Jellyfin takes the last language it
# recognises and turns words it cannot parse into the stream title. Whether the Android TV
# app shows these names as intended has not been measured yet; if it does not, the fallback
# is "{stem}.{lang}.{role}{flags}.srt" and only this line changes (role_of looks at every
# part behind the video stem, so it reads both orders).
NAME_PATTERN = "{stem}.{role}.{lang}{flags}.srt"
SYNC, SYNCED, AUTO, ORIGINAL = "sync", "synced", "auto", "original"
# capitals: they stand out in Jellyfin's list
_ROLE_WORD = {SYNC: "SYNC", SYNCED: "SYNCED", AUTO: "AUTO"}

OWN_SUFFIX = "SYNCED"
_OLD_SUFFIX = "sync"            # what tracks written before 2026-12-22 are called
# The limits of a subtitle that is saved, copied to SYNC or embedded. Far above any real
# episode (converted ASS with signs or karaoke runs into many thousands of short cues, SDH
# blocks into hundreds of characters), and low enough that a broken or hostile request
# cannot fill the share or the memory (about 3 MB of request at most in practice; nginx
# stops at 8 MB). Aligning has its own, smaller limit in app.py.
MAX_CUES, MAX_TEXT, MAX_MS = 30000, 4000, 6 * 3600 * 1000
_NAME_MAX = 255                 # bytes; the limit of ext4, ZFS and CIFS alike
_PART_MAX_AGE_S = 6 * 3600      # same age as mkv.py uses for its own left-over chunks
# Only our own temporary files: hidden, ".srt.part-" and eight hex digits.
_PART = re.compile(r"^\..*\.srt\.part-[0-9a-f]{8}$")
_TOKEN = re.compile(r"[^.\-_ ]+")
HIDDEN_SUFFIX = ".bak"
# Only names of the shape _work_path gives: a user's own "film.en.srt.bak" is never ours.
_WORK_NAME = re.compile(r"\.(?:SYNC|SYNCED|AUTO)\.[a-z]{2,3}(?:\.forced)?(?:\.sdh)?\.srt(?:\.bak)?$")

Key = namedtuple("Key", "lang3 forced sdh")


class SyncNameError(Exception):
    """No valid file name can be made for this video and key."""


class SyncPathError(Exception):
    """The target is not a plain file next to the video inside the media folders."""


def key_str(key: Key) -> str:
    return f"{key.lang3}|{int(key.forced)}|{int(key.sdh)}"


def visible_name(name: str) -> str:
    return name.removesuffix(HIDDEN_SUFFIX)


def hidden_path(path: Path) -> Path:
    return path.with_name(visible_name(path.name) + HIDDEN_SUFFIX)


def is_hidden_work_name(name: str) -> bool:
    return name.endswith(HIDDEN_SUFFIX) and bool(_WORK_NAME.search(name))


def current(path: Path) -> Path:
    """The file a work file path stands for now: the visible one when it is there (it is the
    newer one), else the hidden one. Any other path, and one with neither, as the visible name.
    A caller that reads the result checks it like any other path: it may be a symlink."""
    if not _WORK_NAME.search(path.name):
        return path
    shown = path.with_name(visible_name(path.name))
    if shown.exists() or shown.is_symlink():
        return shown
    hidden = hidden_path(shown)
    return hidden if hidden.is_file() else shown


def role_of(video_stem: str, srt_name: str) -> str:
    """"sync", "synced", "auto" or "original". A file of this tool only under the exact name
    it writes: a downloaded "Film.en.sync.srt" is an original like any other."""
    srt_name = visible_name(srt_name)
    if not srt_name.startswith(video_stem):
        return ORIGINAL
    parts = {p.lower() for p in _TOKEN.findall(srt_name[len(video_stem):-len(".srt")])}
    role = next((r for r in (SYNCED, SYNC, AUTO) if r in parts), ORIGINAL)
    key = key_of_srt(video_stem, srt_name) if role != ORIGINAL else None
    if key is None:
        return ORIGINAL
    try:
        expected = _work_path(Path(video_stem + ".mkv"), role, key).name
    except SyncNameError:
        return ORIGINAL
    return role if srt_name == expected else ORIGINAL


def key_of_srt(video_stem: str, srt_name: str) -> Optional[Key]:
    d = lang.detect_srt(video_stem, visible_name(srt_name))
    if not d["match"] or not d["language"]:
        return None
    return Key(d["language"], bool(d["forced"]), bool(d["hearing_impaired"]))


def key_of_track(track: dict, language_override: Optional[str] = None) -> Optional[Key]:
    """Key of a track as mkv.identify returns it. "und" is no language: without one there is
    no name, so the user has to pick one first."""
    code = lang.normalize(language_override) if language_override else track.get("language")
    if not code or code == "und":
        return None
    return Key(code, bool(track.get("forced")), bool(track.get("hearing_impaired")))


def _work_path(video: Path, role: str, key: Key) -> Path:
    # Everything in the name comes from the resolved video stem, fixed words and the language
    # table. Never from text in a request.
    if lang.normalize(key.lang3) != key.lang3 or key.lang3 == "und":
        raise SyncNameError(f"no language to name a {_ROLE_WORD[role]} file for {video.name}")
    flags = (".forced" if key.forced else "") + (".sdh" if key.sdh else "")
    name = NAME_PATTERN.format(stem=video.stem, role=_ROLE_WORD[role],
                               lang=lang.iso1(key.lang3) or key.lang3, flags=flags)
    if len(os.fsencode(name)) > _NAME_MAX:
        raise SyncNameError(f"the name {name[:60]}... is longer than {_NAME_MAX} bytes")
    return video.with_name(name)


def sync_path(video: Path, key: Key) -> Path:
    return _work_path(video, SYNC, key)


def synced_path(video: Path, key: Key) -> Path:
    return _work_path(video, SYNCED, key)


def auto_path(video: Path, key: Key) -> Path:
    return _work_path(video, AUTO, key)


def checked_target(video: Path, path: Path, roots: Optional[List[Path]] = None) -> Path:
    """path, if it may be written for this video: a direct child of the video's folder,
    inside the media folders, and not a symlink (which would send the write elsewhere)."""
    if path.is_symlink():
        raise SyncPathError(f"{path.name} is a symlink; not written")
    real = resolve_in_roots(str(path), roots or allowed_roots())
    if real is None:
        raise SyncPathError(f"{path.name} lies outside the media folders")
    if real.parent != video.parent.resolve() or real.name != path.name:
        raise SyncPathError(f"{path.name} does not lie next to {video.name}")
    return real


_locks: Dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(str(path), threading.Lock())


def _at(number: int, cue: dict) -> str:
    s = max(0, cue["start"]) // 1000
    return f"cue {number} ({s // 3600}:{s // 60 % 60:02d}:{s % 60:02d})"


def clamp_to_zero(cues: List[dict]) -> List[dict]:
    """Cues shifted to before 0:00. One that would end there keeps its duration at the start,
    so that its text does not silently vanish; no end lies before its start. The page does
    the same (applyOps in sync.html)."""
    out = []
    for c in cues:
        start, end = c["start"], c["end"]
        if start < 0:
            if end <= 0:
                end -= start
            start = 0
        out.append({**c, "start": start, "end": max(start, end)})
    return out


def cue_problem(cues: List[dict]) -> Optional[str]:
    """Why these cues are not written or embedded, or None when they are fine."""
    if not 1 <= len(cues) <= MAX_CUES:
        return f"het aantal cues moet 1 tot {MAX_CUES} zijn (gevonden: {len(cues)})"
    for n, c in enumerate(cues, 1):
        if not (0 <= c["start"] <= MAX_MS and 0 <= c["end"] <= MAX_MS):
            return f"{_at(n, c)} heeft een tijd buiten 0 tot 6 uur"
        if len(c["text"]) > MAX_TEXT:
            return f"{_at(n, c)} heeft meer dan {MAX_TEXT} tekens"
    return None


def sha256_file(path: Path) -> Optional[str]:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    except FileNotFoundError:
        return None
    except OSError as e:
        log.warning("cannot read %s (%s); treated as absent", path, e)
        return None
    return h.hexdigest()


def _part_name(name: str) -> str:
    # The temporary name is longer than the final one; cut the stem so it still fits.
    stem = os.fsencode(visible_name(name).removesuffix(".srt"))[:_NAME_MAX - len(".") - len(".srt.part-") - 8]
    return f".{stem.decode('utf-8', 'ignore')}.srt.part-{uuid.uuid4().hex[:8]}"


def write(video: Path, path: Path, cues: List[dict], *, create_only: bool = False,
          roots: Optional[List[Path]] = None) -> dict:
    """Writes cues to a work file, atomically: nobody ever sees half a file.

    create_only (used for SYNC): an existing file is left exactly as it is. That is checked
    under the lock and not with os.link, because the media folders may be on CIFS where hard
    links are not dependable. Returns {"sha256": of what is there now, "created": bool}."""
    target = checked_target(video, path, roots)
    with _lock_for(target):
        existed = target.exists()
        if create_only and existed:
            return {"sha256": sha256_file(target), "created": False}
        data = subs.render_srt(cues, source=str(target)).encode("utf-8")
        tmp = target.with_name(_part_name(target.name))
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o664)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                try:
                    os.fchown(f.fileno(), -1, video.stat().st_gid)
                except OSError as e:
                    log.warning("cannot give %s the group of %s (%s); it keeps the group of the "
                                "service", target.name, video.name, e)
                # explicit, because the umask may have taken bits off
                os.fchmod(f.fileno(), 0o664)
                os.fsync(f.fileno())
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
        _sync_dir(target.parent)
    return {"sha256": hashlib.sha256(data).hexdigest(), "created": not existed}


def hide(video: Path, path: Path, *, sha256: Optional[str] = None,
         roots: Optional[List[Path]] = None) -> bool:
    """Renames a visible work file to its hidden name. False when there is nothing to hide, or
    when sha256 is given and the file holds something else by now. Compared and renamed under
    the lock that write() takes: a save can never end up hidden by this.

    Without sha256 (SYNC) a hidden file with other text is not replaced, since one of the two
    would be lost: SyncPathError. With sha256 it is: a hidden SYNCED was in the video before, and
    a hidden AUTO was made again on request. Also raises OSError."""
    target = checked_target(video, path, roots)
    with _lock_for(target):
        if not target.is_file():
            return False
        hidden = checked_target(video, hidden_path(target), roots)
        if sha256 is not None:
            if sha256_file(target) != sha256:
                return False
        elif hidden.exists():
            theirs = sha256_file(hidden)
            if theirs is None or theirs != sha256_file(target):
                raise SyncPathError(f"{hidden.name} is there with other text; both kept")
        os.replace(target, hidden)
        _sync_dir(target.parent)
    return True


def _sync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as e:
        # CIFS does not support it; the file itself has been synced already.
        log.debug("fsync of %s failed: %s", directory, e)


def cleanup_parts(directory: Path) -> None:
    """Temporary files left behind when the service stopped halfway through a write."""
    try:
        entries = list(directory.iterdir())
    except OSError as e:
        log.warning("cannot look for left-over part files in %s: %s", directory, e)
        return
    for f in entries:
        if not _PART.match(f.name) or f.is_symlink():
            continue
        try:
            if time.time() - f.stat().st_mtime < _PART_MAX_AGE_S:
                continue
            f.unlink()
            log.warning("removed a left-over part file: %s", f)
        except OSError as e:
            log.warning("cannot remove the left-over part file %s: %s", f, e)


def is_own_track(track: dict) -> bool:
    """A track this tool wrote, by its name (" SYNCED", or " sync" from before)."""
    words = (track.get("name") or "").lower().split()
    return bool(words) and words[-1] in (OWN_SUFFIX.lower(), _OLD_SUFFIX)


def own_track_name(base: str) -> str:
    words = (base or "").split()
    if words and words[-1].lower() == OWN_SUFFIX.lower():
        return " ".join(words)
    if words and words[-1].lower() == _OLD_SUFFIX:
        words = words[:-1]              # never "English sync SYNCED"
    return " ".join(words + [OWN_SUFFIX])


@dataclass(frozen=True)
class Source:
    kind: str                          # "srt" | "subs" | "mkvorig" | "track"
    path: Optional[Path] = None        # None for "track"
    track_id: Optional[int] = None     # only for "track"
    own: bool = False


# ---------------------------------------------------------------- which release
#
# A new release under the same file name keeps the files of the old one next to it. What this
# tool writes is therefore noted with the identity of the video it belongs to. The identity
# must survive every mux of our own (which changes size, date and tracks): the UIDs of the
# video and audio tracks, which mkvmerge copies, and the first packets of the picture. Not its
# key frames: on the first mux of a HEVC file made by another program mkvmerge rewrites the
# headers in those (measured 2026-12-22, v97); the frames in between stay the same.

_PACKETS = 60
_records_lock = threading.Lock()
_identities: Dict[str, tuple] = {}      # path -> ((mtime, size, inode), identity)


def release_id(video: Path) -> Optional[str]:
    """None when it cannot be told (not an MKV, unreadable)."""
    if video.suffix.lower() != ".mkv":
        return None
    try:
        st = video.stat()
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        known = _identities.get(str(video))
        if known and known[0] == stamp:
            return known[1]
        tracks = [t for t in mkv.identify(video)["tracks"] if t["type"] in ("video", "audio")]
        stream = "v:0" if any(t["type"] == "video" for t in tracks) else "a:0"
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", stream, "-read_intervals", f"%+#{_PACKETS}",
             "-show_data_hash", "sha256", "-show_entries", "packet=flags,data_hash", "-of", "csv=p=0", str(video)],
            capture_output=True, timeout=60, check=True)
        packets = r.stdout.split()
        if not packets:
            return None
        # sound, or a picture with key frames only: every packet has the K, so take them all
        packets = [p for p in packets if not p.startswith(b"K")] or packets
    except (OSError, subprocess.SubprocessError, mkv.MkvError) as e:
        log.warning("cannot tell which release %s is (%s)", video.name, e)
        return None
    # sorted: mkvmerge puts the picture first, whatever the order was in the original file
    uids = ",".join(sorted(str(t.get("uid")) for t in tracks))
    got = hashlib.sha256(uids.encode() + b"\n".join(packets)).hexdigest()[:24]
    if len(_identities) >= 1000:
        _identities.clear()
    _identities[str(video)] = (stamp, got)
    return got


def _records_path(video: Path) -> Path:
    name = hashlib.sha1(os.fsencode(os.path.realpath(video))).hexdigest()[:16]
    return notify.state_dir() / "releases" / f"{name}.json"


def _records(video: Path) -> dict:
    try:
        got = json.loads(_records_path(video).read_bytes())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("cannot read the release notes of %s (%s)", video.name, e)
        return {}
    return got if isinstance(got, dict) else {}


def _note(video: Path, name: str, value) -> None:
    """Sets one note of this video; None removes it. Raises OSError."""
    with _records_lock:
        data = _records(video)
        if value is None:
            if name not in data:
                return
            del data[name]
        else:
            data[name] = value
        path = _records_path(video)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_name(f".{uuid.uuid4().hex[:12]}.tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)


def video_renamed(old: Path, new: Path) -> None:
    """Converted to MKV: what is noted about the video goes along under its new name. Never
    fails: without the notes the page only says less about these files."""
    try:
        with _records_lock:
            os.replace(_records_path(old), _records_path(new))
    except FileNotFoundError:
        pass
    except OSError as e:
        log.error("cannot take the notes of %s along to %s (%s)", old.name, new.name, e)


def note_release(video: Path, name: str) -> None:
    """`name` (a file next to the video, or "added:<key>") belongs to the video as it is now.
    Never fails: without a note nothing is claimed about that file."""
    # When the release cannot be told the old note goes too: the file was just written, so a
    # note from before would call it stale and the queue would refuse good work.
    identity = release_id(video)
    try:
        _note(video, visible_name(name), identity)
    except OSError as e:
        log.error("cannot note which release %s belongs to (%s)", name, e)


def note_unsure(video: Path, name: str, unsure: bool) -> None:
    """Whether the SYNC file `name` was made from a copy that is not certainly the original.
    Noted when it is made: what lies next to the video later does not tell. Never fails."""
    try:
        _note(video, "unsure:" + visible_name(name), unsure)
    except OSError as e:
        log.error("cannot note what %s was made from (%s)", name, e)


def unsure_note(video: Path, name: str) -> Optional[bool]:
    """None when it was never noted."""
    return _records(video).get("unsure:" + visible_name(name))


def note_from_auto(video: Path, synced_name: str, from_auto: bool) -> None:
    """Whether the SYNCED file `synced_name` was made from AUTO. The files next to the video
    do not tell that later. Never fails."""
    try:
        _note(video, "auto:" + visible_name(synced_name), from_auto)
    except OSError as e:
        log.error("cannot note what %s was made from (%s)", synced_name, e)


def is_from_auto(video: Path, synced_name: str) -> bool:
    return bool(_records(video).get("auto:" + visible_name(synced_name)))


def note_made(video: Path, name: str, made: Optional[dict]) -> None:
    """How the tool made the file `name`: {"how": "audio"} or {"how": "translation", "from":
    language, "model": name}; None forgets it. Never fails: without a note a file counts as
    not translated."""
    try:
        _note(video, "made:" + visible_name(name), made)
    except OSError as e:
        log.error("cannot note how %s was made (%s)", name, e)


def made_note(video: Path, name: str) -> Optional[dict]:
    got = _records(video).get("made:" + visible_name(name))
    return got if isinstance(got, dict) else None


def is_translated(video: Path, name: str) -> bool:
    """A translation, or a SYNCED saved from one."""
    return (made_note(video, name) or {}).get("how") == "translation"


def release_state(video: Path, name: str) -> str:
    """"same", "stale" (it belongs to another release) or "unknown" (never noted, or the
    video cannot be identified now)."""
    noted = _records(video).get(visible_name(name))
    identity = release_id(video) if noted else None
    if identity is None:
        return "unknown"
    return "same" if noted == identity else "stale"


def has_original_copy(video: Path, key: Key) -> bool:
    """Whether something next to the video can be taken for the original of this key: a kept
    track, SYNC or a loose subtitle. What is known to be of another release does not count."""
    names = [mkv.orig_path(video, key.lang3, key.forced, key.sdh)]
    try:
        names.append(current(sync_path(video, key)))
    except SyncNameError:
        pass
    if any(p.is_file() and release_state(video, p.name) != "stale" for p in names):
        return True
    return bool(_loose_originals(video, key))


def _loose_originals(video: Path, key: Key) -> List[Source]:
    """Loose originals of this key. Those next to the video go before those in a Subs folder:
    a srt next to the video is often the copy that was taken from Subs and edited since."""
    beside, in_subs = [], []
    wanted = key_str(key)
    for item in subs.find_srts(video, include_sub_dirs=True):
        if item["role"] != ORIGINAL or item["key"] != wanted:
            continue
        path = Path(item["path"])
        orig = path.with_name(path.name + ".orig")
        if orig.exists():
            path = orig        # the backup an earlier version made before overwriting the srt
        if Path(item["path"]).parent == video.parent:
            beside.append(Source("srt", path))
        else:
            in_subs.append(Source("subs", path))
    return beside or in_subs


def _embedded_originals(video: Path, key: Key, tracks: Optional[List[dict]]) -> List[Source]:
    """The track that is not ours (it is the original of the release that is there now), else
    the kept original of the track we replaced. Never our own track."""
    if tracks is None:
        tracks = mkv.identify(video)["tracks"] if video.suffix.lower() in mkv.VIDEO_EXTENSIONS else []
    same = [t for t in tracks if t["type"] == "subtitles" and t["editable"] is not False
            and key_of_track(t) == key]
    theirs = [t for t in same if not is_own_track(t)]
    orig = mkv.orig_path(video, key.lang3, key.forced, key.sdh)
    kept = orig.exists() or orig.is_symlink()
    # next to a track of ours alone, a copy of an older release is not its original
    if kept and not theirs and release_state(video, orig.name) == "stale":
        kept = False
    # Ours next to theirs (two tracks of one key, one replaced): the kept one belongs to
    # what was replaced.
    if kept and (not theirs or len(theirs) < len(same)):
        return [Source("mkvorig", orig)]
    return [Source("track", None, t["id"], False) for t in theirs]


def files_for(video: Path, key: Key, tracks: Optional[List[dict]] = None, prefer: str = "srt") -> dict:
    """What there is for one video and key: {"original": Source|None, "sync": Path|None,
    "synced": Path|None, "ambiguous": [Source]}.

    prefer says where the work started: "srt" looks at loose files first and then in the
    video, "track" the other way round. More than one candidate in the first place that
    has any means there is no single original.

    A real subtitle goes before AUTO, which is the original only when there is no other. The
    exception is a SYNCED that was made from AUTO: a later sync of it must not fall back to
    the file with the five foreign lines and replace the whole subtitle with that."""
    order = [lambda: _loose_originals(video, key), lambda: _embedded_originals(video, key, tracks)]
    # A track we added (there was none in this release) comes from a loose file: that one is
    # its original, not a copy left by an older release.
    if prefer == "track" and release_state(video, f"added:{key_str(key)}") != "same":
        order.reverse()
    try:
        auto = current(auto_path(video, key))
        synced_name = synced_path(video, key).name
    except SyncNameError:
        auto = synced_name = None
    if auto is not None and (auto.is_symlink() or not auto.is_file()):
        auto = None
    if auto is not None and is_from_auto(video, synced_name):
        order = []
    found: List[Source] = []
    for look in order:
        found = look()
        if found:
            break
    if not found and auto is not None:
        found = [Source("srt", auto)]
    out = {"original": found[0] if len(found) == 1 else None, "sync": None, "synced": None,
           "ambiguous": found if len(found) > 1 else []}
    for role, make in (("sync", sync_path), ("synced", synced_path)):
        try:
            path = current(make(video, key))
        except SyncNameError:
            continue
        if path.is_file():
            out[role] = path
    return out
