"""codex-review-harness — reusable Claude -> Codex -> Claude review harness.

Policy enforcement, isolated workspace construction, allowlisted audit
logging, a Mock Codex client, and a double-gated RealCodexClient
(`codex exec`, Phase E1). RealCodexClient refuses to run unless both
`enable_real_execution=True` and CODEX_HARNESS_PHASE_E_ACTIVE=1 are
set -- nothing in this package sets either. No install/git/deploy
action is ever constructed by this package.
"""

__version__ = "0.2.0-phase-e1"
