#!/usr/bin/env python3
"""The worker side of the global route: meta fields, progress lines, the model check before the
claim, the closing log line and its warnings, the transcript cache in the pruning."""
import hashlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import align_worker as aw  # noqa: E402
from test_worker_protocol import Base, meta  # noqa: E402


class Validate(unittest.TestCase):
    def test_defaults_keep_the_old_route(self):
        m = aw.validate_meta(meta())
        self.assertEqual((m["method"], m["refine"]), ("window", True))

    def test_method_and_refine_are_checked(self):
        self.assertEqual(aw.validate_meta(meta(method="global", refine=False))["method"], "global")
        for bad in ({"method": "both"}, {"method": None}, {"method": 1}, {"refine": "true"}, {"refine": 0}):
            with self.subTest(bad), self.assertRaises(aw.BadRequest):
                aw.validate_meta(meta(**bad))


def install_fake_models(root: Path, corrupt=False):
    """The files the global route verifies: one whisper model and the wav2vec2 weights."""
    lines = []
    for rel, data in (("faster-whisper-small.en/model.bin", b"whisper"), ("torch/hub/checkpoints/model.pt", b"wav2vec"),
                      ("faster-whisper-large-v3-turbo/model.bin", b"turbo")):
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        lines.append(f"{hashlib.sha256(data).hexdigest()}  ./{rel}")
        if corrupt and "model.pt" in rel:
            f.write_bytes(b"tampered")
    (root / "SHA256SUMS").write_text("\n".join(lines) + "\n")


class GlobalCpu(Base):
    def setUp(self):
        super().setUp()
        install_fake_models(Path(self.tmp.name))
        self.notified = mock.patch.object(aw.notify, "notify_once", return_value=True).start()
        mock.patch.object(aw.notify, "clear").start()

    def tearDown(self):
        mock.patch.stopall()
        super().tearDown()

    def test_progress_lines_come_first_then_the_cues_then_done(self):
        with self.assertLogs("subtitle-align", "INFO") as logs:
            st, lines = self.align(meta(method="global"))
        self.assertEqual(st, 200)
        kinds = ["progress" if "progress" in x else "cue" if "i" in x else "done" for x in lines]
        self.assertEqual(kinds, ["progress"] * 3 + ["cue"] * 2 + ["done"])
        self.assertEqual(lines[0], {"progress": 5.0, "total": 20.0})
        done = lines[-1]
        self.assertEqual((done["method"], done["model"], done["words"]), ("global", "small.en", 12))
        # the one closing line of the blueprint, without any subtitle text
        closing = [m for m in logs.output if "done:" in m][0]
        self.assertIn("2 cues, method global, model small.en, refine true, 12 words, 2 ok, 0 unsure, 0 not found, rtf 0.02", closing)
        self.assertNotIn("Hello", "".join(logs.output))

    def test_a_window_job_is_not_blocked_by_missing_global_models(self):
        (Path(self.tmp.name) / "SHA256SUMS").unlink()
        st, lines = self.align(meta())
        self.assertEqual((st, lines[-1]["done"]), (200, True))

    def test_a_wrong_hash_is_refused_before_anything_runs_and_reported(self):
        install_fake_models(Path(self.tmp.name), corrupt=True)
        with self.assertLogs("subtitle-align", "ERROR") as logs:
            st, data = self.req("POST", "/align", *self._body(meta(method="global")))
        self.assertEqual(st, 503)
        self.assertIn("model.pt does not match SHA256SUMS", data.decode())
        self.assertTrue(any("global route model check failed" in m for m in logs.output))
        self.notified.assert_called_once()
        self.assertEqual(self.notified.call_args[0][0], aw.MODEL_KEY)
        # without refinement the wav2vec2 weights are not needed, so the same worker still serves G0
        st, lines = self.align(meta(method="global", refine=False))
        self.assertEqual((st, lines[-1]["done"]), (200, True))

    def test_a_missing_model_directory_says_to_run_the_install(self):
        (Path(self.tmp.name) / "faster-whisper-small.en" / "model.bin").unlink()
        with self.assertLogs("subtitle-align", "ERROR"):
            st, data = self.req("POST", "/align", *self._body(meta(method="global", refine=False)))
        self.assertEqual(st, 503)
        self.assertIn("unreadable", data.decode())
        self.assertIn("install-align.sh", data.decode())

    def test_few_matched_cues_warn_that_the_subtitle_does_not_belong(self):
        os.environ["FAKE_SHARE"] = "0.083"
        try:
            with self.assertLogs("subtitle-align", "WARNING") as logs:
                self.align(meta(method="global"))
        finally:
            del os.environ["FAKE_SHARE"]
        self.assertTrue(any("transcript matches only 8% of the cues; the subtitle probably does not belong to this audio" in m
                            for m in logs.output))

    def test_a_whisper_loop_warns_with_the_time(self):
        os.environ["FAKE_LOOPS"] = "[754.2]"
        try:
            with self.assertLogs("subtitle-align", "WARNING") as logs:
                self.align(meta(method="global"))
        finally:
            del os.environ["FAKE_LOOPS"]
        self.assertTrue(any("at 12:34" in m and "not used as an anchor" in m for m in logs.output))

    def _body(self, m):
        from test_worker_protocol import AUDIO, multipart
        body, ct = multipart(m, AUDIO)
        return body, {"Content-Type": ct, "Content-Length": str(len(body))}


class GlobalGpu(Base):
    gpu = True

    def setUp(self):
        super().setUp()
        install_fake_models(Path(self.tmp.name), corrupt=True)
        mock.patch.object(aw.notify, "notify_once", return_value=True).start()
        mock.patch.object(aw.notify, "clear").start()

    def tearDown(self):
        mock.patch.stopall()
        super().tearDown()

    def test_a_broken_model_never_takes_the_gpu(self):
        from test_worker_protocol import AUDIO, multipart
        body, ct = multipart(meta(method="global"), AUDIO)
        with self.assertLogs("subtitle-align", "ERROR"):
            st, _ = self.req("POST", "/align", body, {"Content-Type": ct, "Content-Length": str(len(body))})
        self.assertEqual(st, 503)
        self.assertEqual(self.gate.calls, [])          # no claim, so ga-llm was not stopped for nothing


class GlobalTimeLimit(Base):
    gpu = True
    mode = "sleep"

    def setUp(self):
        super().setUp()
        install_fake_models(Path(self.tmp.name))
        mock.patch.object(aw.notify, "notify_once", return_value=True).start()
        mock.patch.object(aw.notify, "clear").start()

    def tearDown(self):
        mock.patch.stopall()
        super().tearDown()

    def test_the_gpu_term_ends_a_global_job_like_any_other(self):
        self.cfg.gpu_max_s = 1
        st, lines = self.align(meta(method="global"))
        self.assertEqual(lines[-1], {"done": False, "error": "gpu time limit", "retryable": True})
        self.assertEqual(self.gate.endpoints()[-1], "/release")


class Pruning(unittest.TestCase):
    def test_transcripts_are_pruned_with_the_audio_by_age(self):
        with tempfile.TemporaryDirectory() as t:
            cache = Path(t)
            keep = cache / ("a" * 64 + ".flac")
            keep.write_bytes(b"x" * 10)
            old = cache / ("b" * 64 + ".small.en.refine.words.json")
            old.write_bytes(b"y" * 100)
            os.utime(old, (time.time() - 1000, time.time() - 1000))
            with mock.patch.object(aw, "CACHE_MAX_BYTES", 50):
                aw.prune_cache(cache, keep)
            self.assertFalse(old.exists())
            self.assertTrue(keep.exists())

    def test_orphaned_part_and_whisper_files_are_removed_only_when_older_than_a_job_can_run(self):
        with tempfile.TemporaryDirectory() as t:
            cache = Path(t)
            keep = cache / ("a" * 64 + ".flac")
            keep.write_bytes(b"x")
            long_ago = time.time() - max(aw.GPU_MAX_S, aw.CPU_MAX_S) - 60
            names = {"old": [f".{'b' * 64}.123.part", f".{'b' * 64}.words.json.123.part", f".{'b' * 64}.123.whisper"],
                     "young": [f".{'c' * 64}.456.part", f".{'c' * 64}.456.whisper"]}
            for n in names["old"] + names["young"]:
                (cache / n).write_bytes(b"z")
            for n in names["old"]:
                os.utime(cache / n, (long_ago, long_ago))
            aw.prune_cache(cache, keep)
            self.assertEqual([n for n in names["old"] if (cache / n).exists()], [])
            self.assertEqual([n for n in names["young"] if not (cache / n).exists()], [])   # a running job's
            self.assertTrue(keep.exists())


if __name__ == "__main__":
    unittest.main()
