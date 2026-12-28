#!/usr/bin/env python3
"""The bulk run leaves the work files of the page (SYNC, SYNCED) alone."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# release notes go to a throwaway folder, never to the home of whoever runs the tests
_STATE = tempfile.TemporaryDirectory()
os.environ.setdefault("NOTIFY_STATE_DIR", _STATE.name)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import convert  # noqa: E402
import subs  # noqa: E402

CUES = [{"start": 1000, "end": 1800, "text": "Line."}]


class Bulk(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()
        self.video = self.d / "Film.mkv"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=5",
                        "-c:a", "aac", str(self.video)], check=True)
        env = mock.patch.dict(os.environ, {"ALLOWED_ROOTS": json.dumps([str(self.d)]),
                                           "CACHE_DIR": str(self.d / "cache"), "HA_WEBHOOK_URL": ""})
        env.start()
        self.addCleanup(env.stop)
        # no Jellyfin here: without this every video would be skipped as "cannot tell"
        free = mock.patch.object(convert.inuse, "playing", return_value={"state": "free", "device": None, "detail": ""})
        free.start()
        self.addCleanup(free.stop)
        self.addCleanup(convert.mkv.set_in_use_check, None)

    def srt(self, name):
        (self.d / name).write_text(subs.render_srt(CUES), encoding="utf-8")

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            convert.main(list(args))
        return out.getvalue()

    def subtitle_count(self):
        return sum(t["type"] == "subtitles" for t in convert.mkv.identify(self.video)["tracks"])

    def test_scan_shows_work_files_as_skipped(self):
        for name in ("Film.en.srt", "Film.SYNC.en.srt", "Film.SYNCED.en.srt"):
            self.srt(name)
        out = self.run_cli("scan", str(self.d))
        lines = {name: next(l for l in out.splitlines() if f" {name} " in l)
                 for name in ("Film.en.srt", "Film.SYNC.en.srt", "Film.SYNCED.en.srt")}
        self.assertIn("inbouwen (eng)", lines["Film.en.srt"])
        for name in ("Film.SYNC.en.srt", "Film.SYNCED.en.srt"):
            self.assertIn("werkbestand van sync", lines[name])

    def test_a_subtitle_made_from_the_audio_is_left_alone_and_leaves_the_original_as_it_was(self):
        self.srt("Film.en.srt")
        self.srt("Film.AUTO.en.srt")
        before = (self.d / "Film.en.srt").read_bytes()
        out = self.run_cli("scan", str(self.d))
        self.assertIn("werkbestand van sync", next(l for l in out.splitlines() if " Film.AUTO.en.srt " in l))
        out = self.run_cli("run", "--apply", "--min-free-gb", "0", str(self.d))
        self.assertIn("1 ingebouwd, 1 overgeslagen", out)
        self.assertEqual(self.subtitle_count(), 1)
        self.assertEqual(((self.d / "Film.en.srt").read_bytes(), (self.d / "Film.AUTO.en.srt").is_file()),
                         (before, True))

    def test_apply_embeds_the_original_only(self):
        for name in ("Film.nl.srt", "Film.SYNCED.en.srt"):
            self.srt(name)
        out = self.run_cli("run", "--apply", "--min-free-gb", "0", str(self.d))
        self.assertIn("1 ingebouwd, 1 overgeslagen", out)
        self.assertEqual(self.subtitle_count(), 1)

    def test_a_video_with_only_work_files_is_left_alone(self):
        self.srt("Film.SYNC.en.srt")
        before = self.video.read_bytes()
        for args in (("run", str(self.d)), ("run", "--apply", "--min-free-gb", "0", str(self.d))):
            self.assertIn("0 ingebouwd, 1 overgeslagen", self.run_cli(*args))
        self.assertEqual(self.video.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
