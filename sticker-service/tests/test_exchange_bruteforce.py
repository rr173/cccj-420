"""Brute-force cross-check of the optimal packing on random small cases.

The production solver is a memoized DFS.  These tests enumerate *every*
feasible set of vertex-disjoint directed cycles independently (by trying
all permutations of every subset) and assert the production answer beats
or ties every alternative on the three ordered objectives:
swapped count, then rank sum, then the lexicographic pair sequence.
"""

from __future__ import annotations

import itertools
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from exchange.matching import optimal_plan, rank_for


def brute_force_best(entries):
    by_student = {e["student"]: e for e in entries}
    # accepted_by[r] = set of givers whose offered work r accepts
    accepted_by = {
        e["student"]: {
            g["student"] for g in entries if rank_for(e, g["work"]) is not None
        }
        for e in entries
    }

    def feasible(cyc):
        size = len(cyc)
        # giver cyc[k] hands to receiver cyc[k+1]; the receiver must accept
        # the giver's work.
        return all(cyc[k] in accepted_by[cyc[(k + 1) % size]] for k in range(size))

    # Every feasible circle (canonical tuple: smallest student first) on
    # every subset.  Canonicalizing removes the n rotated permutations of
    # the same directed cycle.
    cycle_set = set()
    students = [e["student"] for e in entries]
    for r in range(2, 5):
        for subset in itertools.combinations(students, r):
            for perm in itertools.permutations(subset):
                if feasible(perm):
                    pivot = perm.index(min(perm))
                    canonical = perm[pivot:] + perm[:pivot]
                    cycle_set.add(canonical)
    all_cycles = sorted(cycle_set)

    best = None  # (count, rank_sum, pairs) with the ordered rule below

    def better(candidate, incumbent):
        if incumbent is None:
            return True
        if candidate[0] != incumbent[0]:
            return candidate[0] > incumbent[0]          # maximize swapped
        if candidate[1] != incumbent[1]:
            return candidate[1] < incumbent[1]          # minimize rank sum
        return candidate[2] < incumbent[2]              # lex-min pairs

    def consider(pack):
        nonlocal best
        covered = [s for c in pack for s in c]
        if len(covered) != len(set(covered)):
            return
        count = len(covered)
        rank_sum = 0
        pairs = []
        for cyc in pack:
            for k, giver in enumerate(cyc):
                receiver = cyc[(k + 1) % len(cyc)]
                rank_sum += rank_for(by_student[receiver], by_student[giver]["work"])
                pairs.append((receiver, by_student[giver]["sticker"]))
        candidate = (count, rank_sum, tuple(sorted(pairs)))
        if better(candidate, best):
            best = candidate

    # Exhaustive disjoint-set search over the small enumerated cycle list.
    def search(idx, used, pack):
        if idx == len(all_cycles):
            consider(pack)
            return
        search(idx + 1, used, pack)
        cyc = all_cycles[idx]
        bits = 0
        for s in cyc:
            bits |= 1 << students.index(s)
        if not (used & bits):
            search(idx + 1, used | bits, pack + [cyc])

    search(0, 0, [])
    if best is None:
        return 0, 0, ()
    return best


def plan_key(plan):
    pairs, count, rank_sum = [], 0, 0
    for circle in plan:
        for i, giver in enumerate(circle):
            receiver = circle[(i + 1) % len(circle)]
            count += 1
            rank_sum += rank_for(receiver, giver["work"])
            pairs.append((receiver["student"], giver["sticker"]))
    return count, rank_sum, tuple(sorted(pairs))


class TestBruteForceEquivalence(unittest.TestCase):
    def test_random_instances_match_brute_force(self):
        rng = random.Random(20261204)
        for trial in range(80):
            n = rng.randint(1, 6)
            works = [f"w{i}" for i in range(n)]
            entries = []
            for i in range(n):
                prefs = [w for w in works if rng.random() < 0.55]
                if not prefs:
                    prefs = [rng.choice(works)]
                rng.shuffle(prefs)
                entries.append({
                    "student": f"s{i}",
                    "sticker": f"t{i}",
                    "work": works[i],
                    "prefs": prefs,
                })
            plan = optimal_plan([dict(e) for e in entries])
            got = plan_key(plan)
            want = brute_force_best(entries)
            self.assertEqual(
                got, want,
                msg=f"trial {trial}: solver {got} != brute force {want} on {entries}",
            )

    def test_full_acceptance_chain_of_eighteen(self):
        # Cap-size instance: every work accepted by everyone with shuffled
        # ranks; the solver must still produce an exact optimum quickly.
        rng = random.Random(7)
        n = 18
        works = [f"w{i}" for i in range(n)]
        entries = []
        for i in range(n):
            prefs = list(works)
            rng.shuffle(prefs)
            entries.append({"student": f"s{i:02d}", "sticker": f"t{i:02d}",
                            "work": works[i], "prefs": prefs})
        plan = optimal_plan(entries)
        count, _rank_sum, _pairs = plan_key(plan)
        self.assertEqual(count, 18)
        self.assertTrue(all(2 <= len(c) <= 4 for c in plan))
        members = [e["student"] for c in plan for e in c]
        self.assertEqual(sorted(members), sorted(e["student"] for e in entries))


if __name__ == "__main__":
    unittest.main()
