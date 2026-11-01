# Phase E 계획 — 실제 Codex CLI 연동

- **상태:** 계획만 있음(구현·호출 모두 시작 안 함). 2026-11-01 작성.
- **전제:** Phase D 마무리 완료 — 감사 로그 허용목록 스키마(`audit.py`), Hook의
  codex 감지 오탐 수정. 테스트 150개 통과.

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

### E2. Hook 프로젝트 단위 등록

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
| A3 | Hook 등록 — 어느 프로젝트의 `.claude/settings.json`에 할지 | CLAUDE.md Approval Required |
| A4 | ✅ E3 실행 프로세스에만 1회 적용(2026-11-01). 상시 설정은 하지 않음 | CLAUDE.md Approval Required |
| A5 | ✅ 완료(2026-11-01): 실제 `codex exec` 1회 호출(E3) | CLAUDE.md Approval Required, ChatGPT 플랜 사용량 소모 |
| A6 | 이 저장소 Git 초기화·Commit. 현재 Git이 아니라서 Phase D 마무리 변경이 버전 관리되지 않는다 | CLAUDE.md Approval Required |
| A7 | 대상 프로젝트 쪽 ADR/CLAUDE.md 변경(E4) | 다른 프로젝트 변경 |

## 4. 남는 위험 (Phase E 이후에도)

- **Hook의 근본 한계:** Bash 명령 문자열만 본다. alias, Makefile, 래퍼
  스크립트를 거친 호출은 보지 못한다(위협 모델 §3).
- **Hook 오탐(의도적으로 유지):** 인자로 쓰인 단어 `codex`(예:
  `grep -rn codex src`)는 여전히 codex 관련으로 보고 거부한다.
- **`-s read-only`의 범위:** 쓰기만 막는다. 워크스페이스 안의 파일은 전부
  읽을 수 있으므로, 격리는 허용목록 구성에 달려 있다.
- **비용 상한:** CLI에 예산 플래그가 없어서 하드 상한은 호출 횟수뿐이다
  (`budget_is_hard_guarantee=False` 유지).
