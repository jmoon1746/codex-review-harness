# Hooks — registered in THIS repository only (Phase E2, 2026-11-12)

**Current state:** `pre_tool_use_codex_guard.py` and
`post_tool_use_codex_check.py` are registered in this repository's own
`.claude/settings.json` (matcher `Bash`, via `$CLAUDE_PROJECT_DIR`), with
user approval. `stop_summary.py` is **not** registered. `~/.claude/settings.json`
and every other project's settings are untouched, so sessions in other
projects are not protected by these hooks. `CODEX_HARNESS_PHASE_E_ACTIVE`
is not set anywhere.

Verified live in a Claude Code session on 2026-11-12: a direct
`codex --version` Bash call was denied (`sandbox_mode_not_read_only`),
and the full mock review loop through `bin/review-harness` ran normally.

### PreToolUse decisions

| Command | Decision |
|---|---|
| Direct reviewer CLI invocation (`codex ...`, `/path/to/codex ...`) | **deny** unless every check passes *and* the hook's own environment has the Phase E variable — which is never set, so in practice always deny |
| `bin/review-harness ... --real`, `python -m codex_harness.cli ... --real`, or any command assigning `CODEX_HARNESS_PHASE_E_ACTIVE=` | **ask** — Claude Code shows the user a confirmation prompt for that one command (per-call approval of real reviews). **Exception:** the exact form `CODEX_HARNESS_PHASE_E_ACTIVE=1 .../review-harness review --run R --real` is **allowed** without a prompt when run R belongs to an `envelope` policy the user approved (`envelope.check_run`: receipt + policy hash + not expired + budget left + run waiting for review + no rejected/deferred Critical/High) |
| `bin/review-harness envelope-approve ...` | **ask**, always — the prompt shows calls / files / expiry; this click is the user's approval of the review budget |
| Everything else, including mock harness runs | no decision (normal permission flow) |

The "ask" match is string-based and bypassable (alias, wrapper script).
It is a convenience layer for the per-call approval rule; the real gates
are `RealCodexClient`'s double gate and the SQLite budget.

## Original activation notes (kept for reference)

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

Hook registration (Pre/Post only) is done for this repository. Setting
`CODEX_HARNESS_PHASE_E_ACTIVE` persistently is still not done and is not
needed: real reviews go through `bin/review-harness --real` with the
variable on that one command, behind the "ask" prompt above.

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
