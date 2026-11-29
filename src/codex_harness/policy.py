import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Tuple

from codex_harness.audit import is_token
from codex_harness.exceptions import PolicySchemaError, PolicyValidationError
from codex_harness.fingerprint import stable_hash
from codex_harness.models import REVIEWER_MODEL

ALLOWED_NETWORK_POLICY = "restricted"
ALLOWED_SANDBOX_MODE = "read-only"

_REQUIRED_TOP_KEYS = ("policy_id", "approved_at", "approved_by", "scope", "limits", "permissions", "requested_model_id")
_REQUIRED_SCOPE_KEYS = ("project_root", "allowed_relative_paths", "network_policy", "sandbox_mode")
_REQUIRED_LIMIT_KEYS = ("max_codex_calls", "max_review_rounds", "budget_is_hard_guarantee", "per_call_timeout_seconds")
_REQUIRED_PERMISSION_KEYS = ("install", "git", "deploy", "api_key_billing")

# --- Envelope v2 (2026-11-12, docs/autonomous_workflow_design.md §4-1) -------------------------
# 사전 승인할 수 있는 행위 범주(허용목록). 삭제·push·Secret·외부 비용·전역 설정·패키지 설치는
# 이 목록에 없으므로 정책에 넣을 수 없다 — 그런 작업은 항상 개별 승인 대상이다.
ALLOWED_ACTION_CLASSES = (
    "code_edit",
    "test_run",
    "docs_edit",
    "codex_review",
    "local_db_additive_migration",
    "local_commit_feature_branch",
)
# 기존(v1) 정책은 리뷰만 다뤘다 — action_classes가 없으면 이 값으로 해석한다.
LEGACY_ACTION_CLASSES = ("codex_review",)
# per_call: 실제 리뷰 호출마다 사용자 확인.
# envelope: 사용자가 승인 프롬프트(`envelope-approve`, Hook이 항상 ask)로 한 번 승인한 리뷰 예산 안에서만
#   자동 진행한다. 리뷰 전용, 명시 파일 목록, 짧은 만료, 작은 호출 상한으로 제한한다(ENVELOPE_*).
ALLOWED_APPROVAL_MODES = ("per_call", "envelope")
ENVELOPE_MAX_CALLS = 4
ENVELOPE_MAX_DAYS = 14
# 정책이 무엇을 쓰든 항상 제외되는 경로(정책으로 끌 수 없다).
MANDATORY_EXCLUDE_GLOBS = (
    ".env", ".env.*", "**/.env", "**/.env.*",
    "data/raw/**", "data/processed/**",
    "**/*secret*", "**/*.pem", "**/*.key", "**/id_rsa*", "**/id_ed25519*",
)


def glob_to_regex(pattern: str) -> "re.Pattern[str]":
    """POSIX 상대 경로용 glob. '**/'는 0개 이상의 디렉터리, '**'는 아무 문자열, '*'·'?'는 '/'를 넘지 않는다."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def matches_any(relative_posix: str, patterns) -> bool:
    return any(glob_to_regex(p).match(relative_posix) for p in patterns)


def _valid_glob(pattern: str) -> bool:
    return bool(pattern.strip()) and not pattern.startswith("/") and ".." not in pattern.split("/")


def parse_expires_at(text: str) -> datetime:
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("expires_at must include a timezone")
    return value.astimezone(timezone.utc)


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
    if not is_token(data["policy_id"]):
        # policy_id is persisted verbatim on every state-DB row and in the
        # receipt file, so it must be an opaque token, never free text.
        raise PolicySchemaError("policy_id must match [A-Za-z0-9_-]{1,64} (opaque token, no free text)")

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

    # --- Envelope v2 선택 항목(없으면 v1과 똑같이 동작) ---
    if "expires_at" in data:
        if not isinstance(data["expires_at"], str):
            raise PolicySchemaError("expires_at must be an ISO 8601 string with timezone")
        try:
            parse_expires_at(data["expires_at"])
        except ValueError as exc:
            raise PolicySchemaError(f"expires_at invalid: {exc}")
    for key in ("include_globs", "exclude_globs"):
        if key in scope:
            if not isinstance(scope[key], list) or not all(isinstance(g, str) and _valid_glob(g) for g in scope[key]):
                raise PolicySchemaError(f"scope.{key} must be a list of relative glob strings (no '..', no leading '/')")
    if "action_classes" in data:
        ac = data["action_classes"]
        if not isinstance(ac, list) or not ac or not all(isinstance(a, str) for a in ac):
            raise PolicySchemaError("action_classes must be a non-empty list of strings")
        unknown = sorted(set(ac) - set(ALLOWED_ACTION_CLASSES))
        if unknown:
            raise PolicySchemaError(f"action_classes not pre-approvable: {unknown}")
    if "approval_mode" in data and data["approval_mode"] not in ALLOWED_APPROVAL_MODES:
        raise PolicySchemaError(f"approval_mode must be one of {ALLOWED_APPROVAL_MODES}")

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
    # Envelope v2 — 모두 기본값이 있어 v1 정책·코드는 그대로 동작한다.
    expires_at: Optional[str] = None
    include_globs: Tuple[str, ...] = ()
    exclude_globs: Tuple[str, ...] = ()
    action_classes: Tuple[str, ...] = ()
    approval_mode: str = "per_call"

    def __post_init__(self):
        if not is_token(self.policy_id):
            raise PolicyValidationError(
                "policy_id must match [A-Za-z0-9_-]{1,64} (opaque token, no free text)"
            )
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
        for name in ("include_globs", "exclude_globs", "action_classes"):
            if not isinstance(getattr(self, name), tuple):
                raise PolicyValidationError(f"{name} must be a tuple, not a mutable list")
        if not all(_valid_glob(g) for g in self.include_globs + self.exclude_globs):
            raise PolicyValidationError("globs must be relative and must not contain '..'")
        if set(self.action_classes) - set(ALLOWED_ACTION_CLASSES):
            raise PolicyValidationError("action_classes contains a class that cannot be pre-approved")
        if len(set(self.action_classes)) != len(self.action_classes):
            raise PolicyValidationError("action_classes must not repeat")
        if self.approval_mode not in ALLOWED_APPROVAL_MODES:
            raise PolicyValidationError(f"approval_mode must be one of {ALLOWED_APPROVAL_MODES}")
        if self.approval_mode == "envelope":
            self._validate_envelope()
        if self.expires_at is not None:
            try:
                parse_expires_at(self.expires_at)
            except ValueError as exc:
                raise PolicyValidationError(f"expires_at invalid: {exc}")
        excluded = [p for p in self.allowed_relative_paths
                    if matches_any(Path(p).as_posix(), MANDATORY_EXCLUDE_GLOBS + self.exclude_globs)]
        if excluded:
            raise PolicyValidationError(f"allowed_relative_paths include excluded paths: {sorted(excluded)}")
        if self.requested_model_id != REVIEWER_MODEL.model_id:
            raise PolicyValidationError(
                f"requested_model_id {self.requested_model_id!r} does not match the "
                f"harness's target reviewer model {REVIEWER_MODEL.model_id!r} -- a "
                f"policy may not silently retarget the model"
            )

    def _validate_envelope(self) -> None:
        """A review budget the user approves once must stay small, short-lived and fixed in scope."""
        if tuple(self.action_classes) != ("codex_review",):
            raise PolicyValidationError("an envelope policy covers reviews only: action_classes must be ['codex_review']")
        if self.include_globs:
            raise PolicyValidationError("an envelope policy needs an explicit file list (no include_globs)")
        if not self.allowed_relative_paths:
            raise PolicyValidationError("an envelope policy needs at least one allowed path")
        if not 0 < self.max_codex_calls <= ENVELOPE_MAX_CALLS:
            raise PolicyValidationError(f"an envelope allows 1..{ENVELOPE_MAX_CALLS} calls")
        if self.expires_at is None:
            raise PolicyValidationError("an envelope policy needs expires_at")
        try:
            approved = parse_expires_at(self.approved_at)
        except ValueError as exc:
            raise PolicyValidationError(f"approved_at invalid: {exc}")
        # Compare the full duration, not `.days`: `.days` truncates, so 14 days 23 hours would pass.
        if parse_expires_at(self.expires_at) - approved > timedelta(days=ENVELOPE_MAX_DAYS):
            raise PolicyValidationError(f"an envelope may not last longer than {ENVELOPE_MAX_DAYS} days")

    @property
    def expires_at_utc(self) -> Optional[datetime]:
        return parse_expires_at(self.expires_at) if self.expires_at else None

    def is_expired(self, now: Optional[datetime] = None) -> bool:
        exp = self.expires_at_utc
        return exp is not None and (now or datetime.now(timezone.utc)) >= exp

    @property
    def effective_action_classes(self) -> Tuple[str, ...]:
        return self.action_classes or LEGACY_ACTION_CLASSES

    @property
    def effective_exclude_globs(self) -> Tuple[str, ...]:
        return MANDATORY_EXCLUDE_GLOBS + self.exclude_globs

    def content_hash(self) -> str:
        # v2 항목은 값이 있을 때만 해시에 넣는다 — v1 정책의 해시(기존 SQLite 상태와 대조됨)가 바뀌지 않게.
        v2 = []
        if self.expires_at is not None:
            v2.append("expires_at=" + self.expires_at)
        if self.include_globs:
            v2.append("include=" + "|".join(self.include_globs))
        if self.exclude_globs:
            v2.append("exclude=" + "|".join(self.exclude_globs))
        if self.action_classes:
            v2.append("actions=" + "|".join(self.action_classes))
        if self.approval_mode != "per_call":
            v2.append("approval_mode=" + self.approval_mode)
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
            *v2,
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
        expires_at=data.get("expires_at"),
        include_globs=tuple(data["scope"].get("include_globs", ())),
        exclude_globs=tuple(data["scope"].get("exclude_globs", ())),
        action_classes=tuple(data.get("action_classes", ())),
        approval_mode=data.get("approval_mode", "per_call"),
    )
