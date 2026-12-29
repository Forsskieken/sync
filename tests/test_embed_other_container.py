#!/usr/bin/env python3
"""Inbedden on a video that is no MKV: it becomes one, with SYNCED in it, and everything that is
known about the video goes along to the new name."""
import json
import subprocess
import time
import unittest
from unittest import mock

from sync_app import CUES, SyncApp, appmod, mkv, moved, pending, playing, subs, write_srt_file
import inuse  # noqa: E402
import player  # noqa: E402
import syncfiles  # noqa: E402

KEY = "eng|0|0"


class Convert(SyncApp):
    def setUp(self):
        super().setUp()
        self.video = self.media / "ep.mp4"
        self.mkv = self.media / "ep.mkv"
        self.synced = self.media / "ep.SYNCED.en.srt"
        mkv.set_in_use_check(inuse.playing)
        self.addCleanup(mkv.set_in_use_check, None)
        player._ids.clear()
        pending._auto_played.clear()
        self.configure()
        for target, name, value in ((pending, "_SETTLE_S", 0), (pending, "_HIDE_AFTER_S", 0)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def configure(self, **kw):
        pending.configure(self.d / "cache", [self.media], player.Jellyfin(self.jf.url, "test-key"), player.Config(
            **{"item_retry_s": 1, "item_timeout_s": 1, "rename_wait_s": 0, "rename_poll_s": 1, **kw}))

    def make_mp4(self, own=None):
        cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=12"]
        if own:
            cmd += ["-i", str(write_srt_file(self.d / "own.srt", own))]
        cmd += ["-c:a", "aac"] + (["-c:s", "mov_text", "-metadata:s:s:0", "language=eng"] if own else [])
        subprocess.run(cmd + [str(self.video)], check=True)

    def saved(self, name="ep.en.srt", ms=500):
        source = write_srt_file(self.media / name)
        r = self.save({"srt_path": str(source)}, moved(ms))
        self.assertEqual(r.status_code, 200, r.text)
        return {"srt_path": str(self.synced)}

    def item(self):
        return json.loads(self.queue_files()[0].read_text())

    def wait_for_mux(self):
        end = time.monotonic() + 60
        while mkv.get_job(self.item()["job"])["finished"] is None:
            self.assertLess(time.monotonic(), end, "the mux did not finish within 60 s")
            time.sleep(0.05)

    def finish(self):
        pending.step()
        self.assertEqual(self.item()["state"], "running", self.item())
        self.wait_for_mux()
        pending.step()

    def subtitle_names(self):
        return [t["name"] for t in mkv.identify(self.mkv)["tracks"] if t["type"] == "subtitles"]

    def listed(self):
        videos = self.client.get("/api/browse", params={"path": str(self.media)}).json()["videos"]
        self.assertEqual(len(videos), 1)
        return videos[0]["name"], {s["name"]: s for s in videos[0]["subtitles"]}

    def test_the_mp4_becomes_an_mkv_with_synced_in_it(self):
        self.make_mp4()
        source = self.saved()
        self.assertEqual(self.listed()[1][self.synced.name]["embed_status"], "not_mkv")
        self.jf.sessions = playing(self.video)
        r = self.embed(source)
        self.assertEqual((r.status_code, r.json()["stop"], r.json()["track_name"]), (200, "stopped", "Engels SYNCED"), r.text)
        self.assertEqual(self.listed()[1][self.synced.name]["embed_status"], "waiting")
        self.finish()
        self.assertEqual(self.item()["state"], "done", self.item())
        self.assertEqual((self.video.exists(), self.mkv.exists()), (False, True))
        self.assertEqual(self.subtitle_names(), ["Engels SYNCED"])
        out = self.d / "out.srt"
        track = next(t["id"] for t in mkv.identify(self.mkv)["tracks"] if t["type"] == "subtitles")
        mkv.extract(self.mkv, track, out)
        self.assert_near(self.cues_of(out), moved(500))
        self.assertTrue((self.media / "ep.en.srt").exists())
        # the page can follow, and knows that this SYNCED is in the video that is there now
        shown = self.client.get("/api/pending").json()["items"][0]
        self.assertEqual((shown["video"], shown["renamed_from"]), (str(self.mkv), str(self.video)))
        name, files = self.listed()
        self.assertEqual((name, files[self.synced.name]["embed_status"]), ("ep.mkv", "in_mkv"))

    def test_jellyfin_is_told_and_the_loose_files_are_hidden(self):
        self.make_mp4()
        source = self.saved()
        old = {"Id": "aaa", "Path": str(self.video), "ParentId": "5ea50", "Type": "Episode"}
        new = {**old, "Id": "bbb", "Path": str(self.mkv), "MediaSources": [{"Id": "src", "MediaStreams": [
            {"Type": "Subtitle", "Index": 1, "Language": "eng", "Codec": "subrip", "IsExternal": False}]}]}
        self.jf.items = [old]
        self.jf.on_update = lambda: self.jf.items.__setitem__(0, new)
        self.jf.subtitle_text = lambda: subs.render_srt(moved(500))
        self.configure(rename_wait_s=5)
        self.assertEqual(self.embed(source).status_code, 200)
        self.finish()
        self.assertEqual(self.jf.updates, [[{"Path": str(self.mkv), "UpdateType": "Created"},
                                            {"Path": str(self.video), "UpdateType": "Deleted"}]])
        self.assertIn("/Items/5ea50/Refresh", [p for m, p, _ in self.jf.requests if m == "POST"])
        self.assertTrue(self.item()["verified"])
        self.assertFalse(self.synced.exists())
        self.assertTrue((self.media / "ep.SYNCED.en.srt.bak").exists())

    def test_a_folder_that_holds_a_library_is_not_refreshed(self):
        self.make_mp4()
        source = self.saved()
        self.jf.items = [{"Id": "aaa", "Path": str(self.video), "ParentId": "f01de", "Type": "Movie"},
                         {"Id": "bbb", "Path": "/x", "IsFolder": True}]
        self.assertEqual(self.embed(source).status_code, 200)
        self.finish()
        self.assertEqual((self.item()["state"], self.item()["verified"], len(self.jf.updates)), ("done", False, 1))
        self.assertNotIn("/Items/f01de/Refresh", [p for m, p, _ in self.jf.requests if m == "POST"])

    def test_what_is_noted_about_auto_goes_along(self):
        self.make_mp4()
        auto = self.media / "ep.AUTO.en.srt"
        source = self.saved(auto.name)
        self.assertEqual(self.embed(source).status_code, 200)
        with mock.patch.object(pending, "_hide_autos", lambda: None):   # the conversion comes first
            self.finish()
        self.assertTrue(syncfiles.is_from_auto(self.mkv, self.synced.name))
        pending.step()
        self.assertFalse(auto.exists())
        self.assertTrue((self.media / "ep.AUTO.en.srt.bak").exists())

    def test_an_mkv_of_that_name_is_never_overwritten(self):
        self.make_mp4()
        source = self.saved()
        self.mkv.write_bytes(b"another film")
        r = self.embed(source)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("ep.mkv", r.json()["detail"])
        self.assertEqual((self.queue_files(), self.jf.stops), ([], []))
        # and when it appears later
        self.mkv.unlink()
        self.assertEqual(self.embed(source).status_code, 200)
        self.mkv.write_bytes(b"another film")
        self.finish()
        self.assertEqual(self.item()["state"], "failed")
        self.assertEqual(self.mkv.read_bytes(), b"another film")
        self.assertTrue(self.video.exists())

    def test_its_own_subtitle_stays_and_a_second_time_replaces_ours(self):
        self.make_mp4(own=CUES)
        source = self.saved()
        self.assertEqual(self.embed(source).status_code, 200)
        self.finish()
        self.assertEqual(self.item()["state"], "done", self.item())
        self.assertEqual(len(self.subtitle_names()), 2)
        self.video = self.mkv
        r = self.save(source, moved(900))
        self.assertEqual(r.status_code, 200, r.text)
        r = self.embed(source)
        self.assertEqual(r.status_code, 200, r.text)
        self.finish()
        self.assertEqual(self.item()["state"], "done", self.item())
        self.assertEqual((len(self.subtitle_names()), self.subtitle_names()[-1]), (2, "Engels SYNCED"))

    def test_watching_again_during_the_conversion_leaves_the_mp4(self):
        self.make_mp4()
        source = self.saved()
        before = self.video.read_bytes()
        self.assertEqual(self.embed(source).status_code, 200)
        answers = iter([{"state": "free", "device": None, "detail": "not playing"}])
        mkv.set_in_use_check(lambda v: next(answers, {"state": "playing", "device": "TV", "detail": "playing on TV"}))
        self.finish()
        self.assertEqual((self.item()["state"], self.item()["video"]), ("waiting", str(self.video)))
        self.assertEqual((self.video.read_bytes(), self.mkv.exists()), (before, False))

    def test_a_restart_right_after_the_conversion(self):
        self.make_mp4()
        source = self.saved()
        self.assertEqual(self.embed(source).status_code, 200)
        pending.step()
        self.wait_for_mux()
        self.assertFalse(self.video.exists())
        pending._started.clear()
        pending.recover()                                # what the service does at its start
        self.assertEqual((self.item()["state"], self.item()["video"]), ("waiting", str(self.video)))
        self.finish()
        self.assertEqual((self.item()["state"], self.item()["video"]), ("done", str(self.mkv)), self.item())
        self.assertEqual(self.subtitle_names(), ["Engels SYNCED"])

    def test_an_mp4_and_an_mkv_of_one_name_do_not_share_a_status(self):
        self.make_mp4()
        source = self.saved()
        self.assertEqual(self.embed(source).status_code, 200)
        self.mkv.write_bytes(b"x")
        self.assertIsNone(pending.status_for(self.mkv, KEY, None))
        self.assertEqual(pending.status_for(self.video, KEY, None)["status"], "waiting")


if __name__ == "__main__":
    unittest.main()
