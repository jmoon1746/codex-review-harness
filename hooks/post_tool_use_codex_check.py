#!/usr/bin/env python3
"""PostToolUse hook for the `Bash` tool.

Registered ONLY in this repository's own `.claude/settings.json` (Phase E2) -- see hooks/README.md.

Does NOT depend on any PostToolUse-specific result/exit-code field,
because the official Claude Code hooks reference does not document
one for this event (checked directly; NOT_VERIFIED, not assumed).
Instead it independently re-reads the harness's own SQLite state after
a codex-related Bash command ran, and surfaces a short note via the
documented `additionalContext` output field. This is a secondary,
informational checkpoint -- the real enforcement is PreToolUse (which
runs before the command) plus storage.py's own atomic transaction
(which runs inside the real call itself, in Phase E).
"""
import json
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from codex_harness.hook_support import post_check_codex_command  # noqa: E402


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read())
    except Exception:
        return 0  # nothing safe to check; PreToolUse is the real gate

    if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
        return 0

    tool_input = payload.get("tool_input")
    command = tool_input.get("command", "") if isinstance(tool_input, dict) else ""

    note = post_check_codex_command(command)
    if note is not None:
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": note,
            }
        }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
