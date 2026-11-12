"""Command-line entry point for the review loop (`bin/review-harness`).

Every command prints one JSON object on stdout. Exit codes:
  0  command applied (the run may now be in any status -- read `status`)
  2  usage / run-state error, nothing changed
  3  the run is now STOPPED (fail-closed stop; read `stop_reason`)
  4  real review refused at pre-flight (no approval / no executable);
     nothing was reserved, the run is unchanged and may be retried
  5  plan-report verdict is not 'complete' (conditionally_complete / incomplete)

Real reviews need ALL of: `--real`, CODEX_HARNESS_PHASE_E_ACTIVE=1 in
that one command's environment, a valid policy with remaining budget.
The project's PreToolUse hook turns any such command into a user
confirmation prompt ("ask"), so each real call is approved individually.
"""
import argparse
import json
import sys
from pathlib import Path

from codex_harness import orchestrator as orch
from codex_harness import plan as plans
from codex_harness.codex_client import RealCodexClient
from codex_harness.exceptions import (
    CodexExecutableNotFoundError,
    HarnessError,
    RealExecutionDisabledError,
    RunStateError,
)

DEFAULT_RUNS_ROOT = Path(__file__).resolve().parents[2] / "var" / "runs"
DEFAULT_PLANS_ROOT = Path(__file__).resolve().parents[2] / "var" / "plans"


def _emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _run_summary(run) -> dict:
    out = orch.next_action(run.dir)
    out["run_dir"] = str(run.dir)
    return out


def _exit_for(run) -> int:
    return 3 if run.status == orch.STOPPED else 0


def _read_json_file(path: str) -> dict:
    try:
        return json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise RunStateError(f"cannot read JSON file: {type(exc).__name__}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="review-harness", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("start", help="create a run and snapshot the diff baseline (before editing)")
    p.add_argument("--policy", required=True)
    p.add_argument("--state-db", required=True)
    p.add_argument("--runs-root", default=str(DEFAULT_RUNS_ROOT))
    p.add_argument("--context-file", help="text file: the user's request / what is being changed")
    p.add_argument("--rereview-of", action="append", default=[],
                   help="earlier run whose fixes this run re-reviews (repeatable; its files must be in this allowlist)")

    p = sub.add_parser("review", help="run one review round")
    p.add_argument("--run", required=True)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--mock-script", help="offline scripted responses (JSON)")
    mode.add_argument("--real", action="store_true", help="real reviewer call -- needs per-call user approval")

    p = sub.add_parser("triage", help="record ACCEPT/PARTIAL/REJECT/ALTERNATIVE/DEFER for every finding")
    p.add_argument("--run", required=True)
    p.add_argument("--decisions", required=True, help="JSON file {finding_id: {decision, rationale}}")

    p = sub.add_parser("fixed", help="record that fixes were applied and tests re-run")
    p.add_argument("--run", required=True)
    p.add_argument("--tests", required=True, choices=("passed", "failed"))
    p.add_argument("--test-summary", default="")

    p = sub.add_parser("next", help="show the next action (includes findings when triage is due)")
    p.add_argument("--run", required=True)

    p = sub.add_parser("report", help="final report (markdown + summary)")
    p.add_argument("--run", required=True)

    # ---- plan layer (tasks, dependencies, acceptance, cumulative ledger, completion gate) ----
    p = sub.add_parser("plan-init", help="create a plan from a JSON spec {goal, tasks:[...]}")
    p.add_argument("--policy", required=True)
    p.add_argument("--spec", required=True)
    p.add_argument("--plans-root", default=str(DEFAULT_PLANS_ROOT))
    p = sub.add_parser("task-start", help="start a task (dependencies must be finished)")
    p.add_argument("--plan", required=True)
    p.add_argument("--task", required=True)
    p = sub.add_parser("task-attach-run", help="link a review run to a task and sync its findings into the ledger")
    p.add_argument("--plan", required=True)
    p.add_argument("--task", required=True)
    p.add_argument("--run", required=True)
    p = sub.add_parser("task-test", help="record a test result for a task")
    p.add_argument("--plan", required=True)
    p.add_argument("--task", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--result", required=True, choices=("passed", "failed"))
    p.add_argument("--summary", default="")
    p = sub.add_parser("task-complete", help="close a task; open work is recorded, never dropped")
    p.add_argument("--plan", required=True)
    p.add_argument("--task", required=True)
    p = sub.add_parser("ledger-add", help="add a manual ledger item")
    p.add_argument("--plan", required=True)
    p.add_argument("--task", required=True)
    p.add_argument("--kind", required=True, choices=plans.MANUAL_KINDS)
    p.add_argument("--severity", required=True, choices=plans.SEVERITIES)
    p.add_argument("--summary", required=True)
    p.add_argument("--blocking", action="store_true")
    p = sub.add_parser("ledger-resolve", help="resolve a manual ledger item with evidence")
    p.add_argument("--plan", required=True)
    p.add_argument("--item", required=True)
    p.add_argument("--evidence", required=True)
    p = sub.add_parser("ledger-waive", help="record a user waiver (authenticity not provable yet)")
    p.add_argument("--plan", required=True)
    p.add_argument("--item", required=True)
    p.add_argument("--reason", required=True)
    p = sub.add_parser("plan-report", help="completion gate verdict and report")
    p.add_argument("--plan", required=True)
    p = sub.add_parser("envelope-approve",
                       help="record the user's approval of a review budget (the hook always asks the user first)")
    p.add_argument("--policy", required=True)
    p.add_argument("--state-db", required=True)
    p = sub.add_parser("plan-next", help="read-only: runnable tasks and blocked tasks with reasons")
    p.add_argument("--plan", required=True)
    p = sub.add_parser("plan-approvals", help="read-only: one consolidated list of what needs the user's decision")
    p.add_argument("--plan", required=True)

    args = parser.parse_args(argv)

    try:
        if args.command == "start":
            context = Path(args.context_file).read_text() if args.context_file else ""
            run = orch.start_run(Path(args.policy), Path(args.state_db), Path(args.runs_root), context,
                                 [Path(r) for r in args.rereview_of])
            _emit(_run_summary(run))
            return 0

        if args.command == "review":
            if args.real:
                client = RealCodexClient(enable_real_execution=True)
            else:
                client = orch.ScriptedMockClient(_read_json_file(args.mock_script))
            try:
                run = orch.run_review(Path(args.run), client)
            except (RealExecutionDisabledError, CodexExecutableNotFoundError) as exc:
                _emit({"error": "preflight_refused", "error_type": type(exc).__name__,
                       "reason": orch.stop_reason_for(exc),
                       "message": "No budget was reserved and the run is unchanged."})
                return 4
            _emit(_run_summary(run))
            return _exit_for(run)

        if args.command == "triage":
            decisions = _read_json_file(args.decisions)
            run = orch.record_triage(Path(args.run), decisions)
            _emit(_run_summary(run))
            return _exit_for(run)

        if args.command == "fixed":
            run = orch.record_fix(Path(args.run), args.tests == "passed", args.test_summary)
            _emit(_run_summary(run))
            return _exit_for(run)

        if args.command == "next":
            _emit(orch.next_action(Path(args.run)))
            return 0

        if args.command == "report":
            report = orch.build_report(Path(args.run))
            _emit(report)
            return 0

        if args.command == "plan-init":
            plan = plans.create_plan(Path(args.policy), _read_json_file(args.spec), Path(args.plans_root))
            _emit({"plan_id": plan.data["plan_id"], "plan_dir": str(plan.dir),
                   "tasks": [t["task_id"] for t in plan.data["tasks"]]})
            return 0
        if args.command == "task-start":
            plan = plans.start_task(Path(args.plan), args.task)
            _emit({"task": plan.task(args.task)})
            return 0
        if args.command == "task-attach-run":
            plan = plans.attach_run(Path(args.plan), args.task, Path(args.run))
            _emit(plans.plan_verdict(plan))
            return 0
        if args.command == "task-test":
            plan = plans.record_test(Path(args.plan), args.task, args.name, args.result == "passed", args.summary)
            _emit({"task": plan.task(args.task)})
            return 0
        if args.command == "task-complete":
            plan = plans.complete_task(Path(args.plan), args.task)
            _emit({"task_status": plan.task(args.task)["status"], **plans.plan_verdict(plan)})
            return 0
        if args.command == "ledger-add":
            _emit(plans.add_item(Path(args.plan), args.task, args.kind, args.severity, args.summary, args.blocking))
            return 0
        if args.command == "ledger-resolve":
            _emit(plans.resolve_item(Path(args.plan), args.item, args.evidence))
            return 0
        if args.command == "ledger-waive":
            _emit(plans.waive_item(Path(args.plan), args.item, args.reason))
            return 0
        if args.command == "plan-report":
            report = plans.plan_report(Path(args.plan))
            _emit(report)
            return 0 if report["verdict"] == plans.VERDICT_COMPLETE else 5
        if args.command == "envelope-approve":
            from codex_harness import envelope
            _emit(envelope.record_approval(Path(args.policy), Path(args.state_db)))
            return 0
        if args.command == "plan-next":
            _emit(plans.plan_next(Path(args.plan)))
            return 0
        if args.command == "plan-approvals":
            _emit(plans.plan_approvals(Path(args.plan)))
            return 0
    except HarnessError as exc:
        # Class name + message of harness-defined errors only (they never
        # embed reviewer output or user content).
        _emit({"error": type(exc).__name__, "message": str(exc)})
        return 2
    except OSError as exc:
        _emit({"error": type(exc).__name__})
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
