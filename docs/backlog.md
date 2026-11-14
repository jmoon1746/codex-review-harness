# 하네스 개선 과제 (Pilot 001에서 발견, 2026-11-12)

`data-intelligence-platform` 시범 적용(Pilot 001, run `e149c2d655104e9e`) 중 실제로 드러난 문제다.
아직 코드를 고치지 않았다. 각 항목은 별도 작업으로 진행한다.

## HB-1 (High) 최종 보고서가 이전 라운드의 미해결 항목을 누락한다 — ✅ 해결(2026-11-12, `finding_dispositions`, `tests/test_review_ledger.py`)

- **현상:** `orchestrator.build_report()`의 `unresolved_blocking`은 **마지막 라운드**의 Critical/High만 본다.
  - Pilot 001에서 1라운드에 보류한 A1(R1-F3, Medium)은 보고서 어디에도 미해결로 나오지 않았다.
  - 1라운드에 REJECT한 High(R1-F2)가 2라운드에서 다시 지적되지 않았다면, 보고서는 미해결 High 0건을 냈을 것이다.
  - `completed`(clean)로 끝나면 `succeeded=true`가 될 수도 있었다.
- **영향:** 사람이 최종 보고서만 보고 미해결 문제를 놓칠 수 있다. 이번 Pilot에서는 Claude가 run.json을
  직접 대조해 보완했다.
- **개선안:**
  - 모든 라운드의 지적을 마지막 처리 상태 기준으로 집계해 "미해결"(REJECT·보류, 재리뷰 없는 수정)을 심각도별로 모두 표시한다.
  - 어느 라운드에서든 사용자 확인 없이 REJECT된 Critical/High가 있으면 `succeeded=false`로 한다.
  - 회귀 테스트: 1라운드 High REJECT + 2라운드 clean인 경우 성공으로 보고하지 않아야 한다.

## HB-2 (Medium) "유효하지만 범위 밖이라 보류" 분류가 없다 — ✅ 해결(2026-11-12, DEFER 추가)

- **현상:** 분류는 ACCEPT/PARTIAL/REJECT/ALTERNATIVE뿐이다. G1처럼 맞는 지적이지만 승인 범위 밖이라 보류한
  것도 REJECT로 기록해야 했다.
- **영향:** 통계상 오탐처럼 보인다. 경험기술서나 ADR-012 재검토 지표가 왜곡될 수 있다.
- **개선안:**
  - `DEFER` 분류를 추가한다. 근거와 "누가 결정해야 하는지"를 필수로 받는다.
  - 미해결로 집계하고(HB-1), 비행동(non-actionable)으로 처리한다.
  - REJECT는 "지적이 틀렸다"는 뜻으로만 쓴다.

## HB-3 (Medium) Claude가 쓴 리뷰 컨텍스트 요약이 사양을 왜곡할 수 있다

- **현상:** Pilot 001 context는 data-dictionary 규칙을 "Sentinel → NULL"로만 요약했다. 원문은
  "문자열이 아니면 NULL"이다. 그래서 Codex가 SSOT 규칙을 "근거 없음"으로 판단했다(R1-F3).
- **개선안:**
  - 사양 근거는 요약하지 않고 원문 발췌를 허용목록의 읽기 전용 문맥 파일로 넘긴다.
  - 또는 context에 출처 경로와 원문 인용을 의무화한다.

## HB-4 (Medium) 같은 문제의 반복 지적이 연결되지 않는다

- **현상:** R2-F1은 R1-F2와 같은 문제였지만 지문(fingerprint)이 달라 연결되지 않았다.
  no-progress 감지는 "ACCEPT 후 반복"만 본다.
- **개선안:**
  - 보고서에 "이전 라운드 REJECT/DEFER 항목의 재지적"을 표시한다.
  - 연결 기준은 파일+심각도+사람의 수동 연결 필드다.

## HB-5 (Low) 호출당 사용량 예측이 크게 빗나갔다

- **현상:** 사전 추정은 8만~11만 토큰이었는데, 실측은 1차 200,773, 2차 119,236이었다.
  Codex가 워크스페이스 파일을 직접 읽는 양을 반영하지 않았다.
- **개선안:**
  - run.json의 실측 사용량을 누적해 다음 정책 승인 요청 때 근거로 보여준다.
  - 호출 전에 워크스페이스 크기 기반 추정치를 표시한다.

## HB-6 (Low) 호출 전 민감정보 검사가 하네스 밖 임시 스크립트다

- **현상:** Pilot 001의 호출 전 검사는 임시 스크립트로 했다. 오탐(`+@mock.patch`)도 사람이 판정했다.
- **개선안:** `review --real`의 사전 점검(preflight)에 허용목록 파일·diff·context 패턴 검사를 넣는다.
  발견 시 기본은 중단하고, 오탐 예외 목록을 둔다(`docs/production_readiness.md` §7-3과 같은 항목).

## HB-7 (Low) Hook 오탐이 커밋 메시지를 막는다

- **현상:** 명령줄에 단독 단어 "Codex"가 있으면 거부된다. 예: `git commit -m "... Codex ..."`.
- **현재 회피:** 메시지를 파일로 넘긴다(`git commit -F`).
- **개선안:** `docs/production_readiness.md` §7-6의 선택지(실행 파일 위치만 검사) 검토.

## HB-8 (Medium) 계획 계층이 '상태 관리 + 완료 게이트'까지만 있고 연속 실행을 돕지 않는다 (2026-11-12, DIP Phase 5b) — ✅ 1·2 해결(2026-11-12): `awaiting_review`, 닫힌 Task 및 하위 리뷰 정책 run 연결, `plan-next`, `plan-approvals`, envelope 승인. Stop Hook 연속 실행은 미착수

- **현재 기능:**
  - DAG 검증, 정책 범위 검사, 의존성이 끝나야 `task-start`.
  - 테스트·리뷰 결과 기록, 미해결 원장, 완료 게이트(complete / conditionally_complete / incomplete).
- **없는 기능:**
  - 다음에 실행 가능한 Task 계산.
  - 승인이 필요해 막힌 Task와 그 이유 분류.
  - 승인 요청 묶음 생성.
  - 실행 주체(Claude)를 깨우는 기능. 이건 Claude Code 턴 구조 밖이라 하네스 범위가 아니다.
- **최소 구현안(미착수):**
  1. `plan-next`: 의존성 완료 + 정책 `action_classes`·만료·범위 안인 `pending` Task 목록. 막힌 Task는 사유(`dependency` / `approval:<class>` / `decision:<item>` / `policy_expired`)와 함께 반환한다. 읽기 전용.
  2. `plan-approvals`: 열린 `review_missing`·`decision_needed`를 승인 요청 하나로 묶는다. Codex 호출은 여전히 호출마다 승인한다.
  3. Task 상태 `blocked`(사유 기록) 추가. 완료 게이트 규칙은 그대로 둔다.
- 범위 밖: 자동 Codex 호출, 승인 대리, 스케줄러.
- **관련 실측(DIP 리뷰 A, 2026-11-12):** `done_with_open_items` 상태의 Task에는 `task-attach-run`이 거부된다("runs attach only while in progress").
  - 리뷰가 Task 종료 뒤에 오는 흐름(구현 → 종료 → 승인 대기 → 리뷰)에서는 리뷰 결과를 원장에 연결할 수 없다.
  - 최소안: 열린 `review_missing`이 있는 Task에 한해 run 연결과 재개(`reopen`)를 허용한다. 지문 동기화 규칙은 그대로 둔다.
