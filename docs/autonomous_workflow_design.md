# 자율 개발 워크플로 설계 분석 (2026-11-12, 설계만 — 구현 없음)

목표 흐름: 사용자가 목표와 범위를 **한 번** 정한다 → Claude가 계획 → 승인 범위에서 구현·테스트 → Codex 독립 검토 → Claude 수정·재검증 → 단계 완료 조건 확인 → 중요한 결정만 사용자에게 → 최종 보고.

전제:
- 무제한 권한, 승인 우회, 자격증명 접근 확대는 해결책에서 뺀다.
- 이미 있는 기능은 다시 만들지 않고 확장한다.
- data-intelligence-platform(DIP)의 본래 목표(공정 흐름 분석, 수율 저하 원인 후보 분석, 개선 가설 검증)가 작업의 기준이다.

---

## 1. 현재 구현 상태 (재사용 대상)

| 영역 | 이미 있는 것 | 위치 |
|---|---|---|
| 정책 Envelope | `ApprovalPolicy`: 프로젝트 루트, **파일 단위** 허용목록, 모델 고정, 호출·라운드 한도, 금지 권한(install/git/deploy/api_key_billing = false), 내용 해시(변조 탐지) | `policy.py` |
| 예산 강제 | SQLite 원자 예약, 환불 없음, 감사 로그(허용목록 스키마), receipt로 상태 손실 탐지 | `storage.py`, `audit.py` |
| 리뷰 루프 | run 단위 상태 머신: start → review → triage(ACCEPT/PARTIAL/REJECT/ALTERNATIVE) → fixed → review … → report. 종료 상태 고정, no-progress·수정 실패 횟수 상한, 리뷰 도중 중단 탐지 | `orchestrator.py`, `cli.py` |
| 실제 호출 게이트 | `RealCodexClient` 이중 게이트(`--real` + 명령별 환경변수), 사전 점검(예약 전 거절), 모델·read-only rollout 검증 | `codex_client.py` |
| Hook | 직접 `codex` 실행 거부, `--real`·환경변수 대입은 "ask"(호출마다 확인 창) | `hook_support.py`, 이 저장소 `.claude/settings.json` |
| 전달 자동화 | Codex 지적은 CLI 출력으로 Claude에게 바로 간다. 다음 라운드에는 Claude 분류·근거가 자동으로 들어간다 | `next_action`, `_review_context` |
| 알려진 결함 | HB-1(이전 라운드 미해결 누락) ~ HB-7 | `docs/backlog.md` |

## 2. 목표와의 차이

| # | 목표 | 현재 | 차이 |
|---|---|---|---|
| 1 | 반복 승인 감소 | 실제 Codex 호출은 **매 호출** 승인(DIP ADR-012 + Hook "ask"). 커밋도 매번 승인(DIP Commit Policy). 로컬 DB 변경·문서 편집·패키지 설치는 "승인 대상인지"가 정해져 있지 않다 | 작업 **종류별** 사전 승인 범주가 없다. 그래서 회색지대는 Claude가 해석하거나 매번 묻는다 |
| 2 | 사전 승인 정책 | 파일 목록, 호출·라운드 한도는 있다 | **만료 시각이 없다.** 파일은 명시 목록만 가능하다(새 파일은 미리 알아야 함). 허용 **행위 범주**(로컬 Migration 등)와 금지 경로(glob)가 없다. Envelope가 리뷰 run 하나에 묶여 있다 |
| 3 | 정책 위조·범위 확대 방지 | 내용 해시로 "같은 ID로 몰래 변경"은 막는다 | **승인했다는 증거가 없다.** `approved_by`는 그냥 문자열이라 Claude가 새 `policy_id`로 정책 파일을 만들면 승인된 것과 구별되지 않는다. 지금은 매 호출 확인 창이 이 공백을 메운다(그 창이 실제로 뜨는지도 아직 미확인 — production_readiness §3-4) |
| 4 | Phase 목표·의존성 | 없음. run은 "고정된 파일 집합의 리뷰 루프 1개"다 | Task 계획(목표, 의존 관계, 완료 조건, 범위)이 없다 |
| 5 | 리뷰↔수정 연계 | 있음(한 run 안에서는 자동) | diff 기준선이 `start` 시점 스냅샷이라 늦게 시작하면 diff가 비고(pilot-002·003에서 실제 발생), 컨텍스트 요약이 사양을 왜곡할 수 있다(HB-3) |
| 6 | 미해결 이월·완료 판정 | run 하나의 보고서만 있다(HB-1로 이전 라운드 누락) | 작업 간 **미해결 장부**와 완료 게이트가 없다. "테스트 미실행"(예: streaming 프로토타입 테스트), "보류된 High"(G1)가 사람이 기억해야 하는 상태다 |
| 7 | 사용자 전달자 제거 | AI 사이(Claude↔Codex)는 해결됐다 | 세션 간 연속성은 문서와 메모리에 의존한다. 최종 보고가 장부에서 자동으로 만들어지지 않는다 |
| 8 | 중요한 결정만 요청 | 결정 분류 기준이 없다 | 결정 범주와 묶음 요청(decision queue)이 없다 |

## 3. Phase 5 승인 요청 분류

Phase 5 종료 보고(2026-11-12)의 요청 항목과, Phase 3~5 진행 중 Claude가 해석으로 처리한 회색지대를 함께 분류했다.

| 요청 | 현재 처리 | 분류 | 근거 |
|---|---|---|---|
| 코드·테스트·문서 작성(DIP) | 자동 | **A. 현 정책으로 자동** | DIP CLAUDE.md가 허용 |
| 읽기 전용 DB 조회(`.env` 사용) | 1회 승인 후 자동 | A(이미 승인됨) | — |
| 로컬 Docker 서비스 추가, 이미지 받기, 추가형 Migration(DDL), 백필 INSERT | "Phase 5까지 진행" 지시로 해석해 진행 | **B. 정책 수정 시 사전 승인** | 회색지대였다. Envelope에 "로컬 개발 DB의 추가형 Migration·백필 허용, 삭제·TRUNCATE·DROP 금지"를 명시하면 매번 물을 필요가 없다 |
| 모델 정책 문서 수정(DIP CLAUDE.md·AI_ENGINEERING.md) | auto mode 분류기가 막아 보류 | B | 대상 파일과 행위를 Envelope 범위에 넣으면 된다. 분류기 판정이 예측 불가하다는 점은 별도 위험(§6) |
| Codex 리뷰 실제 호출(pilot-002·003) | 호출마다 승인 | **B** — 단, **DIP ADR-012 개정 + 정책 진위 보장(§4-3)이 먼저** | 호출 수·만료·파일 범위가 정해진 서명된 Envelope 안이면 비용 상한이 정해진다(호출당 7만~20만 토큰 실측, ChatGPT 플랜) |
| 커밋(로컬, push 없음) | 매번 승인 | B — DIP Commit Policy 개정 필요 | 작업 브랜치의 로컬 커밋만 사전 승인하고, main 병합·push는 개별 승인으로 둔다 |
| ADR-011 D-1(Synthetic 수율 영향 계층 여부) | 질문 | **C. 개별 승인** | 데이터 의미·분석 결론을 바꾸는 설계 결정 |
| ADR-011 D-2(`confluent-kafka` 설치) | 질문 | C(공급망) | 패키지마다 판단해야 한다. 미리 고정 버전의 허용목록을 승인하는 방식은 가능(B로 이동 가능) |
| ADR-011·013 Accepted 전환 | 질문 | C | 거버넌스. Phase 종료 시 묶어서 요청 |
| Claude Provider 실행(유료 API, 키 필요) | 질문 | **C** | 외부 비용 + 자격증명. 키 발급 자체가 사용자 행위다 |
| A1 `failureType` 규칙 | 질문 | C | 데이터 의미(SSOT) 결정 |
| Grafana 관리자 비밀번호 | 질문 | C | Secret 변경 |
| 전역 Codex 허용 규칙 정리 | 질문 | C(1회) | 전역 설정 |
| Codex 리뷰 결과의 분류·수정·재테스트 | 자동 | A | 이미 구현됨 |

요약하면 이렇다.
- C(개별 승인)는 설계·데이터 의미 결정, 비용·자격증명, Secret, 전역 설정, 공급망이다.
- B로 옮길 수 있는 것 가운데 반복 빈도가 가장 높은 것은 **Codex 호출**과 **로컬 커밋**이다.

## 4. 최소 변경 개선안 (기존 모듈 확장)

### 4-1. Envelope v2 — `ApprovalPolicy` 확장(새 시스템을 만들지 않음)

기존 불변식(network restricted, read-only, 모델 고정, 금지 권한 false)은 그대로 두고 필드를 더한다.

- `expires_at`: 만료 후에는 모든 예약을 거부한다(SQLite 예약 트랜잭션 안에서 검사).
- `scope.include_globs` / `scope.exclude_globs`: 명시 목록 대신 glob. exclude는 항상 우선한다. 기본 exclude는 `.env*`, `data/raw/**`, `data/processed/**`, `**/*secret*`.
  - 리뷰 워크스페이스는 기존처럼 **실제로 있는 파일**만 복사한다.
- `action_classes`: 사전 승인할 행위 범주.
  - 예: `code_edit`, `test_run`, `docs_edit`, `local_db_additive_migration`, `local_commit_feature_branch`, `codex_review`.
  - 금지 범주(삭제, push, Secret, 외부 비용, 전역 설정)는 **값으로 넣을 수 없다**(스키마에서 거부).
- `codex_calls_total`: Envelope 전체 호출 상한. 기존 `max_codex_calls`를 그대로 쓴다.
- `approval_mode`: `per_call`(현행, 기본값) | `envelope`. `envelope`은 아래 §4-2·§4-3이 갖춰졌을 때만 허용한다.

### 4-2. 진위 보장 — Claude가 만들 수 없는 승인 증거

목표는 "Claude가 정책 파일을 만들거나 고쳐 승인된 것처럼 처리"하는 것을 **불가능하거나, 적어도 반드시 드러나게** 하는 것이다.

1. **서명된 Envelope**(필수)
   - 사용자는 Envelope JSON을 OpenSSH 서명(`ssh-keygen -Y sign`)으로 서명한다.
   - 하네스는 예약할 때마다 `ssh-keygen -Y verify`로 서명과 내용 해시를 확인한다. OpenSSH 기본 도구라 패키지 설치가 필요 없다.
   - 서명 키는 **사용자 현존을 요구하는 키**로 한다. FIDO2 보안키(`-O verify-required`)나 Secure Enclave/Touch ID 기반 키다. 그러면 Claude가 같은 사용자 권한으로 돌아도 서명할 수 없다.
   - ssh-agent에 무인증 키를 올려 두면 이 보장이 깨진다. 운영 규칙으로 금지한다.
2. **신뢰 기준점 보호**(필수)
   - 같은 사용자 권한의 프로세스는 검증기 공개키(allowed_signers)와 하네스 검증 코드를 바꿀 수 있다.
   - 이것은 프롬프트나 Hook 문자열 검사가 아니라 **OS 수준 경계**로 막는다.
     - Claude Code sandbox를 켠다(`sandbox.enabled`, `allowUnsandboxedCommands: false`).
     - `sandbox.filesystem.denyWrite`와 `permissions.deny`(Edit/Write)에 다음 경로를 넣는다:
       - Envelope 저장소
       - allowed_signers
       - 하네스 `src/codex_harness/{policy,storage,orchestrator,codex_client}.py`
       - `~/.claude/settings*`
     - 하네스 코드 개선이 필요하면 사용자가 일시적으로 푼다. 그 자체가 개별 승인이다.
3. **변조 흔적의 사후 검증**(보조)
   - SQLite 감사 로그에 사용한 Envelope 해시와 서명 지문을 남긴다(허용목록 필드 추가).
   - 사용자가 직접 실행하는 `verify` 명령이 장부·서명·실제 호출 수(Codex 세션 수)를 대조한다.
4. **Hook "ask"는 편의 계층으로 유지한다.** 문자열 기반이라 보장 수단으로 쓰지 않는다(위협 모델 §3).

이 설계의 한계는 문서에 그대로 적는다. 같은 사용자 계정에서 sandbox 밖으로 나가는 경로(사용자가 직접 푼 경우, sandbox가 감싸지 않는 도구)는 막지 못한다. 그런 경우에도 서명 없는 Envelope는 하네스가 거부하고, 감사 장부에 흔적이 남는다.

### 4-3. 호출 승인 전환(B 항목의 핵심)

- `approval_mode=envelope`이고 서명이 유효하며 만료 전이고 예산이 남아 있으면, Hook은 `--real`을 "ask" 대신 통과시킨다. 하네스 게이트는 그대로 동작한다.
- 환경변수 게이트(`CODEX_HARNESS_PHASE_E_ACTIVE`)는 "서명된 Envelope 경로 제공"으로 대체한다. 상시 환경변수는 계속 쓰지 않는다.
- 선행 조건(개별 승인):
  - DIP ADR-012 개정(매 호출 → Envelope 범위 내 사전 승인)
  - 하네스 ADR-013 결정문 수정 후 Accepted

### 4-4. 계획·의존성 계층 — orchestrator 위에 얇게

- `plan.json`: Phase 목표 → Task 목록. Task마다 다음을 둔다:
  - `id`, `depends_on`
  - `scope_globs`(Envelope의 부분집합이어야 함)
  - `acceptance`: 실행할 테스트 명령, 분석 산출물, 통계 기준(예: DiD 구간), 리뷰 필요 여부
  - `status`
- Task 하나는 기존 orchestrator **run 하나 이상**을 쓴다. 상태 머신은 재사용하고, Task는 run id를 가리키기만 한다.
- diff 기준선은 Task 시작 시점의 Git `HEAD`로 잡는다(읽기 전용 `git show`). 이것이 `git=false` 불변식과 충돌하는지는 **결정 필요**(§7).

### 4-5. 미해결 장부와 완료 게이트(HB-1·HB-2 포함)

- `ledger.json`(Envelope 단위): 항목마다 `source`(task/run/finding), `severity`, `kind`, `status`, `waiver`(사용자 결정 기록)를 둔다.
  - `kind`: defect / test_not_run / verification_failed / deferred / decision_needed
  - `status`: open / resolved_verified / resolved_unverified / waived_by_user
- 분류에 `DEFER`를 추가한다(HB-2). REJECT는 "지적이 틀림"으로만 쓴다.
- **완료 게이트:** 다음 중 하나라도 있으면 Phase를 "완료"로 판정하지 않고 "조건부 완료(목록 첨부)"로 보고한다.
  - 미해결 Critical/High
  - 재검증 없는 수정
  - 실행하지 못한 필수 테스트
  - 미결 decision
- 최종 보고는 장부에서 자동으로 생성한다. 사람이 run 보고서를 대조할 필요가 없다(HB-1 해결).

### 4-6. 결정 큐

- 범주 C(§3) 항목은 발생 즉시 장부에 `decision_needed`로 기록한다.
- Claude는 그 결정에 의존하지 않는 Task를 계속 진행한다.
- 의존 Task가 막히거나 Phase가 끝날 때 **한 번에** 묶어서 요청한다.

### 4-7. 리뷰 품질 보완(작은 것)

- 사양 원문 발췌를 읽기 전용 문맥 파일로 넘긴다(HB-3).
- 호출 전 민감정보 검사를 내장한다(HB-6).
- 반복 지적을 연결한다(HB-4).
- 실측 사용량을 누적해 Envelope 승인 화면에 표시한다(HB-5).

## 5. 구현 순서(최소 단위, 각 단계 끝에 검증)

> **진행 상황(2026-11-12):**
> - 1~3단계 구현·테스트 완료: 장부·완료 게이트·DEFER(`plan.py`, `orchestrator.py`), 계획 계층(`plan.py`, CLI `plan-*`·`task-*`·`ledger-*`), Envelope v2 스키마(`policy.py`, `workspace.py`, `storage.py`). 테스트는 245개 통과(신규 33).
> - 4~5단계(서명·sandbox·사전 승인 활성화)는 별도 검토 후 결정한다.
> - `approval_mode`는 `per_call`만 허용한다.

1. 장부 + 완료 게이트 + DEFER(HB-1·2): 위험이 낮고 효과가 크다. 개별 승인과 무관하다.
2. 계획 계층(plan.json, Task ↔ run 연결) + 결정 큐.
3. Envelope v2 스키마(만료·glob·action_classes) — `approval_mode`는 기본 `per_call` 그대로.
4. 서명 검증 + sandbox 경계 설정 — **전역 설정 변경이므로 개별 승인 후**.
5. DIP ADR-012 개정 후 `approval_mode=envelope` 시범 — 작은 Envelope(호출 2~3회, 만료 48시간).

## 6. 위험

| 위험 | 내용 | 대응 |
|---|---|---|
| 같은 사용자 권한의 한계 | 프로세스 격리 없이는 완전한 위조 방지가 불가능하다 | sandbox denyWrite + 사용자 현존 서명 + 사후 검증. 한계를 문서화 |
| sandbox가 기존 작업을 깨뜨림 | Docker 소켓(`docker exec`), `~/.codex/sessions` 쓰기, Codex 네트워크가 막힐 수 있다 | 시범 전에 허용 경로·도메인을 실측으로 확정. 깨지면 sandbox를 끄지 않고 개별 예외로 처리 |
| 사전 승인 남용 | Envelope 안에서 무인 호출이 한도까지 소진될 수 있다 | 작은 한도, 짧은 만료, 장부·감사 대조, 환불 없음(기존) |
| 완료 게이트에 대한 과신 | 장부에 오르지 않은 문제는 게이트를 통과한다 | Codex 리뷰를 필수 수용 조건으로 설정. "테스트 미실행"을 반드시 기록 |
| auto mode 분류기 | 판정을 예측할 수 없다(문서 편집 차단 사례) | Envelope 범위를 permissions allow 규칙으로 명시해 분류기 의존을 줄인다(설정 변경 — 개별 승인) |
| "ask" 창 미확인 | 매 호출 승인의 실효성이 미확인이다 | §4-2 서명 방식이 이를 대체한다. 그 전까지 사용자에게 확인 요청 |
| DIP 목표 이탈 | 하네스 작업이 늘어난다 | 하네스 변경은 §5의 1·2·3만 우선. 나머지 시간은 DIP 분석 Task에 쓴다 |

## 7. 검증 계획

1. **단위 테스트(DB·네트워크 없음):**
   - 만료·glob exclude 우선·금지 action_class 거부
   - 서명 검증(정상, 변조, 다른 키, 만료)
   - 장부 게이트(High 미해결 시 완료 거부, waiver 기록 시 통과)
   - plan 의존성(순환 거부, 선행 미완료 시 시작 거부)
2. **적대적 시험(테스트 환경, 실제 Envelope 아님):** Claude 세션이 다음을 시도하고 모두 실패하는지 기록한다.
   - 정책 파일 생성
   - 기존 Envelope 수정, 만료 연장
   - allowed_signers 교체
   - 하네스 검증 코드 수정
3. **Mock 전체 흐름:** 장난감 프로젝트에서 Phase(Task 3개, 의존 1개, 의도적 High 1개 DEFER)를 끝까지 돌린다. 보고서가 조건부 완료로 나오는지 확인한다.
4. **실전 시범(개별 승인 후):**
   - DIP 분석 Task 하나에 작은 서명 Envelope를 적용한다.
   - 측정 지표:
     - 사용자 승인 요청 수(Phase 5 기준 대비)
     - 사람이 결과를 수동 전달한 횟수(목표 0)
     - 실제 호출 수와 장부·감사의 일치
     - 완료 판정의 정확성

## 8. DIP 목표와의 연결(유지)

계획 계층의 Task는 DIP 분석 질문으로 정의한다.

| Task | 질문 | 수용 조건 |
|---|---|---|
| 공정 흐름 분석 | Lot의 공정 경로별 수율 차이가 있는가 | 이중차분·구간 추정 |
| 수율 저하 원인 후보 | 층화 Pareto 상위 Pattern과 연관된 조건은 무엇인가 | 근거 연결 Candidate, 인과 표현 금지 |
| 개선 가설 검증 | 사전 등록한 가설과 지표가 바뀌는가 | 사전 등록 지표의 변화 |

- 현재 데이터 모델은 Lot당 장비 1대(ADR-010)라 **다단계 공정 흐름이 없다.** "공정 흐름 분석"을 하려면 Lot Route(다단계) 모델이 먼저 필요하다. 이는 데이터 설계 결정(C)이다.
- ADR-011 D-1(Synthetic 수율 영향 계층)과도 묶인다. 개선 가설을 "검증"하려면 원인을 주입한 Synthetic 결과 계층이 있어야 하고, 실제 WM-811K 수율만으로는 인과 검증이 불가능하다.
