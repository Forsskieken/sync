#!/usr/bin/env python3
"""/api/sync/save: only SYNCED is written; the MKV is left to the queue. Also the routes around it."""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sync_app import CUES, SyncApp, appmod, mkv, moved, pending, playing, write_srt_file


class Save(SyncApp):
    def playing(self):
        self.jf.sessions = playing(self.video)

    def test_embedded_track_while_playing(self):
        self.make_video(("eng", "English", CUES))
        self.extract(1)
        self.begin({"track_id": 1})
        sync = self.media / "ep.SYNC.en.srt"
        before_sync, before_mkv = sync.read_bytes(), self.video.read_bytes()
        self.playing()
        with self.assertLogs("sync", "INFO") as logs:
            r = self.save({"track_id": 1}, moved(1000))
        self.assertEqual(r.status_code, 200, r.text)
        synced = self.media / "ep.SYNCED.en.srt"
        d = r.json()
        self.assertEqual((d["saved"], d["role"], d["key"]), (str(synced), "synced", "eng|0|0"))
        self.assertEqual((d["embed"]["state"], d["embed"]["device"], d["embed"]["replaces"]), ("playing", "TV", 1))
        self.assertEqual(self.cues_of(synced), moved(1000))
        pending.step()                       # the worker's round: still playing, nothing happens
        self.assertEqual(self.video.read_bytes(), before_mkv)
        self.assertEqual(sync.read_bytes(), before_sync)
        self.assertEqual(len(self.queue_files()), 1)
        line = logs.output[-1]
        self.assertIn("save: ep.SYNCED.en.srt (opened: embedded track 1), 6 cues, net +1000 ms from cue 1", line)
        self.assertIn("playing on TV: embed queued", line)
        self.assertIn("replaces track 1", line)

    def test_a_loose_srt_stays_byte_identical_and_missing_sync_is_made_first(self):
        self.make_video(("dut", "Nederlands", CUES))
        loose = write_srt_file(self.media / "ep.en.srt", CUES, "cp1252")
        before = loose.read_bytes()
        r = self.save({"srt_path": str(loose)}, moved(500))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(loose.read_bytes(), before)
        self.assertFalse((self.media / "ep.en.srt.orig").exists())
        sync, synced = self.media / "ep.SYNC.en.srt", self.media / "ep.SYNCED.en.srt"
        self.assertEqual(self.cues_of(sync), CUES)
        self.assertEqual(self.cues_of(synced), moved(500))
        self.assertIsNone(r.json()["embed"]["replaces"])
        # a second session: SYNCED is overwritten, SYNC and the original stay
        kept = sync.read_bytes()
        r = self.save({"srt_path": str(synced)}, moved(900))
        self.assertEqual(self.cues_of(synced), moved(900))
        self.assertEqual((sync.read_bytes(), loose.read_bytes()), (kept, before))
        self.assertEqual(len(self.queue_files()), 1)

    def test_ass_needs_confirmation_before_anything_is_written(self):
        self.make_video(("eng", "English", CUES), codec="ass")
        self.extract(1)
        r = self.save({"track_id": 1}, moved(500))
        self.assertEqual((r.status_code, r.json()["detail"]), (409, {"code": "ass_confirm", "track": 1}))
        self.assertEqual(list(self.media.glob("*.srt")), [])
        r = self.save({"track_id": 1}, moved(500), confirm="yes")
        self.assertEqual(r.status_code, 409)
        r = self.save({"track_id": 1}, moved(500), confirm="ass_loss")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue((self.media / "ep.SYNCED.en.srt").is_file())
        self.assertIn('"ass_ok": true', self.queue_files()[0].read_text())

    def test_two_fitting_tracks_save_but_do_not_queue(self):
        self.make_video(("eng", "English", CUES), ("eng", "English Commentary", CUES))
        self.extract(1)
        r = self.save({"track_id": 1}, moved(500))
        self.assertEqual(r.json()["embed"], {"skipped": "two_tracks", "tracks": [1, 2]}, r.text)
        self.assertTrue((self.media / "ep.SYNCED.en.srt").is_file())
        self.assertEqual(self.queue_files(), [])

    def test_no_mkv_and_embedding_off(self):
        film = self.media / "film.mp4"
        film.write_bytes(b"x")
        loose = write_srt_file(self.media / "film.en.srt")
        r = self.save({"srt_path": str(loose)}, moved(500), video=film)
        self.assertEqual(r.json()["embed"], {"skipped": "not_mkv"}, r.text)
        self.make_video(("eng", "English", CUES))
        loose = write_srt_file(self.media / "ep.en.srt")
        r = self.save({"srt_path": str(loose)}, moved(500), embed=False)
        self.assertEqual(r.json()["embed"], {"skipped": "off"})
        self.assertEqual(self.queue_files(), [])

    def test_bad_cues_are_refused_and_nothing_is_written(self):
        self.video.write_bytes(b"x")
        loose = write_srt_file(self.media / "ep.en.srt")
        for bad in ([], [{"start": 0, "end": 7 * 3600 * 1000, "text": "x"}], [{"start": 0, "end": 5, "text": "x" * 4001}]):
            self.assertEqual(self.save({"srt_path": str(loose)}, bad).status_code, 400)
        self.assertEqual(sorted(p.name for p in self.media.iterdir()), ["ep.en.srt", "ep.mkv"])

    def test_a_symlinked_synced_is_not_written_through(self):
        self.video.write_bytes(b"x")
        loose = write_srt_file(self.media / "ep.en.srt")
        goal = write_srt_file(self.d / "goal.srt")
        (self.media / "ep.SYNCED.en.srt").symlink_to(goal)
        before = goal.read_bytes()
        self.assertEqual(self.save({"srt_path": str(loose)}, moved(500)).status_code, 400)
        self.assertEqual(goal.read_bytes(), before)

    def test_the_old_routes_are_gone(self):
        loose = write_srt_file(self.media / "ep.en.srt")
        before = loose.read_bytes()
        for route, body in (("/api/subtitle/save", {"path": str(loose), "cues": moved(1)}),
                            ("/api/mkv/save", {"path": str(self.video), "track_id": 1, "cues": moved(1)})):
            r = self.client.post(route, json=body)
            self.assertEqual(r.status_code, 410, route)
            self.assertIn("herlaad", r.json()["detail"])
        self.assertEqual(loose.read_bytes(), before)

    def test_pending_list_and_cancel(self):
        self.make_video(("eng", "English", CUES))
        self.extract(1)
        self.playing()
        iid = self.save({"track_id": 1}, moved(500)).json()["embed"]["pending"]
        items = self.client.get("/api/pending").json()["items"]
        self.assertEqual([(i["id"], i["state"], i["name"], i["percent"]) for i in items], [(iid, "waiting", "ep", None)])
        for bad in ("../x", "A" * 16, iid + "0"):
            self.assertEqual(self.client.post("/api/pending/cancel", json={"id": bad}).status_code, 400)
        self.assertEqual(self.client.post("/api/pending/cancel", json={"id": iid}).status_code, 200)
        self.assertEqual(self.client.post("/api/pending/cancel", json={"id": iid}).status_code, 409)

    def test_the_lists_carry_role_name_and_embedding_status(self):
        self.make_video(("eng", "English sync", CUES))
        write_srt_file(self.media / "ep.en.srt")
        self.playing()
        self.save({"srt_path": str(self.media / "ep.en.srt")}, moved(500))
        subs_ = self.client.get("/api/browse", params={"path": str(self.media)}).json()["videos"][0]["subtitles"]
        got = {s["name"]: (s["role"], s["key"], s.get("embed_status"), s["synced_name"]) for s in subs_}
        self.assertEqual(got, {
            "ep.SYNC.en.srt": ("sync", "eng|0|0", None, "ep.SYNCED.en.srt"),
            "ep.SYNCED.en.srt": ("synced", "eng|0|0", "waiting", "ep.SYNCED.en.srt"),
            "ep.en.srt": ("original", "eng|0|0", None, "ep.SYNCED.en.srt")})
        session = self.client.get("/api/session").json()
        self.assertEqual({s["name"]: s.get("embed_status") for s in session["subtitles"]}["ep.SYNCED.en.srt"], "waiting")
        track = self.client.get("/api/mkv/tracks", params={"path": str(self.video)}).json()["tracks"][1]
        self.assertEqual((track["own"], track["key"], track["ass"], track["synced_name"]),
                         (True, "eng|0|0", False, "ep.SYNCED.en.srt"))
        # embedded once nothing plays
        self.jf.sessions = []
        import mkv as m
        m.set_in_use_check(appmod.inuse.playing)
        self.addCleanup(m.set_in_use_check, None)
        with mock.patch.dict("os.environ", {"PENDING_GRACE_S": "0"}):
            pending.step()
            job = pending.list_items()[0]["job"]
            import time
            end = time.monotonic() + 60
            while mkv.get_job(job)["finished"] is None:
                if time.monotonic() > end:
                    self.fail("the mux did not finish within 60 s")
                time.sleep(0.05)
            pending.step()
        subs_ = self.client.get("/api/browse", params={"path": str(self.media)}).json()["videos"][0]["subtitles"]
        self.assertEqual({s["name"]: s.get("embed_status") for s in subs_}["ep.SYNCED.en.srt"], "in_mkv")

    def test_not_an_mkv_in_the_list(self):
        film = self.media / "film.mp4"
        film.write_bytes(b"x")
        write_srt_file(self.media / "film.SYNCED.en.srt")
        subs_ = self.client.get("/api/browse", params={"path": str(self.media)}).json()["videos"][0]["subtitles"]
        self.assertEqual(subs_[0]["embed_status"], "not_mkv")

    def test_the_convert_button_refuses_a_playing_video(self):
        self.make_video(("dut", "Nederlands", CUES))
        loose = write_srt_file(self.media / "ep.en.srt")
        before = self.video.read_bytes()
        self.playing()
        r = self.client.post("/api/mkv/ingest", json={"video_path": str(self.video), "srt_path": str(loose)})
        self.assertEqual((r.status_code, r.json()["detail"]), (409, "speelt nu op TV; probeer het na het kijken"))
        self.assertEqual(self.video.read_bytes(), before)

    def test_a_second_reload_of_the_same_session_is_refused(self):
        loose = write_srt_file(self.media / "ep.en.srt")
        body = appmod.RefreshBody(session_id="abc", item_id="def", saved_path=str(loose), kind="srt")
        codes = []

        async def slow(*a, **k):
            await asyncio.sleep(0.05)
            return {"ok": True}

        async def twice():
            results = await asyncio.gather(appmod.player_refresh(body), appmod.player_refresh(body),
                                           return_exceptions=True)
            codes.extend(getattr(r, "status_code", 200) for r in results)
            await appmod.player_refresh(body)                      # free again afterwards
        with mock.patch.object(appmod.player, "refresh", slow):
            asyncio.run(twice())
        self.assertEqual(sorted(codes), [200, 409])


class AlignSource(SyncApp):
    def source_of(self, srt):
        return appmod._align_source(self.video, str(srt), None)

    def test_a_work_file_aligns_from_the_original(self):
        self.video.write_bytes(b"x")
        loose = write_srt_file(self.media / "ep.en.srt", CUES)
        synced = write_srt_file(self.media / "ep.SYNCED.en.srt", moved(3000))
        self.assertEqual(self.source_of(synced)[:3], (loose, "srt", CUES))
        write_srt_file(self.media / "ep.en.srt.orig", moved(10))
        self.assertEqual(self.source_of(synced)[1:3], ("orig", moved(10)))

    def test_the_original_in_the_video(self):
        self.make_video(("eng", "English", CUES))
        synced = write_srt_file(self.media / "ep.SYNCED.en.srt", moved(3000))
        self.assertEqual(self.source_of(synced), (self.video, "mkv", None, 1))
        # a track that is not ours is the original itself, whatever an older .orig says
        kept = write_srt_file(self.media / "ep.eng.mkvtrack.orig", moved(9000))
        self.assertEqual(self.source_of(synced), (self.video, "mkv", None, 1))
        self.make_video(("eng", "English SYNCED", moved(3000)))
        self.assertEqual(self.source_of(synced)[:3], (kept, "orig", moved(9000)))

    def test_without_a_single_original_sync_and_else_the_file_itself(self):
        self.video.write_bytes(b"x")
        write_srt_file(self.media / "ep.en.srt")
        write_srt_file(self.media / "ep.English.srt")
        synced = write_srt_file(self.media / "ep.SYNCED.en.srt", moved(3000))
        with self.assertLogs("sync", "WARNING"):
            self.assertEqual(self.source_of(synced)[:2], (synced, "srt"))
        sync = write_srt_file(self.media / "ep.SYNC.en.srt", moved(20))
        with self.assertLogs("sync", "WARNING"):
            self.assertEqual(self.source_of(synced)[:3], (sync, "sync", moved(20)))


if __name__ == "__main__":
    unittest.main()
