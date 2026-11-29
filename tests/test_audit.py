import json
import tempfile
import unittest
import uuid
from pathlib import Path

from codex_harness.audit import EVENT_SCHEMAS, INVALID_MODEL_ID_PLACEHOLDER, validate_audit_detail
from codex_harness.exceptions import AuditSchemaError
from codex_harness.storage import SqliteBudgetStore


class TestAuditSchema(unittest.TestCase):
    def test_valid_entry_passes_through_unchanged(self):
        detail = {"reservation_id": uuid.uuid4().hex, "round_number": 1}
        self.assertEqual(validate_audit_detail("call_attempted", detail), detail)

    def test_unknown_event_is_refused(self):
        with self.assertRaises(AuditSchemaError):
            validate_audit_detail("note", {"reservation_id": "r1"})

    def test_field_outside_allowlist_is_refused(self):
        with self.assertRaises(AuditSchemaError):
            validate_audit_detail(
                "call_attempted",
                {"reservation_id": "r1", "round_number": 1, "note": "contact hr@example.com"},
            )

    def test_missing_required_field_is_refused(self):
        with self.assertRaises(AuditSchemaError):
            validate_audit_detail("call_attempted", {"reservation_id": "r1"})

    def test_free_text_error_field_is_refused(self):
        """ReviewResponse.error / str(exc) must never reach the log."""
        with self.assertRaises(AuditSchemaError):
            validate_audit_detail(
                "call_failed",
                {"reservation_id": "r1", "failure_kind": "unsuccessful_response", "error": "timeout"},
            )

    def test_free_text_in_token_field_is_refused(self):
        with self.assertRaises(AuditSchemaError):
            validate_audit_detail(
                "call_attempted", {"reservation_id": "call 010-1234-5678", "round_number": 1}
            )

    def test_error_type_must_be_an_identifier(self):
        with self.assertRaises(AuditSchemaError):
            validate_audit_detail(
                "receipt_update_failed",
                {"reservation_id": "r1", "error_type": "OSError: /Users/someone/x disk full"},
            )

    def test_bool_is_not_accepted_as_int(self):
        with self.assertRaises(AuditSchemaError):
            validate_audit_detail("call_attempted", {"reservation_id": "r1", "round_number": True})

    def test_non_json_native_values_are_refused(self):
        for bad in (Path("/Users/someone/.codex/auth.json"), b"bytes", RuntimeError("x"), 1.5):
            with self.subTest(bad=bad), self.assertRaises(AuditSchemaError):
                validate_audit_detail("call_attempted", {"reservation_id": "r1", "round_number": bad})

    def test_unknown_failure_kind_is_refused(self):
        with self.assertRaises(AuditSchemaError):
            validate_audit_detail("call_failed", {"reservation_id": "r1", "failure_kind": "whatever"})

    def test_rejected_value_is_not_echoed_in_error_message(self):
        secret = "sk-shouldnotleak1234567890 hr@example.com"
        with self.assertRaises(AuditSchemaError) as ctx:
            validate_audit_detail("call_attempted", {"reservation_id": secret, "round_number": 1})
        self.assertNotIn("sk-shouldnotleak", str(ctx.exception))
        self.assertNotIn("hr@example.com", str(ctx.exception))

    # --- external model id: substituted, never raises ---

    def test_conforming_model_id_is_kept(self):
        detail = {"reservation_id": "r1", "requested": "gpt-6.1-sol", "actual": "gpt-5.6-sol"}
        self.assertEqual(validate_audit_detail("model_mismatch", detail), detail)

    def test_non_conforming_model_id_is_replaced_not_raised(self):
        for bad in ("model with spaces and a@b.com", "x" * 65, 123, ""):
            with self.subTest(bad=bad):
                out = validate_audit_detail(
                    "model_mismatch", {"reservation_id": "r1", "requested": "gpt-6.1-sol", "actual": bad}
                )
                self.assertEqual(out["actual"], INVALID_MODEL_ID_PLACEHOLDER)

    def test_model_id_none_is_allowed(self):
        out = validate_audit_detail(
            "call_failed",
            {"reservation_id": "r1", "failure_kind": "unsuccessful_response", "model_id_used": None},
        )
        self.assertIsNone(out["model_id_used"])

    def test_every_schema_field_has_a_kind(self):
        from codex_harness.audit import _FIELD_KINDS

        for event, (required, optional) in EVENT_SCHEMAS.items():
            for field in required | optional:
                self.assertIn(field, _FIELD_KINDS, f"{event}.{field}")

    # --- regression guard for the old UUID/phone-regex corruption bug ---

    def test_random_uuid_reservation_ids_are_recorded_verbatim(self):
        """The removed redact.py's unbounded phone regex once corrupted
        ~3.18% of uuid4().hex reservation ids. Identifiers are now
        validated, never rewritten."""
        for _ in range(5000):
            rid = uuid.uuid4().hex
            out = validate_audit_detail("call_attempted", {"reservation_id": rid, "round_number": 1})
            self.assertEqual(out["reservation_id"], rid)


class TestAuditStorageIntegration(unittest.TestCase):
    def test_non_conforming_entry_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteBudgetStore(Path(tmp) / "h.db", "p1", "hash1", max_codex_calls=2, max_review_rounds=2)
            with self.assertRaises(AuditSchemaError):
                store.record_audit("note", {"contact": "hr@example.com"})
            self.assertEqual(store.export_audit(), [])

    def test_stored_row_contains_only_allowlisted_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h.db"
            store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=2, max_review_rounds=2)
            store.record_audit(
                "call_failed",
                {"reservation_id": "r1", "failure_kind": "client_exception", "error_type": "RuntimeError"},
            )
            exported = store.export_audit()
            self.assertEqual(
                exported[0]["detail"],
                {"error_type": "RuntimeError", "failure_kind": "client_exception", "reservation_id": "r1"},
            )
            json.dumps(exported)  # fully JSON-native


if __name__ == "__main__":
    unittest.main()
