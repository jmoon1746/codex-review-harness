# Hooks — staged, NOT registered

This directory contains three hook scripts. **None of them are registered
anywhere.** `~/.claude/settings.json` has not been touched, no project's
`.claude/settings.json` has been touched, and no Skill references these
scripts. Claude Code has no way to discover or invoke them as they sit
here — this is the same "staged, not active" pattern used for
`skill/SKILL.md` in Phase C.

## What activation would require (not done)

Activating `pre_tool_use_codex_guard.py` and `post_tool_use_codex_check.py`
would mean adding something like the following to a `.claude/settings.json`
(illustrative only — not applied anywhere):

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "python3 /Users/moon/codex-review-harness/hooks/pre_tool_use_codex_guard.py"
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "python3 /Users/moon/codex-review-harness/hooks/post_tool_use_codex_check.py"
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "python3 /Users/moon/codex-review-harness/hooks/stop_summary.py"
          }
        ]
      }
    ]
  }
}
```

Activation also requires three environment variables to be set in
whatever environment Claude Code (and these hook scripts) run in:

| Variable | Purpose |
|---|---|
| `CODEX_HARNESS_POLICY_PATH` | Path to the approved `ApprovalPolicy` JSON for the current session |
| `CODEX_HARNESS_DB_PATH` | Path to the SQLite budget-store file for the current session |
| `CODEX_HARNESS_PHASE_E_ACTIVE` | Must literally equal `"1"` for `pre_tool_use_codex_guard.py` to ever return `allow` for a codex-related command. Nothing in this project sets this anywhere — see `src/codex_harness/hook_support.py`. |

None of the above has been done. Activating hooks, setting these
variables for real, and registering a real policy/db pair are all
separate, explicitly-future approvals (Phase D activation + Phase E).

## What each hook actually does (logic only, while inactive)

- **`pre_tool_use_codex_guard.py`** — the only one that can actually
  block anything. Inspects the `Bash` tool's `command` string; if it
  doesn't reference `codex` at all, it's a no-op (exit 0, no output).
  "References codex" means `codex` as a standalone word, or a token
  whose basename is exactly `codex` (`/opt/homebrew/bin/codex ...`) —
  **not** a path or name that merely contains it
  (`codex-review-harness`, `~/.codex`, `codex_harness`). The earlier
  `\bcodex\b` pattern matched those too, which would have made an
  activated hook deny nearly every Bash command mentioning this
  repository's own path (fixed in Phase D 마무리, regression-tested in
  `tests/test_hook_support.py`). Known remaining false positive, kept
  deliberately (fail-closed): the bare word as an argument, e.g.
  `grep -rn codex src` or `git commit -m "Codex review"`, is still
  treated as codex-related and denied.
  If it does, it runs `hook_support.evaluate_codex_command()`, which
  checks (in order): compound-command safety, dangerous flags,
  `--add-dir`, sandbox mode, active-policy existence, requested model,
  target directory vs. project root, call budget, and finally the
  `CODEX_HARNESS_PHASE_E_ACTIVE` gate. Any failure → deny via
  `hookSpecificOutput.permissionDecision: "deny"`.
- **`post_tool_use_codex_check.py`** — informational only, never
  blocks anything (PostToolUse's decision-control surface for this is
  limited, and the exact field Claude Code would use to report a
  Bash tool's exit code/output to PostToolUse is **NOT_VERIFIED** —
  checked directly against the official hooks reference, which does
  not document it as of this check. This script does not guess that
  field; it just re-reads the harness's own SQLite state independently
  and reports a short "`N/max calls used`" note via `additionalContext`.
- **`stop_summary.py`** — session-end budget summary via
  `systemMessage`, or nothing if no policy/db is configured.

## What these hooks cannot do, even once activated

See `../docs/hook_and_state_threat_model.md` for the full threat model.
In short: hooks are a Claude-Code-session-scoped, application-level
control. They do nothing to a `codex` command run outside a Claude
Code session, and they can only see the literal `command` string given
to the `Bash` tool — anything that reaches `codex` indirectly (a
Makefile target, a shell function/alias, a wrapper script, a
hypothetical future MCP tool) without the word "codex" appearing in
that top-level string is invisible to `pre_tool_use_codex_guard.py` by
construction. Hooks are layered on top of the storage-level atomic
budget enforcement (`storage.py`), not a replacement for it.
