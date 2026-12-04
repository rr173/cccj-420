"""Exact scheduled-route enumeration and selection for shuttle transfers.

A registered trip is a directed one-way edge between two counters with
fixed business minutes: ``depart_minute`` < ``arrive_minute`` and a
``capacity`` (maximum stickers carried).

A feasible route from the sticker's current counter ``origin`` to the
requested ``target`` is an ordered sequence of trips satisfying every rule
of the service brief:

* every trip is still ``scheduled`` (not departed, not stopped);
* its registered departure minute has not already been passed by the
  current business clock (the duty officer can still process its departure
  at that minute);
* it still has a free seat: the number of currently reserved seats is
  below ``capacity``;
* consecutive trips connect at the same counter and the previous trip's
  registered arrival is no later than the next trip's departure — equality
  is allowed, so a same-minute connection is a valid route;
* the final arrival minute is at most the applicant's
  ``latest_arrive_minute``.

Selection among all feasible routes is lexicographic in the brief's order:

1. earliest predicted arrival (last trip's ``arrive_minute``);
2. fewest legs (number of trips);
3. smallest lexicographic sequence of trip ids (Python tuple comparison of
   the registered string identifiers, i.e. dictionary order).

Time monotonicity (every trip arrives after it departs and connections are
non-decreasing) makes every feasible path time-increasing, so a depth-first
enumeration cannot cycle and is exact for the school-scale network.  The
randomised brute-force tests in ``tests/test_shuttle_routes.py`` compare
this selector against an independent exhaustive search over trip sequences.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

# Trip lifecycle states.
TRIP_SCHEDULED = "scheduled"
TRIP_DEPARTED = "departed"
TRIP_STOPPED = "stopped"

# Seat/leg states.
SEAT_RESERVED = "reserved"   # seat occupied by an accepted transfer, not loaded
SEAT_LOADED = "loaded"      # on the generated departure manifest
SEAT_SIGNED = "signed"      # arrived and signed for at the destination counter
SEAT_RELEASED = "released"  # unloaded seat freed by a failure/stop/clock sweep


def route_key(route: Sequence[Mapping[str, Any]]) -> tuple[int, int, tuple[str, ...]]:
    """The three selection objectives as one comparable tuple."""
    return (
        int(route[-1]["arrive_minute"]),
        len(route),
        tuple(str(trip["id"]) for trip in route),
    )


def enumerate_routes(
    *,
    origin: str,
    target: str,
    deadline: int,
    trips: Sequence[Mapping[str, Any]],
    now: int,
    occupied: Mapping[str, int] | None = None,
) -> list[list[Mapping[str, Any]]]:
    """Return every feasible route (list of trip records) to ``target``.

    ``occupied`` maps trip id -> number of currently reserved seats.  When
    omitted every trip is treated as empty (useful for pure previews that
    ignore existing bookings).
    """
    occupied_map = dict(occupied or {})
    by_origin: dict[str, list[Mapping[str, Any]]] = {}
    for trip in trips:
        by_origin.setdefault(str(trip["from_counter"]), []).append(trip)

    routes: list[list[Mapping[str, Any]]] = []

    def has_free_seat(trip: Mapping[str, Any]) -> bool:
        return int(occupied_map.get(str(trip["id"]), 0)) < int(trip["capacity"])

    def walk(current_counter: str, path: list[Mapping[str, Any]], used_ids: set[str]) -> None:
        if current_counter == target:
            if path:
                routes.append(list(path))
            # The route has reached its destination; extending it can only
            # add legs and a later arrival, so no optimal route continues.
            return
        for trip in by_origin.get(current_counter, ()):  # deterministic input order
            tid = str(trip["id"])
            if tid in used_ids:
                continue
            if trip.get("status", TRIP_SCHEDULED) != TRIP_SCHEDULED:
                continue
            if int(trip["depart_minute"]) < int(now):
                continue
            if not has_free_seat(trip):
                continue
            if int(trip["arrive_minute"]) > int(deadline):
                # Arrival minutes strictly increase along a connected path,
                # so this edge (and everything after it) misses the deadline.
                continue
            if path:
                previous = path[-1]
                if int(previous["arrive_minute"]) > int(trip["depart_minute"]):
                    continue  # connection too tight (same-minute equality is fine)
            path.append(trip)
            used_ids.add(tid)
            walk(str(trip["to_counter"]), path, used_ids)
            used_ids.discard(tid)
            path.pop()

    walk(origin, [], set())
    # Deterministic ordering of the enumeration itself (the selector is the
    # source of truth, but stable output helps previews and tests).
    routes.sort(key=route_key)
    return routes


def choose_route(
    routes: Sequence[Sequence[Mapping[str, Any]]],
) -> list[Mapping[str, Any]] | None:
    """Pick the best route by ``route_key``; ``None`` when there is none."""
    if not routes:
        return None
    return list(min(routes, key=route_key))


def plan_route(
    *,
    origin: str,
    target: str,
    deadline: int,
    trips: Sequence[Mapping[str, Any]],
    now: int,
    occupied: Mapping[str, int] | None = None,
) -> list[Mapping[str, Any]] | None:
    """Enumerate and select the optimal feasible route, or ``None``."""
    return choose_route(
        enumerate_routes(
            origin=origin,
            target=target,
            deadline=deadline,
            trips=trips,
            now=now,
            occupied=occupied,
        )
    )


def route_summary(route: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Serializable summary of a chosen route."""
    return {
        "trip_ids": [str(trip["id"]) for trip in route],
        "leg_count": len(route),
        "arrival_minute": int(route[-1]["arrive_minute"]) if route else None,
        "departure_minute": int(route[0]["depart_minute"]) if route else None,
        "legs": [
            {
                "trip_id": str(trip["id"]),
                "from_counter": str(trip["from_counter"]),
                "to_counter": str(trip["to_counter"]),
                "depart_minute": int(trip["depart_minute"]),
                "arrive_minute": int(trip["arrive_minute"]),
                "capacity": int(trip["capacity"]),
            }
            for trip in route
        ],
    }
