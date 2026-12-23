#!/usr/bin/env python3
"""SYNC and SYNCED under a name Jellyfin does not list (".bak" behind it): SYNC from the start,
SYNCED once its cues are in the video and that was checked. It stays the same file to the tool."""
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sync_app import CUES, SyncApp, appmod, mkv, moved, pending, playing, subs, write_srt_file

import notify  # noqa: E402
import player  # noqa: E402
import syncfiles  # noqa: E402

KEY = "eng|0|0"


class Hidden(SyncApp):
    def setUp(self):
        super().setUp()
        player._ids.clear()
        self.jellyfin_shows(moved(500))
        self.configure()
        for target, name, value in ((pending, "_SETTLE_S", 0), (notify, "_reported_in_memory", set())):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.sync = self.media / "ep.SYNC.en.srt"
        self.synced = self.media / "ep.SYNCED.en.srt"
        self.sync_bak = self.media / "ep.SYNC.en.srt.bak"
        self.synced_bak = self.media / "ep.SYNCED.en.srt.bak"

    def configure(self):
        pending.configure(self.d / "cache", [self.media], player.Jellyfin(self.jf.url, "test-key"),
                          player.Config(item_retry_s=1, item_timeout_s=1))

    def jellyfin_shows(self, cues):
        """what Jellyfin serves for the embedded track: the check after the mux compares with it"""
        self.jf.items = [{"Id": "abc", "Path": str(self.video), "MediaSources": [{"Id": "src", "MediaStreams": [
            {"Type": "Subtitle", "Index": 1, "Language": "eng", "Codec": "subrip", "IsExternal": False}]}]}]
        self.jf.subtitle_text = lambda: subs.render_srt(cues)

    def saved(self, ms=500):
        """a video with a track, saved once; returns the source the page had open"""
        self.make_video(("eng", "English", CUES))
        self.extract(1)
        r = self.save({"track_id": 1}, moved(ms))
        self.assertEqual(r.status_code, 200, r.text)
        return {"srt_path": str(self.synced)}

    def item(self):
        return pending._load(pending.item_id(self.video, KEY))

    def wait_for_mux(self):
        job = self.item()["job"]
        end = time.monotonic() + 60
        while mkv.get_job(job)["finished"] is None:
            if time.monotonic() > end:
                self.fail("the mux did not finish within 60 s")
            time.sleep(0.05)

    def finish(self):
        pending.step()
        self.assertEqual(self.item()["state"], "running", self.item())
        self.wait_for_mux()
        pending.step()

    def embed_and_finish(self, source):
        r = self.embed(source)
        self.assertEqual(r.status_code, 200, r.text)
        self.finish()
        self.assertEqual(self.item()["state"], "done", self.item())

    def listed(self):
        d = self.client.get("/api/browse", params={"path": str(self.media)}).json()
        return {s["name"]: s for s in d["videos"][0]["subtitles"]}

    def track_starts(self):
        track = next(t for t in mkv.identify(self.video)["tracks"] if t["type"] == "subtitles")
        out = self.d / "out.srt"
        mkv.extract(self.video, track["id"], out)
        return [c["start"] for c in self.cues_of(out)]

    def refreshes(self):
        return [p for m, p, _ in self.jf.requests if m == "POST" and p.endswith("/Refresh")]

    # ---- the names

    def test_a_new_sync_is_hidden_and_a_new_synced_is_not(self):
        self.saved()
        self.assertEqual(sorted(p.name for p in self.media.iterdir()),
                         ["ep.SYNC.en.srt.bak", "ep.SYNCED.en.srt", "ep.mkv"])
        self.assertEqual(sorted(self.listed()), ["ep.SYNC.en.srt.bak", "ep.SYNCED.en.srt"])
        self.assertEqual(self.listed()["ep.SYNC.en.srt.bak"]["role"], "sync")

    def test_a_visible_sync_from_before_stays_the_sync_until_it_is_embedded(self):
        self.make_video(("eng", "English", CUES))
        write_srt_file(self.sync, moved(7))
        before = self.sync.read_bytes()
        self.extract(1)
        r = self.begin({"track_id": 1})
        self.assertEqual((r.json()["sync"], r.json()["created"]), (str(self.sync), False), r.text)
        self.save({"track_id": 1}, moved(500))
        self.assertFalse(self.sync_bak.exists())
        self.assertEqual(self.sync.read_bytes(), before)
        self.embed_and_finish({"srt_path": str(self.synced)})
        self.assertFalse(self.sync.exists())
        self.assertEqual(self.sync_bak.read_bytes(), before)

    def test_after_a_checked_embedding_both_are_hidden_and_jellyfin_is_told(self):
        source = self.saved()
        content = self.synced.read_bytes()
        self.embed_and_finish(source)
        self.assertTrue(self.item()["verified"])
        self.assertFalse(self.synced.exists())
        self.assertEqual(self.synced_bak.read_bytes(), content)
        self.assertEqual(self.synced_bak.stat().st_mode & 0o777, 0o664)
        # one refresh to check the track, one more after the loose files are gone
        self.assertEqual(self.refreshes(), ["/Items/abc/Refresh"] * 2)
        got = self.listed()
        self.assertEqual(sorted(got), ["ep.SYNC.en.srt.bak", "ep.SYNCED.en.srt.bak"])
        entry = got["ep.SYNCED.en.srt.bak"]
        self.assertEqual((entry["role"], entry["key"], entry["embed_status"], entry["stale"], entry["synced_name"]),
                         ("synced", KEY, "in_mkv", False, "ep.SYNCED.en.srt"))

    def test_an_embedding_that_is_not_verified_leaves_synced_visible(self):
        source = self.saved()
        self.jellyfin_shows(CUES)                       # Jellyfin still serves other times
        with self.assertLogs("pending", "WARNING"):
            self.embed_and_finish(source)
        self.assertFalse(self.item()["verified"])
        self.assertTrue(self.synced.is_file())
        self.assertFalse(self.synced_bak.exists())

    def test_a_failed_or_cancelled_embedding_hides_nothing(self):
        source = self.saved()
        write_srt_file(self.sync, CUES)
        self.sync_bak.unlink()
        self.assertEqual(self.embed(source).status_code, 200)
        with mock.patch.object(mkv, "embed_plan", side_effect=mkv.MkvError("no room")):
            with self.assertLogs("pending", "ERROR"):
                pending.step()
        self.assertEqual(self.item()["state"], "failed")
        self.assertEqual(self.embed(source).status_code, 200)
        self.assertTrue(pending.cancel(self.item()["id"]))
        pending.step()
        self.assertTrue(self.synced.is_file() and self.sync.is_file())
        self.assertFalse(self.synced_bak.exists() or self.sync_bak.exists())

    def test_a_save_during_the_mux_is_never_hidden(self):
        source = self.saved()
        self.embed(source)
        pending.step()
        self.save(source, moved(900))
        self.wait_for_mux()
        pending.step()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.cues_of(self.synced), moved(900))
        self.assertFalse(self.synced_bak.exists())
        self.jellyfin_shows(moved(900))
        self.finish()
        self.assertFalse(self.synced.exists())
        self.assertEqual(self.cues_of(self.synced_bak), moved(900))

    def test_a_save_between_the_last_look_and_the_rename_stays_visible(self):
        source = self.saved()
        real = syncfiles.hide

        def save_first(video, path, **kw):
            if path == self.synced:
                self.save(source, moved(900))
            return real(video, path, **kw)

        with mock.patch.object(syncfiles, "hide", save_first):
            self.embed_and_finish(source)
        self.assertEqual(self.cues_of(self.synced), moved(900))
        self.assertFalse(self.synced_bak.exists())

    def test_hiding_waits_for_the_lock_that_saving_takes(self):
        self.saved()
        sha = syncfiles.sha256_file(self.synced)
        import threading
        t = threading.Thread(target=syncfiles.hide, args=(self.video, self.synced),
                             kwargs={"sha256": sha, "roots": [self.media]})
        with syncfiles._lock_for(self.synced):
            t.start()
            t.join(0.3)
            self.assertTrue(t.is_alive() and self.synced.is_file())
        t.join(5)
        self.assertTrue(self.synced_bak.is_file())

    def test_a_rename_that_fails_leaves_the_embedding_done(self):
        source = self.saved()
        real = syncfiles.os.replace

        def refuse(a, b):
            if str(b).endswith(".bak"):
                raise PermissionError(13, "Permission denied")
            return real(a, b)

        with mock.patch.object(syncfiles.os, "replace", refuse), mock.patch.object(notify, "notify_once") as told:
            with self.assertLogs("pending", "WARNING") as logs:
                self.embed_and_finish(source)
        self.assertIn("ep.mkv could not be hidden", "\n".join(logs.output))
        self.assertEqual((self.item()["error"], told.call_count), (None, 0))
        self.assertTrue(self.synced.is_file())

    def test_a_hidden_sync_with_other_text_is_not_overwritten(self):
        source = self.saved()
        write_srt_file(self.sync, moved(11))
        hidden = self.sync_bak.read_bytes()
        with self.assertLogs("pending", "WARNING"):
            self.embed_and_finish(source)
        self.assertEqual(self.sync_bak.read_bytes(), hidden)
        self.assertTrue(self.sync.is_file())

    def test_a_symlink_under_the_hidden_name_is_not_replaced(self):
        source = self.saved()
        goal = write_srt_file(self.d / "goal.srt")
        self.synced_bak.symlink_to(goal)
        before = goal.read_bytes()
        with self.assertLogs("pending", "WARNING"):
            self.embed_and_finish(source)
        self.assertEqual(goal.read_bytes(), before)
        self.assertTrue(self.synced_bak.is_symlink() and self.synced.is_file())

    # ---- after hiding

    def test_open_save_and_embed_again(self):
        self.embed_and_finish(self.saved())
        hidden = {"srt_path": str(self.synced_bak)}
        r = self.embed(hidden)
        self.assertEqual((r.status_code, r.json()["detail"]), (409, "zit al in de aflevering"))
        # by the name the page had before it was hidden, and by the new one
        for path in (self.synced, self.synced_bak):
            got = self.client.get("/api/subtitle", params={"path": str(path)}).json()
            self.assertEqual((got["name"], got["cues"]), ("ep.SYNCED.en.srt.bak", moved(500)))
        for n, source in enumerate((hidden, {"srt_path": str(self.synced)})):
            r = self.save(source, moved(900 + n))
            self.assertEqual((r.status_code, r.json()["saved"]), (200, str(self.synced)), r.text)
        self.assertEqual(self.cues_of(self.synced), moved(901))
        self.assertEqual(self.cues_of(self.synced_bak), moved(500))
        # both there: the visible one counts
        self.assertEqual(sorted(self.listed()), ["ep.SYNC.en.srt.bak", "ep.SYNCED.en.srt"])
        self.assertIsNone(self.listed()["ep.SYNCED.en.srt"]["embed_status"])
        self.assertEqual(self.client.get("/api/subtitle", params={"path": str(self.synced_bak)}).json()["cues"],
                         moved(901))
        self.jellyfin_shows(moved(901))
        self.embed_and_finish(hidden)                   # the page may still know the old name
        self.assertFalse(self.synced.exists())
        self.assertEqual(self.cues_of(self.synced_bak), moved(901))
        self.assertEqual(self.listed()["ep.SYNCED.en.srt.bak"]["embed_status"], "in_mkv")

    def test_a_hidden_synced_is_embedded_when_the_queue_no_longer_knows_it(self):
        self.embed_and_finish(self.saved())
        next((self.d / "state" / "pending").glob("*.json")).unlink()
        self.embed_and_finish({"srt_path": str(self.synced_bak)})
        for got, want in zip(self.track_starts(), [c["start"] for c in moved(500)]):
            self.assertLessEqual(abs(got - want), 2)
        self.assertFalse(self.synced.exists())

    def test_removing_the_visible_synced_does_not_bring_the_older_one_back(self):
        self.embed_and_finish(self.saved())
        self.save({"srt_path": str(self.synced_bak)}, moved(900))
        self.assertEqual(self.embed({"srt_path": str(self.synced)}).status_code, 200)
        self.synced.unlink()
        pending.step()
        self.assertEqual((self.item()["state"], self.item()["error"]),
                         ("cancelled", "SYNCED is met de hand verwijderd"))

    def test_the_queue_does_not_forget_an_item_whose_synced_is_hidden(self):
        self.embed_and_finish(self.saved())
        with mock.patch.object(pending, "clock", lambda: time.time() + 30 * 86400):
            pending.step()
        self.assertEqual(self.item()["state"], "done")

    def test_the_release_note_holds_for_the_new_name(self):
        self.embed_and_finish(self.saved())
        for name in ("ep.SYNCED.en.srt", "ep.SYNCED.en.srt.bak", "ep.SYNC.en.srt.bak"):
            self.assertEqual(syncfiles.release_state(self.video, name), "same", name)
        with mock.patch.object(syncfiles, "release_id", lambda video: "another release"):
            self.assertTrue(self.listed()["ep.SYNCED.en.srt.bak"]["stale"])
            r = self.save({"srt_path": str(self.synced_bak)}, moved(900))
            self.assertEqual((r.status_code, r.json()["detail"]), (409, {"code": "stale_confirm"}))

    def test_a_hidden_sync_counts_as_a_copy_and_as_an_align_source(self):
        self.video.write_bytes(b"x")
        write_srt_file(self.media / "ep.en.srt")
        write_srt_file(self.media / "ep.English.srt")          # two originals: SYNC it is
        write_srt_file(self.sync_bak, moved(20))
        write_srt_file(self.synced_bak, moved(3000))
        key = syncfiles.Key("eng", False, False)
        self.assertTrue(syncfiles.has_original_copy(self.video, key))
        self.assertEqual(syncfiles.files_for(self.video, key)["sync"], self.sync_bak)
        for opened in (self.synced_bak, self.synced):
            with self.assertLogs("sync", "WARNING"):
                got = appmod._align_source(self.video, str(opened), None)
            self.assertEqual(got[:3], (self.sync_bak, "sync", moved(20)))

    def test_only_our_own_hidden_names_are_listed_or_accepted(self):
        self.make_video(("dut", "Nederlands", CUES))
        for name in ("ep.en.srt.bak", "ep.en.SYNC.srt.bak"):
            write_srt_file(self.media / name)
            r = self.save({"srt_path": str(self.media / name)}, moved(1))
            self.assertEqual(r.status_code, 400, name)
        self.assertEqual(self.listed(), {})
        write_srt_file(self.synced_bak)
        self.assertEqual(list(self.listed()), ["ep.SYNCED.en.srt.bak"])
        r = self.client.post("/api/mkv/ingest", json={"video_path": str(self.video),
                                                      "srt_path": str(self.synced_bak)})
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
