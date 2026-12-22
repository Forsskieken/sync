#!/usr/bin/env python3
"""The original of an embedded subtitle is kept before the first replacement
(blueprint 2026-12-18, step 1: keep the original track as .orig)."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# release notes go to a throwaway folder, never to the home of whoever runs the tests
_STATE = tempfile.TemporaryDirectory()
os.environ.setdefault("NOTIFY_STATE_DIR", _STATE.name)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mkv  # noqa: E402
import subs  # noqa: E402

OLD = [{"start": 1000 * n, "end": 1000 * n + 800, "text": f"Old line {n}."} for n in range(5)]
NEW = [{"start": 1000 * n + 5000, "end": 1000 * n + 5800, "text": f"Old line {n}."} for n in range(5)]


def make_video(path: Path, tmp: Path, cues, language="eng"):
    srt = tmp / "in.srt"
    srt.write_text(subs.render_srt(cues), encoding="utf-8")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=20",
                    "-i", str(srt), "-map", "0:a", "-map", "1:s", "-c:a", "aac", "-c:s", "srt",
                    f"-metadata:s:s:0", f"language={language}", str(path)], check=True)


def assert_starts(test, cues, expected):
    # Matroska stores milliseconds as 1 ms ticks of a float: a start can come back 1 ms off.
    test.assertEqual(len(cues), len(expected))
    for got, want in zip(cues, expected):
        test.assertLessEqual(abs(got["start"] - want["start"]), 2)


def sub_track(video):
    return next(t for t in mkv.identify(video)["tracks"] if t["type"] == "subtitles")


def embedded_cues(video, cache):
    t = sub_track(video)
    dest = cache / "check.srt"
    dest.unlink(missing_ok=True)
    mkv.extract(video, t["id"], dest)
    return subs.parse_srt(subs.read_text(dest))


@unittest.skipUnless(mkv.shutil.which("mkvmerge"), "mkvtoolnix missing")
class KeepOriginal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Path(self.tmp.name)
        self.media = self.t / "media"
        self.media.mkdir()
        self.cache = self.t / "cache"
        self.video = self.media / "Show S01E01.mkv"
        make_video(self.video, self.t, OLD)

    def tearDown(self):
        os.chmod(self.media, 0o755)
        self.tmp.cleanup()

    def test_the_first_replacement_keeps_the_old_track_as_orig_and_later_ones_leave_it_alone(self):
        orig = mkv.orig_path(self.video, "eng")
        self.assertEqual(orig.name, "Show S01E01.eng.mkvtrack.orig")
        self.assertFalse(orig.exists())
        mkv.replace_subtitle(self.video, sub_track(self.video)["id"], NEW, self.cache)
        self.assertEqual([c["text"] for c in subs.parse_srt(subs.read_text(orig))], [c["text"] for c in OLD])
        assert_starts(self, subs.parse_srt(subs.read_text(orig)), OLD)
        self.assertEqual(oct(orig.stat().st_mode & 0o777), "0o644")
        assert_starts(self, embedded_cues(self.video, self.t), NEW)
        # the second replacement: the track now holds our own version, the orig must stay the first one
        newer = [{**c, "start": c["start"] + 1000, "end": c["end"] + 1000} for c in NEW]
        mkv.replace_subtitle(self.video, sub_track(self.video)["id"], newer, self.cache)
        assert_starts(self, subs.parse_srt(subs.read_text(orig)), OLD)
        assert_starts(self, embedded_cues(self.video, self.t), newer)
        # nothing but the video, the orig and the cache is left in the media directory
        self.assertEqual(sorted(p.name for p in self.media.iterdir()), [orig.name, self.video.name])

    def test_original_of_a_track_and_backup_of_a_loose_srt_do_not_collide(self):
        # Show S01E01.eng.srt is backed up as Show S01E01.eng.srt.orig; the track's
        # original must not take (or lose to) that same name.
        # (that backup was made by saving before 2026-12-22; those files are still on disk)
        backup = self.media / "Show S01E01.eng.srt.orig"
        backup.write_text(subs.render_srt(NEW), encoding="utf-8")
        mkv.replace_subtitle(self.video, sub_track(self.video)["id"], NEW, self.cache)
        track_orig = mkv.orig_path(self.video, "eng")
        self.assertNotEqual(track_orig, backup)
        assert_starts(self, subs.parse_srt(subs.read_text(backup)), NEW)      # the srt as it was
        assert_starts(self, subs.parse_srt(subs.read_text(track_orig)), OLD)  # the track as it was

    def test_track_orig_path_includes_the_sdh_flag(self):
        t = {"language": "eng", "forced": False, "hearing_impaired": True}
        self.assertEqual(mkv.track_orig_path(self.video, t).name, "Show S01E01.eng.sdh.mkvtrack.orig")

    def test_find_srts_does_not_list_the_orig(self):
        mkv.replace_subtitle(self.video, sub_track(self.video)["id"], NEW, self.cache)
        self.assertEqual(subs.find_srts(self.video), [])

    def test_when_the_orig_cannot_be_kept_nothing_is_replaced(self):
        before = self.video.read_bytes()
        os.chmod(self.media, 0o555)          # the .orig cannot be created
        with self.assertRaises(mkv.MkvError) as cm:
            mkv.replace_subtitle(self.video, sub_track(self.video)["id"], NEW, self.cache)
        self.assertIn("Er is niets vervangen", str(cm.exception))
        os.chmod(self.media, 0o755)
        self.assertEqual(self.video.read_bytes(), before)
        self.assertEqual([p.name for p in self.media.iterdir()], [self.video.name])

    def test_a_track_without_cues_is_not_replaced(self):
        empty = self.media / "Empty.mkv"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=2",
                        "-f", "srt", "-i", "-", "-map", "0:a", "-map", "1:s", "-c:a", "aac", "-c:s", "srt",
                        str(empty)], input=b"", check=True)
        before = empty.read_bytes()
        with self.assertRaises(mkv.MkvError):
            mkv.replace_subtitle(empty, sub_track(empty)["id"], NEW, self.cache)
        self.assertEqual(empty.read_bytes(), before)
        self.assertFalse(any(p.name.endswith(".orig") for p in self.media.iterdir()))


if __name__ == "__main__":
    unittest.main()
