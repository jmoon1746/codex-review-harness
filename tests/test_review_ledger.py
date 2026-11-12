"""DEFER vs REJECT and cumulative dispositions across every review round (backlog HB-1, HB-2)."""
import unittest

from codex_harness import orchestrator as orch

from tests.test_review_loop import HIGH, LOW, LoopFixture

MED = {"severity": "Medium", "file": "src/sample.py", "summary": "naming", "evidence": "x"}


def decide(**kw):
    return {fid: {"decision": d, "rationale": f"because-{d.lower()}"} for fid, d in kw.items()}


class TestDefer(LoopFixture):
    def test_defer_is_a_decision_with_required_rationale(self):
        run_dir = self.start()
        orch.run_review(run_dir, self.script({"findings": [LOW]}))
        with self.assertRaises(orch.RunStateError):
            orch.record_triage(run_dir, {"R1-F1": {"decision": "DEFER", "rationale": " "}})
        run = orch.record_triage(run_dir, decide(**{"R1-F1": "DEFER"}))
        self.assertEqual((run.status, run.data["outcome"]), (orch.COMPLETED, "remaining_findings_deferred_or_rejected"))
        report = orch.build_report(run_dir)
        self.assertFalse(report["succeeded"])                          # deferred = still open
        self.assertEqual(report["unresolved"], [{"id": "R1-F1", "severity": "Low", "disposition": "deferred"}])
        self.assertIn("보류(DEFER)", report["report_markdown"])

    def test_reject_low_is_closed_but_defer_low_is_open(self):
        run_dir = self.start()
        orch.run_review(run_dir, self.script({"findings": [LOW, MED]}))
        orch.record_triage(run_dir, decide(**{"R1-F1": "REJECT", "R1-F2": "DEFER"}))
        report = orch.build_report(run_dir)
        self.assertEqual([u["id"] for u in report["unresolved"]], ["R1-F2"])

    def test_defer_blocking_stops_for_user_decision(self):
        run_dir = self.start()
        orch.run_review(run_dir, self.script({"findings": [HIGH]}))
        run = orch.record_triage(run_dir, decide(**{"R1-F1": "DEFER"}))
        self.assertEqual(run.data["stop_reason"], "blocking_findings_deferred_needs_user_decision")
        self.assertEqual(orch.build_report(run_dir)["unresolved_blocking"], ["R1-F1"])


class TestCumulativeAcrossRounds(LoopFixture):
    def test_round1_deferred_high_survives_a_clean_round2(self):
        # HB-1 regression: before, a clean last round hid a High deferred in round 1 and reported success.
        run_dir = self.start()
        orch.run_review(run_dir, self.script({"findings": [HIGH, LOW]}))
        orch.record_triage(run_dir, decide(**{"R1-F1": "DEFER", "R1-F2": "ACCEPT"}))
        orch.record_fix(run_dir, True)
        run = orch.run_review(run_dir, self.script({"findings": []}))
        self.assertEqual((run.status, run.data["outcome"]), (orch.COMPLETED, "clean"))
        report = orch.build_report(run_dir)
        self.assertFalse(report["succeeded"])
        self.assertEqual(report["unresolved_blocking"], ["R1-F1"])
        self.assertIn("조건부 종료", report["report_markdown"])
        self.assertIn("모든 라운드 누적", report["report_markdown"])

    def test_dispositions(self):
        run_dir = self.start()
        orch.run_review(run_dir, self.script({"findings": [HIGH, LOW, MED]}))
        orch.record_triage(run_dir, decide(**{"R1-F1": "ACCEPT", "R1-F2": "REJECT", "R1-F3": "DEFER"}))
        orch.record_fix(run_dir, True)
        data = orch._read_run(run_dir).data
        by_id = {x["id"]: x for x in orch.finding_dispositions(data)}
        self.assertEqual(by_id["R1-F1"]["disposition"], "fixed_not_rereviewed")   # no later round yet
        self.assertTrue(by_id["R1-F1"]["open"])
        self.assertEqual((by_id["R1-F2"]["disposition"], by_id["R1-F2"]["open"]), ("rejected", False))
        self.assertEqual((by_id["R1-F3"]["disposition"], by_id["R1-F3"]["open"]), ("deferred", True))
        orch.run_review(run_dir, self.script({"findings": [MED]}))
        data = orch._read_run(run_dir).data
        by_id = {x["id"]: x for x in orch.finding_dispositions(data)}
        self.assertEqual(by_id["R1-F1"]["disposition"], "fixed_rereviewed")
        self.assertEqual(by_id["R2-F1"]["disposition"], "untriaged")

    def test_failed_fix_is_not_fixed(self):
        run_dir = self.start()
        orch.run_review(run_dir, self.script({"findings": [LOW]}))
        orch.record_triage(run_dir, decide(**{"R1-F1": "ACCEPT"}))
        orch.record_fix(run_dir, False)
        (x,) = orch.finding_dispositions(orch._read_run(run_dir).data)
        self.assertEqual((x["disposition"], x["open"]), ("not_fixed", True))


if __name__ == "__main__":
    unittest.main()
