#!/usr/bin/env python3
"""The role of AUTO, the subtitle made from the audio: its name, when it counts as the
original, and what Save and Spraak sync do with it."""
import unittest

from sync_app import CUES, SyncApp, appmod, moved, write_srt_file
import syncfiles  # noqa: E402  (found through the path sync_app adds)

KEY = syncfiles.Key("eng", False, False)
FEW = [{"start": 500, "end": 900, "text": "Foreign one."}]
FULL = [{**c, "text": f"Heard {n}."} for n, c in enumerate(CUES)]


class Names(unittest.TestCase):
    def test_only_the_exact_name_is_auto(self):
        self.assertEqual(syncfiles.role_of("Film", "Film.AUTO.en.srt"), syncfiles.AUTO)
        for other in ("Film.en.auto.srt", "Film.auto.en.srt", "Film.en.srt", "Film.AUTO.srt"):
            self.assertEqual(syncfiles.role_of("Film", other), syncfiles.ORIGINAL, other)

    def test_auto_is_never_hidden(self):
        self.assertFalse(syncfiles.is_hidden_work_name("Film.AUTO.en.srt.bak"))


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


if __name__ == "__main__":
    unittest.main()
