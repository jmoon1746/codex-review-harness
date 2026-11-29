# Hook과 상태 저장소 위협 모델

Phase D 구현에 대한 위협 모델. "Hook만으로 OS 수준 실행을 완전히 차단할 수
있다고 가정하지 않는다"는 전제를 명시적으로 따른다 — 아래에서 **차단 가능**과
**차단 불가능**을 의도적으로 구분한다.

## 1. 신뢰 경계

```
사용자 ── Claude Code 세션 ── (PreToolUse Hook) ── Bash 도구 ── 실제 OS 프로세스
                                                              └── (Phase E) codex CLI subprocess
```

Hook은 **Claude Code 세션 내부의 애플리케이션 레벨 검사점**일 뿐이다. 세션
밖에서 일어나는 어떤 일에도 전혀 영향을 주지 못한다.

## 2. 차단 가능한 것 (PreToolUse Hook + storage.py 조합)

| 공격/실수 시나리오 | 차단 메커니즘 |
|---|---|
| Bash 도구를 통한 직접 `codex exec/review ...` 호출(승인 정책 없음) | `evaluate_codex_command` → `no_active_policy_configured` |
| 승인된 모델과 다른 `-m`/`--model` 지정 | `model_mismatch` |
| `-C`/`--cd`로 원본 project_root 또는 그 조상 디렉터리를 직접 지정 | `targets_project_root_directly` / `targets_ancestor_of_project_root` |
| `-s workspace-write`/`danger-full-access` 또는 `--add-dir`로 쓰기 권한 확대 시도 | `sandbox_mode_not_read_only` / `add_dir_flag_present` |
| `--dangerously-bypass-approvals-and-sandbox` 등 위험 플래그 | `dangerous_flag_present` |
| 호출 한도 소진 후 추가 호출 시도 | `call_budget_exhausted`(Hook) **+** `CallBudgetExceededError`(storage.py, 최종 강제) |
| 단일 Bash 명령 안에 `codex`가 다른 명령과 `;`/`&&`/`\|`/백틱/`$()`로 묶여 있음 | `compound_command_cannot_verify` — 안전하게 파싱할 수 없으므로 보수적으로 거부 |
| 정책 JSON이 승인 이후 다른 내용으로 바뀜(같은 `policy_id`) | `PolicyTamperedError`(storage.py) |
| SQLite `.db` 파일만 삭제·교체되어 카운터가 리셋된 것처럼 보임 | `StateLossSuspectedError`(receipt 파일 대조) |

**중요**: Hook은 이 표의 앞부분(모델/경로/플래그/구성형식 검사)을 **1차 필터**로
수행하지만, 호출 횟수 한도의 **최종적이고 유일하게 신뢰할 수 있는 강제**는
언제나 `storage.py`의 원자적 트랜잭션이다. Hook이 버그로 "allow"를 잘못
반환하더라도, 실제 예약은 여전히 `storage.py`가 막는다 — Hook을 다중 방어의
한 겹으로만 취급한다.

## 3. 차단 불가능한 것 (Hook의 근본적 한계)

| 시나리오 | 왜 차단 불가능한가 |
|---|---|
| Claude Code 세션 밖에서(별도 터미널, cron, 다른 프로그램) 사람이나 스크립트가 직접 `codex`를 호출 | Hook은 Claude Code 프로세스 내부에서만 실행됨. 세션 밖 프로세스에는 어떤 영향도 주지 못함. |
| `codex`를 감싼 wrapper 스크립트, shell alias/함수, Makefile 타겟(`make review`)을 통한 간접 호출 | Hook은 `tool_input.command` 문자열에 리터럴로 "codex"가 보일 때만 반응한다. `make review`처럼 문자열 자체에 "codex"가 없으면 `command_references_codex()`가 `False`를 반환해 그대로 통과한다 — 실제로 테스트로 이 통과를 시연했다(`test_hook_support.py`). |
| 향후 MCP 서버 등 Bash가 아닌 다른 도구 경로로 프로세스를 실행하는 경우 | 현재 PreToolUse Hook의 matcher는 `Bash`로 한정(이 환경에 실제 프로세스 실행 도구가 Bash뿐임을 확인). MCP가 나중에 도입되면 그 도구용 matcher를 별도로 추가해야 하며, 지금은 그 경로 자체가 없다(MCP 미도입, 의도적으로 범위 밖). |
| `.claude/settings.json`을 직접 편집해 Hook을 제거하거나 `--dangerously-skip-permissions` 유사 전역 플래그로 Hook 체계 자체를 우회 | Hook 설정 자체가 애플리케이션 레벨 설정 파일이라, 그 파일에 쓰기 권한이 있는 주체는 Hook을 지울 수 있다. 이건 Hook의 설계 결함이 아니라 "애플리케이션 레벨 통제는 그 애플리케이션의 설정을 바꿀 권한이 있는 주체를 막지 못한다"는 일반적 한계다. |
| SQLite `.db`와 receipt 파일을 **둘 다** 삭제 | receipt 기반 손실 탐지는 "DB만 사라진" 경우를 잡아낸다. 두 파일을 모두 지우면 완전히 새로운(빈) 상태로 보이며, 이 설계로는 탐지할 수 없다 — 더 완전한 방어(외부 원장, 서명된 로그 등)는 이번 Phase 범위 밖이다. |
| Codex 자신의 `--dangerously-bypass-hook-trust` | 이건 **Codex 자신의 내부 hook 신뢰 체계**를 가리키는 플래그로, Claude Code의 Hook과는 다른 개념이다. 다만 이 플래그가 코드ex 명령에 보이면 우리 Hook은 `dangerous_flag_present`로 거부한다 — Codex 쪽 우회 수단이 우리 쪽 1차 필터를 통과하려는 시도로 간주. |

## 4. 상태 저장소(SQLite) 위협 모델

| 위협 | 대응 | 남는 위험 |
|---|---|---|
| `.db` 파일이 월드-리더블(다른 로컬 사용자가 읥을 수 있음) | 신규 생성 파일은 `chmod 0600`, 신규 생성 디렉터리는 `chmod 0700` | 기존에 이미 다른 권한으로 존재하던 파일은 건드리지 않음(의도적) — 최초 생성 시점에만 보장됨 |
| WAL/SHM 사이드카 파일이 메인 DB보다 넓은 권한으로 생성됨 | 메인 파일과 동일하게 생성 직후 0600 적용 | SQLite가 이후 체크포인트 과정에서 파일을 재생성하면 그 시점 권한은 재확인하지 않음(다음 `SqliteBudgetStore` 생성 시에만 재확인) |
| `.db` 파일만 삭제·교체(카운터 리셋 시도) | receipt 파일과 대조해 `StateLossSuspectedError` | receipt 파일도 함께 삭제하면 탐지 불가 (3절 참고) |
| `.db`의 `calls_reserved` 값을 raw SQL로 직접 조작 | 매 예약 시도마다 `calls_reserved` vs 실제 `call_reservations` 행 수 대조(`AuditConsistencyError`) | 공격자가 두 값을 "같게" 함께 조작하면(예: 카운터와 행을 모두 위조) 탐지 불가 — 이건 로컬 파일시스템 쓰기 권한을 가진 공격자를 전제로 한 한계이며, 애초에 "로컬 단일 사용자 도구"라는 이 프로젝트의 전제를 벗어나는 위협 모델임을 명시 |
| 다중 스레드/프로세스 동시 예약 | `BEGIN IMMEDIATE` + SQLite 파일 락 | 없음(테스트로 반복 검증, Phase A~C 자체 감사 때의 레이스 재발 없음) |

## 4-1. SQLite 커밋과 receipt 갱신 사이의 프로세스 종료 (정밀 분석)

`reserve_call()`의 실제 순서:

```
1. BEGIN IMMEDIATE
2. 한도 검사 + INSERT call_reservations + UPDATE policy_budget
3. COMMIT                                    ← SQLite 쪽은 여기서 이미 확정됨
4. (별도 연결) get_counts() 로 새 값 읽기
5. receipt 파일 읽기 → max(기존값, 새값) 계산 → 원자적 쓰기(temp+os.replace)
```

**3번과 5번 사이에 프로세스가 강제 종료되면:**

- SQLite DB는 이미 올바르게 증가된 값을 갖고 있다(진짜 정답, 문제 없음).
- receipt 파일은 "이전의, 더 낮은" 값을 그대로 갖고 있다(갱신 전 상태).
- 다음 번 `SqliteBudgetStore` 생성 시 `_check_receipt_consistency()`가 비교하는 조건은
  `calls_reserved < last_known`이다. 이 시나리오에서는 `calls_reserved`(진짜, 높은 값)가
  `last_known`(stale, 낮은 값)보다 **크므로** 조건이 거짓 — `StateLossSuspectedError`가
  **잘못 발생하지 않는다**(오탐 없음). 그 다음 `_write_receipt` 호출이 receipt를
  최신값으로 "자연스럽게 따라잡는다."

**남는, 정확히 이해해야 하는 좁은 틈새:** receipt가 아직 따라잡지 못한 짧은 구간에,
만약 누군가(또는 사고)가 `.db` 파일을 **그 stale 값과 정확히 같은 값으로** 리셋하면
(진짜 최신값이 아니라 receipt가 마지막으로 기억한, 더 낮은 값으로), 비교 조건은
`calls_reserved(=stale값) < last_known(=같은 stale값)` → **거짓** → 탐지되지 않는다.
즉 "완전한 0으로 리셋"은 항상 걸리지만, "receipt가 마지막으로 확인한 시점까지만
되돌리는" 정교한 리셋은 이 메커니즘만으로는 걸리지 않을 수 있다.

이건 두 개의 서로 다른 파일(SQLite 트랜잭션 vs 일반 파일 쓰기)을 진짜로 원자적으로
묶을 방법이 없다는 구조적 한계다 — receipt를 같은 SQLite 파일 안에 두면 더 단단해
보이지만, 그러면 `.db` 파일 하나만 지워도 receipt까지 같이 사라져 애초에 이 메커니즘의
존재 이유가 없어진다. 2단계 커밋이나 서명된 원장 같은 더 무거운 해법은 이번 Phase
범위 밖으로 남겨둔다. 상태 불일치가 의심되면 자동 복구하지 말고
`docs/manual_recovery_procedure.md`를 따른다.

## 4-2. 자동 리뷰 루프(E5) 추가 후 계층 (2026-11-12)

실제 리뷰 1회가 일어나려면 아래를 **모두** 통과해야 한다. 앞쪽 계층은 우회될 수
있다고 가정하고, 뒤쪽 계층이 독립적으로 다시 막는다.

| 계층 | 막는 것 | 우회 가능성 |
|---|---|---|
| PreToolUse Hook(이 저장소 세션만) | 직접 `codex` 실행 거부, `--real`과 환경변수 대입은 사용자 확인(ask) | 별칭·래퍼·다른 프로젝트 세션에서는 보지 못함 |
| `RealCodexClient.check_ready()` | `enable_real_execution`과 환경변수가 없으면 **예약 전에** 거절 | 프로세스 환경을 직접 조작하면 통과 |
| 정책 재검증(`_load_policy_checked`) | 실행 중 정책 파일 변경·무효화 시 run 중단 | — |
| `SqliteBudgetStore.reserve_call` | 호출·라운드 한도, 감사 불일치, 정책 변조 | 로컬 파일 쓰기 권한이 있으면 DB 자체 조작 가능(§4) |
| `IsolatedWorkspace.verify()` + `-s read-only` | 허용목록 밖 파일 노출, 리뷰어의 쓰기 | 허용목록을 잘못 구성하면 그 파일은 노출됨 |
| 오케스트레이터 상태 머신 | 종료된 run 재사용, 리뷰 도중 중단 후 조용한 재시도, 무한 반복 | run.json을 직접 고치면 상태를 되돌릴 수 있음. 단, 예산은 SQLite가 따로 막음 |

run.json 조작으로 상태를 되돌려도 호출 수는 SQLite 예산을 넘지 못한다. 하드 상한의
최종 근거는 여전히 `storage.py`다.

## 5. 결론

Hook과 상태 저장소 보완은 **"이미 승인된 정책을 성실하게 지키려는 정상 경로"에서
발생하는 실수(한도 초과, 다른 모델 요청, 경로 혼동, 재시작, 동시 실행, 파일 분실)를
구조적으로 막는 데 효과적**이다. 반면 **"하네스 자체를 우회하려는 의도적 시도"에
대해서는 Hook이 세션 범위를 벗어나는 순간 무력하고, 상태 저장소도 로컬 파일시스템에
대한 전체 쓰기 권한을 가진 공격자까지는 막지 못한다** — 이건 이 프로젝트의
위협 모델(1인 사용자의 로컬 도구, 외부 공격자 방어 아님)에 부합하는 한계로 이해해야
한다.
