#!/usr/bin/env python3
"""/translate of the worker (real HTTP server, stand-in compute) and the engine with a
stand-in model. All text is made up."""
import hashlib
import json
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import align_worker as aw  # noqa: E402
import translate_engine as te  # noqa: E402
import translate_text as tt  # noqa: E402
from test_worker_protocol import Base, UnixConn  # noqa: E402


def install_translate_models(models: Path, dirs=tt.ALL_DIRS, corrupt=None):
    lines = []
    for d in dirs:
        for name in te.FILES:
            f = models / te.SUBDIR / d / name
            f.parent.mkdir(parents=True, exist_ok=True)
            data = f"{d}/{name}".encode()
            f.write_bytes(data)
            lines.append(f"{hashlib.sha256(data).hexdigest()}  ./{te.SUBDIR}/{d}/{name}")
    (models / "SHA256SUMS").write_text("\n".join(lines) + "\n")
    if corrupt:
        (models / te.SUBDIR / corrupt / "model.bin").write_bytes(b"tampered")


def body(**kw):
    m = {"job_id": "job-t", "source": "eng", "target": "nld", "names": [],
         "lines": [{"i": i, "text": f"Line {i}.", "more": False} for i in range(3)], "todo": [0, 1, 2]}
    m.update(kw)
    return m


class Route(Base):
    def setUp(self):
        super().setUp()
        install_translate_models(Path(self.tmp.name))

    def ask(self, data=None, raw=None, route="/translate"):
        c = UnixConn(self.sock)
        self.addCleanup(c.close)
        c.request("POST", route, body=raw if raw is not None else json.dumps(data or body()),
                  headers={"Content-Type": "application/json"})
        r = c.getresponse()
        return r.status, [json.loads(x) for x in r.read().decode().splitlines() if x]

    def test_translates_and_ends_with_done(self):
        status, lines = self.ask()
        self.assertEqual(status, 200)
        self.assertEqual([x["translated"] for x in lines if "translated" in x],
                         [[[0, "Zin 0."]], [[1, "Zin 1."]], [[2, "Zin 2."]]])
        self.assertTrue(lines[-1]["done"])

    def test_only_what_is_asked(self):
        _, lines = self.ask(body(todo=[2]))
        self.assertEqual([x["translated"] for x in lines if "translated" in x], [[[2, "Zin 2."]]])

    def test_bad_requests(self):
        for bad in (body(extra=1), body(source="ita"), body(target="eng", source="eng"), body(todo=[9]), body(todo=[]),
                    body(lines=[{"i": 0, "text": "x" * 501, "more": False}], todo=[0]),
                    body(lines=[{"i": 0, "text": "x", "more": False}] * 2, todo=[0]), body(names=[1]),
                    body(job_id="../x"), [1]):
            status, got = self.ask(bad)
            self.assertEqual(status, 400, got)
        self.assertEqual(self.ask(raw=b"[" * 100000)[0], 400)
        self.assertFalse(self.state.job_lock.locked())

    def test_too_large(self):
        c = UnixConn(self.sock)
        self.addCleanup(c.close)
        c.putrequest("POST", "/translate")
        c.putheader("Content-Length", str(aw.MAX_TRANSLATE_BODY + 1))
        c.endheaders()
        self.assertEqual(c.getresponse().status, 413)

    def test_missing_and_damaged_model(self):
        install_translate_models(Path(self.tmp.name), corrupt=tt.model_dirs("eng", "nld")[0])
        self.state._model_checks.clear()
        status, got = self.ask()
        self.assertEqual((status, got[0]["code"]), (503, "model_corrupt"))
        (Path(self.tmp.name) / te.SUBDIR / tt.model_dirs("eng", "nld")[0] / "model.bin").unlink()
        status, got = self.ask()
        self.assertEqual((status, got[0]["code"]), (503, "model_missing"))

    def test_a_crash_ends_with_an_error_line(self):
        os.environ["FAKE_MODE"] = "crash"
        _, lines = self.ask()
        self.assertFalse(lines[-1]["done"])

    def test_the_time_limit(self):
        os.environ["FAKE_MODE"] = "sleep"
        _, lines = self.ask()
        self.assertEqual(lines[-1]["error"], "cpu time limit")

    def test_a_client_that_leaves_stops_the_child(self):
        os.environ["FAKE_MODE"] = "sleep"
        self.cfg.cpu_max_s = 60
        c = UnixConn(self.sock)
        c.request("POST", "/translate", body=json.dumps(body()))
        r = c.getresponse()
        r.readline()
        pidfile = Path(os.environ["FAKE_PIDFILE"])
        for _ in range(100):
            if pidfile.exists() and pidfile.read_text():
                break
            time.sleep(0.05)
        pid = int(pidfile.read_text())
        r.close()
        c.close()
        for _ in range(100):
            if not self.state.job_lock.locked():
                break
            time.sleep(0.1)
        self.assertFalse(self.state.job_lock.locked())
        self.assertFalse(Path(f"/proc/{pid}").exists())

    def test_health_says_what_can_be_translated(self):
        c = UnixConn(self.sock)
        self.addCleanup(c.close)
        c.request("GET", "/healthz")
        got = json.loads(c.getresponse().read())["translate"]
        self.assertEqual(got["model"], "opus-mt")
        self.assertEqual(got["targets"], ["eng", "nld"])


class GpuHasNoTranslate(Base):
    gpu = True

    def test_404_and_no_claim(self):
        c = UnixConn(self.sock)
        self.addCleanup(c.close)
        c.request("POST", "/translate", body=json.dumps(body()))
        self.assertEqual(c.getresponse().status, 404)
        self.assertEqual(self.gate.calls, [])


class FakeModel:
    """Sentence in, sentence out, from a table; anything else as it came with "nl " in front."""

    def __init__(self, table=None):
        self.table, self.asked = table or {}, []

    def __call__(self, texts, n=1):
        self.asked.append(list(texts))
        out = []
        for t in texts:
            got = self.table.get(t, "nl " + t)
            out.append((got if isinstance(got, list) else [got])[:n])
        return out


class Engine(unittest.TestCase):
    def run_job(self, lines, table=None, names=(), todo=None, steps=1):
        models = [FakeModel(table if n == steps - 1 else None) for n in range(steps)]
        job = {"source": "eng", "target": "nld", "names": list(names),
               "lines": [{"i": i, "text": t, "more": m} for i, (t, m) in enumerate(lines)],
               "todo": todo if todo is not None else list(range(len(lines)))}
        out, seen = {}, []
        final = te.run(job, te.Chain(models), lambda m: out.update(dict(m["translated"])), seen.append)
        return out, final, models, seen

    def test_one_sentence_over_two_lines_and_two_in_one(self):
        out, final, models, _ = self.run_job([("I walk to", True), ("the shop.", False), ("Go. Now.", False)],
                                             {"I walk to the shop.": "Ik loop naar de winkel.", "Go.": "Ga.", "Now.": "Nu."})
        self.assertEqual(models[0].asked[0], ["I walk to the shop.", "Go.", "Now."])
        self.assertEqual(out[0] + " " + out[1], "Ik loop naar de winkel.")
        self.assertEqual(out[2], "Ga. Nu.")
        self.assertEqual(final["lines"], 3)

    def test_fewer_words_than_lines(self):
        out, *_ = self.run_job([("because of the", True), ("weather.", False)],
                               {"because of the weather.": "Weershalve.", "because of the": "vanwege het",
                                "weather.": "weer."})
        self.assertEqual(out, {0: "vanwege het", 1: "weer."})

    def test_a_lost_name_is_asked_again_with_a_stand_in(self):
        table = {"I saw Hope there.": "Ik zag daar hoop.", "I saw Peter there.": "Ik zag Peter daar."}
        out, final, *_ = self.run_job([("I saw Hope there.", False)], table, names=["Hope"])
        self.assertEqual(out[0], "Ik zag Hope daar.")
        self.assertEqual(final["retried"], 1)

    def test_a_doubtful_sentence_takes_the_next_best(self):
        table = {"Take 40 of them.": ["Neem er veertig.", "Neem er 40."]}
        out, final, *_ = self.run_job([("Take 40 of them.", False)], table)
        self.assertEqual(out[0], "Neem er 40.")

    def test_only_todo_units_and_by_way_of_english(self):
        out, _, models, seen = self.run_job([("A one.", False), ("B two.", False)], todo=[1], steps=2)
        self.assertEqual(out, {1: "nl nl B two."})
        self.assertEqual(seen, [1])


if __name__ == "__main__":
    unittest.main()
