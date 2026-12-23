#!/usr/bin/env python3
"""Second review: what is kept of a track that carries our own name, which release a file
belongs to, and putting back after an interrupted replacement."""
import asyncio
import errno
import os
import re
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sync_app import CUES, SyncApp, appmod, mkv, moved, write_srt_file  # noqa: E402

import notify  # noqa: E402
import player  # noqa: E402
import syncfiles  # noqa: E402

ENG = syncfiles.Key("eng", False, False)


def words(cues, tag):
    return [{**c, "text": f"{tag} {c['text']}"} for c in cues]


class Base(SyncApp):
    def replace(self, cues):
        tid = next(t["id"] for t in mkv.identify(self.video)["tracks"] if t["type"] == "subtitles")
        mkv.replace_subtitle(self.video, tid, cues, appmod.CACHE_DIR, track_name_fn=syncfiles.own_track_name)

    def originals(self):
        return sorted(p.name for p in self.media.glob("*.orig"))

    def listed(self):
        got = self.client.get("/api/browse", params={"path": str(self.media)}).json()["videos"][0]["subtitles"]
        return {s["name"]: s for s in got}

    def new_release(self, frequency=900):
        src = write_srt_file(self.d / "rel.srt", words(CUES, "Next"))
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=f={frequency}:d=12",
                        "-f", "srt", "-i", str(src), "-map", "0:a", "-map", "1:s", "-c:a", "aac", "-c:s", "srt",
                        "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=English", str(self.video)],
                       check=True)


class OwnName(Base):
    """A track named "... sync" can be an original that the convert button put in."""

    def test_replacing_it_without_any_other_copy_keeps_it_marked_unsure(self):
        self.make_video(("eng", "English sync", CUES))
        self.replace(moved(700))
        self.assertEqual(self.originals(), ["ep.eng.unsure.mkvtrack.orig"])
        self.assert_near(self.cues_of(self.media / self.originals()[0]), CUES)
        self.replace(moved(900))                                     # our own work: no copy per save
        self.assertEqual(self.originals(), ["ep.eng.unsure.mkvtrack.orig"])

    def test_a_loose_original_or_sync_makes_the_copy_unnecessary(self):
        for name in ("ep.en.srt", "ep.SYNC.en.srt"):
            self.make_video(("eng", "English sync", CUES))
            other = write_srt_file(self.media / name)
            self.replace(moved(700))
            self.assertEqual(self.originals(), [], name)
            other.unlink()

    def test_an_original_of_an_older_release_does_not_count(self):
        self.make_video(("eng", "English", CUES))
        self.replace(moved(700))                                     # .orig of the first release
        src = write_srt_file(self.d / "rel.srt", words(CUES, "Next"))
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=900:d=12",
                        "-f", "srt", "-i", str(src), "-map", "0:a", "-map", "1:s", "-c:a", "aac", "-c:s", "srt",
                        "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=English sync",
                        str(self.video)], check=True)                # new release, converted by hand
        self.replace(words(CUES, "Ours"))
        self.assertEqual(self.originals(), ["ep.eng.mkvtrack.orig", "ep.eng.unsure.mkvtrack.orig"])
        self.assert_near(self.cues_of(self.media / "ep.eng.unsure.mkvtrack.orig"), words(CUES, "Next"))
        current = mkv.orig_path(self.video, "eng")
        self.assertEqual(current.name, "ep.eng.unsure.mkvtrack.orig")

    def test_begin_makes_sync_and_says_it_is_not_certain(self):
        self.make_video(("eng", "English sync", CUES))
        self.extract(1)
        r = self.begin({"track_id": 1})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["unsure"])
        self.assert_near(self.cues_of(self.media / "ep.SYNC.en.srt.bak"), CUES)
        self.assertTrue(self.listed()["ep.SYNC.en.srt.bak"]["unsure"])
        track = self.client.get("/api/mkv/tracks", params={"path": str(self.video)}).json()["tracks"][-1]
        self.assertTrue(track["unsure"])


class UnsureSync(Base):
    """"Not certain" says what SYNC was made from, not what else lies next to the video."""

    def setUp(self):
        super().setUp()
        self.make_video(("eng", "English sync", CUES))
        self.replace(moved(700))
        self.assertEqual(self.originals(), ["ep.eng.unsure.mkvtrack.orig"])
        self.sync = self.media / "ep.SYNC.en.srt"

    def said(self):
        return self.listed().get(self.sync.name, self.listed().get(self.sync.name + ".bak"))["unsure"]

    def test_sync_from_the_unsure_copy_stays_marked(self):
        tid = next(t["id"] for t in mkv.identify(self.video)["tracks"] if t["type"] == "subtitles")
        r = self.begin({"track_id": tid})
        self.assertEqual((r.status_code, r.json()["from"], r.json()["unsure"]),
                         (200, "ep.eng.unsure.mkvtrack.orig", True), r.text)
        # a plain kept original that turns up later changes nothing about what SYNC came from
        write_srt_file(self.media / "ep.eng.mkvtrack.orig")
        self.assertTrue(self.said())
        self.assertTrue(self.begin({"track_id": tid}).json()["unsure"])

    def test_sync_from_a_loose_original_is_not_marked(self):
        loose = write_srt_file(self.media / "ep.en.srt")
        r = self.begin({"srt_path": str(loose)})
        self.assertEqual((r.status_code, r.json()["from"], r.json()["unsure"]), (200, "ep.en.srt", False), r.text)
        self.assertFalse(self.said())

    def test_a_sync_from_before_the_note_is_judged_as_before(self):
        write_srt_file(self.sync)
        self.assertTrue(self.said())
        r = self.begin({"srt_path": str(self.sync)})
        self.assertEqual((r.status_code, r.json()["created"], r.json()["unsure"]), (200, False, True), r.text)


class Releases(Base):
    def saved(self):
        self.make_video(("eng", "English", CUES))
        self.extract(1)
        self.assertEqual(self.save({"track_id": 1}, moved(700)).status_code, 200)

    def test_our_own_muxes_keep_it_the_same_release(self):
        self.saved()
        other = write_srt_file(self.d / "ep.nl.srt")
        mkv.ingest(self.video, other, appmod.CACHE_DIR)              # the convert button
        self.replace(moved(700))
        items = self.listed()
        self.assertEqual((items["ep.SYNCED.en.srt"]["stale"], items["ep.SYNC.en.srt.bak"]["stale"]), (False, False))

    def test_a_picture_from_another_program_stays_the_same_release(self):
        """The first mux puts the picture first and rewrites the key frames of HEVC."""
        got = {}
        for codec in ("libx264", "libx265"):
            for freq in (440, 900):
                video = self.media / f"{codec}{freq}.mkv"
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"sine=f={freq}:d=6",
                                "-f", "lavfi", "-i", f"testsrc=d=6:s=160x120:r=24,hue=h={freq}", "-map", "0:a",
                                "-map", "1:v", "-c:v", codec, "-c:a", "aac", str(video)],
                               check=True, stderr=subprocess.DEVNULL)
                before = syncfiles.release_id(video)
                self.assertEqual([t["type"] for t in mkv.identify(video)["tracks"]], ["audio", "video"])
                srt = write_srt_file(self.d / "own.en.srt")
                for _ in range(2):
                    muxed = self.d / "muxed.mkv"
                    subprocess.run(["mkvmerge", "-q", "-o", str(muxed), "-S", str(video), str(srt)],
                                   check=True, env={**os.environ, "LC_ALL": "C.UTF-8"})
                    os.replace(muxed, video)
                    self.assertEqual(syncfiles.release_id(video), before, codec)
                got[codec, freq] = before
        self.assertEqual(len(set(got.values())), 4, got)             # and other pictures do differ

    def test_after_a_new_release_the_old_files_say_so_and_save_asks(self):
        self.saved()
        self.new_release()
        items = self.listed()
        self.assertEqual((items["ep.SYNCED.en.srt"]["stale"], items["ep.SYNC.en.srt.bak"]["stale"]), (True, True))
        source = {"srt_path": str(self.media / "ep.SYNCED.en.srt")}
        r = self.save(source, moved(800))
        self.assertEqual((r.status_code, r.json()["detail"]), (409, {"code": "stale_confirm"}))
        r = self.save(source, moved(800), stale_ok=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(self.listed()["ep.SYNCED.en.srt"]["stale"])

    def test_a_release_that_cannot_be_told_withdraws_the_old_note(self):
        self.saved()
        self.new_release()
        # SYNCED is written for the new release, but its identity cannot be told at that moment
        with mock.patch.object(syncfiles, "release_id", lambda video: None):
            syncfiles.note_release(self.video, "ep.SYNCED.en.srt")
        self.assertEqual(syncfiles.release_state(self.video, "ep.SYNCED.en.srt"), "unknown")
        self.assertEqual(syncfiles.release_state(self.video, "ep.SYNC.en.srt"), "stale")   # the others stay

    def test_in_the_mkv_is_only_said_when_it_is_noted(self):
        self.make_video(("eng", "English", CUES))
        synced = write_srt_file(self.media / "ep.SYNCED.en.srt")
        item = appmod.pending.enqueue(self.video, "eng|0|0", synced, syncfiles.sha256_file(synced))
        appmod.pending._update(item["id"], state="done", embedded_sha256=item["sha256"], finished=1e12)
        self.assertEqual(self.listed()[synced.name]["embed_status"], "unknown")     # from before: no note
        syncfiles.note_release(self.video, synced.name)
        self.assertEqual(self.listed()[synced.name]["embed_status"], "in_mkv")

    def test_an_added_track_takes_the_loose_file_as_its_original(self):
        self.make_video(("eng", "English", CUES))
        self.replace(moved(700))                                     # .orig of the first release
        self.make_video(("dut", "Nederlands", CUES))                 # new release, no English track
        loose = write_srt_file(self.media / "ep.en.srt", words(CUES, "Loose"))
        synced = write_srt_file(self.d / "ep.en.srt", words(CUES, "Loose"))
        mkv.ingest(self.video, synced, appmod.CACHE_DIR, track_name_fn=syncfiles.own_track_name, force=True)
        tracks = mkv.identify(self.video)["tracks"]
        got = syncfiles.files_for(self.video, ENG, tracks, prefer="track")["original"]
        self.assertEqual((got.kind, got.path), ("srt", loose))
        ours = next(t["id"] for t in tracks if t.get("name") == "Engels SYNCED")
        self.assertEqual(appmod._align_source(self.video, None, ours)[0], loose)


class PutBack(Base):
    def setUp(self):
        super().setUp()
        self.make_video(("eng", "English", CUES))
        self.old = self.media / ".ep.mkv.syncold"
        self.part = self.media / ".ep.mkv.syncpart"
        p = mock.patch.object(notify, "notify_ha", lambda summary, ok: True)
        p.start()
        self.addCleanup(p.stop)

    def test_a_left_over_of_a_successful_replacement_is_never_put_back(self):
        os.replace(self.video, self.old)        # the video was renamed or removed later: no .syncpart
        mkv._cleanup_orphans(self.media)
        self.assertTrue(self.old.is_file())
        self.assertFalse(self.video.exists())

    def test_a_video_that_appears_meanwhile_is_not_overwritten(self):
        os.replace(self.video, self.old)
        self.part.write_bytes(b"new")
        real = mkv.identify

        def appears(path):
            got = real(path)
            self.video.write_bytes(b"the new download")
            return got

        with mock.patch.object(mkv, "identify", appears), \
             mock.patch.object(mkv.os.path, "lexists", lambda p: False):
            mkv._put_back(self.old, self.video)
        self.assertEqual(self.video.read_bytes(), b"the new download")
        self.assertTrue(self.old.is_file())


class EventLoop(unittest.TestCase):
    def test_the_paths_of_jellyfin_are_mapped_outside_the_event_loop(self):
        threads = []

        def mapping(path):
            threads.append(threading.current_thread())
            return path

        class Jf:
            async def call(self, *a, **k):
                return {"Items": [{"Path": "/m/ep.mkv", "Id": "1"}]}

        cfg = player.Config(map_path=mapping)
        with mock.patch.object(player, "_ids", {}):
            self.assertEqual(asyncio.run(player.item_id_for_video(Jf(), "/m/ep.mkv", cfg)), "1")
        self.assertTrue(threads)
        self.assertNotIn(threading.main_thread(), threads)


class Readme(Base):
    def test_the_rename_command_in_the_readme(self):
        text = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
        script = re.search(r"python3 - \"\$f\" <<'EOF'\n(.*?)\nEOF\n", text, re.S).group(1)
        self.make_video(("dut", "Nederlands", CUES), ("eng", "Engels", CUES))
        r = subprocess.run([sys.executable, "-", str(self.video)], input=script, text=True, capture_output=True,
                           env={**os.environ, "LC_ALL": "C.UTF-8"})
        self.assertEqual(r.returncode, 0, r.stderr)
        names = [t["name"] for t in mkv.identify(self.video)["tracks"] if t["type"] == "subtitles"]
        self.assertEqual(names, ["Nederlands", "Engels SYNCED"])
        again = subprocess.run([sys.executable, "-", str(self.video)], input=script, text=True, capture_output=True,
                               env={**os.environ, "LC_ALL": "C.UTF-8"})
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("nothing changed", again.stderr)


if __name__ == "__main__":
    unittest.main()
