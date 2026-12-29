#!/usr/bin/env python3
"""Translating through the web service: which sources there are, the whole run with a real
worker (stand-in compute), what is kept, and the brake on Inbedden. All text is made up."""
import json
import os
import shutil
import time
import unittest
from pathlib import Path
from unittest import mock

from sync_app import CUES, SyncApp, appmod, mkv, moved, playing, write_srt_file
import align_job as aj  # noqa: E402  (found through the path sync_app adds)
import autosub  # noqa: E402
import pending  # noqa: E402
import player  # noqa: E402
import syncfiles  # noqa: E402
import translate  # noqa: E402
import translate_text as tt  # noqa: E402
from test_align_job import Served, make_handler  # noqa: E402
from test_translate_worker import install_translate_models  # noqa: E402
from test_worker_global import install_fake_models  # noqa: E402
from test_worker_protocol import FakeGate, TOKEN  # noqa: E402

NLD = [{**c, "text": c["text"].replace("Line", "Regel")} for c in CUES]


class Base(SyncApp):
    def setUp(self):
        super().setUp()
        self.servers = []
        install_fake_models(self.d)
        install_translate_models(self.d / "translate-only")
        shutil.copytree(self.d / "translate-only" / "translate", self.d / "translate")
        with open(self.d / "SHA256SUMS", "a") as f:
            f.write((self.d / "translate-only" / "SHA256SUMS").read_text())
        self.seen = self.d / "seen.jsonl"
        patches = [mock.patch.object(translate.notify, "notify_once", return_value=True),
                   mock.patch.object(translate.notify, "clear"),
                   mock.patch.object(appmod, "ALIGN_REMOTE_URL", ""),
                   mock.patch.object(appmod, "ALIGN_REMOTE_TOKEN_FILE", ""),
                   mock.patch.object(appmod, "ALIGN_LOCAL_SOCKET", str(self.d / "nobody.sock")),
                   mock.patch.object(autosub, "refresh_jellyfin", return_value=True),
                   mock.patch.object(player, "_ids", {}),
                   mock.patch.dict(os.environ, {"FAKE_PIDFILE": str(self.d / "child.pid"), "FAKE_SEEN": str(self.seen),
                                                "ALIGN_REMOTE_LABEL": "GPU-doos", "ALIGN_LOCAL_LABEL": "webdoos"})]
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.told = mocks[0]
        self.auto = self.media / "ep.AUTO.nl.srt"

    def tearDown(self):
        self.finished()
        for s in self.servers:
            s.close()

    def serve(self, name, mode="ok", tcp=False, gpu=False):
        s = Served(self.d, name, mode, tcp=tcp, gpu=gpu)
        s.server.RequestHandlerClass = make_handler(s.state)
        self.servers.append(s)
        return s

    def worker(self, mode="ok", name="ct"):
        s = self.serve(name, mode)
        appmod.ALIGN_LOCAL_SOCKET = s.uds
        return s

    def gpu_worker(self):
        self.gate = FakeGate(str(self.d / "gate.sock"))
        p = mock.patch.dict(os.environ, {"GA_GATE_SOCKET": str(self.d / "gate.sock")})
        p.start()
        self.addCleanup(p.stop)
        s = self.serve("gpu", tcp=True, gpu=True)
        f = self.d / "token"
        f.write_text(TOKEN)
        f.chmod(0o600)
        appmod.ALIGN_REMOTE_URL, appmod.ALIGN_REMOTE_TOKEN_FILE = s.url, str(f)
        return s

    def options(self, target="nld"):
        r = self.client.get("/api/translate/options", params={"path": str(self.video)})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["targets"][target]

    def labels(self, target="nld"):
        return [s["label"] for s in self.options(target)["sources"]]

    def start(self, **extra):
        return self.client.post("/api/translate/start", json={"path": str(self.video), "target": "nld", **extra})

    def job(self):
        return self.client.get("/api/autosub/job", params={"path": str(self.video)}).json()

    def finished(self, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            j = self.job()
            if j["state"] != "running" and mkv._CURRENT is None:
                return j
            time.sleep(0.05)
        self.fail("the run did not finish")

    def run_to_end(self, **extra):
        r = self.start(**extra)
        self.assertEqual(r.status_code, 200, r.text)
        return self.finished()

    def asked(self):
        return [json.loads(x) for x in self.seen.read_text().splitlines()] if self.seen.exists() else []


class Sources(Base):
    def test_forced_without_a_flag_has_too_few_lines(self):
        self.make_video()
        write_srt_file(self.media / "ep.en.srt", CUES[:3])
        got = translate.sources(self.video, 1200, "eng", [], self.d / "c", [self.media], None)
        self.assertEqual([(s.label, s.reason) for s in got[:1]], [("Engels · ondertitel", "te weinig regels")])
        self.assertEqual(translate.sources(self.video, 599, "eng", [], self.d / "c", [self.media], None)[0].reason, None)

    def test_the_order_english_then_spoken_then_the_rest_sdh_last(self):
        self.make_video(("swe", "", CUES), ("dan", "", CUES))
        write_srt_file(self.media / "ep.en.sdh.srt")
        write_srt_file(self.media / "ep.en.srt")
        tracks = mkv.identify(self.video)["tracks"]
        got = translate.sources(self.video, 12, "dan", tracks, self.d / "c", [self.media], None)
        self.assertEqual([s.label for s in got], ["Engels · ondertitel", "Engels · ondertitel, SDH", "Deens · ingebed",
                                                  "Zweeds · ingebed", "Geluid · Deens"])

    def test_picture_tracks_and_forced_tracks_are_no_source(self):
        track = {"id": 1, "type": "subtitles", "forced": False, "editable": False, "language": "eng",
                 "name": None, "hearing_impaired": False, "cues": 100}
        forced = {**track, "id": 2, "editable": True, "forced": True}
        self.make_video()
        got = translate.sources(self.video, 12, None, [track, forced], self.d / "c", [self.media], None)
        self.assertEqual([s.id for s in got], ["audio"])

    def test_no_label_and_a_wrong_label(self):
        self.make_video()
        german = [{**c, "text": "Ich weiß nicht, was du für mich noch hast."} for c in CUES]
        write_srt_file(self.media / "ep.srt", german)
        write_srt_file(self.media / "ep.sv.srt", german)
        write_srt_file(self.media / "ep.xx.srt", CUES)
        got = {s.path.name: s for s in translate.sources(self.video, 12, None, [], self.d / "c", [self.media], None)
               if s.path}
        self.assertEqual(got["ep.srt"].lang, "deu")
        self.assertEqual(got["ep.sv.srt"].lang, "deu")
        self.assertEqual((got["ep.xx.srt"].lang, got["ep.xx.srt"].reason), (None, "taal niet herkend"))

    def test_an_older_release_and_a_translation_are_never_a_source(self):
        self.make_video()
        old = write_srt_file(self.media / "ep.SYNCED.en.srt")
        syncfiles._note(self.video, old.name, "another-release")
        made = write_srt_file(self.media / "ep.AUTO.en.srt")
        syncfiles.note_made(self.video, made.name, {"how": "translation", "from": "swe"})
        got = translate.sources(self.video, 12, "eng", [], self.d / "c", [self.media], None)
        self.assertEqual([s.id for s in got], ["audio"])

    def test_options_reads_only_and_hides_the_same_language(self):
        self.make_video()
        write_srt_file(self.media / "ep.en.srt")
        before = sorted(p.name for p in self.media.iterdir())
        self.assertEqual(self.labels("nld")[0], "Engels · ondertitel")
        self.assertNotIn("Engels · ondertitel", self.labels("eng"))
        o = self.options("nld")
        self.assertEqual((o["exists"], o["auto"], o["blocked"]), (False, False, None))
        self.assertEqual(o["best"], f"srt:{self.media / 'ep.en.srt'}")
        self.assertEqual(sorted(p.name for p in self.media.iterdir()), before)

    def test_audio_says_why_not_when_the_gpu_machine_is_off(self):
        self.make_video()
        f = self.d / "token"
        f.write_text(TOKEN)
        f.chmod(0o600)
        appmod.ALIGN_REMOTE_URL, appmod.ALIGN_REMOTE_TOKEN_FILE = "http://127.0.0.1:9", str(f)
        audio = self.options()["sources"][-1]
        self.assertEqual(audio["reason"], "GPU-doos onbereikbaar")
        r = self.start(source={"audio": True})
        self.assertEqual(r.status_code, 400)
        self.assertIn("onbereikbaar", r.json()["detail"])
        self.assertIsNone(mkv._CURRENT)


class Run(Base):
    def setUp(self):
        super().setUp()
        self.make_video()
        self.srt = write_srt_file(self.media / "ep.en.srt")

    def test_a_translation_is_written_noted_and_logged_without_text(self):
        self.worker()
        with self.assertLogs("translate", "INFO") as logs:
            j = self.run_to_end()
        self.assertEqual((j["state"], j["file"], j["kind"], j["target"], j["source_label"], j["check"]),
                         ("done", "ep.AUTO.nl.srt", "translate", "nld", "Engels · ondertitel", []))
        got = self.cues_of(self.auto)
        self.assertEqual([c["text"] for c in got], [f"Zin {n}." for n in range(6)])
        self.assertEqual([c["start"] for c in got], [c["start"] for c in CUES])
        self.assertEqual(syncfiles.made_note(self.video, self.auto.name),
                         {"how": "translation", "from": "eng", "model": "opus-mt"})
        out = "\n".join(logs.output)
        self.assertIn("translate start: ep.mkv, eng -> nld, source original, place local-cpu", out.replace(aj.LOCAL, "local-cpu"))
        self.assertRegex(out, r"translate done: ep\.AUTO\.nl\.srt, 6 cues from 6 lines, 0 to check")
        self.assertNotIn("Zin", out)
        self.assertNotIn("Line", out)
        kept = list((self.d / "cache" / "translate").glob("*.json"))
        self.assertEqual([p.stat().st_mode & 0o777 for p in kept], [0o600])
        item = next(s for s in self.client.get("/api/browse", params={"path": str(self.media)}).json()["videos"][0]
                    ["subtitles"] if s["role"] == "auto")
        self.assertEqual(item["made"]["how"], "translation")

    def test_the_cast_of_jellyfin_goes_to_the_worker(self):
        self.worker()
        self.jf.items = [{"Id": "abc123", "Path": str(self.video), "People": [{"Role": "Dr. Ada Quill"}]}]
        self.run_to_end()
        self.assertEqual(self.asked()[0]["names"], ["Ada", "Quill"])

    def test_an_own_downloaded_dutch_subtitle_stays_as_it_is(self):
        self.worker()
        theirs = write_srt_file(self.media / "ep.nl.srt", NLD)
        before = theirs.read_bytes()
        self.assertTrue(self.options()["exists"])
        self.assertEqual(self.run_to_end()["state"], "done")
        self.assertEqual(theirs.read_bytes(), before)

    def test_refusals_at_the_start(self):
        self.worker()
        write_srt_file(self.auto, NLD)
        self.assertEqual(self.start().status_code, 409)
        self.assertEqual(self.start(source={"srt_path": "/etc/passwd"}, redo=True).status_code, 403)
        self.assertEqual(self.start(source={"srt_path": str(self.media / "no.srt")}, redo=True).status_code, 400)
        self.assertEqual(self.start(source={"track_id": 7, "audio": True}, redo=True).status_code, 400)
        write_srt_file(self.media / "ep.SYNCED.nl.srt", NLD)
        r = self.start(redo=True)
        self.assertEqual((r.status_code, r.json()["detail"]), (409, "Er is al een nagekeken Nederlandse ondertitel"))
        self.assertEqual(self.client.post("/api/translate/start",
                                          json={"path": str(self.video), "target": "fra"}).status_code, 422)

    def failing(self, mode=None, contains="", prepare=None):
        write_srt_file(self.auto, NLD)
        before = self.auto.read_bytes()
        if mode:
            self.worker(mode)
        if prepare:
            prepare()
        with self.assertLogs("translate", "ERROR") as logs:
            j = self.run_to_end(redo=True)
        self.assertEqual(j["state"], "failed", j)
        self.assertIn(contains, j["reason"])
        self.assertEqual(self.auto.read_bytes(), before)
        self.assertNotIn("Line", "\n".join(logs.output))
        return j

    def test_a_lost_line(self):
        self.failing("lost", "onvolledig")

    def test_a_crash(self):
        self.failing("crash", "stopte")

    def test_too_much_doubt(self):
        self.failing("doubt", "Te veel twijfel: 6 van 6")

    def test_a_line_that_was_not_asked(self):
        self.failing("extra", "onbruikbaar antwoord")

    def test_nobody_answers(self):
        self.failing(None, "webdoos")

    def test_busy(self):
        self.failing("ok", "andere taak", lambda: self.assertTrue(self.servers[0].state.job_lock.acquire()))

    def test_no_model(self):
        self.failing("ok", "niet geïnstalleerd",
                     lambda: (self.d / "translate" / tt.model_dirs("eng", "nld")[0] / "model.bin").unlink())
        self.told.assert_not_called()

    def test_a_damaged_model_tells_the_phone(self):
        self.failing("ok", "beschadigd",
                     lambda: (self.d / "translate" / tt.model_dirs("eng", "nld")[0] / "model.bin").write_bytes(b"other"))
        self.assertEqual(self.told.call_args[0][0], "translate-model")
        self.assertIn("journalctl -u subtitle-sync-align", self.told.call_args[0][1])

    def stop_halfway(self):
        os.environ["FAKE_AFTER"] = "2"
        self.addCleanup(os.environ.pop, "FAKE_AFTER", None)
        self.worker("sleep")
        self.assertEqual(self.start().status_code, 200)
        pidfile = Path(os.environ["FAKE_PIDFILE"])
        for _ in range(200):
            if pidfile.exists() and pidfile.read_text():
                break
            time.sleep(0.05)
        time.sleep(0.3)
        self.assertEqual(self.client.post("/api/autosub/stop", json={"path": str(self.video)}).status_code, 200)
        j = self.finished()
        os.environ.pop("FAKE_AFTER")
        return j

    def test_stop_writes_nothing_and_the_next_run_asks_only_the_rest(self):
        self.assertEqual(self.stop_halfway()["state"], "stopped")
        self.assertFalse(self.auto.exists())
        self.seen.unlink()
        self.worker(name="ct2")
        self.assertEqual(self.run_to_end()["state"], "done")
        self.assertEqual(self.asked()[0]["todo"], [3, 4, 5])
        self.assertEqual(len(self.cues_of(self.auto)), 6)

    def test_again_after_success_starts_over_but_other_times_need_no_worker(self):
        self.worker()
        self.run_to_end()
        self.seen.unlink()
        self.assertEqual(self.run_to_end(redo=True)["state"], "done")
        self.assertEqual(self.asked()[0]["todo"], list(range(6)))
        write_srt_file(self.srt, moved(500))
        appmod.ALIGN_LOCAL_SOCKET = str(self.d / "nobody.sock")
        self.assertEqual(self.run_to_end(redo=True)["state"], "done")
        self.assertEqual(self.cues_of(self.auto)[0]["start"], 500)

    def test_a_track_is_taken_out_and_the_next_source_when_one_turns_out_empty(self):
        self.srt.unlink()
        self.make_video(("eng", "", CUES))
        self.worker()
        j = self.run_to_end()
        self.assertEqual((j["state"], j["source_label"]), ("done", "Engels · ingebed"))

    def test_a_track_that_cannot_be_read_gives_way_to_the_next_but_a_chosen_one_does_not(self):
        self.srt.unlink()
        self.make_video(("eng", "", CUES), ("swe", "", CUES))
        self.worker()
        real = translate.mkv.extract

        def extract(video, track_id, dest):
            if track_id == 1:
                raise mkv.MkvError("kapot")
            return real(video, track_id, dest)

        with mock.patch.object(translate.mkv, "extract", side_effect=extract):
            with self.assertLogs("translate", "ERROR"):
                j = self.run_to_end(source={"track_id": 1})
            self.assertEqual((j["state"], j["source_label"]), ("failed", "Engels · ingebed"))
            self.assertEqual(self.asked(), [])
            j = self.run_to_end()
        self.assertEqual((j["state"], j["source_label"]), ("done", "Zweeds · ingebed"), j)


class Saving(Base):
    def setUp(self):
        super().setUp()
        self.make_video(("dut", "Nederlands", NLD))
        write_srt_file(self.media / "ep.en.srt")
        self.worker()
        self.assertEqual(self.run_to_end()["state"], "done")

    def test_synced_stays_a_translation_and_does_not_replace_the_track(self):
        source = {"srt_path": str(self.auto)}
        self.assertEqual(self.save(source, self.cues_of(self.auto)).status_code, 200)
        self.assertTrue(syncfiles.is_translated(self.video, "ep.SYNCED.nl.srt"))
        r = self.embed({"srt_path": str(self.media / "ep.SYNCED.nl.srt")})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["detail"],
                         "Er zit al een Nederlandse ondertitel in. De vertaling blijft als los bestand.")
        self.assertEqual(self.queue_files(), [])

    def test_the_queue_checks_it_again(self):
        self.save({"srt_path": str(self.auto)}, self.cues_of(self.auto))
        synced = self.media / "ep.SYNCED.nl.srt"
        item = pending.enqueue(self.video, "nld|0|0", synced, syncfiles.sha256_file(synced), now=True)
        with mock.patch.object(pending.mkv, "submit_embed_srt", side_effect=AssertionError("muxed")):
            pending._start(item["id"], self.video)
        got = next(i for i in pending.list_items() if i["id"] == item["id"])
        self.assertEqual(got["state"], "failed")
        self.assertIn("Er zit al een Nederlandse ondertitel in", got["error"])

    def test_saved_from_somebodys_own_file_it_is_no_translation(self):
        theirs = write_srt_file(self.media / "ep.nl.srt", NLD)
        self.save({"srt_path": str(self.auto)}, self.cues_of(self.auto))
        self.save({"srt_path": str(theirs)}, NLD)
        self.assertFalse(syncfiles.is_translated(self.video, "ep.SYNCED.nl.srt"))


class FromAudio(Base):
    def setUp(self):
        super().setUp()
        self.make_video()
        self.worker()

    def test_heard_on_the_gpu_machine_and_translated_here(self):
        self.gpu_worker()
        j = self.run_to_end()
        self.assertEqual((j["state"], j["source_label"]), ("done", "Geluid"), j)
        self.assertEqual(self.asked()[0]["source"], "deu")

    def test_the_gpu_is_busy(self):
        self.gpu_worker()
        self.gate.answers["/claim"] = (409, {"ok": False, "holder": "transcriber"})
        with self.assertLogs("translate", "ERROR"):
            j = self.run_to_end()
        self.assertEqual(j["state"], "failed")
        self.assertIn("transcriber", j["reason"])
        self.assertFalse(self.auto.exists())

    def test_a_restart_halfway_is_logged_and_sends_no_message(self):
        autosub._mark_running(self.video, aj.LOCAL, "translate")
        with mock.patch.object(autosub.notify, "notify_once") as told, self.assertLogs("autosub", "ERROR") as logs:
            autosub.report_interrupted()
        self.assertIn("translate failed: ep.mkv", logs.output[0])
        told.assert_not_called()

    def test_a_language_that_is_not_offered(self):
        with mock.patch.dict(os.environ, {"FAKE_LANGUAGE": "ita"}):
            self.gpu_worker()
            with self.assertLogs("translate", "ERROR"):
                j = self.run_to_end()
        self.assertIn("Er wordt Italiaans gesproken; dat kan ik niet vertalen.", j["reason"])
        self.assertFalse(self.auto.exists())


if __name__ == "__main__":
    unittest.main()
