"""Optimal layout planning for the school print shop.

Given the per-design shortage vector and the caller-supplied candidate
layouts, choose how many sheets of each layout to print.  The objective is a
strict lexicographic triple:

1. minimum total cost  = one setup fee per *used* layout + per-sheet cost;
2. among cost ties, minimum total number of printed cells beyond the gap
   (which equals ``total printed cells - total gap units`` because every
   coverage constraint is ``produced[d] >= gap[d]``);
3. among those, the lexicographically smallest sheet-count vector ordered by
   candidate layout number ascending, with ``0`` for unused layouts.

The search is an exact memoised DP over the residual-gap vector while layouts
are processed in ascending layout-number order.  At a DP state only sheet
counts up to the saturation point are enumerated: printing more sheets of the
current layout than needed to zero every residual design it touches produces
the same residual state and is strictly worse on cost, cell count and the
lexicographic coordinate.

The problem bounds from the school round (at most 24 gap units, 12 candidate
layouts, 8 cells per sheet) keep the state space small; the solver itself has
no hard-coded caps.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Mapping, Sequence

# Problem-size guarantees stated by the print-shop round.
MAX_GAP_TOTAL = 24
MAX_LAYOUTS = 12
MAX_CELLS_PER_SHEET = 8


class SolverError(ValueError):
    """The layout/gap input cannot be solved as given."""


def _as_int(value: Any, field: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SolverError(f"{field} must be an integer")
    if minimum is not None and value < minimum:
        raise SolverError(f"{field} must be >= {minimum}")
    return value


def normalize_layouts(layouts: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Validate and canonicalise caller layouts into sorted plain dicts."""
    if not isinstance(layouts, Sequence) or isinstance(layouts, (str, bytes)) or not layouts:
        raise SolverError("layouts must be a non-empty list of layout objects")
    if len(layouts) > MAX_LAYOUTS:
        raise SolverError(f"at most {MAX_LAYOUTS} candidate layouts per round")
    normalised: list[dict[str, Any]] = []
    seen_numbers: set[int] = set()
    for raw in layouts:
        if not isinstance(raw, Mapping):
            raise SolverError("each layout must be an object")
        no = _as_int(raw.get("layout_no"), "layout_no", minimum=1)
        if no in seen_numbers:
            raise SolverError(f"duplicate layout_no {no}")
        seen_numbers.add(no)
        cells = raw.get("cells")
        if not isinstance(cells, Sequence) or isinstance(cells, (str, bytes)) or not cells:
            raise SolverError(f"layout {no}: cells must be a non-empty list")
        if len(cells) > MAX_CELLS_PER_SHEET:
            raise SolverError(f"layout {no}: a sheet has at most {MAX_CELLS_PER_SHEET} cells")
        work_ids: list[str] = []
        for cell in cells:
            if not isinstance(cell, str) or not cell:
                raise SolverError(f"layout {no}: every cell must be a non-empty work id")
            work_ids.append(cell)
        setup_fee = _as_int(raw.get("setup_fee", 0), f"layout {no} setup_fee", minimum=0)
        sheet_cost = _as_int(raw.get("sheet_cost"), f"layout {no} sheet_cost", minimum=1)
        label = raw.get("label", "")
        if label is None:
            label = ""
        if not isinstance(label, str):
            raise SolverError(f"layout {no}: label must be a string")
        normalised.append({
            "layout_no": no,
            "label": label,
            "cells": tuple(work_ids),
            "setup_fee": setup_fee,
            "sheet_cost": sheet_cost,
        })
    normalised.sort(key=lambda item: item["layout_no"])
    return normalised


def _empty_plan(layouts: Sequence[Mapping[str, Any]], gap_total: int) -> dict[str, Any]:
    ordered = normalize_layouts(layouts) if layouts else []
    return {
        "feasible": True,
        "gap_total": gap_total,
        "layout_order": [item["layout_no"] for item in ordered],
        "count_vector": [0 for _ in ordered],
        "counts": [
            {"layout_no": item["layout_no"], "sheets": 0} for item in ordered
        ],
        "used_layouts": [],
        "total_cost": 0,
        "setup_total": 0,
        "paper_total": 0,
        "total_cells": 0,
        "excess_cells": 0,
        "coverage": {},
        "sheets": [],
        "missing": [],
    }


def optimize(
    gaps: Mapping[str, int],
    layouts: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Return the optimal print plan.

    A feasible plan always carries ``feasible=True`` and the concrete sheet
    list.  When some gap design appears on no candidate layout the result is
    ``{"feasible": False, "missing": [...]}`` and no plan is produced.
    """
    gap_items = sorted(
        (str(work_id), _as_int(qty, f"gap[{work_id}]", minimum=1))
        for work_id, qty in (gaps or {}).items()
        if _as_int(qty, f"gap[{work_id}]", minimum=0) > 0
    )
    if not gap_items:
        return _empty_plan(layouts, 0)

    ordered = normalize_layouts(layouts)
    works = [work_id for work_id, _ in gap_items]
    index = {work_id: i for i, work_id in enumerate(works)}
    gap_vec = tuple(qty for _, qty in gap_items)
    gap_total = sum(gap_vec)

    n = len(ordered)
    contributions: list[tuple[int, ...]] = []
    for layout in ordered:
        vec = [0] * len(works)
        for work_id in layout["cells"]:
            j = index.get(work_id)
            if j is not None:
                vec[j] += 1
        contributions.append(tuple(vec))

    # Feasibility: every demanded design must occur on at least one layout.
    missing = [
        works[j]
        for j in range(len(works))
        if all(vec[j] == 0 for vec in contributions)
    ]
    if missing:
        return {"feasible": False, "missing": missing, "gap_total": gap_total}

    cell_counts = [len(layout["cells"]) for layout in ordered]
    setup_fees = [layout["setup_fee"] for layout in ordered]
    sheet_costs = [layout["sheet_cost"] for layout in ordered]

    @lru_cache(maxsize=None)
    def dp(i: int, rem: tuple[int, ...]):
        """Best ``(cost, cells, counts_for_layouts_i..)`` for residual ``rem``."""
        if all(left <= 0 for left in rem):
            # Everything is covered: every not-yet-processed layout is unused.
            return (0, 0, (0,) * (n - i))
        if i == n:
            return None

        vec = contributions[i]
        # Saturation point: the smallest x that zeroes every residual design
        # this layout can contribute to.  Every larger x yields the same
        # residual and is dominated on all three objectives.
        x_cap = 0
        for j, per_sheet in enumerate(vec):
            if per_sheet > 0 and rem[j] > 0:
                x_cap = max(x_cap, (rem[j] + per_sheet - 1) // per_sheet)

        best_key: tuple[int, int, tuple[int, ...]] | None = None
        for x in range(x_cap + 1):
            next_rem = tuple(
                rem[j] - x * vec[j] if rem[j] - x * vec[j] > 0 else 0
                for j in range(len(rem))
            )
            suffix = dp(i + 1, next_rem)
            if suffix is None:
                continue
            suffix_cost, suffix_cells, suffix_counts = suffix
            cost = (setup_fees[i] if x > 0 else 0) + x * sheet_costs[i] + suffix_cost
            cells = x * cell_counts[i] + suffix_cells
            counts = (x,) + suffix_counts
            key = (cost, cells, counts)
            if best_key is None or key < best_key:
                best_key = key
        return best_key

    result = dp(0, gap_vec)
    if result is None:  # pragma: no cover - the presence check above rules this out
        return {"feasible": False, "missing": list(works), "gap_total": gap_total}

    total_cost, total_cells, count_vector = result
    assert len(count_vector) == n

    setup_total = sum(setup_fees[i] for i, x in enumerate(count_vector) if x > 0)
    paper_total = sum(x * sheet_costs[i] for i, x in enumerate(count_vector))

    coverage = {work_id: 0 for work_id in works}
    sheets: list[dict[str, Any]] = []
    sheet_no = 0
    for i, x in enumerate(count_vector):
        layout = ordered[i]
        for _ in range(x):
            sheet_no += 1
            sheets.append({
                "sheet_no": sheet_no,
                "layout_no": layout["layout_no"],
                "cells": [
                    {"cell_no": cell_no, "work_id": work_id}
                    for cell_no, work_id in enumerate(layout["cells"], start=1)
                ],
            })
        for j, work_id in enumerate(works):
            coverage[work_id] += x * contributions[i][j]

    excess = total_cells - gap_total
    assert excess >= 0

    return {
        "feasible": True,
        "gap_total": gap_total,
        "layout_order": [layout["layout_no"] for layout in ordered],
        "count_vector": list(count_vector),
        "counts": [
            {"layout_no": ordered[i]["layout_no"], "sheets": count_vector[i]}
            for i in range(n)
        ],
        "used_layouts": [
            ordered[i]["layout_no"] for i, x in enumerate(count_vector) if x > 0
        ],
        "total_cost": total_cost,
        "setup_total": setup_total,
        "paper_total": paper_total,
        "total_cells": total_cells,
        "excess_cells": excess,
        "coverage": coverage,
        "sheets": sheets,
        "missing": [],
    }
