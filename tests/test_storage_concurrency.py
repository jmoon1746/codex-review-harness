"""Concurrency regression guards for the exact race found in this
audit: 200 trials of 8 concurrent threads exceeded a max_codex_calls=2
budget in 56 of them under the old in-memory counter. These tests
prove the SQLite-backed store closes that race for both threads
(same process) and separate OS processes.
"""
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

from codex_harness.storage import SqliteBudgetStore

_SRC_DIR = Path(__file__).resolve().parents[1] / "src"


class TestThreadSafety(unittest.TestCase):
    def test_concurrent_threads_never_exceed_the_call_limit(self):
        TRIALS = 30
        THREADS = 8
        MAX_CALLS = 2
        exceeded_trials = 0

        for _ in range(TRIALS):
            with tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / "h.db"
                store = SqliteBudgetStore(db, "p1", "hash1", max_codex_calls=MAX_CALLS, max_review_rounds=50)
                succeeded = []
                lock = threading.Lock()

                def worker(i):
                    try:
                        store.reserve_call(i + 1, uuid.uuid4().hex)
                        with lock:
                            succeeded.append(i)
                    except Exception:
                        pass

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

                if len(succeeded) > MAX_CALLS:
                    exceeded_trials += 1

        self.assertEqual(
            exceeded_trials, 0,
            f"{exceeded_trials}/{TRIALS} trials exceeded max_codex_calls={MAX_CALLS} under concurrent threads",
        )


def _reservation_subprocess_script(db_path: Path, policy_id: str, policy_hash: str,
                                    max_calls: int, max_rounds: int, round_number: int, reservation_id: str) -> str:
    return f"""
import sys
sys.path.insert(0, {str(_SRC_DIR)!r})
from codex_harness.storage import SqliteBudgetStore
from codex_harness.exceptions import CallBudgetExceededError, RoundBudgetExceededError
store = SqliteBudgetStore({str(db_path)!r}, {policy_id!r}, {policy_hash!r}, {max_calls}, {max_rounds})
try:
    store.reserve_call({round_number}, {reservation_id!r})
    print("ok")
except (CallBudgetExceededError, RoundBudgetExceededError):
    print("refused")
"""


class TestMultiProcessSafety(unittest.TestCase):
    def test_concurrent_processes_never_exceed_the_call_limit(self):
        """Repeated over several trials rather than once: this exact
        test caught a real bug during Phase D development -- the
        receipt file's `write_text()` was not atomic, so under this
        6-process stress pattern a reader would occasionally observe a
        torn (half-written) receipt file and crash with
        `json.JSONDecodeError`, producing an empty ('') subprocess
        output instead of 'ok'/'refused'. That failure was intermittent
        (roughly 1 in 4-6 single runs), which is exactly why a single
        pass is not sufficient coverage here -- fixed via atomic
        temp-file + os.replace() writes in storage._atomic_write_json.
        """
        MAX_CALLS = 2
        NUM_PROCESSES = 6
        TRIALS = 8

        for trial in range(TRIALS):
            with tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / "h.db"
                procs = []
                for i in range(NUM_PROCESSES):
                    script = _reservation_subprocess_script(
                        db, "mp-policy", "mp-hash", MAX_CALLS, 50, i + 1, f"mp-res-{i}-{uuid.uuid4().hex}"
                    )
                    procs.append(subprocess.Popen(
                        [sys.executable, "-c", script],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    ))

                outputs = []
                errors = []
                for p in procs:
                    out, err = p.communicate(timeout=30)
                    outputs.append(out.strip())
                    if err.strip():
                        errors.append(err.strip())

                ok_count = outputs.count("ok")
                refused_count = outputs.count("refused")
                self.assertEqual(errors, [], f"trial {trial}: unexpected stderr: {errors}")
                self.assertEqual(ok_count, MAX_CALLS, f"trial {trial}: outputs={outputs}")
                self.assertEqual(ok_count + refused_count, NUM_PROCESSES, f"trial {trial}: outputs={outputs}")


if __name__ == "__main__":
    unittest.main()
