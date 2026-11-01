"""Ties durable policy/budget enforcement, isolated-workspace
verification, and the Codex client together.

The call+round budget is reserved atomically (via HarnessState, backed
by SqliteBudgetStore) BEFORE client.review() is ever invoked -- if the
budget is exhausted, or the audit/counter state is inconsistent, or the
policy was tampered with, client.review() is never called at all.

Once a reservation commits, it is never refunded -- success, model
mismatch, a `success=False` response, or an exception from the client
are all terminal outcomes that get recorded, but none of them give the
call back.
"""
from codex_harness.codex_client import CodexClient
from codex_harness.exceptions import ModelMismatchError
from codex_harness.fingerprint import stable_hash
from codex_harness.models import REVIEWER_MODEL
from codex_harness.policy import ApprovalPolicy
from codex_harness.schemas import ReviewRequest, ReviewResponse
from codex_harness.state import HarnessState
from codex_harness.workspace import IsolatedWorkspace


def submit_review(
    diff_text: str,
    context_summary: str,
    review_workspace: IsolatedWorkspace,
    round_number: int,
    policy: ApprovalPolicy,
    state: HarnessState,
    client: CodexClient,
) -> ReviewResponse:
    if not isinstance(review_workspace, IsolatedWorkspace):
        raise TypeError(
            "review_workspace must be an IsolatedWorkspace produced by "
            "workspace.build_review_workspace() -- a bare path or string is never "
            "accepted here, so the original project root can never be passed directly."
        )
    # IsolatedWorkspace already self-verified at construction; re-verify
    # here too (defense in depth against a stale reference whose
    # on-disk contents changed after construction).
    review_workspace.verify()

    # Raises CallBudgetExceededError / RoundBudgetExceededError /
    # AuditConsistencyError / PolicyTamperedError and reserves nothing
    # if any check fails.
    reservation_id = state.reserve_call(round_number)
    state.record("call_attempted", {"reservation_id": reservation_id, "round_number": round_number})

    request = ReviewRequest(
        request_id=stable_hash("review-request", reservation_id),
        round_number=round_number,
        diff_text=diff_text,
        context_summary=context_summary,
        review_workspace=str(review_workspace.path),
        requested_model=policy.requested_model_id,
        timeout_seconds=policy.per_call_timeout_seconds,
    )

    try:
        response = client.review(request)
        # Defense in depth against the reviewer having written into the
        # workspace despite read-only: any file outside the manifest
        # fails the call (raises ForbiddenPathError).
        review_workspace.verify()
    except Exception as exc:
        state.resolve_call(reservation_id, "failed")
        state.record(
            "call_failed",
            {
                "reservation_id": reservation_id,
                "failure_kind": "client_exception",
                "error_type": type(exc).__name__,
            },
        )
        raise

    if not response.success:
        state.resolve_call(reservation_id, "failed")
        # response.error is free text from Codex and is deliberately not
        # recorded (audit.py: minimum operational metadata only).
        state.record(
            "call_failed",
            {
                "reservation_id": reservation_id,
                "failure_kind": "unsuccessful_response",
                "model_id_used": response.model_id_used,
            },
        )
        return response

    if not response.model_id_matches_requested and not REVIEWER_MODEL.allow_auto_substitution:
        state.resolve_call(reservation_id, "mismatched")
        state.record(
            "model_mismatch",
            {
                "reservation_id": reservation_id,
                "requested": request.requested_model,
                "actual": response.model_id_used,
            },
        )
        raise ModelMismatchError(
            f"Codex returned model_id_used={response.model_id_used!r}, "
            f"expected {request.requested_model!r}, and auto-substitution is disabled."
        )

    state.resolve_call(reservation_id, "succeeded")
    state.record(
        "response_received",
        {
            "reservation_id": reservation_id,
            "success": response.success,
            "model_id_used": response.model_id_used,
            "finding_count": len(response.findings),
        },
    )
    return response
