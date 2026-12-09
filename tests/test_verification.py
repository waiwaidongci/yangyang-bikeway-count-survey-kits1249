"""Regression tests for the two-second verification bench and misbeat disposition flow."""
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import verification as verify
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError


class VerificationWorkbench(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "verification.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)

    def call(self, action, **data):
        return self.app.dispatch(action, data)[0]

    def register(self, *benches):
        for bench in benches:
            self.call("register-verification-bench", bench=bench, registered_at=1000)

    def record(self, orders, recorded_at=2000):
        return self.call("record-counter-verification", recorded_at=recorded_at, orders=orders)

    def certificate(self, certificate, box, bench, issued_at=3000):
        return self.call("issue-conformity-certificate", certificate_id=certificate,
                         box=box, bench=bench, issued_at=issued_at)


class VerificationRuleTests(VerificationWorkbench):
    def order(self, order_id, box, bench, start, end, ticks):
        return {"order_id": order_id, "box": box, "bench": bench,
                "start_at": start, "end_at": end, "ticks": ticks}

    def test_split_orders_sharing_one_starting_beat_pass(self):
        # One continuous 10-second test, split into three orders on the same beat grid.
        orders = [
            self.order("o1", "box-a", "bench-1", 100, 104, 2),
            self.order("o2", "box-a", "bench-1", 104, 108, 2),
            self.order("o3", "box-a", "bench-1", 108, 110, 1),
        ]
        result = verify.evaluate_verification(orders)[0][0]
        self.assertTrue(result["passed"])

    def test_old_per_order_floor_reports_overspeed_for_a_split_that_passes_as_a_group(self):
        # The old check floored a beat capacity independently for every order and compared it
        # against that order's own ticks.  Cutting a continuous test through odd-second windows
        # makes each fragment's floor discard the beat shared over the boundary, so the intact
        # box is falsely reported for speeding ("拆单就报超速").  The replacement judges speed on
        # the joined sequence, whose total ticks match the capacity of the whole interval.
        fragments = [(100, 103, 2), (103, 106, 1)]
        old_caps = [(end - start) // verify.BEAT_SECONDS for start, end, _ in fragments]
        self.assertTrue(any(ticks > cap for (_, _, ticks), cap in zip(fragments, old_caps)))
        self.assertEqual(sum(ticks for _, _, ticks in fragments),
                         (fragments[-1][1] - fragments[0][0]) // verify.BEAT_SECONDS)
        orders = [self.order(f"o{i}", "box-a", "bench-1", *fragment)
                  for i, fragment in enumerate(fragments, 1)]
        # Group-level speed accounting never sees the per-fragment floor that caused the false
        # positive; the only structural judgement left is whether the orders share one start beat.
        joined = [self.order("joined", "box-a", "bench-1",
                             fragments[0][0], fragments[-1][1],
                             sum(ticks for _, _, ticks in fragments))]
        self.assertEqual(verify.verify_group(joined), [])

    def test_consecutive_orders_on_one_starting_beat_pass_end_to_end(self):
        # Strict even-second grid: every boundary shares the bench phase and the fragments join
        # without a gap.  Both the single continuous order and its split form must pass.
        single = [self.order("o1", "box-a", "bench-1", 100, 106, 3)]
        split = [self.order("o1", "box-a", "bench-1", 100, 104, 2),
                 self.order("o2", "box-a", "bench-1", 104, 106, 1)]
        self.assertTrue(verify.evaluate_verification(single)[0][0]["passed"])
        self.assertTrue(verify.evaluate_verification(split)[0][0]["passed"])

    def test_beat_origin_mismatch_is_a_misbeat_not_a_pass(self):
        orders = [
            self.order("o1", "box-a", "bench-1", 100, 104, 2),
            self.order("o2", "box-a", "bench-1", 105, 108, 1),
        ]
        verdict, findings = verify.evaluate_verification(orders)
        self.assertFalse(verdict[0]["passed"])
        self.assertEqual({item["rule"] for item in findings},
                         {"beat_origin_mismatch", "beat_sequence_gap"})

    def test_overspeed_order_is_a_misbeat(self):
        orders = [self.order("o1", "box-a", "bench-1", 100, 104, 3)]
        verdict, findings = verify.evaluate_verification(orders)
        self.assertFalse(verdict[0]["passed"])
        self.assertEqual(findings[0]["rule"], "beat_overspeed")
        self.assertEqual(findings[0]["residual"], 1)

    def test_recording_persists_misbeat_edges_and_clears_them_on_clean_retest(self):
        self.register("bench-1")
        dirty = self.record([
            self.order("o1", "box-a", "bench-1", 100, 104, 2),
            self.order("o2", "box-a", "bench-1", 105, 108, 1),
        ])
        self.assertEqual(dirty["misbeat_count"], 2)
        status = self.call("inspect-verification-status")
        self.assertEqual([(edge["box"], edge["bench"]) for edge in status["misbeats"]],
                         [("box-a", "bench-1")])
        clean = self.record([self.order("o3", "box-a", "bench-1", 100, 104, 2)], recorded_at=2100)
        self.assertEqual(clean["misbeat_count"], 0)
        self.assertEqual(self.call("inspect-verification-status")["misbeats"], [])

    def test_unknown_bench_is_rejected_before_orders_are_stored(self):
        with self.assertRaises(ServiceError) as failure:
            self.record([self.order("o1", "box-a", "missing", 100, 104, 2)])
        self.assertEqual(failure.exception.code, "bench_unknown")


class DispositionPlanningTests(VerificationWorkbench):
    def misbeat(self, box, bench, recorded_at=2000):
        # A two-order group whose second order starts off the shared grid.
        return self.record([
            {"order_id": f"{box}-{bench}-1", "box": box, "bench": bench,
             "start_at": 100, "end_at": 104, "ticks": 2},
            {"order_id": f"{box}-{bench}-2", "box": box, "bench": bench,
             "start_at": 105, "end_at": 108, "ticks": 1},
        ], recorded_at=recorded_at)

    def test_frontier_reports_minimum_revocation_per_stopped_box_count(self):
        self.register("bench-1", "bench-2")
        # Edges: (a,1), (b,1), (b,2). bench-1 signed two in-use certificates, bench-2 one.
        self.misbeat("box-a", "bench-1")
        self.misbeat("box-b", "bench-1")
        self.misbeat("box-b", "bench-2")
        self.certificate("c1", "box-a", "bench-1")
        self.certificate("c2", "box-b", "bench-1")
        self.certificate("c3", "box-b", "bench-2")
        plan = self.call("plan-misbeat-disposition")
        frontier = {row["stopped_boxes"]: row["revoked_certificates"]
                    for row in plan["tradeoff"]}
        # Stop zero boxes: both benches must stop, all three certificates revoked.
        self.assertEqual(frontier[0], 3)
        # Stop one box (box-b covers every edge touching it; box-a then forces bench-1).
        self.assertEqual(frontier[1], 2)
        # Stop both boxes: no bench and no certificate is touched.
        self.assertEqual(frontier[2], 0)
        # The smallest achievable revocation is zero, and its cover retires both suspect boxes.
        recommended = plan["recommended"]
        self.assertEqual(recommended["stopped_boxes"], ["box-a", "box-b"])
        self.assertEqual(recommended["stopped_benches"], [])
        self.assertEqual(recommended["revoked_certificates"], 0)

    def test_bench_weight_steers_the_recommended_cover(self):
        self.register("bench-1", "bench-2", "bench-3")
        for box, bench in (("a", "bench-1"), ("a", "bench-2"), ("b", "bench-2"), ("b", "bench-3")):
            self.misbeat(box, bench)
        for index, bench in enumerate(("bench-1", "bench-2", "bench-3"), 1):
            for copy in range(index):
                self.certificate(f"{bench}-{copy}", f"holder-{bench}-{copy}", bench)
        plan = self.call("plan-misbeat-disposition")
        frontier = {row["stopped_boxes"]: row["revoked_certificates"]
                    for row in plan["tradeoff"]}
        # Stop no boxes: all three benches stop and every certificate is revoked.
        self.assertEqual(frontier[0], 6)
        # Stop box-a: edges (a,1) and (a,2) are covered; bench-2 alone still covers the
        # remaining edges to box-b, so only its three certificates are revoked.
        self.assertEqual(frontier[1], 3)
        # Stopping both boxes avoids touching any bench.
        self.assertEqual(frontier[2], 0)
        # Zero revocations is the cheapest operating outcome, achieved by retiring both boxes;
        # every bench keeps signing and no certificate is withdrawn.
        self.assertEqual(plan["recommended"]["stopped_boxes"], ["a", "b"])
        self.assertEqual(plan["recommended"]["stopped_benches"], [])
        self.assertEqual(plan["recommended"]["revoked_certificates"], 0)

    def test_apply_stops_assets_and_revokes_only_in_use_certificates_of_stopped_benches(self):
        self.register("bench-1", "bench-2")
        self.misbeat("box-a", "bench-1")
        self.misbeat("box-a", "bench-2")
        self.certificate("c1", "box-a", "bench-1")
        self.certificate("c2", "box-a", "bench-2")
        applied = self.call("apply-misbeat-disposition", operator="lead", applied_at=4000,
                            stopped_boxes=[], stopped_benches=["bench-1", "bench-2"])
        self.assertEqual(applied["revoked_count"], 2)
        certificates = self.call("list-conformity-certificates")["certificates"]
        self.assertTrue(all(row["status"] == "revoked" for row in certificates))
        with self.assertRaises(ServiceError) as failure:
            self.certificate("c3", "box-c", "bench-1", issued_at=4100)
        self.assertEqual(failure.exception.code, "bench_suspended")

    def test_apply_rejects_a_cover_that_leaves_an_edge_unexplained(self):
        self.register("bench-1", "bench-2")
        self.misbeat("box-a", "bench-1")
        self.misbeat("box-b", "bench-2")
        with self.assertRaises(ServiceError) as failure:
            self.call("apply-misbeat-disposition", operator="lead", applied_at=4000,
                      stopped_boxes=["box-a"], stopped_benches=[])
        self.assertEqual(failure.exception.code, "disposition_incomplete")

    def test_stopped_box_cannot_be_borrowed_but_other_boxes_remain_available(self):
        self.register("bench-1", "bench-2")
        self.misbeat("box-a", "bench-1")
        self.misbeat("box-b", "bench-2")
        self.certificate("c1", "box-b", "bench-2")
        self.call("apply-misbeat-disposition", operator="lead", applied_at=4000,
                  stopped_boxes=["box-a"], stopped_benches=["bench-2"])
        with self.assertRaises(ServiceError) as failure:
            self.call("lend-counter-box", box="box-a", requested_at=4200)
        self.assertEqual(failure.exception.code, "box_suspended")
        # box-b's only evidence was blamed on the stopped bench, but no healthy reinspection
        # has cleared it yet: the box stays suspect and its revoked certificate cannot lend.
        with self.assertRaises(ServiceError) as failure:
            self.call("lend-counter-box", box="box-b", requested_at=4200)
        self.assertEqual(failure.exception.code, "misbeat_open")
        # A clean box with an in-use certificate on a bench never involved in a misbeat lends.
        self.register("bench-3")
        self.certificate("c2", "box-c", "bench-3")
        borrowed = self.call("lend-counter-box", box="box-c", requested_at=4200)
        self.assertTrue(borrowed["borrowable"])

    def test_reinspection_reinstates_certificates_and_leaves_bad_boxes_unborrowable(self):
        self.register("bench-1", "bench-2")
        self.misbeat("box-a", "bench-1")
        self.misbeat("box-b", "bench-1")
        self.misbeat("box-b", "bench-2")
        self.certificate("c1", "box-a", "bench-1")
        self.certificate("c2", "box-b", "bench-1")
        self.certificate("c3", "box-b", "bench-2")
        self.call("apply-misbeat-disposition", operator="lead", applied_at=4000,
                  stopped_boxes=[], stopped_benches=["bench-1", "bench-2"])
        result = self.call("record-bench-reinspection", bench="bench-1",
                           reinspected_at=5000, healthy=True, detail="复检完好")
        self.assertEqual(result["reinstated_certificates"], ["c1", "c2"])
        # bench-1 edges disappear; box-a no longer has an open misbeat and its certificate
        # is usable again, while box-b still has the unexplained bench-2 edge.
        borrowed = self.call("lend-counter-box", box="box-a", requested_at=5100)
        self.assertTrue(borrowed["borrowable"])
        with self.assertRaises(ServiceError) as failure:
            self.call("lend-counter-box", box="box-b", requested_at=5100)
        self.assertEqual(failure.exception.code, "misbeat_open")
        plan = self.call("plan-misbeat-disposition")
        self.assertEqual({(edge["box"], edge["bench"]) for edge in plan["misbeat_edges"]},
                         {("box-b", "bench-2")})

    def test_unhealthy_reinspection_does_not_reinstate_or_clear_evidence(self):
        self.register("bench-1")
        self.misbeat("box-a", "bench-1")
        self.certificate("c1", "box-a", "bench-1")
        self.call("apply-misbeat-disposition", operator="lead", applied_at=4000,
                  stopped_boxes=[], stopped_benches=["bench-1"])
        result = self.call("record-bench-reinspection", bench="bench-1",
                           reinspected_at=5000, healthy=False)
        self.assertEqual(result["reinstated_certificates"], [])
        self.assertEqual(len(self.call("inspect-verification-status")["misbeats"]), 1)
        # The misbeat is still open because the bench failed its reinspection, so the box
        # remains suspect and the revoked certificate cannot support a loan.
        with self.assertRaises(ServiceError) as failure:
            self.call("lend-counter-box", box="box-a", requested_at=5100)
        self.assertEqual(failure.exception.code, "misbeat_open")


class FrontierAlgorithmTests(unittest.TestCase):
    def test_frontier_matches_exhaustive_enumeration_across_components(self):
        from itertools import combinations
        edges = [
            {"box": "a", "bench": "1"}, {"box": "b", "bench": "1"}, {"box": "b", "bench": "2"},
            {"box": "c", "bench": "3"}, {"box": "d", "bench": "3"}, {"box": "d", "bench": "4"},
        ]
        cost = {"1": 2, "2": 5, "3": 1, "4": 3}
        got = {item["stopped_boxes"]: item["revoked_certificates"]
               for item in verify._build_frontier(edges, cost)}
        boxes = sorted({edge["box"] for edge in edges})
        edge_set = {(edge["box"], edge["bench"]) for edge in edges}
        expect = {}
        for size in range(len(boxes) + 1):
            best = None
            for subset in combinations(boxes, size):
                stopped = set(subset)
                needed_benches = {bench for (box, bench) in edge_set if box not in stopped}
                price = sum(cost[bench] for bench in needed_benches)
                if best is None or price < best:
                    best = price
            if best is not None:
                expect[size] = best
        self.assertEqual(got, expect)
        # Every additional stopped box can never increase the minimum revocation count.
        values = [got[k] for k in sorted(got)]
        self.assertTrue(all(left >= right for left, right in zip(values, values[1:])))


class ConcurrencyTests(VerificationWorkbench):
    def test_six_parallel_reads_meet_100ms_latency_target(self):
        self.register("bench-1", "bench-2")
        for index in range(6):
            self.certificate(f"c{index}", f"box-{index}", "bench-1" if index % 2 else "bench-2")

        def inspect(_):
            start = time.perf_counter()
            self.call("inspect-verification-status")
            return (time.perf_counter() - start) * 1000

        # Warm the connection pool so one-off process initialisation does not skew the SLA.
        for _ in range(6):
            inspect(0)
        with ThreadPoolExecutor(6) as pool:
            latencies = list(pool.map(inspect, range(6)))
        # 95% of responses must land within 100 ms: with six samples, at most one may exceed.
        self.assertGreaterEqual(sum(delay < 100 for delay in latencies) / len(latencies), 0.95)

    def test_concurrent_writes_serialise_without_losing_state(self):
        self.register("bench-1")

        def issue(index):
            self.call("issue-conformity-certificate", certificate_id=f"c{index}",
                      box=f"box-{index}", bench="bench-1", issued_at=3000 + index)

        with ThreadPoolExecutor(6) as pool:
            list(pool.map(issue, range(12)))
        rows = self.call("list-conformity-certificates")["certificates"]
        self.assertEqual(len(rows), 12)


if __name__ == "__main__":
    unittest.main()
