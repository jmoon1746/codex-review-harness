"""Plan layer: Phase goal → tasks with dependencies and acceptance criteria → one cumulative
issue ledger → completion gate (docs/autonomous_workflow_design.md §4-4~§4-6).

It sits on top of the existing review loop: a task points at one or more orchestrator runs and
never re-implements their state machine. The ledger is the single place where unresolved work
survives across rounds, runs and tasks, so the final verdict cannot silently drop:
  - open Critical/High defects (any round, any run)
  - fixes that never had an independent re-review
  - required tests that were not run or failed
  - pending decisions (DEFER, rejected Critical/High, explicit decision items)
  - review runs that stopped without completing (verification_failed)

Waivers are recorded with their claimed actor and reason. Until signed approvals exist (design
§4-2) a waiver's authenticity cannot be proven, so every waived item is still listed in the final
report and the verdict can only become "conditionally_complete", never "complete".

Storage: <plans_root>/<plan_id>/plan.json (0600, atomic writes, per-plan file lock). The plans root
may not be inside the reviewed project.
"""
import fcntl
import json
import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence

from codex_harness.audit import is_token
from codex_harness.exceptions import ForbiddenPathError, PolicyExpiredError, RunStateError
from codex_harness.orchestrator import (
    COMPLETED,
    STOPPED,
    TERMINAL_STATUSES,
    _atomic_write,
    _is_inside,
    _read_run,
    finding_dispositions,
)
from codex_harness.policy import ALLOWED_ACTION_CLASSES, ApprovalPolicy, load_policy, matches_any
from codex_harness.workspace import resolve_allowed_paths

PLAN_FILE = "plan.json"
_DIR_MODE, _FILE_MODE = 0o700, 0o600

TASK_PENDING, TASK_IN_PROGRESS = "pending", "in_progress"
TASK_DONE, TASK_DONE_WITH_OPEN = "done", "done_with_open_items"
# Implementation and tests are closed but the required independent review has not completed yet
# (typically waiting for review approval). Dependents may start (open items are carried over), the
# task still counts as unfinished in the verdict, and review runs can be attached later (HB-8).
TASK_AWAITING_REVIEW = "awaiting_review"
TASK_FINISHED = (TASK_DONE, TASK_DONE_WITH_OPEN)
DEPENDENCY_SATISFIED = TASK_FINISHED + (TASK_AWAITING_REVIEW,)
ATTACHABLE = (TASK_IN_PROGRESS, TASK_AWAITING_REVIEW, TASK_DONE_WITH_OPEN)

LEDGER_KINDS = ("defect", "deferred", "fix_not_rereviewed", "test_not_run", "test_failed",
                "verification_failed", "decision_needed")
MANUAL_KINDS = ("defect", "test_not_run", "verification_failed", "decision_needed")
SEVERITIES = ("Critical", "High", "Medium", "Low")
OPEN, RESOLVED, WAIVED = "open", "resolved", "waived"

VERDICT_COMPLETE = "complete"
VERDICT_CONDITIONAL = "conditionally_complete"
VERDICT_INCOMPLETE = "incomplete"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------
# Validation (pure)
# --------------------------------------------------------------------------

def validate_dag(tasks: Sequence[Dict]) -> None:
    ids = [t["task_id"] for t in tasks]
    if len(ids) != len(set(ids)):
        raise RunStateError("task_id values must be unique")
    known = set(ids)
    for t in tasks:
        if not is_token(t["task_id"]):
            raise RunStateError(f"task_id {t['task_id']!r} must be an opaque token")
        for dep in t.get("depends_on", []):
            if dep == t["task_id"]:
                raise RunStateError(f"{t['task_id']} depends on itself")
            if dep not in known:
                raise RunStateError(f"{t['task_id']} depends on unknown task {dep!r}")
    graph = {t["task_id"]: list(t.get("depends_on", [])) for t in tasks}
    state: Dict[str, int] = {}

    def visit(node: str) -> None:
        if state.get(node) == 1:
            raise RunStateError(f"dependency cycle through {node}")
        if state.get(node) == 2:
            return
        state[node] = 1
        for dep in graph[node]:
            visit(dep)
        state[node] = 2

    for node in graph:
        visit(node)


def validate_task_scope(task: Dict, policy: ApprovalPolicy) -> None:
    """Task 범위는 정책 범위의 부분집합이어야 한다: 행위 범주 ⊆ 정책, 지금 존재하는 일치 파일 ⊆ 정책 파일,
    그리고 정책 제외 경로와 겹치는 glob은 거부한다."""
    extra = set(task.get("action_classes", [])) - set(policy.effective_action_classes)
    if extra:
        raise RunStateError(f"task {task['task_id']}: action_classes outside the policy: {sorted(extra)}")
    unknown = set(task.get("action_classes", [])) - set(ALLOWED_ACTION_CLASSES)
    if unknown:
        raise RunStateError(f"task {task['task_id']}: unknown action_classes {sorted(unknown)}")
    root = policy.project_root.resolve()
    allowed = {p.relative_to(root).as_posix() for p in resolve_allowed_paths(policy)}
    for pattern in task.get("scope_globs", []):
        if pattern.startswith("/") or ".." in pattern.split("/"):
            raise RunStateError(f"task {task['task_id']}: scope glob {pattern!r} must be relative")
        for match in root.glob(pattern):
            if not match.is_file():
                continue
            rel = match.relative_to(root).as_posix()
            if matches_any(rel, policy.effective_exclude_globs) or rel not in allowed:
                raise ForbiddenPathError(f"task {task['task_id']}: {rel} is outside the policy scope")


def _normalize_task(raw: Dict) -> Dict:
    acceptance = raw.get("acceptance", {})
    return {
        "task_id": raw["task_id"], "title": raw.get("title", raw["task_id"]),
        "depends_on": list(raw.get("depends_on", [])),
        "scope_globs": list(raw.get("scope_globs", [])),
        "action_classes": list(raw.get("action_classes", [])),
        "acceptance": {
            "required_tests": list(acceptance.get("required_tests", [])),
            "requires_review": bool(acceptance.get("requires_review", False)),
            "criteria": list(acceptance.get("criteria", [])),
        },
        "status": TASK_PENDING, "runs": [], "tests": {}, "carried_over_from_dependencies": [],
    }


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

class Plan:
    def __init__(self, plan_dir: Path, data: dict):
        self.dir, self.data = plan_dir, data

    def task(self, task_id: str) -> Dict:
        for t in self.data["tasks"]:
            if t["task_id"] == task_id:
                return t
        raise RunStateError(f"unknown task {task_id!r}")

    def item(self, item_id: str) -> Dict:
        for it in self.data["ledger"]:
            if it["item_id"] == item_id:
                return it
        raise RunStateError(f"unknown ledger item {item_id!r}")

    def event(self, name: str, **detail) -> None:
        self.data["history"].append({"at": _now(), "event": name, **detail})

    def save(self) -> None:
        self.data["updated_at"] = _now()
        _atomic_write(self.dir / PLAN_FILE, self.data)


@contextmanager
def _locked_plan(plan_dir: Path) -> Iterator[Plan]:
    fd = os.open(str(plan_dir / ".lock"), os.O_RDWR | os.O_CREAT, _FILE_MODE)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield read_plan(plan_dir)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def read_plan(plan_dir: Path) -> Plan:
    try:
        data = json.loads((Path(plan_dir) / PLAN_FILE).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise RunStateError(f"plan file unreadable: {type(exc).__name__}")
    if data.get("schema_version") != 1:
        raise RunStateError("plan file has an unknown schema")
    return Plan(Path(plan_dir), data)


def _policy_checked(plan: Plan, require_active: bool) -> ApprovalPolicy:
    policy = load_policy(Path(plan.data["policy_path"]))
    if policy.content_hash() != plan.data["policy_content_hash"]:
        raise RunStateError("policy file changed since the plan was created -- create a new plan")
    if require_active and policy.is_expired():
        raise PolicyExpiredError(f"policy expired at {policy.expires_at}")
    return policy


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def create_plan(policy_path: Path, spec: Dict, plans_root: Path) -> Plan:
    policy = load_policy(Path(policy_path))
    if policy.is_expired():
        raise PolicyExpiredError(f"policy expired at {policy.expires_at}")
    if _is_inside(Path(plans_root), policy.project_root):
        raise ForbiddenPathError("plans_root must not be inside policy.project_root")
    if not isinstance(spec.get("tasks"), list) or not spec["tasks"]:
        raise RunStateError("plan spec needs a non-empty 'tasks' list")
    tasks = [_normalize_task(t) for t in spec["tasks"]]
    validate_dag(tasks)
    for t in tasks:
        validate_task_scope(t, policy)
    plan_id = uuid.uuid4().hex[:16]
    plan_dir = Path(plans_root) / plan_id
    Path(plans_root).mkdir(parents=True, exist_ok=True)
    plan_dir.mkdir(mode=_DIR_MODE)
    os.chmod(plan_dir, _DIR_MODE)
    plan = Plan(plan_dir, {
        "schema_version": 1, "plan_id": plan_id, "goal": spec.get("goal", ""),
        "policy_path": str(Path(policy_path).resolve()), "policy_id": policy.policy_id,
        "policy_content_hash": policy.content_hash(), "created_at": _now(),
        "tasks": tasks, "ledger": [], "history": [],
    })
    plan.event("plan_created", tasks=len(tasks))
    plan.save()
    return plan


def _open_items(plan: Plan, task_id: Optional[str] = None) -> List[Dict]:
    return [it for it in plan.data["ledger"]
            if it["status"] == OPEN and (task_id is None or it["task_id"] == task_id)]


def start_task(plan_dir: Path, task_id: str) -> Plan:
    with _locked_plan(Path(plan_dir)) as plan:
        _policy_checked(plan, require_active=True)
        task = plan.task(task_id)
        if task["status"] != TASK_PENDING:
            raise RunStateError(f"task {task_id} is {task['status']}, not pending")
        blocked = [d for d in task["depends_on"] if plan.task(d)["status"] not in DEPENDENCY_SATISFIED]
        if blocked:
            raise RunStateError(f"task {task_id} waits for unfinished dependencies {blocked}")
        carried = [it["item_id"] for d in task["depends_on"] for it in _open_items(plan, d)]
        task["carried_over_from_dependencies"] = carried
        task["status"] = TASK_IN_PROGRESS
        plan.event("task_started", task_id=task_id, carried_over=len(carried))
        plan.save()
        return plan


def _upsert(plan: Plan, item_id: str, **fields) -> Dict:
    for it in plan.data["ledger"]:
        if it["item_id"] == item_id:
            if it["status"] != WAIVED:          # a waiver stays recorded; it is never silently re-opened or closed
                it.update(fields)
                it["updated_at"] = _now()
            return it
    item = {"item_id": item_id, "created_at": _now(), "updated_at": _now(), "resolution": None, **fields}
    plan.data["ledger"].append(item)
    return item


_DISPOSITION_KIND = {"untriaged": "defect", "not_fixed": "defect", "deferred": "deferred",
                     "fixed_not_rereviewed": "fix_not_rereviewed", "rejected": "decision_needed"}


def _sync_run(plan: Plan, task_id: str, run_dir: str) -> None:
    run = _read_run(Path(run_dir))
    rid = run.data["run_id"]
    for x in finding_dispositions(run.data):
        item_id = f"run:{rid}:{x['id']}"
        if _closed_by_link(plan, item_id):
            continue
        if x["open"]:
            _upsert(plan, item_id, task_id=task_id, kind=_DISPOSITION_KIND[x["disposition"]],
                    severity=x["severity"], blocking=x["blocking"], status=OPEN,
                    summary=f"[{x['disposition']}] {x['summary']}"[:300], source="review_run")
        elif any(it["item_id"] == item_id for it in plan.data["ledger"]):
            _upsert(plan, item_id, status=RESOLVED,
                    resolution={"by": "review_run", "evidence": f"run {rid}: {x['disposition']}", "at": _now()})
    stopped_id = f"run:{rid}:stopped"
    if _closed_by_link(plan, stopped_id):
        pass
    elif run.status == STOPPED:
        _upsert(plan, stopped_id, task_id=task_id, kind="verification_failed", severity="High", blocking=True,
                status=OPEN, summary=f"review run stopped: {run.data.get('stop_reason')}", source="review_run")
    elif run.status not in TERMINAL_STATUSES:
        _upsert(plan, stopped_id, task_id=task_id, kind="verification_failed", severity="High", blocking=True,
                status=OPEN, summary=f"review run not finished (status {run.status})", source="review_run")
    elif any(it["item_id"] == stopped_id for it in plan.data["ledger"]):
        _upsert(plan, stopped_id, status=RESOLVED,
                resolution={"by": "review_run", "evidence": f"run {rid} {run.status}", "at": _now()})
    _close_rereviewed_links(plan, run)


# An earlier run that stopped only because its budget ran out after fixes may be closed by a later clean run.
_RE_REVIEWABLE_STOPS = ("budget_exhausted_fixes_not_rereviewed",)


def _close_rereviewed_links(plan: Plan, run) -> None:
    """When a run started with --rereview-of completes with nothing open, the linked runs' fixes count as
    independently re-reviewed. Only fix_not_rereviewed items (and a budget-exhausted stop) close; rejected,
    deferred, untriaged or not-fixed findings stay open."""
    links = run.data.get("rereview_of") or []
    if not links or run.status != COMPLETED or any(x["open"] for x in finding_dispositions(run.data)):
        return
    rid = run.data["run_id"]
    for link in links:
        prev_id = link["run_id"]
        try:
            stop_reason = _read_run(Path(link["run_dir"])).data.get("stop_reason")
        except Exception:
            stop_reason = None
        for it in plan.data["ledger"]:
            if it["status"] != OPEN or not it["item_id"].startswith(f"run:{prev_id}:"):
                continue
            is_fix = it["kind"] == "fix_not_rereviewed"
            is_stop = it["item_id"] == f"run:{prev_id}:stopped" and stop_reason in _RE_REVIEWABLE_STOPS
            if is_fix or is_stop:
                _upsert(plan, it["item_id"], status=RESOLVED,
                        resolution={"by": "rereview_link", "evidence": f"clean re-review run {rid}", "at": _now()})


def _closed_by_link(plan: Plan, item_id: str) -> bool:
    """Items closed by a later clean re-review run stay closed when their own (finished) run is synced again."""
    return any(it["item_id"] == item_id and it["status"] == RESOLVED
               and (it.get("resolution") or {}).get("by") == "rereview_link" for it in plan.data["ledger"])


def check_run_policy(plan_policy: ApprovalPolicy, run_data: Dict) -> None:
    """A run may come from the plan's own policy or from a narrower review policy: same project, unchanged
    since the run started, and every file it exposes to the reviewer is inside the plan policy's scope."""
    if run_data["policy_id"] == plan_policy.policy_id:
        return
    try:
        run_policy = load_policy(Path(run_data["policy_path"]))
    except Exception as exc:
        raise RunStateError(f"run policy unreadable: {type(exc).__name__}")
    if run_policy.content_hash() != run_data.get("policy_content_hash"):
        raise RunStateError("run policy file changed since the run started")
    if run_policy.project_root.resolve() != plan_policy.project_root.resolve():
        raise RunStateError("run policy targets a different project than the plan")
    plan_files = set(resolve_allowed_paths(plan_policy))
    outside = sorted(str(p) for p in resolve_allowed_paths(run_policy) if p not in plan_files)
    if outside:
        raise RunStateError(f"run policy exposes {len(outside)} file(s) outside the plan policy scope")


def _reviewed(task: Dict) -> bool:
    return any(_read_run(Path(r)).status == COMPLETED for r in task["runs"])


def _refresh_closed_task(plan: Plan, task: Dict) -> None:
    """After a late review (task already closed): close review_missing once a review completed and recompute
    the status. Finding-derived items still close only through re-review rounds."""
    if task["status"] not in (TASK_AWAITING_REVIEW, TASK_DONE_WITH_OPEN):
        return
    tid = task["task_id"]
    needs_review = task["acceptance"]["requires_review"]
    if needs_review and _reviewed(task):
        item_id = f"task:{tid}:review_missing"
        if any(it["item_id"] == item_id and it["status"] == OPEN for it in plan.data["ledger"]):
            _upsert(plan, item_id, status=RESOLVED,
                    resolution={"by": "review_run", "evidence": "a completed review run is attached", "at": _now()})
    if needs_review and not _reviewed(task):
        new = TASK_AWAITING_REVIEW
    else:
        new = TASK_DONE_WITH_OPEN if _open_items(plan, tid) else TASK_DONE
    if new != task["status"]:
        plan.event("task_status_refreshed", task_id=tid, old=task["status"], new=new)
        task["status"] = new


def attach_run(plan_dir: Path, task_id: str, run_dir: Path) -> Plan:
    with _locked_plan(Path(plan_dir)) as plan:
        plan_policy = _policy_checked(plan, require_active=False)
        task = plan.task(task_id)
        if task["status"] not in ATTACHABLE:
            raise RunStateError(f"task {task_id} is {task['status']}; runs attach to {ATTACHABLE}")
        if task["status"] == TASK_DONE_WITH_OPEN and not _open_items(plan, task_id):
            raise RunStateError(f"task {task_id} has no open items to review")
        run = _read_run(Path(run_dir))
        check_run_policy(plan_policy, run.data)
        path = str(Path(run_dir).resolve())
        if path not in task["runs"]:
            task["runs"].append(path)
        _sync_run(plan, task_id, path)
        _refresh_closed_task(plan, task)
        plan.event("run_attached", task_id=task_id, run_id=run.data["run_id"])
        plan.save()
        return plan


def record_test(plan_dir: Path, task_id: str, name: str, passed: bool, summary: str = "") -> Plan:
    with _locked_plan(Path(plan_dir)) as plan:
        task = plan.task(task_id)
        if task["status"] != TASK_IN_PROGRESS:
            raise RunStateError(f"task {task_id} is {task['status']}, tests are recorded only while in progress")
        task["tests"][name] = {"status": "passed" if passed else "failed", "at": _now(), "summary": summary[:300]}
        for kind in ("test_not_run", "test_failed"):
            item_id = f"task:{task_id}:{kind}:{name}"
            if passed and any(it["item_id"] == item_id for it in plan.data["ledger"]):
                _upsert(plan, item_id, status=RESOLVED,
                        resolution={"by": "test_run", "evidence": summary[:300] or "passed", "at": _now()})
        plan.event("test_recorded", task_id=task_id, test=name, passed=bool(passed))
        plan.save()
        return plan


def add_item(plan_dir: Path, task_id: str, kind: str, severity: str, summary: str, blocking: bool) -> Dict:
    if kind not in MANUAL_KINDS:
        raise RunStateError(f"kind must be one of {MANUAL_KINDS} (finding-derived kinds come from review runs)")
    if severity not in SEVERITIES:
        raise RunStateError(f"severity must be one of {SEVERITIES}")
    if not summary.strip():
        raise RunStateError("summary is required")
    with _locked_plan(Path(plan_dir)) as plan:
        plan.task(task_id)
        item = _upsert(plan, f"task:{task_id}:{kind}:{uuid.uuid4().hex[:8]}", task_id=task_id, kind=kind,
                       severity=severity, blocking=bool(blocking), status=OPEN, summary=summary[:300], source="manual")
        plan.event("ledger_item_added", item_id=item["item_id"], kind=kind)
        plan.save()
        return item


def resolve_item(plan_dir: Path, item_id: str, evidence: str) -> Dict:
    """Manual items only. Finding-derived items close only through their review run (re-review),
    so a defect cannot be marked fixed without an independent review."""
    if not evidence.strip():
        raise RunStateError("evidence is required to resolve an item")
    with _locked_plan(Path(plan_dir)) as plan:
        item = plan.item(item_id)
        if item.get("source") != "manual":
            raise RunStateError("finding-derived items are resolved only by a later review round of their run")
        if item["status"] != OPEN:
            raise RunStateError(f"item is {item['status']}")
        item.update(status=RESOLVED, updated_at=_now(),
                    resolution={"by": "evidence", "evidence": evidence[:500], "at": _now()})
        plan.event("ledger_item_resolved", item_id=item_id)
        plan.save()
        return item


def waive_item(plan_dir: Path, item_id: str, reason: str, claimed_by: str = "user") -> Dict:
    if not reason.strip():
        raise RunStateError("a waiver needs a reason")
    with _locked_plan(Path(plan_dir)) as plan:
        item = plan.item(item_id)
        if item["status"] != OPEN:
            raise RunStateError(f"item is {item['status']}")
        item.update(status=WAIVED, updated_at=_now(),
                    resolution={"by": "waiver", "claimed_by": claimed_by, "reason": reason[:500],
                                "authenticity": "unverified (signed approvals not implemented)", "at": _now()})
        plan.event("ledger_item_waived", item_id=item_id, claimed_by=claimed_by)
        plan.save()
        return item


def complete_task(plan_dir: Path, task_id: str) -> Plan:
    """Never refuses for open work — it records it. Missing/failed required tests and a missing
    required review become ledger items, and the task ends 'done_with_open_items' if anything
    of the task is still open (carried over to dependents and to the final verdict)."""
    with _locked_plan(Path(plan_dir)) as plan:
        _policy_checked(plan, require_active=False)
        task = plan.task(task_id)
        if task["status"] != TASK_IN_PROGRESS:
            raise RunStateError(f"task {task_id} is {task['status']}, not in progress")
        for run_dir in task["runs"]:
            _sync_run(plan, task_id, run_dir)
        for name in task["acceptance"]["required_tests"]:
            status = task["tests"].get(name, {}).get("status")
            if status != "passed":
                kind = "test_failed" if status == "failed" else "test_not_run"
                _upsert(plan, f"task:{task_id}:{kind}:{name}", task_id=task_id, kind=kind, severity="High",
                        blocking=True, status=OPEN, summary=f"required test {kind.replace('_', ' ')}: {name}",
                        source="acceptance")
        awaiting = task["acceptance"]["requires_review"] and not _reviewed(task)
        if awaiting:
            _upsert(plan, f"task:{task_id}:review_missing", task_id=task_id, kind="verification_failed",
                    severity="High", blocking=True, status=OPEN,
                    summary="required independent review did not complete", source="acceptance")
        if awaiting:
            task["status"] = TASK_AWAITING_REVIEW
        else:
            task["status"] = TASK_DONE_WITH_OPEN if _open_items(plan, task_id) else TASK_DONE
        plan.event("task_completed", task_id=task_id, status=task["status"])
        plan.save()
        return plan


# --------------------------------------------------------------------------
# Verdict and report (read-only)
# --------------------------------------------------------------------------

def _category(item: Dict) -> str:
    if item["kind"] in ("test_not_run", "test_failed"):
        return "tests"
    if item["kind"] == "fix_not_rereviewed":
        return "fix_not_rereviewed"
    if item["kind"] in ("decision_needed", "deferred"):
        return "decisions"
    if item["kind"] == "verification_failed":
        return "verification_failed"
    return "high_defects" if item["severity"] in ("Critical", "High") else "other_defects"


def plan_next(plan_dir: Path) -> Dict:
    """Read-only: what can run now without asking anyone, and what is blocked and why (HB-8 continuous
    execution). The executor (Claude) still does the work; this only removes the guesswork.

    runnable      pending tasks whose dependencies are satisfied and whose action classes the active plan
                  policy already covers
    in_progress   tasks to continue
    blocked       {task_id: [reasons]}: dependency:<id> | policy_expired | review:<task needs an approved
                  review budget or per-call approval> | decision:<item_id>
    """
    plan = read_plan(Path(plan_dir))
    policy = load_policy(Path(plan.data["policy_path"]))
    tampered = policy.content_hash() != plan.data["policy_content_hash"]
    expired = policy.is_expired()
    runnable, in_progress, blocked = [], [], {}
    for t in plan.data["tasks"]:
        tid, status = t["task_id"], t["status"]
        reasons = []
        if tampered:
            reasons.append("policy_changed")
        if status == TASK_PENDING:
            reasons += [f"dependency:{d}" for d in t["depends_on"]
                        if plan.task(d)["status"] not in DEPENDENCY_SATISFIED]
            if expired:
                reasons.append("policy_expired")
            outside = set(t["action_classes"]) - set(policy.effective_action_classes)
            reasons += [f"approval:{c}" for c in sorted(outside)]
            if reasons:
                blocked[tid] = reasons
            else:
                runnable.append(tid)
        elif status == TASK_IN_PROGRESS:
            if reasons:
                blocked[tid] = reasons
            else:
                in_progress.append(tid)
        elif status == TASK_AWAITING_REVIEW:
            blocked[tid] = reasons + ["review:needs an approved review budget (envelope) or per-call approval"]
        decisions = [it["item_id"] for it in _open_items(plan, tid)
                     if it["kind"] in ("decision_needed", "deferred")]
        if decisions and status in (TASK_DONE_WITH_OPEN, TASK_AWAITING_REVIEW):
            blocked.setdefault(tid, []).extend(f"decision:{i}" for i in decisions)
    return {"plan_id": plan.data["plan_id"], "runnable": runnable, "in_progress": in_progress,
            "blocked": blocked, "all_blocked": not runnable and not in_progress,
            "verdict": plan_verdict(plan)["verdict"]}


def plan_approvals(plan_dir: Path) -> Dict:
    """Read-only: one consolidated approval request instead of many interruptions. Groups what only the user
    can decide; never approves anything itself."""
    plan = read_plan(Path(plan_dir))
    nxt = plan_next(plan_dir)
    reviews = sorted(t["task_id"] for t in plan.data["tasks"] if t["status"] == TASK_AWAITING_REVIEW)
    rereview = sorted({it["task_id"] for it in _open_items(plan)
                       if it["kind"] == "fix_not_rereviewed"
                       or (it["kind"] == "verification_failed" and "not re-reviewed" in it["summary"])})
    decisions = [{"item_id": it["item_id"], "severity": it["severity"], "summary": it["summary"]}
                 for it in _open_items(plan) if it["kind"] in ("decision_needed", "deferred")]
    scope = {tid: [r for r in rs if r.startswith(("approval:", "policy_"))] for tid, rs in nxt["blocked"].items()}
    scope = {k: v for k, v in scope.items() if v}
    return {"plan_id": plan.data["plan_id"],
            "review_budget_needed_for": reviews, "rereview_budget_needed_for": rereview,
            "decisions": decisions, "policy_or_scope": scope,
            "nothing_to_approve": not (reviews or rereview or decisions or scope)}


def plan_verdict(plan: Plan) -> Dict:
    open_items = _open_items(plan)
    waived = [it for it in plan.data["ledger"] if it["status"] == WAIVED]
    unfinished = [t["task_id"] for t in plan.data["tasks"] if t["status"] not in TASK_FINISHED]
    groups: Dict[str, List[str]] = {}
    for it in open_items:
        groups.setdefault(_category(it), []).append(it["item_id"])
    if open_items or unfinished:
        verdict = VERDICT_INCOMPLETE
    elif waived:
        verdict = VERDICT_CONDITIONAL
    else:
        verdict = VERDICT_COMPLETE
    return {"verdict": verdict, "unfinished_tasks": unfinished, "open_by_category": groups,
            "open_items": len(open_items), "waived_items": [it["item_id"] for it in waived]}


_CATEGORY_TEXT = {
    "high_defects": "미해결 Critical/High 결함", "fix_not_rereviewed": "독립 재검증 없는 수정",
    "tests": "미실행·실패한 필수 테스트", "decisions": "결정 대기(DEFER·REJECT된 High·결정 항목)",
    "verification_failed": "검증 실패(리뷰 중단·미완료·필수 리뷰 없음)", "other_defects": "기타 미해결 결함",
}
_VERDICT_TEXT = {VERDICT_COMPLETE: "완료", VERDICT_CONDITIONAL: "조건부 완료(waiver 포함)", VERDICT_INCOMPLETE: "미완료"}


def plan_report(plan_dir: Path) -> Dict:
    # 판정 직전에 연결된 모든 run을 다시 읽어 장부를 최신화한다 — 마지막 attach 이후 진행된 리뷰 라운드가
    # 판정에서 빠지지 않게. 이미 닫힌 Task(awaiting_review / done_with_open_items)는 상태도 다시 계산한다(HB-8).
    with _locked_plan(Path(plan_dir)) as plan:
        for task in plan.data["tasks"]:
            for run_dir in task["runs"]:
                _sync_run(plan, task["task_id"], run_dir)
            _refresh_closed_task(plan, task)
        plan.save()
    v = plan_verdict(plan)
    d = plan.data
    by_id = {it["item_id"]: it for it in d["ledger"]}
    lines = [f"# 계획 최종 판정 — plan `{d['plan_id']}`", "", f"- 목표: {d['goal'] or '-'}",
             f"- 정책: `{d['policy_id']}`", f"- **판정: {_VERDICT_TEXT[v['verdict']]}** (`{v['verdict']}`)", ""]
    lines += ["## Task", "", "| Task | 상태 | 의존 | 필수 테스트 | 리뷰 run | 이월받은 항목 |", "|---|---|---|---|---|---|"]
    for t in d["tasks"]:
        tests = ", ".join(f"{n}:{t['tests'].get(n, {}).get('status', 'not_run')}"
                          for n in t["acceptance"]["required_tests"]) or "-"
        lines.append(f"| {t['task_id']} | {t['status']} | {', '.join(t['depends_on']) or '-'} | {tests} | "
                     f"{len(t['runs'])} | {len(t['carried_over_from_dependencies'])} |")
    lines.append("")
    if v["open_items"]:
        lines += ["## 미해결 항목 (최종 판정에서 제외되지 않음)", ""]
        for cat, ids in v["open_by_category"].items():
            lines.append(f"### {_CATEGORY_TEXT[cat]} — {len(ids)}건")
            for i in ids:
                it = by_id[i]
                lines.append(f"- `{i}` [{it['severity']}] {it['summary']} (task {it['task_id']})")
            lines.append("")
    if v["waived_items"]:
        lines += ["## Waiver 처리 항목 (진위 미검증 — 서명 승인 구현 전)", ""]
        for i in v["waived_items"]:
            it = by_id[i]
            lines.append(f"- `{i}` [{it['severity']}] {it['summary']} — 사유: {it['resolution']['reason']} "
                         f"(주장한 주체: {it['resolution']['claimed_by']})")
        lines.append("")
    report_md = "\n".join(lines).rstrip() + "\n"
    path = plan.dir / "report.md"
    tmp = path.with_name(".report.md.tmp")
    tmp.write_text(report_md)
    os.chmod(tmp, _FILE_MODE)
    os.replace(tmp, path)
    return {**v, "plan_id": d["plan_id"], "report_path": str(path), "report_markdown": report_md}
