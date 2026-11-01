import tempfile
import unittest

from codex_harness.codex_client import RealCodexClient
from codex_harness.exceptions import CallBudgetExceededError, RealExecutionDisabledError
from codex_harness.harness import submit_review

from tests.helpers import make_policy, make_state, make_workspace


class TestRealClientDisabled(unittest.TestCase):
    def test_real_client_always_raises(self):
        client = RealCodexClient()
        with self.assertRaises(RealExecutionDisabledError):
            client.review(None)

    def test_wiring_real_client_into_harness_still_fails_at_call_time_and_consumes_budget(self):
        """Defense in depth: even if a future bug wired RealCodexClient
        into the harness during Phase A~C, the call itself still raises
        before any subprocess could ever be created -- and the attempt
        is still counted/recorded, never silently refunded."""
        with tempfile.TemporaryDirectory() as tmp:
            policy = make_policy(max_codex_calls=1)
            state = make_state(tmp, policy)
            workspace = make_workspace(tmp, policy)
            client = RealCodexClient()

            with self.assertRaises(RealExecutionDisabledError):
                submit_review("diff", "ctx", workspace, 1, policy, state, client)

            self.assertEqual(state.codex_calls_made, 1)
            events = [r["event"] for r in state.export_audit()]
            self.assertEqual(events, ["call_attempted", "call_failed"])

            with self.assertRaises(CallBudgetExceededError):
                submit_review("diff2", "ctx", workspace, 2, policy, state, client)


if __name__ == "__main__":
    unittest.main()
