#!/usr/bin/env python3
"""A SIGTERM to align_compute must take the whisper grandchild down with it BEFORE it exits
(the worker releases the GPU claim when we are gone; the grandchild holds the GPU memory)."""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent

DRIVER = r'''
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import align_compute, align_transcribe
class FakeSys:                       # run_transcription starts [sys.executable, file, "transcribe", ...]
    executable = sys.argv[2]
    path = sys.path
align_transcribe.sys = FakeSys
if sys.argv[4] == "handler":
    align_compute.exit_on_sigterm()
align_transcribe.run_transcription(Path("a"), Path("m"), "x", "cpu", 1, Path(sys.argv[3] + ".out"),
                                   Path("c"), lambda s: None)
'''


class SigtermKillsGrandchild(unittest.TestCase):
    def run_case(self, mode):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            fake = d / "fake-python"
            pidfile = d / "pid"
            fake.write_text("#!/bin/sh\necho $$ > " + str(pidfile) + "\nexec sleep 60\n")
            os.chmod(fake, 0o755)
            drv = d / "driver.py"
            drv.write_text(DRIVER)
            p = subprocess.Popen([sys.executable, str(drv), str(CODE), str(fake), str(d / "w"), mode])
            end = time.time() + 10
            while not pidfile.exists() or not pidfile.read_text().strip():
                self.assertLess(time.time(), end, "the grandchild did not start")
                time.sleep(0.05)
            time.sleep(0.3)
            gpid = int(pidfile.read_text())
            p.send_signal(signal.SIGTERM)
            p.wait(10)
            alive = Path(f"/proc/{gpid}").exists()
            if alive:
                os.kill(gpid, signal.SIGKILL)
            return alive

    def test_grandchild_is_gone_when_the_child_has_exited(self):
        self.assertFalse(self.run_case("handler"))

    def test_without_the_handler_the_grandchild_survives(self):
        # documents the bug this guards against (and proves the test can detect it)
        self.assertTrue(self.run_case("nohandler"))


if __name__ == "__main__":
    unittest.main()
