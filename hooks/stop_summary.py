#!/usr/bin/env python3
"""Stop hook -- NOT REGISTERED ANYWHERE, see hooks/README.md.

Session-end budget summary. Only emits a message if
CODEX_HARNESS_POLICY_PATH / CODEX_HARNESS_DB_PATH are configured for
this session; otherwise does nothing.
"""
import json
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from codex_harness.hook_support import session_end_summary  # noqa: E402


def main() -> int:
    try:
        sys.stdin.read()  # consume stdin; Stop's own fields are not needed here
    except Exception:
        pass

    summary = session_end_summary()
    if summary:
        print(json.dumps({"systemMessage": summary}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
