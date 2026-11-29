"""Envelope v2 policy fields: expiry, include/exclude globs, action classes, approval mode —
and backward compatibility with v1 policies (same content hash, same behaviour)."""
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from codex_harness import orchestrator as orch
from codex_harness.exceptions import (
    ForbiddenPathError,
    PolicyExpiredError,
    PolicySchemaError,
    PolicyValidationError,
    RunStateError,
)
from codex_harness.fingerprint import stable_hash
from codex_harness.hook_support import evaluate_codex_command
from codex_harness.policy import LEGACY_ACTION_CLASSES, load_policy
from codex_harness.state import HarnessState
from codex_harness.storage import SqliteBudgetStore
from codex_harness.workspace import build_review_workspace, resolve_allowed_paths

from tests.helpers import SAMPLE_PROJECT_ROOT, make_policy

UTC = timezone.utc


def doc(project_root, **v2):
    d = {
        "policy_id": "v2-policy", "approved_at": "2026-11-12T00:00:00+00:00", "approved_by": "user",
        "requested_model_id": "gpt-6.1-sol",
        "scope": {"project_root": str(project_root), "allowed_relative_paths": ["src/sample.py"],
                  "network_policy": "restricted", "sandbox_mode": "read-only"},
        "limits": {"max_codex_calls": 2, "max_review_rounds": 2, "budget_is_hard_guarantee": False,
                   "max_budget_usd_estimate": None, "per_call_timeout_seconds": 60},
        "permissions": {"install": False, "git": False, "deploy": False, "api_key_billing": False},
    }
    scope_keys = {"include_globs", "exclude_globs"}
    for k, v in v2.items():
        if k in scope_keys:
            d["scope"][k] = v
        elif k == "allowed_relative_paths":
            d["scope"][k] = v
        else:
            d[k] = v
    return d


class Fixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.project = tmp / "project"
        shutil.copytree(SAMPLE_PROJECT_ROOT, self.project)
        for rel, text in [("src/other.py", "x = 1\n"), ("src/pkg/deep.py", "y = 2\n"), ("tests/test_a.py", "\n"),
                          ("data/raw/raw.csv", "a\n"), ("config/db_secret.txt", "s\n"), ("keys/server.pem", "k\n"),
                          ("src/.env.local", "K=V\n"), ("docs/notes.md", "n\n")]:
            (self.project / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.project / rel).write_text(text)
        self.harness = tmp / "harness"
        self.harness.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, **v2) -> Path:
        path = self.harness / "policy.json"
        path.write_text(json.dumps(doc(self.project, **v2)))
        return path

    def rel_files(self, policy):
        root = policy.project_root.resolve()
        return sorted(p.relative_to(root).as_posix() for p in resolve_allowed_paths(policy))


class TestBackwardCompatibility(Fixture):
    def test_v1_document_loads_with_defaults_and_same_hash(self):
        policy = load_policy(self.write())
        self.assertEqual((policy.expires_at, policy.include_globs, policy.exclude_globs, policy.action_classes,
                          policy.approval_mode), (None, (), (), (), "per_call"))
        self.assertEqual(policy.effective_action_classes, LEGACY_ACTION_CLASSES)
        v1_hash = stable_hash(policy.policy_id, policy.approved_at, policy.approved_by, str(policy.project_root),
                              "|".join(policy.allowed_relative_paths), policy.network_policy, policy.sandbox_mode,
                              policy.requested_model_id, str(policy.max_codex_calls), str(policy.max_review_rounds),
                              str(policy.budget_is_hard_guarantee), str(policy.max_budget_usd_estimate),
                              str(policy.per_call_timeout_seconds), str(policy.install_permission),
                              str(policy.git_permission), str(policy.deploy_permission),
                              str(policy.api_key_billing_permission))
        self.assertEqual(policy.content_hash(), v1_hash)

    def test_v2_fields_change_the_hash(self):
        a = load_policy(self.write()).content_hash()
        b = load_policy(self.write(expires_at="2030-01-01T00:00:00+00:00")).content_hash()
        c = load_policy(self.write(action_classes=["codex_review", "test_run"])).content_hash()
        self.assertEqual(len({a, b, c}), 3)


class TestExpiry(Fixture):
    def test_timezone_required_and_parsed(self):
        with self.assertRaises(PolicySchemaError):
            load_policy(self.write(expires_at="2030-01-01T00:00:00"))
        with self.assertRaises(PolicySchemaError):
            load_policy(self.write(expires_at="tomorrow"))
        policy = load_policy(self.write(expires_at="2030-01-01T09:00:00+09:00"))
        self.assertEqual(policy.expires_at_utc, datetime(2030, 1, 1, 0, 0, tzinfo=UTC))

    def test_store_refuses_reservation_after_expiry_inside_transaction(self):
        exp = datetime(2030, 1, 1, tzinfo=UTC)
        clock = {"now": exp - timedelta(seconds=1)}
        store = SqliteBudgetStore(self.harness / "s.db", "p1", "h", 5, 5, expires_at=exp, now_fn=lambda: clock["now"])
        store.reserve_call(1, "r1")
        clock["now"] = exp
        with self.assertRaises(PolicyExpiredError):
            store.reserve_call(2, "r2")
        self.assertEqual(store.get_counts(), (1, 1))

    def test_orchestrator_refuses_expired_policy_and_stops_run_that_expires(self):
        with self.assertRaises(PolicyExpiredError):
            orch.start_run(self.write(expires_at="2020-01-01T00:00:00+00:00"), self.harness / "a.db",
                           self.harness / "runs")
        path = self.write(expires_at="2030-01-01T00:00:00+00:00")
        run = orch.start_run(path, self.harness / "b.db", self.harness / "runs")
        later = datetime(2031, 1, 1, tzinfo=UTC)
        with mock.patch("codex_harness.storage.datetime") as fake:
            fake.now.return_value = later
            run = orch.run_review(run.dir, orch.ScriptedMockClient({"responses": [{"findings": []}]}))
        self.assertEqual((run.status, run.data["stop_reason"]), (orch.STOPPED, "policy_expired"))
        self.assertEqual(HarnessState(self.harness / "b.db", load_policy(path)).codex_calls_made, 0)

    def test_hook_denies_with_expired_policy(self):
        policy = self.write(expires_at="2020-01-01T00:00:00+00:00")
        env = {"CODEX_HARNESS_POLICY_PATH": str(policy), "CODEX_HARNESS_DB_PATH": str(self.harness / "h.db")}
        with mock.patch.dict(os.environ, env):
            d = evaluate_codex_command("codex exec -s read-only -m gpt-6.1-sol -")
        self.assertEqual((d.permission_decision, d.reason), ("deny", "policy_expired"))


class TestActionClassesAndApprovalMode(Fixture):
    def test_unknown_or_forbidden_classes_rejected(self):
        for bad in (["push"], ["delete_data"], ["paid_api"], ["global_settings"], ["package_install"], []):
            with self.subTest(bad=bad):
                with self.assertRaises(PolicySchemaError):
                    load_policy(self.write(action_classes=bad))
        with self.assertRaises(PolicyValidationError):
            make_policy(action_classes=("code_edit", "code_edit"))

    def test_review_requires_codex_review_class(self):
        with self.assertRaises(RunStateError):
            orch.start_run(self.write(action_classes=["code_edit", "test_run"]), self.harness / "c.db",
                           self.harness / "runs")
        orch.start_run(self.write(action_classes=["code_edit", "codex_review"]), self.harness / "d.db",
                       self.harness / "runs")

    def test_envelope_must_be_small_short_and_review_only(self):
        ok = dict(approval_mode="envelope", action_classes=["codex_review"],
                  expires_at="2026-11-20T00:00:00+00:00")
        policy = load_policy(self.write(**ok))
        self.assertEqual(policy.approval_mode, "envelope")
        bad = [dict(ok, action_classes=["codex_review", "code_edit"]),         # not review-only
               dict(ok, action_classes=None),                                    # legacy default isn't explicit
               dict(ok, expires_at=None),                                        # no expiry
               dict(ok, expires_at="2027-01-30T00:00:00+00:00"),                 # longer than 14 days
               dict(ok, include_globs=["src/*.py"]),                             # file set must be explicit
               dict(ok, approval_mode="unlimited")]
        for kw in bad:
            kw = {k: v for k, v in kw.items() if v is not None}
            with self.subTest(kw=kw):
                with self.assertRaises((PolicySchemaError, PolicyValidationError)):
                    load_policy(self.write(**kw))
        doc_ = json.loads(self.write(**ok).read_text())
        doc_["limits"]["max_codex_calls"] = 5                                      # above ENVELOPE_MAX_CALLS
        path = Path(self._tmp.name) / "big.json"
        path.write_text(json.dumps(doc_))
        with self.assertRaises(PolicyValidationError):
            load_policy(path)

    def test_envelope_expiry_limit_is_exact_not_truncated_to_whole_days(self):
        """Regression: the limit used `.days`, which truncates, so 14 days 23 hours was accepted."""
        base = json.loads(self.write(approval_mode="envelope", action_classes=["codex_review"],
                                     expires_at="2026-11-20T00:00:00+00:00").read_text())
        approved = datetime.fromisoformat(base["approved_at"])
        if approved.tzinfo is None:
            approved = approved.replace(tzinfo=timezone.utc)
        path = Path(self._tmp.name) / "edge.json"

        base["expires_at"] = (approved + timedelta(days=14)).isoformat()            # exactly 14 days: allowed
        path.write_text(json.dumps(base))
        self.assertEqual(load_policy(path).approval_mode, "envelope")

        for extra in (timedelta(seconds=1), timedelta(hours=23)):                    # anything past 14 days: refused
            base["expires_at"] = (approved + timedelta(days=14) + extra).isoformat()
            path.write_text(json.dumps(base))
            with self.subTest(extra=str(extra)):
                with self.assertRaises(PolicyValidationError):
                    load_policy(path)


class TestGlobScope(Fixture):
    def test_include_globs_never_reach_mandatory_excludes(self):
        policy = load_policy(self.write(allowed_relative_paths=[], include_globs=["**/*"]))
        files = self.rel_files(policy)
        self.assertIn("src/pkg/deep.py", files)
        self.assertIn("docs/notes.md", files)
        for excluded in (".env", "src/.env.local", "data/raw/raw.csv", "config/db_secret.txt", "keys/server.pem"):
            self.assertNotIn(excluded, files)

    def test_policy_exclude_globs_apply(self):
        policy = load_policy(self.write(allowed_relative_paths=[], include_globs=["**/*.py"],
                                        exclude_globs=["tests/**"]))
        self.assertEqual(self.rel_files(policy), ["src/other.py", "src/pkg/deep.py", "src/sample.py"])

    def test_explicit_path_matching_exclude_is_rejected(self):
        for bad in (".env", "data/raw/raw.csv", "config/db_secret.txt"):
            with self.subTest(bad=bad):
                with self.assertRaises(PolicyValidationError):
                    load_policy(self.write(allowed_relative_paths=[bad]))
        # 정책 자신의 exclude_globs와 겹치는 명시 경로도 생성 시점에 거부된다.
        with self.assertRaises(PolicyValidationError):
            load_policy(self.write(allowed_relative_paths=["docs/notes.md"], exclude_globs=["docs/**"]))

    def test_resolve_rejects_explicit_symlink_into_excluded_target(self):
        # 생성 시점 검사는 적힌 경로만 본다 — 실제 대상이 제외 경로인 심볼릭 링크는 해석 시점에 거부된다.
        os.symlink(self.project / "data" / "raw" / "raw.csv", self.project / "src" / "data_link.csv")
        policy = load_policy(self.write(allowed_relative_paths=["src/data_link.csv"]))
        with self.assertRaises(ForbiddenPathError):
            resolve_allowed_paths(policy)

    def test_symlink_to_excluded_file_is_not_laundered_in(self):
        os.symlink(self.project / ".env", self.project / "src" / "settings.py")
        policy = load_policy(self.write(allowed_relative_paths=[], include_globs=["src/*.py"]))
        self.assertNotIn("src/settings.py", self.rel_files(policy))
        self.assertNotIn(".env", self.rel_files(policy))

    def test_traversal_globs_rejected(self):
        for bad in (["../*"], ["/etc/*"], ["src/../../x"]):
            with self.subTest(bad=bad):
                with self.assertRaises(PolicySchemaError):
                    load_policy(self.write(include_globs=bad))

    def test_workspace_built_from_globs(self):
        policy = load_policy(self.write(allowed_relative_paths=[], include_globs=["src/**/*.py"]))
        ws = build_review_workspace(policy, self.harness / "ws")
        self.assertEqual(ws.manifest, ("src/other.py", "src/pkg/deep.py", "src/sample.py"))
        self.assertFalse((self.harness / "ws" / ".env").exists())


if __name__ == "__main__":
    unittest.main()
