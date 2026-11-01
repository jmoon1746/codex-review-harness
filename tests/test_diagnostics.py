"""diagnose() must be purely read-only -- these tests confirm it
never writes/creates/modifies anything, and that its report correctly
surfaces every signal a human needs for the manual recovery procedure
in docs/manual_recovery_procedure.md."""
import tempfile
import unittest
from pathlib import Path

from codex_harness.diagnostics import diagnose, format_report
from codex_harness.storage import SqliteBudgetStore, _receipt_path


class TestDiagnoseIsReadOnly(unittest.TestCase):
    def test_diagnose_on_nonexistent_db_creates_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "never_existed.db"
            report = diagnose(db, "p1")
            self.assertFalse(report["db_file_exists"])
            self.assertEqual(list(Path(tmp).iterdir()), [])  # nothing was created

    def test_diagnose_does_not_change_an_existing_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            store.reserve_call(1, "r1")
            before = db.read_bytes()

            diagnose(db, "p1")

            after = db.read_bytes()
            self.assertEqual(before, after)


class TestDiagnoseReport(unittest.TestCase):
    def test_reports_matching_signals_when_healthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            store.reserve_call(1, "r1")
            store.reserve_call(2, "r2")

            report = diagnose(db, "p1")
            self.assertEqual(report["policy_budget_row"]["calls_reserved"], 2)
            self.assertEqual(report["call_reservations_count"], 2)
            self.assertEqual(report["receipt_last_known"], 2)
            self.assertTrue(report["signals_agree"])
            self.assertEqual(report["conservative_reconstructed_minimum"], 2)

    def test_reports_disagreement_and_conservative_maximum_after_loss(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            store.reserve_call(1, "r1")
            store.reserve_call(2, "r2")
            db.unlink()  # simulate loss -- diagnose must not raise, just report

            report = diagnose(db, "p1")
            self.assertFalse(report["db_file_exists"])
            self.assertIsNone(report.get("policy_budget_row"))
            self.assertEqual(report["receipt_last_known"], 2)
            # the only live signal is the receipt's "2" -- that must be
            # the conservative minimum a human should start from
            self.assertEqual(report["conservative_reconstructed_minimum"], 2)

    def test_corrupt_receipt_is_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            _receipt_path(db).write_text("not valid json")

            report = diagnose(db, "p1")  # must not raise
            self.assertIn("receipt_read_error", report)

    def test_format_report_produces_readable_text_and_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            store.reserve_call(1, "r1")
            before = db.read_bytes()

            text = format_report(diagnose(db, "p1"))

            self.assertIsInstance(text, str)
            self.assertIn("policy_id: p1", text)
            self.assertEqual(db.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
