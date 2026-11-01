import unittest

from codex_harness.fingerprint import stable_hash


class TestFingerprint(unittest.TestCase):
    def test_nul_byte_parts_do_not_collide(self):
        """Regression guard for the exact NUL-delimiter collision found
        during the ai-collab-evaluation Phase 1A-1R audit."""
        h1 = stable_hash("a", "b\x00c")
        h2 = stable_hash("a\x00b", "c")
        self.assertNotEqual(h1, h2)

    def test_deterministic(self):
        self.assertEqual(stable_hash("x", "y"), stable_hash("x", "y"))

    def test_order_sensitive(self):
        self.assertNotEqual(stable_hash("x", "y"), stable_hash("y", "x"))


if __name__ == "__main__":
    unittest.main()
