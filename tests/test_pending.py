#!/usr/bin/env python3
"""pending.py: SYNCED goes into the MKV once nobody plays it. Real mkvmerge, a fake clock, a
stand-in for the playback check and for the messages."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import inuse  # noqa: E402
import mkv  # noqa: E402
import notify  # noqa: E402
import pending  # noqa: E402
import player  # noqa: E402
import subs  # noqa: E402
import syncfiles  # noqa: E402
from fake_jellyfin import FakeJellyfin  # noqa: E402

OLD = [{"start": 1000 * n, "end": 1000 * n + 800, "text": f"Line {n}."} for n in range(5)]
KEY = "eng|0|0"
FREE = {"state": "free", "device": None, "detail": "not playing"}
ON_TV = {"state": "playing", "device": "TV", "detail": "playing on TV"}
AWAY = {"state": "unknown", "device": None, "detail": "ConnectError"}


def shifted(ms):
    return [{**c, "start": c["start"] + ms, "end": c["end"] + ms} for c in OLD]


class Queue(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()
        src = self.d / "in.txt"
        src.write_text(subs.render_srt(OLD), encoding="utf-8")
        self.video = self.d / "ep.mkv"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=12", "-f", "srt",
                        "-i", str(src), "-map", "0:a", "-map", "1:s", "-c:a", "aac", "-c:s", "srt",
                        "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=English", str(self.video)],
                       check=True)
        src.unlink()
        self.synced = self.d / "ep.SYNCED.en.srt"

        env = mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(self.d / "state"), "HA_WEBHOOK_URL": "",
                                           "PENDING_GRACE_S": "120", "PENDING_STUCK_H": "24"})
        env.start()
        self.addCleanup(env.stop)
        self.playback = FREE
        self.messages, self.cleared = [], []
        self.now = 1_000_000.0
        for target, name, new in (
                (inuse, "playing", lambda video: self.playback),
                (notify, "notify_once", self.notify_once),
                (notify, "clear", self.forget),
                (notify, "_reported_in_memory", set()),
                (pending, "clock", lambda: self.now)):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)
        mkv.set_in_use_check(lambda video: self.playback)
        self.addCleanup(mkv.set_in_use_check, None)
        pending.configure(self.d / "cache", [self.d])
        self.muxes = 0
        real = mkv.submit_embed_srt

        def counted(*a, **k):
            job = real(*a, **k)
            self.muxes += 1
            return job
        p = mock.patch.object(mkv, "submit_embed_srt", counted)
        p.start()
        self.addCleanup(p.stop)

    def notify_once(self, key, summary, *a, **k):
        if any(k_ == key for k_, _ in self.messages):
            return False
        self.messages.append((key, summary))
        notify._reported_in_memory.add(key)
        return True

    # ---- helpers
    def save(self, ms, **kw):
        self.synced.write_text(subs.render_srt(shifted(ms)), encoding="utf-8")
        return pending.enqueue(self.video, KEY, self.synced, syncfiles.sha256_file(self.synced), **kw)

    def item(self):
        files = list((self.d / "state" / "pending").glob("*.json"))
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text())

    def round(self, after=0):
        self.now += after
        return pending.step()

    def finish_job(self):
        job = self.item()["job"]
        end = time.time() + 60
        while time.time() < end:
            j = mkv.get_job(job)
            if j["state"] in ("done", "error") and j["finished"]:
                return
            time.sleep(0.05)
        self.fail("mux did not finish")

    def mux(self):
        """one round that starts the mux, wait, one round that takes the result"""
        self.round()
        self.assertEqual(self.item()["state"], "running", self.item())
        self.finish_job()
        self.round()

    def embedded_starts(self):
        track = next(t for t in mkv.identify(self.video)["tracks"] if t["type"] == "subtitles")
        out = self.d / "out.txt"
        mkv.extract(self.video, track["id"], out)
        got = [c["start"] for c in subs.parse_srt(subs.read_text(out))]
        out.unlink()
        return track["name"], got

    def assert_embedded(self, ms):
        name, got = self.embedded_starts()
        self.assertEqual(name, "English SYNCED")
        for a, b in zip(got, [c["start"] for c in shifted(ms)]):
            self.assertLessEqual(abs(a - b), 2)

    # ---- waiting
    def test_never_seen_playing_is_embedded_at_once(self):
        self.save(1000)
        self.mux()
        self.assertEqual(self.item()["state"], "done")
        self.assert_embedded(1000)
        self.assertEqual(self.item()["replaced"], 1)
        self.assertIn("embed-" + self.item()["id"][:8], self.cleared)
        self.assertFalse((self.d / "state" / "pending" / "work" / self.item()["id"]).exists())

    def test_five_saves_while_playing_give_one_embedding_two_minutes_after_the_stop(self):
        self.playback = ON_TV
        before = self.video.read_bytes()
        for n in range(1, 6):
            self.save(n * 100)
            self.round(30)
        self.assertEqual((self.muxes, self.item()["state"], self.item()["waiting_for"]), (0, "waiting", "TV"))
        self.playback = FREE
        self.round(30)
        self.round(119)
        self.assertEqual(self.muxes, 0)
        self.assertEqual(self.video.read_bytes(), before)
        self.assertEqual(pending.list_items()[0]["eta_s"], 1)
        self.now += 1
        self.mux()
        self.assertEqual(self.muxes, 1)
        self.assert_embedded(500)

    def test_resuming_within_the_grace_time_starts_the_wait_again(self):
        self.playback = ON_TV
        self.save(100)
        self.round()
        self.playback = FREE
        self.round(30)
        self.playback = ON_TV
        self.round(60)
        self.playback = FREE
        self.round(30)
        self.round(100)
        self.assertEqual((self.muxes, self.item()["state"]), (0, "waiting"))

    def test_unknown_waits(self):
        self.playback = AWAY
        self.save(100)
        self.round()
        self.round(3600)
        self.assertEqual((self.muxes, self.item()["waiting_reason"]), (0, "unknown"))

    def test_another_task_running_means_next_round(self):
        self.save(100)
        with mock.patch.object(mkv, "submit_embed_srt", side_effect=mkv.MkvBusy("x")):
            self.round()
        self.assertEqual((self.item()["state"], self.item()["attempts"]), ("waiting", 0))
        self.mux()
        self.assertEqual(self.item()["state"], "done")

    # ---- changes underway
    def test_saved_again_during_the_mux_is_embedded_again(self):
        self.save(1000)
        self.round()
        self.save(3000)
        self.assertEqual(self.item()["state"], "running")
        self.finish_job()
        self.round()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertIsNone(pending.status_for(self.video, KEY, "x")["error"])
        self.mux()
        self.assertEqual((self.muxes, self.item()["state"]), (2, "done"))
        self.assert_embedded(3000)

    def test_playback_that_starts_during_the_mux_leaves_the_mkv_and_waits(self):
        before = self.video.read_bytes()
        self.save(1000)
        seen = iter([FREE])
        mkv.set_in_use_check(lambda video: next(seen, ON_TV))
        self.round()
        self.finish_job()
        self.round()
        item = self.item()
        self.assertEqual((item["state"], item["seen_playing"], item["attempts"]), ("waiting", True, 0))
        self.assertEqual(self.video.read_bytes(), before)
        self.assertEqual(self.messages, [])

    def test_restart_while_running(self):
        self.save(1000)
        iid = self.item()["id"]
        work = self.d / "state" / "pending" / "work" / iid
        work.mkdir(parents=True)
        (work / "ep.SYNCED.en.srt").write_text("half")
        part = self.d / ".ep.SYNCED.en.srt.part-0123abcd"
        part.write_text("half")
        os.utime(part, (time.time() - 7 * 3600,) * 2)
        item = self.item()
        item.update(state="running", job="gone")
        (self.d / "state" / "pending" / f"{iid}.json").write_text(json.dumps(item))
        pending.recover()
        self.assertEqual((self.item()["state"], self.item()["job"]), ("waiting", None))
        self.assertFalse(work.exists())
        self.assertFalse(part.exists())

    # ---- failures
    def test_damaged_item_fails_and_the_round_goes_on(self):
        self.save(1000)
        good = self.item()["id"]
        bad = self.d / "state" / "pending" / ("0" * 16 + ".json")
        bad.write_text("{not json")
        with self.assertLogs("pending", "ERROR"):
            self.round()
        self.assertEqual(json.loads(bad.read_text())["state"], "failed")
        self.assertEqual(bad.with_suffix(".bad").read_text(), "{not json")
        self.assertEqual(json.loads((bad.parent / f"{good}.json").read_text())["state"], "running")
        self.assertEqual([k for k, _ in self.messages], ["embed-00000000"])
        mkv_job = json.loads((bad.parent / f"{good}.json").read_text())["job"]
        end = time.monotonic() + 60
        while mkv.get_job(mkv_job)["finished"] is None:
            if time.monotonic() > end:
                self.fail("the mux did not finish within 60 s")
            time.sleep(0.05)

    def test_an_edited_item_with_a_path_outside_does_nothing(self):
        self.save(1000)
        outside = tempfile.NamedTemporaryFile(suffix=".srt")
        self.addCleanup(outside.close)
        iid = self.item()["id"]
        item = self.item()
        item["synced_path"] = outside.name
        (self.d / "state" / "pending" / f"{iid}.json").write_text(json.dumps(item))
        self.round()
        self.assertEqual((self.item()["state"], self.muxes), ("failed", 0))

    def test_synced_without_cues_fails_with_one_message(self):
        before = self.video.read_bytes()
        self.playback = ON_TV
        self.save(1000)
        self.round()
        self.synced.write_text("")
        self.playback = FREE
        self.round()
        with self.assertLogs("pending", "ERROR") as logs:
            self.round(120)
        self.assertEqual(self.item()["state"], "failed")
        self.assertIn("the MKV is untouched", logs.output[0])
        self.round(30)
        self.round(4000)
        self.assertEqual(len(self.messages), 1)
        key, text = self.messages[0]
        iid = self.item()["id"]
        self.assertEqual(key, f"embed-{iid[:8]}")
        self.assertIn(f"journalctl -u subtitle-sync -g {iid[:8]} --no-pager", text)
        self.assertEqual(self.video.read_bytes(), before)
        self.assertEqual(pending.status_for(self.video, KEY, self.item()["sha256"])["status"], "failed")
        # about that save only: another SYNCED content is not marked with it
        self.assertIsNone(pending.status_for(self.video, KEY, "x"))

    def test_a_message_that_could_not_be_sent_is_tried_again(self):
        self.save(1000)
        self.synced.write_text("")
        with mock.patch.object(notify, "notify_once", return_value=False) as send:
            self.round()
            self.round(30)
            self.assertEqual(send.call_count, 1)
            self.round(3600)
        self.assertEqual(send.call_count, 2)

    def test_synced_removed_by_hand_is_cancelled(self):
        self.save(1000)
        self.synced.unlink()
        self.round()
        self.assertEqual((self.item()["state"], self.muxes, self.messages), ("cancelled", 0, []))

    def test_a_missing_video_is_not_taken_as_cancelled_and_gives_up_after_three_rounds(self):
        self.save(1000)
        self.video.rename(self.d / "away")
        for n in range(1, 4):
            self.round(30)
            self.assertEqual(self.item()["attempts"], n)
        self.assertEqual(self.item()["state"], "failed")

    def test_ass_needs_the_confirmation_from_the_save(self):
        self.save(1000)
        with mock.patch.object(mkv, "embed_plan", return_value={"matches": [{"id": 1, "name": None}], "ass_loss": True}):
            self.round()
        self.assertEqual((self.item()["state"], self.muxes), ("failed", 0))
        self.save(1000, ass_ok=True)
        with mock.patch.object(mkv, "submit_embed_srt", return_value={"id": "j"}) as submit, \
             mock.patch.object(mkv, "embed_plan", return_value={"matches": [{"id": 1, "name": None}], "ass_loss": True}):
            self.round()
        submit.assert_called_once()

    # ---- what the page asks
    def test_status_is_in_mkv_only_for_the_same_content(self):
        self.playback = ON_TV
        self.save(1000)
        sha = syncfiles.sha256_file(self.synced)
        self.assertEqual(pending.status_for(self.video, KEY, sha)["status"], "waiting")
        self.playback = FREE
        self.mux()
        self.assertEqual(pending.status_for(self.video, KEY, sha)["status"], "in_mkv")
        self.assertIsNone(pending.status_for(self.video, KEY, "other"))
        self.assertIsNone(pending.status_for(self.video, "nld|0|0", sha))

    def test_cancel_only_while_waiting(self):
        self.playback = ON_TV
        iid = self.save(1000)["id"]
        self.assertTrue(pending.cancel(iid))
        self.assertFalse(pending.cancel(iid))
        self.assertTrue(self.synced.exists())
        self.playback = FREE
        self.round(600)
        self.assertEqual((self.item()["state"], self.muxes), ("cancelled", 0))
        # saving again reopens it, as a new item: nothing has been seen playing
        self.save(2000)
        self.assertEqual((self.item()["state"], self.item()["seen_playing"]), ("waiting", False))

    def test_waiting_too_long_gives_one_message_and_clears(self):
        self.playback = ON_TV
        self.save(1000)
        self.round()
        self.round(25 * 3600)
        self.round(30)
        self.assertEqual([k for k, _ in self.messages], [f"stuck-{self.item()['id'][:8]}"])
        self.assertIn("TV het nog afspeelt", self.messages[0][1])
        self.cleared.clear()
        self.playback = FREE
        self.round()
        pending.cancel(self.item()["id"])
        self.round()
        self.assertIn(f"stuck-{self.item()['id'][:8]}", self.cleared)

    def test_files_are_private(self):
        self.playback = ON_TV
        self.save(1000)
        root = self.d / "state" / "pending"
        self.assertEqual(root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(next(root.glob("*.json")).stat().st_mode & 0o777, 0o600)

    def test_old_finished_items_without_a_synced_file_are_forgotten(self):
        self.playback = ON_TV
        pending.cancel(self.save(1000)["id"])
        self.round(15 * 86400)
        self.assertEqual(len(list((self.d / "state" / "pending").glob("*.json"))), 1)   # SYNCED still there
        self.synced.unlink()
        self.round()
        self.assertEqual(list((self.d / "state" / "pending").glob("*.json")), [])

    def test_jellyfin_is_told_and_verified(self):
        jf = FakeJellyfin()
        self.addCleanup(jf.close)
        jf.items = [{"Id": "abc", "Path": str(self.video), "MediaSources": [{"Id": "src", "MediaStreams": [
            {"Type": "Subtitle", "Index": 1, "Language": "eng", "Codec": "subrip", "IsExternal": False}]}]}]
        jf.subtitle_text = lambda: subs.render_srt(shifted(1000))
        pending.configure(self.d / "cache", [self.d], player.Jellyfin(jf.url, "test-key"), player.Config(item_retry_s=1))
        player._ids.clear()
        self.save(1000)
        self.mux()
        self.assertEqual((self.item()["state"], self.item()["verified"]), ("done", True))
        self.assertIn(("POST", "/Items/abc/Refresh"), [(m, p) for m, p, _ in jf.requests])

    def test_jellyfin_down_still_counts_as_done(self):
        pending.configure(self.d / "cache", [self.d], player.Jellyfin("http://127.0.0.1:1", "k"), player.Config())
        player._ids.clear()

        async def no_wait(*a):
            pass
        with mock.patch.object(player.asyncio, "sleep", no_wait):
            self.save(1000)
            with self.assertLogs("pending", "WARNING"):
                self.mux()
        self.assertEqual((self.item()["state"], self.item()["verified"]), ("done", False))

    # ---- keuring 1
    def in_a_folder(self):
        """the video in a folder of its own, like a series folder on a share"""
        show = self.d / "show"
        show.mkdir()
        self.video = self.video.rename(show / "ep.mkv")
        self.synced = show / "ep.SYNCED.en.srt"
        return show

    def test_a_share_that_is_away_costs_no_attempt(self):
        show = self.in_a_folder()
        self.save(1000)
        away = self.d / "away"
        for gone in ("folder", "empty mountpoint"):
            show.rename(away)
            if gone == "empty mountpoint":
                show.mkdir()
            for _ in range(6):
                self.round(60)
            item = self.item()
            self.assertEqual((item["state"], item["attempts"], item["waiting_reason"], self.muxes),
                             ("waiting", 0, "missing", 0), gone)
            if show.exists():
                show.rmdir()
            away.rename(show)
        self.mux()
        self.assert_embedded(1000)

    def test_after_a_day_without_the_share_there_is_one_message(self):
        show = self.in_a_folder()
        self.save(1000)
        show.rename(self.d / "away")
        for _ in range(3):
            self.round(9 * 3600)
        self.assertEqual([k for k, _ in self.messages], [f"stuck-{self.item()['id'][:8]}"])
        self.assertIn("niet bereikbaar", self.messages[0][1])

    def fail_the_mux(self, error, save_during=None, **flags):
        self.round()
        if save_during:
            self.save(save_during)
        job = {"state": "error", "error": error, "in_use": False, **flags}
        with mock.patch.object(mkv, "get_job", return_value=job):
            self.round()

    def test_a_newer_save_does_not_end_as_failed_with_the_old_one(self):
        self.save(1000)
        with mock.patch.object(mkv, "submit_embed_srt", return_value={"id": "j"}):
            self.fail_the_mux("disk full", save_during=2000)
        self.assertEqual((self.item()["state"], self.item()["attempts"], self.messages), ("waiting", 0, []))
        self.mux()
        self.assert_embedded(2000)

    def test_a_video_that_is_gone_says_so_urgently_and_is_not_retried(self):
        self.save(1000)
        why = "vervangen mislukte: het origineel staat nu als .ep.mkv.syncold, het brok als .ep.mkv.syncpart"
        with mock.patch.object(mkv, "submit_embed_srt", return_value={"id": "j"}) as submit, \
             self.assertLogs("pending", "ERROR") as logs:
            self.fail_the_mux(why, catastrophic=True)
            self.round(4000)
        submit.assert_called_once()
        self.assertEqual(self.item()["state"], "failed")
        self.assertNotIn("untouched", "".join(logs.output))
        [(key, text)] = self.messages
        self.assertTrue(key.startswith("embed-gone-"), key)
        for part in ("DRINGEND", ".ep.mkv.syncold", ".ep.mkv.syncpart"):
            self.assertIn(part, text)
        self.assertNotIn("werkt op de tv", text)

    def test_a_second_failure_after_saving_again_is_reported_again(self):
        for n in (1, 2):
            self.save(1000 * n)
            with mock.patch.object(mkv, "submit_embed_srt", side_effect=mkv.MkvError("kapot")):
                self.round()
            self.assertEqual(len(self.messages), n)

    # the messages of notify_once, like the real one forgotten again by clear()
    def forget(self, key, *a):
        self.cleared.append(key)
        self.messages[:] = [(k + "-old" if k == key else k, s) for k, s in self.messages]

    def test_an_unwritable_state_folder_backs_off_reports_once_and_muxes_once(self):
        self.save(1000)
        self.round()
        self.finish_job()
        sent = []
        def full(path, data):
            raise OSError(28, "No space left on device")
        with mock.patch.object(pending, "_private_write", full), \
             mock.patch.object(notify, "notify_ha", lambda text, ok: sent.append(text) or True):
            pauses = [self.round(p) for p in (0, 30, 60, 120, 240, 480, 960, 1920)]
        self.assertEqual(pauses[:3], [30, 60, 120])
        self.assertEqual(pauses[-1], 900)
        self.assertEqual((len(sent), self.muxes), (1, 1))
        self.round()
        self.assertEqual((self.item()["state"], self.muxes), ("done", 1))

    def test_a_job_that_could_not_be_recorded_is_not_started_twice(self):
        self.save(1000)
        real = pending._private_write

        def full_once_the_mux_runs(path, data):
            if self.muxes and b'"job": "' in data:
                raise OSError(28, "No space left on device")
            real(path, data)

        with mock.patch.object(pending, "_private_write", full_once_the_mux_runs), \
             mock.patch.object(notify, "notify_ha", lambda text, ok: True):
            self.round()
            job = next(j for j in [mkv._CURRENT, *mkv._DONE] if j)
            end = time.time() + 60
            while job["state"] not in ("done", "error") and time.time() < end:
                time.sleep(0.05)
        self.round()
        self.round()
        self.assertEqual((self.item()["state"], self.muxes), ("done", 1))

    def test_a_queue_file_that_cannot_be_read_for_a_moment_is_not_damaged(self):
        self.save(1000)
        real = Path.read_bytes

        def flaky(path):
            if path.suffix == ".json":
                raise OSError(5, "Input/output error")
            return real(path)

        with mock.patch.object(Path, "read_bytes", flaky):
            self.assertEqual(pending.list_items(), [])
            self.round()
        self.assertEqual((self.item()["state"], self.item()["attempts"]), ("waiting", 0))

    def test_a_queue_file_with_missing_fields_is_completed(self):
        item = self.save(1000)
        path = self.d / "state" / "pending" / f"{item['id']}.json"
        path.write_text(json.dumps({k: item[k] for k in ("id", "state", "video", "key", "synced_path", "name")}))
        self.assertEqual([i["state"] for i in pending.list_items()], ["waiting"])
        self.assertIsNone(pending.status_for(self.video, "nld|0|0", None))
        self.mux()
        self.assert_embedded(1000)

    def test_what_was_reported_is_not_logged_every_round(self):
        self.playback = ON_TV
        self.save(1000)
        self.round()
        self.round(25 * 3600)
        with mock.patch.object(notify, "notify_once") as once:
            self.round(30)
            self.round(30)
        once.assert_not_called()

    # ---- keuring 2
    def test_a_cancel_during_a_slow_look_at_the_share_stays_cancelled(self):
        self.save(1000)
        iid = self.item()["id"]

        def slow_and_gone(video):
            pending.cancel(iid)                  # the user taps while the share is being read
            return "the folder cannot be read"

        with mock.patch.object(pending, "_unreachable", slow_and_gone):
            self.round()
        self.assertEqual(self.item()["state"], "cancelled")

    def test_a_cancel_just_before_a_failure_in_wait_stays_cancelled(self):
        self.save(1000)
        iid = self.item()["id"]

        def outside(path, roots):
            pending.cancel(iid)
            return None

        with mock.patch.object(pending, "resolve_in_roots", outside):
            self.round()
        self.assertEqual((self.item()["state"], self.messages), ("cancelled", []))

    def test_every_stuck_item_gets_its_own_message_once(self):
        self.playback = ON_TV
        self.save(1000)
        other = self.d / "two.mkv"
        other.write_bytes(self.video.read_bytes())
        synced = self.d / "two.SYNCED.en.srt"
        synced.write_text(subs.render_srt(shifted(1000)), encoding="utf-8")
        self.round()
        self.now += 25 * 3600
        pending.step()
        pending.enqueue(other, KEY, synced, syncfiles.sha256_file(synced))
        for _ in range(3):
            self.now += 25 * 3600
            pending.step()
        keys = [k for k, _ in self.messages]
        self.assertEqual((len(keys), len(set(keys))), (2, 2), keys)

    def test_a_failure_before_any_attempt_is_not_started_over_for_ever(self):
        self.save(1000)
        with mock.patch.object(mkv, "submit_embed_srt", side_effect=mkv.MkvError("kapot")):
            self.round()
        item = self.item()
        path = self.d / "state" / "pending" / f"{item['id']}.json"
        # waiting again, saved once more since that attempt, and now refused before a new one
        path.write_text(json.dumps({**item, "state": "waiting", "sha256": "0" * 64}))
        with mock.patch.object(pending, "resolve_in_roots", lambda *a: None):
            self.round()
        self.assertEqual(self.item()["state"], "failed")

    def test_synced_of_an_older_release_is_not_embedded(self):
        self.save(1000)
        syncfiles.note_release(self.video, self.synced.name)
        self.make_release()
        before = self.video.read_bytes()
        self.round()
        self.assertEqual((self.item()["state"], self.muxes), ("failed", 0))
        self.assertIn("vorige versie", self.item()["error"])
        self.assertEqual(self.video.read_bytes(), before)

    def make_release(self):
        """another video under the same name"""
        src = self.d / "in.txt"
        src.write_text(subs.render_srt(OLD), encoding="utf-8")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=900:d=12", "-f",
                        "srt", "-i", str(src), "-map", "0:a", "-map", "1:s", "-c:a", "aac", "-c:s", "srt",
                        "-metadata:s:s:0", "language=eng", str(self.video)], check=True)
        src.unlink()


WORKER = """
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import pending
d = Path(sys.argv[2])
seen = []
pending._advance = seen.append
pending.start_worker(d / "cache", [d])
time.sleep(0.3)
pending.enqueue(d / "ep.mkv", "eng|0|0", d / "ep.SYNCED.en.srt", "0")
end = time.time() + 5
while not seen and time.time() < end:
    time.sleep(0.05)
sys.exit(0 if seen else 1)
"""


class Worker(unittest.TestCase):
    def test_the_thread_wakes_on_enqueue(self):
        # In a process of its own: the thread never stops, and would otherwise go on to work
        # on the items of later tests.
        with tempfile.TemporaryDirectory() as t:
            d = Path(t).resolve()
            (d / "ep.mkv").write_bytes(b"x")
            (d / "ep.SYNCED.en.srt").write_text("x")
            r = subprocess.run([sys.executable, "-B", "-c", WORKER, str(Path(pending.__file__).parent), str(d)],
                               env={**os.environ, "STATE_DIRECTORY": str(d / "state"), "HA_WEBHOOK_URL": ""},
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
