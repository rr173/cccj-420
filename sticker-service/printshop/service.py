"""Print-shop domain service built on the existing sticker-art backend.

The service owns the print-shop side of the flow described by the school
print shop:

* **reservations** — one booking per student with per-design quantities.
  Reservations have a registration sequence number that defines FIFO
  priority.  A booking can be cancelled in full until its package is handed
  to the consignment counter.
* **shortage aggregation** — active (non-cancelled, non-delivered) bookings
  are summed per stamped work; qualified physical items not yet delivered and
  still-pending cells of open print orders are deducted, with the gap floored
  at zero.
* **print orders** — a caller-supplied candidate layout set is solved by
  :mod:`printshop.solver`; the optimal count vector becomes one durable order
  whose every sheet records its fixed layout, paper number and cell numbers.
* **acceptance** — cells are reported qualified/waste in batches or singly,
  out of order.  A repeated verdict is a no-op; changing a verdict is
  rejected.  A qualified cell is born as exactly one system-generated
  physical item traceable to that unique cell.
* **stop** — stopping an order invalidates every not-yet-accepted cell; late
  reports for those cells are refused, while already-qualified items stay
  usable.
* **delivery** — issuing a reservation first greedily retains qualified
  goods for every earlier active booking (as many as exist); only the
  remainder may cover the target's full package.  Delivery is one atomic
  event: the whole package is handed to the same print-shop consignment
  counter (the :class:`CounterPort` bridges to the existing exchange counter),
  ownership goes to the ordering student and the reservation↔item mapping is
  persisted.

Concurrency and durability follow the established exchange backend
conventions: one reentrant lock serialises every mutation, every write carries
a client request id with same-id/same-content replay returning the original
answer, and every committed change is fsynced to an append-only checksummed
journal that rebuilds all state (including the idempotency table) on restart.
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any, Callable, Mapping, Protocol, Sequence

from sticker.merge import merge_bundle
from sticker.model import canonical, digest
from sticker.server import Server

from .journal import Journal
from .solver import SolverError, optimize, normalize_layouts

PRINT_JOURNAL_NAME = "printshop.journal"

# Namespace for print-shop generated physical ids.  The manual consignment
# entry (POST /stickers in the exchange backend) must never register an id in
# this namespace; the combined HTTP entry enforces that guard.
ITEM_ID_PREFIX = "PSITEM-"

VERDICTS = ("qualified", "waste")


class PrintShopError(Exception):
    """Domain failure; the HTTP layer maps ``http`` to a status code."""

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
        raise PrintShopError("bad_request", f"{field} must be a non-empty string", 400)
    return value


def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PrintShopError("bad_request", f"{field} must be a positive integer", 400)
    return value


def make_item_id(order_id: str, sheet_no: int, cell_no: int) -> str:
    """Deterministic, globally unique physical id for one qualified cell."""
    return ITEM_ID_PREFIX + digest(
        "I", {"order": order_id, "sheet": sheet_no, "cell": cell_no}
    )[1:]


class CounterPort(Protocol):
    """The consignment counter that receives delivered packages."""

    def hand_over(self, *, delivery: Mapping[str, Any]) -> None: ...


class RecordingCounter:
    """In-process counter used by standalone service/demo/tests."""

    def __init__(self) -> None:
        self.packages: list[dict[str, Any]] = []

    def hand_over(self, *, delivery: Mapping[str, Any]) -> None:
        self.packages.append(dict(delivery))


class PrintShopService:
    """In-process, thread-safe authority for one print-shop canvas."""

    def __init__(
        self,
        data_dir: str,
        canvas: str = "canvas-1",
        *,
        lock: threading.RLock | None = None,
        sticker_server: Server | None = None,
        counter: CounterPort | None = None,
        default_counter: str = "printshop-counter",
    ) -> None:
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.canvas = canvas
        # The combined HTTP entry shares the exchange service's lock so that
        # print-shop writes and manual counter registrations serialise together.
        self.lock = lock or threading.RLock()
        # Existing stamped-work authority (shared with the exchange backend
        # in the combined server; a private one for standalone use).
        self.sticker_server = sticker_server or Server(canvas, now="printshop-tick")
        self.counter: CounterPort | None = counter if counter is not None else RecordingCounter()
        self.default_counter = default_counter

        self.ingested_bundles: set[str] = set()
        self.reservations: dict[str, dict[str, Any]] = {}
        self.orders: dict[str, dict[str, Any]] = {}
        self.items: dict[str, dict[str, Any]] = {}
        self.deliveries: dict[str, dict[str, Any]] = {}
        # request id -> {"hash": content hash, "response": canonical answer}
        self.requests: dict[str, dict[str, str]] = {}
        self._counters = {"reservation": 0, "order": 0}

        self.journal = Journal(os.path.join(self.data_dir, PRINT_JOURNAL_NAME))
        for event in self.journal.read_all():
            self._apply(event)

    # ==================================================================
    # Request-id idempotency boundary (same convention as exchange)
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
            # Same canonical-hash convention as exchange.service._guarded.
            content_hash = digest("Q", json.loads(canonical(content)))
        except (TypeError, ValueError) as exc:
            raise PrintShopError("bad_request", f"request body cannot be canonicalised: {exc}", 400) from exc
        with self.lock:
            prior = self.requests.get(request_id)
            if prior is not None:
                if prior["hash"] != content_hash:
                    raise PrintShopError(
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
    # Stamped-work ingestion (same original service rules)
    # ==================================================================
    def ingest_bundle(self, request_id: str, bundle: Mapping[str, Any]) -> dict[str, Any]:
        body = {"bundle": bundle}

        def build() -> tuple[dict[str, Any], dict[str, Any]]:
            if not isinstance(bundle, dict) or bundle.get("canvas") != self.canvas:
                raise PrintShopError("bad_request", f"bundle is not for canvas {self.canvas}", 400)
            event = {"type": "bundle_ingested", "bundle": dict(bundle)}
            report = merge_bundle(self.sticker_server.state, bundle)
            sealed_now = sorted(
                wid for wid, work in self.sticker_server.state.works.items()
                if work.get("status") == "sealed"
            )
            response = {
                "status": "ingested",
                "bundle": bundle.get("bundle_id"),
                "report": report.to_dict(),
                "sealed_works": sealed_now,
            }
            return event, response

        return self._guarded(request_id, body, build)

    def is_sealed(self, work_id: str) -> bool:
        return self.sticker_server.state.work_status(work_id) == "sealed"

    def _require_sealed(self, work_id: str) -> None:
        if not self.is_sealed(work_id):
            raise PrintShopError(
                "work_not_sealed",
                f"work {work_id} has no valid seal result in this service",
                409,
            )

    # ==================================================================
    # Reservations
    # ==================================================================
    def register_reservation(
        self,
        request_id: str,
        *,
        student: str,
        items: Mapping[str, int],
    ) -> dict[str, Any]:
        body = {"student": student, "items": dict(items)}

        def build() -> tuple[dict[str, Any], dict[str, Any]]:
            _require_nonempty_str(student, "student")
            if not isinstance(items, Mapping) or not items:
                raise PrintShopError("bad_request", "items must be a non-empty object of work_id -> qty", 400)
            lines: list[dict[str, Any]] = []
            for work_id, qty in items.items():
                _require_nonempty_str(work_id, "items[work_id]")
                q = _positive_int(qty, f"items[{work_id}]")
                self._require_sealed(work_id)
                lines.append({"work_id": work_id, "qty": q})
            lines.sort(key=lambda line: line["work_id"])
            seq = self._counters["reservation"] + 1
            reservation_id = digest(
                "R",
                {"seq": seq, "canvas": self.canvas, "student": student,
                 "items": [[line["work_id"], line["qty"]] for line in lines]},
            )
            event = {
                "type": "reservation_registered",
                "reservation_id": reservation_id,
                "seq": seq,
                "student": student,
                "lines": lines,
            }
            return event, {"status": "registered", "reservation": self._reservation_view(event)}

        return self._guarded(request_id, body, build)

    def cancel_reservation(self, request_id: str, *, reservation_id: str) -> dict[str, Any]:
        body = {"reservation_id": reservation_id}

        def build() -> tuple[list[dict[str, Any]], dict[str, Any]]:
            _require_nonempty_str(reservation_id, "reservation_id")
            reservation = self.reservations.get(reservation_id)
            if reservation is None:
                raise PrintShopError("unknown_reservation", f"no reservation {reservation_id}", 404)
            if reservation["status"] == "delivered":
                raise PrintShopError(
                    "reservation_delivered",
                    "the booking has already been issued to the consignment counter; "
                    "use the existing pickup/exchange entries instead of cancelling",
                    409,
                    {"delivery_id": reservation.get("delivery_id")},
                )
            if reservation["status"] == "cancelled":
                return [], {"status": "already_cancelled", "reservation_id": reservation_id}
            event = {"type": "reservation_cancelled", "reservation_id": reservation_id}
            return [event], {"status": "cancelled", "reservation_id": reservation_id}

        return self._guarded(request_id, body, build)

    # ==================================================================
    # Shortage aggregation and layout planning
    # ==================================================================
    def shortage_rows(self) -> list[dict[str, Any]]:
        with self.lock:
            return self._shortage_locked()

    def _shortage_locked(self) -> list[dict[str, Any]]:
        demand: dict[str, int] = {}
        for reservation in self.reservations.values():
            if reservation["status"] != "active":
                continue
            for line in reservation["lines"]:
                demand[line["work_id"]] = demand.get(line["work_id"], 0) + line["qty"]

        stock: dict[str, int] = {}
        for item in self.items.values():
            if item["status"] == "available":
                stock[item["work_id"]] = stock.get(item["work_id"], 0) + 1

        pending: dict[str, int] = {}
        for order in self.orders.values():
            if order["status"] != "open":
                continue
            for sheet in order["sheets"]:
                for cell in sheet["cells"]:
                    if cell["state"] == "pending":
                        pending[cell["work_id"]] = pending.get(cell["work_id"], 0) + 1

        rows: list[dict[str, Any]] = []
        for work_id in sorted(set(demand) | set(stock) | set(pending)):
            d = demand.get(work_id, 0)
            q = stock.get(work_id, 0)
            p = pending.get(work_id, 0)
            rows.append({
                "work_id": work_id,
                "demand": d,
                "qualified_stock": q,
                "pending_cells": p,
                "gap": max(0, d - q - p),
            })
        return rows

    def _validate_layouts(self, layouts: Any) -> list[dict[str, Any]]:
        try:
            normalised = normalize_layouts(layouts)
        except SolverError as exc:
            raise PrintShopError("bad_request", str(exc), 400) from exc
        for layout in normalised:
            for work_id in layout["cells"]:
                self._require_sealed(work_id)
        return normalised

    def preview_plan(self, *, layouts: Any) -> dict[str, Any]:
        """Compute the current shortage and the optimal plan without opening."""
        with self.lock:
            normalised = self._validate_layouts(layouts)
            rows = self._shortage_locked()
            gaps = {row["work_id"]: row["gap"] for row in rows if row["gap"] > 0}
            plan = optimize(gaps, normalised)
            return {
                "status": "plan" if plan["feasible"] else "uncoverable_shortage",
                "shortage": rows,
                "total_gap": sum(row["gap"] for row in rows),
                "plan": plan,
            }

    def create_print_order(self, request_id: str, *, layouts: Any) -> dict[str, Any]:
        body = {"layouts": layouts}

        def build() -> tuple[list[dict[str, Any]], dict[str, Any]]:
            normalised = self._validate_layouts(layouts)
            rows = self._shortage_locked()
            gaps = {row["work_id"]: row["gap"] for row in rows if row["gap"] > 0}
            if not gaps:
                return [], {
                    "status": "no_shortage",
                    "shortage": rows,
                    "total_gap": 0,
                    "order": None,
                }
            plan = optimize(gaps, normalised)
            if not plan["feasible"]:
                missing = plan["missing"]
                raise PrintShopError(
                    "uncoverable_shortage",
                    "candidate layouts cannot cover every gap; missing designs: "
                    + ", ".join(missing),
                    409,
                    {"missing": missing, "shortage": rows},
                )

            seq = self._counters["order"] + 1
            order_id = digest("P", {"seq": seq, "canvas": self.canvas})
            layout_snapshots = [
                {
                    "layout_no": layout["layout_no"],
                    "label": layout["label"],
                    "setup_fee": layout["setup_fee"],
                    "sheet_cost": layout["sheet_cost"],
                    "cells": [
                        {"cell_no": cell_no, "work_id": work_id}
                        for cell_no, work_id in enumerate(layout["cells"], start=1)
                    ],
                }
                for layout in normalised
            ]
            sheets: list[dict[str, Any]] = []
            for sheet_plan in plan["sheets"]:
                sheets.append({
                    "sheet_no": sheet_plan["sheet_no"],
                    "layout_no": sheet_plan["layout_no"],
                    "cells": [
                        {
                            "cell_no": cell["cell_no"],
                            "work_id": cell["work_id"],
                            "state": "pending",
                            "verdict": None,
                            "item_id": None,
                        }
                        for cell in sheet_plan["cells"]
                    ],
                })
            order = {
                "id": order_id,
                "seq": seq,
                "status": "open",
                "reason": "",
                "layouts": layout_snapshots,
                "plan": {
                    "gap_total": plan["gap_total"],
                    "count_vector": plan["count_vector"],
                    "counts": plan["counts"],
                    "used_layouts": plan["used_layouts"],
                    "total_cost": plan["total_cost"],
                    "setup_total": plan["setup_total"],
                    "paper_total": plan["paper_total"],
                    "total_cells": plan["total_cells"],
                    "excess_cells": plan["excess_cells"],
                },
                "sheets": sheets,
                "stop_invalidated": [],
            }
            event = {"type": "print_order_opened", "order": order}
            return [event], {"status": "opened", "order": self._order_view(order)}

        return self._guarded(request_id, body, build)

    # ==================================================================
    # Acceptance and stop
    # ==================================================================
    def accept_cells(
        self,
        request_id: str,
        *,
        order_id: str,
        reports: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        body = {"order_id": order_id, "reports": list(reports)}

        def build() -> tuple[dict[str, Any], dict[str, Any]]:
            _require_nonempty_str(order_id, "order_id")
            order = self.orders.get(order_id)
            if order is None:
                raise PrintShopError("unknown_order", f"no print order {order_id}", 404)
            if not isinstance(reports, Sequence) or isinstance(reports, (str, bytes)) or not reports:
                raise PrintShopError("bad_request", "reports must be a non-empty list", 400)

            normalised: list[dict[str, Any]] = []
            seen: set[tuple[int, int]] = set()
            for raw in reports:
                if not isinstance(raw, Mapping):
                    raise PrintShopError("bad_request", "each report must be an object", 400)
                sheet_no = _positive_int(raw.get("sheet_no"), "sheet_no")
                cell_no = _positive_int(raw.get("cell_no"), "cell_no")
                verdict = raw.get("verdict")
                if verdict not in VERDICTS:
                    raise PrintShopError(
                        "bad_request", "verdict must be 'qualified' or 'waste'", 400
                    )
                key = (sheet_no, cell_no)
                if key in seen:
                    raise PrintShopError(
                        "duplicate_report_in_batch",
                        f"cell {order_id}#{sheet_no}/{cell_no} reported twice in one batch",
                        400,
                    )
                seen.add(key)
                normalised.append({"sheet_no": sheet_no, "cell_no": cell_no, "verdict": verdict})

            outcomes: list[dict[str, Any]] = []
            new_reports: list[dict[str, Any]] = []
            new_items: list[dict[str, Any]] = []
            for report in normalised:
                sheet, cell = self._find_cell(order, report["sheet_no"], report["cell_no"])
                verdict = report["verdict"]
                if cell["state"] == "invalid":
                    raise PrintShopError(
                        "cell_invalid",
                        f"cell {order_id}#{report['sheet_no']}/{report['cell_no']} was "
                        "invalidated when the order was stopped; late acceptance is refused",
                        409,
                        {"sheet_no": report["sheet_no"], "cell_no": report["cell_no"]},
                    )
                if cell["state"] in ("qualified", "waste"):
                    if cell["verdict"] == verdict:
                        outcomes.append({
                            "sheet_no": report["sheet_no"],
                            "cell_no": report["cell_no"],
                            "verdict": verdict,
                            "effect": "duplicate",
                            "item_id": cell.get("item_id"),
                        })
                        continue
                    raise PrintShopError(
                        "verdict_conflict",
                        f"cell {order_id}#{report['sheet_no']}/{report['cell_no']} was already "
                        f"reported {cell['verdict']}; the opposite verdict is rejected",
                        409,
                        {
                            "sheet_no": report["sheet_no"],
                            "cell_no": report["cell_no"],
                            "previous_verdict": cell["verdict"],
                            "requested_verdict": verdict,
                        },
                    )
                item_id = None
                if verdict == "qualified":
                    item_id = make_item_id(order_id, report["sheet_no"], report["cell_no"])
                    seal = self.sticker_server.state.seals.get(cell["work_id"])
                    new_items.append({
                        "id": item_id,
                        "work_id": cell["work_id"],
                        "order_id": order_id,
                        "sheet_no": report["sheet_no"],
                        "cell_no": report["cell_no"],
                        "layout_no": sheet["layout_no"],
                        "seal_id": seal["seal_id"] if seal else None,
                        "status": "available",
                        "reservation_id": None,
                        "delivery_id": None,
                    })
                outcome = {
                    "sheet_no": report["sheet_no"],
                    "cell_no": report["cell_no"],
                    "verdict": verdict,
                    "effect": "accepted",
                    "item_id": item_id,
                }
                outcomes.append(outcome)
                new_reports.append({**report, "item_id": item_id})

            event = {"type": "cells_accepted", "order_id": order_id,
                     "reports": new_reports, "items": new_items}
            response = {
                "status": "accepted",
                "order_id": order_id,
                "results": outcomes,
                "accepted": sum(1 for o in outcomes if o["effect"] == "accepted"),
                "duplicates": sum(1 for o in outcomes if o["effect"] == "duplicate"),
                "qualified": sum(1 for o in outcomes if o["effect"] == "accepted" and o["verdict"] == "qualified"),
                "waste": sum(1 for o in outcomes if o["effect"] == "accepted" and o["verdict"] == "waste"),
            }
            return event, response

        return self._guarded(request_id, body, build)

    def stop_order(self, request_id: str, *, order_id: str, reason: str = "") -> dict[str, Any]:
        body = {"order_id": order_id, "reason": reason}

        def build() -> tuple[list[dict[str, Any]], dict[str, Any]]:
            _require_nonempty_str(order_id, "order_id")
            order = self.orders.get(order_id)
            if order is None:
                raise PrintShopError("unknown_order", f"no print order {order_id}", 404)
            if order["status"] == "stopped":
                return [], {
                    "status": "already_stopped",
                    "order_id": order_id,
                    "invalidated_cells": len(order.get("stop_invalidated", [])),
                }
            invalidated = [
                {"sheet_no": sheet["sheet_no"], "cell_no": cell["cell_no"]}
                for sheet in order["sheets"]
                for cell in sheet["cells"]
                if cell["state"] == "pending"
            ]
            kept_qualified = sum(
                1 for sheet in order["sheets"] for cell in sheet["cells"]
                if cell["state"] == "qualified"
            )
            kept_waste = sum(
                1 for sheet in order["sheets"] for cell in sheet["cells"]
                if cell["state"] == "waste"
            )
            event = {
                "type": "print_order_stopped",
                "order_id": order_id,
                "reason": reason or "",
                "invalidated": invalidated,
            }
            response = {
                "status": "stopped",
                "order_id": order_id,
                "invalidated_cells": len(invalidated),
                "kept_qualified": kept_qualified,
                "kept_waste": kept_waste,
            }
            return [event], response

        return self._guarded(request_id, body, build)

    # ==================================================================
    # Reservation delivery with FIFO predecessor retention
    # ==================================================================
    def deliver_reservation(
        self,
        request_id: str,
        *,
        reservation_id: str,
        counter: str | None = None,
    ) -> dict[str, Any]:
        body = {"reservation_id": reservation_id, "counter": counter}

        def build() -> tuple[dict[str, Any], dict[str, Any]]:
            _require_nonempty_str(reservation_id, "reservation_id")
            reservation = self.reservations.get(reservation_id)
            if reservation is None:
                raise PrintShopError("unknown_reservation", f"no reservation {reservation_id}", 404)
            if reservation["status"] == "cancelled":
                raise PrintShopError(
                    "reservation_cancelled",
                    "a cancelled booking cannot be issued",
                    409,
                )
            if reservation["status"] == "delivered":
                raise PrintShopError(
                    "reservation_already_delivered",
                    "the booking was already issued; retrieve its delivery record",
                    409,
                    {"delivery_id": reservation.get("delivery_id")},
                )
            counter_name = counter or self.default_counter
            _require_nonempty_str(counter_name, "counter")

            # Live pool of undelivered qualified items, deterministically
            # ordered by generated item id.  The simulation mutates only local
            # lists; the commit below consumes the target's share for real.
            pool: dict[str, list[dict[str, Any]]] = {}
            for item in self.items.values():
                if item["status"] == "available":
                    pool.setdefault(item["work_id"], []).append(item)
            for work_id in pool:
                pool[work_id].sort(key=lambda item: item["id"])

            def take(work_id: str, need: int) -> list[dict[str, Any]]:
                lst = pool.get(work_id, [])
                got = lst[:need]
                del lst[: len(got)]
                return got

            # Step 1: retain (greedily, as many as exist) for every earlier
            # active booking in registration order, design by design.
            predecessor_holds: list[dict[str, Any]] = []
            predecessors = sorted(
                (
                    r for r in self.reservations.values()
                    if r["status"] == "active" and r["seq"] < reservation["seq"]
                ),
                key=lambda r: r["seq"],
            )
            for predecessor in predecessors:
                retained: dict[str, list[str]] = {}
                for line in sorted(predecessor["lines"], key=lambda l: l["work_id"]):
                    got = take(line["work_id"], line["qty"])
                    if got:
                        retained[line["work_id"]] = [item["id"] for item in got]
                predecessor_holds.append({
                    "reservation_id": predecessor["id"],
                    "seq": predecessor["seq"],
                    "student": predecessor["student"],
                    "retained": retained,
                })

            # Step 2: the remainder must cover the target's full package.
            shortfalls: list[dict[str, Any]] = []
            for line in sorted(reservation["lines"], key=lambda l: l["work_id"]):
                remaining = len(pool.get(line["work_id"], []))
                if remaining < line["qty"]:
                    shortfalls.append({
                        "work_id": line["work_id"],
                        "need": line["qty"],
                        "remaining_after_predecessors": remaining,
                    })
            if shortfalls:
                raise PrintShopError(
                    "package_incomplete",
                    "qualified goods left after earlier bookings' retention do not "
                    "cover the target package; no delivery was made",
                    409,
                    {"shortfalls": shortfalls, "predecessor_retention": predecessor_holds},
                )

            # Step 3: commit the target allocation from the remaining pool.
            package: list[dict[str, Any]] = []
            package_items: list[dict[str, Any]] = []
            for line in sorted(reservation["lines"], key=lambda l: l["work_id"]):
                got = take(line["work_id"], line["qty"])
                item_ids = [item["id"] for item in got]
                package.append({"work_id": line["work_id"], "qty": line["qty"], "item_ids": item_ids})
                for item in got:
                    package_items.append(dict(item))

            delivery_id = digest("D", {"reservation_id": reservation_id})
            event = {
                "type": "reservation_delivered",
                "delivery_id": delivery_id,
                "reservation_id": reservation_id,
                "seq": reservation["seq"],
                "student": reservation["student"],
                "counter": counter_name,
                "package": package,
                "items": package_items,
                "predecessor_holds": predecessor_holds,
            }
            return event, {"status": "delivered", "delivery": self._delivery_view(event)}

        return self._guarded(request_id, body, build)

    def guard_manual_sticker_id(self, sticker_id: Any) -> None:
        """Reject manual consignment registration of print-shop item ids."""
        if isinstance(sticker_id, str) and (
            sticker_id.startswith(ITEM_ID_PREFIX) or sticker_id in self.items
        ):
            raise PrintShopError(
                "printshop_item_managed",
                f"{sticker_id} is a print-shop generated physical item with a unique "
                "qualified cell; it enters the counter only via reservation delivery "
                "and cannot be registered through the manual consignment entry",
                409,
            )

    # ==================================================================
    # Reads
    # ==================================================================
    def get_reservation(self, reservation_id: str) -> dict[str, Any]:
        with self.lock:
            reservation = self.reservations.get(reservation_id)
            if reservation is None:
                raise PrintShopError("unknown_reservation", f"no reservation {reservation_id}", 404)
            return {"reservation": self._reservation_full_view(reservation)}

    def list_reservations(self) -> dict[str, Any]:
        with self.lock:
            return {
                "reservations": [
                    self._reservation_full_view(r)
                    for _, r in sorted(self.reservations.items(), key=lambda kv: kv[1]["seq"])
                ]
            }

    def get_order(self, order_id: str) -> dict[str, Any]:
        with self.lock:
            order = self.orders.get(order_id)
            if order is None:
                raise PrintShopError("unknown_order", f"no print order {order_id}", 404)
            return {"order": self._order_full_view(order)}

    def list_orders(self) -> dict[str, Any]:
        with self.lock:
            return {
                "orders": [
                    self._order_full_view(o)
                    for _, o in sorted(self.orders.items(), key=lambda kv: kv[1]["seq"])
                ]
            }

    def get_item(self, item_id: str) -> dict[str, Any]:
        with self.lock:
            item = self.items.get(item_id)
            if item is None:
                raise PrintShopError("unknown_item", f"no physical item {item_id}", 404)
            return {"item": self._item_full_view(item)}

    def list_items(self) -> dict[str, Any]:
        with self.lock:
            return {"items": [self._item_full_view(i) for _, i in sorted(self.items.items())]}

    def get_delivery(self, delivery_id: str) -> dict[str, Any]:
        with self.lock:
            delivery = self.deliveries.get(delivery_id)
            if delivery is None:
                raise PrintShopError("unknown_delivery", f"no delivery {delivery_id}", 404)
            return {"delivery": self._delivery_view(delivery)}

    def list_deliveries(self) -> dict[str, Any]:
        with self.lock:
            return {"deliveries": [self._delivery_view(d) for _, d in sorted(self.deliveries.items())]}

    def shortage(self) -> dict[str, Any]:
        with self.lock:
            rows = self._shortage_locked()
            return {"shortage": rows, "total_gap": sum(row["gap"] for row in rows)}

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "canvas": self.canvas,
                "default_counter": self.default_counter,
                "shortage": self._shortage_locked(),
                "reservations": [
                    self._reservation_full_view(r)
                    for _, r in sorted(self.reservations.items(), key=lambda kv: kv[1]["seq"])
                ],
                "orders": [
                    self._order_full_view(o)
                    for _, o in sorted(self.orders.items(), key=lambda kv: kv[1]["seq"])
                ],
                "items": [self._item_full_view(i) for _, i in sorted(self.items.items())],
                "deliveries": [self._delivery_view(d) for _, d in sorted(self.deliveries.items())],
            }

    def close(self) -> None:
        with self.lock:
            self.journal.close()

    # ==================================================================
    # Internal helpers
    # ==================================================================
    @staticmethod
    def _find_cell(order: Mapping[str, Any], sheet_no: int, cell_no: int):
        sheet = next((s for s in order["sheets"] if s["sheet_no"] == sheet_no), None)
        if sheet is None:
            raise PrintShopError(
                "unknown_cell", f"order {order['id']} has no sheet {sheet_no}", 404
            )
        cell = next((c for c in sheet["cells"] if c["cell_no"] == cell_no), None)
        if cell is None:
            raise PrintShopError(
                "unknown_cell",
                f"order {order['id']} sheet {sheet_no} has no cell {cell_no}",
                404,
            )
        return sheet, cell

    # ------------------------------------------------------------------
    # Event application (live path and journal replay)
    # ------------------------------------------------------------------
    def _apply(self, event: Mapping[str, Any]) -> None:
        etype = event["type"]
        if etype == "request_record":
            self.requests[event["request_id"]] = {
                "hash": event["hash"],
                "response": event["response"],
            }
            return
        if etype == "bundle_ingested":
            bundle = event["bundle"]
            bundle_id = bundle.get("bundle_id") if isinstance(bundle, dict) else None
            if bundle_id not in self.ingested_bundles:
                self.ingested_bundles.add(bundle_id)
                merge_bundle(self.sticker_server.state, bundle)
            return
        if etype == "reservation_registered":
            self.reservations[event["reservation_id"]] = {
                "id": event["reservation_id"],
                "seq": event["seq"],
                "student": event["student"],
                "lines": [dict(line) for line in event["lines"]],
                "status": "active",
                "delivery_id": None,
                "counter": None,
                "package": None,
            }
            self._counters["reservation"] = max(self._counters["reservation"], event["seq"])
            return
        if etype == "reservation_cancelled":
            self.reservations[event["reservation_id"]]["status"] = "cancelled"
            return
        if etype == "print_order_opened":
            order = dict(event["order"])
            order["layouts"] = [dict(l) for l in order["layouts"]]
            order["plan"] = dict(order["plan"])
            order["sheets"] = [
                {
                    **sheet,
                    "cells": [dict(cell) for cell in sheet["cells"]],
                }
                for sheet in order["sheets"]
            ]
            order.setdefault("stop_invalidated", [])
            self.orders[order["id"]] = order
            self._counters["order"] = max(self._counters["order"], order["seq"])
            return
        if etype == "cells_accepted":
            order = self.orders[event["order_id"]]
            for report in event["reports"]:
                _, cell = self._find_cell(order, report["sheet_no"], report["cell_no"])
                cell["state"] = report["verdict"]
                cell["verdict"] = report["verdict"]
                cell["item_id"] = report.get("item_id")
            for item in event.get("items", []):
                self.items[item["id"]] = dict(item)
            return
        if etype == "print_order_stopped":
            order = self.orders[event["order_id"]]
            order["status"] = "stopped"
            order["reason"] = event.get("reason", "")
            order["stop_invalidated"] = [dict(key) for key in event.get("invalidated", [])]
            for sheet in order["sheets"]:
                for cell in sheet["cells"]:
                    if cell["state"] == "pending":
                        cell["state"] = "invalid"
                        cell["verdict"] = None
                        cell["item_id"] = None
            return
        if etype == "reservation_delivered":
            reservation = self.reservations[event["reservation_id"]]
            reservation["status"] = "delivered"
            reservation["delivery_id"] = event["delivery_id"]
            reservation["counter"] = event["counter"]
            reservation["package"] = [dict(line) for line in event["package"]]
            for item in event["items"]:
                stored = dict(item)
                stored["status"] = "delivered"
                stored["reservation_id"] = event["reservation_id"]
                stored["delivery_id"] = event["delivery_id"]
                self.items[stored["id"]] = stored
            delivery = {
                "id": event["delivery_id"],
                "reservation_id": event["reservation_id"],
                "seq": event["seq"],
                "student": event["student"],
                "counter": event["counter"],
                "package": [dict(line) for line in event["package"]],
                "items": [dict(item) for item in event["items"]],
                "predecessor_holds": [dict(h) for h in event.get("predecessor_holds", [])],
            }
            self.deliveries[event["delivery_id"]] = delivery
            if self.counter is not None:
                self.counter.hand_over(delivery=delivery)
            return
        raise PrintShopError("journal_error", f"unknown event type {etype}", 500)

    # ------------------------------------------------------------------
    # View builders
    # ------------------------------------------------------------------
    def _reservation_view(self, event: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": event["reservation_id"],
            "seq": event["seq"],
            "student": event["student"],
            "lines": [dict(line) for line in event["lines"]],
            "status": "active",
        }

    def _reservation_full_view(self, reservation: Mapping[str, Any]) -> dict[str, Any]:
        view = {
            "id": reservation["id"],
            "seq": reservation["seq"],
            "student": reservation["student"],
            "lines": [dict(line) for line in reservation["lines"]],
            "status": reservation["status"],
            "delivery_id": reservation.get("delivery_id"),
            "counter": reservation.get("counter"),
            "package": [dict(line) for line in reservation["package"]] if reservation.get("package") else None,
        }
        return view

    def _order_view(self, order: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": order["id"],
            "seq": order["seq"],
            "status": order["status"],
            "plan": dict(order["plan"]),
            "sheet_count": len(order["sheets"]),
            "cell_count": sum(len(sheet["cells"]) for sheet in order["sheets"]),
        }

    def _order_full_view(self, order: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": order["id"],
            "seq": order["seq"],
            "status": order["status"],
            "reason": order.get("reason", ""),
            "plan": dict(order["plan"]),
            "layouts": [dict(layout) for layout in order["layouts"]],
            "sheets": [
                {
                    "sheet_no": sheet["sheet_no"],
                    "layout_no": sheet["layout_no"],
                    "cells": [dict(cell) for cell in sheet["cells"]],
                }
                for sheet in order["sheets"]
            ],
            "stop_invalidated": [dict(key) for key in order.get("stop_invalidated", [])],
            "counts_state": self._cell_state_counts(order),
        }

    @staticmethod
    def _cell_state_counts(order: Mapping[str, Any]) -> dict[str, int]:
        counts = {"pending": 0, "qualified": 0, "waste": 0, "invalid": 0}
        for sheet in order["sheets"]:
            for cell in sheet["cells"]:
                counts[cell["state"]] = counts.get(cell["state"], 0) + 1
        return counts

    def _item_full_view(self, item: Mapping[str, Any]) -> dict[str, Any]:
        return dict(item)

    def _delivery_view(self, delivery: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": delivery["id"] if "id" in delivery else delivery["delivery_id"],
            "reservation_id": delivery["reservation_id"],
            "seq": delivery["seq"],
            "student": delivery["student"],
            "counter": delivery["counter"],
            "package": [dict(line) for line in delivery["package"]],
            "items": [dict(item) for item in delivery["items"]],
            "predecessor_holds": [dict(hold) for hold in delivery.get("predecessor_holds", [])],
        }
