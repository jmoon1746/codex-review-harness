---
name: codex-review-harness
description: "[비활성 — 아직 설치되지 않음] Claude 구현 -> Codex 독립 리뷰 -> Claude 수정 절차를 사전 승인된 정책 Envelope 범위 내에서 수행한다. 설치 전까지 어떤 세션에도 로드되지 않는다."
---

# ⚠️ 이 파일은 아직 활성화되지 않았습니다

이 파일은 `~/codex-review-harness/skill/SKILL.md`에 **대기(staged) 상태**로만 존재합니다.
Claude Code는 `~/.claude/skills/<name>/SKILL.md` 또는 프로젝트의 `.claude/skills/<name>/SKILL.md`에
있는 파일만 로드합니다 — 이 경로는 둘 중 어디에도 해당하지 않으므로, **이 Skill은 어떤 프로젝트에도
자동 적용되지 않고 Codex를 자동 호출하지 않습니다.**

실제로 활성화하려면 사용자가 명시적으로 요청한 뒤, 이 파일을 `~/.claude/skills/codex-review-harness/`로
복사(또는 심링크)하는 별도 단계가 필요합니다 — 이번 Phase A~C 승인 범위에는 포함되지 않습니다.

---

## (활성화될 경우의) 절차 — 참고용

```
Step 1. Claude 구현
Step 2. harness.submit_review() 호출 전 ApprovalPolicy 한도 검사
Step 3. Codex 독립 검수 (RealCodexClient는 enable_real_execution=True + CODEX_HARNESS_PHASE_E_ACTIVE=1 둘 다 있어야 동작)
Step 4. 리뷰 결과를 ACCEPT/PARTIAL/REJECT/ALTERNATIVE로 분류
Step 5. 승인 범위 내 수정 + 회귀 테스트
Step 6. 라운드 캡 내에서 필요 시 Step3 반복
Step 7. Critical/High 미해결 시 성공으로 보고하지 않음
Step 8. 최종 보고
```

- 정책 Envelope(`policy/default_policy.example.json` 참고)는 적용 대상 프로젝트마다 별도로 작성·승인되어야 한다.
- `ADR-013`(`docs/decisions/013-codex-harness-preapproved-policy.md`)은 이 하네스 자체의 설계 의도만 기록하며, 어떤 기존 프로젝트의 승인 정책도 자동으로 바꾸지 않는다.
- Phase D(Hook)/Phase E(실제 Codex 호출)는 이 Skill이 활성화된 이후에도 각각 별도 승인이 필요하다.
