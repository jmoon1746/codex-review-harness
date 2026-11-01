"""Read-only diagnostic helper for manual incident recovery.

`diagnose()` NEVER writes, resets, or repairs anything -- it only
reports the current state of every signal a human needs in order to
manually reconstruct history after a `StateLossSuspectedError` or
`AuditConsistencyError`. See docs/manual_recovery_procedure.md for the
actual (manual, deliberate, out-of-band) recovery steps this is meant
to support.
"""
import json
import sqlite3
from pathlib import Path
from typing import Optional

from codex_harness.storage import _receipt_path


def diagnose(db_path: Path, policy_id: str) -> dict:
    db_path = Path(db_path)
    report = {"db_path": str(db_path), "policy_id": policy_id}

    report["db_file_exists"] = db_path.exists()
    if db_path.exists():
        try:
            conn = sqlite3.connect(str(db_path))
            try:
                row = conn.execute(
                    "SELECT calls_reserved, rounds_reserved, policy_content_hash, "
                    "max_codex_calls, max_review_rounds FROM policy_budget WHERE policy_id=?",
                    (policy_id,),
                ).fetchone()
                report["policy_budget_row"] = (
                    {
                        "calls_reserved": row[0],
                        "rounds_reserved": row[1],
                        "policy_content_hash": row[2],
                        "max_codex_calls": row[3],
                        "max_review_rounds": row[4],
                    }
                    if row else None
                )
                report["call_reservations_count"] = conn.execute(
                    "SELECT COUNT(*) FROM call_reservations WHERE policy_id=?", (policy_id,)
                ).fetchone()[0]
                report["call_reservations_by_status"] = dict(conn.execute(
                    "SELECT status, COUNT(*) FROM call_reservations WHERE policy_id=? GROUP BY status",
                    (policy_id,),
                ).fetchall())
                report["audit_log_count"] = conn.execute(
                    "SELECT COUNT(*) FROM audit_log WHERE policy_id=?", (policy_id,)
                ).fetchone()[0]
            finally:
                conn.close()
        except Exception as exc:
            report["db_read_error"] = f"{type(exc).__name__}: {exc}"

    receipt_file = _receipt_path(db_path)
    report["receipt_file_path"] = str(receipt_file)
    report["receipt_file_exists"] = receipt_file.exists()
    if receipt_file.exists():
        try:
            receipt_data = json.loads(receipt_file.read_text())
            report["receipt_last_known"] = receipt_data.get(policy_id)
        except Exception as exc:
            report["receipt_read_error"] = f"{type(exc).__name__}: {exc}"

    signals = [
        v
        for v in (
            (report.get("policy_budget_row") or {}).get("calls_reserved"),
            report.get("call_reservations_count"),
            report.get("receipt_last_known"),
        )
        if v is not None
    ]
    report["conservative_reconstructed_minimum"] = max(signals) if signals else None
    report["signals_agree"] = (len(set(signals)) <= 1) if signals else None

    return report


def format_report(report: dict) -> str:
    """Human-readable rendering of diagnose()'s output, for manual
    review -- still read-only, produces text only."""
    lines = [
        f"policy_id: {report['policy_id']}",
        f"db_path: {report['db_path']} (exists={report['db_file_exists']})",
    ]
    if "db_read_error" in report:
        lines.append(f"  DB READ ERROR: {report['db_read_error']}")
    if report.get("policy_budget_row"):
        row = report["policy_budget_row"]
        lines.append(
            f"  policy_budget: calls_reserved={row['calls_reserved']}/{row['max_codex_calls']}, "
            f"rounds_reserved={row['rounds_reserved']}/{row['max_review_rounds']}"
        )
    lines.append(f"  call_reservations_count: {report.get('call_reservations_count')}")
    lines.append(f"  call_reservations_by_status: {report.get('call_reservations_by_status')}")
    lines.append(f"  audit_log_count: {report.get('audit_log_count')}")
    lines.append(
        f"receipt_file: {report['receipt_file_path']} (exists={report['receipt_file_exists']}, "
        f"last_known={report.get('receipt_last_known')})"
    )
    if "receipt_read_error" in report:
        lines.append(f"  RECEIPT READ ERROR: {report['receipt_read_error']}")
    lines.append(f"signals_agree: {report.get('signals_agree')}")
    lines.append(f"conservative_reconstructed_minimum: {report.get('conservative_reconstructed_minimum')}")
    return "\n".join(lines)
