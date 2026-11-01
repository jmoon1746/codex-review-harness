import os
import tempfile
import unittest
from pathlib import Path

from codex_harness.exceptions import ForbiddenPathError
from codex_harness.workspace import IsolatedWorkspace, build_review_workspace, resolve_allowed_paths

from tests.helpers import SAMPLE_PROJECT_ROOT, make_policy


class TestWorkspace(unittest.TestCase):
    def test_allowlisted_file_is_resolved(self):
        policy = make_policy(allowed_relative_paths=["src/sample.py"])
        resolved = resolve_allowed_paths(policy)
        self.assertEqual(len(resolved), 1)
        self.assertTrue(resolved[0].is_relative_to(SAMPLE_PROJECT_ROOT.resolve()))

    def test_path_traversal_is_rejected(self):
        policy = make_policy(allowed_relative_paths=["../outside.py"])
        with self.assertRaises(ForbiddenPathError):
            resolve_allowed_paths(policy)

    def test_nonexistent_allowlisted_path_raises(self):
        policy = make_policy(allowed_relative_paths=["src/does_not_exist.py"])
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ForbiddenPathError):
                build_review_workspace(policy, Path(tmp) / "workspace")

    def test_only_allowlisted_file_is_copied_env_excluded(self):
        policy = make_policy(allowed_relative_paths=["src/sample.py"])
        with tempfile.TemporaryDirectory() as tmp:
            workspace = build_review_workspace(policy, Path(tmp) / "workspace")
            self.assertEqual(workspace.manifest, ("src/sample.py",))
            self.assertFalse((workspace.path / ".env").exists())

    def test_workspace_copy_is_independent_of_source(self):
        policy = make_policy(allowed_relative_paths=["src/sample.py"])
        with tempfile.TemporaryDirectory() as tmp:
            workspace = build_review_workspace(policy, Path(tmp) / "workspace")
            copied = workspace.path / "src" / "sample.py"
            original = SAMPLE_PROJECT_ROOT / "src" / "sample.py"
            self.assertEqual(copied.read_text(), original.read_text())

    def test_symlink_escaping_project_root_is_rejected(self):
        """Regression guard: a symlink inside project_root pointing
        outside it must be caught the same way `..` traversal is --
        Path.resolve() follows the symlink before the containment check
        runs."""
        with tempfile.TemporaryDirectory() as outside, tempfile.TemporaryDirectory() as proj:
            secret = Path(outside) / "secret.txt"
            secret.write_text("TOP_SECRET_OUTSIDE_PROJECT_ROOT")
            link = Path(proj) / "innocent_link.txt"
            os.symlink(secret, link)

            policy = make_policy(
                project_root=Path(proj),
                allowed_relative_paths=["innocent_link.txt"],
            )
            with tempfile.TemporaryDirectory() as ws:
                with self.assertRaises(ForbiddenPathError):
                    build_review_workspace(policy, Path(ws) / "out")

    def test_absolute_path_allowlist_entry_is_rejected(self):
        policy = make_policy(allowed_relative_paths=["/etc/passwd"])
        with self.assertRaises(ForbiddenPathError):
            resolve_allowed_paths(policy)


class TestIsolatedWorkspaceSelfVerification(unittest.TestCase):
    """Covers '원본 프로젝트를 Workspace로 전달하는 우회 시도' -- these
    construct IsolatedWorkspace directly, bypassing build_review_workspace
    entirely, to prove __post_init__ itself (not just the builder
    function) is what actually enforces isolation."""

    def test_passing_project_root_itself_as_workspace_is_rejected(self):
        policy = make_policy()
        with self.assertRaises(ForbiddenPathError):
            IsolatedWorkspace(
                path=policy.project_root,
                project_root=policy.project_root,
                manifest=(),
                source_policy_id=policy.policy_id,
                built_at="x",
            )

    def test_passing_an_ancestor_of_project_root_as_workspace_is_rejected(self):
        policy = make_policy()
        with self.assertRaises(ForbiddenPathError):
            IsolatedWorkspace(
                path=policy.project_root.parent,
                project_root=policy.project_root,
                manifest=(),
                source_policy_id=policy.policy_id,
                built_at="x",
            )

    def test_workspace_with_extra_unmanifested_file_is_rejected_on_verify(self):
        """If a file appears in the workspace directory that isn't in
        the manifest (e.g. a bug elsewhere drops something extra in),
        .verify() must catch it -- not just at construction, but on
        every explicit re-check."""
        policy = make_policy(allowed_relative_paths=["src/sample.py"])
        with tempfile.TemporaryDirectory() as tmp:
            workspace = build_review_workspace(policy, Path(tmp) / "workspace")
            # simulate a bug/tamper: an extra file appears after the fact
            (workspace.path / "unexpected_extra_file.txt").write_text("should not be here")
            with self.assertRaises(ForbiddenPathError):
                workspace.verify()

    def test_nonexistent_workspace_path_is_rejected(self):
        policy = make_policy()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ForbiddenPathError):
                IsolatedWorkspace(
                    path=Path(tmp) / "never_created",
                    project_root=policy.project_root,
                    manifest=(),
                    source_policy_id=policy.policy_id,
                    built_at="x",
                )


if __name__ == "__main__":
    unittest.main()
