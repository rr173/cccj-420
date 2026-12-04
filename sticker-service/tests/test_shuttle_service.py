"""Service-level tests for the shuttle-transfer backend.

Covers trip registration validation, the three-objective route choice with
seat occupation, the clock/departure/manifest/sign-off choreography, the
three seat-release rules, re-routing with the original deadline,
cancellation, blocking of claims/entries/new orders with deferred old
registrations, print-shop item transfer, request-id idempotency,
concurrency and restart recovery with counter projections.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from exchange.fixtures import SealedWorkFactory
from exchange.service import ExchangeError, ExchangeService
from printshop.counter import open_combined
from printshop.service import PrintShopError
from shuttle.bootstrap import attach_shuttle, open_full
from shuttle.service import ShuttleError, ShuttleService


class ShuttleStack:
    """Fresh temp data dir with a real exchange ledger + shuttle service."""

    def __init__(self, tmp: str, *, combined: bool = False) -> None:
        self.tmp = tmp
        self.combined = combined
        self.factory = SealedWorkFactory("canvas-1")
        self.work = self.factory.make_many(["fox", "bear"])
        self.wid = {label: info["work_id"] for label, info in self.work.items()}
        if combined:
            self.ex, self.ps, self.sh = open_full(tmp, canvas="canvas-1")
        else:
            self.ex = ExchangeService(tmp, canvas="canvas-1")
            self.sh = ShuttleService(tmp, exchange=self.ex, lock=self.ex.lock, canvas="canvas-1")
            self.ex.transfer_blocker = self.sh.has_unfinished_transfer
        for label, info in self.work.items():
            self.ex.ingest_bundle(f"bundle-{label}", info["bundle"])

    def deposit(self, sticker_id: str, counter: str, owner: str = "ann", rid: str | None = None):
        return self.ex.deposit_sticker(
            rid or f"dep-{sticker_id}",
            sticker_id=sticker_id,
            work_id=self.wid["fox"],
            owner=owner,
            counter=counter,
        )

    def register(self, rid: str, tid: str, frm: str, to: str, dep: int, arr: int,
                 capacity: int = 5):
        return self.sh.register_trip(
            rid, trip_id=tid, from_counter=frm, to_counter=to,
            depart_minute=dep, arrive_minute=arr, capacity=capacity,
        )

    def close(self) -> None:
        self.sh.close()
        self.ex.close()
        if self.combined:
            self.ps.close()


class ShuttleCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="shuttle-svc-")
        self.stack = ShuttleStack(self.tmp)
        self.ex = self.stack.ex
        self.sh = self.stack.sh
        self.wid = self.stack.wid

    def tearDown(self) -> None:
        self.stack.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def assertShuttleError(self, code: str, fn, *args, **kwargs):
        with self.assertRaises(ShuttleError) as cm:
            fn(*args, **kwargs)
        self.assertEqual(cm.exception.code, code, cm.exception.to_dict())
        return cm.exception


# ---------------------------------------------------------------------------
# Trip registration
# ---------------------------------------------------------------------------
class TestTripRegistration(ShuttleCase):
    def test_register_and_query(self):
        out = self.stack.register("r1", "T-1", "north", "south", 10, 20, capacity=3)
        self.assertEqual(out["status"], "registered")
        view = out["trip"]
        self.assertEqual(view["id"], "T-1")
        self.assertEqual(view["status"], "scheduled")
        self.assertEqual(view["remaining_capacity"], 3)
        self.assertEqual(view["seat_counts"],
                         {"reserved": 0, "loaded": 0, "signed": 0, "released": 0})
        got = self.sh.get_trip("T-1")["trip"]
        self.assertEqual(got["from_counter"], "north")
        self.assertEqual([t["id"] for t in self.sh.list_trips()["trips"]], ["T-1"])

    def test_arrival_must_be_later_than_departure(self):
        self.assertShuttleError("bad_request", self.sh.register_trip, "r",
                                trip_id="T", from_counter="A", to_counter="B",
                                depart_minute=10, arrive_minute=10, capacity=1)
        self.assertShuttleError("bad_request", self.sh.register_trip, "r",
                                trip_id="T", from_counter="A", to_counter="B",
                                depart_minute=20, arrive_minute=10, capacity=1)

    def test_unique_trip_number(self):
        self.stack.register("r1", "T-1", "A", "B", 0, 1, 1)
        self.assertShuttleError("trip_exists", self.sh.register_trip, "r2",
                                trip_id="T-1", from_counter="A", to_counter="C",
                                depart_minute=2, arrive_minute=3, capacity=1)

    def test_bad_minutes_and_capacity(self):
        self.assertShuttleError("bad_request", self.sh.register_trip, "r",
                                trip_id="T", from_counter="A", to_counter="B",
                                depart_minute=-1, arrive_minute=2, capacity=1)
        self.assertShuttleError("bad_request", self.sh.register_trip, "r",
                                trip_id="T", from_counter="A", to_counter="B",
                                depart_minute=0, arrive_minute=2, capacity=0)
        self.assertShuttleError("bad_request", self.sh.register_trip, "r",
                                trip_id="T", from_counter="", to_counter="B",
                                depart_minute=0, arrive_minute=2, capacity=1)

    def test_request_id_idempotency_and_conflict(self):
        body = dict(trip_id="T-1", from_counter="A", to_counter="B",
                    depart_minute=0, arrive_minute=5, capacity=2)
        first = self.sh.register_trip("req-1", **body)
        again = self.sh.register_trip("req-1", **body)
        self.assertTrue(again["replayed"])
        self.assertEqual(again["trip"]["id"], first["trip"]["id"])
        conflict = dict(body, capacity=9)
        self.assertShuttleError("request_id_conflict",
                                self.sh.register_trip, "req-1", **conflict)


# ---------------------------------------------------------------------------
# Application, route choice and occupancy
# ---------------------------------------------------------------------------
class TestApplyAndRouteChoice(ShuttleCase):
    def _network(self):
        # Two-leg fast route arriving 30; direct slow arriving 35.
        self.stack.register("rt1", "T1", "north", "central", 10, 20, 5)
        self.stack.register("rt2", "T2", "central", "south", 20, 30, 5)
        self.stack.register("rt3", "T3", "north", "south", 12, 35, 5)

    def test_apply_picks_earliest_route_and_occupies_every_leg(self):
        self._network()
        self.stack.deposit("STK-1", "north")
        out = self.sh.apply_transfer("ap1", sticker_id="STK-1",
                                     target_counter="south", latest_arrive_minute=40)
        self.assertEqual(out["status"], "accepted")
        self.assertEqual(out["route"]["trip_ids"], ["T1", "T2"])
        self.assertEqual(out["arrival_minute"], 30)
        tid = out["transfer"]["id"]
        t1 = self.sh.get_trip("T1")["trip"]
        t2 = self.sh.get_trip("T2")["trip"]
        self.assertEqual(t1["seat_counts"]["reserved"], 1)
        self.assertEqual(t2["seat_counts"]["reserved"], 1)
        self.assertEqual(t1["remaining_capacity"], 4)
        transfer = self.sh.get_transfer(tid)["transfer"]
        self.assertEqual([l["trip_id"] for l in transfer["current_route"]], ["T1", "T2"])
        self.assertEqual(transfer["location"], {"kind": "counter", "counter": "north"})
        # Owner is snapshot and never changes.
        self.assertEqual(transfer["owner"], "ann")
        # Location query reports the open transfer.
        loc = self.sh.get_sticker_location("STK-1")
        self.assertEqual(loc["transfer_id"], tid)
        self.assertEqual(loc["location"]["kind"], "counter")

    def test_apply_validation(self):
        self._network()
        self.stack.deposit("STK-1", "north")
        self.assertShuttleError("unknown_sticker", self.sh.apply_transfer, "ap",
                                sticker_id="NOPE", target_counter="south",
                                latest_arrive_minute=40)
        self.assertShuttleError("same_counter", self.sh.apply_transfer, "ap",
                                sticker_id="STK-1", target_counter="north",
                                latest_arrive_minute=40)
        self.assertShuttleError("bad_request", self.sh.apply_transfer, "ap",
                                sticker_id="STK-1", target_counter="south",
                                latest_arrive_minute=-1)
        # Owner mismatch when student is supplied.
        self.assertShuttleError("not_owner", self.sh.apply_transfer, "ap",
                                sticker_id="STK-1", target_counter="south",
                                latest_arrive_minute=40, student="intruder")

    def test_claimed_sticker_cannot_apply(self):
        self._network()
        self.stack.deposit("STK-1", "north")
        self.ex.claim_sticker("claim-1", sticker_id="STK-1", student="ann",
                              counter="north")
        self.assertShuttleError("sticker_claimed", self.sh.apply_transfer, "ap",
                                sticker_id="STK-1", target_counter="south",
                                latest_arrive_minute=40)

    def test_exchange_reserved_sticker_cannot_apply(self):
        self._network()
        self.stack.deposit("STK-1", "north", owner="ann")
        self.stack.deposit("STK-2", "north", owner="ben")
        sess = self.ex.create_session("s1", name="fair")["session"]
        sid = sess["id"]
        self.ex.enter_session("e1", session_id=sid, student="ann",
                               sticker_id="STK-1", prefs=[self.wid["fox"]])
        self.ex.enter_session("e2", session_id=sid, student="ben",
                               sticker_id="STK-2", prefs=[self.wid["fox"]])
        order = self.ex.open_order("o1", session_id=sid)["order"]
        self.assertEqual(len(order["circles"]), 1)
        self.assertShuttleError("sticker_reserved", self.sh.apply_transfer, "ap",
                                 sticker_id="STK-1", target_counter="south",
                                 latest_arrive_minute=40)

    def test_at_most_one_unfinished_transfer_per_sticker(self):
        self._network()
        self.stack.deposit("STK-1", "north")
        self.sh.apply_transfer("ap1", sticker_id="STK-1",
                               target_counter="south", latest_arrive_minute=40)
        self.assertShuttleError("transfer_exists", self.sh.apply_transfer, "ap2",
                                sticker_id="STK-1", target_counter="south",
                                latest_arrive_minute=40)

    def test_no_route_first_application_keeps_original_business(self):
        self.stack.register("rt1", "T1", "north", "east", 10, 20, 2)
        self.stack.deposit("STK-1", "north")
        out = self.sh.apply_transfer("ap1", sticker_id="STK-1",
                                     target_counter="south", latest_arrive_minute=30)
        self.assertEqual(out["status"], "no_route")
        self.assertIsNone(out["route"])
        # Not blocking: claim and new entry both work as usual.
        claim = self.ex.claim_sticker("c1", sticker_id="STK-1", student="ann",
                                      counter="north")
        self.assertEqual(claim["status"], "claimed")
        # A later application after new trips exist is a fresh transfer.
        self.stack.deposit("STK-2", "north")
        self.stack.register("rt2", "T2", "north", "south", 5, 15, 1)
        out2 = self.sh.apply_transfer("ap2", sticker_id="STK-2",
                                      target_counter="south", latest_arrive_minute=30)
        self.assertEqual(out2["status"], "accepted")

    def test_capacity_is_occupied_and_second_item_gets_no_route(self):
        self.stack.register("rt1", "T1", "north", "south", 10, 20, capacity=1)
        self.stack.deposit("STK-1", "north")
        self.stack.deposit("STK-2", "north", owner="ben")
        r1 = self.sh.apply_transfer("ap1", sticker_id="STK-1",
                                     target_counter="south", latest_arrive_minute=30)
        self.assertEqual(r1["status"], "accepted")
        r2 = self.sh.apply_transfer("ap2", sticker_id="STK-2",
                                     target_counter="south", latest_arrive_minute=30)
        self.assertEqual(r2["status"], "no_route")
        self.assertEqual(self.sh.get_trip("T1")["trip"]["seat_counts"]["reserved"], 1)

    def test_route_preview_does_not_occupy(self):
        self._network()
        self.stack.deposit("STK-1", "north")
        preview = self.sh.route_preview(target_counter="south",
                                        latest_arrive_minute=40, sticker_id="STK-1")
        self.assertEqual(preview["status"], "route")
        self.assertEqual(preview["route"]["trip_ids"], ["T1", "T2"])
        self.assertEqual(self.sh.get_trip("T1")["trip"]["seat_counts"]["reserved"], 0)
        # Explicit origin also works.
        p2 = self.sh.route_preview(target_counter="south", latest_arrive_minute=30,
                                   from_counter="north")
        self.assertEqual(p2["route"]["trip_ids"], ["T1", "T2"])


# ---------------------------------------------------------------------------
# Blocking of existing exchange business and deferred entries
# ---------------------------------------------------------------------------
class TestExchangeBlocking(ShuttleCase):
    def _three_students_with_circle(self):
        self.stack.register("rt1", "T1", "north", "south", 10, 20, 5)
        for sid, owner in [("STK-A", "ann"), ("STK-B", "ben"), ("STK-C", "cyra")]:
            self.stack.deposit(sid, "north", owner=owner)
        sess = self.ex.create_session("sess", name="fair")["session"]
        sid = sess["id"]
        self.ex.enter_session("e-a", session_id=sid, student="ann",
                              sticker_id="STK-A", prefs=[self.wid["fox"]])
        self.ex.enter_session("e-b", session_id=sid, student="ben",
                              sticker_id="STK-B", prefs=[self.wid["fox"]])
        self.ex.enter_session("e-c", session_id=sid, student="cyra",
                              sticker_id="STK-C", prefs=[self.wid["fox"]])
        return sid

    def test_transfer_blocks_claim_and_new_entry_but_defers_old_entry(self):
        sid = self._three_students_with_circle()
        ann_entry_id = next(
            e["id"] for e in self.ex.get_session(sid)["session"]["entries"]
            if e["student"] == "ann"
        )
        accepted = self.sh.apply_transfer("ap-a", sticker_id="STK-A",
                                          target_counter="south", latest_arrive_minute=30)
        self.assertEqual(accepted["status"], "accepted")
        # Scan-out blocked at the current counter.
        self.assertRaises(ExchangeError, lambda: self.ex.claim_sticker(
            "c-a", sticker_id="STK-A", student="ann", counter="north"))
        # A brand-new registration for the same sticker is blocked.
        sess2 = self.ex.create_session("sess2", name="later")["session"]["id"]
        with self.assertRaises(ExchangeError) as cm:
            self.ex.enter_session("e-new", session_id=sess2, student="ann",
                                  sticker_id="STK-A", prefs=[self.wid["fox"]])
        self.assertEqual(cm.exception.code, "sticker_in_transfer")
        # Opening the order packs only the two free students; ann's entry is
        # deferred (not stale) and reported separately.
        opened = self.ex.open_order("o1", session_id=sid)
        order = opened["order"]
        members = sorted(m for c in order["circles"] for m in c["members"])
        self.assertEqual(members, ["ben", "cyra"])
        self.assertEqual(opened["deferred_entries"], [ann_entry_id])
        self.assertEqual(opened["excluded_entries"], [])
        ann_entry = next(e for e in self.ex.get_session(sid)["session"]["entries"]
                          if e["student"] == "ann")
        self.assertEqual(ann_entry["status"], "active")
        # The old entry can still be withdrawn while the transfer runs.
        withdrawn = self.ex.withdraw_entry("w-a", session_id=sid, student="ann")
        self.assertEqual(withdrawn["status"], "withdrawn")

    def test_deferred_entry_regains_eligibility_after_completion(self):
        sid = self._three_students_with_circle()
        self.sh.apply_transfer("ap-a", sticker_id="STK-A",
                               target_counter="south", latest_arrive_minute=30)
        self.ex.open_order("o1", session_id=sid)  # ben+cyra circle; ann deferred
        # Drive STK-A all the way to the target and complete.
        self.sh.advance_clock("clk1", minute=10)
        self.sh.depart_trip("dep1", trip_id="T1")
        self.sh.advance_clock("clk2", minute=20)
        done = self.sh.sign_off("s1", trip_id="T1", sticker_id="STK-A", counter="south")
        self.assertEqual(done["status"], "completed")
        # Blocker is gone; the exchange ledger counter is projected to target.
        self.assertFalse(self.sh.has_unfinished_transfer("STK-A"))
        self.assertEqual(self.ex.stickers["STK-A"]["counter"], "south")
        # ann's original entry was never stale: eligibility is restored by the
        # same ownership/counter rules (owner unchanged).
        raw_session = self.ex.sessions[sid]
        ann_entry = next(e for e in raw_session["entries"].values() if e["student"] == "ann")
        self.assertEqual(ann_entry["status"], "active")
        eligible, stale, deferred = self.ex._eligible_entries(raw_session)  # noqa: SLF001
        eligible_students = {e["student"] for e in eligible}
        self.assertIn("ann", eligible_students)
        self.assertEqual(deferred, [])
        # The original scan entry now works at the target counter.
        claim = self.ex.claim_sticker("claim-a", sticker_id="STK-A",
                                      student="ann", counter="south")
        self.assertEqual(claim["status"], "claimed")

    def test_cancel_restores_original_counter_business(self):
        self.stack.register("rt1", "T1", "north", "central", 10, 20, 5)
        self.stack.deposit("STK-A", "north")
        out = self.sh.apply_transfer("ap", sticker_id="STK-A",
                                     target_counter="central", latest_arrive_minute=40)
        self.assertEqual(out["status"], "accepted")
        tid = out["transfer"]["id"]
        cancelled = self.sh.cancel_transfer("cx1", transfer_id=tid)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["counter"], "north")
        self.assertFalse(self.sh.has_unfinished_transfer("STK-A"))
        self.assertEqual(self.ex.stickers["STK-A"]["counter"], "north")
        claim = self.ex.claim_sticker("c", sticker_id="STK-A", student="ann",
                                      counter="north")
        self.assertEqual(claim["status"], "claimed")
        # Cancelling twice is refused.
        self.assertShuttleError("transfer_closed", self.sh.cancel_transfer, "cx2",
                                transfer_id=tid)


# ---------------------------------------------------------------------------
# Clock / departure / manifest / sign-off choreography
# ---------------------------------------------------------------------------
class TestDepartureAndSignoff(ShuttleCase):
    def _two_leg_route(self, sid="STK-1", owner="ann"):
        self.stack.register("rt1", "T1", "north", "central", 10, 20, 5)
        self.stack.register("rt2", "T2", "central", "south", 20, 30, 5)
        self.stack.deposit(sid, "north", owner=owner)
        out = self.sh.apply_transfer("ap-" + sid, sticker_id=sid,
                                     target_counter="south", latest_arrive_minute=40)
        self.assertEqual(out["status"], "accepted", out)
        return out["transfer"]["id"]

    def test_full_same_minute_connection_and_target_completion(self):
        tid = self._two_leg_route()
        # Early departure is rejected.
        self.assertShuttleError("departure_minute_mismatch",
                                self.sh.depart_trip, "dep-early", trip_id="T1")
        self.sh.advance_clock("clk1", minute=10)
        dep1 = self.sh.depart_trip("dep1", trip_id="T1")
        self.assertEqual(dep1["loaded"], 1)
        self.assertEqual(dep1["not_loaded"], 0)
        manifest = dep1["trip"]["manifest"]
        self.assertEqual(manifest[0]["sticker_id"], "STK-1")
        self.assertTrue(manifest[0]["loaded"])
        # The post-departure manifest is durable and queryable.
        later = self.sh.get_trip("T1")["trip"]
        self.assertEqual(later["status"], "departed")
        self.assertEqual(len(later["manifest"]), 1)
        self.assertEqual(later["seats"][0]["state"], "loaded")
        # Sign before arrival is refused.
        self.assertShuttleError("signoff_before_arrival", self.sh.sign_off, "s-early",
                                trip_id="T1", sticker_id="STK-1", counter="central")
        # Advance exactly to arrival and sign at the arrival counter.
        self.sh.advance_clock("clk2", minute=20)
        sign1 = self.sh.sign_off("s1", trip_id="T1", sticker_id="STK-1",
                                 counter="central")
        self.assertEqual(sign1["status"], "signed")
        self.assertEqual(sign1["transfer_status"], "active")
        # Same-minute connection: T2 departs at 20 right after the sign.
        dep2 = self.sh.depart_trip("dep2", trip_id="T2")
        self.assertEqual(dep2["loaded"], 1)
        self.sh.advance_clock("clk3", minute=30)
        # Wrong signing counter at the final arrival is refused.
        self.assertShuttleError("wrong_counter", self.sh.sign_off, "s-wrong",
                                trip_id="T2", sticker_id="STK-1", counter="north")
        sign2 = self.sh.sign_off("s2", trip_id="T2", sticker_id="STK-1",
                                 counter="south")
        self.assertEqual(sign2["status"], "completed")
        self.assertEqual(sign2["transfer_status"], "completed")
        transfer = self.sh.get_transfer(tid)["transfer"]
        self.assertEqual(transfer["status"], "completed")
        self.assertEqual(transfer["location"], {"kind": "counter", "counter": "south"})
        # Seat/leg states and sign-off records.
        t2 = self.sh.get_trip("T2")["trip"]
        self.assertEqual(t2["seat_counts"]["signed"], 1)
        self.assertEqual(t2["signoffs"][0]["minute"], 30)
        self.assertEqual(t2["signoffs"][0]["counter"], "south")
        # Late sign-off also works (clock beyond arrival) for another item?
        # Here duplicate sign-off is a duplicate no-op.
        dup = self.sh.sign_off("s2-dup", trip_id="T2", sticker_id="STK-1")
        self.assertEqual(dup["status"], "already_signed")
        self.assertEqual(dup["effect"], "duplicate")

    def test_signoff_requires_actual_loading_record(self):
        self._two_leg_route()
        self.sh.advance_clock("clk", minute=10)
        self.sh.depart_trip("dep1", trip_id="T1")
        # A sticker never booked on T1 has no loading record.
        self.stack.deposit("STK-OTHER", "north")
        self.assertShuttleError("unknown_loading_record", self.sh.sign_off, "s",
                                trip_id="T1", sticker_id="STK-OTHER", counter="central")
        # Signing a trip that never departed is refused.
        self.assertShuttleError("trip_not_departed", self.sh.sign_off, "s2",
                                trip_id="T2", sticker_id="STK-1", counter="south")

    def test_cannot_cancel_while_in_transit(self):
        tid = self._two_leg_route()
        self.sh.advance_clock("clk1", minute=10)
        self.sh.depart_trip("dep1", trip_id="T1")
        self.assertShuttleError("sticker_in_transit", self.sh.cancel_transfer, "cx",
                                transfer_id=tid)
        # After the intermediate sign the sticker is at the counter and the
        # transfer has lost its remaining route only if T2 was released; in
        # this choreography T2 is still booked, so cancel at central is
        # allowed by the rule "贴纸在柜台时可取消" and frees T2's seat.
        self.sh.advance_clock("clk2", minute=20)
        self.sh.sign_off("s1", trip_id="T1", sticker_id="STK-1", counter="central")
        cancelled = self.sh.cancel_transfer("cx2", transfer_id=tid)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.sh.get_trip("T2")["trip"]["seat_counts"]["released"], 1)
        self.assertEqual(self.ex.stickers["STK-1"]["counter"], "central")
        claim = self.ex.claim_sticker("claim", sticker_id="STK-1", student="ann",
                                      counter="central")
        self.assertEqual(claim["status"], "claimed")


# ---------------------------------------------------------------------------
# The three seat-release rules and re-routing
# ---------------------------------------------------------------------------
class TestSeatReleaseAndReroute(ShuttleCase):
    def test_unloaded_at_departure_releases_all_unloaded_legs_then_reroute(self):
        self.stack.register("rt1", "T1", "north", "central", 10, 20, 5)
        self.stack.register("rt2", "T2", "central", "south", 20, 30, 5)
        self.stack.deposit("STK-1", "north")
        out = self.sh.apply_transfer("ap", sticker_id="STK-1",
                                     target_counter="south", latest_arrive_minute=40)
        tid = out["transfer"]["id"]
        # T1 departs and loads; officer forgets to sign at central.
        self.sh.advance_clock("c1", minute=10)
        self.sh.depart_trip("d1", trip_id="T1")
        self.sh.advance_clock("c2", minute=20)
        # T2 departs at minute 20 while STK-1 is still in transit on T1.
        dep2 = self.sh.depart_trip("d2", trip_id="T2")
        self.assertEqual(dep2["loaded"], 0)
        self.assertEqual(dep2["not_loaded"], 1)
        reason = dep2["trip"]["manifest"][0]["reason"]
        self.assertEqual(reason, "preceding_leg_not_signed")
        # T2's seat is released; T1 stays loaded (already on the bus).
        self.assertEqual(self.sh.get_trip("T2")["trip"]["seat_counts"]["released"], 1)
        self.assertEqual(self.sh.get_trip("T1")["trip"]["seat_counts"]["loaded"], 1)
        tr = self.sh.get_transfer(tid)["transfer"]
        self.assertEqual(tr["status"], "active")
        self.assertEqual(tr["location"]["kind"], "transit")
        # Sign the surviving leg at central -> route exhausted -> awaiting.
        self.sh.sign_off("s1", trip_id="T1", sticker_id="STK-1", counter="central")
        tr = self.sh.get_transfer(tid)["transfer"]
        self.assertEqual(tr["status"], "awaiting_route")
        self.assertTrue(tr["can_reroute"])
        # Re-route with the ORIGINAL deadline (40) via a new central->south trip.
        self.stack.register("rt3", "T3", "central", "south", 25, 35, 2)
        rr = self.sh.reroute_transfer("rr1", transfer_id=tid)
        self.assertEqual(rr["status"], "rerouted")
        self.assertEqual(rr["route"]["trip_ids"], ["T3"])
        tr = self.sh.get_transfer(tid)["transfer"]
        self.assertEqual(tr["status"], "active")
        self.assertEqual(tr["attempt"], 2)
        self.assertEqual([l["trip_id"] for l in tr["current_route"]], ["T3"])
        # History retains both attempts and every leg state.
        self.assertEqual([a["attempt"] for a in tr["attempts"]], [1, 2])
        self.assertEqual(len(tr["legs"]), 3)
        # Complete the new route.
        self.sh.advance_clock("c3", minute=25)
        self.sh.depart_trip("d3", trip_id="T3")
        self.sh.advance_clock("c4", minute=35)
        done = self.sh.sign_off("s3", trip_id="T3", sticker_id="STK-1", counter="south")
        self.assertEqual(done["status"], "completed")
        claim = self.ex.claim_sticker("claim", sticker_id="STK-1", student="ann",
                                      counter="south")
        self.assertEqual(claim["status"], "claimed")

    def test_stopped_future_trip_releases_all_unloaded_legs(self):
        self.stack.register("rt1", "T1", "north", "central", 10, 20, 5)
        self.stack.register("rt2", "T2", "central", "south", 20, 30, 5)
        self.stack.deposit("STK-2", "north", owner="ben")
        out = self.sh.apply_transfer("ap", sticker_id="STK-2",
                                     target_counter="south", latest_arrive_minute=40)
        tid = out["transfer"]["id"]
        stopped = self.sh.stop_trip("stop1", trip_id="T2", reason="bus broken")
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual(stopped["released"][0]["released_legs"], 2)
        self.assertEqual(self.sh.get_trip("T2")["trip"]["status"], "stopped")
        # Both legs (including the earlier T1) are released; nothing loaded.
        self.assertEqual(self.sh.get_trip("T1")["trip"]["seat_counts"]["released"], 1)
        self.assertEqual(self.sh.get_trip("T2")["trip"]["seat_counts"]["released"], 1)
        tr = self.sh.get_transfer(tid)["transfer"]
        self.assertEqual(tr["status"], "awaiting_route")
        self.assertEqual(tr["location"], {"kind": "counter", "counter": "north"})
        # Stopping an already stopped trip is an idempotent no-op outcome.
        again = self.sh.stop_trip("stop2", trip_id="T2")
        self.assertEqual(again["status"], "already_stopped")
        # A departed trip cannot be stopped (T1 itself was never departed;
        # run its empty manifest first, then the stop must be refused).
        self.sh.advance_clock("c", minute=10)
        self.sh.depart_trip("dep-t1", trip_id="T1")
        self.assertShuttleError("trip_departed", self.sh.stop_trip, "stop3", trip_id="T1")

    def test_clock_crossing_departure_releases_bookings(self):
        self.stack.register("rt1", "T1", "north", "south", 10, 20, 1)
        self.stack.deposit("STK-3", "north")
        out = self.sh.apply_transfer("ap", sticker_id="STK-3",
                                     target_counter="south", latest_arrive_minute=30)
        tid = out["transfer"]["id"]
        # Advancing to the registered minute itself does not cross it.
        self.sh.advance_clock("c0", minute=10)
        self.assertEqual(self.sh.get_trip("T1")["trip"]["seat_counts"]["reserved"], 1)
        # Jumping past the minute without departing releases the seat.
        adv = self.sh.advance_clock("c1", minute=11)
        self.assertEqual(adv["released"][0]["transfer_id"], tid)
        self.assertEqual(adv["released"][0]["reason"], "clock_crossed_departure")
        self.assertEqual(self.sh.get_trip("T1")["trip"]["seat_counts"]["released"], 1)
        tr = self.sh.get_transfer(tid)["transfer"]
        self.assertEqual(tr["status"], "awaiting_route")
        # Clock cannot move backwards.
        self.assertShuttleError("clock_monotonic", self.sh.advance_clock, "c2", minute=9)
        # A new trip lets the sticker re-route under the original deadline.
        self.stack.register("rt2", "T2", "north", "south", 12, 18, 1)
        rr = self.sh.reroute_transfer("rr", transfer_id=tid)
        self.assertEqual(rr["status"], "rerouted")
        self.assertEqual(rr["route"]["trip_ids"], ["T2"])

    def test_reroute_without_route_keeps_awaiting(self):
        self.stack.register("rt1", "T1", "north", "east", 10, 20, 5)
        self.stack.deposit("STK-4", "north")
        out = self.sh.apply_transfer("ap", sticker_id="STK-4",
                                     target_counter="south", latest_arrive_minute=40)
        # No route at all -> no_route (not an unfinished transfer).
        self.assertEqual(out["status"], "no_route")
        # Force an awaiting transfer via a stop on a booked route instead.
        self.stack.register("rt2", "T2", "north", "central", 5, 8, 5)
        self.stack.register("rt3", "T3", "central", "south", 9, 12, 5)
        out2 = self.sh.apply_transfer("ap2", sticker_id="STK-4",
                                      target_counter="south", latest_arrive_minute=40)
        tid = out2["transfer"]["id"]
        self.sh.stop_trip("stop", trip_id="T3")
        self.assertEqual(self.sh.get_transfer(tid)["transfer"]["status"], "awaiting_route")
        # No alternative route yet -> reroute reports no_route and stays open.
        rr = self.sh.reroute_transfer("rr1", transfer_id=tid)
        self.assertEqual(rr["status"], "awaiting_route")
        self.assertIsNone(rr["route"])
        self.assertEqual(self.sh.get_transfer(tid)["transfer"]["status"], "awaiting_route")


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------
class TestConcurrency(ShuttleCase):
    def test_concurrent_applies_to_capacity_one_settle_once(self):
        self.stack.register("rt1", "T1", "north", "south", 10, 20, capacity=1)
        n = 10
        for i in range(n):
            self.stack.deposit(f"STK-{i}", "north", owner=f"stu-{i}")

        def apply_one(i):
            try:
                out = self.sh.apply_transfer(
                    f"conc-ap-{i}", sticker_id=f"STK-{i}",
                    target_counter="south", latest_arrive_minute=30,
                )
                return i, out["status"]
            except ShuttleError as exc:
                return i, f"error:{exc.code}"

        with ThreadPoolExecutor(max_workers=n) as pool:
            outcomes = list(pool.map(apply_one, range(n)))
        accepted = [i for i, status in outcomes if status == "accepted"]
        no_route = [i for i, status in outcomes if status == "no_route"]
        self.assertEqual(len(accepted), 1, outcomes)
        self.assertEqual(len(no_route), n - 1, outcomes)
        trip = self.sh.get_trip("T1")["trip"]
        self.assertEqual(trip["seat_counts"]["reserved"], 1)
        self.assertEqual(len(self.sh.list_transfers()["transfers"]), n)
        active = [t for t in self.sh.list_transfers()["transfers"] if t["status"] == "active"]
        self.assertEqual(len(active), 1)


# ---------------------------------------------------------------------------
# Restart recovery
# ---------------------------------------------------------------------------
class TestRestart(ShuttleCase):
    def test_restart_rebuilds_shipment_seats_location_and_answers(self):
        self.stack.register("rt1", "T1", "north", "central", 10, 20, 5)
        self.stack.register("rt2", "T2", "central", "south", 20, 30, 5)
        self.stack.deposit("STK-1", "north")
        first = self.sh.apply_transfer("ap1", sticker_id="STK-1",
                                       target_counter="south", latest_arrive_minute=40)
        tid = first["transfer"]["id"]
        self.sh.advance_clock("clk1", minute=10)
        self.sh.depart_trip("dep1", trip_id="T1")
        self.sh.advance_clock("clk2", minute=20)
        self.sh.sign_off("s1", trip_id="T1", sticker_id="STK-1", counter="central")
        original_answer = first["route"]["trip_ids"]

        # Full clean restart through the same directory.
        self.stack.close()
        from shuttle.bootstrap import open_shuttle_only
        self.ex, self.sh = open_shuttle_only(self.tmp, canvas="canvas-1")

        self.assertEqual(self.sh.get_clock()["minute"], 20)
        t1 = self.sh.get_trip("T1")["trip"]
        self.assertEqual(t1["status"], "departed")
        self.assertEqual(len(t1["manifest"]), 1)
        self.assertEqual(t1["seat_counts"]["signed"], 1)
        t2 = self.sh.get_trip("T2")["trip"]
        self.assertEqual(t2["seat_counts"]["reserved"], 1)
        tr = self.sh.get_transfer(tid)["transfer"]
        self.assertEqual(tr["status"], "active")
        self.assertEqual(tr["location"], {"kind": "counter", "counter": "central"})
        # Counter projection survived restart and the blocker still works.
        self.assertEqual(self.ex.stickers["STK-1"]["counter"], "central")
        self.assertTrue(self.sh.has_unfinished_transfer("STK-1"))
        # Original success answer is recoverable with the same request id.
        replay = self.sh.apply_transfer("ap1", sticker_id="STK-1",
                                        target_counter="south", latest_arrive_minute=40)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["route"]["trip_ids"], original_answer)
        # Continue the unfinished journey after restart.
        self.sh.depart_trip("dep2", trip_id="T2")
        self.sh.advance_clock("clk3", minute=30)
        done = self.sh.sign_off("s2", trip_id="T2", sticker_id="STK-1", counter="south")
        self.assertEqual(done["status"], "completed")
        claim = self.ex.claim_sticker("claim", sticker_id="STK-1", student="ann",
                                       counter="south")
        self.assertEqual(claim["status"], "claimed")

    def tearDown(self) -> None:
        # Close the reopened services (the base stack was already closed).
        try:
            self.sh.close()
        except Exception:
            pass
        try:
            self.ex.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestPrintshopItemTransfer(unittest.TestCase):
    """Both manual deposits and print-shop issued items are transferable."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="shuttle-ps-")
        self.factory = SealedWorkFactory("canvas-1")
        self.work = self.factory.make_many(["fox"])["fox"]
        self.ex, self.ps, self.sh = open_full(self.tmp, canvas="canvas-1")
        self.ex.ingest_bundle("b", self.work["bundle"])

    def tearDown(self) -> None:
        self.sh.close()
        self.ps.close()
        self.ex.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_printshop_generated_item_can_transfer_and_be_claimed_at_target(self):
        reg = self.ps.register_reservation("r1", student="ann",
                                           items={self.work["work_id"]: 1})
        rid = reg["reservation"]["id"]
        order = self.ps.create_print_order("o1", layouts=[
            {"layout_no": 1, "cells": [self.work["work_id"]],
             "setup_fee": 0, "sheet_cost": 1}
        ])["order"]
        self.ps.accept_cells("a1", order_id=order["id"], reports=[
            {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"}
        ])
        delivered = self.ps.deliver_reservation("d1", reservation_id=rid)
        item_id = delivered["delivery"]["package"][0]["item_ids"][0]
        # The item lives in the exchange ledger at printshop-counter.
        sticker = self.ex.stickers[item_id]
        self.assertEqual(sticker["counter"], "printshop-counter")
        self.assertEqual(sticker["owner"], "ann")

        self.sh.register_trip("tr1", trip_id="T-PS",
                              from_counter="printshop-counter", to_counter="library",
                              depart_minute=0, arrive_minute=5, capacity=1)
        out = self.sh.apply_transfer("x1", sticker_id=item_id,
                                     target_counter="library", latest_arrive_minute=10)
        self.assertEqual(out["status"], "accepted", out)
        self.sh.depart_trip("dep", trip_id="T-PS")  # clock is 0 == depart
        self.sh.advance_clock("c", minute=5)
        done = self.sh.sign_off("s", trip_id="T-PS", sticker_id=item_id,
                                counter="library")
        self.assertEqual(done["status"], "completed")
        # The unchanged scan entry now works at the destination counter.
        claim = self.ex.claim_sticker("claim", sticker_id=item_id, student="ann",
                                      counter="library")
        self.assertEqual(claim["status"], "claimed")


class TestExtraRuleCoverage(ShuttleCase):
    def test_late_signoff_well_after_registered_arrival_is_accepted(self):
        self.stack.register("rt1", "T1", "north", "south", 10, 20, 1)
        self.stack.deposit("STK-LATE", "north")
        out = self.sh.apply_transfer("ap", sticker_id="STK-LATE",
                                     target_counter="south", latest_arrive_minute=60)
        self.assertEqual(out["status"], "accepted")
        self.sh.advance_clock("c1", minute=10)
        self.sh.depart_trip("d1", trip_id="T1")
        # The arrival counter signs far after the registered arrival minute;
        # late physical items must still be signed and complete the transfer.
        self.sh.advance_clock("c2", minute=47)
        sign = self.sh.sign_off("s1", trip_id="T1", sticker_id="STK-LATE",
                                counter="south")
        self.assertEqual(sign["status"], "completed")
        record = self.sh.get_trip("T1")["trip"]["signoffs"][0]
        self.assertEqual(record["minute"], 47)
        self.assertEqual(self.ex.stickers["STK-LATE"]["counter"], "south")

    def test_one_clock_jump_crossing_whole_route_releases_all_legs_once(self):
        self.stack.register("rt1", "T1", "north", "central", 10, 20, 5)
        self.stack.register("rt2", "T2", "central", "south", 20, 30, 5)
        self.stack.deposit("STK-JUMP", "north")
        out = self.sh.apply_transfer("ap", sticker_id="STK-JUMP",
                                     target_counter="south", latest_arrive_minute=100)
        tid = out["transfer"]["id"]
        # One jump past BOTH registered departure minutes with no departures.
        adv = self.sh.advance_clock("c-jump", minute=50)
        self.assertEqual(len(adv["released"]), 1)
        rel = adv["released"][0]
        self.assertEqual(rel["transfer_id"], tid)
        self.assertEqual(rel["reason"], "clock_crossed_departure")
        self.assertEqual(rel["trigger_trip_ids"], ["T1", "T2"])
        self.assertEqual(rel["released_legs"], 2)
        self.assertEqual(self.sh.get_trip("T1")["trip"]["seat_counts"]["released"], 1)
        self.assertEqual(self.sh.get_trip("T2")["trip"]["seat_counts"]["released"], 1)
        tr = self.sh.get_transfer(tid)["transfer"]
        self.assertEqual(tr["status"], "awaiting_route")
        self.assertEqual(tr["location"], {"kind": "counter", "counter": "north"})


if __name__ == "__main__":
    unittest.main()
