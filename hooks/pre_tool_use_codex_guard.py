#!/usr/bin/env python3
"""PreToolUse hook for the `Bash` tool.

Registered ONLY in this repository's own `.claude/settings.json`
(Phase E2, approved 2026-11-12). Not registered globally or in any other
project. See hooks/README.md.

Reads the standard PreToolUse hook input from stdin, and if the tool
is `Bash` and its command references `codex`, asks
codex_harness.hook_support.evaluate_codex_command() whether to allow
or deny it. For anything else, it does nothing (no stdout, exit 0),
which is the documented "no decision; normal permission flow applies"
behavior.
"""
import json
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from codex_harness.hook_support import ENVELOPE_ALLOW_REASON, evaluate_codex_command  # noqa: E402


def _emit(decision: str, reason: str) -> None:
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": reason,
        }
    }))


def _deny(reason: str) -> None:
    _emit("deny", reason)


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw)
    except Exception:
        # Malformed hook input -- fail closed. We cannot trust input we
        # cannot parse, so this counts as "could be a codex call" and
        # is denied rather than silently let through.
        _deny("malformed_hook_input_fail_closed")
        return 0

    if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
        return 0  # not our concern -- normal permission flow applies

    tool_input = payload.get("tool_input")
    command = tool_input.get("command", "") if isinstance(tool_input, dict) else ""

    decision = evaluate_codex_command(command)
    if decision.permission_decision == "allow":
        if decision.reason == ENVELOPE_ALLOW_REASON:
            # inside a review budget the user approved via envelope-approve: no per-call prompt
            _emit("allow", decision.reason)
        return 0  # otherwise no JSON -- normal permission flow applies
    if decision.permission_decision == "ask":
        _emit("ask", decision.reason)  # user must confirm this one command
        return 0
    _deny(decision.reason)
    return 0


if __name__ == "__main__":
    sys.exit(main())
