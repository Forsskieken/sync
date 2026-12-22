#!/usr/bin/env python3
"""syncfiles.py: the names, roles and originals of SYNC and SYNCED, and the atomic write."""
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mkv  # noqa: E402
import subs  # noqa: E402
import syncfiles as sf  # noqa: E402

CUES = [{"start": 1000 * n, "end": 1000 * n + 800, "text": f"Line {n}."} for n in range(3)]
ENG = sf.Key("eng", False, False)


def track(tid, language="eng", name=None, codec="S_TEXT/UTF8", editable=True, forced=False, sdh=False):
    return {"id": tid, "type": "subtitles", "language": language, "name": name, "codec_id": codec,
            "editable": editable, "forced": forced, "hearing_impaired": sdh}


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()
        self.video = self.d / "Show - S02E02.mkv"
        self.video.write_bytes(b"x")
        self.roots = [self.d]

    def srt(self, name, cues=CUES):
        p = self.d / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(subs.render_srt(cues), encoding="utf-8")
        return p


class Names(Base):
    def test_episode_and_film(self):
        self.assertEqual(sf.sync_path(self.video, ENG).name, "Show - S02E02.SYNC.en.srt")
        self.assertEqual(sf.synced_path(self.video, ENG).name, "Show - S02E02.SYNCED.en.srt")
        film = self.d / "Film (2019).mp4"
        self.assertEqual(sf.synced_path(film, sf.Key("nld", False, False)).name, "Film (2019).SYNCED.nl.srt")

    def test_forced_sdh_and_a_language_without_two_letters(self):
        self.assertEqual(sf.synced_path(self.video, sf.Key("eng", True, True)).name,
                         "Show - S02E02.SYNCED.en.forced.sdh.srt")
        self.assertEqual(sf.sync_path(self.video, sf.Key("ces", False, False)).name,
                         "Show - S02E02.SYNC.ces.srt")

    def test_names_read_back_as_the_same_key(self):
        for key in (ENG, sf.Key("nld", True, False), sf.Key("ces", False, True), sf.Key("hin", False, False)):
            name = sf.synced_path(self.video, key).name
            self.assertEqual(sf.key_of_srt(self.video.stem, name), key, name)

    def test_without_a_language_there_is_no_name(self):
        for bad in ("und", "../x", "English", ""):
            with self.assertRaises(sf.SyncNameError):
                sf.synced_path(self.video, sf.Key(bad, False, False))
        self.assertIsNone(sf.key_of_track(track(1, "und")))
        self.assertEqual(sf.key_of_track(track(1, "und"), "en"), ENG)
        self.assertIsNone(sf.key_of_track(track(1, "und"), "nonsense"))

    def test_longer_than_255_bytes_is_refused(self):
        with self.assertRaises(sf.SyncNameError):
            sf.sync_path(self.d / ("é" * 125 + ".mkv"), ENG)

    def test_roles(self):
        stem = "Show - S02E02"
        self.assertEqual(sf.role_of(stem, stem + ".SYNC.en.srt"), "sync")
        self.assertEqual(sf.role_of(stem, stem + ".SYNCED.en.forced.sdh.srt"), "synced")
        # only the exact name this tool writes
        for foreign in (".synced.en.srt", ".en.SYNC.srt", ".en.synced.srt", ".SYNC.eng.srt", ".SYNCED.srt"):
            self.assertEqual(sf.role_of(stem, stem + foreign), "original", foreign)
        self.assertEqual(sf.role_of(stem, stem + ".en.srt"), "original")
        self.assertEqual(sf.role_of("In Sync", "In Sync.en.srt"), "original")
        self.assertEqual(sf.key_str(sf.Key("eng", False, True)), "eng|0|1")

    def test_find_srts_gives_role_and_key(self):
        self.srt("Show - S02E02.en.srt")
        self.srt("Show - S02E02.SYNC.en.srt")
        self.srt("Show - S02E02.srt")
        got = {i["name"]: (i["role"], i["key"]) for i in subs.find_srts(self.video)}
        self.assertEqual(got, {"Show - S02E02.en.srt": ("original", "eng|0|0"),
                               "Show - S02E02.SYNC.en.srt": ("sync", "eng|0|0"),
                               "Show - S02E02.srt": ("original", None)})


class Targets(Base):
    def test_a_symlink_as_target_is_refused_and_its_goal_untouched(self):
        goal = self.srt("elsewhere.srt")
        before = goal.read_bytes()
        target = sf.synced_path(self.video, ENG)
        target.symlink_to(goal)
        with self.assertRaises(sf.SyncPathError):
            sf.write(self.video, target, CUES[:1], roots=self.roots)
        self.assertEqual(goal.read_bytes(), before)

    def test_a_target_outside_the_folder_or_the_roots_is_refused(self):
        other = self.d / "sub"
        other.mkdir()
        for bad in (other / "x.srt", self.d.parent / "x.srt"):
            with self.assertRaises(sf.SyncPathError):
                sf.write(self.video, bad, CUES, roots=self.roots)
            self.assertFalse(bad.exists())
        with self.assertRaises(sf.SyncPathError):
            sf.checked_target(self.video, sf.synced_path(self.video, ENG), [other])


class Write(Base):
    def test_mode_group_and_content(self):
        others = [g for g in os.getgroups() if g != os.getgid()]
        if others:
            os.chown(self.video, -1, others[0])
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        target = sf.sync_path(self.video, ENG)
        out = sf.write(self.video, target, CUES, roots=self.roots)
        st = target.stat()
        self.assertEqual(st.st_mode & 0o777, 0o664)
        self.assertEqual(st.st_gid, self.video.stat().st_gid)
        self.assertEqual(subs.parse_srt(subs.read_text(target)), CUES)
        self.assertEqual(out, {"sha256": sf.sha256_file(target), "created": True})
        self.assertEqual([p.name for p in self.d.iterdir() if p.name.startswith(".")], [])

    def test_create_only_leaves_an_existing_file_byte_identical(self):
        target = sf.sync_path(self.video, ENG)
        target.write_bytes(b"anything at all, not even a srt")
        out = sf.write(self.video, target, CUES, create_only=True, roots=self.roots)
        self.assertFalse(out["created"])
        self.assertEqual(target.read_bytes(), b"anything at all, not even a srt")

    def test_a_long_name_still_has_room_for_the_temporary_file(self):
        video = self.d / ("a" * 240 + ".mkv")
        video.write_bytes(b"x")
        sf.write(video, sf.sync_path(video, ENG), CUES, roots=self.roots)
        self.assertTrue(sf.sync_path(video, ENG).is_file())

    def test_a_reader_never_sees_half_a_file(self):
        target = sf.synced_path(self.video, ENG)
        many = [{"start": n * 1000, "end": n * 1000 + 500, "text": "x" * 200} for n in range(3000)]
        sf.write(self.video, target, many, roots=self.roots)
        whole = len(target.read_bytes())
        sizes, stop = set(), threading.Event()

        def read():
            while not stop.is_set():
                sizes.add(len(target.read_bytes()))

        t = threading.Thread(target=read)
        t.start()
        try:
            for _ in range(40):
                sf.write(self.video, target, many, roots=self.roots)
        finally:
            stop.set()
            t.join()
        self.assertEqual(sizes, {whole})

    def test_cleanup_parts_only_removes_old_files_of_our_own(self):
        old = self.d / ".x.SYNC.en.srt.part-0123abcd"
        new = self.d / ".y.srt.part-0123abcd"
        other = self.d / ".film.mkv.syncpart"
        for p in (old, new, other):
            p.write_bytes(b"x")
        for p in (old, other):
            os.utime(p, (time.time() - 7 * 3600,) * 2)
        sf.cleanup_parts(self.d)
        self.assertEqual([old.exists(), new.exists(), other.exists()], [False, True, True])


class FilesFor(Base):
    def test_a_loose_original_and_its_orig_backup(self):
        loose = self.srt("Show - S02E02.en.srt")
        self.assertEqual(sf.files_for(self.video, ENG, [])["original"], sf.Source("srt", loose))
        orig = self.srt("Show - S02E02.en.srt.orig", CUES[:1])
        self.assertEqual(sf.files_for(self.video, ENG, [])["original"], sf.Source("srt", orig))

    def test_work_files_are_not_originals_and_are_reported(self):
        sync = self.srt("Show - S02E02.SYNC.en.srt")
        synced = self.srt("Show - S02E02.SYNCED.en.srt")
        got = sf.files_for(self.video, ENG, [])
        self.assertEqual((got["original"], got["sync"], got["synced"]), (None, sync, synced))

    def test_subs_folder_and_the_copy_next_to_the_video_wins(self):
        inside = self.srt("Subs/Show - S02E02/2_English.srt")
        self.assertEqual(sf.files_for(self.video, ENG, [])["original"], sf.Source("subs", inside))
        beside = self.srt("Show - S02E02.en.srt")
        self.assertEqual(sf.files_for(self.video, ENG, [])["original"], sf.Source("srt", beside))

    def test_two_loose_originals_are_ambiguous(self):
        self.srt("Show - S02E02.en.srt")
        self.srt("Show - S02E02.English.srt")
        got = sf.files_for(self.video, ENG, [])
        self.assertIsNone(got["original"])
        self.assertEqual(len(got["ambiguous"]), 2)

    def test_the_saved_track_original_beats_our_own_track(self):
        tracks = [track(2, name="English SYNCED")]
        self.assertIsNone(sf.files_for(self.video, ENG, tracks)["original"])      # ours is never one
        orig = self.srt("Show - S02E02.eng.mkvtrack.orig")
        self.assertEqual(sf.files_for(self.video, ENG, tracks)["original"], sf.Source("mkvorig", orig))

    def test_a_track_that_is_not_ours_beats_our_own_and_two_are_ambiguous(self):
        tracks = [track(2, name="English sync"), track(3, name="English"), track(4, "nld"),
                  track(5, codec="S_HDMV/PGS", editable=False)]
        self.assertEqual(sf.files_for(self.video, ENG, tracks)["original"], sf.Source("track", None, 3))
        tracks.append(track(6, name="English Commentary"))
        got = sf.files_for(self.video, ENG, tracks)
        self.assertIsNone(got["original"])
        self.assertEqual([s.track_id for s in got["ambiguous"]], [3, 6])

    def test_a_track_that_is_not_ours_beats_a_kept_original_of_an_older_release(self):
        self.srt("Show - S02E02.eng.mkvtrack.orig")
        got = sf.files_for(self.video, ENG, [track(3, name="English")])["original"]
        self.assertEqual(got, sf.Source("track", None, 3))

    def test_prefer_says_where_the_work_started(self):
        loose = self.srt("Show - S02E02.en.srt")
        tracks = [track(2)]
        self.assertEqual(sf.files_for(self.video, ENG, tracks)["original"].path, loose)
        self.assertEqual(sf.files_for(self.video, ENG, tracks, prefer="track")["original"].track_id, 2)

    def test_tracks_are_read_from_a_real_mkv(self):
        src = self.srt("in.txt")
        real = self.d / "Real.mkv"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=5", "-f", "srt",
                        "-i", str(src), "-map", "0:a", "-map", "1:s", "-c:a", "aac", "-c:s", "srt",
                        "-metadata:s:s:0", "language=eng", str(real)], check=True)
        self.assertEqual(sf.files_for(real, ENG)["original"].kind, "track")


class OwnTracks(unittest.TestCase):
    def test_names(self):
        self.assertEqual(sf.own_track_name("English sync"), "English SYNCED")
        self.assertEqual(sf.own_track_name("English SYNCED"), "English SYNCED")
        self.assertEqual(sf.own_track_name("English"), "English SYNCED")
        self.assertEqual(sf.own_track_name(""), "SYNCED")
        self.assertEqual(sf.own_track_name("sync"), "SYNCED")

    def test_recognised(self):
        for name in ("English SYNCED", "English sync"):
            self.assertTrue(sf.is_own_track({"name": name}), name)
        for name in ("English", "Unsynced", "In Sync Commentary", None):
            self.assertFalse(sf.is_own_track({"name": name}), name)


if __name__ == "__main__":
    unittest.main()
