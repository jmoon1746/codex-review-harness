import tempfile
import unittest
from pathlib import Path

from codex_harness.exceptions import AuditSchemaError, CallBudgetExceededError
from codex_harness.state import HarnessState

from tests.helpers import make_policy


class TestHarnessState(unittest.TestCase):
    def test_record_sequence_increments(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy()
            state = HarnessState(Path(tmp) / "h.db", policy)
            state.record("call_attempted", {"reservation_id": "a", "round_number": 1})
            state.record("call_attempted", {"reservation_id": "b", "round_number": 2})
            exported = state.export_audit()
            # SQLite AUTOINCREMENT PRIMARY KEY starts at 1, not 0.
            sequences = [r["sequence"] for r in exported]
            self.assertEqual(sequences, sorted(sequences))
            self.assertEqual(sequences[1] - sequences[0], 1)

    def test_record_refuses_free_text_and_stores_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy()
            state = HarnessState(Path(tmp) / "h.db", policy)
            with self.assertRaises(AuditSchemaError):
                state.record("event", {"note": "contact hr@example.com", "api_key": "sk-shouldnotleak"})
            exported = state.export_audit()
            self.assertEqual(exported, [])

    def test_counters_start_at_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy()
            state = HarnessState(Path(tmp) / "h.db", policy)
            self.assertEqual(state.codex_calls_made, 0)
            self.assertEqual(state.rounds_completed, 0)
            self.assertEqual(len(state), 0)

    # --- durability / process-restart recovery ---

    def test_counters_survive_reopening_the_same_db(self):
        """Simulates a process restart: a brand-new HarnessState pointed
        at the same db_path/policy must see the prior reservations, not
        start over at zero."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "h.db"
            policy = make_policy(policy_id="restart-test", max_codex_calls=2)

            state1 = HarnessState(db_path, policy)
            state1.reserve_call(1)
            self.assertEqual(state1.codex_calls_made, 1)
            # state1 is discarded here without resolving anything --
            # simulating a crash right after the reservation committed.

            state2 = HarnessState(db_path, policy)  # "new process"
            self.assertEqual(state2.codex_calls_made, 1)  # recovered, not reset to 0

            state2.reserve_call(2)
            self.assertEqual(state2.codex_calls_made, 2)
            with self.assertRaises(CallBudgetExceededError):
                state2.reserve_call(3)

    def test_reservation_left_unresolved_by_a_killed_process_is_never_refunded(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "h.db"
            policy = make_policy(policy_id="kill-test", max_codex_calls=1)

            state1 = HarnessState(db_path, policy)
            reservation_id = state1.reserve_call(1)
            self.assertEqual(state1.get_reservation_status(reservation_id), "reserved")
            # process "dies" here -- resolve_call is never called

            state2 = HarnessState(db_path, policy)
            self.assertEqual(state2.get_reservation_status(reservation_id), "reserved")  # still unresolved
            self.assertEqual(state2.codex_calls_made, 1)  # still counted, not refunded
            with self.assertRaises(CallBudgetExceededError):
                state2.reserve_call(2)


if __name__ == "__main__":
    unittest.main()
