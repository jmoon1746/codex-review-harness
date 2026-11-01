"""CodexClient interface + implementations.

RealCodexClient is not wired to any subprocess call and always raises --
mirroring the ClaudeAdapter/CodexAdapter pattern used in the
ai-collab-evaluation project's Phase 1A-1 design. There is no approved
real-execution path until Phase E is separately approved.

MockCodexClient is the only implementation actually exercised in
Phase A~C. It never calls subprocess or network.
"""
from typing import List, Optional, Protocol

from codex_harness.exceptions import RealExecutionDisabledError
from codex_harness.models import REVIEWER_MODEL
from codex_harness.schemas import Finding, ReviewRequest, ReviewResponse


class CodexClient(Protocol):
    def review(self, request: ReviewRequest) -> ReviewResponse:
        ...


class RealCodexClient:
    """Defines the contract a future, Phase-E-approved implementation
    would fulfill (shelling out to `codex exec review` / `codex review`
    under the user's existing ChatGPT login). Unconditionally disabled
    here."""

    def review(self, request: ReviewRequest) -> ReviewResponse:
        raise RealExecutionDisabledError(
            "Real Codex execution is disabled until Phase E is separately approved."
        )


class MockCodexClient:
    """Deterministic, offline stand-in. Never calls subprocess or network."""

    def __init__(
        self,
        model_id_used: Optional[str] = None,
        findings: Optional[List[Finding]] = None,
        success: bool = True,
        error: Optional[str] = None,
    ):
        self.model_id_used = model_id_used if model_id_used is not None else REVIEWER_MODEL.model_id
        self.findings = findings or []
        self.success = success
        self.error = error
        self.call_count = 0

    def review(self, request: ReviewRequest) -> ReviewResponse:
        self.call_count += 1
        return ReviewResponse(
            request_id=request.request_id,
            success=self.success,
            model_id_used=self.model_id_used,
            model_id_matches_requested=(self.model_id_used == request.requested_model),
            findings=list(self.findings),
            raw_output_excerpt=f"[MOCK] reviewed round {request.round_number}",
            token_usage={"input_tokens": 100, "output_tokens": 20},
            duration_ms=10,
            sandbox_confirmed={"filesystem": "restricted", "network": "restricted"},
            error=self.error,
        )
