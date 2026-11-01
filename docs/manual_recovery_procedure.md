# 상태 불일치 발생 시 수동 복구 절차

이 문서는 `StateLossSuspectedError` 또는 `AuditConsistencyError`가 발생했을 때
**사람이 직접, 의도적으로** 따라야 하는 절차다. 라이브러리 코드는 이 중 어떤
단계도 자동으로 수행하지 않는다 — `diagnostics.py`는 읥기만 하고, 복구(쓰기)는
전부 이 문서의 절차를 따라 사람이 수동으로 수행한다.

## 0. 하지 말아야 할 것

- `.db`, `.db-wal`, `.db-shm`, `.receipt.json` 파일을 **지금 바로 지우거나 덮어쓰지 않는다.**
- 호출 한도를 "그냥 0으로 리셋"하지 않는다 — 어떤 코드 경로도 이걸 자동으로 하지 않지만, 사람이 직접 SQL로 하는 것도 금지한다.
- "일단 다시 승인받고 넘어가자"는 식으로 원인을 확인하지 않고 새 정책만 만들지 않는다.

## 1. 증거 보존

문제를 발견한 즉시, 관련 파일 전부를 타임스탬프가 담긴 격리 디렉터리로 **복사**한다(이동이 아니라 복사 — 원본은 그대로 둔다).

```bash
mkdir -p ~/codex-review-harness-incidents/$(date +%Y%m%d-%H%M%S)
cp <db_path> <db_path>-wal <db_path>-shm <db_path>.receipt.json ~/codex-review-harness-incidents/$(date +%Y%m%d-%H%M%S)/ 2>/dev/null
```

## 2. 읥기 전용 진단 실행

```python
from pathlib import Path
from codex_harness.diagnostics import diagnose, format_report

report = diagnose(Path("<db_path>"), "<policy_id>")
print(format_report(report))
```

이 함수는 다음 신호를 전부 모아서 보여준다 — 아무것도 고치지 않는다:

- `policy_budget` 테이블의 `calls_reserved`/`rounds_reserved`
- `call_reservations` 테이블의 실제 행 수 및 상태별 분포
- `audit_log` 테이블의 행 수(카운터가 손상돼도 감사 로그 자체는 별도 테이블이라 남아있을 수 있음)
- receipt 파일의 `last_known` 값
- 위 신호들이 서로 일치하는지(`signals_agree`)와, 일치하지 않을 때 **보수적으로** 선택해야 할 최소값(`conservative_reconstructed_minimum` — 있는 신호들 중 가장 큰 값. 절대 가장 작은/편한 값을 쓰지 않는다)

## 3. 실제 사용 내역과 교차 확인

코드가 아는 신호만으로 부족하면, 코드 밖의 증거도 확인한다:

- Phase E가 실제로 활성화된 적이 있었다면, 실제 ChatGPT/Codex 사용량 대시보드와 대조
- 이 하네스를 호출한 Claude Code 세션의 대화 기록(어떤 작업에서 몇 번 호출을 시도했는지)
- 2절의 `conservative_reconstructed_minimum`과 교차 확인되는 다른 모든 기록

## 4. 재구성된 값으로 새 정책 시작 (반드시 새 `policy_id`)

기존 `policy_id`를 재사용하지 않는다 — 재사용하면 `PolicyTamperedError`에 걸리거나(내용이 다르면), 걸리지 않더라도(내용이 같으면) "무슨 일이 있었는지"가 로그에서 구분되지 않는다. 새 `policy_id`로, 재구성된 시작값을 명시적으로 주입한다 — 이 INSERT는 라이브러리 API가 아니라 사람이 직접 실행하는, 의식적인 1회성 작업이다:

```python
import sqlite3
from codex_harness.fingerprint import stable_hash

new_db_path = "<새 db 경로>"
new_policy_id = "<새 policy_id, 예: 기존-id>-recovered-<날짜>"
reconstructed_calls = <2절에서 구한 conservative_reconstructed_minimum>

conn = sqlite3.connect(new_db_path)
conn.execute("""CREATE TABLE IF NOT EXISTS policy_budget (
    policy_id TEXT PRIMARY KEY, policy_content_hash TEXT NOT NULL,
    max_codex_calls INTEGER NOT NULL, max_review_rounds INTEGER NOT NULL,
    calls_reserved INTEGER NOT NULL DEFAULT 0, rounds_reserved INTEGER NOT NULL DEFAULT 0)""")
conn.execute(
    "INSERT INTO policy_budget (policy_id, policy_content_hash, max_codex_calls, max_review_rounds, "
    "calls_reserved, rounds_reserved) VALUES (?, ?, ?, ?, ?, ?)",
    (new_policy_id, "<새 정책의 content_hash()>", <max_codex_calls>, <max_review_rounds>,
     reconstructed_calls, reconstructed_calls),
)
conn.commit()
conn.close()
```

이 스크립트 자체를 라이브러리에 포함하지 않는 이유는, 이게 코드 경로로 존재하는 순간
"자동 복구 기능"이 되어버리기 때문이다 — 매번 사람이 직접 값을 채워서 실행해야 한다.

## 5. 사건 기록

무엇이 있었는지, 왜 그렇게 판단했는지, 재구성값이 무엇인지, 누가 계속 진행을
승인했는지를 `docs/decisions/` 또는 이 저장소의 별도 사건 로그에 남긴다 — 이걸
남기지 않고 그냥 계속 쓰기 시작하지 않는다.
