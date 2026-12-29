#!/usr/bin/env python3
"""/api/sync/save writes SYNCED and stops the players of that file; /api/embed/now stops them too
and queues the embedding. Also the routes around them."""
import asyncio
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sync_app import CUES, SyncApp, appmod, mkv, moved, pending, playing, write_srt_file

import inuse  # noqa: E402
import player  # noqa: E402


_Config = player.Config


def quick_config(**kw):
    return _Config(embed_stop_wait_s=2, **kw)


class Save(SyncApp):
    def playing(self):
        self.jf.sessions = playing(self.video)

    def setUp(self):
        super().setUp()
        p = mock.patch.object(appmod.player, "Config", quick_config)
        p.start()
        self.addCleanup(p.stop)

    def test_saving_while_playing_writes_synced_and_stops_the_player(self):
        self.make_video(("eng", "English", CUES))
        self.extract(1)
        self.begin({"track_id": 1})
        sync = self.media / "ep.SYNC.en.srt.bak"
        before_sync, before_mkv = sync.read_bytes(), self.video.read_bytes()
        self.playing()
        with self.assertLogs("sync", "INFO") as logs:
            r = self.save({"track_id": 1}, moved(1000))
        self.assertEqual(r.status_code, 200, r.text)
        synced = self.media / "ep.SYNCED.en.srt"
        d = r.json()
        self.assertEqual((d["saved"], d["role"], d["key"]), (str(synced), "synced", "eng|0|0"))
        self.assertEqual((d["stop"], d["device"], d["embed"]), ("stopped", "TV", {"skipped": "off"}))
        self.assertEqual(len(self.jf.stops), 1)
        self.assertEqual([b["Text"] for _, b in self.jf.messages], [appmod.TV_SAVED])
        self.assertEqual(self.cues_of(synced), moved(1000))
        pending.step()
        self.assertEqual(self.video.read_bytes(), before_mkv)
        self.assertEqual(sync.read_bytes(), before_sync)
        self.assertEqual(self.queue_files(), [])
        self.assertIn("save: ep.SYNCED.en.srt (opened: embedded track 1), 6 cues, net +1000 ms from cue 1",
                      "\n".join(logs.output))

    def test_a_stop_that_went_to_another_tab_is_repeated(self):
        self.make_video(("eng", "English", CUES))
        self.extract(1)
        self.jf.sessions = playing(self.video) + playing(self.media / "other.mkv", sid="s2")
        self.jf.deaf_stops = 1
        with mock.patch.object(appmod.player, "Config", lambda **kw: _Config(embed_stop_wait_s=6, **kw)):
            r = self.save({"track_id": 1}, moved(1000))
        self.assertEqual(r.json()["stop"], "stopped", r.text)
        self.assertEqual(self.jf.stops, [self.jf.sessions[0]["Id"]] * 2)      # and never the other one

    def test_saving_stops_only_who_plays_this_file(self):
        self.make_video(("eng", "English", CUES))
        self.extract(1)
        self.jf.sessions = playing(self.media / "other.mkv")
        r = self.save({"track_id": 1}, moved(1000))
        self.assertEqual((r.json()["stop"], self.jf.stops, self.jf.messages), ("none", [], []))

    def test_a_refused_save_stops_nobody(self):
        self.make_video(("eng", "English", CUES))
        self.extract(1)
        self.playing()
        self.assertEqual(self.save({"track_id": 1}, []).status_code, 400)
        self.assertEqual(self.jf.stops, [])

    def test_a_player_that_does_not_stop_does_not_make_the_save_fail(self):
        self.make_video(("eng", "English", CUES))
        self.extract(1)
        self.playing()
        self.jf.obeys_stop = False
        r = self.save({"track_id": 1}, moved(1000))
        self.assertEqual((r.status_code, r.json()["stop"]), (200, "failed"), r.text)
        with mock.patch.object(appmod.player, "stop_players", side_effect=RuntimeError("x")):
            r = self.save({"track_id": 1}, moved(1500))
        self.assertEqual((r.status_code, r.json()["stop"]), (200, "failed"), r.text)
        with mock.patch.dict("os.environ", {"JELLYFIN_URL": "http://127.0.0.1:1"}):
            r = self.save({"track_id": 1}, moved(2000))
        self.assertEqual((r.status_code, r.json()["stop"]), (200, "unknown"), r.text)
        self.assertEqual(self.cues_of(self.media / "ep.SYNCED.en.srt"), moved(2000))

    def test_an_old_page_that_asks_to_embed_is_saved_but_not_embedded(self):
        self.make_video(("eng", "English", CUES))
        self.extract(1)
        self.playing()
        with self.assertLogs("sync", "WARNING") as logs:
            r = self.save({"track_id": 1}, moved(1000), embed=True, confirm="ass_loss")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("old page asked to embed", logs.output[0])
        self.assertEqual(self.queue_files(), [])

    def test_ass_styling_is_no_question_for_saving(self):
        self.make_video(("eng", "English", CUES), codec="ass")
        self.extract(1)
        self.assertEqual(self.save({"track_id": 1}, moved(500)).status_code, 200)

    def test_an_old_page_cannot_reload_the_player_by_itself(self):
        loose = write_srt_file(self.media / "ep.en.srt")
        with self.assertLogs("sync", "WARNING"):
            r = self.client.post("/api/player/refresh", json={"session_id": "abc", "item_id": "def",
                                                              "saved_path": str(loose), "kind": "srt"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.jf.requests, [])

    def test_a_loose_srt_stays_byte_identical_and_missing_sync_is_made_first(self):
        self.make_video(("dut", "Nederlands", CUES))
        loose = write_srt_file(self.media / "ep.en.srt", CUES, "cp1252")
        before = loose.read_bytes()
        r = self.save({"srt_path": str(loose)}, moved(500))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(loose.read_bytes(), before)
        self.assertFalse((self.media / "ep.en.srt.orig").exists())
        sync, synced = self.media / "ep.SYNC.en.srt.bak", self.media / "ep.SYNCED.en.srt"
        self.assertEqual(self.cues_of(sync), CUES)
        self.assertEqual(self.cues_of(synced), moved(500))
        # a second session: SYNCED is overwritten, SYNC and the original stay
        kept = sync.read_bytes()
        r = self.save({"srt_path": str(synced)}, moved(900))
        self.assertEqual(self.cues_of(synced), moved(900))
        self.assertEqual((sync.read_bytes(), loose.read_bytes()), (kept, before))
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
        self.save({"track_id": 1}, moved(500))
        iid = self.embed({"track_id": 1}).json()["pending"]
        items = self.client.get("/api/pending").json()["items"]
        self.assertEqual([(i["id"], i["state"], i["name"], i["percent"]) for i in items], [(iid, "waiting", "ep", None)])
        for bad in ("../x", "A" * 16, iid + "0"):
            self.assertEqual(self.client.post("/api/pending/cancel", json={"id": bad}).status_code, 400)
        self.assertEqual(self.client.post("/api/pending/cancel", json={"id": iid}).status_code, 200)
        self.assertEqual(self.client.post("/api/pending/cancel", json={"id": iid}).status_code, 409)

    def test_the_lists_carry_role_name_and_embedding_status(self):
        self.make_video(("eng", "English sync", CUES))
        write_srt_file(self.media / "ep.en.srt")
        source = {"srt_path": str(self.media / "ep.en.srt")}
        self.save(source, moved(500))
        self.jf.obeys_stop = False
        self.playing()
        with mock.patch.object(appmod.player, "Config", quick_config):
            self.assertEqual(self.embed(source).json()["stop"], "failed")
        subs_ = self.client.get("/api/browse", params={"path": str(self.media)}).json()["videos"][0]["subtitles"]
        got = {s["name"]: (s["role"], s["key"], s.get("embed_status"), s["synced_name"]) for s in subs_}
        self.assertEqual(got, {
            "ep.SYNC.en.srt.bak": ("sync", "eng|0|0", None, "ep.SYNCED.en.srt"),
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
        with mock.patch.object(pending, "_SETTLE_S", 0):
            pending.step()
            job = pending.list_items()[0]["job"]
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
        body = appmod.RefreshBody(session_id="abc", item_id="def", saved_path=str(loose), kind="srt", manual=True)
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


class EmbedNow(SyncApp):
    def setUp(self):
        super().setUp()
        mkv.set_in_use_check(inuse.playing)
        self.addCleanup(mkv.set_in_use_check, None)
        pending.configure(self.d / "cache", [self.media], player.Jellyfin(self.jf.url, "test-key"),
                          player.Config(item_retry_s=1, item_timeout_s=1))
        for target, name, value in ((pending, "_SETTLE_S", 0), (appmod.player, "Config", quick_config)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def saved(self, *tracks, codec="srt"):
        self.make_video(*(tracks or [("eng", "English", CUES)]), codec=codec)
        self.extract(1)
        self.assertEqual(self.save({"track_id": 1}, moved(1000)).status_code, 200)
        return {"srt_path": str(self.media / "ep.SYNCED.en.srt")}

    def item(self):
        return json.loads(self.queue_files()[0].read_text())

    def finish(self):
        pending.step()
        self.assertEqual(self.item()["state"], "running", self.item())
        end = time.monotonic() + 60
        while mkv.get_job(self.item()["job"])["finished"] is None:
            self.assertLess(time.monotonic(), end, "the mux did not finish within 60 s")
            time.sleep(0.05)
        pending.step()

    def texts(self):
        return [(sid, body["Text"]) for sid, body in self.jf.messages]

    def test_only_the_sessions_that_play_this_file_are_stopped(self):
        source = self.saved()
        other = self.media / "other.mkv"
        other.write_bytes(b"x")
        self.jf.sessions = (playing(self.video, sid="s1") + playing(other, sid="s2")
                            + playing(self.video, sid="s3", messages=False) + [{"Id": "abcd"}])
        ids = [s["Id"] for s in self.jf.sessions]
        r = self.embed(source)
        self.assertEqual((r.status_code, r.json()["stop"], r.json()["track_name"]), (200, "stopped", "English SYNCED"), r.text)
        self.assertEqual(sorted(self.jf.stops), sorted([ids[0], ids[2]]))
        self.assertIn("NowPlayingItem", self.jf.sessions[1])
        # only the one that can show a message gets one, with a time limit
        self.assertEqual(self.texts(), [(ids[0], "De ondertitel wordt in de aflevering geplaatst. "
                                                 "Kies straks de versie 'English SYNCED'.")])
        self.assertEqual(self.jf.messages[0][1]["TimeoutMs"], 12000)
        self.assertEqual((self.item()["now"], self.item()["tv"]), (True, [ids[0]]))
        self.finish()
        self.assertEqual(self.item()["state"], "done")
        self.assertEqual([t["name"] for t in mkv.identify(self.video)["tracks"] if t["type"] == "subtitles"],
                         ["English SYNCED"])
        # the stand-in Jellyfin does not know the file, so no promise that it can be chosen already
        self.assertEqual(self.texts()[1:], [(ids[0], "Klaar. Jellyfin toont 'English SYNCED' mogelijk pas na een "
                                                     "scan van de bibliotheek.")])
        self.assertEqual(len(self.jf.stops), 2)          # the queue itself stops nothing

    def test_verified_gives_the_plain_ready_message(self):
        source = self.saved()
        self.jf.sessions = playing(self.video)
        self.assertEqual(self.embed(source).status_code, 200)
        with mock.patch.object(pending, "_refresh_jellyfin", lambda *a: True):
            self.finish()
        self.assertEqual(self.texts()[-1][1], "Klaar. Start de aflevering opnieuw en kies 'English SYNCED'.")

    def test_nothing_playing_stops_nothing(self):
        source = self.saved()
        r = self.embed(source)
        self.assertEqual(r.json()["stop"], "none", r.text)
        self.finish()
        self.assertEqual((self.item()["state"], self.jf.stops, self.jf.messages), ("done", [], []))

    def test_a_player_that_does_not_stop_gets_nothing_muxed_until_it_stops_by_itself(self):
        source = self.saved()
        before = self.video.read_bytes()
        self.jf.obeys_stop = False
        self.jf.sessions = playing(self.video)
        r = self.embed(source)
        self.assertEqual(r.json()["stop"], "failed", r.text)
        pending.step()
        self.assertEqual((self.item()["state"], self.item()["stop_failed"]), ("waiting", True))
        self.assertEqual(self.video.read_bytes(), before)
        self.assertEqual(self.jf.messages, [])
        listed = self.client.get("/api/pending").json()["items"][0]
        self.assertEqual((listed["now"], listed["stop_failed"], listed["waiting_reason"]), (True, True, "playing"))
        asked = len(self.jf.stops)
        self.jf.sessions = []                            # the user stops it: no two minutes of grace
        self.finish()
        self.assertEqual(self.item()["state"], "done")
        self.assertEqual(len(self.jf.stops), asked)

    def test_jellyfin_away_muxes_nothing(self):
        source = self.saved()
        before = self.video.read_bytes()
        with mock.patch.dict("os.environ", {"JELLYFIN_URL": "http://127.0.0.1:1"}):
            r = self.embed(source)
            self.assertEqual(r.json()["stop"], "unknown", r.text)
            pending.step()
        self.assertEqual((self.item()["state"], self.item()["waiting_reason"], self.item()["stop_failed"]),
                         ("waiting", "unknown", True))
        self.assertEqual(self.video.read_bytes(), before)

    def test_watching_again_during_the_mux_leaves_that_playback_alone(self):
        source = self.saved()
        before = self.video.read_bytes()
        self.assertEqual(self.embed(source).status_code, 200)
        answers = iter([{"state": "free", "device": None, "detail": "not playing"}])
        on_tv = {"state": "playing", "device": "TV", "detail": "playing on TV"}
        mkv.set_in_use_check(lambda v: next(answers, on_tv))
        self.finish()
        item = self.item()
        self.assertEqual((item["state"], item["now"], item["seen_playing"]), ("waiting", False, True))
        self.assertEqual((self.video.read_bytes(), self.jf.stops), (before, []))

    def test_a_restart_halfway_still_embeds_and_still_tells_the_tv(self):
        source = self.saved()
        self.jf.sessions = playing(self.video)
        self.assertEqual(self.embed(source).status_code, 200)
        pending.step()                                   # starts the mux ...
        end = time.monotonic() + 60
        while mkv.get_job(self.item()["job"])["finished"] is None:
            self.assertLess(time.monotonic(), end)
            time.sleep(0.05)
        pending.recover()                                # ... and the service stops before it noted that
        self.assertEqual((self.item()["state"], self.item()["now"]), ("waiting", True))
        self.finish()
        self.assertEqual(self.item()["state"], "done")
        self.assertEqual(len(self.jf.messages), 2)
        self.assertEqual(len(self.jf.stops), 1)          # no second Stop after the restart

    def test_a_restart_before_the_stop_keeps_the_request(self):
        source = self.saved()
        self.jf.sessions = playing(self.video)
        with mock.patch.object(appmod.player, "stop_players", side_effect=RuntimeError("killed")):
            with self.assertRaises(RuntimeError):
                self.embed(source)
        pending.recover()
        pending.step()
        self.assertEqual((self.item()["state"], self.jf.stops), ("waiting", []))
        self.assertTrue(self.item()["stop_failed"])      # so the page says to stop it by hand
        self.jf.sessions = []
        self.finish()
        self.assertEqual(self.item()["state"], "done")

    def test_a_failure_says_that_the_episode_is_unchanged(self):
        source = self.saved()
        self.jf.sessions = playing(self.video)
        self.assertEqual(self.embed(source).status_code, 200)
        (self.media / "ep.SYNCED.en.srt").write_text("broken", encoding="utf-8")
        with self.assertLogs("pending", "ERROR"):
            pending.step()
        self.assertEqual(self.item()["state"], "failed")
        self.assertEqual(self.texts()[-1][1],
                         "De ondertitel kon niet geplaatst worden; de aflevering is ongewijzigd.")
        # a later save is not marked with that old failure
        self.assertEqual(self.save(source, moved(2000)).status_code, 200)
        subs_ = self.client.get("/api/browse", params={"path": str(self.media)}).json()["videos"][0]["subtitles"]
        self.assertIsNone({s["name"]: s.get("embed_status") for s in subs_}["ep.SYNCED.en.srt"])

    def test_an_item_from_before_the_button_still_waits_the_grace_time(self):
        self.saved()
        synced = self.media / "ep.SYNCED.en.srt"
        old = pending.enqueue(self.video, "eng|0|0", synced, appmod.syncfiles.sha256_file(synced))
        path = self.queue_files()[0]
        stored = json.loads(path.read_text())
        for field in ("now", "stop_failed", "tv"):
            del stored[field]                            # as the previous version wrote it
        stored["seen_playing"] = True
        path.write_text(json.dumps(stored))
        pending.step()
        self.assertEqual((self.item()["state"], old["id"]), ("waiting", self.item()["id"]))
        self.assertEqual(pending.list_items()[0]["now"], False)
        self.assertGreater(pending.list_items()[0]["eta_s"], 100)

    def test_refusals_stop_nothing(self):
        self.make_video(("eng", "English", CUES), codec="ass")
        self.extract(1)
        self.jf.sessions = playing(self.video)
        r = self.embed({"track_id": 1})
        self.assertEqual(r.status_code, 409)             # nothing saved yet
        self.assertIn("eerst opslaan", r.json()["detail"])
        self.save({"track_id": 1}, moved(1000))
        self.jf.stops.clear()                            # saving did stop it; watching goes on
        self.jf.sessions = playing(self.video)
        r = self.embed({"track_id": 1})
        self.assertEqual((r.status_code, r.json()["detail"]), (409, {"code": "ass_confirm", "track": 1}))
        self.assertEqual(self.embed({"track_id": 1}, confirm="yes").status_code, 409)
        with mock.patch.object(appmod.syncfiles, "release_state", lambda *a: "stale"):
            r = self.embed({"track_id": 1}, confirm="ass_loss")
        self.assertIn("vorige versie", r.json()["detail"])
        self.assertEqual(self.embed({"track_id": 1}, confirm="ass_loss", video_path="/etc/passwd").status_code, 403)
        self.assertEqual((self.jf.stops, self.queue_files()), ([], []))
        self.assertEqual(self.embed({"track_id": 1}, confirm="ass_loss").status_code, 200)
        self.assertTrue(self.item()["ass_ok"])

    def test_two_fitting_tracks_and_already_embedded_are_refused(self):
        source = self.saved(("eng", "English", CUES), ("eng", "English Commentary", CUES))
        r = self.embed(source)
        self.assertEqual(r.status_code, 409)
        self.assertIn("twee sporen", r.json()["detail"])
        self.saved()                                     # one English track, saved for this video
        self.assertEqual(self.embed(source).status_code, 200)
        self.finish()
        self.jf.sessions = playing(self.video)
        r = self.embed(source)
        self.assertEqual((r.status_code, r.json()["detail"]), (409, "zit al in de aflevering"))
        self.assertEqual(self.jf.stops, [])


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
