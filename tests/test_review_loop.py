"""End-to-end tests of the review loop (orchestrator + CLI + hook),
offline only: every reviewer response comes from ScriptedMockClient or a
recording stub. No subprocess ever reaches a real reviewer executable.
"""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from codex_harness import orchestrator as orch
from codex_harness.codex_client import MockCodexClient, RealCodexClient
from codex_harness.exceptions import (
    ForbiddenPathError,
    PolicySchemaError,
    RealExecutionDisabledError,
    RunStateError,
)
from codex_harness.hook_support import evaluate_codex_command
from codex_harness.policy import load_policy
from codex_harness.schemas import Finding
from codex_harness.state import HarnessState

from tests.helpers import SAMPLE_PROJECT_ROOT

REPO_ROOT = Path(__file__).resolve().parents[1]
BIN = REPO_ROOT / "bin" / "review-harness"
MODEL = "gpt-6.1-sol"

HIGH = {"severity": "High", "file": "src/sample.py", "summary": "add() ignores negative inputs",
        "evidence": "line 2"}
LOW = {"severity": "Low", "file": "src/sample.py", "summary": "missing docstring", "evidence": "line 1"}


def _policy_doc(project_root: Path, policy_id: str, calls=3, rounds=3, model=MODEL) -> dict:
    return {
        "policy_id": policy_id,
        "approved_at": "2026-11-12T00:00:00+00:00",
        "approved_by": "user",
        "requested_model_id": model,
        "scope": {"project_root": str(project_root), "allowed_relative_paths": ["src/sample.py"],
                  "network_policy": "restricted", "sandbox_mode": "read-only"},
        "limits": {"max_codex_calls": calls, "max_review_rounds": rounds, "budget_is_hard_guarantee": False,
                   "max_budget_usd_estimate": None, "per_call_timeout_seconds": 60},
        "permissions": {"install": False, "git": False, "deploy": False, "api_key_billing": False},
    }


def _tree_digest(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


class LoopFixture(unittest.TestCase):
    """Each test gets: a private copy of the sample project (so Claude's
    simulated edits never touch the fixture), a policy file, a state db,
    and a runs root -- all in separate directories."""

    calls = 3
    rounds = 3

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.project = tmp / "project"
        shutil.copytree(SAMPLE_PROJECT_ROOT, self.project)
        self.harness_dir = tmp / "harness"
        self.harness_dir.mkdir()
        self.policy_path = self.harness_dir / "policy.json"
        self.write_policy()
        self.db = self.harness_dir / "state.db"
        self.runs_root = self.harness_dir / "runs"

    def tearDown(self):
        self._tmp.cleanup()

    def write_policy(self, **kw):
        doc = _policy_doc(self.project, kw.pop("policy_id", "loop-policy"),
                          kw.pop("calls", self.calls), kw.pop("rounds", self.rounds), **kw)
        self.policy_path.write_text(json.dumps(doc))

    def start(self, context="Implement add() for non-negative ints.") -> Path:
        return orch.start_run(self.policy_path, self.db, self.runs_root, context).dir

    def claude_edits(self, text: str) -> None:
        (self.project / "src" / "sample.py").write_text(text)

    def calls_used(self) -> int:
        return HarnessState(self.db, load_policy(self.policy_path)).codex_calls_made

    @staticmethod
    def script(*responses) -> orch.ScriptedMockClient:
        return orch.ScriptedMockClient({"responses": list(responses)})


class RecordingClient:
    """Captures each ReviewRequest so tests can check what reached the reviewer."""

    def __init__(self, *responses):
        self.inner = orch.ScriptedMockClient({"responses": list(responses)})
        self.requests = []

    def review(self, request):
        self.requests.append(request)
        return self.inner.review(request)


class TestNormalFlow(LoopFixture):
    def test_full_loop_review_triage_fix_rereview_complete(self):
        run_dir = self.start()
        self.claude_edits("def add(a, b):\n    return int(a) + int(b)\n")
        client = RecordingClient({"findings": [HIGH, LOW]}, {"findings": []})

        run = orch.run_review(run_dir, client)
        self.assertEqual(run.status, orch.AWAITING_TRIAGE)

        # Review results reach Claude through `next`, no human relay.
        nxt = orch.next_action(run_dir)
        self.assertEqual(nxt["next_action"], "triage")
        self.assertEqual([f["id"] for f in nxt["findings"]], ["R1-F1", "R1-F2"])
        self.assertEqual(nxt["findings"][0]["summary"], HIGH["summary"])

        run = orch.record_triage(run_dir, {
            "R1-F1": {"decision": "ACCEPT", "rationale": "valid; add a guard"},
            "R1-F2": {"decision": "REJECT", "rationale": "module docstrings are not required here"},
        })
        self.assertEqual(run.status, orch.AWAITING_FIX)
        nxt = orch.next_action(run_dir)
        self.assertEqual([f["id"] for f in nxt["actionable"]], ["R1-F1"])

        self.claude_edits("def add(a, b):\n    if a < 0 or b < 0:\n        raise ValueError\n    return a + b\n")
        run = orch.record_fix(run_dir, tests_passed=True, test_summary="12 passed")
        self.assertEqual((run.status, run.current_round), (orch.AWAITING_REVIEW, 2))

        run = orch.run_review(run_dir, client)
        self.assertEqual((run.status, run.data["outcome"]), (orch.COMPLETED, "clean"))
        self.assertEqual(self.calls_used(), 2)

        # Round 1 saw Claude's change as a diff; round 2 also saw Claude's triage.
        self.assertIn("+    return int(a) + int(b)", client.requests[0].diff_text)
        self.assertIn("raise ValueError", client.requests[1].diff_text)
        self.assertIn("REJECT: module docstrings are not required here", client.requests[1].context_summary)
        self.assertIn("[R1-F1]", client.requests[1].context_summary)

        report = orch.build_report(run_dir)
        self.assertTrue(report["succeeded"])
        self.assertTrue(report["final"])
        self.assertEqual(report["unresolved_blocking"], [])
        md = Path(report["report_path"]).read_text()
        self.assertIn("결과: 완료", md)
        self.assertIn("| R1-F1 | High |", md)
        self.assertIn("ACCEPT", md)
        self.assertIn("Codex 호출 2/3", md)

    def test_harness_never_writes_into_project_root(self):
        run_dir = self.start()
        before = _tree_digest(self.project)
        orch.run_review(run_dir, self.script({"findings": [LOW]}))
        orch.record_triage(run_dir, {"R1-F1": {"decision": "ACCEPT", "rationale": "ok"}})
        orch.record_fix(run_dir, True)
        orch.run_review(run_dir, self.script({"findings": []}))
        orch.build_report(run_dir)
        self.assertEqual(_tree_digest(self.project), before)
        # The .env fixture never reached a review workspace.
        self.assertEqual(list(run_dir.rglob(".env")), [])

    def test_partial_and_alternative_are_actionable(self):
        run_dir = self.start()
        orch.run_review(run_dir, self.script({"findings": [HIGH, LOW]}))
        run = orch.record_triage(run_dir, {
            "R1-F1": {"decision": "ALTERNATIVE", "rationale": "use a type check instead"},
            "R1-F2": {"decision": "PARTIAL", "rationale": "short docstring only"},
        })
        self.assertEqual(run.status, orch.AWAITING_FIX)

    def test_only_low_findings_all_rejected_completes(self):
        run_dir = self.start()
        orch.run_review(run_dir, self.script({"findings": [LOW]}))
        run = orch.record_triage(run_dir, {"R1-F1": {"decision": "REJECT", "rationale": "style only"}})
        self.assertEqual((run.status, run.data["outcome"]),
                         (orch.COMPLETED, "remaining_findings_rejected_with_rationale"))
        self.assertTrue(orch.build_report(run_dir)["succeeded"])

    def test_audit_log_stays_allowlisted_after_full_loop(self):
        run_dir = self.start()
        orch.run_review(run_dir, self.script({"findings": [HIGH]}))
        orch.record_triage(run_dir, {"R1-F1": {"decision": "ACCEPT", "rationale": "someone@example.com said so"}})
        orch.record_fix(run_dir, True)
        orch.run_review(run_dir, self.script({"findings": []}))
        state = HarnessState(self.db, load_policy(self.policy_path))
        dump = json.dumps(state.export_audit())
        for leaked in ("someone@example.com", HIGH["summary"], "return a + b"):
            self.assertNotIn(leaked, dump)
        self.assertEqual([e["event"] for e in state.export_audit()],
                         ["call_attempted", "response_received"] * 2)

    def test_run_files_are_user_only(self):
        run_dir = self.start()
        orch.run_review(run_dir, self.script({"findings": []}))
        report = orch.build_report(run_dir)
        self.assertEqual(stat.S_IMODE(run_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((run_dir / "run.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(Path(report["report_path"]).stat().st_mode), 0o600)


class TestTriageValidation(LoopFixture):
    def setUp(self):
        super().setUp()
        self.run_dir = self.start()
        orch.run_review(self.run_dir, self.script({"findings": [HIGH, LOW]}))

    def assert_refused(self, decisions):
        before = (self.run_dir / "run.json").read_text()
        with self.assertRaises(RunStateError):
            orch.record_triage(self.run_dir, decisions)
        self.assertEqual((self.run_dir / "run.json").read_text(), before)

    def test_missing_finding_refused(self):
        self.assert_refused({"R1-F1": {"decision": "ACCEPT", "rationale": "x"}})

    def test_unknown_decision_refused(self):
        self.assert_refused({"R1-F1": {"decision": "MAYBE", "rationale": "x"},
                             "R1-F2": {"decision": "ACCEPT", "rationale": "x"}})

    def test_empty_rationale_refused(self):
        self.assert_refused({"R1-F1": {"decision": "ACCEPT", "rationale": " "},
                             "R1-F2": {"decision": "ACCEPT", "rationale": "x"}})

    def test_out_of_order_commands_refused(self):
        with self.assertRaises(RunStateError):
            orch.record_fix(self.run_dir, True)
        with self.assertRaises(RunStateError):
            orch.run_review(self.run_dir, self.script({"findings": []}))


class TestBudget(LoopFixture):
    calls = 1
    rounds = 1

    def test_fixes_without_rereview_budget_stop_not_success(self):
        run_dir = self.start()
        orch.run_review(run_dir, self.script({"findings": [HIGH]}))
        orch.record_triage(run_dir, {"R1-F1": {"decision": "ACCEPT", "rationale": "fix"}})
        run = orch.record_fix(run_dir, True)
        self.assertEqual((run.status, run.data["stop_reason"]),
                         (orch.STOPPED, "budget_exhausted_fixes_not_rereviewed"))
        report = orch.build_report(run_dir)
        self.assertFalse(report["succeeded"])
        self.assertEqual(report["unresolved_blocking"], ["R1-F1"])

    def test_exhausted_budget_is_shared_across_runs_and_client_never_called(self):
        orch.run_review(self.start(), self.script({"findings": []}))
        self.assertEqual(self.calls_used(), 1)
        client = MockCodexClient()
        run = orch.run_review(self.start(), client)
        self.assertEqual((run.status, run.data["stop_reason"]), (orch.STOPPED, "call_budget_exhausted"))
        self.assertEqual(client.call_count, 0)
        self.assertEqual(self.calls_used(), 1)


class TestApprovalMissing(LoopFixture):
    def test_no_valid_policy_no_run(self):
        doc = json.loads(self.policy_path.read_text())
        del doc["approved_by"]
        self.policy_path.write_text(json.dumps(doc))
        with self.assertRaises(PolicySchemaError):
            self.start()
        self.assertFalse(self.runs_root.exists())

    def test_policy_violating_invariant_no_run(self):
        doc = json.loads(self.policy_path.read_text())
        doc["permissions"]["git"] = True
        self.policy_path.write_text(json.dumps(doc))
        with self.assertRaises(Exception):
            self.start()
        self.assertFalse(self.runs_root.exists())

    def test_real_review_without_env_approval_refused_before_any_reservation(self):
        run_dir = self.start()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CODEX_HARNESS_PHASE_E_ACTIVE", None)
            with self.assertRaises(RealExecutionDisabledError):
                orch.run_review(run_dir, RealCodexClient(enable_real_execution=True))
        self.assertEqual(self.calls_used(), 0)
        self.assertEqual(orch.next_action(run_dir)["status"], orch.AWAITING_REVIEW)

    def test_policy_edited_mid_run_stops(self):
        run_dir = self.start()
        self.write_policy(calls=99)
        run = orch.run_review(run_dir, MockCodexClient())
        self.assertEqual(run.data["stop_reason"], "policy_changed")

    def test_runs_root_inside_project_refused(self):
        with self.assertRaises(ForbiddenPathError):
            orch.start_run(self.policy_path, self.db, self.project / "runs")
        self.assertFalse((self.project / "runs").exists())
        with self.assertRaises(ForbiddenPathError):
            orch.start_run(self.policy_path, self.project / "state.db", self.runs_root)
        self.assertFalse((self.project / "state.db").exists())

    def test_state_and_runs_in_an_ancestor_of_project_allowed(self):
        # Regression: an ancestor directory is not "inside" the project.
        parent = self.project.parent
        run = orch.start_run(self.policy_path, parent / "anc.db", parent / "anc-runs")
        self.assertEqual(run.status, orch.AWAITING_REVIEW)


class TestFailuresStopSafely(LoopFixture):
    def assert_stopped(self, run, reason):
        self.assertEqual((run.status, run.data["stop_reason"]), (orch.STOPPED, reason))
        with self.assertRaises(RunStateError):
            orch.run_review(run.dir, MockCodexClient())
        self.assertFalse(orch.build_report(run.dir)["succeeded"])

    def test_model_mismatch(self):
        run = orch.run_review(self.start(), self.script({"findings": [], "model_id_used": "gpt-5.6-sol"}))
        self.assert_stopped(run, "model_mismatch")
        self.assertEqual(self.calls_used(), 1)  # never refunded

    def test_reviewer_timeout(self):
        run = orch.run_review(self.start(), self.script({"raise": "CodexTimeoutError"}))
        self.assert_stopped(run, "review_timeout")
        self.assertEqual(self.calls_used(), 1)

    def test_unexpected_client_error(self):
        run = orch.run_review(self.start(), self.script({"raise": "ZeroDivisionError"}))
        self.assert_stopped(run, "review_client_error")

    def test_unsuccessful_response(self):
        run = orch.run_review(self.start(), self.script({"success": False, "error": "boom"}))
        self.assert_stopped(run, "review_unsuccessful")

    def test_interrupted_review_is_not_retried(self):
        run_dir = self.start()
        data = json.loads((run_dir / "run.json").read_text())
        data["status"] = orch.REVIEW_IN_PROGRESS
        (run_dir / "run.json").write_text(json.dumps(data))
        client = MockCodexClient()
        self.assert_stopped(orch.run_review(run_dir, client), "interrupted_review")
        self.assertEqual(client.call_count, 0)

    def test_blocking_rejected_needs_user(self):
        run_dir = self.start()
        orch.run_review(run_dir, self.script({"findings": [HIGH]}))
        run = orch.record_triage(run_dir, {"R1-F1": {"decision": "REJECT", "rationale": "disagree"}})
        self.assert_stopped(run, "blocking_findings_rejected_needs_user_decision")
        self.assertEqual(orch.build_report(run_dir)["unresolved_blocking"], ["R1-F1"])

    def test_tests_failing_three_times_stops(self):
        run_dir = self.start()
        orch.run_review(run_dir, self.script({"findings": [LOW]}))
        orch.record_triage(run_dir, {"R1-F1": {"decision": "ACCEPT", "rationale": "ok"}})
        self.assertEqual(orch.record_fix(run_dir, False).status, orch.AWAITING_FIX)
        self.assertEqual(orch.record_fix(run_dir, False).status, orch.AWAITING_FIX)
        self.assert_stopped(orch.record_fix(run_dir, False), "tests_failing_after_max_fix_attempts")

    def test_repeated_blocking_finding_after_fix_stops(self):
        run_dir = self.start()
        orch.run_review(run_dir, self.script({"findings": [HIGH]}))
        orch.record_triage(run_dir, {"R1-F1": {"decision": "ACCEPT", "rationale": "fix"}})
        orch.record_fix(run_dir, True)
        run = orch.run_review(run_dir, self.script({"findings": [dict(HIGH, evidence="still line 2")]}))
        self.assert_stopped(run, "no_progress_repeated_blocking_finding")

    def test_round_cap_bounds_the_loop(self):
        # Reviewer keeps finding *new* Low issues forever; the loop still ends.
        run_dir = self.start()
        for n in range(1, 10):
            run = orch.run_review(run_dir, self.script({"findings": [dict(LOW, summary=f"nit {n}")]}))
            if run.status in orch.TERMINAL_STATUSES:
                break
            orch.record_triage(run_dir, {f"R{n}-F1": {"decision": "ACCEPT", "rationale": "ok"}})
            run = orch.record_fix(run_dir, True)
            if run.status in orch.TERMINAL_STATUSES:
                break
        self.assertEqual(run.data["stop_reason"], "budget_exhausted_fixes_not_rereviewed")
        self.assertEqual(self.calls_used(), self.calls)


class TestHookAndSettings(unittest.TestCase):
    def test_project_settings_register_only_pre_and_post_bash_hooks(self):
        settings = json.loads((REPO_ROOT / ".claude" / "settings.json").read_text())
        self.assertEqual(set(settings), {"hooks"})
        self.assertEqual(set(settings["hooks"]), {"PreToolUse", "PostToolUse"})
        for event, script in (("PreToolUse", "pre_tool_use_codex_guard.py"),
                              ("PostToolUse", "post_tool_use_codex_check.py")):
            (entry,) = settings["hooks"][event]
            self.assertEqual(entry["matcher"], "Bash")
            (hook,) = entry["hooks"]
            self.assertTrue(hook["command"].endswith(f"/hooks/{script}"))
            self.assertTrue((REPO_ROOT / "hooks" / script).is_file())
        self.assertNotIn("CODEX_HARNESS_PHASE_E_ACTIVE", json.dumps(settings))

    def test_direct_reviewer_invocations_denied(self):
        for cmd in ("codex exec -s read-only -m gpt-6.1-sol -", "codex review --uncommitted",
                    "/opt/homebrew/bin/codex exec -", "codex --version"):
            with self.subTest(cmd=cmd):
                self.assertEqual(evaluate_codex_command(cmd).permission_decision, "deny")

    def test_mock_harness_run_allowed(self):
        cmd = f"{BIN} review --run /x/runs/abc --mock-script /x/m.json"
        self.assertEqual(evaluate_codex_command(cmd).permission_decision, "allow")
        cmd = f"PYTHONPATH=src python3 -m codex_harness.cli next --run /x"
        self.assertEqual(evaluate_codex_command(cmd).permission_decision, "allow")

    def test_real_harness_run_and_env_assignment_require_user_confirmation(self):
        for cmd in (f"CODEX_HARNESS_PHASE_E_ACTIVE=1 {BIN} review --run /x --real",
                    f"{BIN} review --run /x --real",
                    "export CODEX_HARNESS_PHASE_E_ACTIVE=1",
                    "PYTHONPATH=src python3 -m codex_harness.cli review --run /x --real"):
            with self.subTest(cmd=cmd):
                d = evaluate_codex_command(cmd)
                self.assertEqual(d.permission_decision, "ask")      # no envelope for /x → per-call prompt
                self.assertTrue(d.reason.startswith("real_codex_review_requires"), d.reason)

    def test_hook_script_emits_ask_json(self):
        payload = {"tool_name": "Bash", "tool_input": {"command": f"{BIN} review --run /x --real"}}
        out = subprocess.run([sys.executable, str(REPO_ROOT / "hooks" / "pre_tool_use_codex_guard.py")],
                             input=json.dumps(payload), capture_output=True, text=True, check=True)
        decision = json.loads(out.stdout)["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "ask")


class TestCliEndToEnd(LoopFixture):
    def cli(self, *args):
        env = {k: v for k, v in os.environ.items() if k != "CODEX_HARNESS_PHASE_E_ACTIVE"}
        out = subprocess.run([sys.executable, str(BIN), *args], capture_output=True, text=True, env=env)
        return out.returncode, json.loads(out.stdout)

    def test_cli_loop_and_exit_codes(self):
        tmp = self.harness_dir
        (tmp / "ctx.txt").write_text("Add input validation to add().")
        code, out = self.cli("start", "--policy", str(self.policy_path), "--state-db", str(self.db),
                             "--runs-root", str(self.runs_root), "--context-file", str(tmp / "ctx.txt"))
        self.assertEqual((code, out["next_action"]), (0, "review"))
        run = out["run_dir"]

        code, out = self.cli("review", "--run", run, "--real")
        self.assertEqual((code, out["error"]), (4, "preflight_refused"))

        (tmp / "m1.json").write_text(json.dumps({"responses": [{"findings": [HIGH]}]}))
        code, out = self.cli("review", "--run", run, "--mock-script", str(tmp / "m1.json"))
        self.assertEqual((code, out["next_action"]), (0, "triage"))
        self.assertEqual(out["findings"][0]["id"], "R1-F1")

        (tmp / "t.json").write_text(json.dumps({"R1-F1": {"decision": "ACCEPT", "rationale": "ok"}}))
        code, out = self.cli("triage", "--run", run, "--decisions", str(tmp / "t.json"))
        self.assertEqual((code, out["next_action"]), (0, "fix"))

        code, out = self.cli("fixed", "--run", run, "--tests", "passed", "--test-summary", "all green")
        self.assertEqual((code, out["next_action"], out["round"]), (0, "review", 2))

        (tmp / "m2.json").write_text(json.dumps({"responses": [{"findings": [], "model_id_used": "other-model"}]}))
        code, out = self.cli("review", "--run", run, "--mock-script", str(tmp / "m2.json"))
        self.assertEqual((code, out["stop_reason"]), (3, "model_mismatch"))

        code, out = self.cli("review", "--run", run, "--mock-script", str(tmp / "m2.json"))
        self.assertEqual((code, out["error"]), (2, "RunStateError"))

        code, out = self.cli("report", "--run", run)
        self.assertEqual(code, 0)
        self.assertFalse(out["succeeded"])
        self.assertIn("리뷰 모델 불일치", out["report_markdown"])


if __name__ == "__main__":
    unittest.main()
