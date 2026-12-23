#!/usr/bin/env python3
"""Cases the first review found in the web side: negative times, what SYNC is made from,
limits, and a list that must not hang the server."""
import asyncio
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sync_app import CUES, SyncApp, appmod, mkv, moved, write_srt_file  # noqa: E402

import syncfiles  # noqa: E402


class Times(SyncApp):
    def test_cues_shifted_before_zero_are_clamped_and_keep_their_text(self):
        self.video.write_bytes(b"x")
        srt = write_srt_file(self.media / "ep.en.srt")
        r = self.save({"srt_path": str(srt)}, moved(-1500))
        self.assertEqual(r.status_code, 200, r.text)
        got = self.cues_of(self.media / "ep.SYNCED.en.srt")
        self.assertEqual([c["text"] for c in got], [c["text"] for c in CUES])
        self.assertEqual([(c["start"], c["end"]) for c in got[:3]], [(0, 800), (0, 300), (500, 1300)])

    def test_a_refusal_names_the_cue(self):
        self.video.write_bytes(b"x")
        srt = write_srt_file(self.media / "ep.en.srt")
        cues = [dict(c) for c in CUES]
        cues[2]["text"] = "x" * (syncfiles.MAX_TEXT + 1)
        r = self.save({"srt_path": str(srt)}, cues)
        self.assertEqual(r.status_code, 400)
        self.assertIn("cue 3 (0:00:02)", r.json()["detail"])

    def test_more_than_5000_cues_and_long_lines_can_be_saved_but_not_aligned(self):
        self.video.write_bytes(b"x")
        many = [{"start": 100 * n, "end": 100 * n + 90, "text": "y" * 600 if n == 0 else "y"} for n in range(5001)]
        srt = write_srt_file(self.media / "ep.en.srt", many)
        self.assertEqual(self.save({"srt_path": str(srt)}, many).status_code, 200)
        self.assertTrue((self.media / "ep.SYNC.en.srt.bak").is_file())
        job = {}
        with mock.patch.object(mkv, "submit_task", lambda kind, f, cache, work: job.update(work=work) or {"id": "j"}):
            r = self.client.post("/api/align/start", json={"path": str(self.video), "lang": "eng",
                                                          "sub_path": str(srt), "from_ms": 0})
        if r.status_code == 200:                    # checked in the task
            with self.assertRaisesRegex(RuntimeError, "Uitlijnen kan 1 tot 5000 cues aan"):
                job["work"]({})
        else:
            self.assertIn("Uitlijnen kan 1 tot 5000 cues aan", r.json()["detail"])


class SyncSource(SyncApp):
    def test_an_open_track_that_is_not_ours_is_its_own_original(self):
        # a kept original of an older release and a loose srt are next to it
        self.make_video(("eng", "English", moved(100)))
        write_srt_file(self.media / "ep.eng.mkvtrack.orig", moved(9000))
        write_srt_file(self.media / "ep.en.srt", moved(5000))
        self.extract(1)
        self.assertEqual(self.begin({"track_id": 1}).status_code, 200)
        self.assert_near(self.cues_of(self.media / "ep.SYNC.en.srt.bak"), moved(100))

    def test_sync_from_our_own_named_track_is_marked_not_certain(self):
        self.make_video(("eng", "English SYNCED", moved(100)))
        self.extract(1)
        r = self.begin({"track_id": 1})
        self.assertEqual((r.status_code, r.json()["unsure"]), (200, True), r.text)

    def test_sync_is_never_made_from_a_work_file_and_save_goes_on(self):
        self.make_video(("eng", "English SYNCED", moved(100)))
        synced = write_srt_file(self.media / "ep.SYNCED.en.srt", moved(100))
        r = self.save({"srt_path": str(synced)}, moved(700))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(r.json()["sync"])
        self.assertIn("geen SYNC", r.json()["sync_error"])
        self.assertFalse((self.media / "ep.SYNC.en.srt.bak").exists())
        self.assert_near(self.cues_of(synced), moved(700))

    def test_an_unreadable_original_does_not_hold_back_the_save(self):
        self.video.write_bytes(b"x")
        srt = self.media / "ep.en.srt"
        srt.write_text("not a subtitle", encoding="utf-8")
        r = self.save({"srt_path": str(srt)}, CUES)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse((self.media / "ep.SYNC.en.srt.bak").exists())

    def test_a_foreign_sync_file_is_an_original(self):
        self.video.write_bytes(b"x")
        foreign = write_srt_file(self.media / "ep.en.sync.srt")
        self.assertEqual(self.begin({"srt_path": str(foreign)}).status_code, 200)
        self.assert_near(self.cues_of(self.media / "ep.SYNC.en.srt.bak"), CUES)


class Listing(SyncApp):
    def setUp(self):
        super().setUp()
        self.video.write_bytes(b"x")
        write_srt_file(self.media / "ep.SYNCED.en.srt")

    def test_synced_is_hashed_once_until_it_changes(self):
        real, calls = syncfiles.sha256_file, []
        with mock.patch.object(syncfiles, "sha256_file", lambda p: calls.append(p) or real(p)):
            for _ in range(3):
                self.client.get("/api/browse", params={"path": str(self.media)})
            self.assertEqual(len(calls), 1)
            write_srt_file(self.media / "ep.SYNCED.en.srt", moved(1))
            self.client.get("/api/browse", params={"path": str(self.media)})
        self.assertEqual(len(calls), 2)

    def test_a_folder_that_hangs_gives_503_and_is_read_only_once(self):
        stuck, calls = threading.Event(), []
        self.addCleanup(stuck.set)

        def hang(local):
            calls.append(local)
            stuck.wait(20)
            return []

        async def sessions(path, params=None):
            return [{"Id": "s", "NowPlayingItem": {"Id": "i", "Name": "ep", "Path": str(self.video)}}]

        with mock.patch.object(appmod, "jf_get", sessions), mock.patch.object(appmod, "_list_subs", hang), \
             mock.patch.object(appmod, "_LISTING_TIMEOUT_S", 0.3):
            # one event loop for the three requests, as in the service (app.py's start-up,
            # which starts the queue, is left out)
            async def three():
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=appmod.app),
                                             base_url="http://test") as client:
                    return [(await client.get("/api/session")).status_code for _ in range(3)]

            start = time.monotonic()
            try:
                codes = asyncio.run(three())
            finally:
                stuck.set()
        self.assertEqual((codes, len(calls)), ([503, 503, 503], 1))
        self.assertLess(time.monotonic() - start, 10)


if __name__ == "__main__":
    unittest.main()
