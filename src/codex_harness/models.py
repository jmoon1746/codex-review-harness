from dataclasses import dataclass
from enum import Enum


class ModelStatus(str, Enum):
    """Verification tier for a model-identity claim (same scheme used
    throughout the AI Collaboration Evaluation / AI Career Intelligence
    projects)."""

    TARGET_UNVERIFIED = "TARGET_UNVERIFIED"
    CLIENT_METADATA_VERIFIED = "CLIENT_METADATA_VERIFIED"
    NOT_VERIFIED = "NOT_VERIFIED"


class ModelRole(str, Enum):
    ORCHESTRATOR = "orchestrator"   # Claude
    REVIEWER = "reviewer"           # Codex / GPT


@dataclass(frozen=True)
class ModelSpec:
    role: ModelRole
    model_id: str
    identity_status: ModelStatus
    allow_auto_substitution: bool = False


# Both target models are TARGET_UNVERIFIED as of Phase A~C:
#  - claude-opus-5-5: model existence/status VERIFIED via official docs
#    (platform.claude.com, 2026-10-25 fetch: "Active (latest)"), but
#    whether Claude Code's `--model opus` alias actually resolves to
#    this id in THIS environment has not been confirmed by an actual
#    session (would require grepping session JSONL, as was done for
#    Codex in Phase 1C-3). Not yet done -> TARGET_UNVERIFIED.
#  - gpt-6.1-sol: existence confirmed only via a secondary source
#    (TechCrunch, no official OpenAI link found); Codex CLI has no
#    read-only way to confirm acceptance without an actual call.
#    TARGET_UNVERIFIED.
#
# Neither allows auto-substitution. A mismatch between requested and
# actual model id is always treated as an error, never silently
# accepted.
ORCHESTRATOR_MODEL = ModelSpec(
    role=ModelRole.ORCHESTRATOR,
    model_id="claude-opus-5-5",
    identity_status=ModelStatus.TARGET_UNVERIFIED,
    allow_auto_substitution=False,
)

REVIEWER_MODEL = ModelSpec(
    role=ModelRole.REVIEWER,
    model_id="gpt-6.1-sol",
    identity_status=ModelStatus.TARGET_UNVERIFIED,
    allow_auto_substitution=False,
)
