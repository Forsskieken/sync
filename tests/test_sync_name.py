import unittest
import mkv


class SyncName(unittest.TestCase):
    def test_appends_once(self):
        self.assertEqual(mkv.sync_name("English"), "English sync")
        self.assertEqual(mkv.sync_name("English sync"), "English sync")

    def test_empty(self):
        self.assertEqual(mkv.sync_name(""), "sync")
        self.assertEqual(mkv.sync_name(None), "sync")


if __name__ == "__main__":
    unittest.main()
