"""Plan layer: dependencies, scope, cumulative ledger and completion gate — unit tests plus a
mock end-to-end flow through the CLI (no real reviewer, no network, no database)."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from codex_harness import orchestrator as orch
from codex_harness import plan as pl
from codex_harness.exceptions import ForbiddenPathError, PolicyExpiredError, RunStateError

from tests.test_review_loop import BIN, HIGH, LOW, LoopFixture

MED = {"severity": "Medium", "file": "src/sample.py", "summary": "naming", "evidence": "x"}


def task(task_id, deps=(), tests=(), review=False, actions=("code_edit", "codex_review"), globs=("src/*.py",)):
    return {"task_id": task_id, "title": task_id, "depends_on": list(deps), "scope_globs": list(globs),
            "action_classes": list(actions),
            "acceptance": {"required_tests": list(tests), "requires_review": review, "criteria": []}}


def decide(**kw):
    return {fid: {"decision": d, "rationale": f"because-{d.lower()}"} for fid, d in kw.items()}


class PlanFixture(LoopFixture):
    def setUp(self):
        super().setUp()
        doc = json.loads(self.policy_path.read_text())
        doc["action_classes"] = ["code_edit", "test_run", "codex_review"]
        self.policy_path.write_text(json.dumps(doc))
        self.plans_root = self.harness_dir / "plans"

    def plan(self, *tasks, goal="g"):
        return pl.create_plan(self.policy_path, {"goal": goal, "tasks": list(tasks)}, self.plans_root).dir

    def review_run(self, *responses, triage=None, fix=None):
        run_dir = self.start()
        orch.run_review(run_dir, self.script(responses[0]))
        if triage:
            orch.record_triage(run_dir, triage)
        if fix is not None:
            orch.record_fix(run_dir, fix)
            if len(responses) > 1:
                orch.run_review(run_dir, self.script(responses[1]))
        return run_dir


class TestValidation(PlanFixture):
    def test_dag_errors(self):
        for tasks in ([task("A", ["A"])], [task("A", ["B"])], [task("A", ["B"]), task("B", ["A"])],
                      [task("A"), task("A")], [task("bad id")]):
            with self.subTest(tasks=[t["task_id"] for t in tasks]):
                with self.assertRaises(RunStateError):
                    self.plan(*tasks)

    def test_scope_must_be_inside_policy(self):
        with self.assertRaises(RunStateError):
            self.plan(task("A", actions=("code_edit", "local_db_additive_migration")))   # not in policy
        (self.project / "src" / "extra.py").write_text("z = 3\n")                          # exists, not in policy
        with self.assertRaises(ForbiddenPathError):
            self.plan(task("A", globs=("src/*.py",)))
        with self.assertRaises(ForbiddenPathError):
            self.plan(task("A", globs=(".env",)))
        with self.assertRaises(RunStateError):
            self.plan(task("A", globs=("../outside/*",)))

    def test_expired_or_changed_policy(self):
        plan_dir = self.plan(task("A", globs=("src/sample.py",)))
        doc = json.loads(self.policy_path.read_text())
        doc["limits"]["max_codex_calls"] = 9
        self.policy_path.write_text(json.dumps(doc))
        with self.assertRaises(RunStateError):
            pl.start_task(plan_dir, "A")
        doc["limits"]["max_codex_calls"] = 3
        doc["expires_at"] = "2020-01-01T00:00:00+00:00"
        self.policy_path.write_text(json.dumps(doc))
        with self.assertRaises(PolicyExpiredError):
            self.plan(task("B", globs=("src/sample.py",)))


class TestFlow(PlanFixture):
    def test_dependencies_and_carry_over(self):
        plan_dir = self.plan(task("A", globs=("src/sample.py",)), task("B", ["A"], globs=("src/sample.py",)))
        with self.assertRaises(RunStateError):
            pl.start_task(plan_dir, "B")
        pl.start_task(plan_dir, "A")
        item = pl.add_item(plan_dir, "A", "decision_needed", "High", "choose yield model", blocking=True)
        self.assertEqual(pl.complete_task(plan_dir, "A").task("A")["status"], pl.TASK_DONE_WITH_OPEN)
        plan = pl.start_task(plan_dir, "B")
        self.assertEqual(plan.task("B")["carried_over_from_dependencies"], [item["item_id"]])

    def test_ledger_tracks_findings_across_rounds_and_resolves_on_rereview(self):
        plan_dir = self.plan(task("A", globs=("src/sample.py",), review=True))
        pl.start_task(plan_dir, "A")
        run_dir = self.review_run({"findings": [HIGH, MED]},
                                  triage=decide(**{"R1-F1": "ACCEPT", "R1-F2": "DEFER"}), fix=True)
        plan = pl.attach_run(plan_dir, "A", run_dir)
        kinds = {it["item_id"].split(":")[-1]: (it["kind"], it["status"]) for it in plan.data["ledger"]}
        self.assertEqual(kinds["R1-F1"], ("fix_not_rereviewed", "open"))
        self.assertEqual(kinds["R1-F2"], ("deferred", "open"))
        self.assertEqual(kinds["stopped"], ("verification_failed", "open"))          # run not finished yet
        orch.run_review(run_dir, self.script({"findings": []}))                       # independent re-review
        report = pl.plan_report(plan_dir)                                              # syncs runs first
        plan = pl.read_plan(plan_dir)
        status = {it["item_id"].split(":")[-1]: it["status"] for it in plan.data["ledger"]}
        self.assertEqual((status["R1-F1"], status["R1-F2"], status["stopped"]), ("resolved", "open", "resolved"))
        self.assertEqual(report["verdict"], pl.VERDICT_INCOMPLETE)                    # task not finished + DEFER
        self.assertIn("decisions", report["open_by_category"])

    def test_completion_records_missing_tests_and_review(self):
        plan_dir = self.plan(task("A", tests=("unit", "integration"), review=True, globs=("src/sample.py",)))
        pl.start_task(plan_dir, "A")
        pl.record_test(plan_dir, "A", "unit", False, "2 failed")
        plan = pl.complete_task(plan_dir, "A")
        kinds = sorted(it["kind"] for it in plan.data["ledger"] if it["status"] == pl.OPEN)
        self.assertEqual(kinds, ["test_failed", "test_not_run", "verification_failed"])
        self.assertEqual(plan.task("A")["status"], pl.TASK_AWAITING_REVIEW)        # HB-8: review still owed
        v = pl.plan_verdict(plan)
        self.assertEqual(v["verdict"], pl.VERDICT_INCOMPLETE)
        self.assertEqual(sorted(v["open_by_category"]), ["tests", "verification_failed"])

    def test_resolution_rules_and_waiver(self):
        plan_dir = self.plan(task("A", globs=("src/sample.py",), review=True))
        pl.start_task(plan_dir, "A")
        run_dir = self.review_run({"findings": [MED]}, triage=decide(**{"R1-F1": "DEFER"}))
        plan = pl.attach_run(plan_dir, "A", run_dir)
        finding_item = next(it["item_id"] for it in plan.data["ledger"] if it["item_id"].endswith("R1-F1"))
        with self.assertRaises(RunStateError):
            pl.resolve_item(plan_dir, finding_item, "I fixed it")     # findings close only via re-review
        manual = pl.add_item(plan_dir, "A", "test_not_run", "Medium", "streaming test needs DB", blocking=False)
        with self.assertRaises(RunStateError):
            pl.resolve_item(plan_dir, manual["item_id"], " ")
        pl.resolve_item(plan_dir, manual["item_id"], "ran with DB: 12 passed")
        with self.assertRaises(RunStateError):
            pl.waive_item(plan_dir, finding_item, "")
        pl.waive_item(plan_dir, finding_item, "user accepts naming as-is")
        pl.complete_task(plan_dir, "A")
        report = pl.plan_report(plan_dir)
        self.assertEqual(report["verdict"], pl.VERDICT_CONDITIONAL)
        self.assertIn("진위 미검증", report["report_markdown"])
        self.assertIn(finding_item, report["waived_items"])
        # a later sync never silently reopens or closes a waived item
        self.assertEqual(pl.read_plan(plan_dir).item(finding_item)["status"], pl.WAIVED)

    def test_complete_only_when_everything_is_clean(self):
        plan_dir = self.plan(task("A", tests=("unit",), review=True, globs=("src/sample.py",)))
        pl.start_task(plan_dir, "A")
        run_dir = self.review_run({"findings": [LOW]}, {"findings": []},
                                  triage=decide(**{"R1-F1": "ACCEPT"}), fix=True)
        pl.attach_run(plan_dir, "A", run_dir)
        pl.record_test(plan_dir, "A", "unit", True, "5 passed")
        self.assertEqual(pl.complete_task(plan_dir, "A").task("A")["status"], pl.TASK_DONE)
        self.assertEqual(pl.plan_report(plan_dir)["verdict"], pl.VERDICT_COMPLETE)

    def test_stopped_run_is_verification_failed(self):
        plan_dir = self.plan(task("A", globs=("src/sample.py",)))
        pl.start_task(plan_dir, "A")
        run_dir = self.start()
        orch.run_review(run_dir, self.script({"findings": [], "model_id_used": "other"}))
        plan = pl.attach_run(plan_dir, "A", run_dir)
        (item,) = [it for it in plan.data["ledger"] if it["status"] == pl.OPEN]
        self.assertEqual((item["kind"], item["blocking"]), ("verification_failed", True))
        self.assertIn("model_mismatch", item["summary"])

    def _other_policy_run(self, mutate):
        self._n = getattr(self, "_n", 0) + 1
        doc = json.loads(self.policy_path.read_text())
        doc["policy_id"] = f"other-policy-{self._n}"
        mutate(doc)
        other = self.harness_dir / f"other{self._n}.json"
        other.write_text(json.dumps(doc))
        return other, orch.start_run(other, self.harness_dir / f"o{self._n}.db", self.runs_root).dir

    def test_run_from_policy_outside_plan_scope_rejected(self):
        plan_dir = self.plan(task("A", globs=("src/sample.py",)))
        pl.start_task(plan_dir, "A")
        (self.project / "src" / "other.py").write_text("y = 2\n")
        _, run_dir = self._other_policy_run(
            lambda d: d["scope"].__setitem__("allowed_relative_paths", ["src/sample.py", "src/other.py"]))
        with self.assertRaises(RunStateError):
            pl.attach_run(plan_dir, "A", run_dir)

    def test_run_from_other_project_or_changed_policy_rejected(self):
        plan_dir = self.plan(task("A", globs=("src/sample.py",)))
        pl.start_task(plan_dir, "A")
        other_project = self.harness_dir / "proj2"
        (other_project / "src").mkdir(parents=True)
        (other_project / "src" / "sample.py").write_text("x = 1\n")
        _, run_dir = self._other_policy_run(lambda d: d["scope"].__setitem__("project_root", str(other_project)))
        with self.assertRaises(RunStateError):
            pl.attach_run(plan_dir, "A", run_dir)
        other, run_dir = self._other_policy_run(lambda d: None)
        doc = json.loads(other.read_text())
        doc["limits"]["max_codex_calls"] = 9                     # changed after the run started
        other.write_text(json.dumps(doc))
        with self.assertRaises(RunStateError):
            pl.attach_run(plan_dir, "A", run_dir)

    def test_run_from_narrower_review_policy_accepted(self):
        plan_dir = self.plan(task("A", globs=("src/sample.py",)))
        pl.start_task(plan_dir, "A")
        _, run_dir = self._other_policy_run(lambda d: None)      # same single file → subset
        plan = pl.attach_run(plan_dir, "A", run_dir)
        self.assertEqual(len(plan.task("A")["runs"]), 1)


class TestLateReviewAndNext(PlanFixture):
    """HB-8: a review that arrives after the task was closed, plus plan-next / plan-approvals."""

    def test_awaiting_review_then_late_review_closes_task(self):
        plan_dir = self.plan(task("A", tests=("unit",), review=True, globs=("src/sample.py",)),
                             task("B", ["A"], globs=("src/sample.py",)))
        pl.start_task(plan_dir, "A")
        pl.record_test(plan_dir, "A", "unit", True, "ok")
        self.assertEqual(pl.complete_task(plan_dir, "A").task("A")["status"], pl.TASK_AWAITING_REVIEW)
        nxt = pl.plan_next(plan_dir)
        self.assertEqual(nxt["runnable"], ["B"])                                      # dependents may proceed
        self.assertTrue(any(r.startswith("review:") for r in nxt["blocked"]["A"]))
        self.assertEqual(pl.plan_approvals(plan_dir)["review_budget_needed_for"], ["A"])
        self.assertEqual(pl.plan_verdict(pl.read_plan(plan_dir))["verdict"], pl.VERDICT_INCOMPLETE)
        run_dir = self.review_run({"findings": [LOW]}, {"findings": []}, triage=decide(**{"R1-F1": "ACCEPT"}), fix=True)
        plan = pl.attach_run(plan_dir, "A", run_dir)                                  # attaching after close works
        self.assertEqual(plan.task("A")["status"], pl.TASK_DONE)
        self.assertEqual(plan.item("task:A:review_missing")["status"], pl.RESOLVED)

    def test_late_review_with_open_fix_stays_open_until_rereview(self):
        plan_dir = self.plan(task("A", review=True, globs=("src/sample.py",)))
        pl.start_task(plan_dir, "A")
        pl.complete_task(plan_dir, "A")
        run_dir = self.review_run({"findings": [HIGH]}, triage=decide(**{"R1-F1": "ACCEPT"}), fix=True)
        plan = pl.attach_run(plan_dir, "A", run_dir)                                  # run not completed yet
        self.assertEqual(plan.task("A")["status"], pl.TASK_AWAITING_REVIEW)
        orch.run_review(run_dir, self.script({"findings": []}))                       # re-review in the same run
        report = pl.plan_report(plan_dir)                                             # sync + refresh
        self.assertEqual(pl.read_plan(plan_dir).task("A")["status"], pl.TASK_DONE)
        self.assertEqual(report["verdict"], pl.VERDICT_COMPLETE)

    def test_done_task_without_open_items_rejects_attach(self):
        plan_dir = self.plan(task("A", globs=("src/sample.py",)))
        pl.start_task(plan_dir, "A")
        pl.complete_task(plan_dir, "A")
        with self.assertRaises(RunStateError):
            pl.attach_run(plan_dir, "A", self.start())

    def test_next_reports_dependencies_scope_and_decisions(self):
        plan_dir = self.plan(task("A", globs=("src/sample.py",)), task("B", ["A"], globs=("src/sample.py",)))
        nxt = pl.plan_next(plan_dir)
        self.assertEqual((nxt["runnable"], nxt["blocked"]), (["A"], {"B": ["dependency:A"]}))
        pl.start_task(plan_dir, "A")
        pl.add_item(plan_dir, "A", "decision_needed", "Medium", "pick a loss model", blocking=False)
        pl.complete_task(plan_dir, "A")
        nxt = pl.plan_next(plan_dir)
        self.assertEqual(nxt["runnable"], ["B"])
        self.assertTrue(nxt["blocked"]["A"][0].startswith("decision:"))
        appr = pl.plan_approvals(plan_dir)
        self.assertEqual([d["summary"] for d in appr["decisions"]], ["pick a loss model"])
        self.assertFalse(appr["nothing_to_approve"])

    def _one_call_policy(self, name):
        doc = json.loads(self.policy_path.read_text())
        doc["policy_id"] = name
        doc["limits"]["max_codex_calls"] = 1
        doc["limits"]["max_review_rounds"] = 1
        path = self.harness_dir / f"{name}.json"
        path.write_text(json.dumps(doc))
        return path

    def test_clean_rereview_run_closes_budget_exhausted_fixes(self):
        plan_dir = self.plan(task("A", review=True, globs=("src/sample.py",)))
        pl.start_task(plan_dir, "A")
        pl.complete_task(plan_dir, "A")
        p1 = self._one_call_policy("one-a")
        run1 = orch.start_run(p1, self.harness_dir / "a.db", self.runs_root).dir
        orch.run_review(run1, self.script({"findings": [HIGH]}))
        orch.record_triage(run1, decide(**{"R1-F1": "ACCEPT"}))
        orch.record_fix(run1, True)
        self.assertEqual(orch._read_run(run1).data["stop_reason"], "budget_exhausted_fixes_not_rereviewed")
        plan = pl.attach_run(plan_dir, "A", run1)
        self.assertEqual(plan.task("A")["status"], pl.TASK_AWAITING_REVIEW)
        p2 = self._one_call_policy("one-b")
        run2 = orch.start_run(p2, self.harness_dir / "b.db", self.runs_root, rereview_of=[run1]).dir
        orch.run_review(run2, self.script({"findings": []}))
        plan = pl.attach_run(plan_dir, "A", run2)
        status = {it["item_id"]: it["status"] for it in plan.data["ledger"]}
        rid1 = orch._read_run(run1).data["run_id"]
        self.assertEqual(status[f"run:{rid1}:R1-F1"], pl.RESOLVED)
        self.assertEqual(status[f"run:{rid1}:stopped"], pl.RESOLVED)
        self.assertEqual(plan.task("A")["status"], pl.TASK_DONE)
        report = pl.plan_report(plan_dir)                                  # re-sync must not reopen
        self.assertEqual(report["verdict"], pl.VERDICT_COMPLETE)

    def test_rereview_with_findings_or_outside_scope_does_not_close(self):
        plan_dir = self.plan(task("A", review=True, globs=("src/sample.py",)))
        pl.start_task(plan_dir, "A")
        pl.complete_task(plan_dir, "A")
        run1 = orch.start_run(self._one_call_policy("one-c"), self.harness_dir / "c.db", self.runs_root).dir
        orch.run_review(run1, self.script({"findings": [HIGH]}))
        orch.record_triage(run1, decide(**{"R1-F1": "ACCEPT"}))
        orch.record_fix(run1, True)
        pl.attach_run(plan_dir, "A", run1)
        run2 = orch.start_run(self._one_call_policy("one-d"), self.harness_dir / "d.db", self.runs_root,
                              rereview_of=[run1]).dir
        orch.run_review(run2, self.script({"findings": [MED]}))             # re-review still finds something
        plan = pl.attach_run(plan_dir, "A", run2)
        rid1 = orch._read_run(run1).data["run_id"]
        self.assertEqual(plan.item(f"run:{rid1}:R1-F1")["status"], pl.OPEN)
        doc = json.loads(self.policy_path.read_text())
        doc["policy_id"] = "narrow"
        doc["scope"]["allowed_relative_paths"] = []
        doc["scope"]["include_globs"] = ["src/none_*.py"]
        (self.project / "src" / "none_x.py").write_text("q = 1\n")
        narrow = self.harness_dir / "narrow.json"
        narrow.write_text(json.dumps(doc))
        with self.assertRaises(RunStateError):                                # run1 reviewed src/sample.py
            orch.start_run(narrow, self.harness_dir / "n.db", self.runs_root, rereview_of=[run1])

    def test_next_all_blocked_when_only_approvals_remain(self):
        plan_dir = self.plan(task("A", review=True, globs=("src/sample.py",)))
        pl.start_task(plan_dir, "A")
        pl.complete_task(plan_dir, "A")
        self.assertTrue(pl.plan_next(plan_dir)["all_blocked"])


class TestCliEndToEnd(PlanFixture):
    def cli(self, *args):
        env = {k: v for k, v in os.environ.items() if k != "CODEX_HARNESS_PHASE_E_ACTIVE"}
        out = subprocess.run([sys.executable, str(BIN), *args], capture_output=True, text=True, env=env)
        return out.returncode, json.loads(out.stdout)

    def write_json(self, name, data):
        path = self.harness_dir / name
        path.write_text(json.dumps(data))
        return str(path)

    def test_phase_with_three_tasks(self):
        spec = {"goal": "yield analysis phase", "tasks": [
            task("T1", tests=("unit",), review=True, globs=("src/sample.py",)),
            task("T2", deps=("T1",), tests=("unit",), review=True, globs=("src/sample.py",)),
            task("T3", review=False, globs=("src/sample.py",), actions=("code_edit",)),
        ]}
        code, out = self.cli("plan-init", "--policy", str(self.policy_path), "--spec", self.write_json("spec.json", spec),
                             "--plans-root", str(self.plans_root))
        self.assertEqual(code, 0)
        plan = out["plan_dir"]
        self.assertEqual(self.cli("task-start", "--plan", plan, "--task", "T2")[0], 2)    # T1 not finished

        # T1: reviewer finds a High, Claude fixes, re-review clean, tests pass -> done
        self.cli("task-start", "--plan", plan, "--task", "T1")
        code, run = self.cli("start", "--policy", str(self.policy_path), "--state-db", str(self.db),
                             "--runs-root", str(self.runs_root))
        run = run["run_dir"]
        self.cli("review", "--run", run, "--mock-script", self.write_json("m1.json", {"responses": [{"findings": [HIGH]}]}))
        self.cli("triage", "--run", run, "--decisions", self.write_json("t1.json", decide(**{"R1-F1": "ACCEPT"})))
        self.cli("fixed", "--run", run, "--tests", "passed")
        self.cli("review", "--run", run, "--mock-script", self.write_json("m2.json", {"responses": [{"findings": []}]}))
        self.cli("task-attach-run", "--plan", plan, "--task", "T1", "--run", run)
        self.cli("task-test", "--plan", plan, "--task", "T1", "--name", "unit", "--result", "passed")
        code, out = self.cli("task-complete", "--plan", plan, "--task", "T1")
        self.assertEqual(out["task_status"], "done")

        # T2: a Medium is deferred to the user, required test never run
        self.cli("task-start", "--plan", plan, "--task", "T2")
        code, run2 = self.cli("start", "--policy", str(self.policy_path), "--state-db", str(self.db),
                              "--runs-root", str(self.runs_root))
        run2 = run2["run_dir"]
        self.cli("review", "--run", run2, "--mock-script", self.write_json("m3.json", {"responses": [{"findings": [MED]}]}))
        self.cli("triage", "--run", run2, "--decisions", self.write_json("t2.json", decide(**{"R1-F1": "DEFER"})))
        self.cli("task-attach-run", "--plan", plan, "--task", "T2", "--run", run2)
        code, out = self.cli("task-complete", "--plan", plan, "--task", "T2")
        self.assertEqual(out["task_status"], "done_with_open_items")

        # T3 never started
        code, report = self.cli("plan-report", "--plan", plan)
        self.assertEqual((code, report["verdict"]), (5, "incomplete"))
        self.assertEqual(report["unfinished_tasks"], ["T3"])
        self.assertEqual(sorted(report["open_by_category"]), ["decisions", "tests"])
        md = report["report_markdown"]
        for text in ("결정 대기", "미실행·실패한 필수 테스트", "| T3 | pending |"):
            self.assertIn(text, md)
        self.assertTrue(Path(report["report_path"]).is_file())


if __name__ == "__main__":
    unittest.main()
