import tempfile
import unittest
from pathlib import Path

from codex_harness.codex_client import MockCodexClient
from codex_harness.exceptions import CallBudgetExceededError, ModelMismatchError
from codex_harness.harness import submit_review
from codex_harness.state import HarnessState

from tests.helpers import make_policy, make_state, make_workspace


class TestModelGuard(unittest.TestCase):
    def test_matching_model_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy()
            state = make_state(tmp, policy)
            workspace = make_workspace(tmp, policy)
            client = MockCodexClient(model_id_used="gpt-6.1-sol")
            response = submit_review("diff", "ctx", workspace, 1, policy, state, client)
            self.assertTrue(response.model_id_matches_requested)

    def test_mismatched_model_raises_and_is_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy()
            state = make_state(tmp, policy)
            workspace = make_workspace(tmp, policy)
            client = MockCodexClient(model_id_used="gpt-5.4-mini")  # silently-substituted smaller model

            with self.assertRaises(ModelMismatchError):
                submit_review("diff", "ctx", workspace, 1, policy, state, client)

            events = [r["event"] for r in state.export_audit()]
            self.assertIn("model_mismatch", events)

    def test_mismatched_model_still_consumes_call_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy(max_codex_calls=2)
            state = make_state(tmp, policy)
            workspace = make_workspace(tmp, policy)
            client = MockCodexClient(model_id_used="gpt-5.4-mini")

            for round_number in (1, 2):
                with self.assertRaises(ModelMismatchError):
                    submit_review("diff", "ctx", workspace, round_number, policy, state, client)

            self.assertEqual(state.codex_calls_made, 2)
            with self.assertRaises(CallBudgetExceededError):
                submit_review("diff", "ctx", workspace, 3, policy, state, client)
            self.assertEqual(client.call_count, 2)  # third attempt never reached the client


if __name__ == "__main__":
    unittest.main()
