"""Integration tests that actually execute the staged hook scripts as
subprocesses (feeding stdin JSON, checking stdout/exit code) -- the
same way Claude Code would invoke them if they were ever registered.
These scripts are never registered anywhere in this repo; this is
purely testing the script files themselves in isolation.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import make_policy

_HOOKS_DIR = Path(__file__).resolve().parents[1] / "hooks"
_SRC_DIR = Path(__file__).resolve().parents[1] / "src"


def _policy_json_text(policy) -> str:
    return json.dumps({
        "policy_id": policy.policy_id,
        "approved_at": policy.approved_at,
        "approved_by": policy.approved_by,
        "requested_model_id": policy.requested_model_id,
        "scope": {
            "project_root": str(policy.project_root),
            "allowed_relative_paths": list(policy.allowed_relative_paths),
            "network_policy": policy.network_policy,
            "sandbox_mode": policy.sandbox_mode,
        },
        "limits": {
            "max_codex_calls": policy.max_codex_calls,
            "max_review_rounds": policy.max_review_rounds,
            "budget_is_hard_guarantee": policy.budget_is_hard_guarantee,
            "max_budget_usd_estimate": policy.max_budget_usd_estimate,
            "per_call_timeout_seconds": policy.per_call_timeout_seconds,
        },
        "permissions": {
            "install": policy.install_permission,
            "git": policy.git_permission,
            "deploy": policy.deploy_permission,
            "api_key_billing": policy.api_key_billing_permission,
        },
    })


def _run_hook(script_name: str, stdin_text: str, env_overrides=None):
    import os
    env = os.environ.copy()
    for var in ("CODEX_HARNESS_POLICY_PATH", "CODEX_HARNESS_DB_PATH", "CODEX_HARNESS_PHASE_E_ACTIVE"):
        env.pop(var, None)
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, str(_HOOKS_DIR / script_name)],
        input=stdin_text, capture_output=True, text=True, timeout=10, env=env,
    )


class TestPreToolUseHookScript(unittest.TestCase):
    def test_non_bash_tool_is_silent_pass_through(self):
        result = _run_hook("pre_tool_use_codex_guard.py", json.dumps({"tool_name": "Read", "tool_input": {}}))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "")

    def test_unrelated_bash_command_is_silent_pass_through(self):
        payload = {"tool_name": "Bash", "tool_input": {"command": "ls -la"}}
        result = _run_hook("pre_tool_use_codex_guard.py", json.dumps(payload))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "")

    def test_codex_command_without_policy_is_denied(self):
        payload = {"tool_name": "Bash", "tool_input": {"command": "codex exec review -s read-only"}}
        result = _run_hook("pre_tool_use_codex_guard.py", json.dumps(payload))
        self.assertEqual(result.returncode, 0)
        output = json.loads(result.stdout)
        self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(output["hookSpecificOutput"]["permissionDecisionReason"], "no_active_policy_configured")

    # --- malformed / abnormal hook input (requirement: "비정상 Hook 입력") ---

    def test_malformed_json_stdin_denies_fail_closed(self):
        result = _run_hook("pre_tool_use_codex_guard.py", "{ this is not valid json")
        self.assertEqual(result.returncode, 0)
        output = json.loads(result.stdout)
        self.assertEqual(output["hookSpecificOutput"]["permissionDecisionReason"], "malformed_hook_input_fail_closed")

    def test_empty_stdin_denies_fail_closed(self):
        result = _run_hook("pre_tool_use_codex_guard.py", "")
        self.assertEqual(result.returncode, 0)
        output = json.loads(result.stdout)
        self.assertEqual(output["hookSpecificOutput"]["permissionDecisionReason"], "malformed_hook_input_fail_closed")

    def test_json_array_instead_of_object_is_handled(self):
        """A structurally-valid JSON value that isn't the expected
        object shape must not crash the script."""
        result = _run_hook("pre_tool_use_codex_guard.py", "[1, 2, 3]")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "")  # not a dict -> tool_name lookup fails -> pass-through, no crash

    def test_tool_input_missing_command_field_does_not_crash(self):
        payload = {"tool_name": "Bash", "tool_input": {}}
        result = _run_hook("pre_tool_use_codex_guard.py", json.dumps(payload))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "")  # empty command -> not codex-related

    def test_repeated_invocation_is_consistent(self):
        """'중복 Hook 호출' -- invoking the same script twice in a row
        with identical input must produce identical output, with no
        state mutation from the hook script itself."""
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "codex exec review"}})
        result1 = _run_hook("pre_tool_use_codex_guard.py", payload)
        result2 = _run_hook("pre_tool_use_codex_guard.py", payload)
        self.assertEqual(result1.stdout, result2.stdout)

    # --- end-to-end allow path with real policy/db configured ---

    def test_approved_command_passes_with_full_env_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy()
            policy_path = Path(tmp) / "policy.json"
            policy_path.write_text(_policy_json_text(policy))
            db_path = Path(tmp) / "h.db"

            payload = {
                "tool_name": "Bash",
                "tool_input": {"command": f"codex exec review -s read-only -m {policy.requested_model_id}"},
            }
            result = _run_hook("pre_tool_use_codex_guard.py", json.dumps(payload), env_overrides={
                "CODEX_HARNESS_POLICY_PATH": str(policy_path),
                "CODEX_HARNESS_DB_PATH": str(db_path),
                "CODEX_HARNESS_PHASE_E_ACTIVE": "1",
            })
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout.strip(), "")  # allowed -> no JSON output


class TestPostToolUseHookScript(unittest.TestCase):
    def test_unrelated_command_produces_no_output(self):
        payload = {"tool_name": "Bash", "tool_input": {"command": "ls"}}
        result = _run_hook("post_tool_use_codex_check.py", json.dumps(payload))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "")

    def test_codex_command_without_policy_reports_via_additional_context(self):
        payload = {"tool_name": "Bash", "tool_input": {"command": "codex exec review"}}
        result = _run_hook("post_tool_use_codex_check.py", json.dumps(payload))
        output = json.loads(result.stdout)
        self.assertIn("no_active_policy_configured", output["hookSpecificOutput"]["additionalContext"])

    def test_malformed_stdin_does_not_crash(self):
        result = _run_hook("post_tool_use_codex_check.py", "not json at all")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "")


class TestStopHookScript(unittest.TestCase):
    def test_no_policy_configured_produces_no_output(self):
        result = _run_hook("stop_summary.py", json.dumps({"hook_event_name": "Stop"}))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "")

    def test_malformed_stdin_does_not_crash(self):
        result = _run_hook("stop_summary.py", "{{{{not json")
        self.assertEqual(result.returncode, 0)

    def test_reports_usage_when_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy(max_codex_calls=2)
            policy_path = Path(tmp) / "policy.json"
            policy_path.write_text(_policy_json_text(policy))
            db_path = Path(tmp) / "h.db"

            from codex_harness.state import HarnessState
            HarnessState(db_path, policy).reserve_call(1)

            result = _run_hook("stop_summary.py", json.dumps({}), env_overrides={
                "CODEX_HARNESS_POLICY_PATH": str(policy_path),
                "CODEX_HARNESS_DB_PATH": str(db_path),
            })
            output = json.loads(result.stdout)
            self.assertIn("1/2", output["systemMessage"])


if __name__ == "__main__":
    unittest.main()
