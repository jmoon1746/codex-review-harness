"""Values persisted OUTSIDE audit_log.detail_json -- policy_id (every
row + receipt file), reservation_id and call_reservations.status -- must
also be opaque tokens / fixed categories, never free text.

Phase D wrap-up gap: audit.py allowlisted detail_json, but policy_id was
only checked for "non-empty string", so e.g. an email address used as a
policy_id would have been written to every state-DB row and the receipt.
"""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from codex_harness.exceptions import AuditSchemaError, PolicySchemaError, PolicyValidationError
from codex_harness.policy import validate_policy_schema
from codex_harness.storage import SqliteBudgetStore

from tests.helpers import POLICY_FIXTURES_DIR, make_policy

FREE_TEXT_IDS = (
    "someone@example.com",
    "review for Moon's project",
    "010-1234-5678 policy",
    "a" * 65,
    "",
    "id/with/slash",
)


class TestPolicyIdMustBeToken(unittest.TestCase):
    def _valid_doc(self):
        return json.loads((POLICY_FIXTURES_DIR / "valid.json").read_text())

    def test_schema_rejects_free_text_policy_id(self):
        for bad in FREE_TEXT_IDS:
            with self.subTest(bad=bad):
                doc = self._valid_doc()
                doc["policy_id"] = bad
                with self.assertRaises(PolicySchemaError):
                    validate_policy_schema(doc)

    def test_schema_accepts_uuid_like_policy_id(self):
        doc = self._valid_doc()
        doc["policy_id"] = "6f1c2a0e-3b4d-4e5f-8a9b-0c1d2e3f4a5b"
        validate_policy_schema(doc)

    def test_dataclass_rejects_free_text_policy_id(self):
        for bad in FREE_TEXT_IDS:
            with self.subTest(bad=bad):
                with self.assertRaises(PolicyValidationError):
                    make_policy(policy_id=bad or " ")

    def test_store_rejects_free_text_policy_id_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            with self.assertRaises(AuditSchemaError):
                SqliteBudgetStore(db, "someone@example.com", "hash", max_codex_calls=1, max_review_rounds=1)
            self.assertFalse(db.exists())


class TestReservationColumns(unittest.TestCase):
    def _store(self, tmp):
        return SqliteBudgetStore(Path(tmp) / "h.db", "p1", "hash1", max_codex_calls=5, max_review_rounds=5)

    def test_free_text_reservation_id_rejected_without_consuming_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            with self.assertRaises(AuditSchemaError):
                store.reserve_call(1, "call for someone@example.com")
            self.assertEqual(store.get_counts(), (0, 0))

    def test_unknown_status_rejected_and_row_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            store.reserve_call(1, "r1")
            with self.assertRaises(AuditSchemaError):
                store.resolve_call("r1", "failed: codex said 'contact someone@example.com'")
            self.assertEqual(store.get_reservation_status("r1"), "reserved")

    def test_allowed_statuses_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            for i, status in enumerate(("succeeded", "mismatched", "failed")):
                rid = f"r{i}"
                store.reserve_call(i + 1, rid)
                store.resolve_call(rid, status)
                self.assertEqual(store.get_reservation_status(rid), status)

    def test_db_contains_no_at_sign_after_normal_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            store.reserve_call(1, "r1")
            store.resolve_call("r1", "failed")
            store.record_audit("call_failed", {"reservation_id": "r1", "failure_kind": "client_exception",
                                               "error_type": "CodexTimeoutError"})
            with sqlite3.connect(Path(tmp) / "h.db") as conn:
                dump = "\n".join(conn.iterdump())
            self.assertNotIn("@", dump)


if __name__ == "__main__":
    unittest.main()
