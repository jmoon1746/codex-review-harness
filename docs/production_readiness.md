# 실전 적용 준비 검토 (E6 이후)

- **작성:** 2026-11-12, E6 성공 직후. 실제 Codex 호출 없이, 다른 프로젝트는 읽기만 해서 작성했다.
- **목적:** 하네스를 실제 개발 프로젝트(첫 후보 `data-intelligence-platform`)에 적용하기 전에
  결정해야 할 것을 정리한다. 이 문서는 어떤 정책도 바꾸지 않는다.

## 1. 미커밋 변경 분류와 커밋 제안

마지막 커밋은 `e2765dc`(E1~E3)다. 그 뒤의 변경은 전부 미커밋이다.

| 구분 | 파일 | 내용 |
|---|---|---|
| **이번 대화 이전부터 있던 변경** | `README.md`(1줄), `docs/phase_e_plan.md`(2줄) | E3 완료 상태 반영, A6 완료 표시. 이후 수정과 같은 방향이라 그대로 흡수해도 된다 |
| Phase D 재점검 | `src/codex_harness/audit.py`, `policy.py`, `storage.py`, `tests/test_persisted_identifiers.py` | `policy_id`, `reservation_id`, 예약 `status`를 토큰·범주값으로 제한 |
| E2 Hook | `.claude/settings.json`, `hooks/pre_tool_use_codex_guard.py`, `hooks/post_tool_use_codex_check.py`, `hooks/README.md`, `src/codex_harness/hook_support.py` | 이 저장소에만 등록. `--real`과 환경변수 대입에 "ask" 분기 추가 |
| E5 루프 | `src/codex_harness/orchestrator.py`, `cli.py`, `bin/review-harness`, `exceptions.py`(`RunStateError`), `codex_client.py`(`check_ready`), `tests/test_review_loop.py`, `skill/SKILL.md`, `.gitignore`(`var/`) | 자동 리뷰 루프 |
| 문서(E6 결과 포함) | `README.md`, `CLAUDE.md`, `docs/phase_e_plan.md`, `docs/hook_and_state_threat_model.md`, `docs/production_readiness.md` | 상태·실측값·위험 |

**커밋하지 않는 것:** `var/`(gitignore), E6 실행 산출물(Git 저장소 밖 scratchpad에 있어 저장소와 무관).

**제안(승인 시에만 실행):** 위 표 순서대로 4개 커밋
`fix: restrict persisted identifiers to opaque tokens` →
`feat: register project hooks with per-call approval prompt (E2)` →
`feat: add automated review loop orchestrator and CLI (E5)` →
`docs: record E6 real integration result and production readiness review`.
`codex_client.py`(docstring과 `check_ready`)처럼 여러 단계가 섞인 파일은 E5 커밋에 넣는다.
이전부터 있던 README·계획 문서 변경은 문서 커밋에 흡수한다.

## 2. 문서와 E6 결과의 일치 여부 (정리 완료)

다음 문서의 오래된 상태 문구("E6 승인 대기", "Hook 미등록", "어디에도 설정하지 않음")를
E6 실측에 맞게 고쳤다:

- `README.md`
- `CLAUDE.md`(Approval Required)
- `docs/phase_e_plan.md`(위험 항목)
- `hook_support.py`, `codex_client.py`의 docstring(동작 변경 없음)

실측값은 `docs/phase_e_plan.md` E6 절에만 두고, 나머지 문서는 그곳을 가리킨다.

## 3. ADR-013을 Accepted로 바꾸기 전 쟁점

ADR-013 자체의 Follow-up 조건("Phase E 통과 전에는 Accepted 금지")은 E3·E6으로 충족됐다.
그러나 아래 쟁점이 남아 있다.

1. **문서와 구현이 다르다.** ADR-013의 결정문은 "Envelope 승인 1회로 한도 내 호출을 대화형
   승인 없이 수행"이다. 실제 구현은 E2 이후 `--real`마다 Hook이 사용자 확인을 요구한다(매 호출
   승인). 지금 그대로 Accepted로 바꾸면 구현되지 않은 방식을 승인하는 셈이 된다. 결정문을
   "기본은 매 호출 승인, 일괄 승인은 프로젝트별 별도 결정 시에만" 형태로 고쳐야 한다(§5).
2. **Envelope가 정말 사용자 승인인지 증명할 수 없다.** 정책 JSON의 `approved_by`·`approved_at`은
   그냥 문자열이다. Claude도 파일을 만들 수 있으므로, Claude가 스스로 정책을 작성하고 그
   한도까지 호출하는 경로가 기술적으로 막혀 있지 않다. 지금은 매 호출 확인 창이 이 공백을
   메우고 있다. 일괄 승인으로 가려면 정책 등록 자체를 사용자 확인 대상으로 만들어야 한다.
   예: 정책 디렉터리 쓰기에 Hook "ask"를 걸거나, 사용자가 직접 실행하는 등록 명령을 둔다.
3. **Hook 적용 범위:** Hook이 등록된 세션만 보호한다. 전역 허용 규칙(§4)이 남아 있으면 다른
   프로젝트에서는 직접 호출이 프롬프트 없이 가능하다.
4. **"ask" 확인 창이 실제로 뜨는지 이 세션에서 직접 보지 못했다.** Hook 스크립트가 "ask"를
   출력하는 것은 테스트로 확인했다. 그러나 E6 두 호출에서 사용자 화면에 확인 창이 떴는지는
   Claude 쪽에서 관찰할 수 없었다(`NOT_VERIFIED`). 같은 명령에 맞는 전역 allow 규칙이 있을 때
   "ask"가 우선하는지도 확인이 필요하다. **매 호출 승인을 Hook에 맡기려면 사용자 확인이 필요하다.**
5. **우회 경로:** 전역 `Bash(python3 -c ' *)`, `Bash(python3 -)`, `Bash(python3)` 허용 규칙이
   있으면 Python 하위 프로세스로 직접 호출하는 경로를 Hook이 보지 못한다. 이 경로의 최종
   방어선은 `RealCodexClient` 게이트가 아니다(직접 호출은 하네스를 거치지 않으므로). 남는 것은
   CLAUDE.md 규칙뿐이다.
6. **읽기 격리는 확인되지 않았다.** `-s read-only`가 워크스페이스 밖 파일 읽기를 막는지는
   검증하지 않았다(§7-2).
7. **데이터 보존:** 리뷰 프롬프트(diff·컨텍스트)가 Codex 세션 기록(`~/.codex/sessions`)과
   `run.json`에 남는다. 보존 기간과 삭제 절차를 정한 적이 없다.
8. **서버측 모델 라우팅**은 여전히 `NOT_VERIFIED`다(클라이언트 메타데이터만 일치).

## 4. 전역 Codex 직접 실행 허용 규칙

`~/.claude/settings.local.json`의 `permissions.allow`(읽기만 함, 미변경):

| 규칙 | 위험 | 제안 |
|---|---|---|
| `Bash(codex exec *)` | 실제 모델 호출(플랜 사용량). 프롬프트 없이 실행됨 | **제거** |
| `Bash(codex review *)` | 실제 모델 호출 | **제거** |
| `Bash(codex sandbox *)` | 샌드박스 안에서 임의 명령 실행 | 제거 |
| `Bash(codex login *)` | 인증 상태 변경(로그아웃, API 키 로그인 전환) 가능 | 제거(필요할 때마다 확인) |
| `Bash(codex features *)` | 기능 플래그 변경(설정 변경) 가능 | 제거 |
| `Bash(codex doctor *)` | 진단(읽기 위주) | 유지 가능 |
| `Bash(codex --version)`, `Bash(codex --help)` | 모델 호출 없음 | 유지 |
| `Bash(python3)`, `Bash(python3 -)`, `Bash(python3 -c ' *)` | 임의 코드 실행 → Hook 우회 가능 | 제거 검토(영향 범위가 넓으므로 별도 결정) |

**제거했을 때의 영향:**

- **이 저장소:** 변화 없음. Hook이 직접 실행을 먼저 거부한다.
- **`data-intelligence-platform` 등 Hook이 없는 프로젝트:** 직접 `codex exec`를 실행할 때마다
  Claude Code 기본 확인 창이 뜬다. 이것은 그 프로젝트 ADR-012의 "매 호출 승인"과 정확히 같은
  동작이다. 지금은 규칙 때문에 확인 없이 실행될 수 있으므로, 제거하면 오히려 정책에 맞게 된다.
- **불편한 점:** `codex login status` 같은 점검 명령도 확인 창이 뜬다.

**안전한 변경 방법(전역 설정 변경 — 별도 승인 후 사용자 또는 Claude가 실행):**

1. 백업: `cp ~/.claude/settings.local.json ~/.claude/settings.local.json.bak-20261112`
2. JSON을 파싱해 위 규칙 문자열만 정확히 빼는 스크립트로 수정한다(sed 같은 문자열 치환 금지).
3. 검증: `python3 -m json.tool ~/.claude/settings.local.json`이 통과하는지, 제거 대상이 남지
   않았는지 확인한다.
4. Claude Code를 새로 시작하고 `/permissions`로 규칙이 반영됐는지 확인한다.
5. 되돌리기: 백업 파일을 그대로 복사한다.

**단계적 강화(선택):** 대상 프로젝트가 하네스로 완전히 옮긴 뒤에는 allow 제거에 그치지 않고
`deny`에 `Bash(codex exec *)`, `Bash(codex review *)`를 추가해 직접 실행을 원천 차단할 수 있다.
지금 바로 하면 `data-intelligence-platform`의 기존 수동 절차(ADR-012 Step 2를 직접 실행)가
막히므로 시범 적용 이후로 미룬다.

## 5. 매 호출 승인 vs 한도 기반 일괄 사전 승인

| 기준 | 매 호출 승인(현재 구현) | 한도 기반 일괄 사전 승인(ADR-013 원안) |
|---|---|---|
| 사용자 개입 | 리뷰마다 확인 창 1번 | 작업 시작 시 정책 1번 |
| 사람 손 전달 | 없음(결과는 하네스가 전달) | 없음 |
| 상황 인지 | 매 호출 직전에 무엇이 나가는지 판단 가능 | 시작 시점에 미래를 추상적으로 승인 |
| 최악의 사용량 | 사용자가 누른 횟수만큼 | `max_codex_calls` × 1회 비용(E6 실측 1회 입력 7~8만 토큰) |
| 잘못된 정책의 영향 | 확인 창에서 걸러질 기회가 있음 | 한도까지 그대로 소진 |
| 정책 위조(§3-2) | 확인 창이 막음 | 별도 장치가 없으면 막지 못함 |
| ADR-012 호환 | 그대로 호환 | 대상 프로젝트의 별도 결정(ADR) 필요 |
| 구현 상태 | 완료(Hook "ask" + 명령별 환경변수) | **미구현.** 정책에 승인 모드 필드를 추가하고, 그 모드에서 Hook이 "ask" 대신 허용하는 분기와 정책 등록 보호(§3-2)가 필요 |
| 무인 실행 | 불가(확인 창 대기) | 가능 |

**권장:** 시범 적용은 매 호출 승인으로 한다. ADR-012가 정한 "첫 3회 실제 리뷰 후 재검토"
결과를 보고 일괄 승인을 검토한다. 그때도 정책은 작업 단위로 만든다(`max_codex_calls` 2~3).
그러면 사실상 "작업 1건 승인 = 리뷰 루프 1회 자동"이 된다.

## 6. `data-intelligence-platform` 시범 적용 계획

### 6-1. ADR-012·CLAUDE.md와 하네스의 차이 (읽기만 해서 확인, 2026-11-12)

| 항목 | data-intelligence-platform | 하네스 | 판단 |
|---|---|---|---|
| 리뷰 모델 | `gpt-6.1-sol`(2026-11-01 변경) | `gpt-6.1-sol` 고정 | 일치. 단, **그쪽 변경은 미커밋이고 ADR-012 파일 자체가 Git 미추적** 상태 |
| Claude 모델 | 워크플로 절은 `claude-opus-5-5`, Model Usage Policy 절은 "Claude Pro, Opus 5(`claude-opus-5`)" | 오케스트레이터 `claude-opus-5-5` | 그쪽 문서 안에서 서로 다름. 실제 계정은 Max 구독 |
| 승인 | 실제 호출 매번 승인 | 매 호출 "ask"(일괄 모드 미구현) | 호환 |
| 라운드 | 기본 1회, 최대 3라운드 | 정책별(`max_review_rounds`) | 정책을 3 이하로 두면 호환 |
| 전달 범위 | 허용목록 기준 격리 디렉터리(변경 코드, 관련 테스트, 최소 설계 문맥) | 정책 허용목록을 자동 복사 | 같은 원칙. 수동 구성이 자동화됨(ADR-012 재검토 시점 3번 항목에 해당) |
| 금지 전달 | `.env` 실제 값, 자격증명, `data/raw`·`data/processed` 원본 데이터 | 허용목록 밖은 복사 안 함. **내용 검사는 없음** | 허용목록 작성 시 사람이 확인해야 함 |
| 분류 | ACCEPT/PARTIAL/REJECT/ALTERNATIVE | 같음 | 일치 |
| Step 5 사용자 승인 후 커밋 | 있음 | 하네스는 커밋하지 않음 | 호환 |
| `read-only` 이해 | "전달된 디렉터리 안 파일 읽기는 허용" | 같은 서술 | 둘 다 **디렉터리 밖 읽기 가능성**을 다루지 않음(§7-2) |
| Hook | `.claude/` 없음 | 이 저장소에만 등록 | 그쪽 세션은 전역 허용 규칙에 노출됨 |

### 6-2. 단계

| 단계 | 내용 | 실제 호출 | 필요한 승인 |
|---|---|---|---|
| P0 | 그쪽 저장소의 미커밋 ADR-012·CLAUDE.md 변경 정리(커밋 여부는 그 저장소 결정) | 없음 | 그 프로젝트 변경 |
| P1 | 그쪽 CLAUDE.md "Codex 독립 리뷰 워크플로"에 "Step 2는 `bin/review-harness`로 수행할 수 있다(매 호출 승인 유지)" 시범 문구 추가 | 없음 | 다른 프로젝트 변경 |
| P2 | §4 전역 허용 규칙 제거 | 없음 | 전역 설정 변경 |
| P3 | 그쪽 `.claude/settings.json`에 PreToolUse Hook 등록 여부 결정(§7-6의 오탐 때문에 선택 사항) | 없음 | 다른 프로젝트 변경 |
| P4 | 시범 작업 1건 선정. 변경 파일 2~5개, 비밀값 없는 코드·테스트로 한정하고, 허용목록은 사람이 직접 확인한다. 정책·state DB·runs 루트는 **Git 저장소 밖**에 둔다(예: `~/.codex-review-harness/pilot/`). `max_codex_calls`·`max_review_rounds`는 각 3 이하 | 없음 | 정책 Envelope 승인 |
| P5 | 구현 전에 `start` → 구현·테스트 → `review --real`(호출마다 승인) → triage → fixed → … → `report` | 작업당 1~3회 | 매 호출 승인 |
| P6 | 3라운드 실측(결함 발견 수, 오탐, 시간, 토큰, 사람 개입 횟수)으로 ADR-012 "재검토 시점"을 채운다. 그 결과로 §5 일괄 승인과 ADR-013 상태를 결정한다 | 없음 | ADR 변경 |

- **성공 기준:** 리뷰 결과를 사람이 전달하지 않고, 원본 저장소에 하네스가 쓴 파일이 없고, 감사
  로그가 허용목록 필드만 담고, 보고서의 `succeeded`가 실제와 일치한다.
- **중단 기준:** 모델 불일치, 샌드박스 미확인, 허용목록에 비밀값이 섞인 정황, 예상 밖 호출.

## 7. 실제 규모에서의 위험

### 7-1. 컨텍스트와 사용량

- E6에서 25줄 파일 2개에 입력 7~8만 토큰(대부분 캐시)이 들었다. Codex 기본 지시문이 고정
  비용이라, 실제 프로젝트에서는 여기에 diff와 파일 읽기가 더해진다.
- diff는 20만 자에서 잘린다(표시 남김). Codex는 워크스페이스 안 전체 파일을 읽을 수 있으니
  리뷰는 가능하지만, 큰 변경은 작업 단위로 나눠야 한다.
- 호출 타임아웃은 정책값(기본 300초)이다. E6 실측 23~35초였지만 큰 변경에서는 늘어날 수 있다.
- ChatGPT 플랜의 사용량 한도와 남은 양은 로컬에서 볼 수 없다. 한도에 걸리면 호출이 실패하고,
  예약은 환불되지 않는다.

### 7-2. 격리

- 허용목록 밖 파일은 복사되지 않는다. 하지만 `-s read-only`가 워크스페이스 **밖** 읽기를 막는지는
  검증하지 않았다(`NOT_VERIFIED`, 막지 않는다고 가정). 막지 않는다면 Codex가 마음먹을 경우
  `data-intelligence-platform/.env`도 읽을 수 있다. 프롬프트는 워크스페이스만 보라고 지시할 뿐이다.
  - 검증하려면 실제 호출 1회가 필요하다(별도 승인). 예: 워크스페이스 밖 가짜 canary 파일을
    읽으라고 지시해 차단 여부를 본다.
- runs 루트 기본값(`var/runs/`)은 이 Git 저장소 안이다. E6처럼 Git 저장소 밖 경로를
  `--runs-root`로 주는 것을 운영 규칙으로 해야 한다. 기본값 변경은 코드 변경 결정 사항이다.

### 7-3. 개인정보·비밀값

- 하네스는 허용목록 파일의 **내용**을 검사하지 않는다. 코드에 하드코딩된 키나 샘플 데이터 속
  개인정보는 그대로 Codex로 간다. 호출 전 비밀값 패턴 검사(preflight) 추가 여부는 결정 사항이다.
- 리뷰 프롬프트가 남는 곳은 두 군데다: `~/.codex/sessions`의 rollout 파일(Codex가 관리, 하네스
  밖)과 `run.json`(지적 원문, 0600). 보존·삭제 기준이 필요하다.
- 감사 로그(SQLite)는 허용목록 스키마라 자유 텍스트가 없다(E6에서 확인).

### 7-4. 기준선과 허용목록의 경직성

- diff 기준선은 `start` 시점의 스냅샷이다. 구현을 먼저 하고 `start`를 나중에 부르면 diff가 비어
  있다. Git 저장소라면 `HEAD`를 기준선으로 쓰는 선택지가 있다. 다만 정책의 `git=False`와의
  관계(읽기 전용 `git show`가 허용되는지)를 정해야 한다.
- 리뷰할 파일은 `start` 전에 정책 허용목록에 다 있어야 한다. 허용목록 파일이 삭제되거나 이름이
  바뀌면 워크스페이스 생성이 실패해 run이 중단된다. 작업마다 정책을 새로 만드는 운영이 현실적이다.

### 7-5. 실패와 복구

- 모든 실패는 종료 상태(`stopped`)이고 자동 재시도는 없다. 일시적 네트워크 오류도 그 호출을
  소모한다.
- 같은 정책으로 이어가면 남은 예산 안에서 새 run을 시작할 수 있다. 예산이 0이면 새 `policy_id`
  (새 승인)가 필요하다.
- 상태 불일치(`state_inconsistent`)는 `docs/manual_recovery_procedure.md`대로 사람이 복구한다.
- 같은 정책을 쓰는 run 여러 개는 예산을 공유한다. 동시 작업은 정책을 분리하는 편이 낫다.

### 7-6. Hook 오탐

- Hook은 단독 단어 `codex`가 들어간 명령을 모두 Codex 관련으로 보고 거부한다(의도된 fail-closed).
  예: `grep -n codex`, `git commit -m "... Codex 리뷰 반영"`.
- `data-intelligence-platform` 문서와 커밋 메시지에는 이 단어가 자주 나오므로, 그쪽에 Hook을
  등록하면 일상 명령이 자주 막힌다.
- 선택지:
  - (a) 시범 기간에는 그쪽에 Hook을 등록하지 않고, 전역 allow 제거(§4)로 확인 창에 맡긴다.
  - (b) 명령 맨 앞 실행 파일 위치만 검사하도록 Hook 판정을 좁힌다(코드 변경, 우회 표면이 늘어남).
