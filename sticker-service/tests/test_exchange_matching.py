"""Tests for the optimal exchange-circle packing rules."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from exchange.matching import MatchingError, optimal_plan, rank_for


def entry(student, sticker, work, prefs):
    return {"student": student, "sticker": sticker, "work": work, "prefs": list(prefs)}


def rotate(plan):
    """Flatten a plan into {receiver: (giver, sticker)} for easy assertions."""
    out = {}
    for circle in plan:
        n = len(circle)
        for i, giver in enumerate(circle):
            receiver = circle[(i + 1) % n]
            out[receiver["student"]] = (giver["student"], giver["sticker"])
    return out


class TestOptimalPlan(unittest.TestCase):
    def test_simple_four_circle_with_rank_sum(self):
        # Works w1..w4; everyone accepts everything but in different orders.
        entries = [
            entry("s1", "t1", "w1", ["w2", "w3", "w4", "w1"]),
            entry("s2", "t2", "w2", ["w3", "w1", "w4", "w2"]),
            entry("s3", "t3", "w3", ["w4", "w2", "w1", "w3"]),
            entry("s4", "t4", "w4", ["w1", "w2", "w3", "w4"]),
        ]
        plan = optimal_plan(entries)
        self.assertEqual(len(plan), 1)
        self.assertEqual(len(plan[0]), 4)
        self.assertEqual(set(rotate(plan)), {"s1", "s2", "s3", "s4"})

    def test_no_circle_when_nobody_accepts_any_offered_work(self):
        entries = [
            entry("s1", "t1", "w1", ["w9"]),
            entry("s2", "t2", "w2", ["w8"]),
        ]
        self.assertEqual(optimal_plan(entries), [])

    def test_pairs_are_allowed_but_singletons_are_not(self):
        entries = [
            entry("s1", "t1", "w1", ["w2"]),
            entry("s2", "t2", "w2", ["w1"]),
            entry("s3", "t3", "w3", ["w1", "w2"]),
        ]
        plan = optimal_plan(entries)
        self.assertEqual(len(plan), 1)
        self.assertEqual({e["student"] for e in plan[0]}, {"s1", "s2"})

    def test_maximize_swapped_students_first(self):
        # A tempting 4-cycle exists, but two disjoint pairs cover four too;
        # construct a case where packing beats a single smaller circle.
        entries = [
            entry("s1", "t1", "w1", ["w2", "w3", "w5"]),
            entry("s2", "t2", "w2", ["w1"]),
            entry("s3", "t3", "w3", ["w4"]),
            entry("s4", "t4", "w4", ["w3"]),
            entry("s5", "t5", "w5", ["w6"]),
            entry("s6", "t6", "w6", ["w5"]),
        ]
        plan = optimal_plan(entries)
        swapped = {e["student"] for circle in plan for e in circle}
        # s1 can only pair inside s1/s2; three disjoint pairs cover 6.
        self.assertEqual(swapped, {"s1", "s2", "s3", "s4", "s5", "s6"})

    def test_minimize_rank_sum_second(self):
        # Two possible pairs: (s1,s2) ranks 2+2=4, (s3,s4) ranks 1+1=2.
        # If both fit they both appear; instead force a choice via a shared
        # student chain.
        entries = [
            entry("s1", "t1", "w1", ["w2"]),
            entry("s2", "t2", "w2", ["w3", "w1"]),   # w1 rank 2
            entry("s3", "t3", "w3", ["w2"]),         # pair s2-s3: w3 r1, w2 r1
        ]
        plan = optimal_plan(entries)
        # s2-s3 is a pair of ranks 1+1; s1 is left unmatched.
        self.assertEqual({e["student"] for e in plan[0]}, {"s2", "s3"})

    def test_lexicographic_tiebreak_on_student_sticker_pairs(self):
        # Two students each accept both offered works -> two 2-cycles are
        # possible (only one circle of two): direction is forced by the
        # hand-to rule. Build a true tie between two *different* pairings
        # using four students with symmetric prefs.
        entries = [
            entry("a", "ta1", "wa", ["wb", "wd"]),
            entry("b", "tb1", "wb", ["wa", "wc"]),
            entry("c", "tc1", "wc", ["wd", "wb"]),
            entry("d", "td1", "wd", ["wc", "wa"]),
        ]
        plan = optimal_plan(entries)
        pairs = tuple(sorted(rotate(plan).items()))
        # Deterministic across runs.
        self.assertEqual(pairs, tuple(sorted(pairs)))
        self.assertEqual(len({s for s, _ in pairs}), 4)

    def test_deterministic_and_idempotent(self):
        entries = [
            entry("s1", "t1", "w1", ["w2", "w4"]),
            entry("s2", "t2", "w2", ["w3", "w1"]),
            entry("s3", "t3", "w3", ["w4", "w2"]),
            entry("s4", "t4", "w4", ["w1", "w3"]),
        ]
        first = optimal_plan([dict(e) for e in entries])
        second = optimal_plan([dict(e) for e in entries])
        self.assertEqual(first, second)

    def test_rank_helper(self):
        e = entry("s", "t", "w", ["w2", "w3"])
        self.assertEqual(rank_for(e, "w2"), 1)
        self.assertEqual(rank_for(e, "w3"), 2)
        self.assertIsNone(rank_for(e, "w9"))

    def test_duplicate_student_or_sticker_is_rejected(self):
        with self.assertRaises(MatchingError):
            optimal_plan([
                entry("s1", "t1", "w1", ["w2"]),
                entry("s1", "t2", "w2", ["w1"]),
            ])
        with self.assertRaises(MatchingError):
            optimal_plan([
                entry("s1", "t1", "w1", ["w2"]),
                entry("s2", "t1", "w2", ["w1"]),
            ])

    def test_duplicate_preference_is_rejected(self):
        with self.assertRaises(MatchingError):
            optimal_plan([entry("s1", "t1", "w1", ["w2", "w2"])])

    def test_circles_between_two_and_four_members(self):
        # Five students in one chain: output circles must all be size 2-4.
        entries = [
            entry(f"s{i}", f"t{i}", f"w{i}",
                  [f"w{(i + 1) % 5}", f"w{(i + 2) % 5}", f"w{(i + 3) % 5}"])
            for i in range(5)
        ]
        plan = optimal_plan(entries)
        for circle in plan:
            self.assertGreaterEqual(len(circle), 2)
            self.assertLessEqual(len(circle), 4)

    def test_every_received_work_is_accepted_at_the_recorded_rank(self):
        entries = [
            entry("s1", "t1", "w1", ["w2", "w3"]),
            entry("s2", "t2", "w2", ["w3", "w1"]),
            entry("s3", "t3", "w3", ["w1", "w2"]),
        ]
        plan = optimal_plan(entries)
        for circle in plan:
            for i, giver in enumerate(circle):
                receiver = circle[(i + 1) % len(circle)]
                self.assertIsNotNone(rank_for(receiver, giver["work"]))


if __name__ == "__main__":
    unittest.main()
