#!/usr/bin/env python3
"""inuse.py: playing, free or unknown, from a stand-in /Sessions."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import inuse  # noqa: E402
from fake_jellyfin import FakeJellyfin, playing  # noqa: E402


class Playing(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()
        self.video = self.d / "ep.mkv"
        self.video.write_bytes(b"x")
        self.jf = FakeJellyfin()
        self.addCleanup(self.jf.close)
        env = mock.patch.dict(os.environ, self.jf.env())
        env.start()
        self.addCleanup(env.stop)

    def test_playing_and_paused_count(self):
        for paused in (False, True):
            self.jf.sessions = playing(self.video, paused=paused)
            self.assertEqual(inuse.playing(self.video)["state"], "playing")
        got = inuse.playing(self.video)
        self.assertEqual(got["device"], "TV")
        self.assertNotIn("someone", str(got))

    def test_free(self):
        for sessions in ([], [{"Id": "idle"}], playing(self.d / "other.mkv")):
            self.jf.sessions = sessions
            self.assertEqual(inuse.playing(self.video)["state"], "free")

    def test_the_key_goes_in_a_header_never_in_the_url(self):
        inuse.playing(self.video)
        method, path, headers = self.jf.requests[-1]
        self.assertEqual((method, path, headers["X-Emby-Token"]), ("GET", "/Sessions", "test-key"))

    def test_path_map_and_a_symlink_to_the_same_file(self):
        link = self.d / "link"
        link.symlink_to(self.d)
        self.jf.sessions = playing("/theirs/ep.mkv")
        with mock.patch.dict(os.environ, {"PATH_MAP": '{"/theirs": "%s"}' % link}):
            self.assertEqual(inuse.playing(self.video)["state"], "playing")

    def test_device_name_is_cleaned_and_cut(self):
        self.jf.sessions = playing(self.video, device="TV\n\x1b[31m" + "x" * 99)
        device = inuse.playing(self.video)["device"]
        self.assertEqual(len(device), 40)
        self.assertTrue(device.isprintable())

    def test_unknown(self):
        self.jf.sessions = {"not": "a list"}
        self.assertEqual(inuse.playing(self.video)["state"], "unknown")
        with mock.patch.dict(os.environ, {"JELLYFIN_URL": "http://127.0.0.1:1"}):
            got = inuse.playing(self.video)
        self.assertEqual((got["state"], got["detail"]), ("unknown", "ConnectError"))
        with mock.patch.dict(os.environ, {"JELLYFIN_API_KEY": ""}):
            self.assertEqual(inuse.playing(self.video)["state"], "unknown")


if __name__ == "__main__":
    unittest.main()
