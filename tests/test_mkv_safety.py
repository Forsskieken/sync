#!/usr/bin/env python3
"""Nothing half written is ever taken as whole, and nothing that is the only copy is thrown
away: extraction into the cache, the kept originals next to a video, and what a broken
replacement leaves behind. All on generated files in a temporary folder."""
import errno
import os
import resource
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
import mkv  # noqa: E402
import notify  # noqa: E402
import subs  # noqa: E402
import syncfiles  # noqa: E402
from test_mkv_orig import make_video  # noqa: E402

BIG = [{"start": 100 * n, "end": 100 * n + 90, "text": f"Line {n} " + "x" * 80} for n in range(400)]
ENG = syncfiles.Key("eng", False, False)


def release(tag):
    return [{"start": 1000 * n, "end": 1000 * n + 800, "text": f"Release {tag} line {n}."} for n in range(5)]


def texts(path):
    return [c["text"] for c in subs.parse_srt(subs.read_text(path))]


@unittest.skipUnless(mkv.shutil.which("mkvmerge"), "mkvtoolnix missing")
class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()
        self.media = self.d / "media"
        self.media.mkdir()
        self.cache = self.d / "cache"
        self.video = self.media / "Show S01E01.mkv"

    def make(self, cues, codec=None):
        self.video.unlink(missing_ok=True)
        make_video(self.video, self.d, cues)
        # A new release is a new file: never the cache key of the previous one.
        os.utime(self.video, ns=(time.time_ns(), time.time_ns()))
        return self.track()

    def track(self):
        return next(t for t in mkv.identify(self.video)["tracks"] if t["type"] == "subtitles")

    def extract_job(self, track_id):
        job = mkv.submit_extract(self.video, track_id, self.cache)
        for _ in range(600):
            job = mkv.get_job(job["id"])
            if job["state"] not in mkv.JOB_STATES_ACTIVE:
                return job
            time.sleep(0.05)
        self.fail("the extraction did not finish within 30 s")

    def cache_files(self):
        return sorted(p.name for p in (self.cache / "embedded").glob("*"))


class Extraction(Base):
    def limit_file_size(self, size):
        """A real write failure: no file may grow past `size`. The child is killed (SIGXFSZ)
        half way, exactly like a full disk or a restart leaves a partial file."""
        old = resource.getrlimit(resource.RLIMIT_FSIZE)
        self.addCleanup(resource.setrlimit, resource.RLIMIT_FSIZE, old)
        resource.setrlimit(resource.RLIMIT_FSIZE, (size, old[1]))
        return lambda: resource.setrlimit(resource.RLIMIT_FSIZE, old)

    def test_an_interrupted_extraction_leaves_nothing_that_counts_as_the_track(self):
        track = self.make(BIG)
        restore = self.limit_file_size(8192)
        first = self.extract_job(track["id"])
        restore()
        self.assertEqual(first["state"], "error")
        self.assertFalse(mkv.cache_path(self.cache, self.video, track["id"]).exists())
        self.assertEqual(self.cache_files(), [])
        second = self.extract_job(track["id"])
        self.assertEqual((second["state"], len(second["cues"])), ("done", len(BIG)))

    def test_the_cache_file_appears_only_when_it_is_complete(self):
        track = self.make(release("A"))
        dest = mkv.cache_path(self.cache, self.video, track["id"])
        real, seen = mkv._extract_track, []

        def extract_and_look(path, track_id, out, job):
            real(path, track_id, out, job)
            seen.append((dest.exists(), out != dest))

        with mock.patch.object(mkv, "_extract_track", extract_and_look):
            mkv.extract(self.video, track["id"], dest)
            mkv.extract(self.video, track["id"], dest)      # a second one over the first
        self.assertEqual(seen[0], (False, True))
        self.assertEqual(len(texts(dest)), 5)
        self.assertEqual(self.cache_files(), [dest.name])

    def test_two_extractions_of_one_track_use_their_own_temporary_file(self):
        track = self.make(release("A"))
        dest = mkv.cache_path(self.cache, self.video, track["id"])
        real, outs = mkv._extract_track, []

        def nested(path, track_id, out, job):
            outs.append(out)
            if len(outs) == 1:
                mkv.extract(self.video, track["id"], dest)   # the other one, in the middle
            real(path, track_id, out, job)

        with mock.patch.object(mkv, "_extract_track", nested):
            mkv.extract(self.video, track["id"], dest)
        self.assertNotEqual(outs[0], outs[1])
        self.assertEqual(len(texts(dest)), 5)

    def test_a_disk_that_fills_up_during_the_conversion_leaves_no_cache_file(self):
        self.video.unlink(missing_ok=True)
        make_video(self.video, self.d, release("A"))
        track = self.track()
        ass = {**track, "codec_id": "S_TEXT/ASS"}

        def half(raw, dest, label):
            dest.write_text("1\n00:00:00,000 --> 00:00:00,800\nRele", encoding="utf-8")
            raise mkv.MkvError("ffmpeg: " + os.strerror(errno.ENOSPC))

        dest = mkv.cache_path(self.cache, self.video, track["id"])
        with mock.patch.object(mkv, "identify", return_value={"tracks": [ass]}), \
             mock.patch.object(mkv, "_convert_to_srt", half), self.assertRaises(mkv.MkvError):
            mkv.extract(self.video, track["id"], dest)
        self.assertEqual(self.cache_files(), [])

    def test_a_cache_file_of_the_old_version_is_not_trusted(self):
        track = self.make(release("A"))
        old = self.cache / "embedded" / f"{mkv._cache_key(self.video)}-t{track['id']}.srt"
        old.parent.mkdir(parents=True)
        old.write_text("1\n00:00:00,000 --> 00:00:00,800\nhalf\n", encoding="utf-8")
        job = self.extract_job(track["id"])
        self.assertEqual(len(job["cues"]), 5)


class Originals(Base):
    def replace(self, cues, **kw):
        mkv.replace_subtitle(self.video, self.track()["id"], cues, self.cache,
                             track_name_fn=syncfiles.own_track_name, **kw)

    def orig(self):
        return mkv.orig_path(self.video, "eng")

    def test_a_new_release_gets_its_own_original_and_the_old_one_stays(self):
        self.make(release("A"))
        self.replace(release("ours"))
        first = self.orig()
        before = first.read_bytes()
        self.make(release("B"))
        self.assertEqual(syncfiles.files_for(self.video, ENG)["original"].kind, "track")
        self.replace(release("ours2"))
        second = self.orig()
        self.assertNotEqual(second, first)
        self.assertEqual(second.name, "Show S01E01.eng.2.mkvtrack.orig")
        self.assertEqual(texts(second), [c["text"] for c in release("B")])
        self.assertEqual(first.read_bytes(), before)
        source = syncfiles.files_for(self.video, ENG)["original"]
        self.assertEqual((source.kind, source.path), ("mkvorig", second))
        # and back to the first release: that one is current again
        self.make(release("A"))
        self.replace(release("ours3"))
        self.assertEqual(texts(self.orig()), [c["text"] for c in release("A")])
        self.assertEqual(first.read_bytes(), before)
        self.assertEqual(texts(second), [c["text"] for c in release("B")])

    def test_the_same_release_again_makes_no_extra_copy(self):
        self.make(release("A"))
        self.replace(release("ours"))
        self.make(release("A"))
        self.replace(release("ours2"))
        self.assertEqual([p.name for p in sorted(self.media.glob("*.orig"))], ["Show S01E01.eng.mkvtrack.orig"])

    def test_our_own_track_is_never_kept_as_a_certain_original(self):
        self.video.unlink(missing_ok=True)
        make_video(self.video, self.d, release("ours"))
        self.replace(release("ours2"))                    # keeps "ours": not named as ours yet
        self.orig().unlink()
        self.replace(release("ours3"))                    # now the track is called SYNCED
        kept = self.orig()                                # nothing else left: kept, but marked
        self.assertEqual(kept.name, "Show S01E01.eng.unsure.mkvtrack.orig")
        self.assertEqual(texts(kept), [c["text"] for c in release("ours2")])


class LeftBehind(Base):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(self.d / "state")})
        env.start()
        self.addCleanup(env.stop)
        self.sent = []
        p = mock.patch.object(notify, "notify_ha", lambda summary, ok: self.sent.append(summary) or True)
        p.start()
        self.addCleanup(p.stop)
        make_video(self.video, self.d, release("A"))
        self.old = self.media / f".{self.video.name}.syncold"
        self.part = self.media / f".{self.video.name}.syncpart"

    def age(self, *paths):
        past = time.time() - 8 * 3600
        for p in paths:
            os.utime(p, (past, past))

    def test_a_replacement_stopped_between_the_two_renames_is_put_back(self):
        content = self.video.read_bytes()
        os.replace(self.video, self.old)                   # the service stopped right here
        self.part.write_bytes(b"new, unchecked")
        self.age(self.old, self.part)
        mkv._cleanup_orphans(self.media)
        self.assertEqual(self.video.read_bytes(), content)
        self.assertFalse(self.old.exists())
        self.assertTrue(self.part.exists(), "kept: the video was missing when it was looked at")
        self.assertEqual(len(self.sent), 1)

    def test_what_cannot_be_put_back_stays_and_is_said_once(self):
        os.unlink(self.video)
        self.old.write_bytes(b"not an mkv")
        self.part.write_bytes(b"half a mux")
        self.age(self.old, self.part)
        mkv._cleanup_orphans(self.media)
        mkv._cleanup_orphans(self.media)
        self.assertTrue(self.old.exists() and self.part.exists())
        self.assertFalse(self.video.exists())
        self.assertEqual(len(self.sent), 1)

    def test_left_overs_next_to_a_whole_video_are_still_removed(self):
        content = self.video.read_bytes()
        self.old.write_bytes(b"x")
        self.part.write_bytes(b"x")
        self.age(self.old, self.part)
        mkv._cleanup_orphans(self.media)
        self.assertEqual(sorted(p.name for p in self.media.iterdir()), [self.video.name])
        self.assertEqual(self.video.read_bytes(), content)

    def test_a_symlink_is_never_put_back(self):
        outside = self.d / "outside.mkv"
        os.replace(self.video, outside)
        os.symlink(outside, self.old)
        mkv._cleanup_orphans(self.media)
        self.assertFalse(os.path.lexists(self.video))
        self.assertTrue(outside.exists())


class BothRenamesFail(Base):
    def test_the_job_says_the_video_is_gone_both_files_stay_and_tidy_puts_it_back(self):
        self.make(release("A"))
        content = self.video.read_bytes()
        real = os.replace

        def stuck(src, dst):
            if Path(dst) == self.video:
                raise OSError(errno.EBUSY, "busy")     # neither the new file nor the old one gets in
            real(src, dst)

        job = mkv._new_job("replace-sub", self.video)
        with mock.patch.object(mkv.os, "replace", stuck), \
             mock.patch.object(notify, "notify_ha", lambda summary, ok: True):
            mkv._run_replace_job(job, self.video, self.track()["id"], release("new"), self.cache, None,
                                 mkv._FileLock(self.cache))
        self.assertEqual((job["state"], job["catastrophic"]), ("error", True))
        self.assertFalse(self.video.exists())
        for suffix in (".syncold", ".syncpart"):
            self.assertTrue((self.media / f".{self.video.name}{suffix}").is_file(), suffix)
        with mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(self.d / "state")}), \
             mock.patch.object(notify, "notify_ha", lambda summary, ok: True):
            mkv.tidy(self.media, self.cache)
        self.assertEqual(self.video.read_bytes(), content)


class JobState(Base):
    def test_the_error_is_there_as_soon_as_the_state_says_so(self):
        class Watch(dict):
            def __setitem__(self, k, v):
                if k == "state" and v == "error":
                    self.snapshot = dict(self)
                super().__setitem__(k, v)

        self.make(release("A"))
        for exc, key in ((mkv.MkvInUse("in use", None), "in_use"), (RuntimeError("boom"), "unexpected")):
            job = Watch(mkv._new_job("replace-sub", self.video))
            with mock.patch.object(mkv, "replace_subtitle", side_effect=exc):
                mkv._run_replace_job(job, self.video, 1, [], self.cache, None, mkv._FileLock(self.cache))
            self.assertIn(key, job.snapshot)
            self.assertIsNotNone(job.snapshot["error"])


if __name__ == "__main__":
    unittest.main()
