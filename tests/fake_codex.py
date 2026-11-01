"""A fake `codex` executable for testing RealCodexClient without any
real Codex call or network access.

`install_fake_codex()` writes an executable script into a temp dir. Its
behaviour is selected by a `mode.json` file next to it (the client's
env allowlist would strip a mode environment variable). Every
invocation records its argv, stdin, cwd and environment variable NAMES
(never values) into `invocation.json` for assertions.

The emitted event shapes mirror what was observed in a real
2026-10-18 Codex session (`thread.started` / `turn.completed` on the
--json stream; `turn_context.model` / `turn_context.sandbox_policy`
in the rollout file).
"""
import json
import os
import stat
import sys
from pathlib import Path

THREAD_ID = "01aaaaaa-0000-7000-8000-000000000001"

_SCRIPT = r'''#!{python}
import json, os, sys, time
from pathlib import Path

here = Path(__file__).resolve().parent
mode = json.loads((here / "mode.json").read_text())
argv = sys.argv[1:]
stdin = sys.stdin.read()
(here / "invocation.json").write_text(json.dumps({{
    "argv": argv, "stdin": stdin, "cwd": os.getcwd(), "env_names": sorted(os.environ),
}}))

def flag(name):
    return argv[argv.index(name) + 1] if name in argv else None

kind = mode.get("kind", "ok")
if kind == "exit_error":
    sys.stderr.write("error: not logged in\n")
    sys.exit(1)
if kind == "sleep":
    time.sleep(10)
if kind == "write_file":
    Path(os.getcwd(), "INJECTED.txt").write_text("x")

thread_id = "{thread_id}"
print(json.dumps({{"type": "thread.started", "thread_id": thread_id}}))
print(json.dumps({{"type": "turn.started"}}))

if kind != "no_rollout":
    codex_home = Path(os.environ["CODEX_HOME"])
    day = codex_home / "sessions" / "2026" / "11" / "01"
    day.mkdir(parents=True, exist_ok=True)
    rollout = day / ("rollout-2026-11-01T00-00-00-" + thread_id + ".jsonl")
    with open(rollout, "w") as f:
        f.write(json.dumps({{"type": "session_meta", "payload": {{"id": thread_id}}}}) + "\n")
        f.write(json.dumps({{"type": "turn_context", "payload": {{
            "model": None if mode.get("model_missing") else (mode.get("model") or flag("-m")),
            "sandbox_policy": {{"type": mode.get("sandbox", flag("-s"))}},
            "approval_policy": "never",
        }}}}) + "\n")

last = mode.get("last_message", json.dumps({{"findings": [
    {{"severity": "Medium", "file": "src/sample.py", "summary": "s", "evidence": "e"}}
]}}))
Path(flag("-o")).write_text(last)
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 1000, "output_tokens": 50}}}}))
'''


def install_fake_codex(tmp_dir, **mode) -> Path:
    bin_dir = Path(tmp_dir) / "fake_codex_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "codex"
    script.write_text(_SCRIPT.format(python=sys.executable, thread_id=THREAD_ID))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    (bin_dir / "mode.json").write_text(json.dumps(mode))
    return script


def read_invocation(script: Path) -> dict:
    return json.loads((script.parent / "invocation.json").read_text())
