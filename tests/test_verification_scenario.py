from pathlib import Path
from tempfile import TemporaryDirectory

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.scenario import load_steps, play
from service.errors import ServiceError
from tests import FIXTURE_DIRECTORY
from tests.test_verification import VerificationWorkbench
import unittest


class VerificationScenarioTests(unittest.TestCase):
    def test_verification_fixture_replays_cleanly(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "verification.sqlite3", configure, ACTIONS, REPLAY_ACTIONS)
        result = play(app, load_steps(FIXTURE_DIRECTORY / "verification.json"))
        self.assertEqual(result["passed"], 12)
        self.assertTrue(all(step["action"] in ACTIONS for step in result["steps"]))


class VerificationStatusTests(VerificationWorkbench):
    def test_status_reports_suspensions_reinspections_and_borrowability(self):
        self.register("bench-1")
        self.record([
            {"order_id": "o1", "box": "box-a", "bench": "bench-1",
             "start_at": 100, "end_at": 104, "ticks": 2},
            {"order_id": "o2", "box": "box-a", "bench": "bench-1",
             "start_at": 105, "end_at": 108, "ticks": 1},
        ])
        status = self.call("inspect-verification-status", box="box-a", bench="bench-1")
        self.assertFalse(status["borrowable"])
        self.assertEqual(status["blocking_reason"], "misbeat_open")
        self.assertTrue(status["bench_status"]["registered"])
        self.assertFalse(status["bench_status"]["suspended"])
        self.assertEqual(len(status["misbeats"]), 1)

    def test_certificate_filtering_and_unknown_box_lending(self):
        self.register("bench-1")
        self.certificate("c1", "box-a", "bench-1")
        self.assertEqual(
            self.call("list-conformity-certificates", status="in_use")["certificates"][0]["certificate_id"],
            "c1")
        with self.assertRaises(ServiceError) as failure:
            self.call("lend-counter-box", box="ghost", requested_at=4200)
        self.assertEqual(failure.exception.code, "no_valid_certificate")

    def test_reapply_disposition_is_idempotent_on_identical_input(self):
        self.register("bench-1")
        self.record([
            {"order_id": "o1", "box": "box-a", "bench": "bench-1",
             "start_at": 100, "end_at": 104, "ticks": 2},
            {"order_id": "o2", "box": "box-a", "bench": "bench-1",
             "start_at": 105, "end_at": 108, "ticks": 1},
        ])
        self.certificate("c1", "box-a", "bench-1")
        first = self.call("apply-misbeat-disposition", operator="lead", applied_at=4000,
                          stopped_boxes=[], stopped_benches=["bench-1"])
        self.assertEqual(first["revoked_count"], 1)
        # The certificate is already revoked, so re-applying the same disposition revokes none.
        second = self.call("apply-misbeat-disposition", operator="lead", applied_at=4100,
                           stopped_boxes=[], stopped_benches=["bench-1"])
        self.assertEqual(second["revoked_count"], 0)
        rows = self.call("list-conformity-certificates")["certificates"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "revoked")

    def test_identical_batch_replays_but_changed_evidence_conflicts_and_registration_defaults_time(self):
        self.register("bench-1")
        order = {"order_id": "o1", "box": "box-a", "bench": "bench-1",
                 "start_at": 100, "end_at": 104, "ticks": 2}
        first = self.record([order])
        replayed = self.record([order])
        self.assertEqual(replayed["misbeat_count"], first["misbeat_count"])
        # The replay must not have duplicated the stored order.
        self.assertEqual(len(self.call("inspect-verification-status")["misbeats"]), 0)
        changed = {**order, "ticks": 3}
        with self.assertRaises(ServiceError) as failure:
            self.record([changed])
        self.assertEqual(failure.exception.code, "order_conflict")
        partial = [order, {"order_id": "o2", "box": "box-a", "bench": "bench-1",
                           "start_at": 104, "end_at": 106, "ticks": 1}]
        with self.assertRaises(ServiceError) as failure:
            self.record(partial)
        self.assertEqual(failure.exception.code, "order_conflict")
        # A bench registered without an explicit timestamp still appears in the status view.
        self.call("register-verification-bench", bench="bench-9")
        benches = {row["bench"] for row in self.call("inspect-verification-status")["benches"]}
        self.assertIn("bench-9", benches)

    def test_reinspection_status_exposes_healthy_flag(self):
        self.register("bench-1")
        self.call("record-bench-reinspection", bench="bench-1", reinspected_at=5000, healthy=True)
        view = self.call("inspect-verification-status", bench="bench-1")
        self.assertTrue(view["bench_status"]["reinspected"])
        self.assertEqual(view["reinspected_benches"][0]["healthy"], 1)


if __name__ == "__main__":
    unittest.main()
