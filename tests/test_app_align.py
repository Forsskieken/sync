#!/usr/bin/env python3
"""The align and refresh endpoints of app.py, with real workers (stand-in compute) behind them."""
import json
import os
import subprocess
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

# release notes go to a throwaway folder, never to the home of whoever runs the tests
_STATE = tempfile.TemporaryDirectory()
os.environ.setdefault("NOTIFY_STATE_DIR", _STATE.name)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fastapi.testclient import TestClient  # noqa: E402

import app as appmod  # noqa: E402
import align_job as aj  # noqa: E402
import player  # noqa: E402
import subs  # noqa: E402
from test_align_job import Served, make_handler, sine  # noqa: E402

CUES = [{"start": 1000 * n, "end": 1000 * n + 800, "text": f"Line number {n}."} for n in range(6)]
# What the browser might still hold: other text and times than what is on disk.
BROWSER_CUES = [{"start": 77000, "end": 78000, "text": "Not on disk."}]


def write_srt_file(path, cues):
    path.write_text(subs.render_srt(cues), encoding="utf-8")


class Endpoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.video = MEDIA / "ep.mkv"
        sine(cls.video, 2)
        cls.srt = MEDIA / "ep.en.srt"
        cls.client = TestClient(appmod.app)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Path(self.tmp.name)
        self.servers = []
        os.environ["FAKE_PIDFILE"] = str(self.t / "child.pid")
        write_srt_file(self.srt, CUES)
        self.srt.with_name(self.srt.name + ".orig").unlink(missing_ok=True)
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
        body = {"path": str(self.video), "sub_path": str(self.srt), "from_ms": 0, "lang": "eng"}
        body.update(over)
        body = {k: v for k, v in body.items() if v is not None}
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
                    {"method": "both"}, {"method": 1}, {"refine": "yes"}, {"refine": 1},
                    {"jump_search_ms": 600001}, {"jump_search_ms": -1}, {"jump_search_ms": "300000"}):
            with self.subTest(bad):
                self.assertEqual(self.start(settings=bad).status_code, 400)

    def test_method_defaults_to_the_servers_choice_and_the_page_may_choose(self):
        with mock.patch.object(appmod, "ALIGN_METHOD", "window"):
            self.assertEqual(appmod._align_settings(None)["method"], "window")
        self.assertEqual(appmod._align_settings({"method": "global", "refine": False})["method"], "global")
        with mock.patch.object(appmod, "ALIGN_METHOD", "global"):
            self.assertEqual(appmod._align_settings(None)["method"], "global")
            self.assertEqual(appmod._align_settings({"method": "window"})["method"], "window")
        with mock.patch.dict(os.environ, {"ALIGN_METHOD": "nonsense"}):
            with self.assertLogs("sync", "WARNING"):
                self.assertEqual(appmod._load_align_method(), "window")

    def test_cue_limits(self):
        # the limits now apply to what is on disk
        write_srt_file(self.srt, [{"start": 0, "end": 1000, "text": "x"}] * 5001)
        r = self.start()
        self.assertEqual(r.status_code, 400)
        self.assertIn("1 tot 5000", r.json()["detail"])
        write_srt_file(self.srt, [{"start": 7 * 3600 * 1000, "end": 7 * 3600 * 1000 + 1000, "text": "x"}])
        self.assertEqual(self.start().status_code, 400)
        self.srt.write_text("not a subtitle")
        self.assertEqual(self.start().status_code, 400)       # no cues at all

    def test_exactly_one_subtitle_must_be_named(self):
        self.assertEqual(self.start(sub_path=None).status_code, 400)
        self.assertEqual(self.start(track_id=2).status_code, 400)
        self.assertEqual(self.start(sub_path=str(MEDIA / "nope.srt")).status_code, 404)
        self.assertEqual(self.start(sub_path=str(self.video)).status_code, 400)       # not an srt
        self.assertEqual(self.start(sub_path="/etc/passwd").status_code, 403)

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

    # ---- the original on disk (blueprint 2026-12-18, step 1)
    def test_the_cues_come_from_the_srt_not_from_the_request(self):
        self.local_worker()
        with self.assertLogs("sync", "WARNING") as logs:
            r = self.start(cues=BROWSER_CUES)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["source"], "srt")
        self.assertTrue(any("ignored" in m for m in logs.output))
        done = self.wait(r.json()["job"])
        self.assertEqual((done["total"], len(done["rows"])), (6, 6))
        self.assertEqual([c["text"] for c in done["cues"]], [c["text"] for c in CUES])

    def test_an_orig_next_to_the_srt_wins_over_the_srt(self):
        self.local_worker()
        original = [{"start": 100 * n, "end": 100 * n + 50, "text": f"Original {n}."} for n in range(3)]
        write_srt_file(self.srt.with_name(self.srt.name + ".orig"), original)
        r = self.start(cues=BROWSER_CUES)
        self.assertEqual(r.json()["source"], "orig")
        done = self.wait(r.json()["job"])
        self.assertEqual([c["text"] for c in done["cues"]], [c["text"] for c in original])
        self.assertEqual(done["total"], 3)

    def test_a_symlink_orig_to_outside_the_media_dir_is_refused(self):
        outside = Path(self.tmp.name) / "outside.srt"
        write_srt_file(outside, CUES)
        link = self.srt.with_name(self.srt.name + ".orig")
        link.symlink_to(outside)
        try:
            r = self.start()
            self.assertEqual(r.status_code, 400)
            self.assertIn(".orig", r.json()["detail"])
        finally:
            link.unlink()

    def test_a_dangling_orig_symlink_is_refused(self):
        link = self.srt.with_name(self.srt.name + ".orig")
        link.symlink_to(Path(self.tmp.name) / "gone.srt")
        try:
            self.assertEqual(self.start().status_code, 400)
        finally:
            link.unlink()

    def test_scale_is_applied_to_the_original(self):
        self.local_worker()
        r = self.start(scale=1.0427)
        done = self.wait(r.json()["job"])
        self.assertEqual(done["cues"][3]["start"], round(3000 * 1.0427))
        self.assertEqual(self.start(scale=3).status_code, 400)

    def embedded_video(self, name="emb.mkv", title="English"):
        """A real MKV with one English SubRip track holding CUES."""
        video = MEDIA / name
        srt = Path(self.tmp.name) / "in.srt"
        write_srt_file(srt, CUES)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=2",
                        "-i", str(srt), "-map", "0:a", "-map", "1:s", "-c:a", "aac", "-c:s", "srt",
                        "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", f"title={title}", str(video)], check=True)
        return video

    def test_a_track_in_the_mkv_is_the_original_when_there_is_no_orig(self):
        self.local_worker()
        video = self.embedded_video()
        tracks = appmod.mkv.identify(video)["tracks"]
        tid = next(t["id"] for t in tracks if t["type"] == "subtitles")
        r = self.start(path=str(video), sub_path=None, track_id=tid)
        self.assertEqual((r.status_code, r.json()["source"]), (200, "mkv"))
        done = self.wait(r.json()["job"])
        self.assertEqual((done["state"], done["total"]), ("done", 6))
        self.assertEqual([c["text"] for c in done["cues"]], [c["text"] for c in CUES])
        # a track that is not there is a 400, not a task that fails later
        self.assertEqual(self.start(path=str(video), sub_path=None, track_id=99).status_code, 400)

    def test_the_kept_original_of_a_track_wins_over_our_own_track(self):
        self.local_worker()
        video = self.embedded_video("emb2.mkv", title="English SYNCED")
        tid = next(t["id"] for t in appmod.mkv.identify(video)["tracks"] if t["type"] == "subtitles")
        original = [{"start": 5, "end": 900, "text": "Kept original."}]
        orig = appmod.mkv.orig_path(video, "eng")
        write_srt_file(orig, original)
        r = self.start(path=str(video), sub_path=None, track_id=tid)
        self.assertEqual(r.json()["source"], "orig")
        self.assertEqual([c["text"] for c in self.wait(r.json()["job"])["cues"]], ["Kept original."])

    def test_the_kept_original_of_an_sdh_track_is_found(self):
        self.local_worker()
        video = MEDIA / "sdh.mkv"
        srt = Path(self.tmp.name) / "in.srt"
        write_srt_file(srt, CUES)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=2",
                        "-i", str(srt), "-map", "0:a", "-map", "1:s", "-c:a", "aac", "-c:s", "srt",
                        "-metadata:s:s:0", "language=eng", "-disposition:s:0", "hearing_impaired",
                        "-metadata:s:s:0", "title=English SYNCED",
                        str(video)], check=True)
        track = next(t for t in appmod.mkv.identify(video)["tracks"] if t["type"] == "subtitles")
        self.assertTrue(track["hearing_impaired"])
        write_srt_file(appmod.mkv.track_orig_path(video, track), [{"start": 5, "end": 900, "text": "Kept SDH."}])
        r = self.start(path=str(video), sub_path=None, track_id=track["id"])
        self.assertEqual(r.json()["source"], "orig")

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
        self.assertEqual(where, {"place": "local-cpu", "label": "this machine (GPU machine onbereikbaar)", "method": "window"})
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
                "saved_path": str(self.video), "kind": "mkv", "method": "auto", "manual": True}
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


class EmbedSrt(unittest.TestCase):
    """Saving a loose srt also puts it into the MKV (2026-12-18)."""

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(appmod.app)

    def setUp(self):
        self.dir = MEDIA / "embed"
        self.dir.mkdir(exist_ok=True)
        for f in self.dir.iterdir():
            f.unlink()

    def video(self, name, with_track):
        v = self.dir / name
        cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=20"]
        if with_track:
            srt = self.dir / "seed.tmp"
            write_srt_file(srt, CUES)
            cmd += ["-f", "srt", "-i", str(srt)]
            cmd += ["-map", "0:a", "-map", "1:s", "-c:s", "srt", "-metadata:s:s:0", "language=eng"]
        subprocess.run(cmd + ["-c:a", "aac", str(v)], check=True)
        (self.dir / "seed.tmp").unlink(missing_ok=True)
        return v

    def wait(self, job):
        end = time.time() + 60
        while time.time() < end:
            j = self.client.get("/api/mkv/job", params={"id": job}).json()
            if j["state"] in ("done", "error"):
                return j
            time.sleep(0.3)
        self.fail("embedding did not finish")

    def test_two_matching_tracks_refuse_instead_of_guessing(self):
        v = self.dir / "T.mkv"
        srt = self.dir / "two.tmp"
        write_srt_file(srt, CUES)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=5",
                        "-f", "srt", "-i", str(srt), "-f", "srt", "-i", str(srt),
                        "-map", "0:a", "-map", "1:s", "-map", "2:s", "-c:a", "aac", "-c:s", "srt",
                        "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=eng", str(v)], check=True)
        loose = self.dir / "T.en.srt"
        write_srt_file(loose, CUES)
        with self.assertRaises(appmod.mkv.MkvError) as cm:
            appmod.mkv.submit_embed_srt(v, loose, self.dir.parent / "mycache")
        self.assertIn("meer dan een spoor", str(cm.exception))
        self.assertEqual(len([t for t in appmod.mkv.identify(v)["tracks"] if t["type"] == "subtitles"]), 2)

    def test_an_sdh_srt_does_not_replace_the_plain_track(self):
        v = self.video("S.mkv", True)
        loose = self.dir / "S.en.sdh.srt"
        write_srt_file(loose, CUES)
        job = appmod.mkv.submit_embed_srt(v, loose, self.dir.parent / "mycache")
        self.assertEqual(self.wait(job["id"])["state"], "done")
        self.assertEqual(len([t for t in appmod.mkv.identify(v)["tracks"] if t["type"] == "subtitles"]), 2)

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
