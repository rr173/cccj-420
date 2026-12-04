"""Shuttle-transfer domain service.

This is the authority for moving a physical sticker between school counters
on registered one-way bus trips.  It reads the existing exchange consignment
ledger (manual deposits and print-shop deliveries share it) and projects
counter-location changes back into that ledger, while the exchange service
consults :meth:`has_unfinished_transfer` to block scan-out / new entries /
new exchange orders for a sticker under an open transfer.

Time is a discrete business clock (minutes from 0) advanced only by the duty
officer.  Every mutation follows the established request-id idempotency and
append-only fsynced journal contract; the service shares the exchange lock in
the combined backend so all subsystems serialise together.

See ``docs/shuttle.md`` for the full rule book and HTTP routes.
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any, Callable, Mapping, Sequence

from sticker.model import canonical, digest

from . import routes as R
from .journal import JOURNAL_NAME, Journal


class ShuttleError(Exception):
    """Domain failure; the HTTP layer maps ``http`` to the status code."""

    def __init__(
        self,
        code: str,
        message: str,
        http: int = 409,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http = http
        self.details: dict[str, Any] = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"error": self.code, "message": self.message}
        payload.update(self.details)
        return payload


def _require_nonempty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ShuttleError("bad_request", f"{field} must be a non-empty string", 400)
    return value


def _require_minute(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ShuttleError("bad_request", f"{field} must be a non-negative integer business minute", 400)
    return value


# Release reasons recorded on every freed seat set.
RELEASE_NOT_LOADED = "departure_not_loaded"
RELEASE_TRIP_STOPPED = "trip_stopped"
RELEASE_CLOCK_CROSSED = "clock_crossed_departure"
RELEASE_CANCELLED = "cancelled"

# Transfer lifecycle.
T_ACTIVE = "active"                # has a current route attempt (legs pending/in transit)
T_AWAITING = "awaiting_route"      # route lost; sticker at a counter; may reroute/cancel
T_COMPLETED = "completed"
T_CANCELLED = "cancelled"
T_NO_ROUTE = "no_route"            # first application found no route; original business continues


class ShuttleService:
    """In-process, thread-safe authority for one school shuttle canvas."""

    def __init__(
        self,
        data_dir: str,
        *,
        exchange: Any | None = None,
        lock: threading.RLock | None = None,
        canvas: str = "canvas-1",
        replay: bool = True,
    ) -> None:
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.canvas = canvas
        # In the combined backend this is the exchange service's reentrant
        # lock, so shuttle/exchange/print-shop writes all serialise together.
        self.lock = lock or threading.RLock()
        # The exchange consignment ledger: sticker existence, owner and the
        # current counter live there.  May be None for isolated route tests.
        self.exchange = exchange

        self.now = 0
        self.trips: dict[str, dict[str, Any]] = {}
        self.transfers: dict[str, dict[str, Any]] = {}
        # sticker_id -> transfer id for transfers that still block the item.
        self.active_by_sticker: dict[str, str] = {}
        # request id -> {"hash": content hash, "response": canonical answer}
        self.requests: dict[str, dict[str, str]] = {}
        self._counters = {"transfer": 0, "trip_seq": 0}

        self.journal = Journal(os.path.join(self.data_dir, JOURNAL_NAME))
        if replay:
            for event in self.journal.read_all():
                self._apply(event)

    # ==================================================================
    # Request-id idempotency boundary (same convention as exchange/printshop)
    # ==================================================================
    def _guarded(
        self,
        request_id: str,
        body: Mapping[str, Any],
        build: Callable[[], tuple[Any, dict[str, Any]]],
    ) -> dict[str, Any]:
        _require_nonempty_str(request_id, "request_id")
        content = {k: v for k, v in body.items() if k != "request_id"}
        try:
            content_hash = digest("Q", json.loads(canonical(content)))
        except (TypeError, ValueError) as exc:
            raise ShuttleError("bad_request", f"request body cannot be canonicalised: {exc}", 400) from exc
        with self.lock:
            prior = self.requests.get(request_id)
            if prior is not None:
                if prior["hash"] != content_hash:
                    raise ShuttleError(
                        "request_id_conflict",
                        "request id was already used with different content",
                        409,
                    )
                response = json.loads(prior["response"])
                response["replayed"] = True
                return response
            events, response = build()
            if events is None:
                events = []
            if isinstance(events, Mapping):
                events = [events]
            stored = dict(response)
            self.journal.append({
                "type": "request_record",
                "request_id": request_id,
                "hash": content_hash,
                "response": canonical(stored),
            })
            self._apply({
                "type": "request_record",
                "request_id": request_id,
                "hash": content_hash,
                "response": canonical(stored),
            })
            for event in events:
                self.journal.append(event)
                self._apply(event)
            result = dict(stored)
            result["replayed"] = False
            return result

    # ==================================================================
    # Duty officer: trip registration
    # ==================================================================
    def register_trip(
        self,
        request_id: str,
        *,
        trip_id: str,
        from_counter: str,
        to_counter: str,
        depart_minute: int,
        arrive_minute: int,
        capacity: int,
    ) -> dict[str, Any]:
        body = {
            "trip_id": trip_id,
            "from_counter": from_counter,
            "to_counter": to_counter,
            "depart_minute": depart_minute,
            "arrive_minute": arrive_minute,
            "capacity": capacity,
        }

        def build() -> tuple[dict[str, Any], dict[str, Any]]:
            tid = _require_nonempty_str(trip_id, "trip_id")
            origin = _require_nonempty_str(from_counter, "from_counter")
            destination = _require_nonempty_str(to_counter, "to_counter")
            depart = _require_minute(depart_minute, "depart_minute")
            arrive = _require_minute(arrive_minute, "arrive_minute")
            if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity <= 0:
                raise ShuttleError("bad_request", "capacity must be a positive integer", 400)
            if arrive <= depart:
                raise ShuttleError(
                    "bad_request",
                    f"arrive_minute ({arrive}) must be later than depart_minute ({depart})",
                    400,
                )
            if tid in self.trips:
                raise ShuttleError("trip_exists", f"trip number {tid} is already registered", 409)
            seq = self._counters["trip_seq"] + 1
            trip = {
                "id": tid,
                "seq": seq,
                "from_counter": origin,
                "to_counter": destination,
                "depart_minute": depart,
                "arrive_minute": arrive,
                "capacity": capacity,
                "status": R.TRIP_SCHEDULED,
                "reason": "",
                "seats": [],
                "manifest": None,
                "departed_minute": None,
                "signoffs": [],
            }
            event = {"type": "trip_registered", "trip": trip}
            return event, {"status": "registered", "trip": self._trip_view(trip)}

        return self._guarded(request_id, body, build)

    # ==================================================================
    # Duty officer: monotonic business clock and the missed-departure sweep
    # ==================================================================
    def advance_clock(self, request_id: str, *, minute: int) -> dict[str, Any]:
        body = {"minute": minute}

        def build() -> tuple[dict[str, Any], dict[str, Any]]:
            target = _require_minute(minute, "minute")
            if target < self.now:
                raise ShuttleError(
                    "clock_monotonic",
                    f"business minutes only advance: current minute is {self.now}, "
                    f"requested {target}",
                    409,
                    {"current_minute": self.now, "requested_minute": target},
                )
            releases = self._build_clock_releases(target)
            event = {"type": "clock_advanced", "minute": target, "releases": releases}
            response = {
                "status": "advanced",
                "minute": target,
                "previous_minute": self.now,
                "released": [
                    {
                        "transfer_id": rel["transfer_id"],
                        "reason": rel["reason"],
                        "trigger_trip_ids": list(rel["trigger_trip_ids"]),
                        "released_legs": len(rel["legs"]),
                    }
                    for rel in releases
                ],
            }
            return event, response

        return self._guarded(request_id, body, build)

    def _build_clock_releases(self, minute: int) -> list[dict[str, Any]]:
        """Rule 3: bookings on scheduled trips whose depart minute is past."""
        affected: dict[str, dict[str, Any]] = {}
        for trip in sorted(self.trips.values(), key=lambda t: t["seq"]):
            if trip["status"] != R.TRIP_SCHEDULED:
                continue
            if int(trip["depart_minute"]) >= minute:
                continue  # the registered minute has not been strictly crossed
            for seat in trip["seats"]:
                if seat["state"] != R.SEAT_RESERVED:
                    continue
                tid = seat["transfer_id"]
                rel = affected.get(tid)
                if rel is None:
                    rel = {
                        "transfer_id": tid,
                        "reason": RELEASE_CLOCK_CROSSED,
                        "trigger_trip_ids": [],
                        "legs": [],
                    }
                    affected[tid] = rel
                if trip["id"] not in rel["trigger_trip_ids"]:
                    rel["trigger_trip_ids"].append(trip["id"])
        return self._finalise_releases(affected)

    # ==================================================================
    # Duty officer: stop a not-yet-departed trip
    # ==================================================================
    def stop_trip(self, request_id: str, *, trip_id: str, reason: str = "") -> dict[str, Any]:
        body = {"trip_id": trip_id, "reason": reason}

        def build() -> tuple[Any, dict[str, Any]]:
            tid = _require_nonempty_str(trip_id, "trip_id")
            trip = self.trips.get(tid)
            if trip is None:
                raise ShuttleError("unknown_trip", f"no trip {tid}", 404)
            if trip["status"] == R.TRIP_STOPPED:
                return [], {
                    "status": "already_stopped",
                    "trip_id": tid,
                    "reason": trip.get("reason", ""),
                }
            if trip["status"] == R.TRIP_DEPARTED:
                raise ShuttleError(
                    "trip_departed",
                    "a departed trip cannot be stopped; loaded stickers stay in "
                    "transit until they are actually signed for",
                    409,
                )
            releases = self._releases_for_trip(trip, RELEASE_TRIP_STOPPED)
            event = {
                "type": "trip_stopped",
                "trip_id": tid,
                "reason": reason or "",
                "releases": releases,
            }
            return event, {
                "status": "stopped",
                "trip_id": tid,
                "reason": reason or "",
                "released": [
                    {"transfer_id": rel["transfer_id"], "released_legs": len(rel["legs"])}
                    for rel in releases
                ],
            }

        return self._guarded(request_id, body, build)

    # ==================================================================
    # Duty officer: depart a trip at its registered minute + manifest
    # ==================================================================
    def depart_trip(self, request_id: str, *, trip_id: str) -> dict[str, Any]:
        body = {"trip_id": trip_id}

        def build() -> tuple[dict[str, Any], dict[str, Any]]:
            tid = _require_nonempty_str(trip_id, "trip_id")
            trip = self.trips.get(tid)
            if trip is None:
                raise ShuttleError("unknown_trip", f"no trip {tid}", 404)
            if trip["status"] == R.TRIP_STOPPED:
                raise ShuttleError("trip_stopped", f"trip {tid} was stopped and cannot depart", 409)
            if trip["status"] == R.TRIP_DEPARTED:
                raise ShuttleError("trip_already_departed", f"trip {tid} already departed", 409)
            if self.now != int(trip["depart_minute"]):
                raise ShuttleError(
                    "departure_minute_mismatch",
                    f"trip {tid} must depart at its registered minute "
                    f"{trip['depart_minute']}; current business minute is {self.now}",
                    409,
                    {
                        "current_minute": self.now,
                        "depart_minute": trip["depart_minute"],
                    },
                )
            manifest, releases = self._build_departure_manifest(trip)
            event = {
                "type": "trip_departed",
                "trip_id": tid,
                "minute": self.now,
                "manifest": manifest,
                "releases": releases,
            }
            loaded = sum(1 for entry in manifest if entry["loaded"])
            not_loaded = len(manifest) - loaded
            return event, {
                "status": "departed",
                "trip": self._trip_view(
                    trip,
                    manifest=manifest,
                    status=R.TRIP_DEPARTED,
                    departed_minute=self.now,
                ),
                "loaded": loaded,
                "not_loaded": not_loaded,
                "released": [
                    {"transfer_id": rel["transfer_id"], "released_legs": len(rel["legs"])}
                    for rel in releases
                ],
            }

        return self._guarded(request_id, body, build)

    def _build_departure_manifest(
        self, trip: Mapping[str, Any]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Determine every booked sticker's loading outcome for this trip.

        The manifest lists all stickers booked on the trip; ``loaded`` is
        true exactly for those that are actually at the origin counter and
        whose turn this leg is (all preceding legs signed).  Every not
        loaded booking causes the owning transfer's *entire* set of still
        unloaded legs to be released.
        """
        manifest: list[dict[str, Any]] = []
        affected: dict[str, dict[str, Any]] = {}
        for seat in sorted(trip["seats"], key=lambda s: (s["sticker_id"], s["leg_id"])):
            if seat["state"] != R.SEAT_RESERVED:
                continue
            tid = seat["transfer_id"]
            tr = self.transfers.get(tid)
            leg = self._leg_record(tr, seat["leg_id"]) if tr is not None else None
            loaded = False
            reason: str | None = None
            if tr is None or leg is None or tr["status"] in (T_CANCELLED, T_COMPLETED, T_NO_ROUTE):
                reason = "transfer_not_open"
            else:
                prior = [
                    l for l in tr["legs"]
                    if l["attempt"] == leg["attempt"] and l["index"] < leg["index"]
                ]
                if any(l["state"] != R.SEAT_SIGNED for l in prior):
                    reason = "preceding_leg_not_signed"
                elif (
                    tr["location"].get("kind") != "counter"
                    or tr["location"].get("counter") != trip["from_counter"]
                ):
                    reason = "not_at_origin_counter"
                else:
                    loaded = True
            manifest.append({
                "sticker_id": seat["sticker_id"],
                "transfer_id": tid,
                "leg_id": seat["leg_id"],
                "attempt": seat["attempt"],
                "leg_index": seat["leg_index"],
                "loaded": loaded,
                "reason": reason,
                "minute": int(trip["depart_minute"]),
            })
            if not loaded:
                affected.setdefault(tid, {
                    "transfer_id": tid,
                    "reason": RELEASE_NOT_LOADED,
                    "trigger_trip_ids": [trip["id"]],
                    "legs": [],
                })
        releases = self._finalise_releases(affected)
        return manifest, releases

    # ==================================================================
    # Arrival counter: per-item sign-off against the loading record
    # ==================================================================
    def sign_off(
        self,
        request_id: str,
        *,
        trip_id: str,
        sticker_id: str,
        counter: str | None = None,
    ) -> dict[str, Any]:
        body = {"trip_id": trip_id, "sticker_id": sticker_id, "counter": counter}

        def build() -> tuple[Any, dict[str, Any]]:
            tid = _require_nonempty_str(trip_id, "trip_id")
            sid = _require_nonempty_str(sticker_id, "sticker_id")
            if counter is not None:
                _require_nonempty_str(counter, "counter")
            trip = self.trips.get(tid)
            if trip is None:
                raise ShuttleError("unknown_trip", f"no trip {tid}", 404)
            if trip["status"] != R.TRIP_DEPARTED or not trip.get("manifest"):
                raise ShuttleError(
                    "trip_not_departed",
                    f"trip {tid} has no generated departure loading list",
                    409,
                )
            entry = next(
                (m for m in trip["manifest"] if m["sticker_id"] == sid and m["loaded"]),
                None,
            )
            if entry is None:
                recorded = next(
                    (m for m in trip["manifest"] if m["sticker_id"] == sid), None
                )
                if recorded is not None:
                    raise ShuttleError(
                        "signoff_not_loaded",
                        "the sticker was booked on this trip but was not on the "
                        "actual loading record (it failed the loading checks)",
                        409,
                        {"reason": recorded.get("reason")},
                    )
                raise ShuttleError(
                    "unknown_loading_record",
                    f"sticker {sid} has no loading record on trip {tid}",
                    404,
                )
            existing = next((s for s in trip["signoffs"] if s["sticker_id"] == sid), None)
            if existing is not None:
                return [], {
                    "status": "already_signed",
                    "effect": "duplicate",
                    "signoff": {
                        "trip_id": tid,
                        "sticker_id": sid,
                        "minute": existing["minute"],
                        "counter": existing["counter"],
                    },
                }
            if self.now < int(trip["arrive_minute"]):
                raise ShuttleError(
                    "signoff_before_arrival",
                    f"sign-off at business minute {self.now} is before the registered "
                    f"arrival minute {trip['arrive_minute']}; late items are signed "
                    f"at/after arrival as well",
                    409,
                    {"current_minute": self.now, "arrive_minute": trip["arrive_minute"]},
                )
            arrival_counter = trip["to_counter"]
            if counter is not None and counter != arrival_counter:
                raise ShuttleError(
                    "wrong_counter",
                    f"trip {tid} arrives at counter {arrival_counter}, not {counter}",
                    409,
                    {"arrival_counter": arrival_counter, "requested_counter": counter},
                )
            tr = self.transfers[entry["transfer_id"]]
            completes = arrival_counter == tr["target_counter"]
            event = {
                "type": "sticker_signed",
                "trip_id": tid,
                "sticker_id": sid,
                "minute": self.now,
                "counter": arrival_counter,
                "transfer_id": tr["id"],
                "leg_id": entry["leg_id"],
                "completes": completes,
            }
            future_reserved = any(
                l["attempt"] == tr["attempt"]
                and l["index"] > self._leg_index(tr, entry["leg_id"])
                and l["state"] == R.SEAT_RESERVED
                for l in tr["legs"]
            )
            if completes:
                next_status = T_COMPLETED
            elif future_reserved:
                next_status = T_ACTIVE
            else:
                next_status = T_AWAITING
            response = {
                "status": "completed" if completes else "signed",
                "effect": "accepted",
                "signoff": {
                    "trip_id": tid,
                    "sticker_id": sid,
                    "minute": self.now,
                    "counter": arrival_counter,
                },
                "transfer_id": tr["id"],
                "transfer_status": next_status,
                "location": {"kind": "counter", "counter": arrival_counter},
            }
            return event, response

        return self._guarded(request_id, body, build)

    # ==================================================================
    # Student/owner: apply for a transfer with optimal route occupation
    # ==================================================================
    def apply_transfer(
        self,
        request_id: str,
        *,
        sticker_id: str,
        target_counter: str,
        latest_arrive_minute: int,
        student: str | None = None,
    ) -> dict[str, Any]:
        body = {
            "sticker_id": sticker_id,
            "target_counter": target_counter,
            "latest_arrive_minute": latest_arrive_minute,
            "student": student,
        }

        def build() -> tuple[dict[str, Any], dict[str, Any]]:
            sid = _require_nonempty_str(sticker_id, "sticker_id")
            target = _require_nonempty_str(target_counter, "target_counter")
            deadline = _require_minute(latest_arrive_minute, "latest_arrive_minute")
            if student is not None:
                _require_nonempty_str(student, "student")
            if self.exchange is None:
                raise ShuttleError(
                    "exchange_unavailable",
                    "shuttle transfer requires the exchange consignment ledger",
                    500,
                )
            sticker = self.exchange.stickers.get(sid)
            if sticker is None:
                raise ShuttleError("unknown_sticker", f"no sticker {sid}", 404)
            if sticker.get("status") == "claimed":
                raise ShuttleError(
                    "sticker_claimed",
                    "the sticker has already been scanned out and cannot be transferred",
                    409,
                )
            owner = sticker["owner"]
            if student is not None and student != owner:
                raise ShuttleError(
                    "not_owner",
                    f"the sticker currently belongs to {owner}; only its owner may "
                    "request a transfer",
                    409,
                    {"owner": owner},
                )
            if self.exchange._is_reserved(sid):  # noqa: SLF001 - existing reservation truth
                raise ShuttleError(
                    "sticker_reserved",
                    "the sticker is retained by an open exchange order and cannot be "
                    "transferred until that circle settles or cancels",
                    409,
                )
            existing = self.active_by_sticker.get(sid)
            if existing is not None:
                raise ShuttleError(
                    "transfer_exists",
                    f"sticker {sid} already has an unfinished transfer {existing}",
                    409,
                    {"transfer_id": existing},
                )
            origin = str(sticker["counter"])
            if target == origin:
                raise ShuttleError(
                    "same_counter",
                    f"target counter must differ from the sticker's current counter {origin}",
                    400,
                    {"current_counter": origin},
                )

            route = self._best_route(origin, target, deadline)
            seq = self._counters["transfer"] + 1
            transfer_id = digest(
                "TR",
                {
                    "seq": seq,
                    "canvas": self.canvas,
                    "sticker": sid,
                    "target": target,
                    "deadline": deadline,
                    "now": self.now,
                },
            )
            if route is None:
                # First application with no feasible route: no transfer is
                # opened and the physical item keeps its original business.
                record = self._make_transfer_record(
                    transfer_id, seq, sid, owner, origin, target, deadline,
                    attempt=0, legs=[], attempts=[],
                    status=T_NO_ROUTE,
                )
                event = {"type": "transfer_applied", "transfer": record, "seats": []}
                return event, {
                    "status": T_NO_ROUTE,
                    "transfer": self._transfer_view(record),
                    "route": None,
                    "message": "no feasible route within the deadline; the sticker "
                               "continues its original counter/exchange business",
                }

            legs, seats = self._build_legs_and_seats(transfer_id, sid, 1, route)
            attempts = [{
                "attempt": 1,
                "created_minute": self.now,
                "trip_ids": [str(t["id"]) for t in route],
                "outcome": "active",
            }]
            record = self._make_transfer_record(
                transfer_id, seq, sid, owner, origin, target, deadline,
                attempt=1, legs=legs, attempts=attempts, status=T_ACTIVE,
            )
            event = {"type": "transfer_applied", "transfer": record, "seats": seats}
            return event, {
                "status": "accepted",
                "transfer": self._transfer_view(record),
                "route": R.route_summary(route),
                "arrival_minute": int(route[-1]["arrive_minute"]),
                "leg_count": len(route),
            }

        return self._guarded(request_id, body, build)

    # ==================================================================
    # Re-route after the current route was lost while at a counter
    # ==================================================================
    def reroute_transfer(self, request_id: str, *, transfer_id: str) -> dict[str, Any]:
        body = {"transfer_id": transfer_id}

        def build() -> tuple[Any, dict[str, Any]]:
            tid = _require_nonempty_str(transfer_id, "transfer_id")
            tr = self.transfers.get(tid)
            if tr is None:
                raise ShuttleError("unknown_transfer", f"no transfer {tid}", 404)
            if tr["status"] != T_AWAITING:
                raise ShuttleError(
                    "reroute_not_available",
                    f"transfer {tid} is {tr['status']}; re-routing is available only "
                    "after its route is lost and the sticker is at a counter",
                    409,
                    {"status": tr["status"]},
                )
            location = tr["location"]
            if location.get("kind") != "counter":
                raise ShuttleError(
                    "sticker_in_transit",
                    "the sticker is still on a loaded trip; sign it at the arrival "
                    "counter before re-routing",
                    409,
                    {"location": dict(location)},
                )
            route = self._best_route(
                str(location["counter"]), tr["target_counter"], int(tr["deadline"])
            )
            if route is None:
                return [], {
                    "status": T_AWAITING,
                    "transfer": self._transfer_view(tr),
                    "route": None,
                    "message": "still no feasible route under the original deadline; "
                               "the transfer remains awaiting_route and can be retried or cancelled",
                }
            new_attempt = int(tr["attempt"]) + 1
            legs, seats = self._build_legs_and_seats(
                tr["id"], tr["sticker_id"], new_attempt, route
            )
            attempt_summary = {
                "attempt": new_attempt,
                "created_minute": self.now,
                "trip_ids": [str(t["id"]) for t in route],
                "outcome": "active",
            }
            updated = dict(tr)
            updated["legs"] = list(tr["legs"]) + legs
            updated["attempt"] = new_attempt
            updated["status"] = T_ACTIVE
            event = {
                "type": "transfer_rerouted",
                "transfer_id": tid,
                "attempt": new_attempt,
                "legs": legs,
                "seats": seats,
                "attempt_summary": attempt_summary,
            }
            return event, {
                "status": "rerouted",
                "transfer": self._transfer_view(updated),
                "route": R.route_summary(route),
                "arrival_minute": int(route[-1]["arrive_minute"]),
                "leg_count": len(route),
            }

        return self._guarded(request_id, body, build)

    # ==================================================================
    # Owner cancellation while the sticker is at a counter
    # ==================================================================
    def cancel_transfer(
        self,
        request_id: str,
        *,
        transfer_id: str,
        student: str | None = None,
    ) -> dict[str, Any]:
        body = {"transfer_id": transfer_id, "student": student}

        def build() -> tuple[dict[str, Any], dict[str, Any]]:
            tid = _require_nonempty_str(transfer_id, "transfer_id")
            tr = self.transfers.get(tid)
            if tr is None:
                raise ShuttleError("unknown_transfer", f"no transfer {tid}", 404)
            if student is not None:
                _require_nonempty_str(student, "student")
                if student != tr["owner"]:
                    raise ShuttleError(
                        "not_owner",
                        f"transfer {tid} belongs to {tr['owner']}",
                        409,
                        {"owner": tr["owner"]},
                    )
            if tr["status"] not in (T_ACTIVE, T_AWAITING):
                raise ShuttleError(
                    "transfer_closed",
                    f"transfer {tid} is already {tr['status']}",
                    409,
                    {"status": tr["status"]},
                )
            if tr["location"].get("kind") != "counter":
                raise ShuttleError(
                    "sticker_in_transit",
                    "a transfer can only be cancelled while the sticker is at a "
                    "counter; wait for the loaded trip to be signed",
                    409,
                    {"location": dict(tr["location"])},
                )
            counter = str(tr["location"]["counter"])
            legs_refs = [
                {"leg_id": leg["leg_id"], "trip_id": leg["trip_id"]}
                for leg in tr["legs"]
                if leg["state"] == R.SEAT_RESERVED
            ]
            release = {
                "transfer_id": tid,
                "reason": RELEASE_CANCELLED,
                "trigger_trip_ids": [],
                "legs": legs_refs,
            }
            event = {
                "type": "transfer_cancelled",
                "transfer_id": tid,
                "minute": self.now,
                "counter": counter,
                "releases": [release],
            }
            updated = dict(tr)
            updated["status"] = T_CANCELLED
            updated["cancelled_minute"] = self.now
            return event, {
                "status": T_CANCELLED,
                "transfer": self._transfer_view(updated),
                "counter": counter,
                "released_legs": len(legs_refs),
                "message": f"the sticker is kept at counter {counter} and the original "
                          "claim/exchange entries are available again",
            }

        return self._guarded(request_id, body, build)

    # ==================================================================
    # Reads
    # ==================================================================
    def get_clock(self) -> dict[str, Any]:
        with self.lock:
            return {"minute": self.now}

    def list_trips(self) -> dict[str, Any]:
        with self.lock:
            return {"trips": [self._trip_full_view(t) for t in sorted(
                self.trips.values(), key=lambda t: t["seq"])]}

    def get_trip(self, trip_id: str) -> dict[str, Any]:
        with self.lock:
            trip = self.trips.get(trip_id)
            if trip is None:
                raise ShuttleError("unknown_trip", f"no trip {trip_id}", 404)
            return {"trip": self._trip_full_view(trip)}

    def list_transfers(self) -> dict[str, Any]:
        with self.lock:
            return {"transfers": [self._transfer_view(t) for t in sorted(
                self.transfers.values(), key=lambda t: t["seq"])]}

    def get_transfer(self, transfer_id: str) -> dict[str, Any]:
        with self.lock:
            tr = self.transfers.get(transfer_id)
            if tr is None:
                raise ShuttleError("unknown_transfer", f"no transfer {transfer_id}", 404)
            return {"transfer": self._transfer_view(tr)}

    def get_sticker_location(self, sticker_id: str) -> dict[str, Any]:
        with self.lock:
            tr_id = self.active_by_sticker.get(sticker_id)
            if tr_id is not None:
                tr = self.transfers[tr_id]
                location = dict(tr["location"])
                return {
                    "sticker_id": sticker_id,
                    "found": True,
                    "owner": tr["owner"],
                    "location": location,
                    "transfer_id": tr_id,
                    "transfer_status": tr["status"],
                    "in_transit_trip": location.get("trip_id") if location["kind"] == "transit" else None,
                }
            if self.exchange is not None and sticker_id in self.exchange.stickers:
                sticker = self.exchange.stickers[sticker_id]
                return {
                    "sticker_id": sticker_id,
                    "found": True,
                    "owner": sticker["owner"],
                    "location": {"kind": "counter", "counter": sticker["counter"]},
                    "transfer_id": None,
                    "transfer_status": None,
                    "in_transit_trip": None,
                    "sticker_status": sticker["status"],
                }
            raise ShuttleError("unknown_sticker", f"no sticker {sticker_id}", 404)

    def list_in_transit(self) -> dict[str, Any]:
        with self.lock:
            items = []
            for tr in sorted(self.transfers.values(), key=lambda t: t["seq"]):
                loc = tr["location"]
                if tr["status"] in (T_COMPLETED, T_CANCELLED, T_NO_ROUTE) or loc.get("kind") != "transit":
                    continue
                trip = self.trips.get(loc["trip_id"])
                items.append({
                    "sticker_id": tr["sticker_id"],
                    "owner": tr["owner"],
                    "transfer_id": tr["id"],
                    "trip_id": loc["trip_id"],
                    "leg_id": loc.get("leg_id"),
                    "trip": self._trip_view(trip) if trip is not None else None,
                })
            return {"in_transit": items}

    def route_preview(
        self,
        *,
        target_counter: str,
        latest_arrive_minute: int,
        from_counter: str | None = None,
        sticker_id: str | None = None,
    ) -> dict[str, Any]:
        """Compute the optimal route without occupying seats or writing."""
        with self.lock:
            target = _require_nonempty_str(target_counter, "target_counter")
            deadline = _require_minute(latest_arrive_minute, "latest_arrive_minute")
            origin = from_counter
            if origin is None:
                if not sticker_id or self.exchange is None:
                    raise ShuttleError(
                        "bad_request",
                        "provide from_counter or a known sticker_id",
                        400,
                    )
                sticker = self.exchange.stickers.get(sticker_id)
                if sticker is None:
                    raise ShuttleError("unknown_sticker", f"no sticker {sticker_id}", 404)
                origin = str(sticker["counter"])
            origin = _require_nonempty_str(origin, "from_counter")
            route = self._best_route(origin, target, deadline)
            if route is None:
                return {
                    "status": "no_route",
                    "origin_counter": origin,
                    "target_counter": target,
                    "deadline": deadline,
                    "minute": self.now,
                    "route": None,
                }
            summary = R.route_summary(route)
            return {
                "status": "route",
                "origin_counter": origin,
                "target_counter": target,
                "deadline": deadline,
                "minute": self.now,
                "route": summary,
                "selection_key": list(R.route_key(route)),
            }

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "canvas": self.canvas,
                "clock_minute": self.now,
                "trips": [self._trip_full_view(t) for t in sorted(
                    self.trips.values(), key=lambda t: t["seq"])],
                "transfers": [self._transfer_view(t) for t in sorted(
                    self.transfers.values(), key=lambda t: t["seq"])],
            }

    def has_unfinished_transfer(self, sticker_id: str) -> bool:
        """Hook installed on the exchange service's claim/entry guards."""
        with self.lock:
            return sticker_id in self.active_by_sticker

    def close(self) -> None:
        with self.lock:
            self.journal.close()

    # ==================================================================
    # Planning / release helpers (called inside the guarded lock)
    # ==================================================================
    def _occupied_map(self) -> dict[str, int]:
        return {
            tid: sum(1 for seat in trip["seats"] if seat["state"] == R.SEAT_RESERVED)
            for tid, trip in self.trips.items()
        }

    def _best_route(
        self, origin: str, target: str, deadline: int
    ) -> list[dict[str, Any]] | None:
        return R.plan_route(
            origin=origin,
            target=target,
            deadline=deadline,
            trips=list(self.trips.values()),
            now=self.now,
            occupied=self._occupied_map(),
        )

    def _releases_for_trip(self, trip: Mapping[str, Any], reason: str) -> list[dict[str, Any]]:
        affected: dict[str, dict[str, Any]] = {}
        for seat in trip["seats"]:
            if seat["state"] != R.SEAT_RESERVED:
                continue
            tid = seat["transfer_id"]
            rel = affected.setdefault(tid, {
                "transfer_id": tid,
                "reason": reason,
                "trigger_trip_ids": [trip["id"]],
                "legs": [],
            })
            if trip["id"] not in rel["trigger_trip_ids"]:
                rel["trigger_trip_ids"].append(trip["id"])
        return self._finalise_releases(affected)

    def _finalise_releases(
        self, affected: Mapping[str, dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Expand each affected transfer to ALL its still-reserved legs."""
        releases: list[dict[str, Any]] = []
        for tid in sorted(affected):
            base = affected[tid]
            tr = self.transfers.get(tid)
            legs_refs: list[dict[str, str]] = []
            if tr is not None:
                seen: set[str] = set()
                for leg in tr["legs"]:
                    if leg["state"] == R.SEAT_RESERVED and leg["leg_id"] not in seen:
                        seen.add(leg["leg_id"])
                        legs_refs.append({"leg_id": leg["leg_id"], "trip_id": leg["trip_id"]})
            releases.append({
                "transfer_id": tid,
                "reason": base["reason"],
                "trigger_trip_ids": list(base.get("trigger_trip_ids", [])),
                "legs": legs_refs,
            })
        return releases

    @staticmethod
    def _leg_record(tr: Mapping[str, Any] | None, leg_id: str) -> Mapping[str, Any] | None:
        if tr is None:
            return None
        return next((l for l in tr["legs"] if l["leg_id"] == leg_id), None)

    @staticmethod
    def _leg_index(tr: Mapping[str, Any], leg_id: str) -> int:
        leg = ShuttleService._leg_record(tr, leg_id)
        return int(leg["index"]) if leg is not None else 0

    def _make_transfer_record(
        self,
        transfer_id: str,
        seq: int,
        sticker_id: str,
        owner: str,
        origin: str,
        target: str,
        deadline: int,
        *,
        attempt: int,
        legs: list[dict[str, Any]],
        attempts: list[dict[str, Any]],
        status: str,
    ) -> dict[str, Any]:
        return {
            "id": transfer_id,
            "seq": seq,
            "sticker_id": sticker_id,
            "owner": owner,
            "origin_counter": origin,
            "target_counter": target,
            "deadline": deadline,
            "status": status,
            "attempt": attempt,
            "created_minute": self.now,
            "completed_minute": None,
            "cancelled_minute": None,
            "legs": legs,
            "attempts": attempts,
            "location": {"kind": "counter", "counter": origin},
        }

    @staticmethod
    def _build_legs_and_seats(
        transfer_id: str, sticker_id: str, attempt: int, route: Sequence[Mapping[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        legs: list[dict[str, Any]] = []
        seats: list[dict[str, Any]] = []
        for index, trip in enumerate(route):
            leg_id = f"{transfer_id}-a{attempt}-l{index}"
            legs.append({
                "leg_id": leg_id,
                "attempt": attempt,
                "index": index,
                "trip_id": str(trip["id"]),
                "from_counter": str(trip["from_counter"]),
                "to_counter": str(trip["to_counter"]),
                "depart_minute": int(trip["depart_minute"]),
                "arrive_minute": int(trip["arrive_minute"]),
                "state": R.SEAT_RESERVED,
                "loaded_minute": None,
                "signoff_minute": None,
                "signoff_counter": None,
            })
            seats.append({
                "leg_id": leg_id,
                "trip_id": str(trip["id"]),
                "transfer_id": transfer_id,
                "sticker_id": sticker_id,
                "attempt": attempt,
                "leg_index": index,
                "state": R.SEAT_RESERVED,
            })
        return legs, seats

    def _project_counter(self, sticker_id: str, counter: str) -> None:
        """Project shuttle location into the exchange counter ledger.

        Same rebuildable-projection pattern as print-shop deliveries: the
        shuttle journal is the authority for transfers; the exchange ledger
        counter moves are replayed by shuttle events on restart.
        """
        if self.exchange is not None:
            self.exchange._apply({  # noqa: SLF001 - projection into counter ledger
                "type": "sticker_counter_projected",
                "sticker_id": sticker_id,
                "counter": counter,
            })

    # ==================================================================
    # Event application (live path and journal replay)
    # ==================================================================
    def _apply(self, event: Mapping[str, Any]) -> None:
        etype = event["type"]
        if etype == "request_record":
            self.requests[event["request_id"]] = {
                "hash": event["hash"],
                "response": event["response"],
            }
            return
        if etype == "trip_registered":
            trip = dict(event["trip"])
            trip["seats"] = [dict(s) for s in trip.get("seats", [])]
            trip["manifest"] = (
                None if trip.get("manifest") is None
                else [dict(m) for m in trip["manifest"]]
            )
            trip["signoffs"] = [dict(s) for s in trip.get("signoffs", [])]
            self.trips[trip["id"]] = trip
            self._counters["trip_seq"] = max(self._counters["trip_seq"], int(trip["seq"]))
            return
        if etype == "clock_advanced":
            self.now = max(self.now, int(event["minute"]))
            self._apply_releases(event.get("releases", []))
            return
        if etype == "trip_stopped":
            trip = self.trips[event["trip_id"]]
            trip["status"] = R.TRIP_STOPPED
            trip["reason"] = event.get("reason", "")
            self._apply_releases(event.get("releases", []))
            return
        if etype == "trip_departed":
            trip = self.trips[event["trip_id"]]
            trip["status"] = R.TRIP_DEPARTED
            trip["departed_minute"] = int(event["minute"])
            trip["manifest"] = [dict(m) for m in event["manifest"]]
            trip["signoffs"] = []
            for entry in event["manifest"]:
                if not entry.get("loaded"):
                    continue
                seat = self._find_seat(trip, entry["leg_id"])
                if seat is not None:
                    seat["state"] = R.SEAT_LOADED
                leg = self._leg_record(self.transfers[entry["transfer_id"]], entry["leg_id"])
                if leg is not None:
                    leg["state"] = R.SEAT_LOADED
                    leg["loaded_minute"] = int(event["minute"])
                tr = self.transfers[entry["transfer_id"]]
                tr["location"] = {
                    "kind": "transit",
                    "trip_id": trip["id"],
                    "leg_id": entry["leg_id"],
                }
            self._apply_releases(event.get("releases", []))
            return
        if etype == "sticker_signed":
            trip = self.trips[event["trip_id"]]
            trip["signoffs"].append({
                "sticker_id": event["sticker_id"],
                "minute": int(event["minute"]),
                "counter": event["counter"],
            })
            seat = self._find_seat(trip, event["leg_id"])
            if seat is not None:
                seat["state"] = R.SEAT_SIGNED
            tr = self.transfers[event["transfer_id"]]
            leg = self._leg_record(tr, event["leg_id"])
            if leg is not None:
                leg["state"] = R.SEAT_SIGNED
                leg["signoff_minute"] = int(event["minute"])
                leg["signoff_counter"] = event["counter"]
            tr["location"] = {"kind": "counter", "counter": event["counter"]}
            self._project_counter(event["sticker_id"], event["counter"])
            if event.get("completes"):
                tr["status"] = T_COMPLETED
                tr["completed_minute"] = int(event["minute"])
                self.active_by_sticker.pop(event["sticker_id"], None)
                self._mark_attempt(tr, "completed")
            else:
                self._refresh_after_release(tr)
                if tr["status"] == T_AWAITING:
                    self._mark_attempt(tr, "interrupted")
            return
        if etype == "transfer_applied":
            record = dict(event["transfer"])
            record["legs"] = [dict(l) for l in record.get("legs", [])]
            record["attempts"] = [dict(a) for a in record.get("attempts", [])]
            self.transfers[record["id"]] = record
            self._counters["transfer"] = max(self._counters["transfer"], int(record["seq"]))
            for seat in event.get("seats", []):
                self.trips[seat["trip_id"]]["seats"].append(dict(seat))
            if record["status"] == T_ACTIVE:
                self.active_by_sticker[record["sticker_id"]] = record["id"]
            return
        if etype == "transfer_rerouted":
            tr = self.transfers[event["transfer_id"]]
            tr["attempt"] = int(event["attempt"])
            tr["status"] = T_ACTIVE
            tr["legs"].extend(dict(l) for l in event["legs"])
            tr["attempts"].append(dict(event["attempt_summary"]))
            for seat in event["seats"]:
                self.trips[seat["trip_id"]]["seats"].append(dict(seat))
            self.active_by_sticker[tr["sticker_id"]] = tr["id"]
            return
        if etype == "transfer_cancelled":
            tr = self.transfers[event["transfer_id"]]
            self._apply_releases(event.get("releases", []))
            tr["status"] = T_CANCELLED
            tr["cancelled_minute"] = int(event["minute"])
            self.active_by_sticker.pop(tr["sticker_id"], None)
            self._project_counter(tr["sticker_id"], event["counter"])
            return
        raise ShuttleError("journal_error", f"unknown shuttle event type {etype}", 500)

    def _apply_releases(self, releases: Sequence[Mapping[str, Any]]) -> None:
        affected: set[str] = set()
        for rel in releases:
            tid = rel["transfer_id"]
            tr = self.transfers.get(tid)
            if tr is None:
                raise ShuttleError(
                    "journal_error", f"release references unknown transfer {tid}", 500
                )
            affected.add(tid)
            for ref in rel.get("legs", []):
                leg_id = ref["leg_id"]
                leg = self._leg_record(tr, leg_id)
                if leg is not None and leg["state"] == R.SEAT_RESERVED:
                    leg["state"] = R.SEAT_RELEASED
                    if leg["attempt"] == tr["attempt"]:
                        self._mark_attempt(tr, "interrupted")
                trip = self.trips.get(ref["trip_id"])
                if trip is not None:
                    seat = self._find_seat(trip, leg_id)
                    if seat is not None and seat["state"] == R.SEAT_RESERVED:
                        seat["state"] = R.SEAT_RELEASED
        for tid in sorted(affected):
            self._refresh_after_release(self.transfers[tid])

    def _refresh_after_release(self, tr: dict[str, Any]) -> None:
        """Recompute transfer status after its unloaded legs were freed."""
        if tr["status"] in (T_COMPLETED, T_CANCELLED, T_NO_ROUTE):
            return
        current_legs = [l for l in tr["legs"] if l["attempt"] == tr["attempt"]]
        if any(l["state"] == R.SEAT_LOADED for l in current_legs):
            # A loaded leg is still physically in transit.
            tr["status"] = T_ACTIVE
            self.active_by_sticker[tr["sticker_id"]] = tr["id"]
            return
        if any(l["state"] == R.SEAT_RESERVED for l in current_legs):
            tr["status"] = T_ACTIVE
            self.active_by_sticker[tr["sticker_id"]] = tr["id"]
            return
        # No leg left to travel in this attempt: the sticker is back at a
        # counter (the last sign-off counter, or the origin if it never loaded).
        tr["status"] = T_AWAITING
        self.active_by_sticker[tr["sticker_id"]] = tr["id"]

    @staticmethod
    def _mark_attempt(tr: dict[str, Any], outcome: str) -> None:
        for attempt in tr.get("attempts", []):
            if attempt["attempt"] == tr["attempt"] and attempt.get("outcome") == "active":
                attempt["outcome"] = outcome

    @staticmethod
    def _find_seat(trip: Mapping[str, Any], leg_id: str) -> dict[str, Any] | None:
        return next((s for s in trip["seats"] if s["leg_id"] == leg_id), None)

    # ==================================================================
    # View builders (pure; called under the lock or on constructed records)
    # ==================================================================
    @staticmethod
    def _seat_counts(trip: Mapping[str, Any]) -> dict[str, int]:
        counts = {
            R.SEAT_RESERVED: 0,
            R.SEAT_LOADED: 0,
            R.SEAT_SIGNED: 0,
            R.SEAT_RELEASED: 0,
        }
        for seat in trip.get("seats", []):
            counts[seat["state"]] = counts.get(seat["state"], 0) + 1
        return counts

    def _trip_view(
        self,
        trip: Mapping[str, Any],
        *,
        manifest: Sequence[Mapping[str, Any]] | None = None,
        status: str | None = None,
        departed_minute: int | None = None,
    ) -> dict[str, Any]:
        effective_status = status or str(trip["status"])
        counts = self._seat_counts(trip)
        return {
            "id": trip["id"],
            "seq": trip["seq"],
            "from_counter": trip["from_counter"],
            "to_counter": trip["to_counter"],
            "depart_minute": trip["depart_minute"],
            "arrive_minute": trip["arrive_minute"],
            "capacity": trip["capacity"],
            "status": effective_status,
            "reason": trip.get("reason", ""),
            "current_minute": self.now,
            "departed_minute": (
                departed_minute if departed_minute is not None else trip.get("departed_minute")
            ),
            "seat_counts": counts,
            "reserved_seats": counts[R.SEAT_RESERVED],
            "remaining_capacity": (
                max(0, int(trip["capacity"]) - counts[R.SEAT_RESERVED])
                if effective_status == R.TRIP_SCHEDULED
                else None
            ),
            "seats": [dict(s) for s in trip.get("seats", [])],
            "manifest": [
                dict(m) for m in (manifest if manifest is not None else trip.get("manifest") or [])
            ],
            "signoffs": [dict(s) for s in trip.get("signoffs", [])],
        }

    def _trip_full_view(self, trip: Mapping[str, Any]) -> dict[str, Any]:
        return self._trip_view(trip)

    @staticmethod
    def _leg_view(leg: Mapping[str, Any]) -> dict[str, Any]:
        return dict(leg)

    def _transfer_view(self, tr: Mapping[str, Any]) -> dict[str, Any]:
        current_legs = [l for l in tr["legs"] if l["attempt"] == tr["attempt"]]
        location = dict(tr["location"])
        return {
            "id": tr["id"],
            "seq": tr["seq"],
            "sticker_id": tr["sticker_id"],
            "owner": tr["owner"],
            "origin_counter": tr["origin_counter"],
            "target_counter": tr["target_counter"],
            "deadline": tr["deadline"],
            "created_minute": tr["created_minute"],
            "status": tr["status"],
            "attempt": tr["attempt"],
            "location": location,
            "completed_minute": tr.get("completed_minute"),
            "cancelled_minute": tr.get("cancelled_minute"),
            "current_route": [self._leg_view(l) for l in current_legs],
            "leg_count": len(current_legs),
            "arrival_minute": current_legs[-1]["arrive_minute"] if current_legs else None,
            "attempts": [dict(a) for a in tr.get("attempts", [])],
            "legs": [self._leg_view(l) for l in tr["legs"]],
            "can_cancel": (
                tr["status"] in (T_ACTIVE, T_AWAITING) and location.get("kind") == "counter"
            ),
            "can_reroute": tr["status"] == T_AWAITING and location.get("kind") == "counter",
        }
