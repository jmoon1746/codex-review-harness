"""codex-review-harness — reusable Claude -> Codex -> Claude review harness.

Phase A~C scope only: policy enforcement, isolated workspace construction,
audit logging, and a Mock Codex client. No real `codex exec` subprocess
call exists anywhere in this package yet (RealCodexClient always raises)
-- that is Phase E, separately approved. No install/git/deploy action is
ever constructed by this package.
"""

__version__ = "0.1.0-phase-a-c"
