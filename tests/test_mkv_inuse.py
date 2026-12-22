#!/usr/bin/env python3
"""The guard in the MKV transaction: a video that is being played is never replaced."""
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

# release notes go to a throwaway folder, never to the home of whoever runs the tests
_STATE = tempfile.TemporaryDirectory()
os.environ.setdefault("NOTIFY_STATE_DIR", _STATE.name)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import convert  # noqa: E402
import inuse  # noqa: E402
import mkv  # noqa: E402
import subs  # noqa: E402
from fake_jellyfin import FakeJellyfin, playing  # noqa: E402

OLD = [{"start": 1000 * n, "end": 1000 * n + 800, "text": f"Line {n}."} for n in range(5)]
NEW = [{**c, "start": c["start"] + 500, "end": c["end"] + 500} for c in OLD]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Guard(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()
        self.cache = self.d / "cache"
        src = self.d / "in.txt"
        src.write_text(subs.render_srt(OLD), encoding="utf-8")
        self.video = self.d / "ep.mkv"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=10", "-f", "srt",
                        "-i", str(src), "-map", "0:a", "-map", "1:s", "-c:a", "aac", "-c:s", "srt",
                        "-metadata:s:s:0", "language=eng", str(self.video)], check=True)
        src.unlink()
        self.track = next(t["id"] for t in mkv.identify(self.video)["tracks"] if t["type"] == "subtitles")
        self.jf = FakeJellyfin()
        self.addCleanup(self.jf.close)
        env = mock.patch.dict(os.environ, {**self.jf.env(), "ALLOWED_ROOTS": json.dumps([str(self.d)]),
                                           "CACHE_DIR": str(self.cache), "HA_WEBHOOK_URL": ""})
        env.start()
        self.addCleanup(env.stop)
        mkv.set_in_use_check(inuse.playing)
        self.addCleanup(mkv.set_in_use_check, None)
        self.before = digest(self.video)

    def replace(self, **kw):
        return mkv.replace_subtitle(self.video, self.track, NEW, self.cache, **kw)

    def assert_untouched(self):
        self.assertEqual(digest(self.video), self.before)
        self.assertEqual([p.name for p in self.d.iterdir() if p.name.endswith(".syncpart")], [])

    def test_playing_is_refused_before_muxing(self):
        self.jf.sessions = playing(self.video)
        with mock.patch.object(mkv, "_mux_to_chunk") as mux, self.assertRaises(mkv.MkvInUse) as c:
            self.replace()
        mux.assert_not_called()
        self.assertEqual(c.exception.device, "TV")
        self.assert_untouched()

    def test_playback_that_starts_during_the_mux_is_caught_before_the_swap(self):
        self.jf.sessions = lambda n: [] if n == 1 else playing(self.video)
        real = mkv._mux_to_chunk
        with mock.patch.object(mkv, "_mux_to_chunk", side_effect=real) as mux, self.assertRaises(mkv.MkvInUse):
            self.replace()
        mux.assert_called_once()
        self.assertEqual(self.jf.calls, 2)
        self.assert_untouched()

    def test_free_is_replaced(self):
        self.replace(on_unknown="refuse")
        self.assertNotEqual(digest(self.video), self.before)
        self.assertEqual(self.jf.calls, 2)

    def test_unreachable_and_proceed_replaces_with_a_warning(self):
        with mock.patch.dict(os.environ, {"JELLYFIN_URL": "http://127.0.0.1:1"}), self.assertLogs("mkv", "WARNING") as logs:
            self.replace()
        self.assertNotEqual(digest(self.video), self.before)
        self.assertIn("going ahead", "\n".join(logs.output))

    def test_unreachable_and_refuse_waits(self):
        with mock.patch.dict(os.environ, {"JELLYFIN_URL": "http://127.0.0.1:1"}), self.assertRaises(mkv.MkvInUse) as c:
            self.replace(on_unknown="refuse")
        self.assertIsNone(c.exception.device)
        self.assert_untouched()

    def test_without_a_check_nothing_changes_for_old_callers(self):
        mkv.set_in_use_check(None)
        self.jf.sessions = playing(self.video)
        self.replace()
        self.assertEqual(self.jf.calls, 0)

    def wait(self, job):
        end = time.time() + 60
        while time.time() < end:
            j = mkv.get_job(job["id"])
            if j["state"] in ("done", "error") and j["finished"]:
                return j
            time.sleep(0.05)
        self.fail("job did not finish")

    def test_a_background_job_says_it_was_in_use(self):
        srt = self.d / "ep.SYNCED.en.srt"
        srt.write_text(subs.render_srt(NEW), encoding="utf-8")
        self.jf.sessions = playing(self.video)
        with self.assertNoLogs("mkv", "ERROR"):
            job = self.wait(mkv.submit_embed_srt(self.video, srt, self.cache, on_unknown="refuse"))
        self.assertEqual((job["state"], job["in_use"]), ("error", True))
        self.assert_untouched()
        # ...and the same through ingest, for a track that is added
        other = self.d / "ep.SYNCED.nl.srt"
        other.write_text(subs.render_srt(NEW), encoding="utf-8")
        job = self.wait(mkv.submit_embed_srt(self.video, other, self.cache, on_unknown="refuse"))
        self.assertEqual((job["state"], job["in_use"]), ("error", True))
        self.assert_untouched()

    def test_the_bulk_run_skips_a_playing_video_without_an_error(self):
        (self.d / "ep.nl.srt").write_text(subs.render_srt(OLD), encoding="utf-8")
        self.jf.sessions = playing(self.video)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertNoLogs("convert", "ERROR"):
            convert.main(["run", "--apply", "--min-free-gb", "0", str(self.d)])
        self.assertIn("overgeslagen: speelt af op TV", out.getvalue())
        self.assertIn("0 mislukt", out.getvalue())
        self.assert_untouched()


if __name__ == "__main__":
    unittest.main()
