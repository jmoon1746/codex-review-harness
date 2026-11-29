---
name: codex-review-harness
description: "[비활성 — 아직 설치되지 않음] 사전 승인된 정책 범위에서 Claude 구현 → Codex 독립 리뷰 → Claude 분류·수정 → 재리뷰를 자동으로 반복한다. 리뷰 결과는 하네스가 Claude에게 직접 전달하므로 사람이 복사·전달할 필요가 없다."
---

# ⚠️ 설치 전에는 어떤 세션에도 로드되지 않습니다

이 파일은 `~/codex-review-harness/skill/SKILL.md`에 **대기(staged) 상태**로만 있다.
`~/.claude/skills/` 또는 다른 프로젝트의 `.claude/skills/`로 복사하는 것은 별도 승인 대상이다.

---

## 역할

- **Claude**: 코드 수정, 테스트 실행, 리뷰 결과 분류(ACCEPT/PARTIAL/REJECT/ALTERNATIVE).
- **Codex**: 허용목록 파일만 담긴 격리 복사본을 read-only로 리뷰. 아무것도 수정하지 않는다.
- **하네스**(`bin/review-harness`): 승인·예산 검사, 리뷰 실행, 상태 전이, 종료 판정, 이력, 보고.
  대상 프로젝트에는 아무것도 쓰지 않는다.

## 전제

- 사용자가 승인한 정책 JSON(`policy/default_policy.example.json` 형식)이 있어야 한다. 없으면 시작하지 않는다.
- 정책의 `allowed_relative_paths`에 이번에 수정할 파일이 모두 들어 있어야 한다.
- Claude가 수정해도 되는 파일은 사용자가 이번 요청에서 허용한 범위뿐이다. 다른 프로젝트 파일은 자동으로 고치지 않는다.

## 절차

`H=<이 저장소 경로>/bin/review-harness`

1. **시작(수정하기 전에)**: 사용자 요청 요약을 파일로 저장하고
   `$H start --policy <정책> --state-db <DB> --context-file <요약>` → `run_dir`을 기록한다.
   이 시점의 파일이 diff 기준선이다.
2. **구현 + 테스트**: Claude가 코드를 수정하고 테스트를 통과시킨다.
3. **리뷰**: `$H review --run <run_dir> --real`
   - 명령에 `CODEX_HARNESS_PHASE_E_ACTIVE=1`을 그 명령에만 붙인다(상시 설정 금지).
   - `per_call` 정책에서는 실제 호출마다 **사용자 승인**이 필요하다. 프로젝트 Hook이 이 명령을 "ask"로 바꿔 승인 창을 띄운다.
   - `envelope` 정책에서는 아래 "리뷰 예산(envelope)" 절의 조건을 만족할 때만 묻지 않고 진행된다.
   - 승인 없이 실행하면 종료 코드 4(`preflight_refused`)이고 예산은 소모되지 않는다.
   - 오프라인 검증은 `--mock-script <json>`.
4. **결과 확인**: 출력(또는 `$H next --run <run_dir>`)의 `findings`를 읽는다. 사람이 전달하지 않아도 된다.
5. **분류**: 모든 지적에 대해 `{"R1-F1": {"decision": "ACCEPT", "rationale": "..."}}` 형식 JSON을
   작성하고 `$H triage --run <run_dir> --decisions <json>`.
   - ACCEPT: 그대로 수정 / PARTIAL: 일부만 수정 / ALTERNATIVE: 다른 방식으로 해결 / REJECT: 수정 안 함(근거 필수).
   - Critical/High를 REJECT만 하고 끝내면 run은 `blocking_findings_rejected_needs_user_decision`으로 중단된다.
6. **수정 + 재테스트**: ACCEPT/PARTIAL/ALTERNATIVE 항목을 반영하고 테스트를 다시 돌린 뒤
   `$H fixed --run <run_dir> --tests passed|failed --test-summary "<한 줄>"`.
   - 실패는 라운드당 3회까지. 3회 실패하면 중단.
7. **반복**: `next_action`이 `review`면 3번으로. 다음 리뷰에는 Claude의 분류와 근거가 자동으로 포함된다.
8. **종료**: `next_action`이 `report`면 `$H report --run <run_dir>`의 `report_markdown`을 사용자에게 보고하고 멈춘다.
   `succeeded=false`면 성공이라고 보고하지 않는다.

## 계획 단위로 진행할 때 (`plan.py`)

1. `$H plan-init --policy <정책> --spec <spec.json>` — spec 형식: `{goal, tasks:[{task_id, depends_on, scope_globs, action_classes, acceptance:{required_tests, requires_review}}]}`.
2. Task마다 `task-start` → (리뷰 run: start/review/triage/fixed …) → `task-attach-run` → `task-test --name <필수 테스트> --result passed|failed` → `task-complete`.
3. 실행하지 못한 테스트나 결정이 필요한 사항은 `ledger-add`로 기록한다. 기억에 맡기지 않는다.
4. 마지막에 `plan-report`.
   - `incomplete`면 미해결 목록을 그대로 보고한다. 성공이라고 말하지 않는다.
   - `ledger-waive`는 사용자가 명시적으로 수용한 항목에만 쓴다.

분류 규칙:
- **REJECT** = 지적이 틀렸다.
- **DEFER** = 맞지만 이번 범위에서 처리하지 않는다(사용자 결정 등). DEFER는 미해결로 계속 집계된다.

## 종료 조건(하네스가 강제)

| 조건 | 결과 |
|---|---|
| 리뷰 지적 0건 | `completed` / `clean` |
| 남은 지적이 전부 Medium/Low REJECT(근거 있음) | `completed` |
| 호출·라운드 한도 소진 | `stopped` |
| 수정은 했지만 재리뷰할 예산 없음 | `stopped` (`budget_exhausted_fixes_not_rereviewed`) |
| 모델 불일치, 정책 변경·변조, 상태 불일치, 타임아웃, 샌드박스 미확인, 경로 위반 | `stopped` |
| 수정 후에도 같은 Critical/High 반복 | `stopped` (`no_progress_repeated_blocking_finding`) |
| 리뷰 도중 프로세스 종료 | 다음 명령에서 `stopped` (`interrupted_review`, 재시도 안 함) |

`stopped`/`completed`가 된 run은 어떤 명령도 받지 않는다. 다시 하려면 사용자 확인 후 새 run을 시작한다.
중단 시 자동으로 재시도하거나 정책을 바꾸지 않는다.

## 하지 않는 것

- `codex` 직접 실행(Hook이 거부한다. 하네스만 사용).
- 정책 완화, 모델 변경(`gpt-6.1-sol` 고정), `CODEX_HARNESS_PHASE_E_ACTIVE` 상시 설정.
- 다른 프로젝트 파일 자동 수정, Git commit/push.

## 리뷰 예산(envelope)으로 재검증 루프 돌리기 (2026-11-12)

1. 리뷰 대상만 담은 `approval_mode: "envelope"` 정책을 만든다.
   - 조건: 리뷰 전용, 명시 파일 목록, 호출 1~4회, 만료 14일 이내.
2. `bin/review-harness envelope-approve --policy P --state-db D`를 실행한다. Hook이 사용자에게 승인을 묻는다.
3. `start` 뒤에는 `CODEX_HARNESS_PHASE_E_ACTIVE=1 bin/review-harness review --run R --real` 형태로만 호출한다.
   - 예산 안에서 triage → fix → 재리뷰는 묻지 않고 진행된다.
4. Hook이 다시 ask를 띄우면 멈추고 사용자에게 보고한다. 예: 예산 소진, Critical/High 기각·보류.
5. Task 쪽 기록:
   - 구현·테스트가 끝나 리뷰만 남은 Task는 `task-complete`로 `awaiting_review` 상태가 된다.
   - 리뷰 run은 나중에 `task-attach-run`으로 연결한다.
   - 다음 할 일은 `plan-next`로, 사용자가 결정할 묶음은 `plan-approvals`로 확인한다.
