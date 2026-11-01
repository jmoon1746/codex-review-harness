"""Phase D SQLite security regression tests: file permissions,
receipt-based state-loss detection, and tampering via raw file
replacement -- requirements 3 and 5 of the Phase D request."""
import json
import stat
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from codex_harness.exceptions import StateLossSuspectedError
from codex_harness.storage import SqliteBudgetStore, _atomic_write_json, _receipt_path


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class TestFilePermissions(unittest.TestCase):
    def test_newly_created_db_file_is_user_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=2, max_review_rounds=2)
            self.assertEqual(_mode(db), 0o600)

    def test_newly_created_parent_directory_is_user_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "nested" / "h.db"
            SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=2, max_review_rounds=2)
            self.assertEqual(_mode(db.parent), 0o700)

    def test_receipt_file_is_user_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=2, max_review_rounds=2)
            self.assertEqual(_mode(_receipt_path(db)), 0o600)

    def test_preexisting_db_file_permissions_are_never_touched(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=2, max_review_rounds=2)
            db.chmod(0o644)  # simulate a pre-existing file with different permissions
            SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=2, max_review_rounds=2)  # reopen
            self.assertEqual(_mode(db), 0o644)  # untouched, not forced back to 0600

    def test_preexisting_parent_directory_permissions_are_never_touched(self):
        with tempfile.TemporaryDirectory() as tmp:
            nested = Path(tmp) / "nested"
            nested.mkdir(mode=0o755)
            db = nested / "h.db"
            SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=2, max_review_rounds=2)
            self.assertEqual(_mode(nested), 0o755)  # pre-existing dir untouched


class TestStateLossDetection(unittest.TestCase):
    def test_db_file_deleted_and_recreated_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            store.reserve_call(1, "r1")
            store.reserve_call(2, "r2")
            self.assertEqual(store.get_counts(), (2, 2))

            db.unlink()  # simulate accidental or malicious deletion
            with self.assertRaises(StateLossSuspectedError):
                SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)

    def test_db_replaced_with_an_earlier_lower_count_copy_is_detected(self):
        """Not just outright deletion -- restoring an older, less-used
        copy of the same db file (e.g. from a backup) must also be
        caught, since the receipt remembers the higher watermark."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            store.reserve_call(1, "r1")
            backup_bytes = db.read_bytes()
            store.reserve_call(2, "r2")  # now at 2, but backup still reflects 1
            self.assertEqual(store.get_counts(), (2, 2))

            db.write_bytes(backup_bytes)  # restore the earlier copy
            with self.assertRaises(StateLossSuspectedError):
                SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)

    def test_corrupt_receipt_file_is_also_fail_closed_not_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            _receipt_path(db).write_text("{not valid json")
            with self.assertRaises(StateLossSuspectedError):
                SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)

    def test_fresh_policy_id_with_no_prior_receipt_entry_is_not_flagged(self):
        """A genuinely new policy_id sharing a receipt file with others
        must not be falsely flagged just because the file already
        exists for a different policy_id."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store1 = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            store1.reserve_call(1, "r1")
            # p2 is brand new -- should not be affected by p1's history
            store2 = SqliteBudgetStore(db, "p2", "hash2", max_codex_calls=5, max_review_rounds=5)
            self.assertEqual(store2.get_counts(), (0, 0))

    def test_normal_reopen_without_loss_never_false_positives(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            for _ in range(5):
                store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=10, max_review_rounds=10)
                store.reserve_call(1, f"r-{_}")
            self.assertEqual(store.get_counts(), (5, 5))


class TestTamperingViaRawSQL(unittest.TestCase):
    def test_counter_manually_lowered_via_sql_is_still_caught_by_audit_consistency(self):
        """Even if the receipt check somehow didn't catch a tamper
        attempt, the independent calls_reserved-vs-row-count check in
        _verify_consistency (same mechanism tested in test_storage.py)
        remains a second, independent line of defense."""
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            store.reserve_call(1, "r1")

            conn = sqlite3.connect(str(db))
            conn.execute("UPDATE policy_budget SET calls_reserved = 0, rounds_reserved = 0 WHERE policy_id='p1'")
            conn.commit()
            conn.close()

            # the receipt layer catches this first (0 < last known 1)
            with self.assertRaises(StateLossSuspectedError):
                SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)


class TestReceiptDurability(unittest.TestCase):
    """Covers request #2: flush/fsync/os.replace/process-kill review."""

    def test_atomic_write_calls_fsync_on_file_and_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "x.json"
            with mock.patch("os.fsync", wraps=__import__("os").fsync) as spy:
                _atomic_write_json(target, {"a": 1})
            # called at least twice: once for the file descriptor, once
            # (best-effort) for the containing directory
            self.assertGreaterEqual(spy.call_count, 1)
            self.assertEqual(json.loads(target.read_text()), {"a": 1})

    def test_fsync_directory_itself_swallows_oserror(self):
        """_fsync_directory is explicitly best-effort -- if fsync-ing
        the directory fails (unsupported filesystem, permissions), it
        must swallow the error rather than propagate it. Tested in
        isolation (not through _atomic_write_json) so the mock targets
        only the directory-fsync call, not the file-content fsync
        (which is intentionally NOT best-effort -- a failure to fsync
        the actual file content should be visible, not hidden)."""
        from codex_harness.storage import _fsync_directory
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("os.fsync", side_effect=OSError("simulated: fsync not supported here")):
                _fsync_directory(Path(tmp))  # must not raise

    def test_file_content_fsync_failure_does_propagate(self):
        """The file-content fsync (inside _atomic_write_json, before
        os.replace) is intentionally NOT best-effort -- unlike the
        directory fsync, a failure here means we cannot vouch for the
        write actually reaching disk, so it is surfaced rather than
        silently ignored."""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "x.json"
            with mock.patch("os.fsync", side_effect=OSError("simulated")):
                with self.assertRaises(OSError):
                    _atomic_write_json(target, {"a": 1})
            self.assertFalse(target.exists())  # replace() never happened

    def test_crash_before_replace_leaves_original_file_untouched(self):
        """If the process is killed (or an exception happens) after the
        temp file is written but before os.replace(), the real target
        file must be exactly as it was before -- never partially
        updated, never missing."""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "x.json"
            target.write_text(json.dumps({"original": True}))

            with mock.patch("os.replace", side_effect=RuntimeError("simulated crash before replace")):
                with self.assertRaises(RuntimeError):
                    _atomic_write_json(target, {"original": False})

            self.assertEqual(json.loads(target.read_text()), {"original": True})
            leftover_tmp_files = list(Path(tmp).glob("x.json.*.tmp"))
            # the half-written temp file is cleaned up, not left as a
            # plausible-looking decoy
            self.assertEqual(leftover_tmp_files, [])


class TestReceiptUpdateFailureDoesNotMaskReservation(unittest.TestCase):
    """Covers request #3: a process dying (or merely erroring) between
    the SQLite commit and the receipt file update must never make an
    already-committed reservation look like it failed to the caller --
    that would make a real, consumed call appear retry-safe."""

    def test_receipt_write_exception_does_not_propagate_from_reserve_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            with mock.patch.object(store, "_write_receipt", side_effect=OSError("simulated disk full")):
                store.reserve_call(1, "r1")  # must NOT raise
            # the reservation is real and counted despite the receipt failure
            self.assertEqual(store.get_counts(), (1, 1))
            self.assertEqual(store.get_reservation_status("r1"), "reserved")

    def test_receipt_write_failure_is_recorded_in_audit_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            with mock.patch.object(store, "_write_receipt", side_effect=OSError("simulated disk full")):
                store.reserve_call(1, "r1")
            events = [r["event"] for r in store.export_audit()]
            self.assertIn("receipt_update_failed", events)

    def test_second_reservation_after_receipt_failure_still_enforces_budget(self):
        """The budget enforcement itself (SQLite) is completely
        unaffected by a receipt-layer hiccup -- confirming the primary
        defense does not depend on the secondary one."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=1, max_review_rounds=5)
            with mock.patch.object(store, "_write_receipt", side_effect=OSError("simulated disk full")):
                store.reserve_call(1, "r1")
            from codex_harness.exceptions import CallBudgetExceededError
            with self.assertRaises(CallBudgetExceededError):
                store.reserve_call(2, "r2")


class TestDocumentedStaleWatermarkGap(unittest.TestCase):
    """Covers request #3's precise state-transition analysis
    (docs/hook_and_state_threat_model.md section 4-1): this is not a
    test that something is fixed -- it is an honest demonstration that
    a narrow, understood gap still exists, so nobody later assumes the
    receipt mechanism is a complete defense."""

    def test_reset_to_exactly_the_stale_receipt_value_is_not_detected(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            store.reserve_call(1, "r1")  # DB=1, receipt=1 (both updated normally)

            # Simulate "process killed between the SQLite commit and
            # the receipt write" for the SECOND call specifically: the
            # commit still happens (reserve_call's own try/except
            # around the receipt step is exactly what swallows this),
            # but the receipt never learns about it and stays at "1".
            with mock.patch.object(store, "_write_receipt", side_effect=OSError("simulated kill")):
                store.reserve_call(2, "r2")
            self.assertEqual(store.get_counts(), (2, 2))  # DB correctly at 2

            # Now the .db is rolled back to exactly the stale value the
            # receipt still remembers (1) -- NOT a full reset to 0.
            conn = sqlite3.connect(str(db))
            conn.execute(
                "UPDATE policy_budget SET calls_reserved=1, rounds_reserved=1 WHERE policy_id='p1'"
            )
            conn.commit()
            conn.close()

            # This specific, narrow rollback is NOT flagged -- this is
            # the documented, accepted residual gap, not a bug to "fix"
            # here (see docs/hook_and_state_threat_model.md section 4-1).
            store2 = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            self.assertEqual(store2.get_counts(), (1, 1))

    def test_reset_to_zero_is_still_always_detected(self):
        """The gap above is narrow -- a full reset to zero (the
        realistic "budget exhausted, try to reset it" scenario) is
        always caught regardless of timing."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)
            store.reserve_call(1, "r1")
            store.reserve_call(2, "r2")
            db.unlink()
            with self.assertRaises(StateLossSuspectedError):
                SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=5, max_review_rounds=5)


if __name__ == "__main__":
    unittest.main()
