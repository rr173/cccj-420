"""Tests for shuttle route enumeration and the three-level selection rule.

Hand-written cases pin the exact objectives (earliest arrival -> fewest
legs -> lexicographically smallest trip-id sequence, same-minute
connections allowed), and a randomized brute-force oracle enumerates every
ordered trip sequence independently.
"""

from __future__ import annotations

import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from shuttle import routes as R


def trip(tid, frm, to, dep, arr, cap=5, status=R.TRIP_SCHEDULED):
    return {
        "id": tid, "from_counter": frm, "to_counter": to,
        "depart_minute": dep, "arrive_minute": arr,
        "capacity": cap, "status": status,
    }


class TestSelectionHandCases(unittest.TestCase):
    def test_earliest_arrival_beats_fewer_legs(self):
        # Two legs arrive at 30; a direct leg arrives later at 35.
        trips = [
            trip("T1", "A", "M", 10, 20),
            trip("T2", "M", "B", 20, 30),
            trip("T3", "A", "B", 12, 35),
        ]
        route = R.plan_route(origin="A", target="B", deadline=40, trips=trips, now=0)
        self.assertEqual([t["id"] for t in route], ["T1", "T2"])
        self.assertEqual(R.route_key(route), (30, 2, ("T1", "T2")))

    def test_same_arrival_prefers_fewer_legs(self):
        trips = [
            trip("T1", "A", "M", 10, 20),
            trip("T2", "M", "B", 20, 30),
            trip("T4", "A", "B", 0, 30, cap=1),
        ]
        route = R.plan_route(origin="A", target="B", deadline=30, trips=trips, now=0)
        self.assertEqual([t["id"] for t in route], ["T4"])

    def test_same_arrival_and_leg_count_prefers_lex_sequence(self):
        trips = [
            trip("T-A1", "A", "M1", 5, 10),
            trip("T-A2", "M1", "B", 10, 20),
            trip("T-B1", "A", "M2", 5, 10),
            trip("T-B2", "M2", "B", 10, 20),
        ]
        route = R.plan_route(origin="A", target="B", deadline=20, trips=trips, now=0)
        self.assertEqual([t["id"] for t in route], ["T-A1", "T-A2"])
        # Explicit lex ordering of the tied sequences.
        self.assertLess(("T-A1", "T-A2"), ("T-B1", "T-B2"))

    def test_dictionary_order_is_literal_string_order(self):
        # "T-2" < "T-10" in dictionary order even though 2 < 10 numerically.
        routes = [
            [trip("T-10", "A", "B", 1, 2)],
            [trip("T-2", "A", "B", 1, 2)],
        ]
        self.assertEqual(R.choose_route(routes)[0]["id"], "T-10")

    def test_same_minute_connection_is_allowed(self):
        trips = [
            trip("T1", "A", "M", 0, 5),
            trip("T2", "M", "B", 5, 10),  # depart == previous arrive
        ]
        route = R.plan_route(origin="A", target="B", deadline=10, trips=trips, now=0)
        self.assertEqual([t["id"] for t in route], ["T1", "T2"])

    def test_connection_too_tight_is_rejected(self):
        trips = [
            trip("T1", "A", "M", 0, 6),
            trip("T2", "M", "B", 5, 10),  # dep 5 < prev arrive 6
        ]
        self.assertIsNone(
            R.plan_route(origin="A", target="B", deadline=10, trips=trips, now=0)
        )

    def test_deadline_excludes_late_arrivals(self):
        trips = [trip("T1", "A", "B", 10, 40)]
        self.assertIsNone(
            R.plan_route(origin="A", target="B", deadline=39, trips=trips, now=0)
        )
        route = R.plan_route(origin="A", target="B", deadline=40, trips=trips, now=0)
        self.assertEqual(route[0]["id"], "T1")

    def test_only_scheduled_trips_are_used(self):
        trips = [
            trip("T1", "A", "B", 10, 20, status=R.TRIP_DEPARTED),
            trip("T2", "A", "B", 10, 20, status=R.TRIP_STOPPED),
            trip("T3", "A", "B", 10, 20),
        ]
        route = R.plan_route(origin="A", target="B", deadline=20, trips=trips, now=0)
        self.assertEqual(route[0]["id"], "T3")

    def test_departure_minute_before_current_clock_is_unusable(self):
        trips = [trip("T1", "A", "B", 5, 20)]
        self.assertIsNone(
            R.plan_route(origin="A", target="B", deadline=20, trips=trips, now=6)
        )
        # At the registered minute itself the trip is still departable.
        route = R.plan_route(origin="A", target="B", deadline=20, trips=trips, now=5)
        self.assertEqual(route[0]["id"], "T1")

    def test_capacity_and_occupancy_filter(self):
        trips = [trip("T1", "A", "B", 10, 20, cap=1)]
        # One seat already reserved -> full.
        self.assertIsNone(
            R.plan_route(
                origin="A", target="B", deadline=20, trips=trips, now=0,
                occupied={"T1": 1},
            )
        )
        # A released/loaded seat is not counted as reserved by the caller;
        # with zero reserved the trip is usable again at planning time.
        route = R.plan_route(
            origin="A", target="B", deadline=20, trips=trips, now=0,
            occupied={"T1": 0},
        )
        self.assertEqual(route[0]["id"], "T1")

    def test_no_path_returns_none(self):
        trips = [trip("T1", "A", "C", 10, 20)]
        self.assertIsNone(
            R.plan_route(origin="A", target="B", deadline=30, trips=trips, now=0)
        )

    def test_enumeration_includes_all_feasible_routes(self):
        trips = [
            trip("T1", "A", "B", 1, 10),
            trip("T2", "A", "M", 1, 5),
            trip("T3", "M", "B", 5, 10),
        ]
        routes = R.enumerate_routes(origin="A", target="B", deadline=10,
                                    trips=trips, now=0)
        ids = {tuple(t["id"] for t in r) for r in routes}
        self.assertIn(("T1",), ids)
        self.assertIn(("T2", "T3"), ids)


class TestBruteForceComparison(unittest.TestCase):
    """Independent oracle: enumerate every ordered distinct-trip sequence."""

    @staticmethod
    def brute_force(origin, target, deadline, trips, now, occupied):
        best = None
        n = len(trips)

        def check(seq):
            if not seq:
                return
            if seq[0]["from_counter"] != origin or seq[-1]["to_counter"] != target:
                return
            for t in seq:
                if t["status"] != R.TRIP_SCHEDULED:
                    return
                if t["depart_minute"] < now:
                    return
                if occupied.get(t["id"], 0) >= t["capacity"]:
                    return
            for prev, nxt in zip(seq, seq[1:]):
                if prev["to_counter"] != nxt["from_counter"]:
                    return
                if prev["arrive_minute"] > nxt["depart_minute"]:
                    return
            if seq[-1]["arrive_minute"] > deadline:
                return
            key = R.route_key(seq)
            return key

        # All permutations of every non-empty subset (n <= 6).
        from itertools import permutations

        for length in range(1, n + 1):
            for perm in permutations(trips, length):
                key = check(list(perm))
                if key is not None and (best is None or key < best):
                    best = key
        return best

    def test_random_small_networks_match_bruteforce(self):
        rng = random.Random(20261204)
        counters = ["A", "B", "C", "D"]
        for case in range(300):
            n = rng.randint(1, 6)
            trips = []
            for i in range(n):
                frm = rng.choice(counters)
                to = rng.choice(counters)
                dep = rng.randint(0, 24)
                arr = dep + rng.randint(1, 12)
                cap = rng.randint(1, 3)
                status = rng.choices(
                    [R.TRIP_SCHEDULED, R.TRIP_DEPARTED, R.TRIP_STOPPED],
                    weights=[8, 1, 1],
                )[0]
                trips.append(trip(f"T{i:02d}", frm, to, dep, arr, cap, status))
            origin = rng.choice(counters)
            target = rng.choice(counters)
            deadline = rng.randint(0, 60)
            now = rng.randint(0, 8)
            occupied = {
                t["id"]: rng.randint(0, t["capacity"]) if t["status"] == R.TRIP_SCHEDULED else 0
                for t in trips
            }
            chosen = R.plan_route(
                origin=origin, target=target, deadline=deadline,
                trips=trips, now=now, occupied=occupied,
            )
            actual_key = R.route_key(chosen) if chosen is not None else None
            expected_key = self.brute_force(
                origin, target, deadline, trips, now, occupied
            )
            self.assertEqual(
                actual_key, expected_key,
                msg=f"case {case} mismatch: origin={origin} target={target} "
                    f"deadline={deadline} now={now}\ntrips={trips}\n"
                    f"occupied={occupied}",
            )


if __name__ == "__main__":
    unittest.main()
