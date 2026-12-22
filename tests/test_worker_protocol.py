#!/usr/bin/env python3
"""Protocol tests of align_worker: the real HTTP server, a stand-in compute child
(tests/fake_compute.py) and a stand-in ga-gate on a Unix socket. No torch, no GPU."""
import hashlib
import http.client
import json
import os
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import align_worker as aw  # noqa: E402
import gpu_claim  # noqa: E402

HERE = Path(__file__).resolve().parent
TOKEN = "t" * 40


class FakeGate:
    """ga-gate on a Unix socket. `answers` maps an endpoint to (status, body)."""

    def __init__(self, path: str):
        self.calls, self.answers = [], {}
        gate = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                gate.calls.append((self.path, body["holder"], body["job"]))
                status, resp = gate.answers.get(self.path, (200, {"ok": True, "ttl_s": 30}))
                if callable(status):
                    status, resp = status()
                raw = json.dumps(resp).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        class S(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True
        self.server = S(path, H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def endpoints(self):
        return [c[0] for c in self.calls]


class UnixConn(http.client.HTTPConnection):
    def __init__(self, path, timeout=30):
        super().__init__("localhost", timeout=timeout)
        self._p = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._p)


def multipart(meta: dict, audio: bytes = None):
    b = "XBOUNDARYX"
    parts = [f'--{b}\r\nContent-Disposition: form-data; name="meta"\r\nContent-Type: application/json\r\n\r\n'
             f'{json.dumps(meta)}\r\n'.encode()]
    if audio is not None:
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="audio"; filename="a.flac"\r\n'
                     f'Content-Type: audio/flac\r\n\r\n'.encode() + audio + b"\r\n")
    parts.append(f"--{b}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={b}"


AUDIO = b"fLaC" + os.urandom(2000)
SHA = hashlib.sha256(AUDIO).hexdigest()


def meta(job="job-1", **kw):
    m = {"job_id": job, "audio_sha256": SHA, "from_ms": 0, "window_ms": 25000,
         "cues": [{"i": 0, "start": 1000, "end": 2000, "text": "Hello."},
                  {"i": 1, "start": 3000, "end": 4000, "text": "Again."}]}
    m.update(kw)
    return m


class Base(unittest.TestCase):
    gpu = False
    token = None
    mode = "ok"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        (t / "cache").mkdir()
        self.sock = str(t / "w.sock")
        os.environ["FAKE_MODE"] = self.mode
        os.environ["FAKE_PIDFILE"] = str(t / "child.pid")
        self.gate = None
        if self.gpu:
            self.gate = FakeGate(str(t / "gate.sock"))
            os.environ["GA_GATE_SOCKET"] = str(t / "gate.sock")
        self.cfg = aw.Config(gpu=self.gpu, token=self.token, models=t, cache=t / "cache",
                             compute_cmd=[sys.executable, str(HERE / "fake_compute.py")],
                             gpu_max_s=3, cpu_max_s=3, renew_every_s=0.2, claim_timeout_s=5)
        self.state = aw.State(self.cfg)
        self.server = aw.UnixServer(aw.Handler, path=self.sock)
        aw.Handler.state = self.state
        self.server.timeout = 0.2
        self.stop = False

        def loop():
            while not self.stop:
                self.server.handle_request()
        self.th = threading.Thread(target=loop, daemon=True)
        self.th.start()

    def tearDown(self):
        self.stop = True
        self.th.join(3)
        self.server.server_close()
        os.environ.pop("GA_GATE_SOCKET", None)
        self.tmp.cleanup()

    def req(self, method, path, body=None, headers=None):
        c = UnixConn(self.sock)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data

    def align(self, m, audio=AUDIO, headers=None):
        body, ct = multipart(m, audio)
        h = {"Content-Type": ct, "Content-Length": str(len(body)), **(headers or {})}
        st, data = self.req("POST", "/align", body, h)
        lines = []
        try:
            lines = [json.loads(x) for x in data.decode().splitlines() if x.strip()]
        except ValueError:
            pass
        return st, lines


class Cpu(Base):
    def test_healthz(self):
        st, data = self.req("GET", "/healthz")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(data), {"ok": True, "device": "cpu", "busy": False, "version": aw.VERSION})

    def test_model_problem_shows_in_healthz_and_refuses_jobs(self):
        self.cfg.model_error = "model file x does not match SHA256SUMS"
        st, data = self.req("GET", "/healthz")
        self.assertEqual(st, 503)
        self.assertIn("SHA256SUMS", json.loads(data)["reason"])
        self.assertEqual(self.align(meta())[0], 503)

    def test_audio_head_then_upload_then_cached(self):
        self.assertEqual(self.req("HEAD", f"/audio/{SHA}")[0], 404)
        st, lines = self.align(meta())
        self.assertEqual(st, 200)
        self.assertEqual(self.req("HEAD", f"/audio/{SHA}")[0], 200)
        # second job without the audio uses the cache
        st, lines = self.align(meta("job-2"), audio=None)
        self.assertEqual(st, 200)
        self.assertEqual(lines[-1]["done"], True)

    def test_without_audio_and_not_cached_is_404(self):
        self.assertEqual(self.align(meta(), audio=None)[0], 404)

    def test_align_streams_one_line_per_cue_and_a_done_line(self):
        st, lines = self.align(meta())
        self.assertEqual(st, 200)
        self.assertEqual([x["i"] for x in lines[:-1]], [0, 1])
        self.assertEqual(lines[0]["spoken_start"], 6000)
        self.assertTrue(lines[-1]["done"])
        self.assertEqual(lines[-1]["processed"], 2)

    def test_todo_limits_the_cues(self):
        st, lines = self.align(meta(todo=[1]))
        self.assertEqual([x["i"] for x in lines[:-1]], [1])

    def test_device_flag_is_cpu(self):
        st, lines = self.align(meta())
        self.assertEqual(lines[-1]["device"], "cpu")

    def test_bad_meta_is_400(self):
        for name, m in {
            "unknown field": meta(extra=1),
            "bad sha": meta(audio_sha256="zz"),
            "bad job id": meta(job="../x"),
            "text too long": meta(cues=[{"i": 0, "start": 0, "end": 1, "text": "x" * 501}]),
            "float time": meta(from_ms=1.5),
            "bool time": meta(from_ms=True),
            "window too big": meta(window_ms=90000),
            "no cues": meta(cues=[]),
            "duplicate i": meta(cues=[{"i": 0, "start": 0, "end": 1, "text": "a"}] * 2),
            "todo outside": meta(todo=[7]),
        }.items():
            with self.subTest(name):
                self.assertEqual(self.align(m)[0], 400)

    def test_audio_hash_mismatch_is_400(self):
        self.assertEqual(self.align(meta(), audio=b"fLaC" + b"other")[0], 400)

    def test_not_flac_is_400(self):
        bad = b"RIFF" + b"x" * 100
        self.assertEqual(self.align(meta(audio_sha256=hashlib.sha256(bad).hexdigest()), audio=bad)[0], 400)

    def test_too_big_is_413_without_reading(self):
        st, _ = self.req("POST", "/align", b"x", {"Content-Type": "multipart/form-data; boundary=a",
                                                  "Content-Length": str(aw.MAX_BODY + 1)})
        self.assertEqual(st, 413)

    def test_second_job_gets_409(self):
        self.state.job_lock.acquire()
        try:
            st, _ = self.align(meta())
            self.assertEqual(st, 409)
        finally:
            self.state.job_lock.release()

    def test_multipart_junk_field_is_400(self):
        body = (b'--B\r\nContent-Disposition: form-data; name="evil"\r\n\r\nx\r\n--B--\r\n')
        st, _ = self.req("POST", "/align", body, {"Content-Type": "multipart/form-data; boundary=B",
                                                  "Content-Length": str(len(body))})
        self.assertEqual(st, 400)

    def test_cache_name_is_only_the_hash(self):
        self.align(meta())
        names = [p.name for p in (Path(self.tmp.name) / "cache").iterdir()]
        self.assertEqual(names, [f"{SHA}.flac"])


class CpuTimeLimit(Base):
    mode = "sleep"

    def test_time_limit_stops_the_child_and_says_so(self):
        self.cfg.cpu_max_s = 1
        st, lines = self.align(meta())
        self.assertEqual(lines[-1], {"done": False, "error": "cpu time limit", "retryable": True})
        pid = int(Path(os.environ["FAKE_PIDFILE"]).read_text())
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


class CpuCrash(Base):
    mode = "crash"

    def test_child_crash_ends_with_a_failed_line(self):
        st, lines = self.align(meta())
        self.assertEqual(st, 200)
        self.assertFalse(lines[-1]["done"])
        self.assertIn("code 2", lines[-1]["error"])


class Gpu(Base):
    gpu = True

    def test_claim_renew_release_around_the_job(self):
        st, lines = self.align(meta())
        self.assertTrue(lines[-1]["done"])
        self.assertEqual(lines[-1]["device"], "cuda")
        self.assertEqual(self.gate.endpoints()[0], "/claim")
        self.assertEqual(self.gate.endpoints()[-1], "/release")
        self.assertEqual({c[1] for c in self.gate.calls}, {"subtitle-sync"})
        self.assertEqual({c[2] for c in self.gate.calls}, {"job-1"})

    def test_busy_gate_gives_409_with_holder_and_no_job(self):
        self.gate.answers["/claim"] = (409, {"holder": "transcriber", "since": "14:02"})
        st, data = self.req("POST", "/align", *self._body())
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(data)["holder"], "transcriber")
        self.assertNotIn("/release", self.gate.endpoints())

    def test_gate_unavailable_is_503(self):
        self.gate.answers["/claim"] = (503, {"reason": "ga-llm does not stop"})
        st, data = self.req("POST", "/align", *self._body())
        self.assertEqual(st, 503)
        self.assertIn("ga-llm", json.loads(data)["reason"])

    def _body(self):
        body, ct = multipart(meta(), AUDIO)
        return body, {"Content-Type": ct, "Content-Length": str(len(body))}


class GpuSleep(Base):
    gpu = True
    mode = "sleep"

    def test_time_limit_releases_and_reports_retryable(self):
        self.cfg.gpu_max_s = 1
        st, lines = self.align(meta())
        self.assertEqual(lines[-1], {"done": False, "error": "gpu time limit", "retryable": True})
        self.assertEqual(self.gate.endpoints()[-1], "/release")
        pid = int(Path(os.environ["FAKE_PIDFILE"]).read_text())
        with self.assertRaises(ProcessLookupError):      # child is gone before the release
            os.kill(pid, 0)

    def test_lost_claim_kills_the_child_and_does_not_release(self):
        n = {"c": 0}

        def answer():
            n["c"] += 1
            return (200, {"ok": True}) if n["c"] == 1 else (409, {"holder": "transcriber"})
        self.gate.answers["/claim"] = (answer, None)
        self.cfg.gpu_max_s = 30
        st, lines = self.align(meta())
        self.assertEqual(lines[-1], {"done": False, "error": "gpu claim lost", "retryable": True})
        self.assertNotIn("/release", self.gate.endpoints())


class TcpToken(unittest.TestCase):
    def test_token_checks(self):
        with tempfile.TemporaryDirectory() as t:
            cfg = aw.Config(token=TOKEN, models=Path(t), cache=Path(t))
            state = aw.State(cfg)
            aw.Handler.state = state
            srv = aw.TcpServer(("127.0.0.1", 0), aw.Handler)
            srv.timeout = 0.2
            port = srv.server_address[1]
            stop = []
            th = threading.Thread(target=lambda: [srv.handle_request() for _ in iter(lambda: not stop, False)], daemon=True)
            th.start()

            def get(method, path, hdr=None):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                c.request(method, path, headers=hdr or {})
                r = c.getresponse()
                r.read()
                c.close()
                return r.status
            self.assertEqual(get("GET", "/healthz"), 200)                       # health needs no token
            self.assertEqual(get("HEAD", f"/audio/{SHA}"), 401)
            self.assertEqual(get("HEAD", f"/audio/{SHA}", {"Authorization": "Bearer wrong"}), 401)
            self.assertEqual(get("HEAD", f"/audio/{SHA}", {"Authorization": f"Bearer {TOKEN}"}), 404)
            stop.append(1)
            th.join(3)
            srv.server_close()


class Startup(unittest.TestCase):
    def test_token_file_must_be_private(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "tok"
            f.write_text(TOKEN)
            os.chmod(f, 0o644)
            with self.assertRaises(SystemExit):
                aw.read_token(f)
            os.chmod(f, 0o600)
            self.assertEqual(aw.read_token(f), TOKEN)

    def test_short_token_refused(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "tok"
            f.write_text("short")
            os.chmod(f, 0o600)
            with self.assertRaises(SystemExit):
                aw.read_token(f)

    def test_wildcard_bind_refused(self):
        for bind in ("0.0.0.0:8092", ":8092", "::", "127.0.0.1"):
            with self.subTest(bind), tempfile.TemporaryDirectory() as t:
                with self.assertRaises(SystemExit):
                    aw.main(["--bind", bind, "--token-file", "/nonexistent", "--models", t, "--cache-dir", t])

    def test_verify_models(self):
        with tempfile.TemporaryDirectory() as t:
            m = Path(t)
            d = m / "cohere-transcribe-2.0-nano"
            d.mkdir()
            (d / "model.safetensors").write_bytes(b"weights")
            self.assertIn("cannot read", aw.verify_models(m))   # no SHA256SUMS at all
            (m / "SHA256SUMS").write_text("")
            self.assertIn("lists no", aw.verify_models(m))      # no entry for the model
            (m / "SHA256SUMS").write_text(f"{hashlib.sha256(b'weights').hexdigest()}  ./cohere-transcribe-2.0-nano/model.safetensors\n")
            self.assertIsNone(aw.verify_models(m))
            (d / "model.safetensors").write_bytes(b"tampered")
            self.assertIn("does not match", aw.verify_models(m))
            (m / "SHA256SUMS").write_text("00" * 32 + "  ./../elsewhere/cohere-transcribe-2.0-nano/model.safetensors\n")
            self.assertIn("outside", aw.verify_models(m))


class GateClient(unittest.TestCase):
    def test_errors_map_to_exceptions(self):
        with tempfile.TemporaryDirectory() as t:
            gate = FakeGate(f"{t}/g.sock")
            os.environ["GA_GATE_SOCKET"] = f"{t}/g.sock"
            try:
                gate.answers["/claim"] = (409, {"holder": "transcriber", "since": "now"})
                with self.assertRaises(gpu_claim.GateBusy) as cm:
                    gpu_claim.claim("subtitle-sync", "j1")
                self.assertEqual(cm.exception.holder, "transcriber")
                gate.answers["/claim"] = (403, {"error": "wrong unit"})
                with self.assertRaises(gpu_claim.GateError):
                    gpu_claim.claim("subtitle-sync", "j1")
                os.environ["GA_GATE_SOCKET"] = f"{t}/missing.sock"
                with self.assertRaises(gpu_claim.GateError):
                    gpu_claim.claim("subtitle-sync", "j1")
            finally:
                os.environ.pop("GA_GATE_SOCKET", None)


if __name__ == "__main__":
    unittest.main()
