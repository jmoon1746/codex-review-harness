from dataclasses import dataclass
from typing import Dict, List, Optional


@dataclass(frozen=True)
class Finding:
    severity: str   # "Critical" | "High" | "Medium" | "Low"
    file: str
    summary: str
    evidence: str


@dataclass(frozen=True)
class ReviewRequest:
    request_id: str
    round_number: int
    diff_text: str
    context_summary: str
    review_workspace: str
    requested_model: str
    timeout_seconds: int = 300


@dataclass(frozen=True)
class ReviewResponse:
    request_id: str
    success: bool
    model_id_used: Optional[str]
    model_id_matches_requested: bool
    findings: List[Finding]
    raw_output_excerpt: str
    token_usage: Dict[str, int]
    duration_ms: int
    sandbox_confirmed: Dict[str, str]
    error: Optional[str] = None


def has_blocking_findings(response: ReviewResponse) -> bool:
    """Critical/High findings must never be reported as a clean success."""
    return any(f.severity in ("Critical", "High") for f in response.findings)
