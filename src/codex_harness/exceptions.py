class HarnessError(Exception):
    """Base class for all codex-review-harness errors."""


class PolicyValidationError(HarnessError):
    """Raised when an ApprovalPolicy violates a semantic invariant
    (e.g. install/git/deploy permission True, non-restricted network,
    requested_model_id not matching the harness's target model)."""


class PolicySchemaError(HarnessError):
    """Raised when a policy JSON document is missing required keys or
    has a wrong-typed value -- raised before any ApprovalPolicy is
    constructed, so a malformed file never reaches semantic validation
    with a confusing KeyError/TypeError."""


class PolicyTamperedError(HarnessError):
    """Raised when a policy_id is reused with different approved
    content than what is on record in the budget store. A changed
    policy must use a new policy_id -- reusing an id with different
    content is treated as tampering, not an update."""


class AuditConsistencyError(HarnessError):
    """Raised when the budget store's call counter does not match the
    actual number of reservation rows on record. Fail-closed: no further
    reservation is granted until this is understood and resolved by a
    human, not auto-repaired."""


class CallBudgetExceededError(HarnessError):
    """Raised when max_codex_calls would be exceeded. Raised BEFORE any
    client.review() call -- the call itself never happens."""


class RoundBudgetExceededError(HarnessError):
    """Raised when max_review_rounds would be exceeded. Raised BEFORE any
    client.review() call."""


class AuditSchemaError(HarnessError):
    """Raised when an audit entry does not match the allowlisted event
    schema (unknown event, field outside the allowlist, or a value of
    the wrong kind). Nothing is written -- the audit log only ever
    holds minimum operational metadata, never free text."""


class ModelMismatchError(HarnessError):
    """Raised when a Codex response reports a model id other than the
    one requested. The call still counts against the budget and is
    still recorded in the audit trail -- it already happened."""


class RealExecutionDisabledError(HarnessError):
    """Raised by RealCodexClient unless both enable_real_execution=True
    and CODEX_HARNESS_PHASE_E_ACTIVE=1 are set (each a separate,
    explicit user approval)."""


class CodexTimeoutError(HarnessError):
    """Raised when a real `codex exec` subprocess exceeds the policy's
    per_call_timeout_seconds. The reservation is still consumed."""


class CodexExecutableNotFoundError(HarnessError):
    """Raised when the `codex` executable cannot be located. Raised
    before any subprocess is started."""


class ForbiddenPathError(HarnessError):
    """Raised when a requested file path escapes project_root, is not
    in the policy's allowlist, or when a review workspace is (or
    contains, or is an ancestor of) the original project root."""


class SandboxStateUnverifiedError(HarnessError):
    """Raised when the Codex sandbox state cannot be confirmed as
    restricted before a real call (Phase E concern; defined here so the
    contract is already in place)."""


class HookInputError(HarnessError):
    """Raised when a hook's own stdin JSON payload is malformed or
    missing fields the hook relies on. Hook scripts catch this and
    deny/fail closed -- they never guess a default shape."""


class StateLossSuspectedError(AuditConsistencyError):
    """Raised when the SQLite budget store's counters are lower than an
    independent receipt file's last known value for the same
    policy_id -- the strongest signal available that the .db file was
    deleted, replaced, or otherwise lost and silently recreated from
    empty. Fail-closed: this is never auto-repaired or reset."""


class RunStateError(HarnessError):
    """Raised by the review-loop orchestrator when a command is not
    valid for the run's current status (e.g. `triage` before `review`,
    anything after the run reached a terminal status), or when the run
    file / triage input is malformed. Nothing is changed."""


class PolicyExpiredError(HarnessError):
    """The policy envelope's expires_at has passed. Checked inside the same SQLite transaction
    that reserves a call, so an expired envelope can never reserve budget. Nothing is reserved."""
