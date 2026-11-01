#!/usr/bin/env python3
"""PreToolUse hook for the `Bash` tool.

NOT REGISTERED ANYWHERE. This file sits in `~/codex-review-harness/hooks/`,
not in any `.claude/settings.json` `hooks` block -- Claude Code never
loads or invokes it in this phase. See hooks/README.md for exactly
what activation would require and why it hasn't been done.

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

from codex_harness.hook_support import evaluate_codex_command  # noqa: E402


def _deny(reason: str) -> None:
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }))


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
        return 0  # no JSON needed -- normal permission flow applies
    _deny(decision.reason)
    return 0


if __name__ == "__main__":
    sys.exit(main())
