#!/usr/bin/env python3
"""The role of AUTO, the subtitle made from the audio: its name, when it counts as the
original, and what Save and Spraak sync do with it."""
import unittest

import json
from unittest import mock

from sync_app import CUES, SyncApp, appmod, moved, pending, playing, write_srt_file
import player  # noqa: E402
import syncfiles  # noqa: E402  (found through the path sync_app adds)

KEY = syncfiles.Key("eng", False, False)
FEW = [{"start": 500, "end": 900, "text": "Foreign one."}]
FULL = [{**c, "text": f"Heard {n}."} for n, c in enumerate(CUES)]


class Names(unittest.TestCase):
    def test_only_the_exact_name_is_auto(self):
        self.assertEqual(syncfiles.role_of("Film", "Film.AUTO.en.srt"), syncfiles.AUTO)
        for other in ("Film.en.auto.srt", "Film.auto.en.srt", "Film.en.srt", "Film.AUTO.srt"):
            self.assertEqual(syncfiles.role_of("Film", other), syncfiles.ORIGINAL, other)

    def test_a_hidden_auto_is_still_auto(self):
        self.assertTrue(syncfiles.is_hidden_work_name("Film.AUTO.en.srt.bak"))
        self.assertEqual(syncfiles.role_of("Film", "Film.AUTO.en.srt.bak"), syncfiles.AUTO)
        self.assertFalse(syncfiles.is_hidden_work_name("Film.auto.en.srt.bak"))


class Auto(SyncApp):
    def setUp(self):
        super().setUp()
        self.make_video()
        self.auto = write_srt_file(self.media / "ep.AUTO.en.srt", FULL)

    def original(self, **kw):
        got = syncfiles.files_for(self.video, KEY, **kw)
        return got["original"].path.name if got["original"] else None, len(got["ambiguous"])

    def test_alone_it_is_the_original(self):
        self.assertEqual(self.original(), ("ep.AUTO.en.srt", 0))
        self.assertEqual(self.original(prefer="track"), ("ep.AUTO.en.srt", 0))
        # it is made again in minutes, so it is no copy of an original to build on
        self.assertFalse(syncfiles.has_original_copy(self.video, KEY))

    def test_next_to_a_real_subtitle_it_is_not_and_nothing_is_ambiguous(self):
        write_srt_file(self.media / "ep.en.srt", FEW)
        self.assertEqual(self.original(), ("ep.en.srt", 0))

    def test_an_embedded_original_goes_before_it(self):
        self.make_video(("eng", "English", FEW))
        got = syncfiles.files_for(self.video, KEY)["original"]
        self.assertEqual(got.kind, "track")

    def test_the_list_has_its_role(self):
        items = self.client.get("/api/browse", params={"path": str(self.media)}).json()["videos"][0]["subtitles"]
        self.assertEqual([(i["name"], i["role"], i["key"], i["stale"]) for i in items],
                         [("ep.AUTO.en.srt", "auto", "eng|0|0", False)])

    def test_saving_from_it_makes_sync_and_synced_from_it_and_notes_that(self):
        r = self.save({"srt_path": str(self.auto)}, moved(500, FULL))
        self.assertEqual(r.status_code, 200, r.text)
        self.assert_near(self.cues_of(syncfiles.current(self.media / "ep.SYNC.en.srt")), FULL)
        self.assertEqual(self.cues_of(self.media / "ep.SYNCED.en.srt")[0]["start"], 500)
        self.assert_near(self.cues_of(self.auto), FULL)             # AUTO itself is never written

    def test_synced_made_from_auto_is_synced_again_from_auto_not_from_the_five_lines(self):
        few = write_srt_file(self.media / "ep.en.srt", FEW)
        before = few.read_bytes()
        self.assertEqual(self.save({"srt_path": str(self.auto)}, moved(500, FULL)).status_code, 200)
        synced = self.media / "ep.SYNCED.en.srt"
        self.assertEqual(self.original(), ("ep.AUTO.en.srt", 0))
        self.assertEqual(appmod._align_source(self.video, str(synced), None)[0].name, "ep.AUTO.en.srt")
        # saving from SYNCED keeps that
        self.assertEqual(self.save({"srt_path": str(synced)}, moved(700, FULL)).status_code, 200)
        self.assertEqual(self.original(), ("ep.AUTO.en.srt", 0))
        self.assertEqual(few.read_bytes(), before)                  # byte for byte
        # saving from the real subtitle ends it
        self.assertEqual(self.save({"srt_path": str(few)}, moved(100, FEW)).status_code, 200)
        self.assertEqual(self.original(), ("ep.en.srt", 0))

    def test_without_the_auto_file_the_note_means_nothing(self):
        write_srt_file(self.media / "ep.en.srt", FEW)
        self.assertEqual(self.save({"srt_path": str(self.auto)}, moved(500, FULL)).status_code, 200)
        self.auto.unlink()
        self.assertEqual(self.original(), ("ep.en.srt", 0))

    def test_opening_auto_aligns_from_auto_itself(self):
        write_srt_file(self.media / "ep.en.srt", FEW)
        source, kind, cues, _ = appmod._align_source(self.video, str(self.auto), None)
        self.assertEqual((source.name, kind, len(cues)), ("ep.AUTO.en.srt", "srt", len(FULL)))

    def test_a_symlink_is_no_auto(self):
        self.auto.unlink()
        self.auto.symlink_to("/etc/hostname")
        self.assertEqual(self.original(), (None, 0))


class HiddenAfterSave(SyncApp):
    """SYNCED was saved from AUTO: Jellyfin then lists the same text once."""
    def setUp(self):
        super().setUp()
        self.make_video()
        self.auto = write_srt_file(self.media / "ep.AUTO.en.srt", FULL)
        self.bak = self.media / "ep.AUTO.en.srt.bak"
        self.synced = self.media / "ep.SYNCED.en.srt"
        self.jf.items = [{"Id": "abc", "Path": str(self.video)}]
        player._ids.clear()
        pending._auto_played.clear()
        pending.configure(self.d / "cache", [self.media], player.Jellyfin(self.jf.url, "test-key"), player.Config())
        p = mock.patch.object(pending, "_HIDE_AFTER_S", 0)
        p.start()
        self.addCleanup(p.stop)

    def save_auto(self, ms=0):
        r = self.save({"srt_path": str(self.auto)}, moved(ms, FULL))
        self.assertEqual(r.status_code, 200, r.text)

    def notes(self):
        return list((self.d / "state" / "hide-auto").glob("*.json"))

    def refreshes(self):
        return [p for m, p, _ in self.jf.requests if m == "POST" and p.endswith("/Refresh")]

    def test_it_is_hidden_and_jellyfin_is_told(self):
        before = self.auto.read_bytes()
        self.save_auto()
        self.assertTrue(self.auto.exists())                         # not by the save itself
        pending.step()
        self.assertFalse(self.auto.exists())
        self.assertEqual(self.bak.read_bytes(), before)
        self.assertTrue(self.synced.exists())
        self.assertEqual((len(self.refreshes()), self.notes()), (1, []))

    def test_not_right_after_the_save(self):
        self.save_auto()
        with mock.patch.object(pending, "_HIDE_AFTER_S", 10):
            self.assertLessEqual(pending.step(), 10)
        self.assertTrue(self.auto.exists())
        self.assertEqual(len(self.notes()), 1)

    def test_not_while_somebody_watches(self):
        self.save_auto()
        self.jf.sessions = playing(self.video)
        self.assertLessEqual(pending.step(), pending.check_s())
        self.assertTrue(self.auto.exists())
        self.jf.sessions = []
        pending.step()                                              # it may only be a restart
        self.assertTrue(self.auto.exists())
        pending.step()
        self.assertTrue(self.bak.exists())

    def test_not_while_jellyfin_does_not_answer(self):
        self.save_auto()
        with mock.patch.object(pending.inuse, "playing", return_value={"state": "unknown"}):
            pending.step()
        self.assertTrue(self.auto.exists())
        self.assertEqual(len(self.notes()), 1)

    def test_everything_still_finds_it(self):
        few = write_srt_file(self.media / "ep.en.srt", FEW)
        self.save_auto(500)
        pending.step()
        got = syncfiles.files_for(self.video, KEY)["original"]
        self.assertEqual(got.path, self.bak)
        self.assertEqual(appmod._align_source(self.video, str(self.synced), None)[0].name, self.bak.name)
        # a page that was still open asks for the old name
        r = self.client.get("/api/subtitle", params={"path": str(self.auto)})
        self.assertEqual(len(r.json()["cues"]), len(FULL), r.text)
        self.assertEqual(appmod._align_source(self.video, str(self.auto), None)[0].name, self.bak.name)
        items = self.client.get("/api/browse", params={"path": str(self.media)}).json()["videos"][0]["subtitles"]
        self.assertIn((self.bak.name, "auto", "eng|0|0"), [(i["name"], i["role"], i["key"]) for i in items])
        # saving from the hidden one works, and is no reason to do anything again
        self.assertEqual(self.save({"srt_path": str(self.bak)}, moved(900, FULL)).status_code, 200)
        self.assertEqual(self.notes(), [])
        self.assertTrue(syncfiles.is_from_auto(self.video, self.synced.name))
        self.assertTrue(few.exists())

    def test_a_save_from_another_subtitle_leaves_it(self):
        few = write_srt_file(self.media / "ep.en.srt", FEW)
        self.assertEqual(self.save({"srt_path": str(few)}, moved(100, FEW)).status_code, 200)
        self.assertEqual(self.notes(), [])
        # also when that save comes before the worker had its turn
        self.save_auto()
        self.assertEqual(self.save({"srt_path": str(few)}, moved(100, FEW)).status_code, 200)
        pending.step()
        self.assertTrue(self.auto.exists())
        self.assertEqual(self.notes(), [])

    def test_made_again_it_is_visible_until_the_next_save(self):
        self.save_auto()
        pending.step()
        newer = moved(40, FULL)
        write_srt_file(self.auto, newer)
        pending.step()
        self.assertTrue(self.auto.exists())
        self.save_auto()
        pending.step()
        self.assertFalse(self.auto.exists())
        self.assert_near(self.cues_of(self.bak), newer)

    def test_made_again_between_save_and_hiding(self):
        self.save_auto()
        write_srt_file(self.auto, moved(40, FULL))
        pending.step()
        self.assertTrue(self.auto.exists())
        self.assertFalse(self.bak.exists())

    def test_synced_removed_by_hand_keeps_auto(self):
        self.save_auto()
        self.synced.unlink()
        pending.step()
        self.assertTrue(self.auto.exists())

    def test_trouble_is_tried_again_and_a_broken_note_stops_nothing(self):
        self.save_auto()
        with mock.patch.object(syncfiles, "hide", side_effect=OSError("share")):
            pending.step()
        self.assertEqual(len(self.notes()), 1)
        (self.notes()[0].parent / "0000000000000000.json").write_text("[]")
        (self.notes()[0].parent / "ffffffffffffffff.json").write_text(json.dumps(
            {"video": "/etc/passwd", "key": "../x", "sha256": "", "created": pending.clock()}))
        pending.step()
        self.assertTrue(self.bak.exists())
        self.assertEqual(self.notes(), [])

    def test_a_full_state_folder_does_not_stop_the_save(self):
        with mock.patch.object(pending, "_hide_dir", side_effect=OSError("full")):
            self.save_auto()
        self.assertTrue(self.synced.exists())

    def test_a_hidden_one_is_not_made_again_without_asking(self):
        self.save_auto()
        pending.step()
        with mock.patch.object(appmod, "_first_audio", return_value=("eng", 60.0)):
            r = self.client.post("/api/autosub/start", json={"path": str(self.video), "place": "gpu"})
        self.assertEqual(r.status_code, 409, r.text)


if __name__ == "__main__":
    unittest.main()
