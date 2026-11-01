import json
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

from codex_harness.exceptions import PolicySchemaError, PolicyValidationError
from codex_harness.fingerprint import stable_hash
from codex_harness.models import REVIEWER_MODEL

ALLOWED_NETWORK_POLICY = "restricted"
ALLOWED_SANDBOX_MODE = "read-only"

_REQUIRED_TOP_KEYS = ("policy_id", "approved_at", "approved_by", "scope", "limits", "permissions", "requested_model_id")
_REQUIRED_SCOPE_KEYS = ("project_root", "allowed_relative_paths", "network_policy", "sandbox_mode")
_REQUIRED_LIMIT_KEYS = ("max_codex_calls", "max_review_rounds", "budget_is_hard_guarantee", "per_call_timeout_seconds")
_REQUIRED_PERMISSION_KEYS = ("install", "git", "deploy", "api_key_billing")


def _is_int_not_bool(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_policy_schema(data: dict) -> None:
    """Full shape/type validation of a policy JSON document, performed
    BEFORE any ApprovalPolicy is constructed. A malformed or
    wrong-typed document raises PolicySchemaError with a specific
    message, rather than letting a raw KeyError/TypeError propagate."""
    if not isinstance(data, dict):
        raise PolicySchemaError("policy document must be a JSON object")

    for key in _REQUIRED_TOP_KEYS:
        if key not in data:
            raise PolicySchemaError(f"missing required top-level key: {key!r}")

    for key in ("policy_id", "approved_at", "approved_by", "requested_model_id"):
        if not isinstance(data[key], str) or not data[key].strip():
            raise PolicySchemaError(f"{key} must be a non-empty string")

    scope = data["scope"]
    if not isinstance(scope, dict):
        raise PolicySchemaError("scope must be a JSON object")
    for key in _REQUIRED_SCOPE_KEYS:
        if key not in scope:
            raise PolicySchemaError(f"missing required scope key: {key!r}")
    if not isinstance(scope["project_root"], str) or not scope["project_root"].strip():
        raise PolicySchemaError("scope.project_root must be a non-empty string")
    if not isinstance(scope["allowed_relative_paths"], list):
        raise PolicySchemaError("scope.allowed_relative_paths must be a list")
    for i, entry in enumerate(scope["allowed_relative_paths"]):
        if not isinstance(entry, str) or not entry.strip():
            raise PolicySchemaError(f"scope.allowed_relative_paths[{i}] must be a non-empty string")
    if scope["network_policy"] != ALLOWED_NETWORK_POLICY:
        raise PolicySchemaError(f"scope.network_policy must be {ALLOWED_NETWORK_POLICY!r}")
    if scope["sandbox_mode"] != ALLOWED_SANDBOX_MODE:
        raise PolicySchemaError(f"scope.sandbox_mode must be {ALLOWED_SANDBOX_MODE!r}")

    limits = data["limits"]
    if not isinstance(limits, dict):
        raise PolicySchemaError("limits must be a JSON object")
    for key in _REQUIRED_LIMIT_KEYS:
        if key not in limits:
            raise PolicySchemaError(f"missing required limits key: {key!r}")
    if not _is_int_not_bool(limits["max_codex_calls"]) or limits["max_codex_calls"] < 0:
        raise PolicySchemaError("limits.max_codex_calls must be a non-negative integer")
    if not _is_int_not_bool(limits["max_review_rounds"]) or limits["max_review_rounds"] < 0:
        raise PolicySchemaError("limits.max_review_rounds must be a non-negative integer")
    if not isinstance(limits["budget_is_hard_guarantee"], bool):
        raise PolicySchemaError("limits.budget_is_hard_guarantee must be a boolean")
    if limits["budget_is_hard_guarantee"]:
        raise PolicySchemaError("limits.budget_is_hard_guarantee must be false")
    if "max_budget_usd_estimate" in limits and limits["max_budget_usd_estimate"] is not None:
        est = limits["max_budget_usd_estimate"]
        if not isinstance(est, (int, float)) or isinstance(est, bool):
            raise PolicySchemaError("limits.max_budget_usd_estimate must be a number or null")
    if not _is_int_not_bool(limits["per_call_timeout_seconds"]) or limits["per_call_timeout_seconds"] <= 0:
        raise PolicySchemaError("limits.per_call_timeout_seconds must be a positive integer")

    permissions = data["permissions"]
    if not isinstance(permissions, dict):
        raise PolicySchemaError("permissions must be a JSON object")
    for key in _REQUIRED_PERMISSION_KEYS:
        if key not in permissions:
            raise PolicySchemaError(f"missing required permissions key: {key!r}")
        if not isinstance(permissions[key], bool):
            raise PolicySchemaError(f"permissions.{key} must be a boolean")


@dataclass(frozen=True)
class ApprovalPolicy:
    """A single, explicitly user-approved policy envelope.

    All fields use immutable types (str, Path, tuple, int, float, bool)
    so that -- unlike a plain frozen dataclass wrapping a `list` --
    there is no mutable container an external reference could alter
    after validation has already passed.

    `content_hash()` lets a budget store detect tampering: if the same
    policy_id is ever seen again with a different content hash, that is
    treated as an unapproved change, not an update (see
    PolicyTamperedError).
    """

    policy_id: str
    approved_at: str
    approved_by: str
    project_root: Path
    allowed_relative_paths: Tuple[str, ...]
    network_policy: str
    sandbox_mode: str
    requested_model_id: str
    max_codex_calls: int
    max_review_rounds: int
    budget_is_hard_guarantee: bool
    max_budget_usd_estimate: Optional[float]
    per_call_timeout_seconds: int
    install_permission: bool
    git_permission: bool
    deploy_permission: bool
    api_key_billing_permission: bool

    def __post_init__(self):
        if self.network_policy != ALLOWED_NETWORK_POLICY:
            raise PolicyValidationError(
                f"network_policy must be {ALLOWED_NETWORK_POLICY!r}, got {self.network_policy!r}"
            )
        if self.sandbox_mode != ALLOWED_SANDBOX_MODE:
            raise PolicyValidationError(
                f"sandbox_mode must be {ALLOWED_SANDBOX_MODE!r}, got {self.sandbox_mode!r}"
            )
        if self.install_permission:
            raise PolicyValidationError("install_permission must be False in Phase A~C")
        if self.git_permission:
            raise PolicyValidationError("git_permission must be False in Phase A~C")
        if self.deploy_permission:
            raise PolicyValidationError("deploy_permission must be False in Phase A~C")
        if self.api_key_billing_permission:
            raise PolicyValidationError("api_key_billing_permission must be False in Phase A~C")
        if self.max_codex_calls < 0 or self.max_review_rounds < 0:
            raise PolicyValidationError("max_codex_calls / max_review_rounds must be >= 0")
        if self.budget_is_hard_guarantee:
            raise PolicyValidationError(
                "budget_is_hard_guarantee must be False -- Codex CLI exposes no "
                "spend/budget-cap flag, so a dollar ceiling can never be a hard "
                "guarantee (see README.md)"
            )
        if not isinstance(self.allowed_relative_paths, tuple):
            raise PolicyValidationError("allowed_relative_paths must be a tuple, not a mutable list")
        for entry in self.allowed_relative_paths:
            if not entry or not entry.strip():
                raise PolicyValidationError("allowed_relative_paths entries must be non-empty")
        if self.requested_model_id != REVIEWER_MODEL.model_id:
            raise PolicyValidationError(
                f"requested_model_id {self.requested_model_id!r} does not match the "
                f"harness's target reviewer model {REVIEWER_MODEL.model_id!r} -- a "
                f"policy may not silently retarget the model"
            )

    def content_hash(self) -> str:
        return stable_hash(
            self.policy_id,
            self.approved_at,
            self.approved_by,
            str(self.project_root),
            "|".join(self.allowed_relative_paths),
            self.network_policy,
            self.sandbox_mode,
            self.requested_model_id,
            str(self.max_codex_calls),
            str(self.max_review_rounds),
            str(self.budget_is_hard_guarantee),
            str(self.max_budget_usd_estimate),
            str(self.per_call_timeout_seconds),
            str(self.install_permission),
            str(self.git_permission),
            str(self.deploy_permission),
            str(self.api_key_billing_permission),
        )


def load_policy(path: Path) -> ApprovalPolicy:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    validate_policy_schema(data)
    return ApprovalPolicy(
        policy_id=data["policy_id"],
        approved_at=data["approved_at"],
        approved_by=data["approved_by"],
        project_root=Path(data["scope"]["project_root"]),
        allowed_relative_paths=tuple(data["scope"]["allowed_relative_paths"]),
        network_policy=data["scope"]["network_policy"],
        sandbox_mode=data["scope"]["sandbox_mode"],
        requested_model_id=data["requested_model_id"],
        max_codex_calls=data["limits"]["max_codex_calls"],
        max_review_rounds=data["limits"]["max_review_rounds"],
        budget_is_hard_guarantee=data["limits"]["budget_is_hard_guarantee"],
        max_budget_usd_estimate=data["limits"].get("max_budget_usd_estimate"),
        per_call_timeout_seconds=data["limits"]["per_call_timeout_seconds"],
        install_permission=data["permissions"]["install"],
        git_permission=data["permissions"]["git"],
        deploy_permission=data["permissions"]["deploy"],
        api_key_billing_permission=data["permissions"]["api_key_billing"],
    )
