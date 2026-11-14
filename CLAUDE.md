# CLAUDE.md

이 파일은 Claude Code가 `codex-review-harness` 프로젝트 자체에서 작업할 때 따르는 운영 규칙이다.

## 이 프로젝트의 위치

이 프로젝트는 `data-intelligence-platform`(ADR-012가 있는 곳), `ai-collab-evaluation`,
`ai-career-intelligence`와 완전히 독립적이다. 이 프로젝트에서 작업할 때 저 프로젝트들의
파일을 읥거나 고치지 않는다 — 참조가 필요하면 사용자에게 명시적으로 확인한다.

## 이 저장소 자체의 ADR-012 관계

이 저장소의 `docs/decisions/013-codex-harness-preapproved-policy.md`(Status: Proposed)는
**이 하네스의 설계 의도**만 기록한다. `data-intelligence-platform`의 ADR-012 효력은
이 파일로 바뀌지 않는다 — 어떤 프로젝트가 이 하네스를 실제로 쓰려면 그 프로젝트 쪽에서
별도로 결정해야 한다.

## Approval Required

- 외부 패키지 설치(`pip install` 등)
- `~/.claude/skills/`로 Skill을 실제 복사·활성화
- `hooks/*.py`를 `~/.claude/settings.json`이나 다른 프로젝트의 `.claude/settings.json`에
  등록·활성화(이 저장소의 `.claude/settings.json` 등록은 2026-11-12 승인·완료 — 변경·해제도 승인 대상)
- `CODEX_HARNESS_PHASE_E_ACTIVE=1` 환경변수를 설정하는 행위(상시 설정 금지. 승인된
  `bin/review-harness review --real` 명령 하나에만 붙인다)
- 실제 Codex 호출은 둘 중 하나로만 한다(직접 실행은 Hook이 거부한다).
  - 호출마다 사용자 승인 — `approval_mode: "per_call"` 정책.
  - **사용자가 승인한 리뷰 예산(envelope) 안에서 자동 진행** — `approval_mode: "envelope"` 정책.
    - 승인 절차: `review-harness envelope-approve`를 실행하면 Hook이 항상 승인 프롬프트를 띄운다. 사용자가 승인해야 영수증이 남는다.
    - 영수증이 있으면 같은 run의 리뷰 → 수정 → 재리뷰는 묻지 않고 진행한다.
    - 아래 경우에는 Hook이 다시 사용자에게 묻는다.
      - 예산 소진
      - 정책 변경(해시 불일치)
      - 만료
      - Critical/High 지적의 기각·보류
      - 명령 형태가 정해진 형태와 다름
    - envelope 제한(`policy.py`가 강제): 리뷰 전용, 명시 파일 목록, 호출 1~4회, 만료 14일 이내.
- 정책 Envelope의 완화(상한·만료·범위 확대)나 새 envelope 승인, 리뷰 모델 변경, ADR-013 상태 변경
- 자동화의 목표는 승인 절차를 없애는 것이 아니다. 사용자 판단이 필요 없는 반복 작업만 없앤다.
  - 다음 결정은 계속 사용자가 한다: 설계 방향, 비용, 권한, 실제 데이터 변경, commit/push, 범위 확대, 미해결 항목 면제(waiver).
- Git 저장소 초기화, Commit, Push
- 다른 프로젝트(Project A/B, AI Career Intelligence)의 파일 변경

## 정책 불변식 (코드로 강제됨, `policy.py`)

- `network_policy`는 항상 `"restricted"`여야 한다
- `sandbox_mode`는 항상 `"read-only"`여야 한다
- `install`/`git`/`deploy`/`api_key_billing` 권한은 항상 `False`여야 한다
- `budget_is_hard_guarantee`는 항상 `False`여야 한다(Codex CLI에 예산 플래그가 없음)
- `allowed_relative_paths`는 `tuple`이어야 한다(가변 `list` 금지 — 승인 후 외부에서
  변형 가능했던 이번 자체 감사의 High 결함 재발 방지)
- `requested_model_id`는 `models.REVIEWER_MODEL.model_id`와 정확히 일치해야 한다
- `approval_mode`는 `per_call` 또는 `envelope`이다. `envelope` 정책의 조건은 다음과 같다.
  - `action_classes == ["codex_review"]`
  - `include_globs`를 쓰지 않는다(파일 목록을 명시).
  - `1 ≤ max_codex_calls ≤ 4`
  - `expires_at` 필수, 승인 시각에서 14일 이내.

## 계획 계층 연속 실행 (plan.py)

- 구현·테스트는 끝났지만 리뷰가 남은 Task는 `awaiting_review` 상태로 둔다.
  - 이 상태의 Task에 의존하는 Task는 시작할 수 있다. 미해결 항목은 이월된다.
  - 리뷰 run은 나중에 연결할 수 있다(HB-8). 대상을 좁힌 하위 리뷰 정책으로 만든 run도 연결할 수 있다.
- `plan-next`는 지금 실행할 수 있는 Task와, 막힌 Task 및 그 이유를 계산한다. `plan-approvals`는 사용자가 결정할 항목을 하나로 묶는다.
- 둘 다 읽기 전용이다. 승인을 대신하지 않는다.

위반 시 `load_policy()`는 `PolicySchemaError`(형식/타입 오류, JSON 구성 자체가 틀림)
또는 `ApprovalPolicy.__post_init__`의 `PolicyValidationError`(의미상 위반)로 거부한다 —
둘 다 생성 시점에 막고, 런타임 중간에 조용히 통과시키지 않는다.

## 호출/라운드 한도는 SQLite(`storage.py`)로 강제된다

인메모리 변수가 아니라 디스크의 SQLite 파일(`SqliteBudgetStore`)이 유일한 진실
공급원이다 — 프로세스가 재시작돼도, 여러 스레드/프로세스가 동시에 돌아도 한도가
깨지지 않는다(`tests/test_storage_concurrency.py`). 예약은 결과와 무관하게 절대
환불하지 않는다. 감사 기록과 카운터가 어긋나면 새 예약을 전부 거부한다
(Fail-closed, `AuditConsistencyError`). 이 메커니즘을 Python 레벨 락이나
인메모리 카운터로 되돌리지 않는다.

## Language Policy

운영 문서(이 파일, README.md, ADR)는 한국어. 코드/식별자/커밋 타입은 영어.
