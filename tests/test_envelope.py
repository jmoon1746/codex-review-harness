"""Review-budget envelopes: approved once by the user, auto-allowed only inside their limits."""
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from codex_harness import envelope
from codex_harness import orchestrator as orch
from codex_harness.exceptions import RunStateError
from codex_harness.hook_support import ENVELOPE_ALLOW_REASON, evaluate_codex_command
from codex_harness.policy import ApprovalPolicy

from tests.test_review_loop import BIN, HIGH, REPO_ROOT, LoopFixture, _policy_doc


def decide(**kw):
    return {fid: {"decision": d, "rationale": f"because-{d.lower()}"} for fid, d in kw.items()}


class EnvelopeFixture(LoopFixture):
    calls = 2
    rounds = 2

    def write_policy(self, **kw):
        doc = _policy_doc(self.project, kw.pop("policy_id", "env-policy"), kw.pop("calls", self.calls),
                          kw.pop("rounds", self.rounds))
        now = datetime.now(timezone.utc)
        doc.update({"approval_mode": kw.pop("approval_mode", "envelope"), "action_classes": ["codex_review"],
                    "approved_at": now.isoformat(), "expires_at": (now + timedelta(days=7)).isoformat()})
        doc.update(kw)
        self.policy_path.write_text(json.dumps(doc))

    def cmd(self, run_dir, extra=""):
        return f"CODEX_HARNESS_PHASE_E_ACTIVE=1 {BIN} review --run {run_dir} --real{extra}"

    def decision(self, run_dir, extra=""):
        return evaluate_codex_command(self.cmd(run_dir, extra))

    def approve(self):
        return envelope.record_approval(self.policy_path, self.db)


class TestEnvelope(EnvelopeFixture):
    def test_not_approved_asks_then_approved_allows(self):
        run_dir = self.start()
        d = self.decision(run_dir)
        self.assertEqual((d.permission_decision, "envelope_not_approved" in d.reason), ("ask", True))
        receipt = self.approve()
        self.assertEqual(receipt["max_codex_calls"], 2)
        self.assertEqual(envelope.receipt_path(self.db).stat().st_mode & 0o777, 0o600)
        d = self.decision(run_dir)
        self.assertEqual((d.permission_decision, d.reason), ("allow", ENVELOPE_ALLOW_REASON))

    def test_hook_script_emits_explicit_allow_inside_envelope(self):
        run_dir = self.start()
        self.approve()
        payload = {"tool_name": "Bash", "tool_input": {"command": self.cmd(run_dir)}}
        out = subprocess.run([sys.executable, str(REPO_ROOT / "hooks" / "pre_tool_use_codex_guard.py")],
                             input=json.dumps(payload), capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(out.stdout)["hookSpecificOutput"]["permissionDecision"], "allow")

    def test_loop_runs_inside_budget_then_asks(self):
        run_dir = self.start()
        self.approve()
        orch.run_review(run_dir, self.script({"findings": [HIGH]}))                     # call 1
        self.assertIn("run_not_waiting_for_review", self.decision(run_dir).reason)     # triage due
        orch.record_triage(run_dir, decide(**{"R1-F1": "ACCEPT"}))
        orch.record_fix(run_dir, True)
        self.assertEqual(self.decision(run_dir).permission_decision, "allow")          # re-review is automatic
        orch.run_review(run_dir, self.script({"findings": [HIGH]}))                     # call 2 (budget 2)
        run2 = self.start()
        d = self.decision(run2)
        self.assertEqual(d.permission_decision, "ask")
        self.assertIn("envelope_budget_exhausted", d.reason)

    def test_rejecting_or_deferring_high_needs_the_user(self):
        for decision in ("REJECT", "DEFER"):
            with self.subTest(decision=decision):
                self.setUp()
                run_dir = self.start()
                self.approve()
                orch.run_review(run_dir, self.script({"findings": [HIGH]}))
                orch.record_triage(run_dir, decide(**{"R1-F1": decision}))
                data = json.loads((Path(run_dir) / "run.json").read_text())
                if data["status"] == orch.AWAITING_REVIEW:
                    d = self.decision(run_dir)
                    self.assertEqual(d.permission_decision, "ask")
                    self.assertIn("needs_user", d.reason)
                else:                                    # the orchestrator already stopped for a decision
                    self.assertNotEqual(self.decision(run_dir).permission_decision, "allow")
                self.tearDown()

    def test_changed_policy_or_expiry_or_per_call_asks(self):
        run_dir = self.start()
        self.approve()
        with mock.patch.object(ApprovalPolicy, "is_expired", return_value=True):
            self.assertIn("envelope_expired", self.decision(run_dir).reason)
        doc = json.loads(self.policy_path.read_text())
        doc["limits"]["max_codex_calls"] = 3
        self.policy_path.write_text(json.dumps(doc))
        self.assertIn("policy_changed_since_run_start", self.decision(run_dir).reason)

    def test_per_call_policy_never_auto_allows(self):
        self.write_policy(approval_mode="per_call")
        run_dir = self.start()
        with self.assertRaises(RunStateError):
            self.approve()
        self.assertIn("per_call_policy", self.decision(run_dir).reason)

    def test_only_the_exact_command_shape_is_eligible(self):
        run_dir = self.start()
        self.approve()
        for cmd in (self.cmd(run_dir, " --verbose"),
                    "FOO=1 " + self.cmd(run_dir),
                    self.cmd(run_dir) + " && echo hi",
                    f"{BIN} review --run {run_dir} --real",
                    f"CODEX_HARNESS_PHASE_E_ACTIVE=2 {BIN} review --run {run_dir} --real"):
            with self.subTest(cmd=cmd[-40:]):
                self.assertNotEqual(evaluate_codex_command(cmd).permission_decision, "allow")

    def test_envelope_approve_always_asks_with_summary(self):
        d = evaluate_codex_command(f"{BIN} envelope-approve --policy {self.policy_path} --state-db {self.db}")
        self.assertEqual(d.permission_decision, "ask")
        self.assertIn("max_codex_calls=2", d.reason)
        self.assertIn("allowed_files=1", d.reason)


if __name__ == "__main__":
    import unittest
    unittest.main()
