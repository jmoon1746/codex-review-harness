"""Review-budget envelopes: the user approves a bounded review budget once, the loop runs inside it.

Why: per-call approval broke the fix → re-review loop on every round, although the user's real decisions
(scope, how many calls, how long) do not change between rounds. An envelope fixes those decisions up front:

  - policy.approval_mode == "envelope": review-only, explicit file list, 1..ENVELOPE_MAX_CALLS calls, expires
    within ENVELOPE_MAX_DAYS (policy.py validates this).
  - `review-harness envelope-approve --policy P --state-db D` records the approval. The PreToolUse hook ALWAYS
    answers "ask" for that command and shows the summary, so the receipt only exists after the user clicked
    approve in Claude Code's permission prompt.
  - `review --run R --real` is then allowed without a prompt only while every condition below holds; otherwise
    the hook falls back to "ask" (per-call approval). Conditions:
      receipt matches the policy content hash · policy not expired · calls left in the SQLite budget ·
      run created under that exact policy and waiting for a review · no Critical/High finding that was
      rejected or deferred (that is the user's decision) · the run has not stopped.

Threat model: same as the rest of the hook layer (docs/hook_and_state_threat_model.md) — it prevents mistakes
and silent drift by a cooperative agent; it is not a defence against someone deliberately editing the receipt
file. The SQLite budget and the RealCodexClient env gate still bound the damage.
"""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Tuple

from codex_harness.exceptions import RunStateError
from codex_harness.orchestrator import AWAITING_REVIEW, _read_run, finding_dispositions
from codex_harness.policy import ApprovalPolicy, load_policy
from codex_harness.state import HarnessState

RECEIPT_SUFFIX = ".envelope_approval.json"


def receipt_path(state_db: Path) -> Path:
    return Path(str(state_db) + RECEIPT_SUFFIX)


def summary(policy: ApprovalPolicy) -> Dict:
    """What the user sees in the approval prompt — counts and limits, never file contents."""
    return {"policy_id": policy.policy_id, "approval_mode": policy.approval_mode,
            "max_codex_calls": policy.max_codex_calls, "max_review_rounds": policy.max_review_rounds,
            "expires_at": policy.expires_at, "allowed_files": len(policy.allowed_relative_paths),
            "project_root": str(policy.project_root), "model": policy.requested_model_id}


def record_approval(policy_path: Path, state_db: Path) -> Dict:
    policy = load_policy(Path(policy_path))
    if policy.approval_mode != "envelope":
        raise RunStateError("policy approval_mode is not 'envelope'")
    if policy.is_expired():
        raise RunStateError("policy already expired")
    HarnessState(Path(state_db), policy)              # binds policy_id ↔ content hash in the state DB
    receipt = {"policy_id": policy.policy_id, "policy_content_hash": policy.content_hash(),
               "approved_at": datetime.now(timezone.utc).isoformat(),
               "approved_via": "envelope-approve (Claude Code permission prompt)", **summary(policy)}
    path = receipt_path(state_db)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(receipt, indent=2))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return receipt


def check_run(run_dir: Path) -> Tuple[bool, str, Dict]:
    """(allowed, reason, detail) for one automatic real review of this run. Never raises."""
    try:
        run = _read_run(Path(run_dir))
        data = run.data
        policy = load_policy(Path(data["policy_path"]))
        if policy.approval_mode != "envelope":
            return False, "per_call_policy", {}
        digest = policy.content_hash()
        if digest != data.get("policy_content_hash"):
            return False, "policy_changed_since_run_start", {}
        try:
            receipt = json.loads(receipt_path(Path(data["state_db"])).read_text())
        except (OSError, json.JSONDecodeError):
            return False, "envelope_not_approved", {}
        if receipt.get("policy_content_hash") != digest or receipt.get("policy_id") != policy.policy_id:
            return False, "envelope_receipt_mismatch", {}
        if policy.is_expired():
            return False, "envelope_expired", {}
        used = HarnessState(Path(data["state_db"]), policy).codex_calls_made
        if used >= policy.max_codex_calls:
            return False, "envelope_budget_exhausted", {"calls_used": used}
        if run.status != AWAITING_REVIEW:
            return False, "run_not_waiting_for_review", {"status": run.status}
        needs_user = [x["id"] for x in finding_dispositions(data)
                      if x["blocking"] and x["disposition"] in ("rejected", "deferred")]
        if needs_user:
            return False, "blocking_finding_rejected_or_deferred_needs_user", {"findings": needs_user}
        return True, "envelope_approved_review", {"calls_used": used, "max_codex_calls": policy.max_codex_calls}
    except Exception as exc:  # fail-closed to "ask", never to "allow"
        return False, "envelope_check_failed", {"error_type": type(exc).__name__}
