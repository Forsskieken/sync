#!/usr/bin/env python3
"""align_job against real workers (align_worker + stand-in compute), on a Unix
socket for "this machine" and on 127.0.0.1 with a token for "the GPU machine"."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import align_job as aj  # noqa: E402
import align_worker as aw  # noqa: E402
from test_worker_protocol import FakeGate, HERE, TOKEN  # noqa: E402


def sine(path: Path, channels: int):
    extra = (["-af", "pan=5.1|FL=c0|FR=c0|FC=c0|LFE=c0|BL=c0|BR=c0"] if channels == 6 else ["-ac", str(channels)])
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=2", *extra,
                    "-c:a", "ac3" if channels == 6 else "aac", "-f", "matroska", str(path)], check=True)


def probe(path, field):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", f"stream={field}",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True).stdout
    return out.strip()


CUES = [{"start": 1000 * n, "end": 1000 * n + 800, "text": f"Line number {n}."} for n in range(6)]


class Served:
    """One worker, started in a thread, stopped on close()."""

    def __init__(self, tmp: Path, name: str, mode: str, tcp: bool = False, gpu: bool = False,
                 script: str = "fake_compute.py", **cfg_kw):
        (tmp / name).mkdir()
        self.cfg = aw.Config(gpu=gpu, token=TOKEN if tcp else None, models=tmp, cache=tmp / name,
                             compute_cmd=[sys.executable, str(HERE / script), "--mode", mode],
                             gpu_max_s=5, cpu_max_s=5, renew_every_s=0.3, claim_timeout_s=5, **cfg_kw)
        self.state = aw.State(self.cfg)
        aw.Handler.state = self.state
        if tcp:
            self.server = aw.TcpServer(("127.0.0.1", 0), aw.Handler)
            self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
            self.uds = None
        else:
            self.uds = str(tmp / f"{name}.sock")
            self.server = aw.UnixServer(aw.Handler, path=self.uds)
            self.url = "http://worker"
        self.server.timeout = 0.2
        self.stop = False
        self.th = threading.Thread(target=self._loop, daemon=True)
        self.th.start()

    def _loop(self):
        aw.Handler.state = self.state       # the class attribute is shared by the two servers of a test
        while not self.stop:
            self.server.handle_request()

    def place(self, name, token=None):
        return aj.Place(name, self.url, token, self.uds, read_timeout_s=20)

    def close(self):
        self.stop = True
        self.th.join(3)
        self.server.server_close()


# aw.Handler.state is one class attribute; two workers in one process would
# overwrite each other, so every server gets its own Handler subclass.
def make_handler(state):
    return type("H", (aw.Handler,), {"state": state})


class Job(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Path(self.tmp.name)
        self.src = self.t / "ep.mkv"
        sine(self.src, 2)
        self.flac = self.t / "ep.align.flac"
        self.servers = []
        self.notified = mock.patch.object(aj.notify, "notify_once", return_value=True).start()
        mock.patch.object(aj.notify, "clear").start()

    def tearDown(self):
        mock.patch.stopall()
        for s in self.servers:
            s.close()
        self.tmp.cleanup()

    def serve(self, name, mode, **kw):
        s = Served(self.t, name, mode, **kw)
        h = make_handler(s.state)
        s.server.RequestHandlerClass = h
        self.servers.append(s)
        return s

    def run_job(self, remote, local):
        job = {"id": uuid.uuid4().hex, "state": "running"}
        aj.execute(job, src=self.src, cues=CUES, from_ms=0, window_ms=25000, settings={},
                   flac=self.flac, remote=remote, local=local)
        return job

    # ---- audio
    def test_audio_stereo_downmix_and_5_1_centre_channel_are_16k_mono_flac(self):
        for ch in (2, 6):
            with self.subTest(ch):
                src = self.t / f"a{ch}.mkv"
                sine(src, ch)
                out = self.t / f"a{ch}.flac"
                sha = aj.prepare_flac(src, out)
                self.assertEqual((probe(out, "channels"), probe(out, "sample_rate"), probe(out, "codec_name")),
                                 ("1", "16000", "flac"))
                self.assertEqual(len(sha), 64)

    def test_audio_failure_names_the_file(self):
        bad = self.t / "bad.mkv"
        bad.write_text("not media")
        with self.assertRaisesRegex(RuntimeError, "bad.mkv"):
            aj.prepare_flac(bad, self.t / "bad.flac")

    # ---- places
    def test_gpu_machine_answers_everything(self):
        k = self.serve("k", "ok", tcp=True)
        c = self.serve("c", "ok")
        job = self.run_job(k.place(aj.REMOTE, TOKEN), c.place(aj.LOCAL))
        self.assertEqual((job["place"], job["place_label"], len(job["results"])), (aj.REMOTE, "GPU machine", 6))

    def test_gpu_machine_unreachable_falls_back_at_once(self):
        c = self.serve("c", "ok")
        dead = aj.Place(aj.REMOTE, "http://127.0.0.1:1", TOKEN)
        job = self.run_job(dead, c.place(aj.LOCAL))
        self.assertEqual(job["place_label"], "this machine (GPU machine onbereikbaar)")
        self.assertEqual(len(job["results"]), 6)

    def test_wrong_token_falls_back_and_tells_the_operator_once(self):
        k = self.serve("k", "ok", tcp=True)
        c = self.serve("c", "ok")
        job = self.run_job(k.place(aj.REMOTE, "w" * 40), c.place(aj.LOCAL))
        self.assertEqual(job["place_label"], "this machine (token geweigerd)")
        self.assertEqual(self.notified.call_count, 1)
        self.assertEqual(self.notified.call_args[0][0], aj.TOKEN_KEY)
        self.assertNotIn("w" * 40, str(self.notified.call_args))

    def test_gpu_busy_names_the_holder(self):
        gate = FakeGate(str(self.t / "gate.sock"))
        gate.answers["/claim"] = (409, {"holder": "transcriber", "since": "14:02"})
        with mock.patch.dict(os.environ, {"GA_GATE_SOCKET": str(self.t / "gate.sock")}):
            k = self.serve("k", "ok", tcp=True, gpu=True)
            c = self.serve("c", "ok")
            job = self.run_job(k.place(aj.REMOTE, TOKEN), c.place(aj.LOCAL))
        self.assertEqual(job["place_label"], "this machine (GPU bezet: transcriber)")
        self.assertEqual(len(job["results"]), 6)

    def test_gpu_machine_dropping_out_halfway_hands_the_rest_to_local(self):
        k = self.serve("k", "crash", tcp=True)        # one cue, then the compute process dies
        c = self.serve("c", "ok")
        job = self.run_job(k.place(aj.REMOTE, TOKEN), c.place(aj.LOCAL))
        self.assertEqual(len(job["results"]), 6)
        self.assertTrue(job["place_label"].startswith("this machine ("))
        self.assertEqual(job["finals"][aj.LOCAL]["processed"], 5)     # only the cues the GPU machine did not finish

    def test_cue_that_failed_on_the_gpu_machine_is_redone_locally(self):
        k = self.serve("k", "bad-cue", tcp=True)
        c = self.serve("c", "ok")
        job = self.run_job(k.place(aj.REMOTE, TOKEN), c.place(aj.LOCAL))
        self.assertEqual({r["status"] for r in job["results"].values()}, {"ok"})
        self.assertEqual(job["finals"][aj.LOCAL]["processed"], 1)          # only the one that failed
        self.assertIn("1 regels mislukten", job["place_label"])

    def test_labels_come_from_the_environment(self):
        c = self.serve("c", "ok")
        dead = aj.Place(aj.REMOTE, "http://127.0.0.1:1", TOKEN)
        with mock.patch.dict(os.environ, {"ALIGN_REMOTE_LABEL": "gpu-box", "ALIGN_LOCAL_LABEL": "web-box"}):
            job = self.run_job(dead, c.place(aj.LOCAL))
        self.assertEqual(job["place_label"], "web-box (gpu-box onbereikbaar)")

    def test_local_failing_too_is_an_error_naming_the_command(self):
        c = self.serve("c", "crash")
        with self.assertRaisesRegex(RuntimeError, "journalctl -u subtitle-sync-align"):
            self.run_job(None, c.place(aj.LOCAL))

    def test_no_remote_configured_uses_local(self):
        c = self.serve("c", "ok")
        job = self.run_job(None, c.place(aj.LOCAL))
        self.assertEqual((job["place"], job["place_label"]), (aj.LOCAL, "this machine"))

    def test_local_worker_missing_is_an_error(self):
        with self.assertRaisesRegex(RuntimeError, "this machine"):
            self.run_job(None, aj.Place(aj.LOCAL, "http://worker", uds=str(self.t / "none.sock")))


    # The GPU place drops out after 40 % on a subtitle that jumped; the CPU place goes
    # on with what the first one learned and does not search again.
    def test_cpu_continues_after_a_jump_without_searching(self):
        cues = [{"start": 4000 * n, "end": 4000 * n + 2500, "text": f"this line has plenty of words {n}"}
                for n in range(120)]
        truth = {"base": 5, "jumps": [[96, 180]]}           # a jump at 20 % of the cues
        with mock.patch.dict(os.environ, {"FAKE_TRUTH": json.dumps(truth)}):
            k = self.serve("k", "stop:0.4", tcp=True, script="fake_compute_core.py")
            c = self.serve("c", "ok", script="fake_compute_core.py")
            job = {"id": uuid.uuid4().hex, "state": "running"}
            aj.execute(job, src=self.src, cues=cues, from_ms=0, window_ms=25000,
                       settings={"jump_search_ms": 300000}, flac=self.flac,
                       remote=k.place(aj.REMOTE, TOKEN), local=c.place(aj.LOCAL))
        self.assertEqual(len(job["results"]), 120)
        self.assertTrue(job["place_label"].startswith("this machine ("))
        local = job["finals"][aj.LOCAL]
        self.assertEqual(local["jump_searches"], 0)
        self.assertLess(local["processed"], 120)
        for n, r in job["results"].items():
            self.assertEqual(r["status"], "ok", n)
            want = cues[n]["start"] + 5000 + (180000 if cues[n]["start"] >= 96000 else 0)
            self.assertAlmostEqual(r["spoken_start"], want, delta=100, msg=f"cue {n}")

    def test_anchors_are_thinned_and_only_good_cues(self):
        cues = [{"start": 1000 * n, "end": 1000 * n + 500, "text": "x"} for n in range(5000)]
        res = {n: {"status": "ok", "spoken_start": 1000 * n + 500} for n in range(5000)}
        res[3] = {"status": "onzeker", "spoken_start": None}
        got = aj._anchors(cues, res)
        self.assertLessEqual(len(got), aj.MAX_ANCHORS)
        self.assertTrue(all(o == 500 for _, o in got))
        self.assertEqual(got, sorted(got))

    def test_the_job_describes_the_shape_and_logs_it(self):
        cues = [{"start": 4000 * n, "end": 4000 * n + 2500, "text": f"this line has plenty of words {n}"}
                for n in range(600)]
        truth = {"base": 0.4, "ratio": 25 / 23.976}
        with mock.patch.dict(os.environ, {"FAKE_TRUTH": json.dumps(truth)}):
            c = self.serve("c", "ok", script="fake_compute_core.py")
            job = {"id": uuid.uuid4().hex, "state": "running"}
            with self.assertLogs("align", "INFO") as logs:
                aj.execute(job, src=self.src, cues=cues, from_ms=0, window_ms=25000,
                           settings={}, flac=self.flac, remote=None, local=c.place(aj.LOCAL))
        shape = job["shape"]
        self.assertEqual((shape["fps_from"], shape["fps_to"]), (25, 23.976))
        line = next(m for m in logs.output if "shape:" in m)
        self.assertIn("1 segments", line)
        self.assertIn("fps 25 -> 23.976 suggested", line)

    def test_a_subtitle_that_does_not_fit_logs_one_plain_line(self):
        cues = [{"start": 4000 * n, "end": 4000 * n + 2500, "text": f"this line has plenty of words {n}"}
                for n in range(600)]
        import random
        rnd = random.Random(5)
        real = aj.align_shape.shape_of
        # what a subtitle of another episode gives: the good cues sit at offsets all over the place
        noisy = lambda pts, prefer_to=None: real([(x, int(rnd.uniform(-90, 90) * 1000)) for x, _ in pts])  # noqa: E731
        with mock.patch.dict(os.environ, {"FAKE_TRUTH": json.dumps({"base": 0})}):
            c = self.serve("c", "ok", script="fake_compute_core.py")
            job = {"id": uuid.uuid4().hex, "state": "running"}
            with mock.patch.object(aj.align_shape, "shape_of", side_effect=noisy), self.assertLogs("align", "INFO") as logs:
                aj.execute(job, src=self.src, cues=cues, from_ms=0, window_ms=25000,
                           settings={}, flac=self.flac, remote=None, local=c.place(aj.LOCAL))
        self.assertTrue(any("do not form consistent stretches" in m for m in logs.output))
        self.assertFalse(any("jumps at" in m for m in logs.output))

    def test_a_clean_run_says_no_conversion(self):
        cues = [{"start": 4000 * n, "end": 4000 * n + 2500, "text": f"this line has plenty of words {n}"}
                for n in range(600)]
        with mock.patch.dict(os.environ, {"FAKE_TRUTH": json.dumps({"base": 5})}):
            c = self.serve("c", "ok", script="fake_compute_core.py")
            job = {"id": uuid.uuid4().hex, "state": "running"}
            with self.assertLogs("align", "INFO") as logs:
                aj.execute(job, src=self.src, cues=cues, from_ms=0, window_ms=25000,
                           settings={}, flac=self.flac, remote=None, local=c.place(aj.LOCAL))
        self.assertTrue(any("no conversion" in m for m in logs.output))
        self.assertIsNone(job["shape"]["fps_from"])



class GlobalJobs(unittest.TestCase):
    """The web service's side of the global route (blueprint 2026-12-18)."""
    serve = Job.serve
    tearDown = Job.tearDown

    def setUp(self):
        Job.setUp(self)
        from test_worker_global import install_fake_models    # the files the worker verifies for a global job
        install_fake_models(self.t)

    def run_job(self, remote, local, settings=None):
        job = {"id": uuid.uuid4().hex, "state": "running"}
        aj.execute(job, src=self.src, cues=CUES, from_ms=0, window_ms=25000, settings={"method": "global"} if settings is None else settings,
                   flac=self.flac, remote=remote, local=local)
        return job

    def test_the_gpu_machine_does_the_global_route_and_progress_reaches_the_job(self):
        k = self.serve("k", "ok", tcp=True)
        c = self.serve("c", "ok")
        job = self.run_job(k.place(aj.REMOTE, TOKEN), c.place(aj.LOCAL))
        self.assertEqual((job["place"], len(job["results"])), (aj.REMOTE, 6))
        self.assertEqual(job["finals"][aj.REMOTE]["method"], "global")
        self.assertTrue(job["global_progress"])
        self.assertEqual(job["phase"], "hele aflevering wordt uitgeschreven")
        self.assertEqual(job["method_used"], "global")

    def test_a_global_job_that_does_not_finish_on_the_gpu_continues_with_the_window_route_locally(self):
        k = self.serve("k", "crash", tcp=True)       # dies in the middle of its transcription
        c = self.serve("c", "ok")
        with self.assertLogs("align", "WARNING") as logs:
            job = self.run_job(k.place(aj.REMOTE, TOKEN), c.place(aj.LOCAL))
        self.assertTrue(any("global route did not finish on gpu; local cpu takes over with the window method" in m
                            for m in logs.output))
        self.assertEqual(job["method_used"], "window")
        self.assertNotIn("method", job["finals"][aj.LOCAL])          # the local worker got the old kind of job
        self.assertEqual(len(job["results"]), 6)
        self.assertTrue(job["place_label"].startswith("this machine ("))

    def test_when_the_gpu_machine_is_not_there_at_all_the_local_worker_does_the_window_route(self):
        c = self.serve("c", "ok")
        dead = aj.Place(aj.REMOTE, "http://127.0.0.1:1", TOKEN)
        job = self.run_job(dead, c.place(aj.LOCAL))
        self.assertNotEqual(job["finals"][aj.LOCAL].get("method"), "global")
        self.assertEqual(job["method_used"], "window")

    def test_the_window_route_sends_no_method_field(self):
        sent = {}
        orig = aj.stream_align

        def spy(place, meta, flac, on_result, on_progress=None):
            sent.update(meta)
            return orig(place, meta, flac, on_result, on_progress)
        c = self.serve("c", "ok")
        with mock.patch.object(aj, "stream_align", spy):
            self.run_job(None, c.place(aj.LOCAL), settings={})
        self.assertNotIn("method", sent)
        self.assertNotIn("refine", sent)

    def test_a_long_cue_text_is_cut_for_the_worker_only(self):
        c = self.serve("c", "ok")
        long_cues = [{"start": 0, "end": 1000, "text": "x" * 800}]
        job = {"id": uuid.uuid4().hex, "state": "running"}
        aj.execute(job, src=self.src, cues=long_cues, from_ms=0, window_ms=25000, settings={}, flac=self.flac,
                   remote=None, local=c.place(aj.LOCAL))
        self.assertEqual(len(job["results"]), 1)

if __name__ == "__main__":
    unittest.main()
