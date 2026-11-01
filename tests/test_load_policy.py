import unittest

from codex_harness.exceptions import PolicySchemaError
from codex_harness.policy import load_policy

from tests.helpers import POLICY_FIXTURES_DIR


class TestLoadPolicy(unittest.TestCase):
    def test_valid_policy_loads(self):
        policy = load_policy(POLICY_FIXTURES_DIR / "valid.json")
        self.assertEqual(policy.policy_id, "fixture-valid-policy")
        self.assertEqual(policy.max_codex_calls, 2)
        self.assertIsInstance(policy.allowed_relative_paths, tuple)

    def test_missing_top_level_key_rejected(self):
        with self.assertRaises(PolicySchemaError):
            load_policy(POLICY_FIXTURES_DIR / "missing_key.json")

    def test_wrong_type_rejected(self):
        """max_codex_calls as a JSON string "2" instead of an integer
        must be rejected at the schema layer, not silently coerced."""
        with self.assertRaises(PolicySchemaError):
            load_policy(POLICY_FIXTURES_DIR / "wrong_type.json")

    def test_empty_allowlist_entry_rejected_at_validation(self):
        with self.assertRaises(Exception):
            load_policy(POLICY_FIXTURES_DIR / "empty_allowlist_entry.json")

    def test_two_policies_with_same_id_but_different_content_have_different_hashes(self):
        """This is the input to the tamper-detection test in
        test_storage.py -- confirming the two fixtures really do differ
        only in content, not in policy_id."""
        valid = load_policy(POLICY_FIXTURES_DIR / "valid.json")
        tampered = load_policy(POLICY_FIXTURES_DIR / "tampered_same_id.json")
        self.assertEqual(valid.policy_id, tampered.policy_id)
        self.assertNotEqual(valid.content_hash(), tampered.content_hash())

    def test_nonexistent_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            load_policy(POLICY_FIXTURES_DIR / "does_not_exist.json")

    def test_malformed_json_raises(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{ this is not valid json")
            with self.assertRaises(Exception):
                load_policy(bad)


if __name__ == "__main__":
    unittest.main()
