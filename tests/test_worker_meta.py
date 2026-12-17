"""validate_meta for the jump-search fields, and the new counters in the final line."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import align_worker as aw  # noqa: E402
from test_worker_protocol import Base, meta  # noqa: E402


class Validate(unittest.TestCase):
    def ok(self, **kw):
        return aw.validate_meta(meta(**kw))

    def bad(self, **kw):
        with self.assertRaises(aw.BadRequest):
            aw.validate_meta(meta(**kw))

    def test_an_old_request_without_the_new_fields_works(self):
        m = self.ok()
        self.assertEqual(m["jump_search_ms"], 300_000)
        self.assertNotIn("anchors", m)

    def test_jump_search_range(self):
        self.assertEqual(self.ok(jump_search_ms=0)["jump_search_ms"], 0)
        self.assertEqual(self.ok(jump_search_ms=600_000)["jump_search_ms"], 600_000)
        for v in (-1, 900_001, 1.5, "300000", True, None):
            self.bad(jump_search_ms=v)

    def test_anchors_are_checked(self):
        self.assertEqual(self.ok(anchors=[[1000, 5000], (2000, -3000)])["anchors"], [[1000, 5000], [2000, -3000]])
        for a in ("x", [[1, 2, 3]], [[1]], [["1", 2]], [[1, 2.0]], [[-1, 0]], [[1, aw.MAX_MS + 1]],
                  [[aw.MAX_MS + 1, 0]], [{"a": 1}], [[True, 1]]):
            self.bad(anchors=a)

    def test_too_many_anchors(self):
        self.ok(anchors=[[k, 0] for k in range(aw.MAX_ANCHORS)])
        self.bad(anchors=[[k, 0] for k in range(aw.MAX_ANCHORS + 1)])

    def test_unknown_keys_are_still_refused(self):
        self.bad(jump_search=300000)
        self.bad(anchor=[[1, 2]])


class Final(Base):
    def test_the_job_file_carries_the_new_fields_and_the_final_line_stays_valid(self):
        st, lines = self.align(meta(jump_search_ms=120_000, anchors=[[1000, 5000]]))
        self.assertEqual(st, 200)
        self.assertTrue(lines[-1]["done"])


if __name__ == "__main__":
    unittest.main()
