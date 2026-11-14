"""CodexClient interface + implementations.

RealCodexClient shells out to `codex exec` (NOT `codex exec review`,
which has no `-s/--sandbox` or `-C/--cd` option -- see
docs/phase_e_plan.md). It is double-gated: it raises
RealExecutionDisabledError unless BOTH the constructor argument
`enable_real_execution=True` is passed AND the
`CODEX_HARNESS_PHASE_E_ACTIVE` environment variable equals "1".
Only `bin/review-harness review --real` passes the first; nothing in
this project sets the second (it is put on one approved command only).

Model and sandbox identity are taken from the client-side session
rollout file (`$CODEX_HOME/sessions/**/rollout-*-<thread_id>.jsonl`,
`turn_context` event), located via the `thread.started` event on the
`--json` stdout stream. This is CLIENT metadata only -- server-side
routing stays NOT_VERIFIED. The rollout field names were observed in a
2026-10-18 session file and confirmed on real calls with codex-cli
0.163.0 (E3 2026-11-01, E6 2026-11-12). If either value cannot be found, the client fails closed:
a missing model id becomes a model mismatch, a missing/non-read-only
sandbox raises SandboxStateUnverifiedError.

MockCodexClient never calls subprocess or network.
"""
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Protocol, Tuple

from codex_harness.exceptions import (
    CodexExecutableNotFoundError,
    CodexTimeoutError,
    RealExecutionDisabledError,
    SandboxStateUnverifiedError,
)
from codex_harness.models import REVIEWER_MODEL
from codex_harness.schemas import Finding, ReviewRequest, ReviewResponse

PHASE_E_ACTIVE_ENV_VAR = "CODEX_HARNESS_PHASE_E_ACTIVE"
PHASE_E_ACTIVE_VALUE = "1"

# Only these variables reach the codex subprocess. In particular
# OPENAI_API_KEY / CODEX_API_KEY are never passed, so the call can only
# authenticate via the existing ChatGPT login (api_key_billing=False).
_ENV_ALLOWLIST = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "CODEX_HOME")

_SEVERITIES = ("Critical", "High", "Medium", "Low")
_MAX_FINDINGS = 50
_MAX_TEXT_CHARS = 2000
_EXCERPT_CHARS = 500

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": list(_SEVERITIES)},
                    "file": {"type": "string"},
                    "summary": {"type": "string"},
                    "evidence": {"type": "string"},
                },
                "required": ["severity", "file", "summary", "evidence"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["findings"],
    "additionalProperties": False,
}

_PROMPT_TEMPLATE = """You are an independent code reviewer. Review ONLY the files in the current working directory.
Do not modify any file. Report correctness, security, performance, design, and missing-test issues.
Return your final answer as JSON matching the provided output schema. Use severity Critical/High only
for defects that would cause wrong results, data loss, or a security problem. If there are no issues,
return {{"findings": []}}.

## Context
{context_summary}

## Change under review (diff)
{diff_text}
"""


class CodexClient(Protocol):
    def review(self, request: ReviewRequest) -> ReviewResponse:
        ...


def build_command(executable: str, request: ReviewRequest, schema_path: Path, last_message_path: Path) -> List[str]:
    """argv for one review call. Always a list (never a shell string),
    always read-only, prompt always via stdin ("-")."""
    return [
        executable, "exec",
        "-s", "read-only",
        "-m", request.requested_model,
        "-C", request.review_workspace,
        "--skip-git-repo-check",
        "--ignore-user-config",
        "--ignore-rules",
        "--json",
        "--output-schema", str(schema_path),
        "-o", str(last_message_path),
        "-",
    ]


def build_subprocess_env() -> Dict[str, str]:
    return {k: os.environ[k] for k in _ENV_ALLOWLIST if k in os.environ}


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def parse_json_events(stdout: str) -> Tuple[Optional[str], Dict[str, int]]:
    """Returns (thread_id, token_usage) from the `--json` JSONL stream.
    Unparseable lines are skipped, never guessed at."""
    thread_id = None
    usage: Dict[str, int] = {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "thread.started" and isinstance(event.get("thread_id"), str):
            thread_id = event["thread_id"]
        elif event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
            usage = {k: v for k, v in event["usage"].items() if isinstance(v, int) and not isinstance(v, bool)}
    return thread_id, usage


def find_rollout_file(codex_home: Path, thread_id: str) -> Optional[Path]:
    sessions = codex_home / "sessions"
    if not sessions.is_dir():
        return None
    matches = sorted(sessions.rglob(f"rollout-*{thread_id}.jsonl"))
    return matches[-1] if matches else None


def read_turn_context(rollout_file: Path) -> Tuple[Optional[str], Optional[str]]:
    """Returns (model, sandbox_type) from the LAST turn_context event."""
    model = sandbox_type = None
    with open(rollout_file, encoding="utf-8") as f:
        for line in f:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("type") != "turn_context":
                continue
            payload = event.get("payload")
            if not isinstance(payload, dict):
                continue
            model = payload.get("model") if isinstance(payload.get("model"), str) else None
            sandbox = payload.get("sandbox_policy")
            sandbox_type = sandbox.get("type") if isinstance(sandbox, dict) and isinstance(sandbox.get("type"), str) else None
    return model, sandbox_type


def parse_findings(last_message: str) -> Optional[List[Finding]]:
    """Strictly validates the final message against OUTPUT_SCHEMA.
    Returns None (not a partial list) on any violation."""
    try:
        data = json.loads(last_message)
    except ValueError:
        return None
    if not isinstance(data, dict) or set(data) != {"findings"} or not isinstance(data["findings"], list):
        return None
    if len(data["findings"]) > _MAX_FINDINGS:
        return None
    findings = []
    for item in data["findings"]:
        if not isinstance(item, dict) or set(item) != {"severity", "file", "summary", "evidence"}:
            return None
        if item["severity"] not in _SEVERITIES:
            return None
        if not all(isinstance(item[k], str) for k in ("file", "summary", "evidence")):
            return None
        findings.append(Finding(
            severity=item["severity"],
            file=item["file"][:_MAX_TEXT_CHARS],
            summary=item["summary"][:_MAX_TEXT_CHARS],
            evidence=item["evidence"][:_MAX_TEXT_CHARS],
        ))
    return findings


class RealCodexClient:
    def __init__(self, enable_real_execution: bool = False, codex_executable: Optional[str] = None):
        self.enable_real_execution = enable_real_execution
        self.codex_executable = codex_executable

    def _check_gates(self) -> None:
        if self.enable_real_execution is not True:
            raise RealExecutionDisabledError(
                "Real Codex execution requires RealCodexClient(enable_real_execution=True)."
            )
        if os.environ.get(PHASE_E_ACTIVE_ENV_VAR) != PHASE_E_ACTIVE_VALUE:
            raise RealExecutionDisabledError(
                f"Real Codex execution requires {PHASE_E_ACTIVE_ENV_VAR}={PHASE_E_ACTIVE_VALUE} "
                f"(separate user approval)."
            )

    def _resolve_executable(self) -> str:
        executable = self.codex_executable or shutil.which("codex")
        if not executable or not Path(executable).is_file():
            raise CodexExecutableNotFoundError("codex executable not found")
        return executable

    def check_ready(self) -> None:
        """Pre-flight: runs the same gates review() runs, without any
        subprocess. Callers (the orchestrator) run this BEFORE reserving
        budget, so a missing approval/executable never consumes a call."""
        self._check_gates()
        self._resolve_executable()

    def review(self, request: ReviewRequest) -> ReviewResponse:
        self._check_gates()
        executable = self._resolve_executable()

        # Schema/output files live in their own temp dir, never inside
        # the review workspace (which must contain only its manifest).
        with tempfile.TemporaryDirectory(prefix="codex-harness-call-") as call_dir:
            schema_path = Path(call_dir) / "output_schema.json"
            last_message_path = Path(call_dir) / "last_message.json"
            schema_path.write_text(json.dumps(OUTPUT_SCHEMA))
            prompt = _PROMPT_TEMPLATE.format(
                context_summary=request.context_summary, diff_text=request.diff_text
            )

            started = time.monotonic()
            try:
                completed = subprocess.run(
                    build_command(executable, request, schema_path, last_message_path),
                    input=prompt,
                    capture_output=True,
                    text=True,
                    cwd=request.review_workspace,
                    env=build_subprocess_env(),
                    timeout=request.timeout_seconds,
                    shell=False,
                )
            except subprocess.TimeoutExpired:
                raise CodexTimeoutError(f"codex exec exceeded {request.timeout_seconds}s")
            duration_ms = int((time.monotonic() - started) * 1000)

            last_message = last_message_path.read_text() if last_message_path.is_file() else ""

        thread_id, token_usage = parse_json_events(completed.stdout)
        model_id_used = sandbox_type = None
        if thread_id:
            rollout = find_rollout_file(_codex_home(), thread_id)
            if rollout is not None:
                model_id_used, sandbox_type = read_turn_context(rollout)

        def response(success: bool, findings: List[Finding], error: Optional[str]) -> ReviewResponse:
            return ReviewResponse(
                request_id=request.request_id,
                success=success,
                model_id_used=model_id_used,
                model_id_matches_requested=(model_id_used == request.requested_model),
                findings=findings,
                raw_output_excerpt=last_message[:_EXCERPT_CHARS],
                token_usage=token_usage,
                duration_ms=duration_ms,
                sandbox_confirmed={"filesystem": sandbox_type or "unverified"},
                error=error,
            )

        if completed.returncode != 0:
            return response(False, [], f"codex exec exited with code {completed.returncode}: "
                                       f"{completed.stderr[-_EXCERPT_CHARS:]}")

        if sandbox_type != "read-only":
            raise SandboxStateUnverifiedError(
                f"could not confirm read-only sandbox from session metadata (got {sandbox_type!r})"
            )

        findings = parse_findings(last_message)
        if findings is None:
            return response(False, [], "final message did not match the output schema")
        return response(True, findings, None)


class MockCodexClient:
    """Deterministic, offline stand-in. Never calls subprocess or network."""

    def __init__(
        self,
        model_id_used: Optional[str] = None,
        findings: Optional[List[Finding]] = None,
        success: bool = True,
        error: Optional[str] = None,
    ):
        self.model_id_used = model_id_used if model_id_used is not None else REVIEWER_MODEL.model_id
        self.findings = findings or []
        self.success = success
        self.error = error
        self.call_count = 0

    def review(self, request: ReviewRequest) -> ReviewResponse:
        self.call_count += 1
        return ReviewResponse(
            request_id=request.request_id,
            success=self.success,
            model_id_used=self.model_id_used,
            model_id_matches_requested=(self.model_id_used == request.requested_model),
            findings=list(self.findings),
            raw_output_excerpt=f"[MOCK] reviewed round {request.round_number}",
            token_usage={"input_tokens": 100, "output_tokens": 20},
            duration_ms=10,
            sandbox_confirmed={"filesystem": "restricted", "network": "restricted"},
            error=self.error,
        )
