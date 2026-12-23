#!/usr/bin/env python3
"""/api/sync/begin: SYNC is a copy of the original, made once and never written again."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sync_app import CUES, SyncApp, appmod, mkv, moved, write_srt_file


class Begin(SyncApp):
    def test_from_an_embedded_track_and_only_once(self):
        self.make_video(("eng", "English", CUES))
        self.extract(1)
        with self.assertLogs("sync", "INFO") as logs:
            r = self.begin({"track_id": 1})
        self.assertEqual(r.status_code, 200, r.text)
        sync = self.media / "ep.SYNC.en.srt.bak"
        self.assertEqual((r.json()["sync"], r.json()["created"], r.json()["key"], r.json()["synced_name"]),
                         (str(sync), True, "eng|0|0", "ep.SYNCED.en.srt"))
        self.assert_near(self.cues_of(sync), CUES)
        self.assertIn("begin: ep.SYNC.en.srt.bak created from embedded track 1 (6 cues)", logs.output[0])
        before = (sync.read_bytes(), sync.stat().st_mtime_ns)
        r = self.begin({"track_id": 1})
        self.assertEqual(r.json()["created"], False)
        self.assertEqual((sync.read_bytes(), sync.stat().st_mtime_ns), before)

    def test_an_existing_sync_needs_no_source_any_more(self):
        # The cache is emptied every night; a later session must not fail on that.
        self.make_video(("eng", "English", CUES))
        self.extract(1)
        self.begin({"track_id": 1})
        mkv.cache_path(appmod.CACHE_DIR, self.video, 1).unlink()
        r = self.begin({"track_id": 1})
        self.assertEqual((r.status_code, r.json()["created"]), (200, False), r.text)

    def test_an_own_track_with_a_kept_original_gives_the_original(self):
        self.make_video(("eng", "English sync", moved(4000)))
        write_srt_file(self.media / "ep.eng.mkvtrack.orig", CUES)
        r = self.begin({"track_id": 1})          # nothing extracted: not needed
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["from"], "ep.eng.mkvtrack.orig")
        self.assertEqual(self.cues_of(r.json()["sync"]), CUES)

    def test_a_cp1252_srt_gives_a_utf8_copy_with_the_same_text(self):
        self.video.write_bytes(b"x")
        cues = [{"start": 1000, "end": 2000, "text": "Café — déjà “vu”."}]
        loose = write_srt_file(self.media / "ep.en.srt", cues, "cp1252")
        r = self.begin({"srt_path": str(loose)})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((self.media / "ep.SYNC.en.srt.bak").read_bytes().decode("utf-8").splitlines()[2], cues[0]["text"])

    def test_the_backup_of_an_earlier_save_is_the_original(self):
        self.video.write_bytes(b"x")
        loose = write_srt_file(self.media / "ep.en.srt", moved(5000))
        write_srt_file(self.media / "ep.en.srt.orig", CUES)
        self.assertEqual(self.cues_of(self.begin({"srt_path": str(loose)}).json()["sync"]), CUES)

    def test_a_subs_folder_file_gets_its_copy_next_to_the_video(self):
        self.video.write_bytes(b"x")
        inside = write_srt_file(self.media / "Subs" / "ep" / "2_English.srt")
        r = self.begin({"srt_path": str(inside)})
        self.assertEqual(r.json()["sync"], str(self.media / "ep.SYNC.en.srt.bak"), r.text)

    def test_a_synced_file_that_is_open_copies_the_original_not_itself(self):
        self.video.write_bytes(b"x")
        write_srt_file(self.media / "ep.en.srt", CUES)
        synced = write_srt_file(self.media / "ep.SYNCED.en.srt", moved(3000))
        self.assertEqual(self.cues_of(self.begin({"srt_path": str(synced)}).json()["sync"]), CUES)

    def test_a_track_without_language_needs_one(self):
        self.make_video(("und", "x", CUES))
        self.extract(1)
        r = self.begin({"track_id": 1})
        self.assertEqual((r.status_code, r.json()["detail"]), (422, {"code": "language_unknown"}))
        r = self.begin({"track_id": 1}, language="eng")
        self.assertEqual(r.json()["sync"], str(self.media / "ep.SYNC.en.srt.bak"), r.text)

    def test_a_loose_srt_without_language_needs_one(self):
        self.video.write_bytes(b"x")
        bare = write_srt_file(self.media / "ep.srt")
        self.assertEqual(self.begin({"srt_path": str(bare)}).status_code, 422)
        self.assertEqual(self.begin({"srt_path": str(bare)}, language="nld").json()["key"], "nld|0|0")

    def test_refusals(self):
        self.make_video(("eng", "English", CUES))
        r = self.begin({"track_id": 1})
        self.assertEqual(r.status_code, 409, r.text)            # not extracted yet
        self.assertIn("spoor 1", r.json()["detail"])
        other = write_srt_file(self.media / "other.en.srt")
        self.assertEqual(self.begin({"srt_path": str(other)}).status_code, 400)
        outside = write_srt_file(self.d / "ep.en.srt")
        self.assertEqual(self.begin({"srt_path": str(outside)}).status_code, 403)
        self.assertEqual(self.begin({"track_id": 9}).status_code, 400)
        self.assertEqual(self.begin({}).status_code, 400)
        self.assertEqual(self.begin({"track_id": 1}, language="../x").status_code, 400)
        empty = self.media / "ep.en.srt"
        empty.write_text("not a subtitle")
        self.assertEqual(self.begin({"srt_path": str(empty)}).status_code, 422)
        self.assertEqual(list(self.media.glob("*SYNC*")), [])

    def test_the_lifespan_sets_the_guard_and_starts_the_queue(self):
        from unittest import mock
        with mock.patch.object(appmod.pending, "start_worker") as start, \
             mock.patch.object(mkv, "set_in_use_check") as hook:
            with self.client:
                pass
        start.assert_called_once()
        hook.assert_called_once_with(appmod.inuse.playing)


if __name__ == "__main__":
    unittest.main()
