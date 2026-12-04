"""Optimal exchange-circle packing for one swap session.

The organizer opens an exchange order from the *currently usable* entries.
An entry is one student offering one deposited sticker, with an ordered
preference list of sealed works they accept.

A circle has 2-4 distinct students.  Every student hands their sticker to
the next member and the last member hands theirs to the first; the work a
student receives must occur on that student's preference list.  Circles
may never share a student or a physical sticker (the service guarantees
the inputs already respect that).

The optimizer applies the rules in the brief, in order:

1. maximize the number of students who actually swap;
2. among those solutions, minimize the sum of preference ranks received
   (the first choice counts as 1, second as 2, ...);
3. if still tied, minimize the lexicographic order of the sequence
   ``(student id, received sticker id)`` listed by ascending student id.

The session cap is 18 effective entries, so the state space is a bit mask
over at most 18 students: memoized DFS is exact and fast.  Every directed
cycle is enumerated exactly once by anchoring it at its smallest member.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Mapping, Sequence

MIN_CIRCLE = 2
MAX_CIRCLE = 4


class MatchingError(ValueError):
    """Raised when the entry set is internally inconsistent."""


def _rank_table(entries: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    ranks: dict[str, dict[str, int]] = {}
    for entry in entries:
        prefs = list(entry["prefs"])
        if len(set(prefs)) != len(prefs):
            raise MatchingError(f"entry of {entry['student']} lists a work twice")
        ranks[entry["student"]] = {work: i + 1 for i, work in enumerate(prefs)}
    return ranks


def optimal_plan(entries: Sequence[Mapping[str, Any]]) -> list[list[Mapping[str, Any]]]:
    """Return the best packing as a list of circles.

    Each circle is an ordered list of giver records (the last giver hands
    to the first).  Records are the original entry mappings, so callers
    keep their sticker/work/student fields.  An empty list means no circle
    can be formed from the supplied entries.
    """
    if not entries:
        return []
    students = sorted({e["student"] for e in entries})
    if len(students) != len(entries):
        raise MatchingError("a student appears with more than one entry")
    stickers = [e["sticker"] for e in entries]
    if len(set(stickers)) != len(stickers):
        raise MatchingError("a physical sticker appears in more than one entry")

    ranks = _rank_table(entries)
    work_of = {e["student"]: e["work"] for e in entries}
    sticker_of = {e["student"]: e["sticker"] for e in entries}
    n = len(students)
    # accepts[i][j]: the sticker offered by i prints a work accepted by j
    accepts = [
        [work_of[students[i]] in ranks[students[j]] for j in range(n)]
        for i in range(n)
    ]

    def cycles_anchored_at(start: int, allowed: int) -> list[tuple[int, tuple[int, ...], int]]:
        """Every feasible cycle whose smallest member is ``start``.

        ``allowed`` is the bit mask of members the cycle may use (the
        still-uncovered students).  A cycle is reported once, anchored at
        its smallest member, with every other member strictly larger.
        """
        found: list[tuple[int, tuple[int, ...], int]] = []

        def walk(path: list[int], used: int) -> None:
            if len(path) >= MIN_CIRCLE and accepts[path[-1]][start]:
                rank_sum = 0
                for k, giver in enumerate(path):
                    receiver = path[(k + 1) % len(path)]
                    rank_sum += ranks[students[receiver]][work_of[students[giver]]]
                found.append((used, tuple(path), rank_sum))
            if len(path) == MAX_CIRCLE:
                return
            node = path[-1]
            for nxt in range(start + 1, n):
                bit = 1 << nxt
                if not (allowed & bit) or used & bit or not accepts[node][nxt]:
                    continue
                path.append(nxt)
                walk(path, used | bit)
                path.pop()

        walk([start], 1 << start)
        return found

    full = (1 << n) - 1

    # The three objectives are global.  Count and rank sum compose
    # additively across subproblems, but the lexicographic pair sequence is
    # over the *whole* plan, so the recursion builds the complete sequence
    # and compares whole plans.  Memoized states are keyed by the covered
    # mask only: the optimum of a subproblem is independent of how the
    # prefix was chosen.
    @lru_cache(maxsize=None)
    def dfs(mask: int) -> tuple[int, int, tuple[tuple[str, str], ...], tuple[tuple[int, ...], ...]]:
        """Best packing over students not yet covered by ``mask``."""
        remaining = full & ~mask
        if not remaining:
            return 0, 0, (), ()
        # Anchor enumeration at the smallest still-uncovered student, so
        # every cycle is tried exactly once.  The anchor is either skipped
        # (left unmatched for good) or belongs to exactly one cycle.
        low_bit = remaining & -remaining
        start = low_bit.bit_length() - 1
        best = dfs(mask | low_bit)  # option: leave this student unmatched
        for cycle_mask, cycle, cycle_rank in cycles_anchored_at(start, remaining):
            sub_count, sub_rank, sub_pairs, sub_cycles = dfs(mask | cycle_mask)
            count = sub_count + len(cycle)
            rank_sum = sub_rank + cycle_rank
            cycle_pairs = tuple(
                (students[cycle[(k + 1) % len(cycle)]],
                 sticker_of[students[cycle[k]]])
                for k in range(len(cycle))
            )
            # Complete global sequence: this cycle's pairs plus the best
            # pairs the recursion found for the rest.
            pairs = tuple(sorted(cycle_pairs + sub_pairs))
            candidate = (count, rank_sum, pairs, sub_cycles + (cycle,))
            if _better(candidate, best):
                best = candidate
        return best

    _, _, _, cycles = dfs(0)
    entry_of = {e["student"]: e for e in entries}
    plan: list[list[Mapping[str, Any]]] = []
    for cycle in sorted(cycles, key=lambda c: students[c[0]]):
        plan.append([entry_of[students[i]] for i in cycle])
    return plan


def _better(
    candidate: tuple[int, int, tuple, tuple],
    best: tuple[int, int, tuple, tuple],
) -> bool:
    """Maximize count, then minimize rank sum, then minimize pair sequence."""
    if candidate[0] != best[0]:
        return candidate[0] > best[0]
    if candidate[1] != best[1]:
        return candidate[1] < best[1]
    return candidate[2] < best[2]


def rank_for(entry: Mapping[str, Any], work_id: str) -> int | None:
    """Preference rank (1-based) of ``work_id`` on this entry, if accepted."""
    for i, work in enumerate(entry["prefs"]):
        if work == work_id:
            return i + 1
    return None
