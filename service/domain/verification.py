"""Two-second verification bench checks, misbeat root-cause planning and certificate handling.

A verification bench emits one beat every ``BEAT_SECONDS`` seconds.  A counter box is tested
on one bench through one or more consecutive orders.  The whole box only passes when every
order on that bench lines up on the same starting beat: the order boundaries sit on the
bench's beat grid, follow one another without a gap or overlap, and never record more beats
than the elapsed time allows.

The old per-order check divided an interval into an integer number of beats separately for
every order.  Splitting one continuous test into two orders then made each fragment look
over capacity (each fragment lost its fractional beat), so an intact box was reported for
speeding.  Comparing the orders as one continuous, grid-aligned sequence fixes that.

A misbeat is an edge between one box and one bench: either the box or the bench is faulty.
Stopping a bench revokes every in-use certificate it signed; stopping a box only removes a
borrowable unit.  ``plan_disposition`` enumerates, for every number of stopped boxes, the
smallest number of certificates that must be revoked (a weighted vertex-cover frontier over
the box/bench bipartite evidence graph).
"""
from collections import defaultdict
import json

from ..codec import encode
from ..errors import ServiceError
from . import inventory as inputs


BEAT_SECONDS = 2
MAX_ORDERS = 80

ORDER_FIELDS = ("order_id", "box", "bench", "start_at", "end_at", "ticks")


# ------------------------------------------------------------------------------------------
# Validation and the corrected verification rule
# ------------------------------------------------------------------------------------------

def bench_input(data):
    inputs.fields(data, ("bench",), ("note", "registered_at"))
    bench = inputs.token(data["bench"], "bench")
    note = inputs.text(data["note"], "note", 180) if "note" in data else None
    return {"bench": bench, "note": note}


def order_input(data):
    inputs.fields(data, ORDER_FIELDS)
    row = {name: inputs.token(data[name], name) for name in ("order_id", "box", "bench")}
    start = inputs.timestamp(data["start_at"], "start_at")
    end = inputs.timestamp(data["end_at"], "end_at")
    if not 0 < end - start <= 86400 * 90:
        raise ValueError("Supply a nonempty verification interval of at most 90 days")
    # An off-grid start is not malformed input: it is itself misbeat evidence, so the
    # verifier (beat_origin_mismatch) judges it rather than the admission layer.
    row["ticks"] = inputs.number(data["ticks"], "ticks", 0, 500000)
    return row | {"start_at": start, "end_at": end}


def beat_capacity(start, end):
    """Beats a healthy bench produces on a closed-open interval aligned to the beat grid."""
    return (end - start) // BEAT_SECONDS


def verify_group(orders):
    """Check one (box, bench) group of consecutive orders.

    Returns a list of misbeat findings.  An empty list means the box passes on this bench:
    every order shares one starting beat, the sequence is continuous and the group as a whole
    never records more beats than the elapsed time allows.

    Speed is judged on the joined sequence rather than per order: a beat produced on a shared
    boundary cannot be charged to either fragment's independently floored capacity, which is
    exactly the division that made a split but intact test report a false overspeed.
    """
    findings = []
    ordered = sorted(orders, key=lambda row: (row["start_at"], row["order_id"]))
    first = ordered[0]
    phase = first["start_at"] % BEAT_SECONDS
    previous_end = first["start_at"]
    for row in ordered:
        witnesses = {"box": row["box"], "bench": row["bench"], "order_id": row["order_id"],
                     "start_at": row["start_at"], "end_at": row["end_at"], "ticks": row["ticks"],
                     "beat_seconds": BEAT_SECONDS}
        if row["start_at"] % BEAT_SECONDS != phase:
            findings.append({"rule": "beat_origin_mismatch", **witnesses,
                             "residual": (row["start_at"] - phase) % BEAT_SECONDS})
        if row["start_at"] != previous_end:
            findings.append({"rule": "beat_sequence_gap", **witnesses,
                             "residual": abs(row["start_at"] - previous_end)})
        previous_end = row["end_at"]
    total_ticks = sum(row["ticks"] for row in ordered)
    capacity = beat_capacity(first["start_at"], previous_end)
    if total_ticks > capacity:
        findings.append({"rule": "beat_overspeed", "box": first["box"], "bench": first["bench"],
                         "order_id": "+".join(row["order_id"] for row in ordered),
                         "start_at": first["start_at"], "end_at": previous_end,
                         "ticks": total_ticks, "beat_seconds": BEAT_SECONDS,
                         "residual": total_ticks - capacity, "capacity": capacity})
    return findings


def evaluate_verification(orders):
    """Group verification orders by (box, bench) and return per-group verdicts plus findings."""
    groups = defaultdict(list)
    for row in orders:
        groups[(row["box"], row["bench"])].append(row)
    verdicts, findings = [], []
    for (box, bench), items in sorted(groups.items()):
        group_findings = verify_group(items)
        verdicts.append({"box": box, "bench": bench, "orders": len(items),
                         "rules": sorted({item["rule"] for item in group_findings}),
                         "passed": not group_findings})
        findings.extend(group_findings)
    return verdicts, findings


# ------------------------------------------------------------------------------------------
# Schema
# ------------------------------------------------------------------------------------------

def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS verification_benches (
            bench TEXT PRIMARY KEY, note TEXT, created_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS verification_orders (
            order_id TEXT PRIMARY KEY, box TEXT NOT NULL, bench TEXT NOT NULL,
            start_at INTEGER NOT NULL, end_at INTEGER NOT NULL, ticks INTEGER NOT NULL,
            recorded_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS verification_misbeats (
            box TEXT NOT NULL, bench TEXT NOT NULL, rules TEXT NOT NULL,
            observed_at INTEGER NOT NULL, evidence TEXT NOT NULL,
            PRIMARY KEY(box, bench)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS misbeat_bench ON verification_misbeats(bench, observed_at)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS conformity_certificates (
            certificate_id TEXT PRIMARY KEY, box TEXT NOT NULL, bench TEXT NOT NULL,
            issued_at INTEGER NOT NULL, status TEXT NOT NULL CHECK(status IN ('in_use','revoked','reinstated')),
            revoked_at INTEGER, revoke_reason TEXT, reinstated_at INTEGER
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS certificate_box ON conformity_certificates(box, status)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS certificate_bench ON conformity_certificates(bench, status)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS asset_suspensions (
            asset TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('box','bench')),
            reason TEXT NOT NULL, suspended_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS bench_reinspections (
            bench TEXT PRIMARY KEY, reinspected_at INTEGER NOT NULL, detail TEXT,
            healthy INTEGER NOT NULL
        )
    """)


# ------------------------------------------------------------------------------------------
# Small read helpers shared by every action
# ------------------------------------------------------------------------------------------

def require_bench(db, bench):
    if db.execute("SELECT 1 FROM verification_benches WHERE bench=?", (bench,)).fetchone() is None:
        raise ServiceError(404, "bench_unknown", "Register this verification bench first")


def is_suspended(db, asset):
    return db.execute("SELECT 1 FROM asset_suspensions WHERE asset=?", (asset,)).fetchone() is not None


def active_misbeats(db):
    """Current misbeat edges, dropping benches a late reinspection proved healthy."""
    edges = []
    rows = db.execute("SELECT box, bench, rules, observed_at, evidence FROM verification_misbeats").fetchall()
    for row in rows:
        cleared = db.execute(
            "SELECT 1 FROM bench_reinspections WHERE bench=? AND healthy=1 AND reinspected_at>=?",
            (row["bench"], row["observed_at"])).fetchone()
        if cleared:
            continue
        edges.append({"box": row["box"], "bench": row["bench"], "rules": json.loads(row["rules"]),
                      "observed_at": row["observed_at"], "evidence": json.loads(row["evidence"])})
    return edges


def certificate_load(db):
    """In-use certificate counts per bench, ignoring certificates already revoked."""
    load = defaultdict(int)
    rows = db.execute("""
        SELECT bench, count(*) AS amount FROM conformity_certificates
        WHERE status='in_use' GROUP BY bench
    """)
    for row in rows:
        load[row["bench"]] = row["amount"]
    return load


# ------------------------------------------------------------------------------------------
# Actions: benches and verification records
# ------------------------------------------------------------------------------------------

def register_bench(db, data):
    parsed = bench_input(data)
    at = inputs.number(data["registered_at"], "registered_at", 0, inputs.MAX_AT) if "registered_at" in data else 0
    previous = db.execute("SELECT note FROM verification_benches WHERE bench=?", (parsed["bench"],)).fetchone()
    if previous:
        return {"bench": parsed["bench"], "note": previous["note"]}
    db.execute("INSERT INTO verification_benches VALUES (?, ?, ?)", (parsed["bench"], parsed["note"], at))
    return {"bench": parsed["bench"], "note": parsed["note"]}


def record_verification(db, data):
    inputs.fields(data, ("recorded_at", "orders"))
    at = inputs.timestamp(data["recorded_at"], "recorded_at")
    raw = data["orders"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_ORDERS:
        raise ValueError(f"orders must be an array of 1–{MAX_ORDERS} records")
    orders, identities = [], set()
    for value in raw:
        row = order_input(value)
        if row["order_id"] in identities:
            raise ValueError("Verification order identities must be distinct")
        identities.add(row["order_id"])
        require_bench(db, row["bench"])
        orders.append(row)
    placeholders = ",".join("?" for _ in orders)
    existing_rows = db.execute(
        f"SELECT order_id, box, bench, start_at, end_at, ticks FROM verification_orders "
        f"WHERE order_id IN ({placeholders})",
        [row["order_id"] for row in orders]).fetchall()
    if existing_rows:
        # Domain-level idempotency, mirroring measurement-frame revision replay: a batch whose
        # orders were all recorded with identical payloads replays; any mismatch is a conflict.
        if len(existing_rows) != len(orders):
            raise ServiceError(409, "order_conflict",
                               "Some verification orders already exist while others are new")
        stored = {row["order_id"]: dict(row) for row in existing_rows}
        for row in orders:
            if stored.get(row["order_id"]) != row:
                raise ServiceError(409, "order_conflict",
                                   f"Verification order {row['order_id']} already records different evidence")
        verdicts, findings = evaluate_verification(orders)
        return {"recorded_at": at, "order_count": len(orders),
                "passed": [item for item in verdicts if item["passed"]],
                "misbeats": [item for item in verdicts if not item["passed"]],
                "findings": findings, "misbeat_count": len(findings)}
    verdicts, findings = evaluate_verification(orders)
    for row in orders:
        db.execute("INSERT INTO verification_orders VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (row["order_id"], row["box"], row["bench"], row["start_at"],
                    row["end_at"], row["ticks"], at))
    # A clean re-test on the same pair closes the earlier misbeat; a dirty one refreshes it.
    for verdict in verdicts:
        key = (verdict["box"], verdict["bench"])
        if verdict["passed"]:
            db.execute("DELETE FROM verification_misbeats WHERE box=? AND bench=?", key)
            continue
        evidence = [item for item in findings if (item["box"], item["bench"]) == key]
        db.execute("""
            INSERT INTO verification_misbeats VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(box, bench) DO UPDATE SET rules=excluded.rules,
                observed_at=excluded.observed_at, evidence=excluded.evidence
        """, (verdict["box"], verdict["bench"], encode(verdict["rules"]), at, encode(evidence)))
    return {"recorded_at": at, "order_count": len(orders),
            "passed": [item for item in verdicts if item["passed"]],
            "misbeats": [item for item in verdicts if not item["passed"]],
            "findings": findings, "misbeat_count": len(findings)}


# ------------------------------------------------------------------------------------------
# Certificates
# ------------------------------------------------------------------------------------------

def issue_certificate(db, data):
    inputs.fields(data, ("certificate_id", "box", "bench", "issued_at"))
    certificate = inputs.token(data["certificate_id"], "certificate_id")
    box = inputs.token(data["box"], "box")
    bench = inputs.token(data["bench"], "bench")
    at = inputs.timestamp(data["issued_at"], "issued_at")
    require_bench(db, bench)
    previous = db.execute("SELECT status FROM conformity_certificates WHERE certificate_id=?",
                          (certificate,)).fetchone()
    if previous:
        return {"certificate_id": certificate, "box": box, "bench": bench,
                "status": previous["status"]}
    if is_suspended(db, bench):
        raise ServiceError(409, "bench_suspended", "A stopped bench cannot sign new certificates")
    if is_suspended(db, box):
        raise ServiceError(409, "box_suspended", "A stopped box cannot receive a certificate")
    db.execute("INSERT INTO conformity_certificates VALUES (?, ?, ?, ?, 'in_use', NULL, NULL, NULL)",
               (certificate, box, bench, at))
    return {"certificate_id": certificate, "box": box, "bench": bench, "status": "in_use"}


def list_certificates(db, data):
    inputs.fields(data, (), ("box", "bench", "status"))
    clauses, parameters = [], []
    for name in ("box", "bench"):
        if name in data:
            clauses.append(f"{name}=?")
            parameters.append(inputs.token(data[name], name))
    if "status" in data:
        status = inputs.token(data["status"], "status")
        if status not in ("in_use", "revoked", "reinstated"):
            raise ValueError("status must be in_use, revoked or reinstated")
        clauses.append("status=?")
        parameters.append(status)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.execute(
        "SELECT certificate_id, box, bench, issued_at, status, revoked_at, revoke_reason, reinstated_at "
        "FROM conformity_certificates" + where + " ORDER BY certificate_id", parameters)
    return {"certificates": [dict(row) for row in rows]}


# ------------------------------------------------------------------------------------------
# Weighted vertex-cover frontier over the misbeat bipartite graph
# ------------------------------------------------------------------------------------------

def _components(edges):
    """Split the box/bench evidence graph into connected components (bipartite BFS)."""
    adjacency = defaultdict(set)
    for edge in edges:
        adjacency[("box", edge["box"])].add(("bench", edge["bench"]))
        adjacency[("bench", edge["bench"])].add(("box", edge["box"]))
    seen, components = set(), []
    for node in sorted(adjacency):
        if node in seen:
            continue
        stack, boxes, benches = [node], set(), set()
        while stack:
            kind, identity = stack.pop()
            if (kind, identity) in seen:
                continue
            seen.add((kind, identity))
            (boxes if kind == "box" else benches).add(identity)
            stack.extend(adjacency[(kind, identity)] - seen)
        components.append((sorted(boxes), sorted(benches)))
    return components


def _component_covers(boxes, benches, edge_set, bench_cost):
    """Every minimum-cost cover of one component, keyed by the number of boxes stopped."""
    best = {}

    def search(index, covered, stopped, cost):
        if index == len(boxes):
            current = best.get(len(stopped))
            candidate = (cost, tuple(sorted(stopped)), tuple(sorted(covered)))
            if current is None or candidate < current:
                best[len(stopped)] = candidate
            return
        box = boxes[index]
        # Keep the box: every still-uncovered neighbour bench has to be stopped instead.
        extra = frozenset(bench for bench in benches
                          if (box, bench) in edge_set and bench not in covered)
        search(index + 1, covered | extra, stopped,
               cost + sum(bench_cost[bench] for bench in extra))
        # Stop the box, covering all of its incident edges.
        search(index + 1, covered, stopped | {box}, cost)

    search(0, frozenset(), frozenset(), 0)
    return best


def _build_frontier(edges, bench_cost):
    """Convolve component frontiers into one deterministic global frontier with covers."""
    edge_set = {(edge["box"], edge["bench"]) for edge in edges}
    # Each entry: stopped-box count -> (cost, stopped boxes tuple, stopped benches tuple).
    frontier = {0: (0, (), ())}
    for boxes, benches in _components(edges):
        local = _component_covers(boxes, benches, edge_set, bench_cost)
        merged = {}
        for before_count, (before_cost, before_boxes, before_benches) in frontier.items():
            for inside_count, (inside_cost, inside_boxes, inside_benches) in local.items():
                count = before_count + inside_count
                candidate = (before_cost + inside_cost,
                             tuple(sorted(set(before_boxes) | set(inside_boxes))),
                             tuple(sorted(set(before_benches) | set(inside_benches))))
                if count not in merged or candidate < merged[count]:
                    merged[count] = candidate
        frontier = merged
    return [{"stopped_boxes": count, "revoked_certificates": cost,
             "cover_boxes": list(cover_boxes), "cover_benches": list(cover_benches)}
            for count, (cost, cover_boxes, cover_benches) in sorted(frontier.items())]


def plan_disposition(db, data):
    inputs.fields(data, (), ("limit",))
    limit = inputs.number(data.get("limit", 40), "limit", 1, 100)
    edges = active_misbeats(db)
    bench_cost = certificate_load(db)
    frontier = _build_frontier(edges, bench_cost)
    # The operating cost is the number of revoked certificates.  Among covers with the same
    # cost we keep the fewest boxes out of service, so the recommendation sits on the
    # smallest achievable revocation count (the leftmost point at that height).
    minimum_cost = min(item["revoked_certificates"] for item in frontier)
    chosen = next(item for item in frontier if item["revoked_certificates"] == minimum_cost)
    tradeoff = [{"stopped_boxes": item["stopped_boxes"],
                 "revoked_certificates": item["revoked_certificates"]} for item in frontier]
    return {"misbeat_edges": edges,
            "bench_certificate_load": {bench: bench_cost[bench] for bench in sorted(bench_cost)},
            "tradeoff": tradeoff[:limit],
            "recommended": {"stopped_boxes": chosen["cover_boxes"],
                            "stopped_benches": chosen["cover_benches"],
                            "revoked_certificates": chosen["revoked_certificates"],
                            "stopped_box_count": chosen["stopped_boxes"]}}


def apply_disposition(db, data):
    inputs.fields(data, ("operator", "applied_at", "stopped_boxes", "stopped_benches"))
    operator = inputs.token(data["operator"], "operator")
    at = inputs.timestamp(data["applied_at"], "applied_at")
    stopped_boxes = _asset_list(data["stopped_boxes"], "stopped_boxes")
    stopped_benches = _asset_list(data["stopped_benches"], "stopped_benches")
    edges = active_misbeats(db)
    edge_set = {(edge["box"], edge["bench"]) for edge in edges}
    unknown_benches = {bench for bench in stopped_benches
                       if db.execute("SELECT 1 FROM verification_benches WHERE bench=?", (bench,)).fetchone() is None}
    if unknown_benches:
        raise ServiceError(404, "bench_unknown", f"Unknown benches: {sorted(unknown_benches)}")
    for box, bench in edge_set:
        if box not in stopped_boxes and bench not in stopped_benches:
            raise ServiceError(422, "disposition_incomplete",
                               f"Misbeat {box} on {bench} is explained by neither a stopped box nor a stopped bench")
    revoked = []
    for bench in stopped_benches:
        if db.execute(
            "SELECT 1 FROM bench_reinspections WHERE bench=? AND healthy=1", (bench,)).fetchone():
            raise ServiceError(409, "bench_certified",
                               f"Bench {bench} was reinspected and proven healthy; it cannot explain a misbeat")
        db.execute("""
            INSERT INTO asset_suspensions VALUES (?, 'bench', ?, ?)
            ON CONFLICT(asset) DO UPDATE SET reason=excluded.reason
        """, (bench, f"misbeat disposition by {operator}", at))
        rows = db.execute(
            "SELECT certificate_id FROM conformity_certificates WHERE bench=? AND status='in_use'", (bench,))
        for row in rows:
            db.execute("""
                UPDATE conformity_certificates SET status='revoked', revoked_at=?,
                    revoke_reason='bench_stopped' WHERE certificate_id=?
            """, (at, row["certificate_id"]))
            revoked.append(row["certificate_id"])
    for box in stopped_boxes:
        db.execute("""
            INSERT INTO asset_suspensions VALUES (?, 'box', ?, ?)
            ON CONFLICT(asset) DO UPDATE SET reason=excluded.reason
        """, (box, f"misbeat disposition by {operator}", at))
    return {"operator": operator, "applied_at": at,
            "stopped_boxes": sorted(stopped_boxes), "stopped_benches": sorted(stopped_benches),
            "revoked_certificates": sorted(revoked), "revoked_count": len(revoked)}


def _asset_list(value, name):
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{name} must be an array of identifiers")
    parsed = [inputs.token(item, name) for item in value]
    if len(set(parsed)) != len(parsed):
        raise ValueError(f"{name} contains duplicates")
    return set(parsed)


# ------------------------------------------------------------------------------------------
# Late reinspection and borrowing
# ------------------------------------------------------------------------------------------

def reinspect_bench(db, data):
    inputs.fields(data, ("bench", "reinspected_at"), ("detail", "healthy"))
    bench = inputs.token(data["bench"], "bench")
    at = inputs.timestamp(data["reinspected_at"], "reinspected_at")
    require_bench(db, bench)
    healthy = data.get("healthy", True)
    if type(healthy) is not bool:
        raise ValueError("healthy must be true or false")
    detail = inputs.text(data["detail"], "detail", 180) if "detail" in data else None
    previous = db.execute(
        "SELECT reinspected_at, healthy FROM bench_reinspections WHERE bench=?", (bench,)).fetchone()
    if previous and previous["reinspected_at"] >= at:
        return {"bench": bench, "healthy": bool(previous["healthy"]), "reinstated_certificates": []}
    db.execute("""
        INSERT INTO bench_reinspections VALUES (?, ?, ?, ?)
        ON CONFLICT(bench) DO UPDATE SET reinspected_at=excluded.reinspected_at,
            detail=excluded.detail, healthy=excluded.healthy
    """, (bench, at, detail, 1 if healthy else 0))
    reinstated = []
    if healthy:
        # Every misbeat blamed on a now-proven-healthy bench points back at its box instead.
        db.execute("DELETE FROM verification_misbeats WHERE bench=?", (bench,))
        db.execute("DELETE FROM asset_suspensions WHERE asset=? AND kind='bench'", (bench,))
        rows = db.execute("""
            SELECT certificate_id FROM conformity_certificates
            WHERE bench=? AND status='revoked' AND revoke_reason='bench_stopped'
        """, (bench,))
        for row in rows:
            db.execute("""
                UPDATE conformity_certificates SET status='reinstated', reinstated_at=?,
                    revoked_at=NULL, revoke_reason=NULL WHERE certificate_id=?
            """, (at, row["certificate_id"]))
            reinstated.append(row["certificate_id"])
    return {"bench": bench, "healthy": healthy,
            "reinstated_certificates": sorted(reinstated)}


def _box_blocking_reason(db, box):
    if is_suspended(db, box):
        return "box_suspended"
    # An open misbeat on any not-yet-cleared bench means the box is still suspect.
    row = db.execute("""
        SELECT m.bench FROM verification_misbeats m
        WHERE m.box=? AND NOT EXISTS (
            SELECT 1 FROM bench_reinspections r
            WHERE r.bench=m.bench AND r.healthy=1 AND r.reinspected_at>=m.observed_at
        ) LIMIT 1
    """, (box,)).fetchone()
    if row:
        return "misbeat_open"
    return None


def lend_box(db, data):
    inputs.fields(data, ("box", "requested_at"))
    box = inputs.token(data["box"], "box")
    at = inputs.timestamp(data["requested_at"], "requested_at")
    reason = _box_blocking_reason(db, box)
    if reason:
        raise ServiceError(409, reason, f"Box {box} cannot be borrowed: {reason}")
    certificates = [dict(row) for row in db.execute("""
        SELECT certificate_id, bench, status FROM conformity_certificates
        WHERE box=? AND status IN ('in_use','reinstated') ORDER BY certificate_id
    """, (box,))]
    if not certificates:
        raise ServiceError(409, "no_valid_certificate", f"Box {box} holds no usable certificate")
    return {"box": box, "requested_at": at, "borrowable": True, "certificates": certificates}


def inspection_status(db, data):
    inputs.fields(data, (), ("box", "bench"))
    benches = [dict(row) for row in db.execute(
        "SELECT bench, note, created_at FROM verification_benches ORDER BY bench")]
    suspensions = [dict(row) for row in db.execute(
        "SELECT asset, kind, reason, suspended_at FROM asset_suspensions ORDER BY asset")]
    reinspections = [dict(row) for row in db.execute(
        "SELECT bench, reinspected_at, detail, healthy FROM bench_reinspections ORDER BY bench")]
    result = {"benches": benches, "suspended_assets": suspensions,
              "reinspected_benches": reinspections, "misbeats": active_misbeats(db)}
    if "box" in data:
        box = inputs.token(data["box"], "box")
        result["box"] = box
        result["borrowable"] = _box_blocking_reason(db, box) is None
        result["blocking_reason"] = _box_blocking_reason(db, box)
    if "bench" in data:
        bench = inputs.token(data["bench"], "bench")
        result["bench_status"] = {
            "bench": bench,
            "registered": db.execute("SELECT 1 FROM verification_benches WHERE bench=?", (bench,)).fetchone() is not None,
            "suspended": is_suspended(db, bench),
            "reinspected": db.execute("SELECT 1 FROM bench_reinspections WHERE bench=?", (bench,)).fetchone() is not None}
    return result


ACTIONS = {
    "register-verification-bench": register_bench,
    "record-counter-verification": record_verification,
    "issue-conformity-certificate": issue_certificate,
    "list-conformity-certificates": list_certificates,
    "plan-misbeat-disposition": plan_disposition,
    "apply-misbeat-disposition": apply_disposition,
    "record-bench-reinspection": reinspect_bench,
    "lend-counter-box": lend_box,
    "inspect-verification-status": inspection_status,
}
