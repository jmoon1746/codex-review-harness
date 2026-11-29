# codex-review-harness

AI가 작성한 코드를 다른 AI가 독립적으로 리뷰하게 하고, 그 과정의 승인 범위·호출 한도·기록을
코드로 강제하는 하네스다. Claude Code가 구현하고, Codex가 읽기 전용으로 리뷰하고, 범위와 비용
같은 결정은 사람이 내린다.

## 왜 만들었나

- **구현과 검수를 분리한다.** 구현한 모델과 다른 모델이, 허용된 파일만 담은 격리 사본을 받아 리뷰한다.
- **사람이 하던 전달 작업을 없앤다.** 리뷰 결과를 복사해 옮기지 않아도 리뷰 → 분류 → 수정 → 재리뷰가 이어진다.
- **승인 절차는 없애지 않는다.** 사람이 승인한 파일, 호출 횟수, 만료 시각 안에서만 리뷰가 실행된다.
  그 범위를 벗어나면 멈추고 사용자에게 묻는다.

## 동작 방식

```mermaid
flowchart LR
    U["사용자<br/>리뷰 범위·횟수 승인"] --> H
    C["Claude<br/>구현·테스트"] --> H{"하네스<br/>승인·한도 검사"}
    H -->|거부| S["호출하지 않고 중단"]
    H -->|통과| R["Codex 리뷰<br/>격리 사본 · read-only"]
    R --> F["지적 목록"]
    F -->|0건| D["완료 보고"]
    F -->|1건 이상| T["Claude 분류<br/>ACCEPT · PARTIAL · ALTERNATIVE<br/>REJECT · DEFER"]
    T --> X["수정·재테스트"]
    X --> H
```

한도 소진, 모델 불일치, 정책 변경, Critical/High 지적의 기각은 루프를 멈추고 사용자에게 보고한다.

## 무엇을 코드로 강제하나

| 항목 | 방법 |
|---|---|
| 호출 한도 | SQLite 트랜잭션으로 호출 전에 예약한다. 예약은 환불하지 않고, 프로세스 재시작이나 동시 실행에도 한도가 유지된다. |
| 리뷰 범위 | 허용목록에 있는 파일만 격리 사본으로 복사해 넘긴다. 샌드박스가 read-only로 확인되지 않으면 결과를 쓰지 않는다. |
| 승인 | `codex` 직접 실행은 Hook이 거부한다. 실제 호출은 호출마다 승인하거나, 사용자가 승인한 리뷰 예산(파일 목록 명시, 호출 1~4회, 만료 14일 이내) 안에서만 된다. |
| 정책 변조 | 승인된 정책의 해시를 저장하고, 같은 ID로 내용이 바뀌면 거부한다. |
| 모델 | 요청한 모델과 실제 실행된 모델이 다르면 결과를 쓰지 않는다. |
| 성공 판정 | 미해결 지적을 모든 라운드에 걸쳐 집계한다. 재리뷰하지 않은 수정이나 기각한 Critical/High 지적이 있으면 성공으로 보고하지 않는다. |
| 감사 로그 | 정해진 필드와 값 종류만 기록한다. 코드, 경로, 리뷰 본문 같은 자유 텍스트는 수집하지 않는다. |

## 검증과 사용 결과

- 테스트 263개가 통과한다(2026-11-29). 테스트는 실제 리뷰어 대신 Mock과 가짜 `codex` 실행 파일
  (`tests/fake_codex.py`)을 쓴다. 외부 패키지 없이 Python 표준 라이브러리만 사용한다(macOS·Linux).
- 실제 리뷰어 호출은 개인 프로젝트 `data-intelligence-platform`
  ([공개 저장소](https://github.com/jmoon1746/semiconductor-data-intelligence-platform))에 시범 적용했다. 2026-11-29까지
  리뷰 15회에서 지적 32건이 나왔고(시범 2회 7건, Phase 5b 11회 22건, 공개용 문서 리뷰 2회 3건),
  분류·수정·재리뷰 기록이 run마다 남아 있다.
- 하네스 자체를 감사해 찾은 결함(재시작 시 한도 초기화, 동시 실행 경합 등)과 수정 내용은 아래
  "자체 코드 감사 이력"에 있다.

## 실행

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -t . -v
```

명령 목록은 `bin/review-harness --help`로 볼 수 있고, 리뷰 루프 절차는 [`skill/SKILL.md`](skill/SKILL.md)에 있다.

## 현재 상태 (2026-11-29)

실제 Codex(`gpt-6.1-sol`)로 리뷰 → 분류·수정 → 재리뷰 루프를 사람의 전달 없이 완주했고(E6, 2026-11-12),
개인 프로젝트에 시범 적용하고 있다. ADR-013은 Proposed 상태다. 적용 전에 따져 본 쟁점은
[`docs/production_readiness.md`](docs/production_readiness.md)에 있다.
E1(`RealCodexClient`), E3(첫 실제 호출 1회, 2026-11-01, `gpt-6.1-sol`, read-only 확인),
E2(이 저장소 `.claude/settings.json`에 PreToolUse·PostToolUse Hook 등록, 2026-11-12)가 끝났다.

`RealCodexClient`는 `codex exec`(`exec review` 아님)를 셸 없이 실행하고,
`enable_real_execution=True`와 환경변수 `CODEX_HARNESS_PHASE_E_ACTIVE=1`이 **둘 다**
있어야만 동작한다. 앞의 것은 `bin/review-harness review --real`에서만 켜진다. 환경변수는
어디에도 상시 설정하지 않는다. 승인된 그 명령 하나에만 붙인다. 테스트는 Mock과
가짜 `codex` 실행 파일(`tests/fake_codex.py`)로만 수행한다
([`docs/phase_e_plan.md`](docs/phase_e_plan.md)).

프로젝트 Hook이 `--real` 명령을 다루는 방식은 승인 방식에 따라 다르다.

- **`per_call` 정책:** `--real` 명령을 항상 "ask"로 바꿔 호출마다 승인 창을 띄운다.
- **`envelope` 정책:** 아래 두 조건을 모두 만족할 때만 묻지 않고 허용한다. 하나라도 어긋나면 "ask"가 된다.
  - 명령이 아래 형태의 토큰 6개로만 이루어진다(`--run <run_dir>`과 `--real`의 순서는 바뀌어도 된다):
    `CODEX_HARNESS_PHASE_E_ACTIVE=1 <경로>/review-harness review --run <run_dir> --real`.
    환경변수나 플래그가 더 붙거나, 다른 명령과 이어 붙였거나, `python -m`으로 실행하면 해당하지 않는다.
  - 그 run이 승인된 리뷰 예산 안에 있다(`envelope.check_run`): 사용자가 승인한 영수증이 있고,
    정책이 승인 뒤 바뀌지 않았고, 만료 전이고, 호출 예산이 남아 있고, run이 리뷰를 기다리는
    상태이고, 기각하거나 보류한 Critical/High 지적이 없어야 한다.
- 예산 승인 명령(`envelope-approve`)은 항상 "ask"다. 자동으로 승인되는 경로는 없다.

## 계획·미해결 장부·완료 게이트 (2026-11-12, `src/codex_harness/plan.py`)

리뷰 루프(아래) 위의 얇은 계층이다. 리뷰 상태 머신은 그대로 재사용한다.

- **계획:** `plan-init --spec`으로 Phase 목표와 Task를 만든다.
  - Task 필드: 의존 관계, 범위 glob, 행위 범주, 수용 조건(필수 테스트, 리뷰 필요 여부).
  - 생성 시 검사: 순환 의존 금지, 범위·행위 범주는 정책의 부분집합.
  - 시작 조건: 선행 Task가 끝나야 시작할 수 있다. 선행 Task의 미해결 항목은 이월 목록으로 기록된다.
- **미해결 장부:** 연결된 리뷰 run의 **모든 라운드** 지적을 최종 상태로 누적한다. 장부에 오르는 항목:
  - DEFER
  - 독립 재검증 없는 수정
  - 수정 기록 없음
  - REJECT된 Critical/High
  - 중단된 리뷰
  - 미실행·실패한 필수 테스트
  - 결정 대기 항목
- **닫는 방법:** 리뷰에서 나온 항목은 **다음 리뷰 라운드로만** 닫힌다. 수동 항목은 근거를 붙여야 닫힌다.
- **Waiver:** 기록은 되지만 진위를 증명할 수 없다(서명 승인 미구현). 그래서 판정은 "조건부 완료"까지만 오른다.
- **완료 게이트(`plan-report`):** `complete` / `conditionally_complete` / `incomplete`. 미해결 항목은 범주별로 보고서에 반드시 나온다.

리뷰 루프 변경:
- 분류에 **DEFER**(유효하지만 범위 밖)를 추가했다. REJECT는 "지적이 틀림"으로만 쓴다.
- 보고서의 미해결 항목과 `succeeded`를 **모든 라운드 누적**으로 계산한다(HB-1·HB-2 해결).

정책 스키마 확장(모두 선택 항목, v1 정책은 해시까지 그대로):
- `expires_at`: SQLite 예약 트랜잭션 안에서 검사하고, Hook도 거부한다.
- `scope.include_globs` / `scope.exclude_globs`: 필수 제외 경로(`.env*`, `data/raw|processed`, `*secret*`, 키 파일)는 끌 수 없다. 심볼릭 링크로 우회할 수 없다.
- `action_classes`: 사전 승인할 수 있는 범주의 허용목록이다. push·삭제·비용·Secret·전역 설정·설치는 넣을 수 없다.
- `approval_mode`: `per_call`(호출마다 승인) 또는 `envelope`(사용자가 승인한 리뷰 예산 안에서 진행)이다.
  `envelope`는 리뷰 전용이고, 파일 목록을 명시해야 하며, 호출 1~4회, 만료 14일 이내로 제한된다.

## 자동 리뷰 루프 (`bin/review-harness`, `src/codex_harness/orchestrator.py`)

사람이 리뷰 결과를 복사해 전달하지 않아도 되도록, Claude가 다음 명령만으로
루프를 돈다(절차 전문은 `skill/SKILL.md`).

```
start(기준선 스냅샷) → [Claude 구현·테스트] → review → triage(ACCEPT/PARTIAL/REJECT/ALTERNATIVE)
  → [Claude 수정·재테스트] → fixed → review … → report
```

- `review`/`next` 출력에 지적 목록이 들어 있어 Claude가 바로 읽는다. 다음 라운드
  리뷰 요청에는 Claude의 분류·근거가 자동으로 포함된다.
- 상태는 `<runs_root>/<run_id>/run.json`(0600)에 남는다. 기본 위치는 이 저장소의
  `var/runs/`(gitignore)이며, 대상 프로젝트 안은 거부한다. 이 파일에는 리뷰 지적과
  분류 근거가 들어간다. 감사 로그(SQLite)는 기존 허용목록 스키마를 그대로 유지한다.
- 무한 반복 방지: 호출·라운드 한도(SQLite), 라운드당 테스트 실패 3회, 수정 후 같은
  Critical/High 반복, 리뷰 도중 중단 감지. 끝난 run(`completed`/`stopped`)은 어떤
  명령도 받지 않는다.
- 실제 호출 전 사전 점검(`check_ready`)을 먼저 하므로, 승인이 없으면 예산을 소모하지
  않고 종료 코드 4로 거절한다.
- `succeeded`는 `completed`일 때만 참이다. 재리뷰 없이 끝난 수정, REJECT한
  Critical/High는 성공으로 보고하지 않는다.

## 독립성

이 저장소는 리뷰 대상 프로젝트를 참조하지 않고, 대상 프로젝트에 아무것도 쓰지 않는다.
어떤 프로젝트가 이 하네스를 쓰려면 그 프로젝트 쪽에서 자기 정책과 (필요하면) 자기 ADR로
따로 결정해야 한다(ADR-013 참고).

## 핵심 설계 원칙

1. **호출 전 한도 검사, SQLite 기반 원자적 예약** — `submit_review()`는
   `HarnessState.reserve_call()`을 거치는데, 이는 내부적으로
   `SqliteBudgetStore.reserve_call()`이 단일 트랜잭션(`BEGIN IMMEDIATE`)
   안에서 "감사 기록 일치 확인 → 호출 한도 확인 → 라운드 한도 확인 →
   예약 기록 INSERT → 카운터 UPDATE"를 전부 처리한다. 통과하지 못하면
   Codex 클라이언트 자체가 호출되지 않는다.
   - **프로세스 재시작에도 살아남음** — 카운터와 예약 기록이 디스크의
     SQLite 파일에 있으므로, 하네스 프로세스가 재시작돼도 `HarnessState(db_path, policy)`를
     다시 열면 이전 소진 상태를 그대로 복구한다(이번 자체 감사에서 발견된
     "인메모리 카운터 → 재시작으로 리셋" Critical 결함의 직접적인 수정).
   - **스레드/프로세스 동시 실행에도 안전함** — 매 연산이 자기 own 짧은
     연결을 열고 `BEGIN IMMEDIATE`로 즉시 쓰기 락을 잡기 때문에, Python
     객체 수준의 락이 아니라 SQLite 자신의 파일 락으로 직렬화된다.
     (이번 자체 감사에서 200회 중 56회 한도 초과를 재현했던 레이스가,
     이 설계에서는 스레드 30트라이얼·프로세스 30트라이얼 모두 0건.)
2. **예약은 결과와 무관하게 절대 환불되지 않음** — 성공/모델불일치/`success=False`/
   클라이언트 예외/프로세스 강제종료(=`resolve_call`이 끝내 호출되지 않음) 전부
   동일하게 "이미 소모됨"으로 취급한다. "고아 예약 자동 회수" 같은 기능은
   의도적으로 넣지 않았다 — 그런 기능 자체가 이 모듈이 막으려는 모호성을
   다시 불러들이기 때문이다.
3. **감사 기록과 카운터가 불일치하면 즉시 거부(Fail-closed)** — 매 예약 시도마다
   `calls_reserved` 카운터 값과 `call_reservations` 테이블의 실제 행 수를
   대조한다. 누군가 DB를 직접 건드려 둘이 어긋나면, 그 시점부터 모든 예약
   시도가 `AuditConsistencyError`로 거부된다(자동 복구 시도 없음).
4. **정책 변조 탐지** — `ApprovalPolicy.content_hash()`가 승인된 모든 필드의
   해시를 계산하고, `SqliteBudgetStore`는 같은 `policy_id`가 다른 해시로
   다시 나타나면 `PolicyTamperedError`로 거부한다 — 변경된 정책은 새
   `policy_id`를 받아야 하며, 기존 ID를 재사용해 몰래 한도를 바꿀 수 없다.
5. **허용목록 기준 격리 + 자기검증 Workspace** — `workspace.py`는
   `allowed_relative_paths`에 있는 파일만 복사하고, 그 결과를
   `IsolatedWorkspace`(자기 자신을 `__post_init__`에서 검증하는 타입)로
   감싼다. `submit_review()`는 bare `str`/`Path`를 받지 않고 오직
   `IsolatedWorkspace`만 받으므로, 원본 `project_root`를 직접(또는 그
   조상 디렉터리를) 리뷰 워크스페이스로 넘기는 경로 자체가 타입 수준에서
   막힌다 — 생성 시점과 매 사용 시점(`.verify()` 재호출) 양쪽에서 확인한다.
6. **감사 로그는 최소 운영 정보만(허용목록 스키마)** — `audit.py`가
   이벤트별로 허용 필드와 값 종류(식별자 토큰, 0 이상 정수, bool, 예외
   클래스명, 범주형 `failure_kind`, 모델 ID)를 고정하고, 알 수 없는
   이벤트·허용목록 밖 필드·종류가 맞지 않는 값은 `AuditSchemaError`로
   **기록 자체를 거부**한다(아무 행도 쓰지 않음). diff/context, 파일 경로,
   Codex 출력, `ReviewResponse.error`, 예외 메시지(`str(exc)`), 명령줄 같은
   자유 텍스트는 처음부터 수집하지 않는다. 유일한 예외는 Codex가 보고한
   모델 ID(외부 값)로, 형식이 맞지 않으면 예외 대신 고정 placeholder로
   바꾼다 — 이미 소모된 예약 이후에 감사 기록이 실패하지 않게 하기 위함.
   (Phase D 마무리에서 기존 정규식 기반 `redact.py`를 이 방식으로 대체했다 —
   아래 감사 이력 참고.)
7. **비용 상한은 추정치일 뿐** — Codex CLI(`exec`/`exec review`/`review`/`sandbox`
   전체)에 예산·토큰 상한 플래그가 전혀 없음을 실제 `--help` 출력으로 확인했다.
   그래서 `ApprovalPolicy.budget_is_hard_guarantee`는 항상 `False`여야 하고
   (스키마 검증과 `__post_init__` 양쪽에서 `True`면 거부된다), 실제로
   기술적으로 강제되는 하드 상한은 `max_codex_calls`(호출 횟수)뿐이다.

## 모델 목표

| Role | Model ID | 상태 |
|---|---|---|
| Orchestrator(Claude) | `claude-opus-5-5` | 모델 자체는 공식 문서로 "Active (latest)" 확인됨(2026-10-25). Claude Code의 `--model opus` 별칭이 실제로 이 ID로 해석되는지는 실제 세션 메타데이터로 확인한 적 없음 → `TARGET_UNVERIFIED` |
| Reviewer(Codex) | `gpt-6.1-sol` | **`CLIENT_METADATA_VERIFIED`(2026-11-01).** 첫 실제 호출(E3, codex-cli 0.163.0, ChatGPT 로그인)의 세션 rollout `turn_context`에 `model="gpt-6.1-sol"`, `sandbox_policy.type="read-only"`가 기록됐다. E6(2026-11-12) 실제 호출 2회에서도 같은 값이 기록됐다. 클라이언트 메타데이터일 뿐이고 서버측 실제 라우팅은 여전히 `NOT_VERIFIED`다 |

둘 다 `allow_auto_substitution=False`로 고정 — 실제 응답의 `model_id_used`가
요청한 ID와 다르면 `ModelMismatchError`를 던진다(조용한 대체 없음).

## Skill / Hook 활성화 상태

- **Hook**: PreToolUse·PostToolUse를 **이 저장소의 `.claude/settings.json`에만** 등록했다
  (E2, 2026-11-12 승인). Stop Hook은 등록하지 않았다. 전역 `~/.claude/settings.json`과
  다른 프로젝트 설정은 그대로다. 그래서 다른 프로젝트 세션은 이 Hook의 보호를 받지 못한다.
- **Skill**: `skill/SKILL.md`는 여전히 대기 상태다. 어떤 세션에도 로드되지 않는다. 설치는 별도 승인 대상이다.

## Hook 설계 (Phase D)

`src/codex_harness/hook_support.py`가 핵심 판정 로직이고, `hooks/*.py`는
이를 호출하는 얇은 CLI 래퍼다. stdin/stdout 계약은 Claude Code 공식 문서대로
구현했고, E2 등록 후 실제 세션에서 직접 실행 거부를 확인했다. 직접 `codex` 실행의
"allow" 경로는 Hook 자신의 환경에 `CODEX_HARNESS_PHASE_E_ACTIVE=1`이 있어야 하는데,
이 변수는 어디에도 상시 설정하지 않으므로 직접 실행은 사실상 항상 거부된다.
이 변수를 대입하는 명령과 하네스 `--real` 실행은 "ask"(사용자 확인)로 바뀐다. 예외는 위
"현재 상태"에 적은 `envelope` 자동 허용 조건을 만족하는 `--real` 실행 하나뿐이다.
자세한 위협 모델은 `docs/hook_and_state_threat_model.md` 참고.

## 자체 코드 감사 이력

- **Phase A~C 완료 직후 자체 감사**: Critical 1건(인메모리 카운터, 재시작으로
  리셋), High 4건(정책 리스트 필드의 가변성, 동시성 레이스, 레드액션
  fail-open, 원본 경로를 Workspace로 직접 전달 가능), Medium 4건 발견 →
  전부 수정·회귀 테스트로 고정(36개 → 80개). 수정 중 "다중 프로세스 6개가
  신규 SQLite 파일에 동시에 WAL 모드를 설정하려다 `database is locked`"
  엣지케이스를 추가 발견해 재시도 로직(`storage._open_with_retry`)으로 수정.
- **Phase D 구현 중 발견**: receipt 파일(`storage._write_receipt`)의
  `write_text()`가 원자적이지 않아, 같은 멀티프로세스 스트레스 테스트에서
  간헐적으로(6회 중 1회꼴) `json.JSONDecodeError`(torn write)가 발생 →
  temp 파일 + `os.replace()` 기반 원자적 쓰기(`storage._atomic_write_json`)로
  수정, 40회 반복 재현 테스트로 재발 없음 확인.
- **Phase D 안정성 재검증 중 발견 (근본 원인, Critical)**:
  `redact.py`의 전화번호 정규식(`_PHONE_RE`)이 구분자 없이도 매칭되도록
  너무 느슨하게 작성돼 있어, **무작위 `uuid.uuid4().hex` 문자열(32자 hex)의
  약 3.18%가 우연히 그 안에 포함된 9~11자리 숫자 구간과 매칭돼
  `[REDACTED_PHONE]`으로 치환되는 버그**를 200,000회 실측으로 확인했다.
  `reservation_id`/`request_id`처럼 레드액션 대상이 아닌 내부 식별자가
  감사 로그에 기록되는 과정에서 조용히 손상될 수 있었던 것 — 이전 세션에서
  "원인 불명"으로 남았던 간헐적 테스트 실패의 실제 원인으로 추정된다(해당
  실패의 traceback은 보존되지 않아 100% 확정은 못 함, UNKNOWN으로 기록).
  정규식에 `(?<![A-Za-z0-9])...(?![A-Za-z0-9])` 경계 조건을 추가해 수정 —
  수정 후 동일 200,000회 실측에서 손상 0건, 실제 전화번호 포맷(공백/하이픈
  구분자가 있는 경우)은 그대로 정상 레드액션됨을 확인.
- **Phase D 안정성 재검증 중 발견**: receipt 갱신이 SQLite 커밋과 별도
  트랜잭션이라, 갱신 자체가 실패하면(디스크 가득 등) 그 예외가
  `reserve_call()` 밖으로 전파돼 "이미 커밋된 예약"이 호출자에게 "실패"로
  보일 수 있었던 버그를 수정 — 이제 receipt 갱신 실패는 삼켜지고
  `receipt_update_failed` 감사 이벤트로만 기록되며, 이미 커밋된 예약
  자체는 절대 사라진 것처럼 보이지 않는다.
- **Phase D 마무리 (개인정보 비수집 원칙 점검)**: 감사 로그 기록 지점
  6곳을 전수 점검한 결과, 자유 텍스트가 들어가는 곳은 `success=False`
  응답의 `ReviewResponse.error` 1곳이었고, 이메일·전화번호 정규식은
  "자유 텍스트를 받은 뒤 지운다"는 구조 때문에만 필요했다. 수집하지 않으면
  지울 것도 없으므로 `redact.py`(이메일/전화/시크릿 정규식)를 삭제하고
  허용목록 스키마(`audit.py`)로 대체했다. `response.error`는 범주형
  `failure_kind`로 바꿨다. Hook 판정의 내부 `detail`에 있던 명령줄 발췌
  (`command_excerpt`)와 예외 메시지(`str(exc)[:200]`)도 각각 길이와 예외
  클래스명으로 바꿨다(이 `detail`은 Hook 출력으로 나가지 않지만 같은 원칙
  적용). 위 UUID 손상 버그의 회귀 테스트는 "식별자는 검증만 하고 절대
  재작성하지 않는다" 형태로 `tests/test_audit.py`에 유지된다.
- **Phase D 마무리 재점검 (2026-11-12, `audit_log` 밖 저장 경로)**: 허용목록
  스키마는 `audit_log.detail_json`만 검사하고 있었다. 그런데 `policy_id`는 모든
  상태 DB 행과 receipt 파일에 그대로 저장되면서도 "비어 있지 않은 문자열"인지만
  검사했다 — 이메일이나 문장을 `policy_id`로 쓰면 그대로 저장됐다.
  `call_reservations.status`도 임의 문자열을 받았다. 수정 내용: `policy_id`는
  불투명 토큰(`[A-Za-z0-9_-]{1,64}`)만 허용한다(정책 스키마, `ApprovalPolicy`,
  `SqliteBudgetStore` 세 곳에서 검사). `reservation_id`도 토큰만 허용하고, `status`는
  `succeeded`/`mismatched`/`failed`만 허용한다. 위반하면 아무것도 쓰지 않고 거부한다.
  회귀 테스트는 `tests/test_persisted_identifiers.py`(당시 전체 179개, E5 이후 212개).

## 상태 불일치 시 수동 복구

`StateLossSuspectedError`/`AuditConsistencyError` 발생 시 자동으로 아무것도
리셋하지 않는다. `src/codex_harness/diagnostics.py`(읽기 전용)로 현재 신호를
모두 모은 뒤, `docs/manual_recovery_procedure.md`에 적힌 절차대로 **사람이
직접** 새 `policy_id`로 재구성된 값을 주입한다.

## `RealCodexClient` 동작 요약 (E1)

- 실행: `codex exec -s read-only -m <모델> -C <격리 워크스페이스> --skip-git-repo-check
  --ignore-user-config --ignore-rules --json --output-schema <스키마> -o <결과> -`.
  argv 리스트로 실행하고(셸 없음), 프롬프트(diff·context)는 stdin으로만 넘긴다.
- 자식 프로세스 환경변수는 허용목록(`PATH`, `HOME`, `CODEX_HOME` 등)만 넘긴다.
  `OPENAI_API_KEY` 등은 넘기지 않으므로 기존 ChatGPT 로그인으로만 인증된다.
- 모델 ID·샌드박스 확인: `--json`의 `thread.started`로 thread_id를 얻고,
  `$CODEX_HOME/sessions/**/rollout-*-<thread_id>.jsonl`의 `turn_context`
  (`model`, `sandbox_policy.type`)를 읽는다. 이 필드 이름은 2026-10-18 실제
  세션 파일에서 처음 관찰했고, 첫 실제 호출(E3, codex-cli 0.163.0)에서 그대로
  쓰이는 것을 확인했다. CLI가 업데이트되면 다시 확인이 필요하다.
  - 모델 ID가 없으면 mismatch로 처리한다.
  - 샌드박스가 read-only로 확인되지 않으면 `SandboxStateUnverifiedError`를 낸다.
  - 이 확인에 rollout 파일이 필요해서 `--ephemeral`은 쓰지 않는다. 그 대가로
    리뷰 프롬프트가 Codex 자체 세션 기록(`~/.codex/sessions`)에는 남는다.
    하네스 감사 로그에는 남지 않는다.
- 최종 응답은 `--output-schema`에 맞춰 엄격히 검증한다. 하나라도 어긋나면
  `success=False`로 처리한다(부분 결과를 쓰지 않음).
- 타임아웃이 나면 `CodexTimeoutError`를 낸다. 호출 뒤 워크스페이스에 manifest
  밖 파일이 생겼으면 `ForbiddenPathError`를 낸다. 어느 경우든 예약은 환불하지
  않는다.
- 하네스가 `subprocess`로 실행하는 호출은 Claude Code의 Bash 도구 호출이 아니어서
  Hook이 보지 못한다. 이 경로의 한도는 `storage.py`가 강제한다.

## 다음 단계

E1~E6 경과와 실측값은 [`docs/phase_e_plan.md`](docs/phase_e_plan.md)에 있다.
실전 프로젝트 적용 전 쟁점(ADR-013, 전역 허용 규칙, 승인 방식, `data-intelligence-platform`
시범 적용 계획, 실제 규모의 위험)은 [`docs/production_readiness.md`](docs/production_readiness.md)에 있다.

## 아직 하지 않은 것

- `CODEX_HARNESS_PHASE_E_ACTIVE=1` 상시 설정(하지 않는 것이 설계다. 승인된 명령 하나에만 붙인다)
- 전역 Hook, 다른 프로젝트 Hook 등록
- Subagent 역할 분리(test-runner/review-analyzer)
- Skill 실제 활성화
- 다른 프로젝트의 ADR 효력 변경(하네스를 쓸지는 각 프로젝트가 따로 결정한다)
