#!/usr/bin/env python3
"""`method: transcribe`: the meta fields, the model check before the claim, the words coming
back in pieces, a client that leaves, and the cache shared with the global route."""
import argparse
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import align_compute  # noqa: E402
import align_transcribe  # noqa: E402
import align_worker as aw  # noqa: E402
from test_worker_global import install_fake_models  # noqa: E402
from test_worker_protocol import AUDIO, SHA, Base, UnixConn, multipart  # noqa: E402


def meta(**kw):
    return {"job_id": "job-t", "audio_sha256": SHA, "method": "transcribe", **kw}


def body_of(m):
    body, ct = multipart(m, AUDIO)
    return body, {"Content-Type": ct, "Content-Length": str(len(body))}


class Validate(unittest.TestCase):
    def test_only_its_four_fields(self):
        self.assertEqual(aw.validate_meta(meta()), {**meta(), "refine": True})
        self.assertFalse(aw.validate_meta(meta(refine=False))["refine"])
        for extra in ({"cues": []}, {"from_ms": 0}, {"window_ms": 25000}, {"todo": []}, {"nonsense": 1},
                      {"refine": "yes"}, {"audio_sha256": "x"}, {"job_id": "../x"}):
            with self.subTest(extra), self.assertRaises(aw.BadRequest):
                aw.validate_meta(meta(**extra))


class Transcribe(Base):
    gpu = True

    def setUp(self):
        super().setUp()
        install_fake_models(Path(self.tmp.name))
        mock.patch.object(aw.notify, "notify_once", return_value=True).start()
        mock.patch.object(aw.notify, "clear").start()
        self.env = mock.patch.dict(os.environ, {})
        self.env.start()

    def tearDown(self):
        mock.patch.stopall()
        super().tearDown()

    def test_an_extra_field_is_a_400_without_a_claim(self):
        st, data = self.req("POST", "/align", *body_of(meta(window_ms=25000)))
        self.assertEqual(st, 400)
        self.assertIn("window_ms", data.decode())
        self.assertEqual(self.gate.calls, [])

    def test_a_broken_model_is_a_503_without_a_claim(self):
        install_fake_models(Path(self.tmp.name), corrupt=True)
        with self.assertLogs("subtitle-align", "ERROR"):
            st, _ = self.req("POST", "/align", *body_of(meta()))
        self.assertEqual((st, self.gate.calls), (503, []))

    def test_more_than_a_thousand_words_come_in_pieces_and_no_text_is_logged(self):
        os.environ["FAKE_WORDS"] = "2500"
        with self.assertLogs("subtitle-align", "INFO") as logs:
            st, lines = self.align(meta())
        self.assertEqual(st, 200)
        self.assertEqual([len(x["transcript"]) for x in lines if "transcript" in x], [1000, 1000, 500])
        self.assertEqual((lines[-1]["done"], lines[-1]["words"]), (True, 2500))
        text = "\n".join(logs.output)
        self.assertIn("method transcribe", text)
        self.assertIn("2500 words", text)
        self.assertNotIn("word1", text)
        self.assertEqual(self.gate.endpoints()[-1], "/release")

    def test_a_failure_does_not_promise_the_cpu(self):
        os.environ["FAKE_MODE"] = "crash"
        with self.assertLogs("subtitle-align", "ERROR") as logs:
            st, lines = self.align(meta())
        self.assertFalse(lines[-1]["done"])
        self.assertNotIn("CPU worker takes over", "\n".join(logs.output))

    def test_a_client_that_leaves_stops_the_computing_and_returns_the_claim(self):
        # the child writes far more than the socket holds, so the worker notices the closed one
        os.environ["FAKE_WORDS"] = "200000"
        conn = UnixConn(self.sock)
        body, headers = body_of(meta())
        conn.request("POST", "/align", body, headers)
        resp = conn.getresponse()
        resp.readline()
        with self.assertLogs("subtitle-align", "WARNING") as logs:
            resp.close()
            conn.close()
            end = time.time() + 20
            while time.time() < end and not (self.gate.endpoints()[-1:] == ["/release"]
                                             and not self.state.job_lock.locked()):
                time.sleep(0.05)
        self.assertEqual(self.gate.endpoints()[-1], "/release")
        self.assertTrue(any("client went away" in m for m in logs.output))


class Compute(unittest.TestCase):
    """The real align_compute functions; only the transcription itself is replaced."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.audio = Path(t.name) / (hashlib.sha256(b"x").hexdigest() + ".flac")
        self.args = argparse.Namespace(device="cpu", models=t.name, audio=str(self.audio), threads=1)
        self.words = [(f" w{n}", n * 1.0, n * 1.0 + 0.5, 0.8) for n in range(1500)]

    def run_one(self, fn, m):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(fn(self.args, m, [], 1500.0), 0)
        return [json.loads(x) for x in buf.getvalue().splitlines()]

    def test_a_run_after_global_takes_the_words_from_the_cache(self):
        cues = [{"i": 0, "start": 0, "end": 1000, "text": "w0 w1 w2"}]
        with mock.patch.object(align_transcribe, "run_transcription", return_value=(self.words, 0.0)) as heard:
            first = self.run_one(align_compute.run_global, {"method": "global", "refine": False, "cues": cues})
            second = self.run_one(align_compute.run_transcribe, {"method": "transcribe", "refine": False})
        self.assertEqual(heard.call_count, 1)
        self.assertFalse(first[-1]["cached"])
        self.assertEqual((second[-1]["cached"], second[-1]["words"], second[-1]["method"]), (True, 1500, "transcribe"))
        got = [w for x in second if "transcript" in x for w in x["transcript"]]
        self.assertEqual([len(x["transcript"]) for x in second if "transcript" in x], [1000, 500])
        self.assertEqual(got[1], [" w1", 1.0, 1.5, 0.8])


if __name__ == "__main__":
    unittest.main()
