"""RealCodexClient against a fake `codex` executable -- no real Codex
call, no network. See tests/fake_codex.py."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from codex_harness.codex_client import RealCodexClient, build_command, parse_findings
from codex_harness.exceptions import (
    CallBudgetExceededError,
    CodexExecutableNotFoundError,
    CodexTimeoutError,
    ForbiddenPathError,
    ModelMismatchError,
    RealExecutionDisabledError,
    SandboxStateUnverifiedError,
)
from codex_harness.harness import submit_review
from codex_harness.models import REVIEWER_MODEL
from codex_harness.schemas import ReviewRequest

from tests.fake_codex import install_fake_codex, read_invocation
from tests.helpers import make_policy, make_state, make_workspace


class _RealClientTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.codex_home = self.tmp / "codex_home"
        self.codex_home.mkdir()
        self._env = mock.patch.dict(os.environ, {
            "CODEX_HARNESS_PHASE_E_ACTIVE": "1",
            "CODEX_HOME": str(self.codex_home),
            "OPENAI_API_KEY": "sk-must-not-reach-subprocess-000000",
        })
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def run_review(self, policy=None, **mode):
        policy = policy or make_policy(max_codex_calls=2)
        state = make_state(self.tmp, policy)
        workspace = make_workspace(self.tmp, policy)
        script = install_fake_codex(self.tmp, **mode)
        client = RealCodexClient(enable_real_execution=True, codex_executable=str(script))
        return policy, state, workspace, script, client


class TestGates(_RealClientTestCase):
    def test_default_constructor_is_disabled_even_with_env_var(self):
        with self.assertRaises(RealExecutionDisabledError):
            RealCodexClient().review(None)

    def test_constructor_flag_without_env_var_is_disabled(self):
        with mock.patch.dict(os.environ, {"CODEX_HARNESS_PHASE_E_ACTIVE": "0"}):
            with self.assertRaises(RealExecutionDisabledError):
                RealCodexClient(enable_real_execution=True).review(None)

    def test_truthy_non_true_flag_is_disabled(self):
        with self.assertRaises(RealExecutionDisabledError):
            RealCodexClient(enable_real_execution="yes").review(None)

    def test_missing_executable_raises_before_any_subprocess(self):
        client = RealCodexClient(enable_real_execution=True, codex_executable=str(self.tmp / "nope"))
        with self.assertRaises(CodexExecutableNotFoundError):
            client.review(None)


class TestSuccessfulCall(_RealClientTestCase):
    def test_success_parses_findings_model_sandbox_and_usage(self):
        policy, state, workspace, script, client = self.run_review()
        response = submit_review("DIFF-TEXT", "CTX-TEXT", workspace, 1, policy, state, client)

        self.assertTrue(response.success)
        self.assertEqual(response.model_id_used, REVIEWER_MODEL.model_id)
        self.assertTrue(response.model_id_matches_requested)
        self.assertEqual(response.sandbox_confirmed, {"filesystem": "read-only"})
        self.assertEqual(response.token_usage, {"input_tokens": 1000, "output_tokens": 50})
        self.assertEqual([f.severity for f in response.findings], ["Medium"])
        self.assertEqual([r["event"] for r in state.export_audit()], ["call_attempted", "response_received"])

    def test_argv_is_read_only_and_targets_only_the_workspace(self):
        policy, state, workspace, script, client = self.run_review()
        submit_review("d", "c", workspace, 1, policy, state, client)
        inv = read_invocation(script)
        argv = inv["argv"]

        self.assertEqual(argv[0], "exec")
        self.assertNotIn("review", argv)
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        self.assertEqual(argv[argv.index("-m") + 1], policy.requested_model_id)
        self.assertEqual(Path(argv[argv.index("-C") + 1]).resolve(), workspace.path.resolve())
        self.assertEqual(Path(inv["cwd"]).resolve(), workspace.path.resolve())
        self.assertEqual(argv[-1], "-")
        for forbidden in ("--add-dir", "--dangerously-bypass-approvals-and-sandbox",
                          "--dangerously-bypass-hook-trust", "workspace-write", "danger-full-access"):
            self.assertNotIn(forbidden, argv)

    def test_prompt_goes_via_stdin_not_argv(self):
        policy, state, workspace, script, client = self.run_review()
        submit_review("UNIQUE-DIFF-MARKER", "UNIQUE-CTX-MARKER", workspace, 1, policy, state, client)
        inv = read_invocation(script)
        self.assertIn("UNIQUE-DIFF-MARKER", inv["stdin"])
        self.assertIn("UNIQUE-CTX-MARKER", inv["stdin"])
        self.assertNotIn("UNIQUE-DIFF-MARKER", " ".join(inv["argv"]))

    def test_api_key_and_harness_env_never_reach_the_subprocess(self):
        policy, state, workspace, script, client = self.run_review()
        submit_review("d", "c", workspace, 1, policy, state, client)
        env_names = read_invocation(script)["env_names"]
        self.assertNotIn("OPENAI_API_KEY", env_names)
        self.assertNotIn("CODEX_HARNESS_PHASE_E_ACTIVE", env_names)
        self.assertIn("CODEX_HOME", env_names)

    def test_schema_and_output_files_are_outside_the_workspace(self):
        policy, state, workspace, script, client = self.run_review()
        submit_review("d", "c", workspace, 1, policy, state, client)
        argv = read_invocation(script)["argv"]
        for flag in ("--output-schema", "-o"):
            path = Path(argv[argv.index(flag) + 1]).resolve()
            with self.assertRaises(ValueError):
                path.relative_to(workspace.path.resolve())
        workspace.verify()  # still only its manifest


class TestFailClosed(_RealClientTestCase):
    def test_reported_model_differs_raises_mismatch_and_consumes_budget(self):
        policy, state, workspace, script, client = self.run_review(
            policy=make_policy(max_codex_calls=1), model="gpt-5.6-sol"
        )
        with self.assertRaises(ModelMismatchError):
            submit_review("d", "c", workspace, 1, policy, state, client)
        detail = state.export_audit()[-1]["detail"]
        self.assertEqual(detail["actual"], "gpt-5.6-sol")
        with self.assertRaises(CallBudgetExceededError):
            submit_review("d", "c", workspace, 2, policy, state, client)

    def test_missing_rollout_means_sandbox_unverified(self):
        policy, state, workspace, script, client = self.run_review(kind="no_rollout")
        with self.assertRaises(SandboxStateUnverifiedError):
            submit_review("d", "c", workspace, 1, policy, state, client)

    def test_missing_model_in_metadata_is_treated_as_mismatch(self):
        policy, state, workspace, script, client = self.run_review(model_missing=True)
        with self.assertRaises(ModelMismatchError):
            submit_review("d", "c", workspace, 1, policy, state, client)
        self.assertIsNone(state.export_audit()[-1]["detail"]["actual"])

    def test_non_read_only_sandbox_in_metadata_raises(self):
        policy, state, workspace, script, client = self.run_review(sandbox="workspace-write")
        with self.assertRaises(SandboxStateUnverifiedError):
            submit_review("d", "c", workspace, 1, policy, state, client)
        detail = state.export_audit()[-1]["detail"]
        self.assertEqual(detail["error_type"], "SandboxStateUnverifiedError")

    def test_nonzero_exit_is_unsuccessful_and_stderr_not_audited(self):
        policy, state, workspace, script, client = self.run_review(kind="exit_error")
        response = submit_review("d", "c", workspace, 1, policy, state, client)
        self.assertFalse(response.success)
        self.assertIn("not logged in", response.error)
        self.assertNotIn("not logged in", json.dumps(state.export_audit()))

    def test_output_not_matching_schema_is_unsuccessful(self):
        policy, state, workspace, script, client = self.run_review(last_message="plain text, not JSON")
        response = submit_review("d", "c", workspace, 1, policy, state, client)
        self.assertFalse(response.success)
        self.assertEqual(response.findings, [])

    def test_timeout_raises_and_consumes_budget(self):
        policy = make_policy(max_codex_calls=1, per_call_timeout_seconds=1)
        policy, state, workspace, script, client = self.run_review(policy=policy, kind="sleep")
        with self.assertRaises(CodexTimeoutError):
            submit_review("d", "c", workspace, 1, policy, state, client)
        self.assertEqual(state.codex_calls_made, 1)

    def test_file_written_into_workspace_fails_the_call(self):
        policy, state, workspace, script, client = self.run_review(kind="write_file")
        with self.assertRaises(ForbiddenPathError):
            submit_review("d", "c", workspace, 1, policy, state, client)
        self.assertEqual(state.export_audit()[-1]["detail"]["error_type"], "ForbiddenPathError")


class TestParseFindings(unittest.TestCase):
    def test_valid(self):
        out = parse_findings(json.dumps({"findings": [
            {"severity": "High", "file": "a.py", "summary": "s", "evidence": "e"}]}))
        self.assertEqual(out[0].severity, "High")

    def test_rejects_unknown_severity_extra_keys_and_non_json(self):
        for bad in (
            json.dumps({"findings": [{"severity": "Blocker", "file": "a", "summary": "s", "evidence": "e"}]}),
            json.dumps({"findings": [{"severity": "Low", "file": "a", "summary": "s", "evidence": "e", "x": 1}]}),
            json.dumps({"findings": [], "extra": 1}),
            json.dumps([]),
            "not json",
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_findings(bad))

    def test_long_text_is_truncated(self):
        out = parse_findings(json.dumps({"findings": [
            {"severity": "Low", "file": "a", "summary": "x" * 5000, "evidence": "e"}]}))
        self.assertEqual(len(out[0].summary), 2000)


class TestBuildCommand(unittest.TestCase):
    def test_command_is_a_list_with_fixed_safety_flags(self):
        request = ReviewRequest("r", 1, "d", "c", "/tmp/ws", REVIEWER_MODEL.model_id)
        argv = build_command("/usr/bin/codex", request, Path("/tmp/s.json"), Path("/tmp/o.json"))
        self.assertIsInstance(argv, list)
        self.assertEqual(argv[:4], ["/usr/bin/codex", "exec", "-s", "read-only"])
        self.assertIn("--ignore-user-config", argv)


if __name__ == "__main__":
    unittest.main()
