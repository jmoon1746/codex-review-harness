import uuid
from pathlib import Path

from codex_harness.models import REVIEWER_MODEL
from codex_harness.policy import ApprovalPolicy
from codex_harness.state import HarnessState
from codex_harness.workspace import IsolatedWorkspace, build_review_workspace

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SAMPLE_PROJECT_ROOT = FIXTURES_DIR / "sample_project"
POLICY_FIXTURES_DIR = FIXTURES_DIR / "policy_json"


def make_policy(
    max_codex_calls: int = 2,
    max_review_rounds: int = 2,
    allowed_relative_paths=None,
    policy_id=None,
    requested_model_id=None,
    **overrides,
) -> ApprovalPolicy:
    defaults = dict(
        policy_id=policy_id or f"test-policy-{uuid.uuid4().hex}",
        approved_at="2026-10-25T00:00:00+00:00",
        approved_by="user",
        project_root=SAMPLE_PROJECT_ROOT,
        allowed_relative_paths=tuple(allowed_relative_paths) if allowed_relative_paths is not None else ("src/sample.py",),
        network_policy="restricted",
        sandbox_mode="read-only",
        requested_model_id=requested_model_id or REVIEWER_MODEL.model_id,
        max_codex_calls=max_codex_calls,
        max_review_rounds=max_review_rounds,
        budget_is_hard_guarantee=False,
        max_budget_usd_estimate=None,
        per_call_timeout_seconds=300,
        install_permission=False,
        git_permission=False,
        deploy_permission=False,
        api_key_billing_permission=False,
    )
    defaults.update(overrides)
    return ApprovalPolicy(**defaults)


def make_state(tmp_dir, policy: ApprovalPolicy) -> HarnessState:
    db_path = Path(tmp_dir) / f"harness-{uuid.uuid4().hex}.db"
    return HarnessState(db_path=db_path, policy=policy)


def make_workspace(tmp_dir, policy: ApprovalPolicy) -> IsolatedWorkspace:
    return build_review_workspace(policy, Path(tmp_dir) / "workspace")
