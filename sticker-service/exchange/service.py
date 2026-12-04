"""Animal-sticker exchange backend, built on the stamped-work service.

The module owns four kinds of state:

* **deposit** — physical stickers printed from sealed works.  A deposit
  records the globally unique physical id, the original stamped work, the
  owner and the counter holding the item.  The same work may be printed
  into many stickers; a sticker leaves consignment only when its current
  owner scans it out.
* **entries** — one student's per-session registration: a sticker they own
  plus an ordered list of sealed works they accept (each listed once).
* **orders/circles** — the organizer's batch exchange plan.  Circles of
  2-4 students rotate stickers; reserved stickers are blocked everywhere
  else until the circle settles or is cancelled.
* **receipts** — counter scan-out proofs, kept forever.

Stamped-work truth comes from the original
:class:`sticker.server.Server`: bundles are ingested exactly as tablets
send them, and only works whose status is ``sealed`` (the existing seal
result, later part returns included) can back a sticker or a preference.

All mutating calls carry a client request id.  The same id with the same
content returns the original answer; the same id with different content is
rejected.  Every accepted mutation is fsynced to the journal before the
answer returns, so a restart replays to the identical state, including the
original idempotent answers.
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any, Callable, Mapping, Sequence

from sticker.merge import merge_bundle
from sticker.server import Server

from . import matching
from .journal import JOURNAL_NAME, Journal
from sticker.model import canonical, digest

SESSION_CAP = 18


class ExchangeError(Exception):
    """Domain failure.  ``http`` maps to the transport status code."""

    def __init__(self, code: str, message: str, http: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http = http

    def to_dict(self) -> dict[str, str]:
        return {"error": self.code, "message": self.message}


def _require_nonempty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ExchangeError("bad_request", f"{field} must be a non-empty string", 400)
    return value


class ExchangeService:
    """In-process, thread-safe authority for one exchange canvas."""

    def __init__(self, data_dir: str, canvas: str = "canvas-1",
                 sticker_id_guard: Callable[[str], None] | None = None,
                 replay: bool = True) -> None:
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.canvas = canvas
        self.lock = threading.RLock()
        # Optional guard for manual counter registration.  The combined
        # print-shop backend installs a guard that rejects print-shop
        # generated item ids so they can only enter the counter via delivery.
        self.sticker_id_guard = sticker_id_guard
        # Optional predicate installed by the shuttle-transfer backend:
        # returns True while a sticker has an unfinished transfer.  Such
        # stickers cannot be scanned out, registered for new sessions or
        # picked into new exchange orders until the transfer completes or is
        # cancelled; old active entries stay active and are re-evaluated.
        self.transfer_blocker: Callable[[str], bool] | None = None
        # The existing stamped-work authority.  Nothing in the exchange
        # service ever guesses a seal: it reads this replica's status.
        self.sticker_server = Server(canvas, now="exchange-tick")
        self.ingested_bundles: set[str] = set()
        self.stickers: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.orders: dict[str, dict[str, Any]] = {}
        self.receipts: dict[str, dict[str, Any]] = {}
        # request id -> {"hash": content hash, "response": canonical answer}
        self.requests: dict[str, dict[str, str]] = {}
        self._counters: dict[str, int] = {"session": 0, "order": 0}
        self.journal = Journal(os.path.join(self.data_dir, JOURNAL_NAME))
        if replay:
            self.replay_journal()

    def replay_journal(self) -> None:
        """Rebuild domain state and the idempotency table from the journal.

        The combined print-shop bootstrap calls this *after* the print-shop
        journal has replayed its deliveries and projected the generated
        stickers into this counter, so exchange events such as scan-outs that
        reference print-shop item ids resolve during replay.
        """
        for event in self.journal.read_all():
            self._apply(event)

    # ==================================================================
    # Request-id idempotency boundary
    # ==================================================================
    def _guarded(self, request_id: str, body: Mapping[str, Any], build: Callable[[], Any]) -> dict[str, Any]:
        """Run ``build`` once per (request id, content).

        ``build`` validates and returns ``(events, response)`` without
        mutating durable state; the request record and the events are then
        journaled and applied atomically under the service lock.
        """
        _require_nonempty_str(request_id, "request_id")
        content = {k: v for k, v in body.items() if k != "request_id"}
        try:
            content_hash = digest("Q", json.loads(canonical(content)))
        except (TypeError, ValueError) as exc:
            raise ExchangeError("bad_request", f"request body cannot be canonicalised: {exc}", 400)
        with self.lock:
            prior = self.requests.get(request_id)
            if prior is not None:
                if prior["hash"] != content_hash:
                    raise ExchangeError(
                        "request_id_conflict",
                        "request id was already used with different content",
                        409,
                    )
                response = json.loads(prior["response"])
                response["replayed"] = True
                return response
            events, response = build()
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
    # Stamped-work ingestion (existing service rules, incl. later returns)
    # ==================================================================
    def ingest_bundle(self, request_id: str, bundle: Mapping[str, Any]) -> dict[str, Any]:
        body = {"bundle": bundle}

        def build() -> Any:
            if not isinstance(bundle, dict) or bundle.get("canvas") != self.canvas:
                raise ExchangeError("bad_request", f"bundle is not for canvas {self.canvas}", 400)
            if bundle.get("bundle_id") in self.ingested_bundles:
                # Re-ingestion is the existing service's ordinary idempotent
                # merge; still journal it so a fresh replay sees the bundle.
                pass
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

    # ==================================================================
    # Counter deposit
    # ==================================================================
    def deposit_sticker(
        self,
        request_id: str,
        *,
        sticker_id: str,
        work_id: str,
        owner: str,
        counter: str,
    ) -> dict[str, Any]:
        body = {"sticker_id": sticker_id, "work_id": work_id, "owner": owner, "counter": counter}

        def build() -> Any:
            _require_nonempty_str(sticker_id, "sticker_id")
            _require_nonempty_str(work_id, "work_id")
            _require_nonempty_str(owner, "owner")
            _require_nonempty_str(counter, "counter")
            if self.sticker_id_guard is not None:
                self.sticker_id_guard(sticker_id)
            if sticker_id in self.stickers:
                raise ExchangeError("sticker_exists", f"physical id {sticker_id} is already registered")
            if not self.is_sealed(work_id):
                raise ExchangeError(
                    "work_not_sealed",
                    f"work {work_id} has no valid seal result in this service",
                )
            seal = self.sticker_server.state.seals.get(work_id)
            event = {
                "type": "sticker_deposited",
                "sticker_id": sticker_id,
                "work_id": work_id,
                "owner": owner,
                "counter": counter,
                "seal_id": seal["seal_id"] if seal else None,
            }
            return event, {"status": "deposited", "sticker": self._sticker_view(event)}

        return self._guarded(request_id, body, build)

    # ==================================================================
    # Sessions and entries
    # ==================================================================
    def create_session(self, request_id: str, *, name: str) -> dict[str, Any]:
        body = {"name": name}

        def build() -> Any:
            _require_nonempty_str(name, "name")
            seq = self._counters["session"] + 1
            session_id = digest("E", {"seq": seq, "name": name, "canvas": self.canvas})
            event = {"type": "session_created", "session_id": session_id, "name": name, "seq": seq}
            return event, {"status": "created", "session": self._session_view(event)}

        return self._guarded(request_id, body, build)

    def enter_session(
        self,
        request_id: str,
        *,
        session_id: str,
        student: str,
        sticker_id: str,
        prefs: Sequence[str],
    ) -> dict[str, Any]:
        body = {
            "session_id": session_id,
            "student": student,
            "sticker_id": sticker_id,
            "prefs": list(prefs),
        }

        def build() -> Any:
            session = self._require_session(session_id)
            _require_nonempty_str(student, "student")
            self._validate_prefs(prefs)
            self._require_owned_available_sticker(sticker_id, student)
            current = session["entries"].get(student)
            if current is not None and current["status"] == "active":
                raise ExchangeError(
                    "entry_exists",
                    f"student {student} already has an active entry; withdraw or replace it first",
                )
            active = [e for e in session["entries"].values() if e["status"] == "active"]
            if len(active) >= session["cap"]:
                raise ExchangeError(
                    "session_full",
                    f"a session accepts at most {session['cap']} active entries",
                )
            entry_id = digest("G", {
                "session": session_id,
                "student": student,
                "sticker": sticker_id,
                "prefs": list(prefs),
                "seq": self.journal.seq + 1,
            })
            event = {
                "type": "entry_submitted",
                "entry_id": entry_id,
                "session_id": session_id,
                "student": student,
                "sticker_id": sticker_id,
                "work_id": self.stickers[sticker_id]["work"],
                "prefs": list(prefs),
            }
            return event, {"status": "entered", "entry": self._entry_view(event)}

        return self._guarded(request_id, body, build)

    def replace_entry(
        self,
        request_id: str,
        *,
        session_id: str,
        student: str,
        sticker_id: str,
        prefs: Sequence[str],
    ) -> dict[str, Any]:
        """Atomic withdraw-and-resubmit for an entry whose order never opened."""
        body = {
            "session_id": session_id,
            "student": student,
            "sticker_id": sticker_id,
            "prefs": list(prefs),
        }

        def build() -> Any:
            session = self._require_session(session_id)
            entry = session["entries"].get(student)
            if entry is None or entry["status"] != "active":
                raise ExchangeError("no_active_entry", f"student {student} has no active entry to replace")
            if self._is_reserved(entry["sticker"]):
                raise ExchangeError(
                    "sticker_reserved",
                    "the registered sticker is held by an open order and cannot be swapped",
                )
            _require_nonempty_str(student, "student")
            self._validate_prefs(prefs)
            self._require_owned_available_sticker(sticker_id, student)
            withdraw_event = {
                "type": "entry_withdrawn",
                "entry_id": entry["id"],
                "session_id": session_id,
                "student": student,
            }
            entry_id = digest("G", {
                "session": session_id,
                "student": student,
                "sticker": sticker_id,
                "prefs": list(prefs),
                "seq": self.journal.seq + 2,
            })
            new_event = {
                "type": "entry_submitted",
                "entry_id": entry_id,
                "session_id": session_id,
                "student": student,
                "sticker_id": sticker_id,
                "work_id": self.stickers[sticker_id]["work"],
                "prefs": list(prefs),
            }
            return [withdraw_event, new_event], {
                "status": "replaced",
                "withdrawn": entry["id"],
                "entry": self._entry_view(new_event),
            }

        return self._guarded(request_id, body, build)

    def withdraw_entry(self, request_id: str, *, session_id: str, student: str) -> dict[str, Any]:
        body = {"session_id": session_id, "student": student}

        def build() -> Any:
            session = self._require_session(session_id)
            entry = session["entries"].get(student)
            if entry is None or entry["status"] != "active":
                raise ExchangeError("no_active_entry", f"student {student} has no active entry")
            if self._is_reserved(entry["sticker"]):
                raise ExchangeError(
                    "sticker_reserved",
                    "the registered sticker is held by an open order and cannot be withdrawn",
                )
            event = {
                "type": "entry_withdrawn",
                "entry_id": entry["id"],
                "session_id": session_id,
                "student": student,
            }
            return event, {"status": "withdrawn", "entry_id": entry["id"]}

        return self._guarded(request_id, body, build)

    # ==================================================================
    # Organizer: open an exchange order with the optimal circle packing
    # ==================================================================
    def open_order(self, request_id: str, *, session_id: str) -> dict[str, Any]:
        body = {"session_id": session_id}

        def build() -> Any:
            session = self._require_session(session_id)
            for existing in self.orders.values():
                if existing["session"] == session_id and existing["status"] == "pending":
                    raise ExchangeError(
                        "order_open",
                        f"session already has pending order {existing['id']}; "
                        "settle or cancel all its circles first",
                    )
            # Read-only eligibility: ownership is captured at submission, so
            # an entry whose sticker changed hands is simply stale here and
            # a journal event records that fact.  Entries whose sticker is
            # temporarily under an unfinished shuttle transfer are *deferred*:
            # they are excluded from this packing but remain active and are
            # judged again by the same ownership eligibility after the
            # transfer completes or is cancelled.
            eligible, stale_ids, deferred_ids = self._eligible_entries(session)
            solver_input = [
                {
                    "student": e["student"],
                    "sticker": e["sticker"],
                    "work": e["work"],
                    "prefs": list(e["prefs"]),
                }
                for e in eligible
            ]
            plan = matching.optimal_plan(solver_input)
            if not plan:
                raise ExchangeError(
                    "no_feasible_circle",
                    "the currently usable entries cannot form any 2-4 person circle",
                )
            seq = self._counters["order"] + 1
            order_id = digest("O", {"session": session_id, "seq": seq})
            circles: list[dict[str, Any]] = []
            for idx, circle_entries in enumerate(plan, start=1):
                circle_id = f"{order_id}-c{idx}"
                assignments = {}
                for k, giver in enumerate(circle_entries):
                    receiver = circle_entries[(k + 1) % len(circle_entries)]
                    rank = matching.rank_for(receiver, giver["work"])
                    assert rank is not None
                    assignments[receiver["student"]] = {
                        "sticker": giver["sticker"],
                        "from": giver["student"],
                        "work": giver["work"],
                        "rank": rank,
                    }
                circles.append({
                    "id": circle_id,
                    "order": order_id,
                    "session": session_id,
                    "members": [e["student"] for e in circle_entries],
                    "givers": {e["student"]: e["sticker"] for e in circle_entries},
                    "assignments": assignments,
                    "confirms": [],
                    "rejections": [],
                    "status": "pending",
                })
            rank_sum = sum(
                a["rank"] for c in circles for a in c["assignments"].values()
            )
            events = [
                {
                    "type": "entry_stale",
                    "session_id": session_id,
                    "entry_id": eid,
                }
                for eid in stale_ids
            ]
            events.append({
                "type": "order_opened",
                "order_id": order_id,
                "session_id": session_id,
                "seq": seq,
                "circles": circles,
                "rank_sum": rank_sum,
            })
            order_event = events[-1]
            response = {
                "status": "opened",
                "order": self._order_view_from_parts(order_event, circles),
                "excluded_entries": sorted(stale_ids),
                "deferred_entries": sorted(deferred_ids),
            }
            return events, response

        return self._guarded(request_id, body, build)

    # ==================================================================
    # Per-circle confirm / reject; last confirm settles the whole circle
    # ==================================================================
    def confirm_circle(self, request_id: str, *, circle_id: str, student: str) -> dict[str, Any]:
        body = {"circle_id": circle_id, "student": student}

        def build() -> Any:
            circle, order = self._require_pending_circle(circle_id)
            _require_nonempty_str(student, "student")
            if student not in circle["members"]:
                raise ExchangeError("not_a_member", f"{student} is not in circle {circle_id}")
            if student in circle["confirms"]:
                raise ExchangeError("already_confirmed", f"{student} already confirmed")
            if student in circle["rejections"]:
                raise ExchangeError("already_rejected", f"{student} rejected this circle")
            events: list[dict[str, Any]] = [
                {
                    "type": "circle_confirmed",
                    "circle_id": circle_id,
                    "order_id": order["id"],
                    "student": student,
                }
            ]
            will_settle = len(circle["confirms"]) + 1 == len(circle["members"])
            if will_settle:
                events.append({
                    "type": "circle_settled",
                    "circle_id": circle_id,
                    "order_id": order["id"],
                    "session_id": order["session"],
                    "assignments": {s: dict(a) for s, a in circle["assignments"].items()},
                })
            response = {
                "status": "settled" if will_settle else "confirmed",
                "circle_id": circle_id,
            }
            return events, response

        return self._guarded(request_id, body, build)

    def reject_circle(
        self,
        request_id: str,
        *,
        circle_id: str,
        student: str,
        reason: str = "",
    ) -> dict[str, Any]:
        body = {"circle_id": circle_id, "student": student, "reason": reason}

        def build() -> Any:
            circle, order = self._require_pending_circle(circle_id)
            _require_nonempty_str(student, "student")
            if student not in circle["members"]:
                raise ExchangeError("not_a_member", f"{student} is not in circle {circle_id}")
            if student in circle["rejections"]:
                raise ExchangeError("already_rejected", f"{student} already rejected")
            event = {
                "type": "circle_rejected",
                "circle_id": circle_id,
                "order_id": order["id"],
                "student": student,
                "reason": reason or "",
            }
            return event, {"status": "cancelled", "circle_id": circle_id, "by": student}

        return self._guarded(request_id, body, build)

    # ==================================================================
    # Counter scan-out
    # ==================================================================
    def claim_sticker(
        self,
        request_id: str,
        *,
        sticker_id: str,
        student: str,
        counter: str,
    ) -> dict[str, Any]:
        body = {"sticker_id": sticker_id, "student": student, "counter": counter}

        def build() -> Any:
            _require_nonempty_str(student, "student")
            _require_nonempty_str(counter, "counter")
            sticker = self.stickers.get(sticker_id)
            if sticker is None:
                raise ExchangeError("unknown_sticker", f"no sticker {sticker_id}", 404)
            if sticker["status"] == "claimed":
                raise ExchangeError("already_claimed", "the sticker has left consignment")
            if sticker["owner"] != student:
                raise ExchangeError(
                    "not_owner",
                    f"current owner is {sticker['owner']}; a scan only hands to the owner",
                )
            if sticker["counter"] != counter:
                raise ExchangeError(
                    "wrong_counter",
                    f"the item is held at counter {sticker['counter']}, not {counter}",
                )
            if self._is_reserved(sticker_id):
                raise ExchangeError(
                    "sticker_reserved",
                    "a reserved sticker cannot be collected until its circle settles or cancels",
                )
            if self._transfer_blocks(sticker_id):
                raise ExchangeError(
                    "sticker_in_transfer",
                    "the sticker is on an unfinished school shuttle transfer and "
                    "can only be collected at the target counter after delivery completes",
                    409,
                )
            receipt_id = digest("R", {
                "sticker": sticker_id,
                "owner": student,
                "counter": counter,
                "seq": self.journal.seq + 1,
            })
            event = {
                "type": "sticker_claimed",
                "receipt_id": receipt_id,
                "sticker_id": sticker_id,
                "student": student,
                "counter": counter,
                "work_id": sticker["work"],
            }
            return event, {"status": "claimed", "receipt": self._receipt_view(event)}

        return self._guarded(request_id, body, build)

    # ==================================================================
    # Reads (no request id needed; always a consistent locked snapshot)
    # ==================================================================
    def get_sticker(self, sticker_id: str) -> dict[str, Any]:
        with self.lock:
            if sticker_id not in self.stickers:
                raise ExchangeError("unknown_sticker", f"no sticker {sticker_id}", 404)
            return {"sticker": self._sticker_full_view(self.stickers[sticker_id])}

    def list_stickers(self) -> dict[str, Any]:
        with self.lock:
            return {"stickers": [self._sticker_full_view(s) for _, s in sorted(self.stickers.items())]}

    def get_session(self, session_id: str) -> dict[str, Any]:
        with self.lock:
            if session_id not in self.sessions:
                raise ExchangeError("unknown_session", f"no session {session_id}", 404)
            return {"session": self._session_full_view(self.sessions[session_id])}

    def list_sessions(self) -> dict[str, Any]:
        with self.lock:
            return {"sessions": [self._session_full_view(s) for _, s in sorted(self.sessions.items())]}

    def get_order(self, order_id: str) -> dict[str, Any]:
        with self.lock:
            if order_id not in self.orders:
                raise ExchangeError("unknown_order", f"no order {order_id}", 404)
            return {"order": self._order_full_view(self.orders[order_id])}

    def list_orders(self) -> dict[str, Any]:
        with self.lock:
            return {"orders": [self._order_full_view(o) for _, o in sorted(self.orders.items())]}

    def get_circle(self, circle_id: str) -> dict[str, Any]:
        with self.lock:
            for order in self.orders.values():
                for circle in order["circles"]:
                    if circle["id"] == circle_id:
                        return {"circle": self._circle_view(circle, order)}
        raise ExchangeError("unknown_circle", f"no circle {circle_id}", 404)

    def get_receipt(self, receipt_id: str) -> dict[str, Any]:
        with self.lock:
            if receipt_id not in self.receipts:
                raise ExchangeError("unknown_receipt", f"no receipt {receipt_id}", 404)
            return {"receipt": self._receipt_full_view(self.receipts[receipt_id])}

    def list_receipts(self) -> dict[str, Any]:
        with self.lock:
            return {"receipts": [self._receipt_full_view(r) for _, r in sorted(self.receipts.items())]}

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "canvas": self.canvas,
                "sealed_works": sorted(
                    wid for wid, w in self.sticker_server.state.works.items()
                    if w.get("status") == "sealed"
                ),
                **self.list_stickers(),
                "sessions": [self._session_full_view(s) for _, s in sorted(self.sessions.items())],
                "orders": [self._order_full_view(o) for _, o in sorted(self.orders.items())],
                **self.list_receipts(),
            }

    # ==================================================================
    # Internal validation
    # ==================================================================
    def _require_session(self, session_id: str) -> dict[str, Any]:
        _require_nonempty_str(session_id, "session_id")
        session = self.sessions.get(session_id)
        if session is None:
            raise ExchangeError("unknown_session", f"no session {session_id}", 404)
        return session

    def _validate_prefs(self, prefs: Any) -> list[str]:
        if not isinstance(prefs, list) or not prefs:
            raise ExchangeError("bad_request", "prefs must be a non-empty list of work ids", 400)
        if any(not isinstance(w, str) or not w for w in prefs):
            raise ExchangeError("bad_request", "every preference must be a non-empty work id", 400)
        if len(set(prefs)) != len(prefs):
            raise ExchangeError("duplicate_preference", "each work may be listed only once")
        for work_id in prefs:
            if not self.is_sealed(work_id):
                raise ExchangeError("work_not_sealed", f"preference {work_id} is not a sealed work")
        return list(prefs)

    def _require_owned_available_sticker(self, sticker_id: str, student: str) -> dict[str, Any]:
        _require_nonempty_str(sticker_id, "sticker_id")
        sticker = self.stickers.get(sticker_id)
        if sticker is None:
            raise ExchangeError("unknown_sticker", f"no sticker {sticker_id}", 404)
        if sticker["status"] == "claimed":
            raise ExchangeError("already_claimed", "the sticker has left consignment")
        if sticker["owner"] != student:
            raise ExchangeError(
                "not_owner",
                "a registration is only valid for a sticker the student currently owns",
            )
        if self._is_reserved(sticker_id):
            raise ExchangeError("sticker_reserved", "the sticker is reserved by an open order")
        if self._transfer_blocks(sticker_id):
            raise ExchangeError(
                "sticker_in_transfer",
                "the sticker is on an unfinished shuttle transfer; no new exchange "
                "registration or replacement is allowed until it completes or is cancelled",
                409,
            )
        return sticker

    def _transfer_blocks(self, sticker_id: str) -> bool:
        """True when the shuttle backend reports an unfinished transfer."""
        return self.transfer_blocker is not None and bool(self.transfer_blocker(sticker_id))

    def _is_reserved(self, sticker_id: str) -> bool:
        for order in self.orders.values():
            if order["status"] != "pending":
                continue
            for circle in order["circles"]:
                if circle["status"] == "pending" and sticker_id in circle["givers"].values():
                    return True
        return False

    def _entry_is_eligible(self, entry: Mapping[str, Any]) -> bool:
        if entry["status"] != "active":
            return False
        sticker = self.stickers.get(entry["sticker"])
        if sticker is None or sticker["status"] != "deposited":
            return False
        if sticker["owner"] != entry["student"]:
            return False
        if self._is_reserved(entry["sticker"]):
            return False
        # A sticker under an unfinished shuttle transfer cannot be picked
        # into a new order; the caller separates these as deferred entries so
        # they are never marked stale.
        if self._transfer_blocks(entry["sticker"]):
            return False
        return True

    def _eligible_entries(
        self, session: Mapping[str, Any]
    ) -> tuple[list[dict[str, Any]], list[str], list[str]]:
        """Return ``(usable, stale, deferred)`` entry ids without mutation.

        ``deferred`` entries are active registrations temporarily blocked by
        an unfinished shuttle transfer; they must not be marked stale and
        remain eligible once the transfer ends.
        """
        eligible: list[dict[str, Any]] = []
        stale: list[str] = []
        deferred: list[str] = []
        for entry in session["entries"].values():
            if entry["status"] != "active":
                continue
            if self._entry_is_eligible(entry):
                eligible.append(entry)
            elif self._transfer_blocks(entry["sticker"]):
                deferred.append(entry["id"])
            else:
                stale.append(entry["id"])
        return eligible, stale, deferred

    def _require_pending_circle(self, circle_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        _require_nonempty_str(circle_id, "circle_id")
        for order in self.orders.values():
            for circle in order["circles"]:
                if circle["id"] == circle_id:
                    if order["status"] != "pending" or circle["status"] != "pending":
                        raise ExchangeError("circle_closed", f"circle {circle_id} is {circle['status']}")
                    return circle, order
        raise ExchangeError("unknown_circle", f"no circle {circle_id}", 404)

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
        if etype == "bundle_ingested":
            bundle = event["bundle"]
            if bundle.get("bundle_id") not in self.ingested_bundles:
                self.ingested_bundles.add(bundle["bundle_id"])
                merge_bundle(self.sticker_server.state, bundle)
            return
        if etype == "sticker_deposited":
            self.stickers[event["sticker_id"]] = {
                "id": event["sticker_id"],
                "work": event["work_id"],
                "owner": event["owner"],
                "counter": event["counter"],
                "seal_id": event.get("seal_id"),
                "status": "deposited",
                "transfers": [],
                "receipt": None,
            }
            return
        if etype == "sticker_counter_projected":
            # Rebuildable projection driven by the shuttle journal when a
            # transfer leg is signed (intermediate or target) or cancelled.
            # It is not itself written to exchange.journal; shuttle replay
            # re-applies every projection after exchange history is replayed.
            sticker = self.stickers.get(event["sticker_id"])
            if sticker is not None:
                sticker["counter"] = event["counter"]
            return
        if etype == "session_created":
            self.sessions[event["session_id"]] = {
                "id": event["session_id"],
                "name": event["name"],
                "seq": event["seq"],
                "cap": SESSION_CAP,
                "entries": {},
                "orders": [],
            }
            self._counters["session"] = max(self._counters["session"], event["seq"])
            return
        if etype == "entry_submitted":
            session = self.sessions[event["session_id"]]
            session["entries"][event["student"]] = {
                "id": event["entry_id"],
                "session": event["session_id"],
                "student": event["student"],
                "sticker": event["sticker_id"],
                "work": event["work_id"],
                "prefs": list(event["prefs"]),
                "status": "active",
            }
            return
        if etype in ("entry_withdrawn", "entry_stale"):
            entry = self.sessions[event["session_id"]]["entries"][self._student_of_entry(event)]
            entry["status"] = "withdrawn" if etype == "entry_withdrawn" else "stale"
            return
        if etype == "order_opened":
            order_id = event["order_id"]
            circles = []
            for circle in event["circles"]:
                circles.append({
                    **circle,
                    "confirms": list(circle.get("confirms", [])),
                    "rejections": list(circle.get("rejections", [])),
                })
            self.orders[order_id] = {
                "id": order_id,
                "session": event["session_id"],
                "seq": event["seq"],
                "status": "pending",
                "circles": circles,
                "rank_sum": event["rank_sum"],
            }
            self.sessions[event["session_id"]]["orders"].append(order_id)
            self._counters["order"] = max(self._counters["order"], event["seq"])
            return
        if etype == "circle_confirmed":
            circle = self._circle_by_id(event["circle_id"])
            if event["student"] not in circle["confirms"]:
                circle["confirms"].append(event["student"])
            return
        if etype == "circle_rejected":
            circle, order = self._circle_order(event["circle_id"])
            if event["student"] not in circle["rejections"]:
                circle["rejections"].append(event["student"])
            circle["status"] = "cancelled"
            self._refresh_order_status(order)
            return
        if etype == "circle_settled":
            circle, order = self._circle_order(event["circle_id"])
            circle["status"] = "settled"
            session = self.sessions[order["session"]]
            for student, assignment in event["assignments"].items():
                sticker = self.stickers[assignment["sticker"]]
                previous_owner = sticker["owner"]
                sticker["owner"] = student
                sticker["transfers"].append({
                    "seq": self.journal.seq,
                    "order": order["id"],
                    "circle": circle["id"],
                    "sticker": sticker["id"],
                    "from": previous_owner,
                    "to": student,
                })
            transferred = set()
            for assignment in event["assignments"].values():
                transferred.add(assignment["sticker"])
            # Ownership moved: every still-active registration for a
            # transferred sticker is now stale — and it never revives,
            # even if the sticker later returns to the original owner.
            # Run this first; the circle's own entries are then marked
            # settled below so "settled" is not overwritten by "stale".
            for other_session in self.sessions.values():
                for other_entry in other_session["entries"].values():
                    if (
                        other_entry["status"] == "active"
                        and other_entry["sticker"] in transferred
                    ):
                        other_entry["status"] = "stale"
            # Registration is settled for every member of this circle.
            for giver, sticker_id in circle["givers"].items():
                entry = session["entries"].get(giver)
                if entry is not None and entry["sticker"] == sticker_id:
                    entry["status"] = "settled"
            self._refresh_order_status(order)
            return
        if etype == "sticker_claimed":
            sticker = self.stickers[event["sticker_id"]]
            sticker["status"] = "claimed"
            receipt = {
                "id": event["receipt_id"],
                "sticker": event["sticker_id"],
                "owner": event["student"],
                "counter": event["counter"],
                "work": event["work_id"],
                "seq": self.journal.seq,
            }
            sticker["receipt"] = receipt["id"]
            self.receipts[receipt["id"]] = receipt
            for session in self.sessions.values():
                entry = session["entries"].get(event["student"])
                if (
                    entry is not None
                    and entry["status"] == "active"
                    and entry["sticker"] == event["sticker_id"]
                ):
                    entry["status"] = "stale"
            return
        raise ExchangeError("journal_error", f"unknown event type {etype}", 500)

    def _student_of_entry(self, event: Mapping[str, Any]) -> str:
        if "student" in event:
            return event["student"]
        for entry in self.sessions[event["session_id"]]["entries"].values():
            if entry["id"] == event["entry_id"]:
                return entry["student"]
        raise ExchangeError("journal_error", f"entry {event['entry_id']} missing during replay", 500)

    def _refresh_order_status(self, order: dict[str, Any]) -> None:
        if all(c["status"] != "pending" for c in order["circles"]):
            order["status"] = "closed"

    def _circle_by_id(self, circle_id: str) -> dict[str, Any]:
        circle, _ = self._circle_order(circle_id)
        return circle

    def _circle_order(self, circle_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        for order in self.orders.values():
            for circle in order["circles"]:
                if circle["id"] == circle_id:
                    return circle, order
        raise ExchangeError("journal_error", f"unknown circle {circle_id} during replay", 500)

    # ==================================================================
    # View builders (pure; called under the lock)
    # ==================================================================
    def _sticker_view(self, event: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": event["sticker_id"],
            "work": event["work_id"],
            "owner": event["owner"],
            "counter": event["counter"],
            "status": "deposited",
        }

    def _sticker_full_view(self, sticker: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": sticker["id"],
            "work": sticker["work"],
            "seal_id": sticker.get("seal_id"),
            "owner": sticker["owner"],
            "counter": sticker["counter"],
            "status": sticker["status"],
            "reserved": self._is_reserved(sticker["id"]),
            "transfers": [dict(t) for t in sticker["transfers"]],
            "receipt": sticker["receipt"],
        }

    def _entry_view(self, event: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": event["entry_id"],
            "session": event["session_id"],
            "student": event["student"],
            "sticker": event["sticker_id"],
            "work": event["work_id"],
            "prefs": list(event["prefs"]),
            "status": "active",
        }

    def _entry_full_view(self, entry: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": entry["id"],
            "student": entry["student"],
            "sticker": entry["sticker"],
            "work": entry["work"],
            "prefs": list(entry["prefs"]),
            "status": entry["status"],
        }

    def _session_view(self, event: Mapping[str, Any]) -> dict[str, Any]:
        return {"id": event["session_id"], "name": event["name"], "cap": SESSION_CAP}

    def _session_full_view(self, session: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": session["id"],
            "name": session["name"],
            "cap": session["cap"],
            "active_entries": sum(1 for e in session["entries"].values() if e["status"] == "active"),
            "entries": [self._entry_full_view(e) for _, e in sorted(session["entries"].items())],
            "orders": list(session["orders"]),
        }

    def _circle_view(self, circle: Mapping[str, Any], order: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": circle["id"],
            "order": order["id"],
            "status": circle["status"],
            "members": list(circle["members"]),
            "rotation": [
                {
                    "giver": giver,
                    "sticker": circle["givers"][giver],
                    "hands_to": circle["members"][(i + 1) % len(circle["members"])],
                }
                for i, giver in enumerate(circle["members"])
            ],
            "assignments": {s: dict(a) for s, a in circle["assignments"].items()},
            "confirms": list(circle["confirms"]),
            "rejections": list(circle["rejections"]),
        }

    def _order_view_from_parts(
        self, order_event: Mapping[str, Any], circles: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        return {
            "id": order_event["order_id"],
            "session": order_event["session_id"],
            "status": "pending",
            "rank_sum": order_event["rank_sum"],
            "circles": [
                self._circle_view(c, {"id": order_event["order_id"]}) for c in circles
            ],
        }

    def _order_full_view(self, order: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": order["id"],
            "session": order["session"],
            "status": order["status"],
            "rank_sum": order["rank_sum"],
            "circles": [self._circle_view(c, order) for c in order["circles"]],
        }

    def _receipt_view(self, event: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": event["receipt_id"],
            "sticker": event["sticker_id"],
            "owner": event["student"],
            "counter": event["counter"],
            "work": event["work_id"],
        }

    def _receipt_full_view(self, receipt: Mapping[str, Any]) -> dict[str, Any]:
        return dict(receipt)

    def close(self) -> None:
        with self.lock:
            self.journal.close()
