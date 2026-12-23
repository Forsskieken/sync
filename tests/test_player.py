#!/usr/bin/env python3
"""player.py against a stand-in Jellyfin (httpx.MockTransport). Item ids, names and paths are made up."""
import json
import sys
import unittest
from pathlib import Path
from urllib.parse import parse_qs

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import player  # noqa: E402

ITEM, SESSION = "aaaa1111-2222-3333-4444-555566667777", "5e55100000000001"
SRT_JF = "/mnt/jellyfin/Serie/ep.en.srt"
SRT = "/mnt/Serie/ep.en.srt"
OLD_SRT = "1\n00:00:01,000 --> 00:00:03,000\nold\n\n2\n00:00:10,000 --> 00:00:12,000\nold\n"
NEW_SRT = "1\n00:00:01,500 --> 00:00:03,500\nnew\n\n2\n00:00:10,500 --> 00:00:12,500\nnew\n"
EXPECT = [(1500, 3500), (10500, 12500)]


class FakeJF:
    """Jellyfin with a client whose obedience can be switched per command."""

    def __init__(self):
        self.calls, self.sleeps = [], []
        self.playing_item, self.position_ticks, self.sub_index = ITEM, 600_000 * 10_000, 2
        self.paused, self.client = False, "Android TV"
        self.commands = ["SetSubtitleStreamIndex"]
        self.streams = [{"Type": "Subtitle", "Index": 3, "IsExternal": True, "Path": SRT_JF, "Language": "eng", "Codec": "subrip"}]
        self.polls_until_stream = 0           # stream shows up after this many GETs of the item
        self.obeys = {"toggle": True, "replay": True, "stop": True, "resume": True}
        self.fail = []                        # status codes to answer once, in order
        self.stopped = False
        self.stale_for = 0

    def now_playing(self):
        return None if self.stopped or not self.playing_item else {"Id": self.playing_item}

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, q = request.url.path, parse_qs(request.url.query.decode())
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, {k: v[0] for k, v in q.items()}, body))
        if self.fail:
            return httpx.Response(self.fail.pop(0))
        if request.method == "GET" and path == f"/Items/{ITEM}":
            # Jellyfin 10.11 answers an API key without a user with 400 here (measured).
            return httpx.Response(400)
        if request.method == "GET" and path == "/Items" and q.get("ids") == [ITEM]:
            if self.polls_until_stream > 0:
                self.polls_until_stream -= 1
                return httpx.Response(200, json={"Items": [{"Id": ITEM, "MediaSources": [{"Id": "ms1", "MediaStreams": []}]}]})
            return httpx.Response(200, json={"Items": [{"Id": ITEM, "MediaSources": [{"Id": "ms1", "MediaStreams": self.streams}]}]})
        if request.method == "GET" and path == "/Items" and q.get("recursive"):
            return httpx.Response(200, json={"Items": [{"Id": ITEM, "Path": SRT_JF.replace("ep.en.srt", "ep.mkv")},
                                                      {"Id": "x", "Path": "/mnt/jellyfin/Serie/other.mkv"}]})
        if request.method == "GET" and path.endswith("/Subtitles/3/Stream.srt"):
            # the stale subtitle is served for the first `stale_for` reads, then the new one
            if self.stale_for > 0:
                self.stale_for -= 1
                return httpx.Response(200, text=OLD_SRT)
            return httpx.Response(200, text=NEW_SRT)
        if request.method == "GET" and path == "/Sessions":
            return httpx.Response(200, json=[{
                "Id": SESSION, "Client": self.client, "SupportedCommands": self.commands,
                "NowPlayingItem": self.now_playing(),
                "PlayState": {"PositionTicks": self.position_ticks, "SubtitleStreamIndex": self.sub_index,
                              "AudioStreamIndex": 1, "MediaSourceId": "ms1", "IsPaused": self.paused}}])
        if path.endswith("/Refresh"):
            return httpx.Response(204)
        if path == f"/Sessions/{SESSION}/Command":
            if body["Arguments"]["Index"] != "-1" and self.obeys["toggle"]:
                self.sub_index = int(body["Arguments"]["Index"])
            return httpx.Response(204)
        if path.endswith("/Playing/Seek"):
            return httpx.Response(204)
        if path == f"/Sessions/{SESSION}/Playing":
            if self.obeys["replay"] and not self.stopped or self.stopped and self.obeys["resume"]:
                self.sub_index = int(q["subtitleStreamIndex"][0])
                self.stopped = False
                self.playing_item = ITEM
            return httpx.Response(204)
        if path.endswith("/Playing/Stop"):
            if self.obeys["stop"]:
                self.stopped = True
            return httpx.Response(204)
        return httpx.Response(404)

    def jf(self):
        async def sleep(s):
            self.sleeps.append(s)
        return player.Jellyfin("http://jf", "key", httpx.MockTransport(self.handler), sleep=sleep)

    def methods(self):
        return [(m, p.rsplit("/", 1)[-1]) for m, p, _, _ in self.calls if m == "POST"]


def cfg(**kw):
    return player.Config(map_path=lambda p: p.replace("/mnt/jellyfin", "/mnt", 1), verify_s=0.0, stream_wait_s=3, stop_wait_s=3, **kw)


def req(**kw):
    return player.Request(SESSION, ITEM, SRT, "srt", **kw)


class Refresh(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_then_replay_with_the_new_index(self):
        f = FakeJF()
        res = await player.refresh(f.jf(), req(), cfg())
        self.assertEqual((res["method_used"], res["index"], res["old_index"], res["verified"]), ("replay", 3, 2, True))
        refresh = [c for c in f.calls if c[1].endswith("/Refresh")][0]
        self.assertEqual(refresh[2]["metadataRefreshMode"], "Default")
        self.assertEqual(refresh[2]["replaceAllMetadata"], "false")
        play = [c for c in f.calls if c[1] == f"/Sessions/{SESSION}/Playing"][0][2]
        self.assertEqual((play["playCommand"], play["subtitleStreamIndex"], play["mediaSourceId"], play["audioStreamIndex"]),
                         ("PlayNow", "3", "ms1", "1"))
        self.assertEqual(int(play["startPositionTicks"]), (600_000 - 2000) * 10_000)

    async def test_index_found_by_path_not_by_old_number(self):
        f = FakeJF()
        f.streams = [{"Type": "Subtitle", "Index": 2, "IsExternal": True, "Path": "/mnt/jellyfin/Serie/other.srt"},
                     {"Type": "Subtitle", "Index": 5, "IsExternal": True, "Path": SRT_JF}]
        res = await player.refresh(f.jf(), req(), cfg())
        self.assertEqual(res["index"], 5)

    async def test_session_playing_something_else_gets_no_command(self):
        f = FakeJF()
        f.playing_item = "bbbb0000-0000-0000-0000-000000000000"
        res = await player.refresh(f.jf(), req(), cfg())
        self.assertEqual(res["skipped"], "other_item")
        self.assertEqual([c for c in f.methods() if "Sessions" in c[1] or c[1] in ("Playing", "Command")], [])

    async def test_item_id_with_or_without_dashes_is_the_same_item(self):
        f = FakeJF()
        f.playing_item = ITEM.replace("-", "").upper()
        res = await player.refresh(f.jf(), req(), cfg())
        self.assertEqual(res["method_used"], "replay")

    async def test_stream_that_never_appears_is_reported_after_the_wait(self):
        f = FakeJF()
        f.polls_until_stream = 99
        with self.assertLogs("sync", "WARNING") as cm:
            with self.assertRaises(player.PlayerError) as e:
                await player.refresh(f.jf(), req(), cfg())
        self.assertEqual(e.exception.kind, "not_seen")
        self.assertIn("within 3 s", cm.output[0])
        self.assertEqual(f.sleeps.count(1), 3)
        self.assertFalse([c for c in f.calls if "Sessions" in c[1]])

    async def test_stream_that_shows_up_after_a_few_polls(self):
        f = FakeJF()
        f.polls_until_stream = 2
        res = await player.refresh(f.jf(), req(), cfg())
        self.assertEqual(res["index"], 3)

    # ---- the ladder
    async def test_toggle_when_the_client_obeys(self):
        f = FakeJF()
        res = await player.refresh(f.jf(), req(method="toggle"), cfg())
        self.assertEqual((res["method_used"], res["verified"]), ("toggle", True))
        cmds = [c[3]["Arguments"]["Index"] for c in f.calls if c[1].endswith("/Command")]
        self.assertEqual(cmds, ["-1", "3"])

    async def test_toggle_unsupported_falls_to_replay(self):
        f = FakeJF()
        f.commands = []
        res = await player.refresh(f.jf(), req(method="toggle"), cfg())
        self.assertEqual(res["method_used"], "replay")
        self.assertEqual(res["tried"][0], "toggle:unsupported")

    async def test_toggle_ignored_by_the_client_falls_to_replay(self):
        f = FakeJF()
        f.obeys["toggle"] = False
        res = await player.refresh(f.jf(), req(method="auto"), cfg(reload_by_client={"android tv": "toggle"}))
        self.assertEqual(res["method_used"], "replay")
        self.assertTrue(res["tried"][0].startswith("toggle:index_is_2"))

    async def test_replay_ignored_falls_to_stop_resume(self):
        f = FakeJF()
        f.obeys["replay"] = False
        res = await player.refresh(f.jf(), req(), cfg())
        self.assertEqual((res["method_used"], res["verified"]), ("stop-resume", True))
        self.assertEqual([c[1] for c in f.methods()].count("Stop"), 1)

    async def test_stop_resume_client_that_does_not_restart_says_stopped(self):
        f = FakeJF()
        f.obeys["replay"] = False
        f.obeys["resume"] = False
        res = await player.refresh(f.jf(), req(), cfg())
        self.assertEqual((res["method_used"], res["verified"], res["stopped"]), ("stop-resume", False, True))
        self.assertEqual(res["position_ms"], 600_000)         # P, for "Gestopt op 23:41"

    async def test_user_switching_item_during_the_ladder_stops_the_ladder(self):
        """toggle is ignored, the user starts something else while we verify:
        stop-resume must not stop their new playback."""
        f = FakeJF()
        f.obeys["toggle"] = False
        orig = f.handler

        def handler(request):
            r = orig(request)
            if request.url.path.endswith("/Playing/Seek"):          # last call of the toggle rung
                f.playing_item = "bbbb1111-2222-3333-4444-555566667777"
            return r
        f.handler = handler
        res = await player.refresh(f.jf(), req(method="auto"), cfg(reload_by_client={"android tv": "toggle"}))
        self.assertEqual((res["ok"], res["skipped"], res["method_used"]), (True, "other_item", None))
        self.assertEqual([c[1] for c in f.methods()].count("Stop"), 0)
        self.assertFalse(any(p.endswith("/Playing") for _, p in f.methods()))     # no replay either

    async def test_user_stopping_during_the_ladder_stops_the_ladder(self):
        f = FakeJF()
        f.obeys["replay"] = False
        orig = f.handler

        def handler(request):
            r = orig(request)
            if request.method == "POST" and request.url.path.endswith(f"/Sessions/{SESSION}/Playing"):
                f.stopped = True                                   # the user hit stop right after our replay
            return r
        f.handler = handler
        res = await player.refresh(f.jf(), req(), cfg())
        self.assertEqual((res["skipped"], res["method_used"]), ("session_not_playing", None))
        self.assertEqual([c[1] for c in f.methods()].count("Stop"), 0)

    async def test_client_that_does_not_stop_is_an_error(self):
        f = FakeJF()
        f.obeys.update(replay=False, stop=False)
        with self.assertRaises(player.PlayerError):
            await player.refresh(f.jf(), req(), cfg())

    async def test_position_far_from_P_is_not_success(self):
        f = FakeJF()
        orig = f.handler

        def jump(request):
            r = orig(request)
            if request.url.path.endswith("/Playing") and request.method == "POST":
                f.position_ticks = 5_000 * 10_000       # the client restarted at the beginning
            return r
        f.handler = jump
        res = await player.refresh(f.jf(), req(), cfg(reload_by_client={"android tv": "replay"}))
        self.assertNotEqual(res["method_used"], "replay")

    def after_replay(self, ticks_ms):
        """A client that reports this position once it was told to play again."""
        f = FakeJF()
        orig = f.handler

        def moved_to(request):
            r = orig(request)
            if request.url.path.endswith("/Playing") and request.method == "POST":
                f.position_ticks = ticks_ms * 10_000
            return r
        f.handler = moved_to
        return f

    async def test_a_player_that_is_still_loading_counts_as_success(self):
        # measured: about 10 s behind where it should be after verify_s of waiting
        c = cfg(reload_by_client={"android tv": "replay"})
        c.verify_s = 10.0
        for behind_of_start in (598_000, 599_000, 610_000):
            f = self.after_replay(behind_of_start)
            res = await player.refresh(f.jf(), req(), c)
            self.assertEqual((res["method_used"], res["verified"]), ("replay", True), behind_of_start)
            self.assertFalse([x for x in f.calls if x[1].endswith("/Stop")])

    async def test_the_start_of_the_video_or_far_ahead_is_still_a_failure(self):
        c = cfg(reload_by_client={"android tv": "replay"})
        c.verify_s = 10.0
        for wrong in (0, 10_000, 590_000, 700_000):
            res = await player.refresh(self.after_replay(wrong).jf(), req(), c)
            self.assertNotEqual(res["method_used"], "replay", wrong)

    async def test_mkv_never_toggles_and_finds_the_stream_by_hint(self):
        f = FakeJF()
        f.streams = [{"Type": "Subtitle", "Index": 3, "IsExternal": False, "Language": "nld", "Codec": "subrip"},
                     {"Type": "Subtitle", "Index": 4, "IsExternal": False, "Language": "eng", "Codec": "subrip"},
                     {"Type": "Subtitle", "Index": 5, "IsExternal": False, "Language": "eng", "Codec": "subrip"}]
        r = player.Request(SESSION, ITEM, "/mnt/Serie/ep.mkv", "mkv", {"language": "eng", "codec": "subrip", "ordinal": 1}, "toggle")
        res = await player.refresh(f.jf(), r, cfg())
        self.assertEqual((res["method_used"], res["index"]), ("replay", 5))
        self.assertFalse([c for c in f.calls if c[1].endswith("/Command")])

    async def test_per_client_choice_from_player_reload(self):
        f = FakeJF()
        f.client = "Jellyfin Web"
        res = await player.refresh(f.jf(), req(), cfg(reload_by_client={"Jellyfin Web": "toggle", "Android TV": "replay"}))
        self.assertEqual(res["method_used"], "toggle")

    # ---- errors
    async def test_auth_failure_is_not_retried(self):
        f = FakeJF()
        f.fail = [403]
        with self.assertRaises(player.PlayerError) as e:
            await player.refresh(f.jf(), req(), cfg())
        self.assertEqual(e.exception.kind, "auth")
        self.assertEqual(len(f.calls), 1)

    async def test_server_errors_are_retried_after_1_and_3_seconds(self):
        f = FakeJF()
        f.fail = [502, 500]
        res = await player.refresh(f.jf(), req(), cfg())
        self.assertEqual(res["method_used"], "replay")
        self.assertEqual(f.sleeps[:2], [1, 3])

    async def test_server_errors_forever_give_up_with_a_message(self):
        f = FakeJF()
        f.fail = [500, 500, 500]
        with self.assertRaises(player.PlayerError) as e:
            await player.refresh(f.jf(), req(), cfg())
        self.assertEqual(e.exception.kind, "jellyfin")

    async def test_ids_are_checked(self):
        with self.assertRaises(player.PlayerError):
            await player.refresh(FakeJF().jf(), player.Request("a/../b", ITEM, SRT, "srt"), cfg())


class LanguageHint(unittest.TestCase):
    def test_both_codes_of_a_language_are_the_same(self):
        streams = [{"Type": "Subtitle", "Index": 3, "Language": "dut", "Codec": "subrip", "IsExternal": False}]
        for asked in ("nld", "dut"):
            req = player.Request("", "item", "/x.mkv", "mkv", {"language": asked, "codec": "subrip", "ordinal": 0})
            self.assertEqual(player.find_index(streams, req, str), 3)
        req = player.Request("", "item", "/x.mkv", "mkv", {"language": "eng", "codec": "subrip", "ordinal": 0})
        self.assertIsNone(player.find_index(streams, req, str))


class ItemRefresh(unittest.IsolatedAsyncioTestCase):
    """The page's "Jellyfin shows the saved times" step, with no player involved."""

    def setUp(self):
        player._ids, player._ids_at = {}, 0.0

    async def test_times_served_at_once_is_verified_after_one_refresh(self):
        f = FakeJF()
        res = await player.refresh_item(f.jf(), req(), cfg(), EXPECT)
        self.assertEqual((res["ok"], res["verified"], res["index"]), (True, True, 3))
        self.assertEqual(len([c for c in f.calls if c[1].endswith("/Refresh")]), 1)

    async def test_stale_subtitle_is_refreshed_again_until_the_new_times_come(self):
        f = FakeJF()
        f.stale_for = 7                       # Jellyfin keeps the old file for a while
        res = await player.refresh_item(f.jf(), req(), cfg(item_retry_s=3), EXPECT)
        self.assertTrue(res["ok"])
        self.assertGreater(len([c for c in f.calls if c[1].endswith("/Refresh")]), 1)

    async def test_stale_forever_is_reported_with_the_wait(self):
        f = FakeJF()
        f.stale_for = 10_000
        with self.assertLogs("sync", "WARNING") as cm:
            res = await player.refresh_item(f.jf(), req(), cfg(item_retry_s=3, item_timeout_s=9), EXPECT)
        self.assertEqual((res["ok"], res["reason"]), (False, "stale"))
        self.assertIn("oude tijden", res["message"])
        self.assertIn("did not serve the saved times", cm.output[0])

    async def test_subtitle_never_listed_is_not_seen(self):
        f = FakeJF()
        f.polls_until_stream = 10_000
        res = await player.refresh_item(f.jf(), req(), cfg(item_retry_s=3, item_timeout_s=6), EXPECT)
        self.assertEqual((res["ok"], res["reason"]), (False, "not_seen"))

    async def test_a_cue_that_differs_is_not_good_enough(self):
        f = FakeJF()
        res = await player.refresh_item(f.jf(), req(), cfg(item_retry_s=2, item_timeout_s=2), [(1500, 3500), (10600, 12500)])
        self.assertFalse(res["ok"])

    async def test_mkv_extraction_offset_within_tolerance_counts(self):
        # measured: ffmpeg's extraction moved a cue by 23 ms
        self.assertTrue(player.serves_times([(1000, 3000)], [(1023, 3023)], 50))
        self.assertFalse(player.serves_times([(1000, 3000)], [(1100, 3100)], 50))
        self.assertFalse(player.serves_times([], [(1, 2)], 50))

    async def test_item_found_by_path_and_cached(self):
        f = FakeJF()
        c = cfg()
        self.assertEqual(await player.item_id_for_video(f.jf(), "/mnt/Serie/ep.mkv", c), ITEM)
        n = len(f.calls)
        self.assertEqual(await player.item_id_for_video(f.jf(), "/mnt/Serie/ep.mkv", c), ITEM)
        self.assertEqual(len(f.calls), n)
        self.assertIsNone(await player.item_id_for_video(f.jf(), "/mnt/Serie/nieuw.mkv", c))
        self.assertEqual(len(f.calls), n + 1)     # one re-read on a miss, then give up

    async def test_bad_item_id_is_refused(self):
        f = FakeJF()
        r = player.Request(SESSION, "../x", SRT, "srt")
        with self.assertRaises(player.PlayerError):
            await player.refresh_item(f.jf(), r, cfg(), EXPECT)


if __name__ == "__main__":
    unittest.main()
