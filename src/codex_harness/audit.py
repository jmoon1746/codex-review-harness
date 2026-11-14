"""Allowlist schema for audit-log entries: minimum operational metadata
only, never free text.

This replaces the earlier regex-based redaction (`redact.py`, removed).
Redaction tried to scrub PII/secrets out of whatever text a caller
happened to log, which meant the audit log still *accepted* free text
(Codex error messages, exception strings) and relied on email/phone/
secret regexes catching everything in it -- and those regexes were
themselves a source of bugs (the unbounded phone pattern silently
corrupted ~3% of uuid4().hex reservation ids). Under the harness's
no-PII-collection principle the right fix is to never collect free
text at all: every event has a fixed set of allowed fields, every field
has a fixed kind, and anything else is refused before the row is
written.

What is deliberately never recorded: diff_text, context_summary, file
paths, Codex output/findings text, `ReviewResponse.error`, exception
messages (`str(exc)`), command lines.

Fail-closed: an unknown event, an unknown field, or a value of the
wrong kind raises AuditSchemaError and nothing is written. The single
exception is the `model_id` kind, whose value comes from outside the
harness (Codex's reported model id): a non-conforming value is replaced
with a fixed placeholder rather than raising, so a malformed external
response can never make audit logging itself fail after a reservation
was already consumed.
"""
import re
from typing import Any, Dict

from codex_harness.exceptions import AuditSchemaError

_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-]{1,64}")
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\-]{0,63}")

INVALID_MODEL_ID_PLACEHOLDER = "[INVALID_MODEL_ID]"

FAILURE_KINDS = ("client_exception", "unsuccessful_response")

# Terminal statuses written to call_reservations.status (a column that
# sits outside audit_log.detail_json, so it is checked separately).
RESERVATION_STATUSES = ("succeeded", "mismatched", "failed")


def is_token(value: Any) -> bool:
    """True if `value` is an opaque identifier token. Used for values
    that are persisted outside audit_log.detail_json -- policy_id (on
    every row and in the receipt file) and reservation_id -- so that
    free text such as a name, an email address or a sentence can never
    reach the state DB through those columns either."""
    return isinstance(value, str) and _TOKEN_RE.fullmatch(value) is not None

# field name -> kind
_FIELD_KINDS: Dict[str, str] = {
    "reservation_id": "token",
    "round_number": "int",
    "error_type": "identifier",
    "failure_kind": "failure_kind",
    "model_id_used": "model_id",
    "requested": "model_id",
    "actual": "model_id",
    "success": "bool",
    "finding_count": "int",
}

# event -> (required fields, optional fields)
EVENT_SCHEMAS: Dict[str, tuple] = {
    "call_attempted": (frozenset({"reservation_id", "round_number"}), frozenset()),
    "call_failed": (
        frozenset({"reservation_id", "failure_kind"}),
        frozenset({"error_type", "model_id_used"}),
    ),
    "model_mismatch": (frozenset({"reservation_id", "requested", "actual"}), frozenset()),
    "response_received": (
        frozenset({"reservation_id", "success", "model_id_used", "finding_count"}),
        frozenset(),
    ),
    "receipt_update_failed": (frozenset({"reservation_id", "error_type"}), frozenset()),
}


def _check_value(event: str, field: str, value: Any) -> Any:
    kind = _FIELD_KINDS[field]
    if kind == "model_id":
        if value is None:
            return None
        if isinstance(value, str) and _MODEL_ID_RE.fullmatch(value):
            return value
        return INVALID_MODEL_ID_PLACEHOLDER
    if kind == "int":
        # bool is a subclass of int -- reject it explicitly.
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    elif kind == "bool":
        if isinstance(value, bool):
            return value
    elif kind == "token":
        if isinstance(value, str) and _TOKEN_RE.fullmatch(value):
            return value
    elif kind == "identifier":
        if isinstance(value, str) and _IDENTIFIER_RE.fullmatch(value):
            return value
    elif kind == "failure_kind":
        if value in FAILURE_KINDS:
            return value
    raise AuditSchemaError(
        f"audit event {event!r}: field {field!r} does not conform to kind {kind!r} "
        f"(got {type(value).__name__})"
    )


def validate_audit_detail(event: str, detail: dict) -> dict:
    """Returns a new dict containing only schema-conforming values, or
    raises AuditSchemaError. Never echoes a rejected value into the
    error message."""
    if event not in EVENT_SCHEMAS:
        raise AuditSchemaError(f"unknown audit event {event!r}")
    if not isinstance(detail, dict):
        raise AuditSchemaError(f"audit event {event!r}: detail must be a dict")
    required, optional = EVENT_SCHEMAS[event]
    keys = set(detail)
    missing = required - keys
    if missing:
        raise AuditSchemaError(f"audit event {event!r}: missing fields {sorted(missing)}")
    unexpected = keys - required - optional
    if unexpected:
        raise AuditSchemaError(
            f"audit event {event!r}: fields not in allowlist: {sorted(str(k) for k in unexpected)}"
        )
    return {field: _check_value(event, field, detail[field]) for field in sorted(keys)}
