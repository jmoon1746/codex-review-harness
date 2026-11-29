"""Unit tests for hook_support.evaluate_codex_command, covering the 8
scenarios explicitly requested for Phase D:
  1. unapproved direct codex call
  2. targeting a path outside the allowed harness scope
  3. running with no approval policy at all
  4. requesting a different model than approved
  5. call budget exceeded
  6/8. bypass demonstrations: compound commands (blocked) vs. an
       indirect wrapper invocation (NOT detectable -- demonstrated,
       not just asserted)
"""
import os
import tempfile
import unittest
from pathlib import Path

from codex_harness.hook_support import (
    DB_PATH_ENV_VAR,
    PHASE_E_ACTIVE_ENV_VAR,
    POLICY_PATH_ENV_VAR,
    command_is_compound,
    command_references_codex,
    contains_dangerous_flag,
    evaluate_codex_command,
    extract_flag_value,
    post_check_codex_command,
    session_end_summary,
)

from tests.helpers import make_policy


def _policy_json_text(policy) -> str:
    import json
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


class _EnvSandboxTestCase(unittest.TestCase):
    """Base class that guarantees the harness env vars are absent
    unless a test explicitly sets them, and restores whatever was
    there before (shouldn't be anything, but be safe)."""

    ENV_VARS = (POLICY_PATH_ENV_VAR, DB_PATH_ENV_VAR, PHASE_E_ACTIVE_ENV_VAR)

    def setUp(self):
        self._saved = {k: os.environ.pop(k, None) for k in self.ENV_VARS}

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class TestCommandParsingHelpers(unittest.TestCase):
    def test_references_codex_word_boundary(self):
        self.assertTrue(command_references_codex("codex exec review"))
        self.assertTrue(command_references_codex("run the codex tool"))
        self.assertFalse(command_references_codex("codexamine foo"))  # not a real case, but proves word-boundary
        self.assertFalse(command_references_codex("npm test"))
        self.assertFalse(command_references_codex(""))

    def test_paths_and_names_containing_codex_are_not_codex_invocations(self):
        """Regression: the old `\\bcodex\\b` pattern matched this repo's
        own path, so an activated hook would have denied e.g.
        `cd /Users/someone/codex-review-harness; ls` as a compound codex
        command."""
        for command in (
            "cd /Users/someone/codex-review-harness; ls",
            "cat /Users/someone/codex-review-harness/README.md",
            "ls ~/.codex",
            "PYTHONPATH=src python3 -c 'import codex_harness'",
            "python3 hooks/pre_tool_use_codex_guard.py",
        ):
            with self.subTest(command=command):
                self.assertFalse(command_references_codex(command))
                self.assertEqual(evaluate_codex_command(command).reason, "not_codex_related")

    def test_path_invocations_of_codex_are_still_detected(self):
        for command in (
            "/opt/homebrew/bin/codex exec review",
            "./codex exec",
            "$HOME/bin/codex review",
            "cd /tmp;/opt/homebrew/bin/codex exec",
            "echo `/usr/local/bin/codex`",
            "sh -c 'codex exec review'",
            "python3 -c \"import subprocess; subprocess.run(['codex', 'exec'])\"",
        ):
            with self.subTest(command=command):
                self.assertTrue(command_references_codex(command))

    def test_untokenizable_command_mentioning_codex_fails_closed(self):
        self.assertTrue(command_references_codex("cat /x/codex-review-harness/'unterminated"))

    def test_compound_detection(self):
        self.assertTrue(command_is_compound("codex exec review; rm -rf /"))
        self.assertTrue(command_is_compound("echo hi && codex exec review"))
        self.assertTrue(command_is_compound("codex exec review | cat"))
        self.assertFalse(command_is_compound("codex exec review -s read-only"))

    def test_dangerous_flag_detection(self):
        self.assertTrue(contains_dangerous_flag("codex exec review --dangerously-bypass-approvals-and-sandbox"))
        self.assertFalse(contains_dangerous_flag("codex exec review -s read-only"))

    def test_extract_flag_value_short_and_long_and_equals_form(self):
        self.assertEqual(extract_flag_value("codex exec review -m gpt-6.1-sol", "-m", "--model"), "gpt-6.1-sol")
        self.assertEqual(extract_flag_value("codex exec review --model gpt-6.1-sol", "-m", "--model"), "gpt-6.1-sol")
        self.assertEqual(extract_flag_value("codex exec review --model=gpt-6.1-sol", "-m", "--model"), "gpt-6.1-sol")
        self.assertIsNone(extract_flag_value("codex exec review", "-m", "--model"))

    def test_extract_flag_value_never_raises_on_bad_quoting(self):
        self.assertIsNone(extract_flag_value('codex exec review -m "unterminated', "-m"))


class TestScenario1UnapprovedDirectCall(_EnvSandboxTestCase):
    def test_no_env_configured_denies(self):
        decision = evaluate_codex_command("codex exec review -s read-only -m gpt-6.1-sol")
        self.assertEqual(decision.permission_decision, "deny")
        self.assertEqual(decision.reason, "no_active_policy_configured")

    def test_unrelated_command_is_untouched(self):
        decision = evaluate_codex_command("git status")
        self.assertEqual(decision.permission_decision, "allow")
        self.assertEqual(decision.reason, "not_codex_related")


class TestScenario2PathOutsideHarnessScope(_EnvSandboxTestCase):
    def _configure_env(self, tmp, policy):
        policy_path = Path(tmp) / "policy.json"
        policy_path.write_text(_policy_json_text(policy))
        os.environ[POLICY_PATH_ENV_VAR] = str(policy_path)
        os.environ[DB_PATH_ENV_VAR] = str(Path(tmp) / "h.db")
        os.environ[PHASE_E_ACTIVE_ENV_VAR] = "1"

    def test_targeting_project_root_directly_is_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy()
            self._configure_env(tmp, policy)
            cmd = f"codex exec review -s read-only -m {policy.requested_model_id} -C {policy.project_root}"
            decision = evaluate_codex_command(cmd)
            self.assertEqual(decision.permission_decision, "deny")
            self.assertEqual(decision.reason, "targets_project_root_directly")

    def test_targeting_ancestor_of_project_root_is_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy()
            self._configure_env(tmp, policy)
            ancestor = policy.project_root.parent
            cmd = f"codex exec review -s read-only -m {policy.requested_model_id} -C {ancestor}"
            decision = evaluate_codex_command(cmd)
            self.assertEqual(decision.permission_decision, "deny")
            self.assertEqual(decision.reason, "targets_ancestor_of_project_root")

    def test_targeting_an_isolated_workspace_subdir_passes_the_path_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy()
            self._configure_env(tmp, policy)
            workspace = Path(tmp) / "some-isolated-workspace"
            workspace.mkdir()
            cmd = f"codex exec review -s read-only -m {policy.requested_model_id} -C {workspace}"
            decision = evaluate_codex_command(cmd)
            # path check passes; this phase still denies via phase_e gate,
            # proving the earlier gates were not what blocked it here
            self.assertEqual(decision.permission_decision, "allow")


class TestScenario3NoApprovalPolicy(_EnvSandboxTestCase):
    def test_partial_env_configuration_still_denies(self):
        os.environ[POLICY_PATH_ENV_VAR] = "/nonexistent/policy.json"
        decision = evaluate_codex_command("codex exec review -s read-only")
        self.assertEqual(decision.permission_decision, "deny")
        self.assertEqual(decision.reason, "no_active_policy_configured")  # DB path still missing

    def test_policy_file_missing_denies_with_load_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ[POLICY_PATH_ENV_VAR] = str(Path(tmp) / "does_not_exist.json")
            os.environ[DB_PATH_ENV_VAR] = str(Path(tmp) / "h.db")
            decision = evaluate_codex_command("codex exec review -s read-only")
            self.assertEqual(decision.permission_decision, "deny")
            self.assertEqual(decision.reason, "policy_load_failed")


class TestScenario4ModelMismatch(_EnvSandboxTestCase):
    def test_different_model_requested_is_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy()
            policy_path = Path(tmp) / "policy.json"
            policy_path.write_text(_policy_json_text(policy))
            os.environ[POLICY_PATH_ENV_VAR] = str(policy_path)
            os.environ[DB_PATH_ENV_VAR] = str(Path(tmp) / "h.db")
            os.environ[PHASE_E_ACTIVE_ENV_VAR] = "1"

            decision = evaluate_codex_command("codex exec review -s read-only -m gpt-4")
            self.assertEqual(decision.permission_decision, "deny")
            self.assertEqual(decision.reason, "model_mismatch")
            self.assertEqual(decision.detail["requested"], "gpt-4")

    def test_missing_model_flag_is_treated_as_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy()
            policy_path = Path(tmp) / "policy.json"
            policy_path.write_text(_policy_json_text(policy))
            os.environ[POLICY_PATH_ENV_VAR] = str(policy_path)
            os.environ[DB_PATH_ENV_VAR] = str(Path(tmp) / "h.db")

            decision = evaluate_codex_command("codex exec review -s read-only")
            self.assertEqual(decision.permission_decision, "deny")
            self.assertEqual(decision.reason, "model_mismatch")
            self.assertIsNone(decision.detail["requested"])


class TestScenario5CallBudgetExceeded(_EnvSandboxTestCase):
    def test_exhausted_budget_is_denied_even_with_everything_else_approved(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy(max_codex_calls=1)
            policy_path = Path(tmp) / "policy.json"
            policy_path.write_text(_policy_json_text(policy))
            db_path = Path(tmp) / "h.db"
            os.environ[POLICY_PATH_ENV_VAR] = str(policy_path)
            os.environ[DB_PATH_ENV_VAR] = str(db_path)
            os.environ[PHASE_E_ACTIVE_ENV_VAR] = "1"

            # simulate a prior Phase-E call already having consumed the budget
            from codex_harness.state import HarnessState
            real_state = HarnessState(db_path, policy)
            real_state.reserve_call(1)

            cmd = f"codex exec review -s read-only -m {policy.requested_model_id}"
            decision = evaluate_codex_command(cmd)
            self.assertEqual(decision.permission_decision, "deny")
            self.assertEqual(decision.reason, "call_budget_exhausted")


class TestScenario6And8Bypass(_EnvSandboxTestCase):
    def test_compound_command_hiding_codex_is_blocked(self):
        decision = evaluate_codex_command("echo setup && codex exec review -s read-only")
        self.assertEqual(decision.permission_decision, "deny")
        self.assertEqual(decision.reason, "compound_command_cannot_verify")

    def test_indirect_wrapper_invocation_is_not_detectable_demonstrated(self):
        """This is the documented, fundamental Hook limitation (see
        docs/hook_and_state_threat_model.md section 3): a command whose
        top-level text never contains the word 'codex' passes straight
        through as 'not our concern', even if the thing it invokes
        (a Makefile target, a wrapper script, an alias) calls codex
        internally. This test demonstrates the gap rather than
        asserting a false sense of coverage."""
        for disguised_command in ("make review", "./run_review.sh", "review-wrapper --task=foo"):
            decision = evaluate_codex_command(disguised_command)
            self.assertEqual(decision.permission_decision, "allow")
            self.assertEqual(decision.reason, "not_codex_related")

    def test_duplicate_evaluation_of_the_same_command_is_idempotent(self):
        """Hook evaluation is read-only -- it does not itself reserve
        anything, so calling it twice must yield the same decision and
        must not consume any budget (budget consumption only happens
        inside storage.reserve_call, exercised by the real client in
        Phase E)."""
        first = evaluate_codex_command("codex exec review -s read-only")
        second = evaluate_codex_command("codex exec review -s read-only")
        self.assertEqual(first, second)


class TestPostCheckAndStopSummary(_EnvSandboxTestCase):
    def test_post_check_without_policy_reports_denial_reason(self):
        note = post_check_codex_command("codex exec review")
        self.assertIsNotNone(note)
        self.assertIn("no_active_policy_configured", note)

    def test_post_check_unrelated_command_returns_none(self):
        self.assertIsNone(post_check_codex_command("npm test"))

    def test_session_end_summary_without_policy_is_none(self):
        self.assertIsNone(session_end_summary())

    def test_session_end_summary_reports_usage_when_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy(max_codex_calls=3)
            policy_path = Path(tmp) / "policy.json"
            policy_path.write_text(_policy_json_text(policy))
            db_path = Path(tmp) / "h.db"
            os.environ[POLICY_PATH_ENV_VAR] = str(policy_path)
            os.environ[DB_PATH_ENV_VAR] = str(db_path)

            from codex_harness.state import HarnessState
            HarnessState(db_path, policy).reserve_call(1)

            summary = session_end_summary()
            self.assertIn("1/3", summary)


if __name__ == "__main__":
    unittest.main()
