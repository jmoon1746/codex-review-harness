import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from codex_harness.exceptions import AuditConsistencyError, CallBudgetExceededError, PolicyTamperedError, RoundBudgetExceededError
from codex_harness.storage import SqliteBudgetStore


class TestSqliteBudgetStore(unittest.TestCase):
    def test_reserve_succeeds_up_to_the_call_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=2, max_review_rounds=10)
            store.reserve_call(1, "r1")
            store.reserve_call(2, "r2")
            self.assertEqual(store.get_counts(), (2, 2))

    def test_reserve_refused_past_call_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=1, max_review_rounds=10)
            store.reserve_call(1, "r1")
            with self.assertRaises(CallBudgetExceededError):
                store.reserve_call(2, "r2")
            self.assertEqual(store.get_counts(), (1, 1))  # unchanged -- refusal did not reserve anything

    def test_reserve_refused_past_round_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=10, max_review_rounds=1)
            store.reserve_call(1, "r1")
            with self.assertRaises(RoundBudgetExceededError):
                store.reserve_call(2, "r2")

    def test_resolve_never_refunds_the_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=1, max_review_rounds=10)
            store.reserve_call(1, "r1")
            store.resolve_call("r1", "failed")  # even a failure does not refund
            self.assertEqual(store.get_counts(), (1, 1))
            with self.assertRaises(CallBudgetExceededError):
                store.reserve_call(2, "r2")

    def test_reservation_status_defaults_to_reserved_until_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=2, max_review_rounds=10)
            store.reserve_call(1, "r1")
            self.assertEqual(store.get_reservation_status("r1"), "reserved")
            store.resolve_call("r1", "succeeded")
            self.assertEqual(store.get_reservation_status("r1"), "succeeded")

    def test_audit_log_persists_across_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=2, max_review_rounds=10)
            store.record_audit("call_attempted", {"reservation_id": "r1", "round_number": 1})
            reopened = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=2, max_review_rounds=10)
            exported = reopened.export_audit()
            self.assertEqual(len(exported), 1)
            self.assertEqual(exported[0]["detail"], {"reservation_id": "r1", "round_number": 1})

    # --- fail-closed audit/counter consistency ---

    def test_tampered_counter_causes_fail_closed_refusal(self):
        """Directly corrupt calls_reserved via raw SQL (bypassing the
        store's own API) to simulate drift between the counter and the
        actual reservation rows -- the next reservation attempt must
        refuse rather than silently proceed."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=10)
            store.reserve_call(1, "r1")  # calls_reserved=1, 1 actual row

            conn = sqlite3.connect(str(db))
            conn.execute("UPDATE policy_budget SET calls_reserved = 0 WHERE policy_id='p1'")
            conn.commit()
            conn.close()

            with self.assertRaises(AuditConsistencyError):
                store.reserve_call(2, "r2")

    # --- tamper detection on the policy itself ---

    def test_same_policy_id_different_content_hash_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            SqliteBudgetStore(db, "p1", "hash-original", max_codex_calls=2, max_review_rounds=2)
            with self.assertRaises(PolicyTamperedError):
                SqliteBudgetStore(db, "p1", "hash-DIFFERENT", max_codex_calls=99, max_review_rounds=99)

    def test_same_policy_id_same_content_hash_is_fine_across_instances(self):
        """Reopening the same already-approved policy (e.g. a second
        submit_review call in the same session) must not be treated as
        tampering."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store1 = SqliteBudgetStore(db, "p1", "hash-same", max_codex_calls=2, max_review_rounds=2)
            store1.reserve_call(1, "r1")
            store2 = SqliteBudgetStore(db, "p1", "hash-same", max_codex_calls=2, max_review_rounds=2)
            self.assertEqual(store2.get_counts(), (1, 1))

    def test_duplicate_reservation_id_is_rejected_by_primary_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            store.reserve_call(1, "dup-id")
            with self.assertRaises(sqlite3.IntegrityError):
                store.reserve_call(2, "dup-id")
            # the failed duplicate attempt must not have incremented the counter again
            self.assertEqual(store.get_counts(), (1, 1))


if __name__ == "__main__":
    unittest.main()
