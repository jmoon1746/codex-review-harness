"""Review-loop orchestrator: turns the single-call `submit_review()` into
a repeatable, bounded Claude-implements / Codex-reviews / Claude-fixes
loop that needs no human copy-pasting between the two.

Roles (fixed):
  - Claude (the session driving the CLI) edits code and runs tests.
  - Codex only reviews a fresh isolated, allowlisted copy, read-only.
  - This module never writes into policy.project_root -- it only reads
    (copies) allowlisted files out of it. Run state lives under a
    separate runs root that may not overlap the project root.

State machine (one run = one run.json under <runs_root>/<run_id>/):

    start ─▶ awaiting_review ─▶ review_in_progress ─▶ awaiting_triage ─▶ awaiting_fix
                  ▲                     │                    │               │
                  └──── tests passed ◀──┼────────────────────┼───────────────┘
                                        ▼                    ▼
                              completed / stopped   completed / stopped

  completed and stopped are terminal: every later command is refused, so
  a run can never loop or resurrect itself. Stops are fail-closed and
  never retried automatically.

Loop bounds (no infinite loop is possible):
  1. max_codex_calls / max_review_rounds -- enforced by SqliteBudgetStore
     (unchanged; this module adds nothing that can bypass it).
  2. MAX_FIX_ATTEMPTS failing test runs per round -> stop.
  3. A Critical/High finding that reappears after Claude already acted on
     it -> stop (no_progress), instead of spending another round.
  4. A review that dies mid-call (process killed) leaves the run in
     review_in_progress; the next command stops it (the reservation is
     never refunded, so it is not retried silently either).

Data handling: run.json holds review findings and Claude's triage
rationale because the loop needs them; it is kept at 0600 in a 0700
directory and is NOT the audit log. The SQLite audit log keeps its
allowlist-only schema (audit.py); run history events here record only
categorical values and exception class names, never exception text.
"""
import difflib
import fcntl
import json
import os
import shutil
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from codex_harness import exceptions as exc_mod
from codex_harness.codex_client import MockCodexClient
from codex_harness.exceptions import (
    PolicyExpiredError,
    AuditConsistencyError,
    CallBudgetExceededError,
    CodexExecutableNotFoundError,
    CodexTimeoutError,
    ForbiddenPathError,
    ModelMismatchError,
    PolicyTamperedError,
    RealExecutionDisabledError,
    RoundBudgetExceededError,
    RunStateError,
    SandboxStateUnverifiedError,
)
from codex_harness.fingerprint import stable_hash
from codex_harness.harness import submit_review
from codex_harness.policy import ApprovalPolicy, load_policy
from codex_harness.schemas import Finding, ReviewRequest, ReviewResponse
from codex_harness.state import HarnessState
from codex_harness.workspace import build_review_workspace, resolve_allowed_paths

# REJECT = 지적이 틀렸다(근거 필수). DEFER = 지적은 유효하지만 이번 범위에서 처리하지 않는다(사용자 결정 등) —
# DEFER는 닫힌 항목이 아니라 미해결로 계속 집계된다(backlog HB-2).
DECISIONS = ("ACCEPT", "PARTIAL", "REJECT", "ALTERNATIVE", "DEFER")
ACTIONABLE_DECISIONS = ("ACCEPT", "PARTIAL", "ALTERNATIVE")
BLOCKING_SEVERITIES = ("Critical", "High")

MAX_FIX_ATTEMPTS = 3
MAX_DIFF_CHARS = 200_000
MAX_CONTEXT_CHARS = 20_000
MAX_RATIONALE_CHARS = 2_000
MAX_TEST_SUMMARY_CHARS = 500

AWAITING_REVIEW = "awaiting_review"
REVIEW_IN_PROGRESS = "review_in_progress"
AWAITING_TRIAGE = "awaiting_triage"
AWAITING_FIX = "awaiting_fix"
COMPLETED = "completed"
STOPPED = "stopped"
TERMINAL_STATUSES = (COMPLETED, STOPPED)

RUN_FILE = "run.json"
_DIR_MODE = 0o700
_FILE_MODE = 0o600

# Exception class -> categorical stop reason. Order matters: subclasses
# (StateLossSuspectedError < AuditConsistencyError) are matched by the
# first isinstance hit.
_STOP_REASONS: Tuple[Tuple[type, str], ...] = (
    (CallBudgetExceededError, "call_budget_exhausted"),
    (RoundBudgetExceededError, "round_budget_exhausted"),
    (ModelMismatchError, "model_mismatch"),
    (PolicyTamperedError, "policy_tampered"),
    (PolicyExpiredError, "policy_expired"),
    (AuditConsistencyError, "state_inconsistent"),
    (RealExecutionDisabledError, "real_execution_not_approved"),
    (CodexExecutableNotFoundError, "reviewer_executable_not_found"),
    (CodexTimeoutError, "review_timeout"),
    (SandboxStateUnverifiedError, "sandbox_unverified"),
    (ForbiddenPathError, "forbidden_path"),
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def stop_reason_for(exc: BaseException) -> str:
    for cls, reason in _STOP_REASONS:
        if isinstance(exc, cls):
            return reason
    return "review_client_error"


def finding_fingerprint(finding: dict) -> str:
    """Stable identity of a finding across rounds, used for no-progress
    detection. Deliberately coarse (severity + file + normalized
    summary): reviewers rephrase, so this only catches literal repeats."""
    summary = " ".join(str(finding.get("summary", "")).lower().split())
    return stable_hash("finding", finding.get("severity", ""), finding.get("file", ""), summary)[:16]


# --------------------------------------------------------------------------
# Run file I/O
# --------------------------------------------------------------------------

def _atomic_write(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, _FILE_MODE)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _is_inside(path: Path, root: Path) -> bool:
    """True if `path` is `root` or anywhere below it. An ancestor of the
    project root is fine (nothing is written into the project from
    there); only locations inside it are refused."""
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


class Run:
    """In-memory view of one run.json. Only mutated inside `_locked_run`."""

    def __init__(self, run_dir: Path, data: dict):
        self.dir = run_dir
        self.data = data

    @property
    def status(self) -> str:
        return self.data["status"]

    @property
    def current_round(self) -> int:
        return self.data["current_round"]

    def round_entry(self, round_number: Optional[int] = None) -> dict:
        n = round_number or self.current_round
        for entry in self.data["rounds"]:
            if entry["round"] == n:
                return entry
        raise RunStateError(f"round {n} has no record")

    def event(self, name: str, **detail) -> None:
        self.data["history"].append({"at": _now(), "event": name, **detail})

    def set_status(self, status: str, stop_reason: Optional[str] = None, outcome: Optional[str] = None) -> None:
        previous = self.data["status"]
        self.data["status"] = status
        if stop_reason is not None:
            self.data["stop_reason"] = stop_reason
        if outcome is not None:
            self.data["outcome"] = outcome
        self.event("status_changed", **{"from": previous, "to": status},
                   **({"stop_reason": stop_reason} if stop_reason else {}),
                   **({"outcome": outcome} if outcome else {}))

    def stop(self, reason: str) -> None:
        self.set_status(STOPPED, stop_reason=reason)

    def save(self) -> None:
        self.data["updated_at"] = _now()
        _atomic_write(self.dir / RUN_FILE, self.data)


def _read_run(run_dir: Path) -> Run:
    run_file = run_dir / RUN_FILE
    try:
        data = json.loads(run_file.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise RunStateError(f"run file unreadable: {type(exc).__name__}")
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise RunStateError("run file has an unknown schema")
    return Run(run_dir, data)


@contextmanager
def _locked_run(run_dir: Path) -> Iterator[Run]:
    """Exclusive per-run lock so two concurrent CLI invocations can never
    both act on the same status. The budget itself is independently
    protected by SqliteBudgetStore's own transaction."""
    lock_path = run_dir / ".lock"
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, _FILE_MODE)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield _read_run(run_dir)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _require_status(run: Run, *allowed: str) -> None:
    if run.status in TERMINAL_STATUSES:
        raise RunStateError(
            f"run is {run.status} ({run.data.get('stop_reason') or run.data.get('outcome')}); "
            f"terminal runs accept no further commands -- start a new run"
        )
    if run.status not in allowed:
        raise RunStateError(f"command not valid in status {run.status!r} (expected one of {allowed})")


def _load_policy_checked(run: Run) -> Optional[ApprovalPolicy]:
    """Re-loads the policy and confirms it is byte-for-byte the content the
    run started with. On any problem the run is stopped (caller saves)."""
    try:
        policy = load_policy(Path(run.data["policy_path"]))
    except Exception as exc:
        run.event("policy_check_failed", error_type=type(exc).__name__)
        run.stop("policy_invalid")
        return None
    if policy.content_hash() != run.data["policy_content_hash"] or policy.policy_id != run.data["policy_id"]:
        run.event("policy_check_failed", error_type="PolicyChanged")
        run.stop("policy_changed")
        return None
    return policy


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def start_run(policy_path: Path, state_db: Path, runs_root: Path, context_text: str = "",
              rereview_of: Sequence[Path] = ()) -> Run:
    """Creates a run and snapshots the allowlisted files as the diff
    baseline. Call this BEFORE Claude starts editing, so the first
    review sees the whole change. Refuses (creates nothing) if the
    policy is not a valid approved envelope -- there is no run without
    an approval."""
    policy = load_policy(Path(policy_path))  # raises PolicySchemaError / PolicyValidationError
    if policy.is_expired():
        raise PolicyExpiredError(f"policy expired at {policy.expires_at}")
    if "codex_review" not in policy.effective_action_classes:
        raise RunStateError("policy does not pre-approve the action class 'codex_review'")
    runs_root = Path(runs_root)
    state_db = Path(state_db)
    for label, candidate in (("runs_root", runs_root), ("state_db", state_db)):
        if _is_inside(candidate, policy.project_root):
            raise ForbiddenPathError(
                f"{label} must not be inside policy.project_root -- the harness never writes into the reviewed project"
            )
    # Opening the state also verifies policy-id/hash consistency and receipt.
    HarnessState(state_db, policy)
    linked = _check_rereview_links(policy, rereview_of)

    runs_root.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex[:16]
    run_dir = runs_root / run_id
    run_dir.mkdir(mode=_DIR_MODE)
    os.chmod(run_dir, _DIR_MODE)

    baseline_dir = run_dir / "baseline"
    baseline_dir.mkdir(mode=_DIR_MODE)
    project_root = policy.project_root.resolve()
    baseline_files = []
    for source in resolve_allowed_paths(policy):  # path-traversal checked
        if source.is_file():
            rel = source.relative_to(project_root)
            dest = baseline_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)
            baseline_files.append(rel.as_posix())

    data = {
        "schema_version": 1,
        "run_id": run_id,
        "policy_id": policy.policy_id,
        "policy_path": str(Path(policy_path).resolve()),
        "policy_content_hash": policy.content_hash(),
        "state_db": str(state_db.resolve()),
        "project_root": str(project_root),
        "requested_model_id": policy.requested_model_id,
        "max_codex_calls": policy.max_codex_calls,
        "max_review_rounds": policy.max_review_rounds,
        "max_fix_attempts": MAX_FIX_ATTEMPTS,
        "context": (context_text or "")[:MAX_CONTEXT_CHARS],
        "baseline_files": sorted(baseline_files),
        "status": AWAITING_REVIEW,
        "stop_reason": None,
        "outcome": None,
        "current_round": 1,
        "fix_attempts": 0,
        "rounds": [],
        "history": [],
        "created_at": _now(),
    }
    if linked:
        data["rereview_of"] = linked
    run = Run(run_dir, data)
    run.event("run_started", policy_id=policy.policy_id, baseline_file_count=len(baseline_files))
    run.save()
    return run


def _check_rereview_links(policy: ApprovalPolicy, rereview_of: Sequence[Path]) -> List[dict]:
    """A new run may independently re-review fixes made after an earlier run ran out of budget. Allowed only
    when it is the same project and every file the earlier run reviewed is in this run's allowlist."""
    if not rereview_of:
        return []
    root = policy.project_root.resolve()
    allowed = {p.relative_to(root).as_posix() for p in resolve_allowed_paths(policy)}
    linked = []
    for prev_dir in rereview_of:
        prev = _read_run(Path(prev_dir))
        if Path(prev.data["project_root"]).resolve() != root:
            raise RunStateError("rereview_of run belongs to a different project")
        missing = sorted(set(prev.data.get("baseline_files", [])) - allowed)
        if missing:
            raise RunStateError(f"rereview_of run reviewed {len(missing)} file(s) outside this run's allowlist")
        linked.append({"run_id": prev.data["run_id"], "run_dir": str(Path(prev_dir).resolve())})
    return linked


def _build_diff(baseline_dir: Path, workspace_dir: Path, manifest: Tuple[str, ...]) -> str:
    chunks: List[str] = []
    for rel in manifest:
        old_path = baseline_dir / rel
        old = old_path.read_text(errors="replace").splitlines(keepends=True) if old_path.is_file() else []
        new = (workspace_dir / rel).read_text(errors="replace").splitlines(keepends=True)
        chunks.extend(difflib.unified_diff(old, new, fromfile=f"a/{rel}", tofile=f"b/{rel}"))
    diff = "".join(chunks)
    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS] + "\n[diff truncated by harness -- full files are in the workspace]\n"
    return diff


def _review_context(run: Run) -> str:
    """User request context plus Claude's triage of earlier rounds, so the
    reviewer sees what was fixed, done differently, or rejected and why."""
    parts = [run.data["context"] or "(no context provided)"]
    prior = [r for r in run.data["rounds"] if r.get("triage")]
    if prior:
        parts.append("\n## Earlier review rounds and the implementer's decisions")
        for entry in prior:
            for f in entry["review"]["findings"]:
                t = entry["triage"].get(f["id"], {})
                parts.append(
                    f"- [{f['id']}] {f['severity']} {f['file']}: {f['summary'][:300]} "
                    f"=> {t.get('decision', '?')}: {t.get('rationale', '')[:500]}"
                )
        parts.append("Re-raise an earlier point only if the current code still has the problem.")
    return "\n".join(parts)


def run_review(run_dir: Path, client) -> Run:
    """One review round. `client` is a MockCodexClient-like object or a
    RealCodexClient; for the real one, check_ready() runs before any
    budget is reserved."""
    with _locked_run(Path(run_dir)) as run:
        if run.status == REVIEW_IN_PROGRESS:
            # A previous review process died mid-call. Its reservation is
            # consumed and is never refunded or retried silently.
            run.event("interrupted_review_detected")
            run.stop("interrupted_review")
            run.save()
            return run
        _require_status(run, AWAITING_REVIEW)

        policy = _load_policy_checked(run)
        if policy is None:
            run.save()
            return run

        # Pre-flight (no budget consumed): approval gates + executable.
        check_ready = getattr(client, "check_ready", None)
        if check_ready is not None:
            try:
                check_ready()
            except (RealExecutionDisabledError, CodexExecutableNotFoundError) as exc:
                # Not terminal: nothing was spent; the user may approve and retry.
                run.event("review_preflight_refused", error_type=type(exc).__name__,
                          reason=stop_reason_for(exc))
                run.save()
                raise

        n = run.current_round
        workspace_root = run.dir / "rounds" / f"{n}" / f"workspace-{uuid.uuid4().hex[:8]}"
        try:
            workspace = build_review_workspace(policy, workspace_root)
        except Exception as exc:
            run.event("workspace_build_failed", error_type=type(exc).__name__)
            run.stop(stop_reason_for(exc) if isinstance(exc, ForbiddenPathError) else "workspace_build_failed")
            run.save()
            return run

        diff = _build_diff(run.dir / "baseline", workspace.path, workspace.manifest)
        context = _review_context(run)

        run.set_status(REVIEW_IN_PROGRESS)
        run.save()

        try:
            state = HarnessState(Path(run.data["state_db"]), policy)
            response = submit_review(diff, context, workspace, n, policy, state, client)
        except Exception as exc:
            run.event("review_failed", round=n, error_type=type(exc).__name__)
            run.stop(stop_reason_for(exc))
            run.save()
            return run

        if not response.success:
            run.event("review_unsuccessful", round=n)
            run.stop("review_unsuccessful")
            run.save()
            return run

        findings = []
        for i, f in enumerate(response.findings, start=1):
            item = {"id": f"R{n}-F{i}", "severity": f.severity, "file": f.file,
                    "summary": f.summary, "evidence": f.evidence}
            item["fingerprint"] = finding_fingerprint(item)
            findings.append(item)

        run.data["rounds"].append({
            "round": n,
            "review": {
                "model_id_used": response.model_id_used,
                "finding_count": len(findings),
                "token_usage": dict(response.token_usage),
                "duration_ms": response.duration_ms,
                "findings": findings,
                "reviewed_at": _now(),
            },
            "triage": None,
            "fix": None,
        })
        run.event("review_received", round=n, finding_count=len(findings),
                  blocking_count=sum(f["severity"] in BLOCKING_SEVERITIES for f in findings))

        if not findings:
            run.set_status(COMPLETED, outcome="clean")
            run.save()
            return run

        acted_on = set()
        for entry in run.data["rounds"][:-1]:
            for f in entry["review"]["findings"]:
                if (entry.get("triage") or {}).get(f["id"], {}).get("decision") in ACTIONABLE_DECISIONS:
                    acted_on.add(f["fingerprint"])
        repeated = [f["id"] for f in findings
                    if f["severity"] in BLOCKING_SEVERITIES and f["fingerprint"] in acted_on]
        if repeated:
            run.event("no_progress_detected", round=n, repeated_count=len(repeated))
            run.stop("no_progress_repeated_blocking_finding")
            run.save()
            return run

        run.set_status(AWAITING_TRIAGE)
        run.save()
        return run


def _validate_triage(findings: List[dict], decisions: dict) -> Dict[str, dict]:
    if not isinstance(decisions, dict):
        raise RunStateError("triage input must be a JSON object {finding_id: {decision, rationale}}")
    ids = {f["id"] for f in findings}
    missing = ids - set(decisions)
    unknown = set(decisions) - ids
    if missing or unknown:
        raise RunStateError(f"triage must cover exactly this round's findings; missing={sorted(missing)} unknown={sorted(unknown)}")
    clean = {}
    for fid, entry in decisions.items():
        if not isinstance(entry, dict) or entry.get("decision") not in DECISIONS:
            raise RunStateError(f"{fid}: decision must be one of {DECISIONS}")
        rationale = entry.get("rationale")
        if not isinstance(rationale, str) or not rationale.strip():
            raise RunStateError(f"{fid}: a non-empty rationale is required")
        clean[fid] = {"decision": entry["decision"], "rationale": rationale.strip()[:MAX_RATIONALE_CHARS]}
    return clean


def record_triage(run_dir: Path, decisions: dict) -> Run:
    """Claude's classification of every finding of the current round."""
    with _locked_run(Path(run_dir)) as run:
        _require_status(run, AWAITING_TRIAGE)
        entry = run.round_entry()
        findings = entry["review"]["findings"]
        triage = _validate_triage(findings, decisions)  # raises; nothing changed
        entry["triage"] = triage

        counts = {d: sum(t["decision"] == d for t in triage.values()) for d in DECISIONS}
        run.event("triage_recorded", round=run.current_round, **{k.lower(): v for k, v in counts.items()})

        actionable = [fid for fid, t in triage.items() if t["decision"] in ACTIONABLE_DECISIONS]
        if actionable:
            run.data["fix_attempts"] = 0
            run.set_status(AWAITING_FIX)
        else:
            def blocking_with(decision):
                return [f["id"] for f in findings
                        if f["severity"] in BLOCKING_SEVERITIES and triage[f["id"]]["decision"] == decision]
            if blocking_with("REJECT"):
                # Critical/High is never reported as success on Claude's say-so alone.
                run.stop("blocking_findings_rejected_needs_user_decision")
            elif blocking_with("DEFER"):
                run.stop("blocking_findings_deferred_needs_user_decision")
            elif any(t["decision"] == "DEFER" for t in triage.values()):
                run.set_status(COMPLETED, outcome="remaining_findings_deferred_or_rejected")
            else:
                run.set_status(COMPLETED, outcome="remaining_findings_rejected_with_rationale")
        run.save()
        return run


def record_fix(run_dir: Path, tests_passed: bool, test_summary: str = "") -> Run:
    """Claude reports that it applied fixes for the actionable findings and
    re-ran the tests. Passing tests advance to the next review round if
    budget remains; failing tests allow at most MAX_FIX_ATTEMPTS tries."""
    with _locked_run(Path(run_dir)) as run:
        _require_status(run, AWAITING_FIX)
        policy = _load_policy_checked(run)
        if policy is None:
            run.save()
            return run

        entry = run.round_entry()
        run.data["fix_attempts"] += 1
        attempt = run.data["fix_attempts"]
        fix = entry.get("fix") or {"attempts": []}
        fix["attempts"].append({"at": _now(), "tests_passed": bool(tests_passed),
                                "test_summary": (test_summary or "")[:MAX_TEST_SUMMARY_CHARS]})
        entry["fix"] = fix
        run.event("fix_recorded", round=run.current_round, attempt=attempt, tests_passed=bool(tests_passed))

        if not tests_passed:
            if attempt >= MAX_FIX_ATTEMPTS:
                run.stop("tests_failing_after_max_fix_attempts")
            run.save()
            return run

        try:
            state = HarnessState(Path(run.data["state_db"]), policy)
            calls, rounds = state.codex_calls_made, state.rounds_completed
        except Exception as exc:
            run.event("state_read_failed", error_type=type(exc).__name__)
            run.stop(stop_reason_for(exc) if isinstance(exc, (AuditConsistencyError, PolicyTamperedError))
                     else "state_unavailable")
            run.save()
            return run

        if calls >= policy.max_codex_calls or rounds >= policy.max_review_rounds:
            # Fixes are in and tested, but Codex cannot re-review them.
            run.stop("budget_exhausted_fixes_not_rereviewed")
        else:
            run.data["current_round"] += 1
            run.data["fix_attempts"] = 0
            run.set_status(AWAITING_REVIEW)
        run.save()
        return run


# --------------------------------------------------------------------------
# Read-only views
# --------------------------------------------------------------------------

def _budget(run: Run) -> dict:
    try:
        policy = load_policy(Path(run.data["policy_path"]))
        state = HarnessState(Path(run.data["state_db"]), policy)
        calls, rounds = state.codex_calls_made, state.rounds_completed
    except Exception as exc:
        return {"available": False, "error_type": type(exc).__name__}
    return {"available": True, "calls_used": calls, "max_codex_calls": run.data["max_codex_calls"],
            "rounds_used": rounds, "max_review_rounds": run.data["max_review_rounds"]}


def _public_finding(f: dict) -> dict:
    return {k: f[k] for k in ("id", "severity", "file", "summary", "evidence")}


def next_action(run_dir: Path) -> dict:
    """What Claude should do next. This is how review results reach Claude
    without a human relaying them: in awaiting_triage the findings are
    part of this output."""
    run = _read_run(Path(run_dir))
    status = run.status
    out = {"run_id": run.data["run_id"], "status": status, "round": run.current_round,
           "budget": _budget(run)}
    if status == AWAITING_REVIEW:
        out.update(next_action="review",
                   message="Run the review for this round (mock, or --real after explicit user approval).")
    elif status == REVIEW_IN_PROGRESS:
        out.update(next_action="review",
                   message="A review was interrupted; the next review command will stop this run (fail-closed).")
    elif status == AWAITING_TRIAGE:
        out.update(next_action="triage",
                   message="Classify every finding as ACCEPT/PARTIAL/REJECT/ALTERNATIVE with a rationale.",
                   findings=[_public_finding(f) for f in run.round_entry()["review"]["findings"]])
    elif status == AWAITING_FIX:
        entry = run.round_entry()
        actionable = [dict(_public_finding(f), **entry["triage"][f["id"]])
                      for f in entry["review"]["findings"]
                      if entry["triage"][f["id"]]["decision"] in ACTIONABLE_DECISIONS]
        out.update(next_action="fix",
                   message="Apply the actionable findings, re-run the tests, then record the result.",
                   fix_attempts=run.data["fix_attempts"], max_fix_attempts=MAX_FIX_ATTEMPTS,
                   actionable=actionable)
    else:
        out.update(next_action="report", stop_reason=run.data.get("stop_reason"),
                   outcome=run.data.get("outcome"),
                   message="Run is finished. Produce the final report and stop.")
    return out


_STOP_REASON_TEXT = {
    "call_budget_exhausted": "Codex 호출 한도 소진",
    "round_budget_exhausted": "리뷰 라운드 한도 소진",
    "model_mismatch": "리뷰 모델 불일치(자동 대체 금지)",
    "policy_tampered": "정책 변조 감지",
    "policy_changed": "실행 중 정책 파일 내용 변경",
    "policy_invalid": "정책 파일 로드 실패",
    "state_inconsistent": "상태 저장소 불일치(수동 복구 필요)",
    "state_unavailable": "상태 저장소 읽기 실패",
    "real_execution_not_approved": "실제 호출 승인 없음",
    "reviewer_executable_not_found": "리뷰어 실행 파일 없음",
    "review_timeout": "리뷰 타임아웃",
    "sandbox_unverified": "read-only 샌드박스 미확인",
    "forbidden_path": "격리 경로 위반",
    "workspace_build_failed": "격리 워크스페이스 생성 실패",
    "review_client_error": "리뷰 클라이언트 오류",
    "review_unsuccessful": "리뷰 실패 응답",
    "interrupted_review": "리뷰 도중 중단됨(예약은 소모됨)",
    "no_progress_repeated_blocking_finding": "수정 후에도 같은 Critical/High 지적 반복",
    "blocking_findings_rejected_needs_user_decision": "Critical/High 지적을 REJECT함 — 사용자 판단 필요",
    "tests_failing_after_max_fix_attempts": "수정 후 테스트가 반복 실패",
    "blocking_findings_deferred_needs_user_decision": "Critical/High 지적을 DEFER함 — 사용자 결정 필요",
    "policy_expired": "정책 만료",
    "budget_exhausted_fixes_not_rereviewed": "수정·테스트는 끝났지만 재리뷰할 예산 없음",
}


# 지적의 최종 처리 상태 — 모든 라운드를 누적한다(backlog HB-1: 마지막 라운드만 보던 결함 수정).
OPEN_DISPOSITIONS = ("untriaged", "deferred", "not_fixed", "fixed_not_rereviewed")


def finding_dispositions(data: dict) -> List[dict]:
    """모든 라운드의 모든 지적을 최종 처리 상태와 함께 돌려준다.

    - untriaged: 분류 전 / deferred: DEFER / rejected: REJECT(지적이 틀림)
    - fixed_rereviewed: 수정(테스트 통과) 뒤 다음 라운드 독립 리뷰를 거침
    - fixed_not_rereviewed: 수정했지만 다음 리뷰 라운드가 없음(독립 재검증 없음)
    - not_fixed: 수정 대상으로 분류했지만 테스트를 통과한 수정 기록이 없음
    open = OPEN_DISPOSITIONS이거나, Critical/High를 REJECT한 경우(사용자 확인 전까지 미해결).
    """
    rounds = sorted(data["rounds"], key=lambda r: r["round"])
    out = []
    for i, entry in enumerate(rounds):
        later_review = any(r["review"] is not None for r in rounds[i + 1:])
        triage = entry.get("triage") or {}
        fix = entry.get("fix") or {}
        fixed_ok = any(a["tests_passed"] for a in fix.get("attempts", []))
        for f in entry["review"]["findings"]:
            decision = triage.get(f["id"], {}).get("decision")
            if decision is None:
                disposition = "untriaged"
            elif decision == "DEFER":
                disposition = "deferred"
            elif decision == "REJECT":
                disposition = "rejected"
            elif not fixed_ok:
                disposition = "not_fixed"
            else:
                disposition = "fixed_rereviewed" if later_review else "fixed_not_rereviewed"
            blocking = f["severity"] in BLOCKING_SEVERITIES
            is_open = disposition in OPEN_DISPOSITIONS or (disposition == "rejected" and blocking)
            out.append({"id": f["id"], "round": entry["round"], "severity": f["severity"], "file": f["file"],
                        "summary": f["summary"], "decision": decision,
                        "rationale": triage.get(f["id"], {}).get("rationale"),
                        "disposition": disposition, "blocking": blocking, "open": is_open})
    return out


_DISPOSITION_TEXT = {
    "untriaged": "분류 전", "deferred": "보류(DEFER) — 결정 필요", "not_fixed": "수정 기록 없음",
    "fixed_not_rereviewed": "수정했으나 독립 재검증 없음", "rejected": "REJECT", "fixed_rereviewed": "수정 후 재리뷰 거침",
}


def build_report(run_dir: Path) -> dict:
    """Final user-facing report (markdown + structured summary). Also
    written to <run_dir>/report.md."""
    run = _read_run(Path(run_dir))
    d = run.data
    budget = _budget(run)
    dispositions = finding_dispositions(d)
    unresolved = [x for x in dispositions if x["open"]]
    unresolved_blocking = [x["id"] for x in unresolved if x["blocking"]]
    # 성공 = 정상 종료 + 모든 라운드에 걸쳐 미해결 항목 0(심각도 무관).
    succeeded = d["status"] == COMPLETED and not unresolved

    lines = [f"# 리뷰 루프 최종 보고 — run `{d['run_id']}`", ""]
    if succeeded:
        lines.append(f"- **결과: 완료** (`{d['outcome']}`)")
    elif d["status"] == COMPLETED:
        lines.append(f"- **결과: 조건부 종료** (`{d['outcome']}`) — 미해결 항목 {len(unresolved)}건(아래 표)")
    elif d["status"] == STOPPED:
        reason = d.get("stop_reason")
        lines.append(f"- **결과: 중단** — {_STOP_REASON_TEXT.get(reason, reason)} (`{reason}`)")
    else:
        lines.append(f"- **결과: 진행 중** (status `{d['status']}`) — 최종 보고 아님")
    lines.append(f"- 정책: `{d['policy_id']}` · 리뷰 모델 `{d['requested_model_id']}`")
    if budget.get("available"):
        lines.append(f"- 사용량: Codex 호출 {budget['calls_used']}/{budget['max_codex_calls']}, "
                     f"라운드 {budget['rounds_used']}/{budget['max_review_rounds']}")
    else:
        lines.append(f"- 사용량: 상태 저장소를 읽지 못함 (`{budget.get('error_type')}`)")
    if unresolved_blocking:
        lines.append(f"- **미해결·미검증 Critical/High: {', '.join(unresolved_blocking)}**")
    lines.append("")
    if unresolved:
        lines.append("## 미해결 항목 (모든 라운드 누적)")
        lines.append("")
        lines.append("| ID | 심각도 | 상태 | 요약 | 근거 |")
        lines.append("|---|---|---|---|---|")
        for x in unresolved:
            state = "Critical/High REJECT — 사용자 확인 필요" if x["disposition"] == "rejected" \
                else _DISPOSITION_TEXT[x["disposition"]]
            lines.append(f"| {x['id']} | {x['severity']} | {state} | {str(x['summary'])[:100]} | "
                         f"{str(x['rationale'] or '-')[:120]} |")
        lines.append("")

    for entry in d["rounds"]:
        review = entry["review"]
        lines.append(f"## 라운드 {entry['round']} — 지적 {review['finding_count']}건 "
                     f"(모델 `{review['model_id_used']}`)")
        if review["findings"]:
            lines.append("")
            lines.append("| ID | 심각도 | 파일 | 요약 | 분류 | 근거 |")
            lines.append("|---|---|---|---|---|---|")
            for f in review["findings"]:
                t = (entry.get("triage") or {}).get(f["id"], {})
                cell = lambda s, n: str(s).replace("|", "\\|").replace("\n", " ")[:n]
                lines.append(f"| {f['id']} | {f['severity']} | {cell(f['file'], 60)} | {cell(f['summary'], 120)} "
                             f"| {t.get('decision', '-')} | {cell(t.get('rationale', '-'), 160)} |")
        fix = entry.get("fix")
        if fix:
            results = ", ".join("통과" if a["tests_passed"] else "실패" for a in fix["attempts"])
            lines.append("")
            lines.append(f"- 수정 후 테스트: {results}")
        lines.append("")

    report_md = "\n".join(lines).rstrip() + "\n"
    report_path = run.dir / "report.md"
    if d["status"] in TERMINAL_STATUSES:
        tmp = report_path.with_name(".report.md.tmp")
        tmp.write_text(report_md)
        os.chmod(tmp, _FILE_MODE)
        os.replace(tmp, report_path)
    return {
        "run_id": d["run_id"],
        "final": d["status"] in TERMINAL_STATUSES,
        "succeeded": succeeded,
        "status": d["status"],
        "outcome": d.get("outcome"),
        "stop_reason": d.get("stop_reason"),
        "unresolved_blocking": unresolved_blocking,
        "unresolved": [{k: x[k] for k in ("id", "severity", "disposition")} for x in unresolved],
        "budget": budget,
        "report_path": str(report_path) if d["status"] in TERMINAL_STATUSES else None,
        "report_markdown": report_md,
    }


# --------------------------------------------------------------------------
# Scripted mock client (offline end-to-end runs / tests)
# --------------------------------------------------------------------------

class ScriptedMockClient:
    """Offline client that returns one scripted response per call, in
    order. Never touches subprocess or network. Script format:
    {"responses": [{"findings": [...], "model_id_used": "...",
    "success": true} | {"raise": "CodexTimeoutError"}, ...]}"""

    def __init__(self, script: dict):
        responses = script.get("responses") if isinstance(script, dict) else None
        if not isinstance(responses, list):
            raise RunStateError("mock script must be {\"responses\": [...]}")
        self._responses = responses
        self.call_count = 0

    def review(self, request: ReviewRequest) -> ReviewResponse:
        if self.call_count >= len(self._responses):
            raise RunStateError("mock script has no response left for this call")
        spec = self._responses[self.call_count]
        self.call_count += 1
        if "raise" in spec:
            cls = getattr(exc_mod, str(spec["raise"]), None)
            if not (isinstance(cls, type) and issubclass(cls, Exception)):
                cls = RuntimeError
            raise cls("scripted failure")
        findings = [Finding(severity=f["severity"], file=f["file"], summary=f["summary"],
                            evidence=f.get("evidence", "")) for f in spec.get("findings", [])]
        mock = MockCodexClient(model_id_used=spec.get("model_id_used"), findings=findings,
                               success=spec.get("success", True), error=spec.get("error"))
        return mock.review(request)
