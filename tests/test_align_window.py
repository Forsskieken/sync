"""Wide search window (beyond one model chunk) and the meta-only request."""
import json
import unittest

import httpx

import align_core
import align_worker
from align_core import Cue, Result


class FakeEngine:
    """Says "ok" only when the chunk contains `truth_s`; records the chunks."""
    def __init__(self, truth_s):
        self.truth_s, self.calls = truth_s, []

    def align(self, context, target, ws, we):
        self.calls.append((ws, we))
        if ws <= self.truth_s <= we - 1:
            return Result("ok", start_s=self.truth_s, end_s=self.truth_s + 1, conf=-0.1)
        return Result("onzeker", reason="not_found")


def cue(start_ms):
    return Cue(i=1, start=start_ms, end=start_ms + 2000, raw="hello there", text="hello there", words=["hello", "there"])


class WideWindow(unittest.TestCase):
    def test_speech_22_s_later_is_found_with_a_25_s_window(self):
        eng = FakeEngine(truth_s=122.0)
        res = align_core._align_one([cue(100_000)], cue(100_000), 0, 25.0, 3000.0, eng)
        self.assertEqual(res.status, "ok")
        self.assertEqual(len(eng.calls), 2)  # centre, then moved later

    def test_speech_22_s_earlier_is_found(self):
        eng = FakeEngine(truth_s=78.0)
        self.assertEqual(align_core._align_one([cue(100_000)], cue(100_000), 0, 25.0, 3000.0, eng).status, "ok")

    def test_found_at_centre_costs_one_call(self):
        eng = FakeEngine(truth_s=101.0)
        align_core._align_one([cue(100_000)], cue(100_000), 0, 25.0, 3000.0, eng)
        self.assertEqual(len(eng.calls), 1)

    def test_narrow_window_never_widens(self):
        eng = FakeEngine(truth_s=122.0)
        self.assertNotEqual(align_core._align_one([cue(100_000)], cue(100_000), 0, 10.0, 3000.0, eng).status, "ok")
        self.assertEqual(len(eng.calls), 1)


class MetaOnlyRequest(unittest.TestCase):
    def test_request_without_audio_is_still_multipart(self):
        # the shape align_job sends when the worker already has the audio cached
        req = httpx.Request("POST", "http://w/align",
                            files={"meta": (None, json.dumps({"job_id": "x"}), "application/json")})
        fields = align_worker.parse_multipart(req.headers["Content-Type"], req.read())
        self.assertEqual(json.loads(fields["meta"]), {"job_id": "x"})
        self.assertNotIn("audio", fields)


if __name__ == "__main__":
    unittest.main()
