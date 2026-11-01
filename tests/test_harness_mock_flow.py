import json
import tempfile
import unittest

from codex_harness.codex_client import MockCodexClient
from codex_harness.exceptions import CallBudgetExceededError, RoundBudgetExceededError
from codex_harness.harness import submit_review
from codex_harness.schemas import Finding, has_blocking_findings

from tests.helpers import make_policy, make_state, make_workspace


class TestHarnessMockFlow(unittest.TestCase):
    def test_two_calls_allowed_third_refused_without_touching_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy(max_codex_calls=2, max_review_rounds=2)
            state = make_state(tmp, policy)
            workspace = make_workspace(tmp, policy)
            client = MockCodexClient()

            submit_review("diff1", "ctx", workspace, 1, policy, state, client)
            submit_review("diff2", "ctx", workspace, 2, policy, state, client)
            self.assertEqual(client.call_count, 2)

            with self.assertRaises(CallBudgetExceededError):
                submit_review("diff3", "ctx", workspace, 3, policy, state, client)
            self.assertEqual(client.call_count, 2)  # unchanged -- never invoked

    def test_round_cap_independent_of_call_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy(max_codex_calls=5, max_review_rounds=2)
            state = make_state(tmp, policy)
            workspace = make_workspace(tmp, policy)
            client = MockCodexClient()

            submit_review("diff1", "ctx", workspace, 1, policy, state, client)
            submit_review("diff2", "ctx", workspace, 2, policy, state, client)
            with self.assertRaises(RoundBudgetExceededError):
                submit_review("diff3", "ctx", workspace, 3, policy, state, client)
            self.assertEqual(client.call_count, 2)

    def test_quality_gate_blocks_success_on_high_severity_finding(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy()
            state = make_state(tmp, policy)
            workspace = make_workspace(tmp, policy)
            client = MockCodexClient(findings=[Finding(severity="High", file="x.py", summary="bug", evidence="...")])
            response = submit_review("diff", "ctx", workspace, 1, policy, state, client)
            self.assertTrue(has_blocking_findings(response))

    def test_quality_gate_allows_success_with_only_low_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy()
            state = make_state(tmp, policy)
            workspace = make_workspace(tmp, policy)
            client = MockCodexClient(findings=[Finding(severity="Low", file="x.py", summary="style", evidence="...")])
            response = submit_review("diff", "ctx", workspace, 1, policy, state, client)
            self.assertFalse(has_blocking_findings(response))

    def test_audit_trail_records_every_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy()
            state = make_state(tmp, policy)
            workspace = make_workspace(tmp, policy)
            client = MockCodexClient()
            submit_review("diff", "ctx", workspace, 1, policy, state, client)
            events = [r["event"] for r in state.export_audit()]
            self.assertEqual(events, ["call_attempted", "response_received"])

    # --- response.success=False must be distinguished from a normal completion ---

    def test_failed_response_is_recorded_distinctly_and_still_consumes_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy(max_codex_calls=1)
            state = make_state(tmp, policy)
            workspace = make_workspace(tmp, policy)
            client = MockCodexClient(success=False, error="simulated timeout")

            response = submit_review("diff", "ctx", workspace, 1, policy, state, client)
            self.assertFalse(response.success)

            events = [r["event"] for r in state.export_audit()]
            self.assertEqual(events, ["call_attempted", "call_failed"])
            self.assertNotIn("response_received", events)

            reservation_id = state.export_audit()[0]["detail"]["reservation_id"]
            self.assertEqual(state.get_reservation_status(reservation_id), "failed")

            # response.error is free text and must never reach the audit log
            failed_detail = state.export_audit()[1]["detail"]
            self.assertEqual(failed_detail["failure_kind"], "unsuccessful_response")
            self.assertNotIn("simulated timeout", json.dumps(state.export_audit()))

            # the single call budget is now exhausted even though the call failed
            with self.assertRaises(CallBudgetExceededError):
                submit_review("diff2", "ctx", workspace, 2, policy, state, client)

    def test_client_exception_is_recorded_and_reraised_without_refund(self):
        class ExplodingClient:
            call_count = 0

            def review(self, request):
                self.call_count += 1
                raise RuntimeError("simulated crash mid-call")

        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy(max_codex_calls=1)
            state = make_state(tmp, policy)
            workspace = make_workspace(tmp, policy)
            client = ExplodingClient()

            with self.assertRaises(RuntimeError):
                submit_review("diff", "ctx", workspace, 1, policy, state, client)

            events = [r["event"] for r in state.export_audit()]
            self.assertEqual(events, ["call_attempted", "call_failed"])
            with self.assertRaises(CallBudgetExceededError):
                submit_review("diff2", "ctx", workspace, 2, policy, state, client)

    # --- cannot pass the original project root as the review workspace ---

    def test_bare_string_workspace_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy()
            state = make_state(tmp, policy)
            client = MockCodexClient()
            with self.assertRaises(TypeError):
                submit_review("diff", "ctx", "/tmp/not-an-isolated-workspace", 1, policy, state, client)


if __name__ == "__main__":
    unittest.main()
