import unittest

from codex_harness.exceptions import PolicyValidationError

from tests.helpers import make_policy


class TestPolicyValidation(unittest.TestCase):
    def test_default_policy_is_valid(self):
        policy = make_policy()
        self.assertEqual(policy.max_codex_calls, 2)
        self.assertEqual(policy.max_review_rounds, 2)

    def test_allowed_relative_paths_is_a_tuple_not_a_list(self):
        """Regression guard: allowed_relative_paths must be a genuinely
        immutable tuple -- a plain list inside a frozen dataclass could
        still be mutated after approval (the exact bug found in this
        audit)."""
        policy = make_policy()
        self.assertIsInstance(policy.allowed_relative_paths, tuple)
        with self.assertRaises(AttributeError):
            policy.allowed_relative_paths.append("anything")  # tuples have no .append

    def test_rejects_non_restricted_network(self):
        with self.assertRaises(PolicyValidationError):
            make_policy(network_policy="unrestricted")

    def test_rejects_non_readonly_sandbox(self):
        with self.assertRaises(PolicyValidationError):
            make_policy(sandbox_mode="workspace-write")

    def test_rejects_install_permission(self):
        with self.assertRaises(PolicyValidationError):
            make_policy(install_permission=True)

    def test_rejects_git_permission(self):
        with self.assertRaises(PolicyValidationError):
            make_policy(git_permission=True)

    def test_rejects_deploy_permission(self):
        with self.assertRaises(PolicyValidationError):
            make_policy(deploy_permission=True)

    def test_rejects_api_key_billing_permission(self):
        with self.assertRaises(PolicyValidationError):
            make_policy(api_key_billing_permission=True)

    def test_rejects_hard_budget_guarantee(self):
        with self.assertRaises(PolicyValidationError):
            make_policy(budget_is_hard_guarantee=True)

    def test_rejects_negative_limits(self):
        with self.assertRaises(PolicyValidationError):
            make_policy(max_codex_calls=-1)

    def test_rejects_empty_allowlist_entry(self):
        with self.assertRaises(PolicyValidationError):
            make_policy(allowed_relative_paths=("src/sample.py", ""))

    def test_rejects_whitespace_only_allowlist_entry(self):
        with self.assertRaises(PolicyValidationError):
            make_policy(allowed_relative_paths=("   ",))

    def test_rejects_mismatched_requested_model_id(self):
        """The approved model is part of the policy itself now -- a
        policy cannot silently target a different model than the
        harness's single hardcoded reviewer model."""
        with self.assertRaises(PolicyValidationError):
            make_policy(requested_model_id="some-other-model")

    def test_content_hash_is_deterministic(self):
        policy = make_policy(policy_id="same-id")
        self.assertEqual(policy.content_hash(), policy.content_hash())

    def test_content_hash_differs_when_limits_differ(self):
        a = make_policy(policy_id="same-id", max_codex_calls=2)
        b = make_policy(policy_id="same-id", max_codex_calls=3)
        self.assertNotEqual(a.content_hash(), b.content_hash())


if __name__ == "__main__":
    unittest.main()
