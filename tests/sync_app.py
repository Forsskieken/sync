"""Shared set-up of the /api/sync tests: app.py on a temporary media folder, a real MKV, a
stand-in Jellyfin for "is it playing"."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("ALLOWED_ROOTS", json.dumps([str(Path(_TMP.name) / "media")]))
os.environ.setdefault("CACHE_DIR", str(Path(_TMP.name) / "cache"))
os.environ.setdefault("JELLYFIN_API_KEY", "test-key")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fastapi.testclient import TestClient  # noqa: E402

import app as appmod  # noqa: E402
import mkv  # noqa: E402
import pending  # noqa: E402
import subs  # noqa: E402
from fake_jellyfin import FakeJellyfin, playing  # noqa: E402,F401

CUES = [{"start": 1000 * n, "end": 1000 * n + 800, "text": f"Line {n}."} for n in range(6)]


def moved(ms, cues=CUES):
    return [{**c, "start": c["start"] + ms, "end": c["end"] + ms} for c in cues]


def write_srt_file(path, cues=CUES, encoding="utf-8"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(subs.render_srt(cues).encode(encoding))
    return path


class SyncApp(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()
        self.media = self.d / "media"
        self.media.mkdir()
        self.video = self.media / "ep.mkv"
        self.jf = FakeJellyfin()
        self.addCleanup(self.jf.close)
        env = mock.patch.dict(os.environ, {**self.jf.env(), "STATE_DIRECTORY": str(self.d / "state"),
                                           "HA_WEBHOOK_URL": ""})
        env.start()
        self.addCleanup(env.stop)
        for name, value in (("ALLOWED_ROOTS", [self.media]), ("CACHE_DIR", self.d / "cache"),
                            ("JELLYFIN_URL", self.jf.url), ("JELLYFIN_API_KEY", "test-key")):
            p = mock.patch.object(appmod, name, value)
            p.start()
            self.addCleanup(p.stop)
        pending.configure(self.d / "cache", [self.media])
        self.client = TestClient(appmod.app)      # not as a context: no worker thread

    def make_video(self, *tracks, codec="srt", video=None):
        """tracks: (language, title, cues)"""
        video = video or self.video
        cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=12"]
        sources = [write_srt_file(self.d / f"in{n}.srt", t[2]) for n, t in enumerate(tracks)]
        for src in sources:
            cmd += ["-f", "srt", "-i", str(src)]
        cmd += ["-map", "0:a"] + [a for n in range(len(tracks)) for a in ("-map", f"{n + 1}:s")]
        cmd += ["-c:a", "aac", "-c:s", codec]
        for n, (language, title, _) in enumerate(tracks):
            cmd += [f"-metadata:s:s:{n}", f"language={language}", f"-metadata:s:s:{n}", f"title={title}"]
        subprocess.run(cmd + [str(video)], check=True)
        return video

    def extract(self, track_id):
        dest = mkv.cache_path(appmod.CACHE_DIR, self.video, track_id)
        mkv.extract(self.video, track_id, dest)
        return dest

    def post(self, route, source, language=None, video=None, **extra):
        body = {"video_path": str(video or self.video), "source": source, **extra}
        if language:
            body["language"] = language
        return self.client.post(f"/api/sync/{route}", json=body)

    def begin(self, source, **kw):
        return self.post("begin", source, **kw)

    def save(self, source, cues, **kw):
        return self.post("save", source, cues=cues, **kw)

    def embed(self, source, language=None, **extra):
        body = {"video_path": str(self.video), "source": source, **extra}
        if language:
            body["language"] = language
        return self.client.post("/api/embed/now", json=body)

    def cues_of(self, path):
        return subs.parse_srt(subs.read_text(Path(path)))

    def assert_near(self, got, want):
        self.assertEqual([c["text"] for c in got], [c["text"] for c in want])
        for a, b in zip(got, want):
            self.assertLessEqual(abs(a["start"] - b["start"]), 2)

    def queue_files(self):
        return list((self.d / "state" / "pending").glob("*.json"))
