#!/usr/bin/env python3
"""notify.py: one webhook message per fault, and the unchanged convert.py message."""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import notify  # noqa: E402


class Hook:
    """A webhook that records what it receives; `status` can be set to 500."""

    def __init__(self):
        self.got, self.status = [], 200
        hook = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):  # noqa: N802
                hook.got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(hook.status)
                self.send_header("Content-Length", "0")
                self.end_headers()
        self.srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/api/webhook/secret-id"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class Notify(unittest.TestCase):
    def setUp(self):
        self.hook = Hook()
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        os.environ["HA_WEBHOOK_URL"] = self.hook.url
        notify._reported_in_memory.clear()

    def tearDown(self):
        os.environ.pop("HA_WEBHOOK_URL", None)
        self.hook.close()
        self.tmp.cleanup()

    def test_once_sends_one_message_until_cleared(self):
        self.assertTrue(notify.notify_once("align-token", "token refused", state_dir=self.state))
        self.assertFalse(notify.notify_once("align-token", "token refused", state_dir=self.state))
        self.assertEqual(len(self.hook.got), 1)
        self.assertEqual(self.hook.got[0], {"summary": "token refused", "ok": False})
        notify.clear("align-token", self.state)
        self.assertTrue(notify.notify_once("align-token", "token refused again", state_dir=self.state))
        self.assertEqual(len(self.hook.got), 2)

    def test_unwritable_state_dir_never_breaks_the_caller(self):
        """The web service in its sandbox had no writable state directory: the
        flag write raised OSError out of notify.clear() and failed every good job."""
        blocker = self.state / "file"
        blocker.write_text("")
        bad = blocker / "state"            # mkdir under a file: NotADirectoryError, an OSError
        with self.assertLogs("notify", level="ERROR"):
            self.assertTrue(notify.notify_once("k", "x", state_dir=bad))
        with self.assertLogs("notify", level="INFO"):
            self.assertFalse(notify.notify_once("k", "x", state_dir=bad))     # remembered in memory
        self.assertEqual(len(self.hook.got), 1)
        with self.assertLogs("notify", level="ERROR"):
            notify.clear("k", bad)                                            # must not raise
        with self.assertLogs("notify", level="ERROR"):
            self.assertTrue(notify.notify_once("k", "x", state_dir=bad))      # re-armed

    def test_flag_that_cannot_be_written_is_logged(self):
        ro = self.state / "ro"
        ro.mkdir()
        os.chmod(ro, 0o500)
        try:
            if os.access(ro, os.W_OK):
                self.skipTest("running as a user that ignores directory modes")
            with self.assertLogs("notify", level="ERROR"):
                self.assertTrue(notify.notify_once("k", "x", state_dir=ro))
        finally:
            os.chmod(ro, 0o700)

    def test_keys_are_independent(self):
        notify.notify_once("a", "x", state_dir=self.state)
        self.assertTrue(notify.notify_once("b", "y", state_dir=self.state))

    def test_failed_delivery_is_not_marked_as_reported(self):
        self.hook.status = 500
        self.assertFalse(notify.notify_once("k", "x", state_dir=self.state))
        self.hook.status = 200
        self.assertTrue(notify.notify_once("k", "x", state_dir=self.state))

    def test_no_webhook_configured_sends_nothing_and_marks_nothing(self):
        os.environ.pop("HA_WEBHOOK_URL")
        self.assertFalse(notify.notify_once("k", "x", state_dir=self.state))
        self.assertEqual(list(self.state.iterdir()), [])

    def test_key_cannot_escape_the_state_dir(self):
        with self.assertRaises(ValueError):
            notify.notify_once("../x", "y", state_dir=self.state)

    def test_url_is_not_logged(self):
        with self.assertLogs("notify", level="INFO") as cm:
            notify.notify_ha("x", True)
        self.assertNotIn("secret-id", "\n".join(cm.output))

    def test_command_line(self):
        env = dict(os.environ, NOTIFY_STATE_DIR=str(self.state))
        run = lambda *a: subprocess.run([sys.executable, str(ROOT / "notify.py"), *a], env=env,
                                        capture_output=True, text=True)
        self.assertEqual(run("once", "k", "hello").returncode, 0)
        run("once", "k", "hello")
        self.assertEqual(len(self.hook.got), 1)
        self.assertEqual(run("clear", "k").returncode, 0)
        self.assertEqual(run("bogus").returncode, 2)

    def test_unit_failure_message_names_the_machine_and_the_command(self):
        # a stand-in systemctl that says the unit gave up
        shim = self.state / "bin"
        shim.mkdir()
        (shim / "systemctl").write_text("#!/bin/sh\necho failed\n")
        os.chmod(shim / "systemctl", 0o755)
        env = dict(os.environ, ALIGN_LOCAL_LABEL="desktop-test", NOTIFY_STATE_DIR=str(self.state), PATH=f"{shim}:{os.environ['PATH']}")
        run = lambda *a: subprocess.run([sys.executable, str(ROOT / "notify.py"), *a], env=env,
                                        capture_output=True, text=True)
        self.assertEqual(run("failed", "--user", "subtitle-align.service").returncode, 0)
        self.assertEqual(run("failed", "--user", "subtitle-align.service").returncode, 0)     # second time: silent
        self.assertEqual(len(self.hook.got), 1)
        self.assertIn("op desktop-test", self.hook.got[0]["summary"])
        self.assertIn("journalctl --user -u subtitle-align", self.hook.got[0]["summary"])
        self.assertFalse(self.hook.got[0]["ok"])
        run("recovered", "subtitle-align.service")
        run("failed", "--user", "subtitle-align.service")
        self.assertEqual(len(self.hook.got), 2)
        run("failed", "subtitle-sync-align.service")
        self.assertIn("op desktop-test", self.hook.got[2]["summary"])
        run("failed", "subtitle-sync.service")                       # the web service itself
        self.assertEqual(len(self.hook.got), 4)
        self.assertIn("op desktop-test", self.hook.got[3]["summary"])
        self.assertIn("systemctl start subtitle-sync", self.hook.got[3]["summary"])
        self.assertEqual(run("failed", "evil.service").returncode, 2)

    def test_a_unit_that_systemd_restarts_is_not_reported(self):
        with mock.patch.object(notify.subprocess, "run") as run:
            run.return_value.stdout = "activating\n"
            self.assertFalse(notify.gave_up("subtitle-align.service", True))
            run.return_value.stdout = "failed\n"
            self.assertTrue(notify.gave_up("subtitle-align.service", True))
            self.assertEqual(run.call_args[0][0][:2], ["systemctl", "--user"])

    def test_convert_run_still_sends_its_summary(self):
        """convert.py run --apply on an empty folder: same webhook message as before the move."""
        env = dict(os.environ, ALLOWED_ROOTS=json.dumps([self.tmp.name]), CACHE_DIR=self.tmp.name)
        r = subprocess.run([sys.executable, str(ROOT / "convert.py"), "run", "--apply", self.tmp.name],
                           env=env, capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(len(self.hook.got), 1, r.stderr[-500:])
        self.assertIn("ok", self.hook.got[0])


if __name__ == "__main__":
    unittest.main()
