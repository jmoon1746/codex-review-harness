"""SQLite-backed, atomic call/round reservation and append-only audit
log.

Durable across process restarts (the counters and audit rows live on
disk, not in a Python object) and safe under concurrent access from
multiple threads AND multiple separate OS processes -- every operation
opens its own short-lived connection and uses an immediate-mode
transaction (`BEGIN IMMEDIATE`), which makes SQLite acquire the write
lock up front rather than only at commit time. Concurrent writers
serialize through SQLite's own file locking rather than racing in
Python.

Reservations are never refunded, regardless of outcome -- not on
success, not on model mismatch, not on a failed call, and not if the
process is killed before ever resolving the reservation. Once a
reservation transaction commits, it permanently counts against the
budget. There is deliberately no "reclaim orphaned reservations"
feature.

Two additional defenses added for Phase D:

1. **File permissions.** A newly created db file (and its WAL/SHM
   sidecars, and the parent directory if this call also created it)
   is chmod'd to user-only (0600 / 0700) immediately after creation.
   A pre-existing file's permissions are never touched -- only files
   this process itself just created.

2. **Receipt-based state-loss detection.** A tiny sidecar JSON file
   (`<db>.receipt.json`) independently tracks the highest
   `calls_reserved` ever observed for each policy_id. If the SQLite
   file is deleted and silently recreated as empty (accidentally, or
   by an attacker trying to reset an exhausted budget), the receipt
   will show a higher prior value than the fresh db's 0 -- that
   mismatch raises StateLossSuspectedError and refuses to proceed.
   This is NOT a complete defense (deleting both files together still
   resets state -- see docs/hook_and_state_threat_model.md) but it
   catches the much more common case of only the .db file being lost
   or reset.
"""
import json
import os
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Tuple

from codex_harness.exceptions import (
    AuditConsistencyError,
    AuditSchemaError,
    CallBudgetExceededError,
    PolicyExpiredError,
    PolicyTamperedError,
    RoundBudgetExceededError,
    StateLossSuspectedError,
)
from codex_harness.audit import RESERVATION_STATUSES, is_token, validate_audit_detail

_SCHEMA = """
CREATE TABLE IF NOT EXISTS policy_budget (
    policy_id TEXT PRIMARY KEY,
    policy_content_hash TEXT NOT NULL,
    max_codex_calls INTEGER NOT NULL,
    max_review_rounds INTEGER NOT NULL,
    calls_reserved INTEGER NOT NULL DEFAULT 0,
    rounds_reserved INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS call_reservations (
    reservation_id TEXT PRIMARY KEY,
    policy_id TEXT NOT NULL,
    round_number INTEGER NOT NULL,
    reserved_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'reserved',
    resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS audit_log (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    policy_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    event TEXT NOT NULL,
    detail_json TEXT NOT NULL
);
"""

_USER_ONLY_FILE_MODE = 0o600
_USER_ONLY_DIR_MODE = 0o700


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _receipt_path(db_path: Path) -> Path:
    return db_path.with_name(db_path.name + ".receipt.json")


def _fsync_directory(directory: Path) -> None:
    """Best-effort durability: on POSIX, a rename()'s directory-entry
    update is not guaranteed durable against an OS crash/power loss
    until the containing directory itself is fsync'd, even though the
    rename is instantly visible to other running processes regardless
    (visibility and durability are different guarantees). Silently
    best-effort -- some platforms/filesystems don't support this."""
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def _atomic_write_json(path: Path, data: dict) -> None:
    """Writes via a temp file + flush + fsync + os.replace() (+
    best-effort directory fsync) in the same directory.

    The temp-file-then-rename step alone already guarantees concurrent
    readers in other processes never observe a partially written
    (torn) file -- they see either the complete old content or the
    complete new content, never a truncated mix. A plain
    `path.write_text(...)` does NOT have this property and was the
    direct cause of a `json.JSONDecodeError` ("Expecting value: line 1
    column 1") reproduced under `test_storage_concurrency.py`'s
    6-process stress test before that specific fix.

    The flush+fsync calls added here are a separate, additional
    guarantee: durability against an OS crash or power loss between
    `os.replace()` returning and the data actually reaching physical
    disk (the OS page cache would otherwise still hold the only copy
    for some unbounded interval). This does NOT protect against a
    *process* being killed (`kill -9` et al.) while the OS keeps
    running -- the page cache survives process death on its own, so a
    plain process kill was never the threat this specific addition
    targets. If the temp file write or fsync raises partway through,
    the original file is untouched (we only ever mutate the temp file
    and the single atomic rename), and the half-written temp file is
    cleaned up.
    """
    directory = path.parent
    fd, tmp_name = tempfile.mkstemp(dir=str(directory), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, str(path))
        _fsync_directory(directory)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _secure_new_sqlite_files(db_path: Path, dir_was_created: bool) -> None:
    if dir_was_created:
        try:
            os.chmod(db_path.parent, _USER_ONLY_DIR_MODE)
        except OSError:
            pass
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            try:
                os.chmod(candidate, _USER_ONLY_FILE_MODE)
            except OSError:
                pass


def _open_with_retry(db_path: Path, timeout: float, max_attempts: int = 25) -> sqlite3.Connection:
    """Switching a brand-new SQLite file to WAL mode and creating its
    schema is itself a write -- when several separate OS processes
    open the same brand-new db file at the same instant, this one-time
    setup step can transiently collide with `sqlite3.OperationalError:
    database is locked` even though each connection's own `timeout`
    already governs ordinary transaction-lock waits. This is a one-time
    setup race, not an application-level bug -- `test_storage_concurrency.py`
    reproduced it directly (6 concurrent process startups against a
    fresh db file). It is retried with a short backoff rather than
    surfaced as a hard failure; a genuine, persistent lock problem will
    still raise after max_attempts.
    """
    db_existed_before = db_path.exists()
    dir_existed_before = db_path.parent.exists()
    if not dir_existed_before:
        db_path.parent.mkdir(parents=True, exist_ok=True)

    last_error = None
    for attempt in range(max_attempts):
        conn = sqlite3.connect(str(db_path), timeout=timeout, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            if not db_existed_before:
                _secure_new_sqlite_files(db_path, dir_was_created=not dir_existed_before)
            return conn
        except sqlite3.OperationalError as exc:
            last_error = exc
            conn.close()
            time.sleep(0.02 * (attempt + 1))
    raise last_error


@contextmanager
def _connect(db_path: Path, timeout: float = 30.0):
    conn = _open_with_retry(db_path, timeout)
    try:
        yield conn
    finally:
        conn.close()


class SqliteBudgetStore:
    def __init__(
        self,
        db_path: Path,
        policy_id: str,
        policy_content_hash: str,
        max_codex_calls: int,
        max_review_rounds: int,
        expires_at: Optional[datetime] = None,
        now_fn=None,
    ):
        # Defense in depth: policy_id is persisted on every row and in the
        # receipt, so the store refuses non-token values even if a caller
        # bypasses ApprovalPolicy validation.
        if not is_token(policy_id):
            raise AuditSchemaError("policy_id must be an opaque token (no free text)")
        self.db_path = Path(db_path)
        self.policy_id = policy_id
        self.policy_content_hash = policy_content_hash
        self.max_codex_calls = max_codex_calls
        self.max_review_rounds = max_review_rounds
        self.expires_at = expires_at
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._ensure_policy_row()
        self._check_receipt_consistency()

    def _ensure_policy_row(self) -> None:
        with _connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT policy_content_hash FROM policy_budget WHERE policy_id=?",
                    (self.policy_id,),
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO policy_budget "
                        "(policy_id, policy_content_hash, max_codex_calls, max_review_rounds) "
                        "VALUES (?, ?, ?, ?)",
                        (self.policy_id, self.policy_content_hash, self.max_codex_calls, self.max_review_rounds),
                    )
                elif row[0] != self.policy_content_hash:
                    conn.rollback()
                    raise PolicyTamperedError(
                        f"policy_id={self.policy_id!r} already exists in {self.db_path} with a "
                        f"DIFFERENT approved content hash than what is on record -- this is either "
                        f"tampering or an unapproved edit. A genuinely changed policy must use a new "
                        f"policy_id; it cannot reuse an existing id with different content."
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def _check_receipt_consistency(self) -> None:
        """Cross-checks the DB's current calls_reserved against the
        independent receipt file. If the receipt remembers a HIGHER
        value than the DB currently shows, the DB was lost/reset --
        fail closed rather than silently treating it as a fresh start.
        """
        calls_reserved, _ = self.get_counts()
        receipt_file = _receipt_path(self.db_path)
        receipt_data = {}
        if receipt_file.exists():
            try:
                receipt_data = json.loads(receipt_file.read_text())
            except (OSError, json.JSONDecodeError) as exc:
                raise StateLossSuspectedError(
                    f"receipt file {receipt_file} exists but is unreadable/corrupt ({exc}) -- "
                    f"refusing to proceed (fail-closed) rather than ignoring it."
                )
            last_known = receipt_data.get(self.policy_id)
            if last_known is not None and calls_reserved < last_known:
                raise StateLossSuspectedError(
                    f"policy_id={self.policy_id!r}: db shows calls_reserved={calls_reserved}, "
                    f"but the receipt file last recorded {last_known}. The SQLite state appears "
                    f"to have been lost, deleted, or replaced with an earlier/empty copy. This is "
                    f"never auto-repaired or reset -- it requires manual review."
                )
        self._write_receipt(receipt_data, calls_reserved)

    def _write_receipt(self, receipt_data: dict, calls_reserved: int) -> None:
        receipt_file = _receipt_path(self.db_path)
        existing = receipt_data.get(self.policy_id, -1)
        receipt_data[self.policy_id] = max(existing, calls_reserved)
        receipt_existed_before = receipt_file.exists()
        _atomic_write_json(receipt_file, receipt_data)
        if not receipt_existed_before:
            try:
                os.chmod(receipt_file, _USER_ONLY_FILE_MODE)
            except OSError:
                pass

    def _verify_consistency(self, conn) -> Tuple[int, int]:
        row = conn.execute(
            "SELECT calls_reserved, rounds_reserved FROM policy_budget WHERE policy_id=?",
            (self.policy_id,),
        ).fetchone()
        if row is None:
            raise AuditConsistencyError(f"policy_id={self.policy_id!r} has no budget row")
        calls_reserved, rounds_reserved = row
        actual_count = conn.execute(
            "SELECT COUNT(*) FROM call_reservations WHERE policy_id=?", (self.policy_id,)
        ).fetchone()[0]
        if actual_count != calls_reserved:
            raise AuditConsistencyError(
                f"calls_reserved counter ({calls_reserved}) does not match the actual number "
                f"of reservation rows on record ({actual_count}) for policy_id={self.policy_id!r} "
                f"-- refusing further calls (fail-closed) until this is manually resolved."
            )
        return calls_reserved, rounds_reserved

    def reserve_call(self, round_number: int, reservation_id: str) -> None:
        """Atomically: verifies counter/audit-row consistency, checks
        both the call and round budgets, and -- only if everything
        passes -- inserts the reservation row and increments both
        counters, all within one transaction. Raises and rolls back on
        any violation; nothing is ever partially applied."""
        if not is_token(reservation_id):
            raise AuditSchemaError("reservation_id must be an opaque token (no free text)")
        with _connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                calls_reserved, rounds_reserved = self._verify_consistency(conn)
                if self.expires_at is not None and self._now_fn() >= self.expires_at:
                    conn.rollback()
                    raise PolicyExpiredError(f"policy expired at {self.expires_at.isoformat()}")
                if calls_reserved >= self.max_codex_calls:
                    conn.rollback()
                    raise CallBudgetExceededError(f"max_codex_calls={self.max_codex_calls} exceeded")
                if rounds_reserved >= self.max_review_rounds:
                    conn.rollback()
                    raise RoundBudgetExceededError(f"max_review_rounds={self.max_review_rounds} exceeded")

                conn.execute(
                    "INSERT INTO call_reservations "
                    "(reservation_id, policy_id, round_number, reserved_at, status) "
                    "VALUES (?, ?, ?, ?, 'reserved')",
                    (reservation_id, self.policy_id, round_number, _now()),
                )
                conn.execute(
                    "UPDATE policy_budget SET calls_reserved = calls_reserved + 1, "
                    "rounds_reserved = rounds_reserved + 1 WHERE policy_id=?",
                    (self.policy_id,),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        # Update the receipt only after a successful commit, outside
        # the SQLite transaction (the receipt is a separate file and
        # cannot be made transactionally atomic with it -- see
        # docs/manual_recovery_procedure.md for the exact residual gap
        # this leaves if a process is killed in the narrow window
        # between the commit above and this update completing).
        #
        # Critically: a failure in THIS block must never propagate out
        # of reserve_call(). The SQLite transaction already committed
        # above -- the call is real and consumed. If this receipt
        # update raised here, the caller would see reserve_call()
        # raise and could reasonably (but wrongly) conclude the
        # reservation never happened and that a retry is free. It is
        # not: retrying would consume a second call for what is really
        # still the first one. So a receipt-update failure is
        # swallowed and recorded as a best-effort audit event instead
        # of being allowed to look like the reservation itself failed.
        try:
            new_calls_reserved, _ = self.get_counts()
            receipt_file = _receipt_path(self.db_path)
            receipt_data = {}
            if receipt_file.exists():
                try:
                    receipt_data = json.loads(receipt_file.read_text())
                except (OSError, json.JSONDecodeError):
                    receipt_data = {}
            self._write_receipt(receipt_data, new_calls_reserved)
        except Exception as exc:
            try:
                self.record_audit(
                    "receipt_update_failed",
                    {"reservation_id": reservation_id, "error_type": type(exc).__name__},
                )
            except Exception:
                pass  # even audit logging failing here must not mask the successful reservation

    def resolve_call(self, reservation_id: str, status: str) -> None:
        """Updates a reservation's terminal status (e.g. 'succeeded',
        'mismatched', 'failed'). Never touches the counters -- the call
        and round were already consumed at reservation time and are
        never refunded here."""
        if status not in RESERVATION_STATUSES:
            raise AuditSchemaError(f"reservation status must be one of {RESERVATION_STATUSES}")
        with _connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE call_reservations SET status=?, resolved_at=? WHERE reservation_id=?",
                    (status, _now(), reservation_id),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def get_reservation_status(self, reservation_id: str) -> Optional[str]:
        with _connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT status FROM call_reservations WHERE reservation_id=?", (reservation_id,)
            ).fetchone()
            return row[0] if row else None

    def record_audit(self, event: str, detail: dict) -> None:
        """Schema validation (audit.validate_audit_detail) happens before
        the connection is even opened, so a non-conforming entry can
        never leave a half-written audit row -- and record_audit itself
        raises (fail-closed) rather than silently dropping the event if
        validation or the write fails for any reason."""
        safe_detail = validate_audit_detail(event, detail)
        with _connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO audit_log (policy_id, timestamp, event, detail_json) VALUES (?, ?, ?, ?)",
                    (self.policy_id, _now(), event, json.dumps(safe_detail)),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def get_counts(self) -> Tuple[int, int]:
        with _connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT calls_reserved, rounds_reserved FROM policy_budget WHERE policy_id=?",
                (self.policy_id,),
            ).fetchone()
            return (row[0], row[1]) if row else (0, 0)

    def export_audit(self) -> list:
        with _connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT sequence, timestamp, event, detail_json FROM audit_log "
                "WHERE policy_id=? ORDER BY sequence",
                (self.policy_id,),
            ).fetchall()
            return [
                {"sequence": r[0], "timestamp": r[1], "event": r[2], "detail": json.loads(r[3])}
                for r in rows
            ]
