"""Tests for the exact layout optimizer: objective tiers, tie-breaks,
feasibility reporting, brute-force cross-check and round-size performance.
"""

from __future__ import annotations

import itertools
import os
import random
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from printshop.solver import optimize, normalize_layouts, SolverError


def layout(no, cells, fee=0, cost=1, label=""):
    return {
        "layout_no": no,
        "cells": list(cells),
        "setup_fee": fee,
        "sheet_cost": cost,
        "label": label,
    }


class SolverHandCases(unittest.TestCase):
    def test_no_gap_returns_all_zero_plan(self):
        plan = optimize({}, [layout(1, ["w"])])
        self.assertTrue(plan["feasible"])
        self.assertEqual(plan["count_vector"], [0])
        self.assertEqual(plan["sheets"], [])
        self.assertEqual(plan["total_cost"], 0)

    def test_cost_is_first_objective_setup_amortisation(self):
        # Gap of 3 fox.  L1: 1 fox cell/sheet, free setup, 10/sheet -> 3 sheets
        # cost 30, 3 cells.  L2: 8 fox cells/sheet, setup 5, 1/sheet -> one
        # sheet cost 6, 8 cells (5 excess).  Cost wins decisively.
        plan = optimize(
            {"fox": 3},
            [layout(1, ["fox"] * 1, fee=0, cost=10),
             layout(2, ["fox"] * 8, fee=5, cost=1)],
        )
        self.assertTrue(plan["feasible"], plan)
        self.assertEqual(plan["count_vector"], [0, 1])
        self.assertEqual(plan["total_cost"], 6)
        self.assertEqual(plan["total_cells"], 8)
        self.assertEqual(plan["excess_cells"], 5)
        self.assertEqual([s["layout_no"] for s in plan["sheets"]], [2])
        self.assertEqual(
            [(c["cell_no"], c["work_id"]) for c in plan["sheets"][0]["cells"]],
            [(i, "fox") for i in range(1, 9)],
        )

    def test_excess_is_second_objective(self):
        # Gap fox=1.  Both candidates cost 4 for one sheet:
        # L1 has exactly 1 cell (excess 0); L2 has 2 cells (excess 1).
        plan = optimize(
            {"fox": 1},
            [layout(1, ["fox"], fee=0, cost=4),
             layout(2, ["fox", "bear"], fee=0, cost=4)],
        )
        self.assertEqual(plan["total_cost"], 4)
        self.assertEqual(plan["count_vector"], [1, 0])
        self.assertEqual(plan["excess_cells"], 0)

    def test_lexicographic_vector_is_third_objective_including_zeros(self):
        # Gap fox=2.  Two plans tie on cost (2) and cells (2):
        #  A: L1 (2 fox cells/sheet, cost 2) x1 -> vector (1,0)
        #  B: L2 (1 fox cell/sheet, cost 1) x2 -> vector (0,2)
        # Literal lex order over the full ascending-number vector picks B,
        # because the first coordinate 0 < 1 (unused lower-numbered layout).
        plan = optimize(
            {"fox": 2},
            [layout(1, ["fox", "fox"], fee=0, cost=2),
             layout(2, ["fox"], fee=0, cost=1)],
        )
        self.assertEqual(plan["total_cost"], 2)
        self.assertEqual(plan["total_cells"], 2)
        self.assertEqual(plan["count_vector"], [0, 2])
        self.assertEqual(plan["used_layouts"], [2])
        self.assertEqual(
            [(s["sheet_no"], s["layout_no"]) for s in plan["sheets"]],
            [(1, 2), (2, 2)],
        )
        self.assertEqual(
            [c["cell_no"] for c in plan["sheets"][1]["cells"]], [1]
        )

    def test_setup_fee_charged_once_per_used_layout(self):
        # Three sheets of L1: setup 7 once + 3*2 = 13.
        plan = optimize({"fox": 3}, [layout(1, ["fox"], fee=7, cost=2)])
        self.assertEqual(plan["count_vector"], [3])
        self.assertEqual(plan["setup_total"], 7)
        self.assertEqual(plan["paper_total"], 6)
        self.assertEqual(plan["total_cost"], 13)

    def test_missing_design_reported_without_plan(self):
        plan = optimize(
            {"fox": 1, "panda": 2},
            [layout(1, ["fox", "fox"], fee=0, cost=1)],
        )
        self.assertFalse(plan["feasible"])
        self.assertEqual(plan["missing"], ["panda"])
        self.assertNotIn("sheets", plan)

    def test_multiple_missing_sorted(self):
        plan = optimize(
            {"zebra": 1, "fox": 1, "owl": 1},
            [layout(1, ["fox"], cost=1)],
        )
        self.assertFalse(plan["feasible"])
        self.assertEqual(plan["missing"], ["owl", "zebra"])

    def test_layouts_sorted_by_number_even_if_input_unordered(self):
        plan = optimize(
            {"fox": 1},
            [layout(9, ["fox"], fee=0, cost=100),
             layout(2, ["fox"], fee=0, cost=1)],
        )
        self.assertEqual(plan["layout_order"], [2, 9])
        self.assertEqual(plan["count_vector"], [1, 0])  # index 0 = no 2

    def test_repeated_work_on_layout_counts_multiplicity(self):
        # Gap fox=5; layout has 3 fox cells per sheet -> 2 sheets cover 6.
        plan = optimize({"fox": 5}, [layout(1, ["fox"] * 3, cost=1)])
        self.assertEqual(plan["count_vector"], [2])
        self.assertEqual(plan["coverage"]["fox"], 6)
        self.assertEqual(plan["excess_cells"], 1)

    def test_validation_caps_and_types(self):
        with self.assertRaises(SolverError):
            normalize_layouts([])
        with self.assertRaises(SolverError):
            normalize_layouts([layout(1, ["w"] * 9)])
        with self.assertRaises(SolverError):
            normalize_layouts([layout(1, ["w"]), layout(1, ["w"])])
        with self.assertRaises(SolverError):
            normalize_layouts([layout(1, ["w"], fee=-1)])
        with self.assertRaises(SolverError):
            normalize_layouts([layout(1, ["w"], cost=0)])
        with self.assertRaises(SolverError):
            normalize_layouts([layout("1", ["w"])])  # 编号必须是整数
        with self.assertRaises(SolverError):
            normalize_layouts([layout(1, [])])


class SolverBruteForce(unittest.TestCase):
    """Cross-check the DP against exhaustive count-vector enumeration."""

    def _brute_best(self, gaps, layouts, max_x):
        works = sorted(gaps)
        gv = [gaps[w] for w in works]
        best = None
        ranges = [range(max_x + 1) for _ in layouts]
        for counts in itertools.product(*ranges):
            cost = 0
            cells = 0
            produced = [0] * len(works)
            for i, x in enumerate(counts):
                L = layouts[i]
                if x > 0:
                    cost += L["setup_fee"]
                cost += x * L["sheet_cost"]
                cells += x * len(L["cells"])
                for w in L["cells"]:
                    if w in works:
                        produced[works.index(w)] += x
            if any(produced[j] < gv[j] for j in range(len(works))):
                continue
            key = (cost, cells, counts)
            if best is None or key < best[0]:
                best = (key, counts)
        return best

    def test_random_small_instances_match_bruteforce(self):
        rng = random.Random(20261204)
        works_pool = ["wA", "wB", "wC", "wD"]
        for case in range(300):
            m = rng.randint(1, 3)
            gap_works = rng.sample(works_pool, m)
            gaps = {w: rng.randint(1, 3) for w in gap_works}
            n = rng.randint(1, 4)
            layouts = []
            for no in range(1, n + 1):
                k = rng.randint(1, 4)
                cells = [rng.choice(works_pool) for _ in range(k)]
                layouts.append({
                    "layout_no": no,
                    "cells": cells,
                    "setup_fee": rng.randint(0, 5),
                    "sheet_cost": rng.randint(1, 4),
                })
            plan = optimize(gaps, layouts)
            missing = [w for w in gap_works
                       if not any(w in L["cells"] for L in layouts)]
            if missing:
                self.assertFalse(plan["feasible"], case)
                self.assertEqual(sorted(plan["missing"]), sorted(missing), case)
                continue
            self.assertTrue(plan["feasible"], case)
            # The DP never needs counts above the largest gap (saturation
            # bound), so brute force over 0..max_gap contains the optimum.
            max_x = max(gaps.values())
            brute = self._brute_best(gaps, layouts, max_x)
            self.assertIsNotNone(brute, case)
            dp_key = (
                plan["total_cost"],
                plan["total_cells"],
                tuple(plan["count_vector"]),
            )
            self.assertEqual(dp_key, brute[0], (case, gaps, layouts, dp_key, brute[0]))
            # Sheet list consistency.
            self.assertEqual(len(plan["sheets"]), sum(plan["count_vector"]))
            self.assertEqual(
                [s["sheet_no"] for s in plan["sheets"]],
                list(range(1, len(plan["sheets"]) + 1)),
            )

    def test_round_scale_performance(self):
        # 24 gap units across 24 designs (one each), 12 layouts x 8 cells,
        # crafted so every design is covered and residual diversity is high.
        rng = random.Random(99)
        gap_works = [f"d{i:02d}" for i in range(24)]
        gaps = {w: 1 for w in gap_works}
        layouts = []
        for no in range(1, 13):
            cells = [rng.choice(gap_works) for _ in range(8)]
            layouts.append({
                "layout_no": no * 7,  # non-contiguous numbers still ordered
                "cells": cells,
                "setup_fee": rng.randint(0, 20),
                "sheet_cost": rng.randint(1, 5),
            })
        start = time.perf_counter()
        plan = optimize(gaps, layouts)
        elapsed = time.perf_counter() - start
        self.assertTrue(plan["feasible"])
        self.assertLess(elapsed, 2.0, f"solver too slow: {elapsed:.3f}s")
        # All gaps covered.
        for w, g in gaps.items():
            self.assertGreaterEqual(plan["coverage"][w], g)
        # Objective invariants.
        self.assertEqual(plan["excess_cells"], plan["total_cells"] - 24)
        self.assertEqual(
            plan["total_cost"],
            sum(L["setup_fee"] for L, x in zip(layouts, plan["count_vector"]) if x)
            + sum(x * L["sheet_cost"] for L, x in zip(layouts, plan["count_vector"])),
        )


if __name__ == "__main__":
    unittest.main()
