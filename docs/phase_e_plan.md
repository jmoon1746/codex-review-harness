# Phase E 계획 — 실제 Codex CLI 연동

- **상태:** E1·E3 완료(2026-11-01), E2(이 저장소 Hook 등록)·E5(자동 리뷰 루프, Mock 검증) 완료(2026-11-12). E6(실제 통합 검증) 성공(2026-11-12, 실제 호출 2회). E4(정책 정리) 미착수 — 쟁점은 `docs/production_readiness.md`.
- **전제:** Phase D 마무리 완료 — 감사 로그 허용목록 스키마(`audit.py`), Hook의
  codex 감지 오탐 수정. 2026-11-12 재점검으로 `policy_id`·예약 `status`도 토큰/범주값만 허용. 테스트 179개 통과.

## 1. 로컬에서 확인한 사실 (모델 호출 없이)

`codex --version`, `codex exec --help`, `codex exec review --help` 출력과
`~/.codex/models_cache.json`(인증 파일 아님)만 읽어 확인했다.

| 항목 | 확인 결과 |
|---|---|
| CLI 버전 | `codex-cli 0.163.0` |
| `codex exec` 주요 옵션 | `-m`, `-s read-only`, `-C <DIR>`, `--skip-git-repo-check`, `--ephemeral`, `--ignore-user-config`, `--ignore-rules`, `--json`(JSONL 이벤트), `--output-schema <FILE>`, `-o <FILE>`, 프롬프트 `-`(stdin) |
| `codex exec review` | **`-s/--sandbox`와 `-C/--cd` 옵션이 없다.** "현재 저장소"(cwd의 Git 저장소)를 리뷰하며 `--uncommitted`/`--base`/`--commit`로 범위를 정한다 |
| 모델 캐시 | `gpt-6.1-sol`, `gpt-5.6-sol` 둘 다 목록에 있음(`fetched_at` 2026-11-01). 클라이언트가 목록에 노출한다는 뜻일 뿐, 실제 서버 라우팅은 여전히 `NOT_VERIFIED` |
| `~/.codex/config.toml` | 없음 — 기본 모델/샌드박스 설정이 로컬에 지정돼 있지 않음 |

### 이 사실이 설계에 주는 영향

1. **`codex exec review`가 아니라 `codex exec`를 쓴다.** `exec review`에는
   샌드박스 지정 옵션이 없어서 read-only를 명령줄로 강제할 수 없다. 또 Git
   저장소를 요구하므로 격리 워크스페이스에 `git init`이 필요해진다. 상위
   `codex exec -s read-only review` 형태로 `-s`가 하위 명령에 전달되는지는
   `NOT_VERIFIED`라서 근거로 삼지 않는다.
2. 현재 Hook(`evaluate_codex_command`)은 `-s read-only`가 없으면 거부하므로,
   `codex exec review ...`는 Hook 단계에서 항상 거부된다. 이건 의도에 맞는
   동작이고, 이 계획의 1번 결정과도 일치한다.
3. 하네스가 Python `subprocess`로 codex를 실행하면 그건 Claude Code의 `Bash`
   도구 호출이 아니므로 **Hook이 보지 못한다.** 하네스 경유 호출의 최종 강제는
   계속 `storage.py`의 원자적 예약이다(위협 모델 §2와 동일한 전제). Hook은
   Claude가 Bash로 codex를 *직접* 실행하는 경로만 막는다.

## 2. 구현 단계

### E1. `RealCodexClient` 구현 — 실제 호출 없음 — ✅ 완료(2026-11-01)

> 구현 결과는 README "`RealCodexClient` 동작 요약"에 있다. 아래 원래 계획과 다른 점은 두 가지다.
> - **`--ephemeral`은 쓰지 않는다.** `--json` stdout 이벤트에는 모델 ID가 없다
>   (`thread.started`, `turn.completed`만 있음). 모델 ID와 샌드박스 상태는 세션
>   rollout 파일의 `turn_context`에서 읽는다. 2026-10-18 실제 세션 파일에서
>   `turn_context.model`과 `turn_context.sandbox_policy.type`을 확인했다.
> - **타임아웃은 `failure_kind`를 늘리지 않았다.** 대신 `CodexTimeoutError`를 내고,
>   감사 로그에는 `client_exception`과 `error_type=CodexTimeoutError`로 남는다.
> - 테스트는 `tests/fake_codex.py`와 `tests/test_real_codex_client.py`로 실제 호출
>   없이 진행했다(전체 171개 통과).

- 실행 형태(셸을 거치지 않는 argv 리스트, `shell=False`):

  ```
  codex exec -s read-only -m <policy.requested_model_id> -C <IsolatedWorkspace>
             --skip-git-repo-check --ephemeral --ignore-user-config --ignore-rules
             --json --output-schema <schema.json> -o <last_message.json> -
  ```

  프롬프트(리뷰 지시 + diff + context)는 stdin으로 넘긴다. 명령줄에 넣지
  않으므로 프로세스 목록에 노출되지 않는다.
- `subprocess.run(..., cwd=workspace, timeout=policy.per_call_timeout_seconds)`.
  타임아웃이 나도 예약은 환불하지 않는다(`failure_kind`에 `timeout` 추가).
- **출력 처리:**
  - `-o` 파일은 `--output-schema`에 맞춰 `Finding` 목록으로 파싱한다. 스키마가
    맞지 않으면 `success=False`로 처리한다.
  - `--json` 이벤트에서는 `model_id_used`, 토큰 사용량, 샌드박스 상태만
    추출한다. 이벤트 안의 정확한 필드명은 **`NOT_VERIFIED`**이며 E3에서
    확정한다. 모델 ID를 찾지 못하면 `None`으로 두고 mismatch로 처리한다
    (fail-closed).
  - 샌드박스 read-only를 확인하지 못하면 `SandboxStateUnverifiedError`를 낸다.
  - stdout/stderr 원문은 감사 로그에 남기지 않는다(`audit.py` 원칙).
- **게이트:** 다음 두 조건이 모두 있어야 동작하고, 아니면 지금처럼
  `RealExecutionDisabledError`를 낸다.
  - 생성자 인자 `enable_real_execution=True`
  - `CODEX_HARNESS_PHASE_E_ACTIVE == "1"`
- **테스트:** 임시 디렉터리에 가짜 `codex` 실행 파일을 두고 `PATH`를 바꿔
  주입한다. 가짜 실행 파일은 `tests/fixtures/codex_json_samples/`의 JSONL을
  내보낸다. argv 구성, 타임아웃, 모델 불일치, 스키마 위반, 샌드박스 미확인을
  전부 실제 호출 없이 검증한다.

### E2. Hook 프로젝트 단위 등록 — ✅ 이 저장소에 완료(2026-11-12)

> 이 저장소 `.claude/settings.json`에 PreToolUse·PostToolUse(matcher `Bash`)만 등록했다.
> 실제 세션에서 `codex --version`이 `sandbox_mode_not_read_only`로 거부되는 것을 확인했다.
> 하네스 Mock 루프는 정상 실행됐다. 하네스 `--real` 실행과 `CODEX_HARNESS_PHASE_E_ACTIVE=`
> 대입은 "ask"로 바뀐다(매 호출 승인). 다른 프로젝트에는 등록하지 않았다(A3 일부 남음).

- **어디에 등록할지가 핵심이다.** Hook은 Claude가 Bash로 codex를 직접 실행할
  수 있는 프로젝트에 등록해야 의미가 있다. 이 저장소에만 등록하면 다른
  프로젝트 세션은 보호받지 못한다.
- 등록 위치는 대상 프로젝트의 `.claude/settings.json`이다. 전역
  `~/.claude/settings.json`은 건드리지 않는다.
- 이 단계에서도 `CODEX_HARNESS_PHASE_E_ACTIVE`를 설정하지 않으면 모든 직접
  codex 실행이 거부된다(deny-only 가드).

### E3. 첫 실제 호출 1회 (`max_codex_calls=1`) — ✅ 완료(2026-11-01)

> **결과**(사용자 승인 후 1회 실행, 이 프로세스에만 `CODEX_HARNESS_PHASE_E_ACTIVE=1` 적용):
>
> | 항목 | 값 |
> |---|---|
> | 성공 여부 | `success=True`, findings 0건(합성 3줄 fixture), 최종 응답은 스키마를 만족 |
> | 모델 | 요청 `gpt-6.1-sol` = rollout `turn_context.model` `gpt-6.1-sol`(일치) |
> | 샌드박스 | `turn_context.sandbox_policy.type` = `read-only`, `approval_policy` = `never` |
> | 세션 메타데이터 | `cli_version` 0.163.0, `originator` `codex_exec`, `model_provider` `openai` |
> | 토큰 | input 48,051(그중 cached 31,616), output 109 |
> | 소요 시간 | 17.3초 |
> | 감사 로그 | `call_attempted` → `response_received` 2건. 허용목록 필드만 기록됨 |
> | 격리 | 호출 뒤 워크스페이스 재검증 통과. 원본 fixture는 변경 없음 |
>
> - **필드명 확정:** E1에서 `NOT_VERIFIED`로 두었던 `thread.started.thread_id`, rollout
>   `turn_context.model`, `turn_context.sandbox_policy.type`가 0.163.0에서 그대로 쓰이는 것을
>   확인했다.
> - **모델 상태:** `REVIEWER_MODEL`을 `CLIENT_METADATA_VERIFIED`로 올렸다. 서버측 라우팅은
>   여전히 `NOT_VERIFIED`다.
> - **비용 관찰:** 3줄짜리 파일인데도 input이 약 4.8만 토큰이었다. 대부분은 Codex의 기본
>   지시문이다(약 66%는 캐시). 리뷰 1회의 고정 비용이 크므로, 한 번의 호출에 변경을 묶어서
>   보내는 편이 효율적이다.
> - **ChatGPT 플랜 사용량:** 로컬에서는 차감량을 확인할 수 없다. 대시보드에서 직접 확인이 필요하다.

- **대상:** `tests/fixtures/sample_project/src/sample.py`만 담은 격리
  워크스페이스. `.env` fixture는 허용목록에서 제외한다.
- **확인할 것:**
  - JSONL에서 실제 모델 ID와 샌드박스 상태 필드의 이름·값
  - 토큰 사용량
  - ChatGPT 플랜 사용량이 얼마나 소모되는지
- **결과 반영:**
  - 모델 ID가 확인되면 `models.REVIEWER_MODEL.identity_status`를
    `CLIENT_METADATA_VERIFIED`로 올린다.
  - E1의 `NOT_VERIFIED` 필드명을 실측값으로 고정한다.

### E5. 자동 리뷰 루프 — ✅ 완료(2026-11-12, Mock 기준)

`src/codex_harness/orchestrator.py`, `src/codex_harness/cli.py`, `bin/review-harness`.
상태 머신, 분류(ACCEPT/PARTIAL/REJECT/ALTERNATIVE), 종료 조건, 실행 이력, 최종 보고를
구현했다. 통합 테스트는 `tests/test_review_loop.py`. 절차는 `skill/SKILL.md`에 있다.

### E6. 실제 Codex 통합 검증 — ✅ 성공(2026-11-12, 호출 2회 각각 승인)

> **호출 1 결과**(사용자 승인 1회, Git 저장소 밖 scratchpad의 샘플 복사본, run `fbc46b5b6e7549ae`):
>
> | 항목 | 값 |
> |---|---|
> | 사전 확인 | `auth_mode=chatgpt`, API 키 없음, codex-cli 0.163.0, `config.toml` 없음 |
> | 결과 | `success=True`. 요청 모델과 rollout `turn_context.model`이 모두 `gpt-6.1-sol`, sandbox `read-only`, approval `never` |
> | 지적 | 의도적으로 넣은 결함을 모두 찾음. High 2(chunk 마지막 원소 누락, parse_port 0 허용), Medium 1(size 검증 없음) |
> | 토큰 / 시간 | input 78,329(cached 61,568), output 821 / 34.6초 |
> | 전달 | `review` 출력에 지적 3건이 바로 들어옴. 사람이 전달할 필요 없음 |
> | Claude 처리 | 3건 모두 ACCEPT → 수정 → 테스트 6개 통과 → `fixed`. run은 `awaiting_review` 라운드 2 |
> | 무결성 | 리뷰 전후 원본 해시 동일, 워크스페이스에는 manifest 2개 파일만 있음, 민감정보 패턴 검사 결과 없음, 저장소 fixture 변경 없음 |
> | 예산 | 호출 1/2, 라운드 1/2. 감사 로그에는 허용목록 필드 2건만 기록됨 |
>
> **호출 2 결과**(별도 승인 1회, 같은 run):
>
> | 항목 | 값 |
> |---|---|
> | 결과 | `success=True`, 지적 0건 → run `completed` / `clean`, 보고서 `succeeded=true` |
> | 모델 / 샌드박스 | 요청 모델과 rollout 모두 `gpt-6.1-sol`, `read-only`, approval `never`, cwd는 라운드 2 격리 워크스페이스 |
> | 전달 검증 | 라운드 2 세션 프롬프트에 수정 diff의 핵심 4줄과 R1-F1~F3 분류 3건(`=> ACCEPT` 3회), 근거 문장이 있음을 확인(일치 여부만 검사, 원문은 출력 안 함) |
> | 토큰 / 시간 | input 72,336(cached 53,120), output 294 / 22.9초 |
> | 무결성 | 호출 전후 원본 해시 동일, 워크스페이스는 manifest 2개 파일만, 민감정보 패턴 없음 |
> | 예산 | 호출 2/2, 라운드 2/2, 예약 2건 모두 `succeeded`. 오늘 Codex 세션 파일은 정확히 2개(추가 호출 없음) |
> | 종료 후 | 끝난 run에 대한 추가 명령은 `RunStateError`로 거부됨 |

- **준비(호출 없음):** 이 저장소 밖에 검증 전용 정책을 만든다(예: `var/e6/`).
  `project_root`는 `tests/fixtures/sample_project`의 복사본으로 두고, 허용목록은
  `src/sample.py`만 넣는다. 모델은 `gpt-6.1-sol` 그대로, `max_codex_calls=2`,
  `max_review_rounds=2`로 한다.
- **호출 1(승인 1):** 의도적으로 결함을 넣은 수정을 한 뒤
  `CODEX_HARNESS_PHASE_E_ACTIVE=1 bin/review-harness review --run <run> --real`을 실행한다.
  Hook이 승인 창을 띄운다.
  - 확인할 것: 실제 응답이 `findings` 스키마를 통과하는지, 모델 일치, read-only,
    `next` 출력으로 지적이 Claude에게 전달되는지.
- **분류·수정(호출 없음):** Claude가 triage와 수정, 테스트를 하고 `fixed`를 기록한다.
- **호출 2(승인 2):** 재리뷰를 실행한다.
  - 확인할 것: 컨텍스트에 1라운드 분류와 근거가 들어갔는지, 결함이 해소됐는지,
    종료 판정과 최종 보고서.
- **성공 기준:** 두 호출 모두 모델 일치와 read-only가 확인되고, 감사 로그에는
  허용목록 필드만 남는다. 원본 fixture는 변경되지 않는다. 최종 보고서의
  `succeeded`가 실제 결과와 일치한다.
- **중단 기준:** 모델 불일치, 샌드박스 미확인, 타임아웃이 나면 그대로 중단하고
  보고한다. 재시도는 새 승인을 받은 뒤에만 한다.
- **예상 비용:** 1회 입력 약 4.8만 토큰(E3 실측), ChatGPT 플랜 사용량이 차감된다.
  API 과금은 아니다.

### E4. 정책 정리

- ADR-013 `Proposed → Accepted` 검토(ADR-013 재검토 시점 조항).
- 실제 프로젝트(예: `data-intelligence-platform`)에 적용하려면 그 프로젝트
  쪽 ADR 또는 CLAUDE.md에서 별도로 결정한다(ADR-013 범위 조항). ADR-012의
  "매 호출 승인"과 호환되게 하려면, 승인 1회당 `max_codex_calls=1`인 Envelope을
  쓰는 방식이 가장 단순하다.

## 3. 승인이 필요한 항목

| # | 항목 | 근거 |
|---|---|---|
| A1 | ✅ **결정됨(2026-11-01): 리뷰어 모델은 `gpt-6.1-sol`로 통일.** 하네스는 이미 이 값으로 고정돼 있어 변경 없음. `data-intelligence-platform` ADR-012·CLAUDE.md의 `gpt-5.6-sol` 표기를 맞추는 것은 그 프로젝트 변경이라 별도 승인(A7과 같은 성격) | 사용자 결정 |
| A2 | ✅ 완료(2026-11-01): E1 `RealCodexClient` 구현, 호출 없음 | Phase E 범위 |
| A3 | ✅ 이 저장소에 등록(2026-11-12). 다른 프로젝트 등록 여부는 미정 | CLAUDE.md Approval Required |
| A4 | ✅ E3 실행 프로세스에만 1회 적용(2026-11-01). 상시 설정은 하지 않음 | CLAUDE.md Approval Required |
| A5 | ✅ 완료(2026-11-01): 실제 `codex exec` 1회 호출(E3) | CLAUDE.md Approval Required, ChatGPT 플랜 사용량 소모 |
| A6 | ✅ 완료: 이 저장소 Git 초기화·Commit(`745f15a` Phase A~D, `e2765dc` E1~E3). 이후 Commit/Push는 매번 별도 승인 | CLAUDE.md Approval Required |
| A7 | 대상 프로젝트 쪽 ADR/CLAUDE.md 변경(E4) | 다른 프로젝트 변경 |
| A8 | ✅ 완료(2026-11-12): E6 실제 통합 검증 — 호출 2회, 각각 승인 | CLAUDE.md Approval Required, 플랜 사용량 소모 |

## 4. 남는 위험 (Phase E 이후에도)

- **Hook의 근본 한계:** Bash 명령 문자열만 본다. alias, Makefile, 래퍼
  스크립트를 거친 호출은 보지 못한다(위협 모델 §3).
- **Hook 오탐(의도적으로 유지):** 인자로 쓰인 단어 `codex`(예:
  `grep -rn codex src`)는 여전히 codex 관련으로 보고 거부한다.
- **`-s read-only`의 범위:** 쓰기만 막는다. 워크스페이스 안의 파일은 전부 읽을 수
  있다. 워크스페이스 **밖** 파일 읽기를 샌드박스가 막는지는 확인하지 않았다(`NOT_VERIFIED`,
  막지 않는다고 가정한다). 격리는 "Codex를 허용목록 복사본으로 안내하는 것"이지 읽기
  차단이 아니다 — `docs/production_readiness.md` §7.
- **비용 상한:** CLI에 예산 플래그가 없어서 하드 상한은 호출 횟수뿐이다
  (`budget_is_hard_guarantee=False` 유지).
- **전역 권한 허용목록(2026-11-12 확인, 미변경):** `~/.claude/settings.local.json`의
  `permissions.allow`에 `Bash(codex exec *)`, `Bash(codex review *)` 등이 있다. 이
  저장소 세션에서는 E2 Hook이 막지만, Hook이 없는 다른 프로젝트 세션에서는 Claude가
  승인 프롬프트 없이 직접 실행할 수 있다. 제거 방법과 영향은
  `docs/production_readiness.md` §4.
- **Hook의 "ask"는 문자열 매칭이다:** 별칭이나 래퍼를 거치면 승인 창이 뜨지 않는다.
  그때도 `RealCodexClient`의 이중 게이트(환경변수)와 SQLite 예산은 그대로 강제된다.
- **run.json에는 리뷰 지적 원문과 분류 근거가 남는다(0600):** 감사 로그와 달리
  자유 텍스트를 담는다. 루프 동작에 필요하기 때문이다. `var/`는 gitignore 대상이다.
