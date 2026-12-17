"""The fake engine must be a drop-in for the driver tests that used a hand-made one."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_align_rules as tar  # noqa: E402
from fake_engine import FakeEngine  # noqa: E402


class SameDriverTestsWithFakeEngine(tar.CoreDriver):
    class Engine(FakeEngine):
        def __init__(self):
            super().__init__(lambda cue: cue.start / 1000 + 5.0)

    # Re-running the inherited tests is the point; they now use the fake engine.


class FakeEngineBasics(unittest.TestCase):
    def test_ok_only_when_the_truth_is_inside_the_window(self):
        from fake_engine import make_cues
        cues = make_cues(3)
        eng = FakeEngine(lambda c: 100.0)
        self.assertEqual(eng.align(cues, cues[0], 90, 110).status, "ok")
        self.assertEqual(eng.align(cues, cues[0], 0, 50).status, "niet_gevonden")
        self.assertEqual(eng.n, 2)


if __name__ == "__main__":
    unittest.main()
