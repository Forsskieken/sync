#!/usr/bin/env python3
"""/api/item/refresh of app.py: the checks before Jellyfin is asked anything, and the path to the item."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.TemporaryDirectory()
MEDIA = Path(_TMP.name) / "media"
MEDIA.mkdir()
os.environ["ALLOWED_ROOTS"] = json.dumps([str(MEDIA)])
os.environ["CACHE_DIR"] = str(Path(_TMP.name) / "cache")
os.environ["JELLYFIN_API_KEY"] = "test-key"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fastapi.testclient import TestClient  # noqa: E402

import app as appmod  # noqa: E402
import player  # noqa: E402


class ItemRefresh(unittest.TestCase):
    def setUp(self):
        # Another test module may have imported app first, with its own ALLOWED_ROOTS.
        p = mock.patch.object(appmod, "ALLOWED_ROOTS", [MEDIA.resolve()])
        p.start()
        self.addCleanup(p.stop)
        self.c = TestClient(appmod.app)
        self.video, self.srt = MEDIA / "ep.mkv", MEDIA / "ep.en.srt"
        self.video.write_bytes(b"x")
        self.srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n")
        self.body = {"video_path": str(self.video), "saved_path": str(self.srt), "kind": "srt", "expect": [[1000, 2000]]}

    def post(self, **kw):
        return self.c.post("/api/item/refresh", json={**self.body, **kw})

    def test_paths_outside_the_roots_are_refused(self):
        self.assertEqual(self.post(video_path="/etc/passwd").status_code, 403)
        self.assertEqual(self.post(saved_path="/etc/passwd").status_code, 403)

    def test_bad_ids_and_cue_lists_are_refused(self):
        self.assertEqual(self.post(item_id="../x").status_code, 400)
        self.assertEqual(self.post(expect=[]).status_code, 400)
        self.assertEqual(self.post(expect=[[1, 2, 3]]).status_code, 400)
        self.assertEqual(self.post(expect=[[-1, 2]]).status_code, 400)

    def test_unknown_to_jellyfin_says_so(self):
        async def none(*a, **k):
            return None
        with mock.patch.object(player, "item_id_for_video", none):
            r = self.post()
        self.assertEqual((r.status_code, r.json()["reason"]), (200, "no_item"))

    def test_item_found_by_path_is_refreshed_and_verified(self):
        async def found(*a, **k):
            return "abc123"
        async def ok(jf, req, cfg, expect):
            self.assertEqual((req.item_id, expect), ("abc123", [(1000, 2000)]))
            return {"ok": True, "verified": True, "waited_s": 1}
        with mock.patch.object(player, "item_id_for_video", found), mock.patch.object(player, "refresh_item", ok):
            self.assertTrue(self.post().json()["ok"])


if __name__ == "__main__":
    unittest.main()
