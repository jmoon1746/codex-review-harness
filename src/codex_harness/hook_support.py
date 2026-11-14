"""Core decision logic for the Phase D Claude Code hooks.

Importable directly for unit testing; the thin scripts under
`hooks/` (registered only in this repository's .claude/settings.json
since E2 -- see hooks/README.md) just read stdin JSON, call into this module, and
write stdout JSON.

Design note on the master gate: `evaluate_codex_command()`'s "allow"
path additionally requires the `CODEX_HARNESS_PHASE_E_ACTIVE`
environment variable to literally equal "1" in the HOOK's own
environment. Nothing sets that persistently -- so every direct
codex-related command is denied, regardless of how well it otherwise
matches policy. Real reviews go through the harness CLI instead, which
this module turns into a per-call user prompt ("ask"). The other checks
(compound-command, dangerous flags, sandbox mode, policy existence,
model match, path scope, call budget) all still run and are
independently testable, because Phase E's eventual activation should
not be the thing that first exercises them.

Hooks are a Claude-Code-session-scoped, application-level control.
They have no effect whatsoever on a `codex` command run outside a
Claude Code session (a separate terminal, a cron job, another
program), and they can only see the literal text of the `Bash` tool's
`command` field -- a command that reaches `codex` indirectly (a
Makefile target, a shell alias/function, a wrapper script, another
tool/MCP server) without the literal substring "codex" appearing in
that top-level string is invisible to this module by construction.
See docs/hook_and_state_threat_model.md for the full threat model.
"""
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

from codex_harness.exceptions import PolicyTamperedError
from codex_harness.policy import ApprovalPolicy, load_policy
from codex_harness.state import HarnessState

POLICY_PATH_ENV_VAR = "CODEX_HARNESS_POLICY_PATH"
DB_PATH_ENV_VAR = "CODEX_HARNESS_DB_PATH"
PHASE_E_ACTIVE_ENV_VAR = "CODEX_HARNESS_PHASE_E_ACTIVE"
PHASE_E_ACTIVE_VALUE = "1"

# "codex" as a standalone word -- NOT as part of a path or file name
# such as `codex-review-harness`, `~/.codex`, `codex_harness`, or
# `/opt/homebrew/bin/codex` (the last is caught separately by basename
# below). The earlier `\bcodex\b` matched all of those, which would have
# made the activated PreToolUse hook deny nearly every Bash command that
# merely mentions this repository's own path.
_CODEX_WORD_RE = re.compile(r"(?<![\w./~-])codex(?![\w.-])", re.IGNORECASE)
_TOKEN_TRAILING_PUNCT = ";|&)`'\""
_COMPOUND_SHELL_METACHAR_RE = re.compile(r"(;|&&|\|\||\||`|\$\()")
_DANGEROUS_FLAGS = (
    "--dangerously-bypass-approvals-and-sandbox",
    "--dangerously-bypass-hook-trust",
)


# A command that runs the harness CLI with `--real`, or that assigns
# the Phase E env var, can lead to a real (plan-metered) Codex call
# through a subprocess the hook can no longer see. Such commands get
# "ask" -- Claude Code shows the user a confirmation prompt for every
# one of them, which is how the per-call approval rule is enforced
# mechanically rather than by Claude's own discipline. String matching
# is bypassable (alias, wrapper script); the env-var gate in
# RealCodexClient and the storage budget remain the real enforcement.
_HARNESS_ENTRY_RE = re.compile(r"review-harness|codex_harness\.cli")
_REAL_FLAG_RE = re.compile(r"(?<!\S)--real(?!\S)")
_PHASE_E_ASSIGN_RE = re.compile(r"CODEX_HARNESS_PHASE_E_ACTIVE\s*=")


def command_requests_real_review(command: str) -> bool:
    command = command or ""
    if _PHASE_E_ASSIGN_RE.search(command):
        return True
    return bool(_HARNESS_ENTRY_RE.search(command) and _REAL_FLAG_RE.search(command))


@dataclass(frozen=True)
class HookDecision:
    permission_decision: str  # "allow" | "deny" | "ask"
    reason: str
    detail: dict


def command_references_codex(command: str) -> bool:
    """True if the command mentions `codex` as a standalone word, or
    has any token whose basename is exactly `codex` (a path invocation
    like `/opt/homebrew/bin/codex exec ...`). A command that contains
    the substring "codex" but cannot be tokenized is treated as
    codex-related (fail-closed)."""
    command = command or ""
    if _CODEX_WORD_RE.search(command):
        return True
    if "codex" not in command.lower():
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return True
    return any(
        os.path.basename(token.rstrip(_TOKEN_TRAILING_PUNCT)).lower() == "codex"
        for token in tokens
    )


def command_is_compound(command: str) -> bool:
    """A command containing shell metacharacters that chain/join
    multiple commands cannot be safely decomposed by this module --
    treated conservatively as unverifiable, not as "probably fine"."""
    return bool(_COMPOUND_SHELL_METACHAR_RE.search(command or ""))


def contains_dangerous_flag(command: str) -> bool:
    return any(flag in command for flag in _DANGEROUS_FLAGS)


def extract_flag_value(command: str, *flag_names: str) -> Optional[str]:
    """Best-effort `-m value` / `--model value` / `--model=value` style
    extraction via shlex tokenization. Not a full shell parser --
    deliberately conservative, and returns None (never guesses) on
    anything it cannot confidently tokenize."""
    try:
        tokens = shlex.split(command or "")
    except ValueError:
        return None
    for i, token in enumerate(tokens):
        if token in flag_names and i + 1 < len(tokens):
            return tokens[i + 1]
        for name in flag_names:
            if token.startswith(name + "="):
                return token.split("=", 1)[1]
    return None


def _load_active_policy_and_state() -> Tuple[Optional[ApprovalPolicy], Optional[HarnessState], Optional[HookDecision]]:
    """Returns (policy, state, early_denial). early_denial is non-None
    if policy/state could not be established, in which case policy and
    state are both None and the caller must return early_denial
    immediately."""
    policy_path = os.environ.get(POLICY_PATH_ENV_VAR)
    db_path = os.environ.get(DB_PATH_ENV_VAR)
    if not policy_path or not db_path:
        return None, None, HookDecision("deny", "no_active_policy_configured", {})

    try:
        policy = load_policy(Path(policy_path))
    except Exception as exc:
        return None, None, HookDecision("deny", "policy_load_failed", {"error_type": type(exc).__name__})

    try:
        state = HarnessState(Path(db_path), policy)
    except PolicyTamperedError as exc:
        return None, None, HookDecision("deny", "policy_tampered", {"error_type": type(exc).__name__})
    except Exception as exc:
        return None, None, HookDecision("deny", "state_unavailable_fail_closed", {"error_type": type(exc).__name__})

    return policy, state, None


def evaluate_codex_command(command: str) -> HookDecision:
    """The single decision function the PreToolUse hook script (and its
    unit tests) call. Never raises -- any internal error is itself
    treated as a reason to deny (fail-closed), never to allow."""
    try:
        return _evaluate(command)
    except Exception as exc:
        return HookDecision("deny", "internal_error_fail_closed", {"error_type": type(exc).__name__})


_ENVELOPE_APPROVE_RE = re.compile(r"(?<!\S)envelope-approve(?!\S)")
ENVELOPE_ALLOW_REASON = "envelope_approved_review"


def _strict_real_review_run(command: str) -> Optional[str]:
    """The only shape eligible for envelope auto-approval, token for token:
    `CODEX_HARNESS_PHASE_E_ACTIVE=1 <.../review-harness> review --run <dir> --real` (flags in any order).
    Anything else (extra env vars, extra flags, chaining) returns None → per-call "ask"."""
    if command_is_compound(command):
        return None
    try:
        tokens = shlex.split(command or "")
    except ValueError:
        return None
    if len(tokens) != 6 or tokens[0] != f"{PHASE_E_ACTIVE_ENV_VAR}={PHASE_E_ACTIVE_VALUE}":
        return None
    if os.path.basename(tokens[1]) != "review-harness" or tokens[2] != "review":
        return None
    rest = tokens[3:]
    if sorted(t for t in rest if t.startswith("--")) != ["--real", "--run"]:
        return None
    i = rest.index("--run")
    if i + 1 >= len(rest) or rest[i + 1].startswith("--"):
        return None
    return rest[i + 1]


def _envelope_approve_decision(command: str) -> HookDecision:
    detail = {}
    try:
        from codex_harness import envelope
        path = extract_flag_value(command, "--policy")
        if path:
            detail = envelope.summary(load_policy(Path(path)))
    except Exception as exc:
        detail = {"summary_unavailable": type(exc).__name__}
    text = ", ".join(f"{k}={v}" for k, v in detail.items() if k in (
        "policy_id", "max_codex_calls", "max_review_rounds", "allowed_files", "expires_at"))
    return HookDecision("ask", f"review_budget_envelope_needs_user_approval: {text}", detail)


def _evaluate(command: str) -> HookDecision:
    if _HARNESS_ENTRY_RE.search(command or "") and _ENVELOPE_APPROVE_RE.search(command or ""):
        return _envelope_approve_decision(command)        # always the user's click, never automatic
    if not command_references_codex(command):
        if command_requests_real_review(command):
            run_dir = _strict_real_review_run(command)
            if run_dir:
                from codex_harness import envelope
                ok, reason, detail = envelope.check_run(Path(run_dir))
                if ok:
                    return HookDecision("allow", ENVELOPE_ALLOW_REASON, detail)
                return HookDecision("ask", f"real_codex_review_requires_user_approval ({reason})", detail)
            return HookDecision("ask", "real_codex_review_requires_per_call_user_approval", {})
        return HookDecision("allow", "not_codex_related", {})

    if command_is_compound(command):
        # Only the length, never the command text itself -- a command
        # line can carry arbitrary arguments (tokens, paths, prompts).
        return HookDecision("deny", "compound_command_cannot_verify", {"command_length": len(command or "")})

    if contains_dangerous_flag(command):
        return HookDecision("deny", "dangerous_flag_present", {})

    if extract_flag_value(command, "--add-dir") is not None or "--add-dir" in (command or ""):
        return HookDecision("deny", "add_dir_flag_present", {})

    sandbox_mode = extract_flag_value(command, "-s", "--sandbox")
    if sandbox_mode != "read-only":
        return HookDecision("deny", "sandbox_mode_not_read_only", {"sandbox_mode": sandbox_mode})

    policy, state, early_denial = _load_active_policy_and_state()
    if early_denial is not None:
        return early_denial

    if policy.is_expired():
        return HookDecision("deny", "policy_expired", {})

    requested_model = extract_flag_value(command, "-m", "--model")
    if requested_model != policy.requested_model_id:
        return HookDecision(
            "deny", "model_mismatch",
            {"requested": requested_model, "approved": policy.requested_model_id},
        )

    cwd_arg = extract_flag_value(command, "-C", "--cd")
    if cwd_arg:
        resolved = Path(cwd_arg).resolve()
        project_root = policy.project_root.resolve()
        if resolved == project_root:
            return HookDecision("deny", "targets_project_root_directly", {})
        try:
            project_root.relative_to(resolved)
        except ValueError:
            pass
        else:
            return HookDecision("deny", "targets_ancestor_of_project_root", {})

    try:
        calls_made = state.codex_calls_made
    except Exception as exc:
        return HookDecision("deny", "state_read_failed_fail_closed", {"error_type": type(exc).__name__})

    if calls_made >= policy.max_codex_calls:
        return HookDecision(
            "deny", "call_budget_exhausted",
            {"codex_calls_made": calls_made, "max_codex_calls": policy.max_codex_calls},
        )

    if os.environ.get(PHASE_E_ACTIVE_ENV_VAR) != PHASE_E_ACTIVE_VALUE:
        return HookDecision("deny", "phase_e_not_approved", {})

    return HookDecision("allow", "all_checks_passed", {})


def post_check_codex_command(command: str) -> Optional[str]:
    """PostToolUse support. Deliberately does NOT depend on any
    PostToolUse-specific result/exit-code field, because the official
    Claude Code hooks reference does not document one for this event
    as of this check (NOT_VERIFIED) -- guessing a field name here would
    silently do nothing useful if the guess is wrong. Instead this
    re-reads the harness's own SQLite state independently, which is
    fully verified and does not depend on Claude Code's internal
    schema for tool results."""
    if not command_references_codex(command):
        return None

    policy, state, early_denial = _load_active_policy_and_state()
    if early_denial is not None:
        return f"codex-review-harness post-check: {early_denial.reason}"

    try:
        calls_made = state.codex_calls_made
    except Exception as exc:
        return f"codex-review-harness post-check failed: {type(exc).__name__}"

    return f"codex-review-harness: {calls_made}/{policy.max_codex_calls} Codex calls used after this command."


def session_end_summary() -> Optional[str]:
    """Stop hook support. Returns None (nothing to report) if no
    policy/state is configured for this session at all."""
    policy, state, early_denial = _load_active_policy_and_state()
    if early_denial is not None:
        return None
    try:
        calls_made = state.codex_calls_made
        rounds_completed = state.rounds_completed
    except Exception:
        return None
    return (
        f"codex-review-harness: session ended with {calls_made}/{policy.max_codex_calls} "
        f"Codex calls used, {rounds_completed}/{policy.max_review_rounds} rounds used."
    )
