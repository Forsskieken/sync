#!/usr/bin/env python3
"""A subtitle made from the audio: the words a worker sends, the cues made of them, and the
routes of app.py with real workers (stand-in compute) behind them. All text is made up."""
import json
import logging
import math
import os
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

from sync_app import SyncApp, appmod, mkv, write_srt_file
import align_job as aj  # noqa: E402  (found through the path sync_app adds)
import autosub  # noqa: E402
import syncfiles  # noqa: E402
from test_align_job import Served, make_handler  # noqa: E402
from test_worker_global import install_fake_models  # noqa: E402
from test_worker_protocol import FakeGate, TOKEN  # noqa: E402


def say(text, at=1.0, each=0.3, pause=0.0, p=0.9):
    """Words of `text` from `at` s, `each` s apart; every word after the first has its space."""
    out = []
    for n, word in enumerate(text.split()):
        start = at + n * (each + pause)
        out.append(((" " if n else "") + word, start, start + each * 0.8, p))
    return out


def texts(words):
    return [c["text"] for c in autosub.build_cues(words)[0]]


class Cues(unittest.TestCase):
    def check(self, cues):
        for c in cues:
            self.assertLessEqual(c["end"] - c["start"], 7000, c)
            self.assertLessEqual(c["text"].count("\n"), 1, c)
            for line in c["text"].split("\n"):
                self.assertLessEqual(len(line), 42, c)
        for a, b in zip(cues, cues[1:]):
            self.assertGreater(b["start"], a["start"])
            self.assertLessEqual(a["end"], b["start"] - 80, (a, b))
        if cues:
            self.assertIsNone(syncfiles.cue_problem(cues))

    def apart(self, words):
        """build_cues without joining flashes, for the rules about cues close together."""
        with mock.patch.object(autosub, "SHORT_MS", 0):
            return autosub.build_cues(words)

    def test_a_sentence_ends_a_cue_and_so_does_a_pause(self):
        self.assertEqual(texts(say("We go now. You stay here.", each=0.5)), ["We go now.", "You stay here."])
        words = say("we walk") + say("then we run", at=3.0)
        self.assertEqual(texts(words), ["we walk", "then we run"])

    def test_an_abbreviation_does_not_end_a_sentence(self):
        self.assertEqual(texts(say("I saw Mr. Lantern and Dr. Pepperpot.")), ["I saw Mr. Lantern and Dr. Pepperpot."])

    def test_a_long_sentence_is_cut_after_a_comma(self):
        words = say("The purple wagon rolled slowly down the hill towards the river, and nobody at all "
                    "could think of a way to stop it before dinner.")
        cues = autosub.build_cues(words)[0]
        self.check(cues)
        self.assertTrue(cues[0]["text"].endswith("river,"), cues)
        self.assertEqual(" ".join(c["text"] for c in cues).split(), [w.strip() for w, *_ in words])

    def test_without_a_comma_it_is_cut_before_a_conjunction(self):
        cues = autosub.build_cues(say("The purple wagon rolled slowly down the steep green hill towards "
                                      "the river and nobody at all could think of any way to stop it."))[0]
        self.check(cues)
        self.assertTrue(cues[1]["text"].startswith("and nobody"), cues)

    def test_a_line_never_ends_in_an_article(self):
        cues = autosub.build_cues(say("Somebody has clearly forgotten to water the enormous plants again today."))[0]
        self.check(cues)
        for c in cues:
            for line in c["text"].split("\n"):
                self.assertNotIn(line.split()[-1].lower(), ("a", "an", "the"), cues)

    def test_slow_speech_is_cut_at_seven_seconds(self):
        cues = autosub.build_cues(say("one two three four five six seven eight nine ten eleven twelve",
                                      each=0.9, pause=0.2))[0]
        self.check(cues)
        self.assertGreater(len(cues), 1)

    def test_margins_minimum_and_reading_time(self):
        a, = autosub.build_cues([("Go.", 10.0, 10.2, 0.9)])[0]
        self.assertEqual((a["start"], a["end"]), (9850, 10850))        # 150 ms before, at least 1 s
        b, = autosub.build_cues([(" supercalifragilistic", 10.0, 10.1, 0.9)])[0]
        self.assertEqual(b["end"] - b["start"], 20 * 1000 // 17)        # 17 characters per second

    def test_fast_change_of_speaker_keeps_80_ms_and_no_start_after_the_word(self):
        words = [("Yes.", 1.0, 1.3, 0.9), (" No.", 1.4, 1.7, 0.9), (" Why?", 1.72, 2.0, 0.9),
                 (" Who?", 2.01, 2.02, 0.9)]
        cues = self.apart(words)[0]
        self.check(cues)
        self.assertEqual(len(cues), 4)
        for c, w in zip(cues, words[:3]):
            self.assertLessEqual(c["start"], round(w[1] * 1000))

    def test_three_or_more_identical_cues_in_a_row_are_one(self):
        words = [w for n in range(5) for w in say("Row the boat.", at=1.0 + 3 * n)] + say("Stop that.", at=20.0)
        cues, told = autosub.build_cues(words)
        self.assertEqual([c["text"] for c in cues], ["Row the boat.", "Stop that."])
        self.assertEqual(told["repeated"], 4)
        self.assertEqual(len(texts(say("Hello.") + say("Hello.", at=4.0))), 2)

    def test_words_looped_thirty_times_are_dropped(self):
        words = say("A calm start.") + [(" you", 5 + n * 0.2, 5.1 + n * 0.2, 0.9) for n in range(40)]
        cues, told = autosub.build_cues(words)
        self.assertNotIn("you you", " ".join(c["text"] for c in cues))
        self.assertGreater(told["loop_words"], 30)

    def test_cues_the_model_was_unsure_of_are_dropped_and_so_is_a_lone_note(self):
        words = say("Perfectly clear.") + say("mumble grumble.", at=5.0, p=0.2) + [(" ♪", 9.0, 9.5, 0.9)]
        cues, told = autosub.build_cues(words)
        self.assertEqual([c["text"] for c in cues], ["Perfectly clear."])
        self.assertEqual((told["low_confidence"], told["no_speech"]), (1, 1))

    def test_pieces_without_a_space_belong_to_the_word_before(self):
        self.assertEqual(texts([("Twenty", 1.0, 1.2, 0.9), ("-one", 1.2, 1.4, 0.9), (" birds.", 1.5, 1.8, 0.9)]),
                         ["Twenty-one birds."])

    def test_filler_sounds_are_left_out(self):
        self.assertEqual(texts(say("Uh, we need, um, more paint.")), ["We need, more paint."])
        self.assertEqual(texts(say("We need more paint, uh.")), ["We need more paint."])
        self.assertEqual(texts(say("Um.")), [])

    def test_what_is_said_again_at_once_is_written_once(self):
        self.assertEqual(texts(say("I know, I know, I know.")), ["I know."])
        self.assertEqual(texts(say("We we should paint the fence.")), ["We should paint the fence."])
        cue = autosub.build_cues(say("Come on, come on! Stop."))[0][0]
        self.assertEqual((cue["text"].split("\n")[0], cue["start"]), ("Come on!", 850))

    def test_repeats_that_mean_something_stay(self):
        for text in ("He had had enough.", "I think that that is fine.", "Call five five nine.",
                     "Welcome to Baden Baden.", "We paint. We paint.",
                     "Well, well, well."):
            self.assertEqual(" ".join(texts(say(text))).split(), text.split())
        pause = say("Hello,") + say(" hello.", at=9.0)
        self.assertEqual(texts(pause), ["Hello,", "hello."])

    def test_a_long_sentence_is_divided_evenly_and_not_after_a_small_word(self):
        words = say("Somebody painted seventeen enormous yellow lanterns behind the old wooden theatre "
                    "last summer without asking anybody")
        cues = autosub.build_cues(words)[0]
        self.check(cues)
        sizes = [len(c["text"]) for c in cues]
        self.assertEqual(len(sizes), 2)
        self.assertLess(max(sizes) - min(sizes), 20, cues)
        cues = autosub.build_cues(say("Somebody painted seventeen enormous yellow lanterns for the old theatre "
                                      "near seventeen enormous yellow wooden windmills yesterday"))[0]
        self.check(cues)
        for c in cues[:-1]:
            self.assertNotIn(c["text"].split()[-1], autosub._LEANING)

    def test_a_flash_goes_together_with_the_next_line(self):
        cues = autosub.build_cues(say("No way. We leave at noon."))[0]
        self.check(cues)
        self.assertEqual([c["text"] for c in cues], ["No way.\nWe leave at noon."])
        # long enough on its own, or a pause between them: two cues
        self.assertEqual(len(texts(say("No way.", each=0.6) + say(" We leave.", at=2.3))), 2)

    def test_no_words_no_cues(self):
        self.assertEqual(autosub.build_cues([])[0], [])


class Words(unittest.TestCase):
    def refused(self, raw, duration=60.0):
        with self.assertRaises(autosub.BadTranscript) as e:
            autosub.check_words(raw, duration)
        return str(e.exception)

    def test_every_limit(self):
        ok = ["word", 1.0, 2.0, 0.5]
        self.assertEqual(len(autosub.check_words([ok], 60.0)), 1)
        for bad in (["x" * 65, 1, 2, 0.5], ["word", -1, 2, 0.5], ["word", 1, 66, 0.5], ["word", 2, 1, 0.5],
                    ["word", math.nan, 2, 0.5], ["word", 1, math.inf, 0.5], ["word", True, 2, 0.5],
                    ["word", 1, 2, 1.5], ["word", "1", 2, 0.5], [5, 1, 2, 0.5], ["word", 1, 2], "word"):
            with self.subTest(bad=str(bad)[:40]):
                self.refused([bad])
        self.refused("no list")
        self.refused([ok] * 200_001)
        self.refused([["a", 30.0, 31.0, 0.9], ["b", 20.0, 21.0, 0.9]])

    def test_a_message_never_holds_the_word(self):
        self.assertNotIn("zzzz", self.refused([["zzzz", 2, 1, 0.5]]))

    def test_control_characters_and_formatting_marks_go(self):
        got = autosub.check_words([[" <i>he\x00y</i>\n{\\an8}\u202e", 1, 2, 0.5], ["\x07", 2, 3, 0.5]], 60.0)
        self.assertEqual([w[0] for w in got], [" ihey/i \\an8"])

    def test_a_start_that_runs_back_a_little_is_put_right(self):
        got = autosub.check_words([["a", 3.0, 3.5, 0.9], ["b", 2.0, 2.5, 0.9]], 60.0)
        self.assertEqual((got[1][1], got[1][2]), (3.0, 3.0))


class Routes(SyncApp):
    def setUp(self):
        super().setUp()
        self.make_video()
        self.servers, self.clients = [], []
        self.auto = self.media / "ep.AUTO.en.srt"
        install_fake_models(self.d)      # the worker checks its models before a transcribe job
        patches = [mock.patch.object(autosub.notify, "notify_once", return_value=True),
                   mock.patch.object(aj.notify, "clear"),
                   mock.patch.object(appmod, "ALIGN_REMOTE_URL", ""),
                   mock.patch.object(appmod, "ALIGN_REMOTE_TOKEN_FILE", ""),
                   mock.patch.object(appmod, "ALIGN_LOCAL_SOCKET", str(self.d / "nobody.sock")),
                   mock.patch.dict(os.environ, {"FAKE_PIDFILE": str(self.d / "child.pid"),
                                                "ALIGN_REMOTE_LABEL": "GPU-doos", "ALIGN_LOCAL_LABEL": "webdoos"})]
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.told = mocks[0]

    def tearDown(self):
        self.finished()
        for s in self.servers:
            s.close()

    def serve(self, name, mode="ok", tcp=False, gpu=False):
        s = Served(self.d, name, mode, tcp=tcp, gpu=gpu)
        s.server.RequestHandlerClass = make_handler(s.state)
        self.servers.append(s)
        return s

    def cpu_worker(self, mode="ok"):
        s = self.serve("ct", mode)
        appmod.ALIGN_LOCAL_SOCKET = s.uds
        return s

    def gpu_worker(self, mode="ok", token=TOKEN, **kw):
        s = self.serve("gpu", mode, tcp=True, **kw)
        f = self.d / "token"
        f.write_text(token)
        f.chmod(0o600)
        appmod.ALIGN_REMOTE_URL, appmod.ALIGN_REMOTE_TOKEN_FILE = s.url, str(f)
        return s

    def start(self, place="gpu", **extra):
        return self.client.post("/api/autosub/start", json={"path": str(self.video), "place": place, **extra})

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

    def run_to_end(self, place="gpu", **extra):
        r = self.start(place, **extra)
        self.assertEqual(r.status_code, 200, r.text)
        return self.finished()

    def marker(self):
        return self.d / "state" / "autosub-running.json"

    # ---- a run that works
    def test_on_the_gpu_machine_the_file_is_written_and_cpu_is_not_touched(self):
        self.gpu_worker()
        with mock.patch.object(appmod, "_local_place", side_effect=AssertionError("CPU worker asked")), \
                self.assertLogs("autosub", "INFO") as logs:
            j = self.run_to_end()
        self.assertEqual((j["state"], j["place_label"], j["file"]), ("done", "GPU-doos", "ep.AUTO.en.srt"))
        cues = self.cues_of(self.auto)
        self.assertEqual(len(cues), j["cues"])
        self.assertIn("word0.", cues[0]["text"])
        out = "\n".join(logs.output)
        self.assertIn("autosub start: ep.mkv, place remote-gpu", out)
        self.assertRegex(out, r"autosub done: ep\.AUTO\.en\.srt, \d+ cues from 6 words")
        self.assertNotIn("word0", out)
        self.assertFalse(self.marker().exists())
        self.told.assert_not_called()
        self.assertEqual(syncfiles.release_state(self.video, self.auto.name), "same")   # noted as fitting this video

    def test_on_the_cpu_without_a_message_to_the_phone(self):
        self.cpu_worker()
        j = self.run_to_end("cpu")
        self.assertEqual((j["state"], j["place"]), ("done", "local-cpu"))
        self.assertTrue(self.auto.exists())
        self.told.assert_not_called()

    def test_jellyfin_not_knowing_the_file_is_said_but_is_no_failure(self):
        self.cpu_worker()
        with mock.patch.object(autosub, "refresh_jellyfin", return_value=False):
            j = self.run_to_end("cpu")
        self.assertEqual((j["state"], j["jellyfin"]), ("done", False))

    def test_the_real_refresh_survives_a_server_that_is_not_there(self):
        jf = appmod.player.Jellyfin("http://127.0.0.1:1", "k")
        with self.assertLogs("autosub", "WARNING"):
            self.assertFalse(autosub.refresh_jellyfin(jf, appmod.player.Config(), self.video, self.auto,
                                                      [{"start": 0, "end": 1000, "text": "x"}]))

    # ---- refused before anything is computed
    def test_audio_in_another_language(self):
        for tag, code in (("fre", 400), ("eng", 200), ("und", 200)):
            with self.subTest(tag):
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=12",
                                "-c:a", "aac", "-metadata:s:a:0", f"language={tag}", str(self.video)], check=True)
                self.gpu_worker() if not self.servers else None
                r = self.start(redo=True)
                self.assertEqual(r.status_code, code, r.text)
                self.finished()

    def test_an_existing_one_needs_redo(self):
        write_srt_file(self.auto)
        before = self.auto.read_bytes()
        self.gpu_worker()
        self.assertEqual(self.start().status_code, 409)
        self.assertEqual(self.start(redo="yes").status_code, 422)
        self.assertEqual(self.auto.read_bytes(), before)
        self.assertEqual(self.run_to_end(redo=True)["state"], "done")
        self.assertNotEqual(self.auto.read_bytes(), before)

    def test_bad_requests(self):
        self.assertEqual(self.start("tpu").status_code, 422)
        r = self.client.post("/api/autosub/start", json={"path": "/etc/passwd", "place": "gpu"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.client.get("/api/autosub/job", params={"path": "/etc/passwd"}).status_code, 403)
        self.assertEqual(self.client.post("/api/autosub/stop", json={"path": str(self.video)}).status_code, 409)

    def test_on_the_cpu_only_up_to_two_and_a_quarter_hours(self):
        with mock.patch.object(appmod, "_first_audio", return_value=("eng", 2.25 * 3600 + 60)):
            self.assertEqual(self.start("cpu").status_code, 400)

    def test_a_second_task_is_refused(self):
        self.gpu_worker("slow")
        self.assertEqual(self.start().status_code, 200)
        self.assertEqual(self.start(redo=True).status_code, 409)
        self.client.post("/api/autosub/stop", json={"path": str(self.video)})

    # ---- failures: never to the CPU by itself
    def gpu_fails(self, reason):
        with mock.patch.object(appmod, "_local_place", side_effect=AssertionError("CPU worker asked")), \
                self.assertLogs("autosub", "ERROR") as logs:
            j = self.run_to_end()
        self.assertEqual(j["state"], "failed", j)
        self.assertRegex(j["reason"], reason)
        self.assertIn("autosub failed: ep.mkv, place remote-gpu", logs.output[-1])
        self.assertFalse(self.auto.exists())
        self.assertFalse(self.marker().exists())
        self.told.assert_not_called()
        return j

    def test_gpu_machine_off(self):
        self.gpu_worker()
        appmod.ALIGN_REMOTE_URL = "http://127.0.0.1:1"
        self.gpu_fails("GPU-doos onbereikbaar")

    def test_no_gpu_machine_configured(self):
        self.gpu_fails("geen GPU-machine ingesteld")

    def test_gpu_busy_names_the_holder(self):
        gate = FakeGate(str(self.d / "gate.sock"))
        gate.answers["/claim"] = (409, {"holder": "transcriber", "since": "14:02"})
        with mock.patch.dict(os.environ, {"GA_GATE_SOCKET": str(self.d / "gate.sock")}):
            self.gpu_worker(gpu=True)
            self.gpu_fails("GPU bezet: transcriber")

    def test_token_refused_is_told_as_it_already_was(self):
        self.gpu_worker(token="w" * 40)
        with mock.patch.object(aj, "_tell_token_refused") as tell:
            self.gpu_fails("token geweigerd")
        tell.assert_called_once()

    def test_compute_dies_halfway(self):
        self.gpu_worker("crash")
        self.gpu_fails("exited with code 2")

    def test_words_missing(self):
        self.gpu_worker()
        with mock.patch.dict(os.environ, {"FAKE_MISCOUNT": "1"}):
            self.gpu_fails("niet alle woorden")

    def test_unusable_words(self):
        f = self.d / "words.json"
        f.write_text(json.dumps([["late", 500.0, 501.0, 0.9]]))
        self.gpu_worker()
        with mock.patch.dict(os.environ, {"FAKE_TRANSCRIPT": str(f)}):
            self.gpu_fails("onbruikbaar antwoord")

    def test_no_speech_gives_no_file(self):
        self.gpu_worker()
        with mock.patch.dict(os.environ, {"FAKE_WORDS": "0"}):
            self.gpu_fails("Geen verstaanbare Engelse spraak gevonden")

    def test_a_failed_redo_leaves_the_old_file(self):
        write_srt_file(self.auto)
        before = self.auto.read_bytes()
        self.gpu_worker("crash")
        self.assertEqual(self.run_to_end(redo=True)["state"], "failed")
        self.assertEqual(self.auto.read_bytes(), before)

    def test_a_failed_cpu_run_goes_to_the_phone(self):
        self.cpu_worker("crash")
        with self.assertLogs("autosub", "ERROR"):
            self.assertEqual(self.run_to_end("cpu")["state"], "failed")
        self.told.assert_called_once()
        key, text = self.told.call_args[0]
        self.assertEqual(key, "autosub")
        self.assertIn("Ondertitel maken van ep.mkv is mislukt", text)
        self.assertIn("Er is niets gewijzigd. Eerst: op webdoos `journalctl -u subtitle-sync -g autosub", text)

    # ---- stop and restart
    def test_stop_ends_the_run_and_the_computing_without_file_or_error(self):
        self.gpu_worker("slow")
        pidfile = self.d / "child.pid"
        self.assertEqual(self.start().status_code, 200)
        end = time.time() + 20
        while not pidfile.exists() and time.time() < end:
            time.sleep(0.05)
        with self.assertNoLogs("autosub", "ERROR"):
            self.assertEqual(self.client.post("/api/autosub/stop", json={"path": str(self.video)}).status_code, 200)
            self.assertEqual(self.finished()["state"], "stopped")
        pid = int(pidfile.read_text())
        end = time.time() + 15
        while Path(f"/proc/{pid}").exists() and time.time() < end:
            time.sleep(0.1)
        self.assertFalse(Path(f"/proc/{pid}").exists(), "the compute process still runs")
        self.assertFalse(self.auto.exists())
        self.told.assert_not_called()
        self.assertFalse(self.marker().exists())

    def test_the_note_of_a_running_job_is_private(self):
        self.gpu_worker("slow")
        self.start()
        end = time.time() + 20
        while not self.marker().exists() and time.time() < end:
            time.sleep(0.02)
        self.assertEqual(self.marker().stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.marker().read_text())["place"], "remote-gpu")
        self.client.post("/api/autosub/stop", json={"path": str(self.video)})

    def interrupted(self, place):
        self.marker().parent.mkdir(exist_ok=True)
        self.marker().write_text(json.dumps({"video": str(self.video), "place": place, "started": 1}))
        with self.assertLogs("autosub", "ERROR") as logs:
            autosub.report_interrupted()
        self.assertIn("autosub failed: ep.mkv", logs.output[0])
        self.assertFalse(self.marker().exists())

    def test_restart_during_a_cpu_run_goes_to_the_phone(self):
        self.interrupted("local-cpu")
        self.told.assert_called_once()

    def test_restart_during_a_gpu_run_is_only_logged(self):
        self.interrupted("remote-gpu")
        self.told.assert_not_called()

    def test_start_up_without_a_note_says_nothing(self):
        with self.assertNoLogs("autosub", logging.ERROR):
            autosub.report_interrupted()
        self.told.assert_not_called()

    def test_the_service_looks_for_the_note_when_it_starts(self):
        with mock.patch.object(autosub, "report_interrupted") as look, \
                mock.patch.object(appmod.pending, "start_worker"):
            with type(self.client)(appmod.app):
                pass
        look.assert_called_once()


if __name__ == "__main__":
    unittest.main()
