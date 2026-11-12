"""Thin facade over SqliteBudgetStore, giving callers a small object-
oriented API while every counter and audit record is actually durable,
SQLite-backed state -- not an in-memory int that resets on restart."""
import uuid
from pathlib import Path

from codex_harness.policy import ApprovalPolicy
from codex_harness.storage import SqliteBudgetStore


class HarnessState:
    def __init__(self, db_path: Path, policy: ApprovalPolicy, now_fn=None):
        self.policy_id = policy.policy_id
        self._store = SqliteBudgetStore(
            db_path=db_path,
            policy_id=policy.policy_id,
            policy_content_hash=policy.content_hash(),
            max_codex_calls=policy.max_codex_calls,
            max_review_rounds=policy.max_review_rounds,
            expires_at=policy.expires_at_utc,
            now_fn=now_fn,
        )

    @property
    def codex_calls_made(self) -> int:
        return self._store.get_counts()[0]

    @property
    def rounds_completed(self) -> int:
        return self._store.get_counts()[1]

    def reserve_call(self, round_number: int) -> str:
        """Atomically reserves one call+round slot. Raises
        CallBudgetExceededError / RoundBudgetExceededError /
        AuditConsistencyError / PolicyTamperedError and reserves
        nothing if it cannot proceed."""
        reservation_id = uuid.uuid4().hex
        self._store.reserve_call(round_number, reservation_id)
        return reservation_id

    def resolve_call(self, reservation_id: str, status: str) -> None:
        self._store.resolve_call(reservation_id, status)

    def get_reservation_status(self, reservation_id: str):
        return self._store.get_reservation_status(reservation_id)

    def record(self, event: str, detail: dict) -> None:
        self._store.record_audit(event, detail)

    def export_audit(self) -> list:
        return self._store.export_audit()

    def __len__(self) -> int:
        return len(self.export_audit())
