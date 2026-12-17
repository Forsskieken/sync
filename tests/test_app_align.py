#!/usr/bin/env python3
"""The align and refresh endpoints of app.py, with real workers (stand-in compute) behind them."""
import json
import os
import sys
import tempfile
import time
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
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fastapi.testclient import TestClient  # noqa: E402

import app as appmod  # noqa: E402
import align_job as aj  # noqa: E402
import player  # noqa: E402
from test_align_job import Served, make_handler, sine  # noqa: E402

CUES = [{"start": 1000 * n, "end": 1000 * n + 800, "text": f"Line number {n}."} for n in range(6)]


class Endpoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.video = MEDIA / "ep.mkv"
        sine(cls.video, 2)
        cls.client = TestClient(appmod.app)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Path(self.tmp.name)
        self.servers = []
        os.environ["FAKE_PIDFILE"] = str(self.t / "child.pid")
        mock.patch.object(aj.notify, "notify_once", return_value=True).start()
        mock.patch.object(aj.notify, "clear").start()
        appmod.ALIGN_REMOTE_URL = ""
        appmod.ALIGN_REMOTE_TOKEN_FILE = ""

    def tearDown(self):
        mock.patch.stopall()
        for s in self.servers:
            s.close()
        self.tmp.cleanup()

    def local_worker(self, mode="ok"):
        s = Served(self.t, "ct", mode)
        s.server.RequestHandlerClass = make_handler(s.state)
        self.servers.append(s)
        appmod.ALIGN_LOCAL_SOCKET = s.uds
        return s

    def start(self, **over):
        body = {"path": str(self.video), "cues": CUES, "from_ms": 0, "lang": "eng"}
        body.update(over)
        return self.client.post("/api/align/start", json=body)

    def wait(self, job, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            r = self.client.get("/api/align/job", params={"id": job}).json()
            if r["state"] in ("done", "error"):
                return r
            time.sleep(0.2)
        self.fail("job did not finish")

    # ---- input checks
    def test_path_outside_the_roots_is_403(self):
        self.assertEqual(self.start(path="/etc/passwd").status_code, 403)

    def test_only_english(self):
        r = self.start(lang="nld")
        self.assertEqual(r.status_code, 400)
        self.assertIn("Engels", r.json()["detail"])

    def test_settings_outside_their_range_are_400(self):
        for bad in ({"lead": 5000}, {"lead": "150"}, {"lead": True}, {"nope": 1}, {"cps": 3}, {"window_ms": 100},
                    {"jump_search_ms": 600001}, {"jump_search_ms": -1}, {"jump_search_ms": "300000"}):
            with self.subTest(bad):
                self.assertEqual(self.start(settings=bad).status_code, 400)

    def test_cue_limits(self):
        self.assertEqual(self.start(cues=[]).status_code, 400)
        self.assertEqual(self.start(cues=[{"start": 0, "end": 1, "text": "x" * 501}]).status_code, 400)
        self.assertEqual(self.start(cues=[{"start": -1, "end": 1, "text": "x"}]).status_code, 400)
        self.assertEqual(self.start(cues=CUES * 900).status_code, 400)

    # ---- the job
    def test_job_runs_on_local_and_gives_rows(self):
        self.local_worker()
        job = self.start().json()["job"]
        r = self.wait(job)
        self.assertEqual((r["state"], r["place"], r["place_label"], r["done"], r["total"]), ("done", "local-cpu", "this machine", 6, 6))
        self.assertEqual(len(r["rows"]), 6)
        self.assertEqual({row["state"] for row in r["rows"]}, {"verschoven"})
        self.assertNotIn("results", r)       # the raw results do not leave the server

    def test_settings_reach_the_rules(self):
        self.local_worker()
        job = self.start(settings={"lead": 0, "tail": 0}).json()["job"]
        rows = self.wait(job)["rows"]
        # the stand-in finds every cue 5 s later; with lead 0 the new start is exactly that
        self.assertEqual(rows[0]["start"], 1000 * 0 + 5000)

    def test_second_job_while_one_runs_is_409(self):
        self.local_worker("sleep")
        j1 = self.start().json()["job"]
        time.sleep(0.5)
        self.assertEqual(self.start().status_code, 409)
        self.wait(j1)

    def test_a_failed_worker_gives_error_with_the_command(self):
        self.local_worker("crash")
        r = self.wait(self.start().json()["job"])
        self.assertEqual(r["state"], "error")
        self.assertIn("journalctl -u subtitle-sync-align", r["error"])
        self.assertEqual(len(r["rows"]), 6)            # partial results stay visible
        self.assertEqual(sum(1 for x in r["rows"] if x["state"] == "wacht"), 5)

    def test_gpu_machine_unreachable_is_said_in_the_label(self):
        self.local_worker()
        tok = self.t / "token"
        tok.write_text("t" * 40)
        os.chmod(tok, 0o600)
        appmod.ALIGN_REMOTE_URL, appmod.ALIGN_REMOTE_TOKEN_FILE = "http://127.0.0.1:1", str(tok)
        t0 = time.monotonic()
        where = self.client.get("/api/align/where").json()
        self.assertLess(time.monotonic() - t0, 2.5)
        self.assertEqual(where, {"place": "local-cpu", "label": "this machine (GPU machine onbereikbaar)"})
        r = self.wait(self.start().json()["job"])
        self.assertEqual(r["place_label"], "this machine (GPU machine onbereikbaar)")

    def test_token_file_readable_by_others_is_not_used(self):
        self.local_worker()
        tok = self.t / "token"
        tok.write_text("t" * 40)
        os.chmod(tok, 0o644)
        appmod.ALIGN_REMOTE_URL, appmod.ALIGN_REMOTE_TOKEN_FILE = "http://127.0.0.1:1", str(tok)
        self.assertEqual(self.client.get("/api/align/where").json()["label"], "this machine (tokenbestand te ruim leesbaar)")

    def test_unknown_job_is_404(self):
        self.assertEqual(self.client.get("/api/align/job", params={"id": "nope"}).status_code, 404)

    # ---- refresh
    def refresh(self, **over):
        body = {"session_id": "5e55100000000001", "item_id": "aaaa1111-2222-3333-4444-555566667777",
                "saved_path": str(self.video), "kind": "mkv", "method": "auto"}
        body.update(over)
        return self.client.post("/api/player/refresh", json=body)

    def test_refresh_checks_its_input(self):
        self.assertEqual(self.refresh(saved_path="/etc/passwd").status_code, 403)
        self.assertEqual(self.refresh(session_id="../x").status_code, 400)
        self.assertEqual(self.refresh(kind="avi").status_code, 422)
        self.assertEqual(self.refresh(saved_path=str(MEDIA / "nope.srt"), kind="srt").status_code, 404)

    def test_refresh_passes_what_the_player_says(self):
        async def fake(jf, req, cfg):
            return {"ok": True, "method_used": "replay", "seen_path": req.saved_path}
        with mock.patch.object(player, "refresh", fake):
            r = self.refresh()
        self.assertEqual(r.json()["method_used"], "replay")

    def test_refresh_errors_map_to_http(self):
        async def auth(jf, req, cfg):
            raise player.PlayerError("auth", "API-sleutel mist rechten")

        async def unseen(jf, req, cfg):
            raise player.PlayerError("not_seen", "Jellyfin zag de ondertitel niet")
        with mock.patch.object(player, "refresh", auth):
            self.assertEqual(self.refresh().status_code, 502)
        with mock.patch.object(player, "refresh", unseen):
            r = self.refresh()
        self.assertEqual((r.status_code, r.json()["reason"]), (200, "not_seen"))


class PlayerReloadConfig(unittest.TestCase):
    def test_bad_values_are_ignored_with_a_warning(self):
        with mock.patch.dict(os.environ, {"PLAYER_RELOAD": json.dumps({"Android TV": "replay", "Web": "yolo"})}):
            with self.assertLogs("sync", "WARNING"):
                self.assertEqual(appmod._load_player_reload(), {"Android TV": "replay"})
        with mock.patch.dict(os.environ, {"PLAYER_RELOAD": "[1]"}):
            with self.assertLogs("sync", "WARNING"):
                self.assertEqual(appmod._load_player_reload(), {})


if __name__ == "__main__":
    unittest.main()
