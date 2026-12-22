#!/usr/bin/env python3
"""Embedding SYNCED: it takes the place of the track of its key, once and again, and the
original stays in .mkvtrack.orig."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

# release notes go to a throwaway folder, never to the home of whoever runs the tests
_STATE = tempfile.TemporaryDirectory()
os.environ.setdefault("NOTIFY_STATE_DIR", _STATE.name)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mkv  # noqa: E402
import subs  # noqa: E402
import syncfiles  # noqa: E402

OLD = [{"start": 1000 * n, "end": 1000 * n + 800, "text": f"Line {n}."} for n in range(5)]
ENG = ("eng", False, False)


def shifted(ms):
    return [{**c, "start": c["start"] + ms, "end": c["end"] + ms} for c in OLD]


class Embed(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()
        self.cache = self.d / "cache"

    def video_with(self, *tracks, codec="srt"):
        """tracks: (language, name)"""
        video = self.d / "ep.mkv"
        cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=12"]
        src = self.d / "in.txt"
        src.write_text(subs.render_srt(OLD), encoding="utf-8")
        for _ in tracks:
            cmd += ["-f", "srt", "-i", str(src)]
        cmd += ["-map", "0:a"] + [a for n in range(len(tracks)) for a in ("-map", f"{n + 1}:s")]
        cmd += ["-c:a", "aac", "-c:s", codec]
        for n, (language, name) in enumerate(tracks):
            cmd += [f"-metadata:s:s:{n}", f"language={language}", f"-metadata:s:s:{n}", f"title={name}",
                    f"-disposition:s:{n}", "default" if n == 0 else "0"]
        subprocess.run(cmd + [str(video)], check=True)
        src.unlink()
        return video

    def synced(self, cues, lang="en"):
        p = self.d / f"ep.SYNCED.{lang}.srt"
        p.write_text(subs.render_srt(cues), encoding="utf-8")
        return p

    def embed(self, video, srt, **kw):
        job = mkv.submit_embed_srt(video, srt, self.cache, **kw)
        end = time.time() + 60
        while time.time() < end:
            j = mkv.get_job(job["id"])
            if j["state"] in ("done", "error") and j["finished"]:
                self.assertEqual(j["state"], "done", j["error"])
                return
            time.sleep(0.05)
        self.fail("job did not finish")

    def text_tracks(self, video):
        return [t for t in mkv.identify(video)["tracks"] if t["type"] == "subtitles"]

    def starts_of(self, video, tid):
        out = self.d / "out.txt"
        mkv.extract(video, tid, out)
        return [c["start"] for c in subs.parse_srt(subs.read_text(out))]

    def assert_near(self, got, want):
        self.assertEqual(len(got), len(want))
        for a, b in zip(got, want):
            self.assertLessEqual(abs(a - b), 2)

    def test_first_and_second_embedding(self):
        video = self.video_with(("eng", "English"))
        self.assertTrue(self.text_tracks(video)[0]["default"])
        orig = self.d / "ep.eng.mkvtrack.orig"

        self.embed(video, self.synced(shifted(1000)), track_name_fn=syncfiles.own_track_name)
        tracks = self.text_tracks(video)
        self.assertEqual([(t["name"], t["default"], t["language"]) for t in tracks],
                         [("English SYNCED", True, "eng")])
        self.assert_near(self.starts_of(video, tracks[0]["id"]), [c["start"] for c in shifted(1000)])
        self.assert_near([c["start"] for c in subs.parse_srt(subs.read_text(orig))], [c["start"] for c in OLD])
        kept = orig.read_bytes()

        self.embed(video, self.synced(shifted(2000)), track_name_fn=syncfiles.own_track_name)
        tracks = self.text_tracks(video)
        self.assertEqual([t["name"] for t in tracks], ["English SYNCED"])
        self.assert_near(self.starts_of(video, tracks[0]["id"]), [c["start"] for c in shifted(2000)])
        self.assertEqual(orig.read_bytes(), kept)

    def test_no_track_of_that_language_adds_one(self):
        video = self.video_with(("dut", "Nederlands"))
        self.embed(video, self.synced(shifted(500)), track_name_fn=syncfiles.own_track_name)
        self.assertEqual([(t["language"], t["name"], t["default"]) for t in self.text_tracks(video)],
                         [("nld", "Nederlands", True), ("eng", "Engels SYNCED", False)])
        self.assertFalse((self.d / "ep.eng.mkvtrack.orig").exists())

    def test_the_old_name_becomes_the_new_one(self):
        video = self.video_with(("eng", "English sync"))
        self.embed(video, self.synced(shifted(500)), track_name_fn=syncfiles.own_track_name)
        self.assertEqual([t["name"] for t in self.text_tracks(video)], ["English SYNCED"])

    def test_the_convert_button_still_names_its_track_sync(self):
        video = self.video_with(("eng", "English"))
        self.embed(video, self.synced(shifted(500)))
        self.assertEqual([t["name"] for t in self.text_tracks(video)], ["English sync"])
        other = self.d / "ep.nl.srt"
        other.write_text(subs.render_srt(OLD), encoding="utf-8")
        mkv.ingest(video, other, self.cache)
        self.assertEqual([t["name"] for t in self.text_tracks(video)], ["English sync", "Nederlands sync"])

    def test_two_fitting_tracks_are_refused(self):
        video = self.video_with(("eng", "English"), ("eng", "English Commentary"))
        self.assertEqual(len(mkv.embed_plan(video, ENG)["matches"]), 2)
        before = video.read_bytes()
        with self.assertRaises(mkv.MkvError):
            mkv.submit_embed_srt(video, self.synced(shifted(500)), self.cache)
        self.assertEqual(video.read_bytes(), before)

    def test_an_ass_track_asks_also_when_an_orig_is_already_there(self):
        # e.g. left by a refused or failed replacement: the styled track is still in the video
        video = self.video_with(("eng", "English"), codec="ass")
        plan = mkv.embed_plan(video, ENG)
        self.assertTrue(plan["ass_loss"])
        mkv.track_orig_path(video, plan["matches"][0]).write_text("kept", encoding="utf-8")
        self.assertTrue(mkv.embed_plan(video, ENG)["ass_loss"])
        plain = self.video_with(("eng", "English"))
        self.assertFalse(mkv.embed_plan(plain, ENG)["ass_loss"])


if __name__ == "__main__":
    unittest.main()
