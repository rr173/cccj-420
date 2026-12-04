"""Tests for the print-shop domain service: aggregation, optimal orders,
cell acceptance/stop semantics, FIFO delivery priority, concurrency and
journal restart, plus the bridge into the existing exchange counter.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from exchange.fixtures import SealedWorkFactory
from printshop.counter import open_combined
from printshop.service import (
    ITEM_ID_PREFIX,
    PrintShopError,
    PrintShopService,
)
from sticker.model import digest


class PrintShopCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="printshop-test-")
        self.factory = SealedWorkFactory("canvas-1")
        self.works = self.factory.make_many(["fox", "bear", "owl", "panda"])
        self.wid = {label: info["work_id"] for label, info in self.works.items()}
        self.ps = PrintShopService(self.tmp, canvas="canvas-1")
        for label, info in self.works.items():
            self.ps.ingest_bundle(f"bundle-{label}", info["bundle"])

    def tearDown(self) -> None:
        self.ps.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ---------------------------------------------------------
    def register(self, rid, student, items):
        return self.ps.register_reservation(rid, student=student, items=items)["reservation"]

    def open_order(self, rid, layouts):
        return self.ps.create_print_order(rid, layouts=layouts)["order"]

    def accept_all(self, rid, order_id, verdict_for=None):
        order = self.ps.get_order(order_id)["order"]
        reports = []
        for sheet in order["sheets"]:
            for cell in sheet["cells"]:
                verdict = "qualified"
                if verdict_for is not None:
                    verdict = verdict_for(sheet["sheet_no"], cell["cell_no"], cell["work_id"])
                reports.append({
                    "sheet_no": sheet["sheet_no"],
                    "cell_no": cell["cell_no"],
                    "verdict": verdict,
                })
        return self.ps.accept_cells(rid, order_id=order_id, reports=reports)

    def fox_layout(self, no=1, cells=8, fee=0, cost=1):
        return {"layout_no": no, "cells": [self.wid["fox"]] * cells,
                "setup_fee": fee, "sheet_cost": cost}


class TestReservationLifecycle(PrintShopCase):
    def test_register_and_order_sequence(self):
        r1 = self.register("r1", "ann", {self.wid["fox"]: 2})
        r2 = self.register("r2", "ben", {self.wid["bear"]: 1, self.wid["fox"]: 1})
        self.assertEqual(r1["seq"], 1)
        self.assertEqual(r2["seq"], 2)
        self.assertEqual([r["id"] for r in self.ps.list_reservations()["reservations"]],
                         [r1["id"], r2["id"]])
        # Lines are canonicalised sorted by work id.
        self.assertEqual([l["work_id"] for l in r2["lines"]],
                         sorted([self.wid["bear"], self.wid["fox"]]))

    def test_registration_validation(self):
        with self.assertRaises(PrintShopError) as cm:
            self.ps.register_reservation("bad1", student="", items={self.wid["fox"]: 1})
        self.assertEqual(cm.exception.http, 400)
        with self.assertRaises(PrintShopError):
            self.ps.register_reservation("bad2", student="ann", items={})
        with self.assertRaises(PrintShopError):
            self.ps.register_reservation("bad3", student="ann", items={self.wid["fox"]: 0})
        with self.assertRaises(PrintShopError):
            self.ps.register_reservation("bad4", student="ann", items={self.wid["fox"]: True})
        with self.assertRaises(PrintShopError) as cm:
            self.ps.register_reservation("bad5", student="ann", items={"W-not-sealed": 1})
        self.assertEqual(cm.exception.code, "work_not_sealed")

    def test_cancel_removes_demand_and_is_replayable(self):
        r1 = self.register("r1", "ann", {self.wid["fox"]: 2})
        self.register("r2", "ben", {self.wid["fox"]: 1})
        self.assertEqual(self.ps.shortage()["total_gap"], 3)
        res = self.ps.cancel_reservation("c1", reservation_id=r1["id"])
        self.assertEqual(res["status"], "cancelled")
        self.assertEqual(self.ps.shortage()["total_gap"], 1)
        # Same request id replay returns the original answer.
        replay = self.ps.cancel_reservation("c1", reservation_id=r1["id"])
        self.assertTrue(replay["replayed"])
        # A fresh request id on an already-cancelled booking is a tolerant no-op.
        again = self.ps.cancel_reservation("c2", reservation_id=r1["id"])
        self.assertEqual(again["status"], "already_cancelled")
        # Unknown reservation.
        with self.assertRaises(PrintShopError) as cm:
            self.ps.cancel_reservation("c3", reservation_id="R-nope")
        self.assertEqual(cm.exception.http, 404)

    def test_request_id_conflict_and_replay(self):
        self.register("same", "ann", {self.wid["fox"]: 1})
        with self.assertRaises(PrintShopError) as cm:
            self.ps.register_reservation("same", student="ben", items={self.wid["fox"]: 1})
        self.assertEqual(cm.exception.code, "request_id_conflict")
        # Original content replay is fine and returns the same reservation id.
        first = self.ps.register_reservation("same", student="ann", items={self.wid["fox"]: 1})
        replay = self.ps.register_reservation("same", student="ann", items={self.wid["fox"]: 1})
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["reservation"]["id"], first["reservation"]["id"])
        self.assertEqual(len(self.ps.list_reservations()["reservations"]), 1)


class TestShortageAggregation(PrintShopCase):
    def test_demand_minus_stock_and_pending_floored_at_zero(self):
        # ann wants 4 fox + 2 bear; no other bookings -> gaps are the demands.
        self.register("r1", "ann", {self.wid["fox"]: 4, self.wid["bear"]: 2})
        # One print run must cover ALL gaps: one 4-fox sheet and one 2-bear
        # sheet (the solver picks exactly these counts at cost 2).
        order = self.open_order("o1", [
            {"layout_no": 1, "cells": [self.wid["fox"]] * 4, "setup_fee": 0, "sheet_cost": 1},
            {"layout_no": 2, "cells": [self.wid["bear"]] * 2, "setup_fee": 0, "sheet_cost": 1},
        ])
        self.assertEqual(order["plan"]["count_vector"], [1, 1])
        # Fox sheet: 3 qualified + 1 waste -> stock 3, no pending fox.
        self.ps.accept_cells("a1", order_id=order["id"], reports=[
            {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"},
            {"sheet_no": 1, "cell_no": 2, "verdict": "qualified"},
            {"sheet_no": 1, "cell_no": 3, "verdict": "qualified"},
            {"sheet_no": 1, "cell_no": 4, "verdict": "waste"},
        ])
        # Bear sheet stays entirely pending (2 cells).
        rows = {r["work_id"]: r for r in self.ps.shortage()["shortage"]}
        fox = rows[self.wid["fox"]]
        # demand 4 - stock 3 - pending 0 = 1 (the wasted fox must be reprinted)
        self.assertEqual((fox["demand"], fox["qualified_stock"], fox["pending_cells"], fox["gap"]),
                         (4, 3, 0, 1))
        bear = rows[self.wid["bear"]]
        # demand 2 - stock 0 - pending 2 = 0 (already on the press)
        self.assertEqual((bear["demand"], bear["qualified_stock"], bear["pending_cells"], bear["gap"]),
                         (2, 0, 2, 0))
        # Over-supply floors the gap at zero: the 3 qualified fox plus the
        # 1 wasted... add a separate booking smaller than stock via a fresh
        # service view is unnecessary; assert floor via direct aggregation
        # after delivering nothing — instead verify max(0, ...) with a
        # second print round whose excess creates stock above demand.
        over = self.open_order("o2", [self.fox_layout(no=3, cells=8, cost=1)])
        self.accept_all("a2", over["id"])
        rows2 = {r["work_id"]: r for r in self.ps.shortage()["shortage"]}
        # Fox demand still 4 (ann active); stock now 3 + 8 = 11 -> gap 0.
        self.assertEqual(rows2[self.wid["fox"]]["gap"], 0)

    def test_waste_and_invalid_cells_disappear(self):
        self.register("r1", "ann", {self.wid["owl"]: 3})
        order = self.open_order("o1", [
            {"layout_no": 1, "cells": [self.wid["owl"]] * 3, "setup_fee": 0, "sheet_cost": 1}
        ])
        # Two waste, one qualified.
        self.ps.accept_cells("a1", order_id=order["id"], reports=[
            {"sheet_no": 1, "cell_no": 1, "verdict": "waste"},
            {"sheet_no": 1, "cell_no": 2, "verdict": "waste"},
            {"sheet_no": 1, "cell_no": 3, "verdict": "qualified"},
        ])
        rows = {r["work_id"]: r for r in self.ps.shortage()["shortage"]}
        # demand 3 - stock 1 - pending 0 = 2 (wastes do not supply anything)
        self.assertEqual(rows[self.wid["owl"]]["gap"], 2)

        # A fresh order for the remaining 2 is stopped before acceptance;
        # its pending cells become invalid and are no longer deducted.
        order2 = self.open_order("o2", [
            {"layout_no": 2, "cells": [self.wid["owl"]] * 2, "setup_fee": 0, "sheet_cost": 1}
        ])
        self.ps.stop_order("s1", order_id=order2["id"])
        rows = {r["work_id"]: r for r in self.ps.shortage()["shortage"]}
        self.assertEqual(rows[self.wid["owl"]]["pending_cells"], 0)
        self.assertEqual(rows[self.wid["owl"]]["gap"], 2)

    def test_cancelled_and_delivered_bookings_excluded(self):
        r1 = self.register("r1", "ann", {self.wid["fox"]: 2})
        self.register("r2", "ben", {self.wid["fox"]: 1})
        self.ps.cancel_reservation("c1", reservation_id=r1["id"])
        # Give ben exactly one fox item and deliver.
        order = self.open_order("o1", [self.fox_layout(no=1, cells=1, cost=1)])
        self.accept_all("a1", order["id"])
        self.ps.deliver_reservation("d1", reservation_id=self.ps.list_reservations()["reservations"][1]["id"])
        rows = {r["work_id"]: r for r in self.ps.shortage()["shortage"]}
        # Only cancelled ann (2) and delivered ben (1) existed -> no demand.
        self.assertNotIn(self.wid["fox"], rows)


class TestPrintOrderCreation(PrintShopCase):
    def test_no_shortage_creates_no_order(self):
        self.register("r1", "ann", {self.wid["fox"]: 1})
        order = self.open_order("o1", [self.fox_layout(cells=1)])
        self.accept_all("a1", order["id"])
        result = self.ps.create_print_order("o2", layouts=[self.fox_layout(cells=1)])
        self.assertEqual(result["status"], "no_shortage")
        self.assertIsNone(result["order"])
        self.assertEqual(len(self.ps.list_orders()["orders"]), 1)

    def test_uncoverable_shortage_reports_missing_and_opens_nothing(self):
        self.register("r1", "ann", {self.wid["fox"]: 1, self.wid["panda"]: 2})
        with self.assertRaises(PrintShopError) as cm:
            self.ps.create_print_order("o1", layouts=[
                {"layout_no": 1, "cells": [self.wid["fox"]], "setup_fee": 0, "sheet_cost": 1}
            ])
        self.assertEqual(cm.exception.code, "uncoverable_shortage")
        self.assertEqual(cm.exception.details["missing"], [self.wid["panda"]])
        self.assertEqual(self.ps.list_orders()["orders"], [])

    def test_order_records_fixed_layout_sheet_and_cell_trace(self):
        self.register("r1", "ann", {self.wid["fox"]: 3, self.wid["bear"]: 1})
        layouts = [
            {"layout_no": 1, "cells": [self.wid["fox"], self.wid["fox"], self.wid["bear"]],
             "setup_fee": 0, "sheet_cost": 3},
            {"layout_no": 2, "cells": [self.wid["fox"], self.wid["owl"]],
             "setup_fee": 2, "sheet_cost": 1},
        ]
        result = self.ps.create_print_order("o1", layouts=layouts)
        order = result["order"]
        self.assertEqual(result["status"], "opened")
        self.assertEqual(order["status"], "open")
        self.assertEqual(order["plan"]["count_vector"], [1, 1])
        self.assertEqual(order["plan"]["total_cost"], 6)
        full = self.ps.get_order(order["id"])["order"]
        # Every sheet carries its fixed layout number and numbered cells.
        self.assertEqual([s["sheet_no"] for s in full["sheets"]], [1, 2])
        by_sheet = {s["sheet_no"]: s for s in full["sheets"]}
        self.assertEqual(by_sheet[1]["layout_no"], 1)
        self.assertEqual(
            [(c["cell_no"], c["work_id"], c["state"]) for c in by_sheet[1]["cells"]],
            [(1, self.wid["fox"], "pending"),
             (2, self.wid["fox"], "pending"),
             (3, self.wid["bear"], "pending")],
        )
        self.assertEqual(by_sheet[2]["layout_no"], 2)
        self.assertEqual(
            [c["cell_no"] for c in by_sheet[2]["cells"]], [1, 2]
        )
        # Layout snapshot preserves fees/cells even if caller later changes input.
        self.assertEqual(full["layouts"][1]["setup_fee"], 2)

    def test_order_request_id_replay_returns_same_order(self):
        self.register("r1", "ann", {self.wid["fox"]: 1})
        layouts = [self.fox_layout(cells=1)]
        first = self.ps.create_print_order("o1", layouts=layouts)
        replay = self.ps.create_print_order("o1", layouts=layouts)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["order"]["id"], first["order"]["id"])
        self.assertEqual(len(self.ps.list_orders()["orders"]), 1)
        with self.assertRaises(PrintShopError) as cm:
            self.ps.create_print_order("o1", layouts=[self.fox_layout(cells=2)])
        self.assertEqual(cm.exception.code, "request_id_conflict")

    def test_layout_cells_must_be_sealed_works_and_caps(self):
        self.register("r1", "ann", {self.wid["fox"]: 1})
        with self.assertRaises(PrintShopError) as cm:
            self.ps.create_print_order("o1", layouts=[
                {"layout_no": 1, "cells": ["W-not-sealed"], "setup_fee": 0, "sheet_cost": 1}
            ])
        self.assertEqual(cm.exception.code, "work_not_sealed")
        with self.assertRaises(PrintShopError):
            self.ps.create_print_order("o2", layouts=[self.fox_layout(cells=9)])
        with self.assertRaises(PrintShopError):
            self.ps.create_print_order("o3", layouts=[])


class TestAcceptanceAndStop(PrintShopCase):
    def _stock_order(self, rid="o1", n=4):
        self.register("r1", "ann", {self.wid["fox"]: n})
        order = self.open_order(rid, [self.fox_layout(no=1, cells=n, cost=1)])
        return order

    def test_batch_out_of_order_acceptance_creates_traceable_items(self):
        order = self._stock_order(n=4)
        # Report in reverse order, batched.
        res = self.ps.accept_cells("a1", order_id=order["id"], reports=[
            {"sheet_no": 1, "cell_no": 4, "verdict": "qualified"},
            {"sheet_no": 1, "cell_no": 2, "verdict": "waste"},
            {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"},
            {"sheet_no": 1, "cell_no": 3, "verdict": "qualified"},
        ])
        self.assertEqual(res["accepted"], 4)
        self.assertEqual(res["qualified"], 3)
        self.assertEqual(res["waste"], 1)
        items = self.ps.list_items()["items"]
        self.assertEqual(len(items), 3)
        for item in items:
            self.assertTrue(item["id"].startswith(ITEM_ID_PREFIX))
            self.assertEqual(item["order_id"], order["id"])
            self.assertEqual(item["work_id"], self.wid["fox"])
            self.assertEqual(item["status"], "available")
            # Unique cell -> unique item id.
            self.assertEqual(
                item["id"],
                ITEM_ID_PREFIX + digest(
                    "I", {"order": order["id"], "sheet": item["sheet_no"], "cell": item["cell_no"]}
                )[1:],
            )
        full = self.ps.get_order(order["id"])["order"]
        states = {(c["cell_no"]): c for s in full["sheets"] for c in s["cells"]}
        self.assertEqual(states[2]["state"], "waste")
        self.assertIsNone(states[2]["item_id"])
        self.assertEqual(states[1]["state"], "qualified")
        self.assertIsNotNone(states[1]["item_id"])
        self.assertEqual(full["counts_state"], {"pending": 0, "qualified": 3, "waste": 1, "invalid": 0})

    def test_duplicate_verdict_is_noop_opposite_rejected(self):
        order = self._stock_order(n=2)
        self.accept_all("a1", order["id"])
        # Same verdict with a brand-new request id: no extra effect.
        dup = self.ps.accept_cells("a2", order_id=order["id"], reports=[
            {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"}
        ])
        self.assertEqual(dup["duplicates"], 1)
        self.assertEqual(dup["accepted"], 0)
        self.assertEqual(len(self.ps.list_items()["items"]), 2)
        # Same request id retry returns the original batch answer.
        replay = self.ps.accept_cells("a1", order_id=order["id"], reports=[
            {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"},
            {"sheet_no": 1, "cell_no": 2, "verdict": "qualified"},
        ])
        self.assertTrue(replay["replayed"])
        # Opposite verdict refused.
        with self.assertRaises(PrintShopError) as cm:
            self.ps.accept_cells("a3", order_id=order["id"], reports=[
                {"sheet_no": 1, "cell_no": 1, "verdict": "waste"}
            ])
        self.assertEqual(cm.exception.code, "verdict_conflict")
        # State unchanged after the rejected change.
        cell = self.ps.get_order(order["id"])["order"]["sheets"][0]["cells"][0]
        self.assertEqual(cell["state"], "qualified")

    def test_batch_validation(self):
        order = self._stock_order(n=2)
        with self.assertRaises(PrintShopError) as cm:
            self.ps.accept_cells("a1", order_id=order["id"], reports=[])
        self.assertEqual(cm.exception.http, 400)
        with self.assertRaises(PrintShopError) as cm:
            self.ps.accept_cells("a2", order_id=order["id"], reports=[
                {"sheet_no": 1, "cell_no": 9, "verdict": "qualified"}
            ])
        self.assertEqual(cm.exception.http, 404)
        with self.assertRaises(PrintShopError) as cm:
            self.ps.accept_cells("a3", order_id=order["id"], reports=[
                {"sheet_no": 1, "cell_no": 1, "verdict": "maybe"}
            ])
        self.assertEqual(cm.exception.http, 400)
        with self.assertRaises(PrintShopError) as cm:
            self.ps.accept_cells("a4", order_id=order["id"], reports=[
                {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"},
                {"sheet_no": 1, "cell_no": 1, "verdict": "waste"},
            ])
        self.assertEqual(cm.exception.code, "duplicate_report_in_batch")
        with self.assertRaises(PrintShopError) as cm:
            self.ps.accept_cells("a5", order_id="P-nope", reports=[
                {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"}
            ])
        self.assertEqual(cm.exception.http, 404)

    def test_stop_invalidates_pending_and_late_acceptance_refused(self):
        order = self._stock_order(n=4)
        # Qualify cell 1 only.
        self.ps.accept_cells("a1", order_id=order["id"], reports=[
            {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"}
        ])
        stopped = self.ps.stop_order("s1", order_id=order["id"], reason="paper jam")
        self.assertEqual(stopped["invalidated_cells"], 3)
        self.assertEqual(stopped["kept_qualified"], 1)
        full = self.ps.get_order(order["id"])["order"]
        self.assertEqual(full["status"], "stopped")
        states = {c["cell_no"]: c["state"] for s in full["sheets"] for c in s["cells"]}
        self.assertEqual(states[1], "qualified")
        self.assertEqual({states[i] for i in (2, 3, 4)}, {"invalid"})
        # Late acceptance for an invalidated cell is refused and never stored.
        with self.assertRaises(PrintShopError) as cm:
            self.ps.accept_cells("a2", order_id=order["id"], reports=[
                {"sheet_no": 1, "cell_no": 2, "verdict": "qualified"}
            ])
        self.assertEqual(cm.exception.code, "cell_invalid")
        # A repeated verdict for the already-qualified cell is still a no-op.
        dup = self.ps.accept_cells("a3", order_id=order["id"], reports=[
            {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"}
        ])
        self.assertEqual(dup["results"][0]["effect"], "duplicate")
        # Stop again is a tolerant no-op.
        again = self.ps.stop_order("s2", order_id=order["id"])
        self.assertEqual(again["status"], "already_stopped")
        # The surviving qualified item can still be delivered.
        r = self.ps.list_reservations()["reservations"][0]
        # Booking wanted 4; only 1 exists -> delivery must fail, but the item
        # remains available and traceable.
        with self.assertRaises(PrintShopError) as cm:
            self.ps.deliver_reservation("d1", reservation_id=r["id"])
        self.assertEqual(cm.exception.code, "package_incomplete")
        item = self.ps.list_items()["items"][0]
        self.assertEqual(item["status"], "available")


class TestFifoDelivery(PrintShopCase):
    def _setup_three_fox_bear(self):
        r1 = self.register("r1", "ann", {self.wid["fox"]: 2, self.wid["bear"]: 1})
        r2 = self.register("r2", "ben", {self.wid["fox"]: 1})
        order = self.open_order("o1", [
            {"layout_no": 1, "cells": [self.wid["fox"], self.wid["fox"], self.wid["bear"]],
             "setup_fee": 0, "sheet_cost": 3},
            {"layout_no": 2, "cells": [self.wid["fox"], self.wid["owl"]],
             "setup_fee": 2, "sheet_cost": 1},
        ])
        return r1, r2, order

    def test_later_booking_can_deliver_when_predecessors_remain_covered(self):
        r1, r2, order = self._setup_three_fox_bear()
        self.accept_all("a1", order["id"])
        # Pool: 3 fox, 1 bear, 1 owl.  Deliver the later booking first.
        d2 = self.ps.deliver_reservation("d2", reservation_id=r2["id"])["delivery"]
        self.assertEqual(d2["student"], "ben")
        self.assertEqual(d2["counter"], "printshop-counter")
        r2_fox = d2["package"][0]["item_ids"]
        self.assertEqual(len(r2_fox), 1)
        # The FIFO audit shows ann's earlier booking retained 2 fox + 1 bear.
        holds = d2["predecessor_holds"][0]
        self.assertEqual(holds["reservation_id"], r1["id"])
        self.assertEqual(len(holds["retained"][self.wid["fox"]]), 2)
        self.assertEqual(len(holds["retained"][self.wid["bear"]]), 1)
        self.assertNotIn(r2_fox[0], holds["retained"][self.wid["fox"]])

        d1 = self.ps.deliver_reservation("d1", reservation_id=r1["id"])["delivery"]
        r1_fox = [i for line in d1["package"] if line["work_id"] == self.wid["fox"] for i in line["item_ids"]]
        r1_bear = [i for line in d1["package"] if line["work_id"] == self.wid["bear"] for i in line["item_ids"]]
        self.assertEqual(len(r1_fox), 2)
        self.assertEqual(len(r1_bear), 1)
        # No cell/item is promised twice.
        self.assertEqual(len(set(r1_fox + r1_bear + r2_fox)), 4)
        for item_id in r1_fox + r1_bear + r2_fox:
            item = self.ps.get_item(item_id)["item"]
            self.assertEqual(item["status"], "delivered")
            self.assertIsNotNone(item["delivery_id"])
            self.assertIsNotNone(item["order_id"])
        # Reservation views carry the mapping.
        view1 = self.ps.get_reservation(r1["id"])["reservation"]
        self.assertEqual(view1["status"], "delivered")
        self.assertEqual(view1["delivery_id"], d1["id"])
        self.assertIsNotNone(view1["package"])
        self.assertEqual(len(self.ps.list_deliveries()["deliveries"]), 2)

    def test_later_booking_blocked_when_predecessors_consume_pool(self):
        r1, r2, order = self._setup_three_fox_bear()
        # Make the extra fox (layout 2 cell 1) waste -> pool only 2 fox + 1 bear.
        self.ps.accept_cells("a1", order_id=order["id"], reports=[
            {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"},
            {"sheet_no": 1, "cell_no": 2, "verdict": "qualified"},
            {"sheet_no": 1, "cell_no": 3, "verdict": "qualified"},
            {"sheet_no": 2, "cell_no": 1, "verdict": "waste"},
            {"sheet_no": 2, "cell_no": 2, "verdict": "waste"},
        ])
        with self.assertRaises(PrintShopError) as cm:
            self.ps.deliver_reservation("d2", reservation_id=r2["id"])
        self.assertEqual(cm.exception.code, "package_incomplete")
        short = cm.exception.details["shortfalls"][0]
        self.assertEqual(short["work_id"], self.wid["fox"])
        self.assertEqual(short["remaining_after_predecessors"], 0)
        # Nothing was consumed by the failed attempt.
        self.assertEqual(len(self.ps.list_items()["items"]), 3)
        self.assertTrue(all(i["status"] == "available" for i in self.ps.list_items()["items"]))
        # Earlier booking now delivers in full.
        d1 = self.ps.deliver_reservation("d1", reservation_id=r1["id"])
        self.assertEqual(d1["status"], "delivered")
        # Later booking still cannot be assembled.
        with self.assertRaises(PrintShopError) as cm2:
            self.ps.deliver_reservation("d2b", reservation_id=r2["id"])
        self.assertEqual(cm2.exception.code, "package_incomplete")

    def test_partial_predecessor_retention_then_reprint_loop(self):
        r1 = self.register("r1", "ann", {self.wid["fox"]: 5})
        r2 = self.register("r2", "ben", {self.wid["fox"]: 1})
        # First sheet has 8 fox cells; accept only 3 qualified.
        o1 = self.open_order("o1", [self.fox_layout(no=1, cells=8, cost=1)])
        self.ps.accept_cells("a1", order_id=o1["id"], reports=[
            {"sheet_no": 1, "cell_no": i, "verdict": "qualified"} for i in range(1, 4)
        ] + [{"sheet_no": 1, "cell_no": i, "verdict": "waste"} for i in range(4, 9)])
        with self.assertRaises(PrintShopError) as cm:
            self.ps.deliver_reservation("d2", reservation_id=r2["id"])
        self.assertEqual(cm.exception.code, "package_incomplete")
        retained = cm.exception.details["predecessor_retention"][0]["retained"][self.wid["fox"]]
        self.assertEqual(len(retained), 3)  # as many as exist
        with self.assertRaises(PrintShopError):
            self.ps.deliver_reservation("d1", reservation_id=r1["id"])  # needs 5, has 3
        # Aggregation now sees gap 3 (demand 6 - stock 3).
        self.assertEqual(self.ps.shortage()["total_gap"], 3)
        # Reprint exactly the residual shortage; accept 3 more qualified,
        # bringing the fox pool to 6 — exactly the combined demand.
        o2 = self.ps.create_print_order("o2", layouts=[self.fox_layout(no=2, cells=8, cost=1)])["order"]
        self.ps.accept_cells("a2", order_id=o2["id"], reports=[
            {"sheet_no": 1, "cell_no": i, "verdict": "qualified"} for i in range(1, 4)
        ])
        d1 = self.ps.deliver_reservation("d1", reservation_id=r1["id"])
        self.assertEqual(len(d1["delivery"]["package"][0]["item_ids"]), 5)
        # One fox remains; the later booking is now fully coverable and settles.
        d2 = self.ps.deliver_reservation("d2b", reservation_id=r2["id"])
        self.assertEqual(len(d2["delivery"]["package"][0]["item_ids"]), 1)
        used = [
            item_id
            for d in self.ps.list_deliveries()["deliveries"]
            for line in d["package"] for item_id in line["item_ids"]
        ]
        self.assertEqual(len(used), 6)
        self.assertEqual(len(set(used)), 6)

    def test_deliver_cancelled_and_duplicate_rules(self):
        r1 = self.register("r1", "ann", {self.wid["fox"]: 1})
        order = self.open_order("o1", [self.fox_layout(cells=1)])
        self.accept_all("a1", order["id"])
        self.ps.cancel_reservation("c1", reservation_id=r1["id"])
        with self.assertRaises(PrintShopError) as cm:
            self.ps.deliver_reservation("d0", reservation_id=r1["id"])
        self.assertEqual(cm.exception.code, "reservation_cancelled")
        # Re-register a deliverable booking.
        r2 = self.register("r2", "ben", {self.wid["fox"]: 1})
        # The single fox item is still available (cancelled booking released demand).
        d = self.ps.deliver_reservation("d1", reservation_id=r2["id"])
        self.assertEqual(d["status"], "delivered")
        with self.assertRaises(PrintShopError) as cm2:
            self.ps.deliver_reservation("d2-new", reservation_id=r2["id"])
        self.assertEqual(cm2.exception.code, "reservation_already_delivered")
        # Lost-response recovery via the original request id.
        replay = self.ps.deliver_reservation("d1", reservation_id=r2["id"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["delivery"]["id"], d["delivery"]["id"])

    def test_same_reservation_concurrent_deliveries_settle_once(self):
        r1 = self.register("r1", "ann", {self.wid["fox"]: 1})
        order = self.open_order("o1", [self.fox_layout(cells=1)])
        self.accept_all("a1", order["id"])
        barrier = threading.Barrier(2)
        outcomes = []

        def deliver(rid):
            barrier.wait()
            try:
                outcomes.append(("ok", self.ps.deliver_reservation(rid, reservation_id=r1["id"])["status"]))
            except PrintShopError as exc:
                outcomes.append(("err", exc.code))

        t1 = threading.Thread(target=deliver, args=("d-a",))
        t2 = threading.Thread(target=deliver, args=("d-b",))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(sorted(outcomes), [("err", "reservation_already_delivered"), ("ok", "delivered")])
        self.assertEqual(len(self.ps.list_deliveries()["deliveries"]), 1)
        self.assertEqual(len([i for i in self.ps.list_items()["items"] if i["status"] == "delivered"]), 1)


class TestConcurrentBatchDelivery(unittest.TestCase):
    def test_twelve_bookings_twenty_four_items_no_double_promise(self):
        tmp = tempfile.mkdtemp(prefix="printshop-conc-")
        try:
            factory = SealedWorkFactory("canvas-1")
            works = factory.make_many(["fox"])
            wid = works["fox"]["work_id"]
            ps = PrintShopService(tmp, canvas="canvas-1")
            ps.ingest_bundle("b", works["fox"]["bundle"])
            try:
                n_bookings = 12
                for i in range(n_bookings):
                    ps.register_reservation(f"r-{i}", student=f"stu-{i}", items={wid: 2})
                order = ps.create_print_order("o", layouts=[
                    {"layout_no": 1, "cells": [wid] * 8, "setup_fee": 0, "sheet_cost": 1}
                ])["order"]
                self.assertEqual(order["plan"]["count_vector"], [3])  # 24 cells / 8
                reports = [
                    {"sheet_no": s["sheet_no"], "cell_no": c["cell_no"], "verdict": "qualified"}
                    for s in ps.get_order(order["id"])["order"]["sheets"]
                    for c in s["cells"]
                ]
                ps.accept_cells("acc", order_id=order["id"], reports=reports)
                self.assertEqual(len(ps.list_items()["items"]), 24)

                ids = [r["id"] for r in ps.list_reservations()["reservations"]]
                results = []
                with ThreadPoolExecutor(max_workers=12) as pool:
                    futs = [
                        pool.submit(ps.deliver_reservation, f"d-{i}", reservation_id=rid)
                        for i, rid in enumerate(ids)
                    ]
                    for fut in futs:
                        results.append(fut.result())
                self.assertEqual(len(results), 12)
                all_item_ids = [
                    item_id
                    for d in ps.list_deliveries()["deliveries"]
                    for line in d["package"]
                    for item_id in line["item_ids"]
                ]
                self.assertEqual(len(all_item_ids), 24)
                self.assertEqual(len(set(all_item_ids)), 24)
                self.assertTrue(all(r["status"] == "delivered" for r in ps.list_reservations()["reservations"]))
                self.assertTrue(all(i["status"] == "delivered" for i in ps.list_items()["items"]))
            finally:
                ps.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestRestartAndExchangeBridge(unittest.TestCase):
    def test_restart_rebuilds_state_and_recovers_answers(self):
        tmp = tempfile.mkdtemp(prefix="printshop-restart-")
        try:
            factory = SealedWorkFactory("canvas-1")
            works = factory.make_many(["fox", "bear"])
            wid = {k: v["work_id"] for k, v in works.items()}
            ex, ps = open_combined(tmp)
            try:
                for label, info in works.items():
                    ex.ingest_bundle(f"b-{label}", info["bundle"])
                r1 = ps.register_reservation("r1", student="ann", items={wid["fox"]: 1})["reservation"]
                order = ps.create_print_order("o1", layouts=[
                    {"layout_no": 1, "cells": [wid["fox"]], "setup_fee": 0, "sheet_cost": 1}
                ])["order"]
                ps.accept_cells("a1", order_id=order["id"], reports=[
                    {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"}
                ])
                d = ps.deliver_reservation("d1", reservation_id=r1["id"])
                item_id = d["delivery"]["package"][0]["item_ids"][0]
                # Student uses the EXISTING pickup entry against the projection.
                claim = ex.claim_sticker("c1", sticker_id=item_id, student="ann",
                                         counter="printshop-counter")
                self.assertEqual(claim["status"], "claimed")
            finally:
                ps.close()
                ex.close()

            ex2, ps2 = open_combined(tmp)
            try:
                self.assertEqual(
                    ps2.get_reservation(r1["id"])["reservation"]["status"], "delivered"
                )
                self.assertEqual(ps2.get_order(order["id"])["order"]["counts_state"]["qualified"], 1)
                stickers = {s["id"]: s for s in ex2.list_stickers()["stickers"]}
                self.assertIn(item_id, stickers)
                self.assertEqual(stickers[item_id]["owner"], "ann")
                self.assertEqual(stickers[item_id]["counter"], "printshop-counter")
                self.assertEqual(stickers[item_id]["status"], "claimed")
                # Original successful answer is still retrievable with the request id.
                replay = ps2.deliver_reservation("d1", reservation_id=r1["id"])
                self.assertTrue(replay["replayed"])
                self.assertEqual(replay["delivery"]["id"], d["delivery"]["id"])
                # Unfinished orders can keep being accepted after restart.
                ps2.register_reservation("r2", student="ben", items={wid["bear"]: 1})
                o2 = ps2.create_print_order("o2", layouts=[
                    {"layout_no": 1, "cells": [wid["bear"]], "setup_fee": 0, "sheet_cost": 1}
                ])["order"]
                acc = ps2.accept_cells("a2", order_id=o2["id"], reports=[
                    {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"}
                ])
                self.assertEqual(acc["qualified"], 1)
            finally:
                ps2.close()
                ex2.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_manual_counter_entry_cannot_register_printshop_items(self):
        tmp = tempfile.mkdtemp(prefix="printshop-guard-")
        try:
            factory = SealedWorkFactory("canvas-1")
            info = factory.make_many(["fox"])["fox"]
            ex, ps = open_combined(tmp)
            try:
                ex.ingest_bundle("b", info["bundle"])
                ps.register_reservation("r1", student="ann", items={info["work_id"]: 1})
                order = ps.create_print_order("o1", layouts=[
                    {"layout_no": 1, "cells": [info["work_id"]], "setup_fee": 0, "sheet_cost": 1}
                ])["order"]
                ps.accept_cells("a1", order_id=order["id"], reports=[
                    {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"}
                ])
                item_id = ps.list_items()["items"][0]["id"]
                # Direct service-level guard.
                with self.assertRaises(PrintShopError) as cm:
                    ps.guard_manual_sticker_id(item_id)
                self.assertEqual(cm.exception.code, "printshop_item_managed")
                # Through the existing exchange manual deposit boundary the
                # installed guard (a print-shop callable) raises the same domain
                # error before any exchange state is written.
                with self.assertRaises(PrintShopError) as cm2:
                    ex.deposit_sticker(
                        "manual-1", sticker_id=item_id, work_id=info["work_id"],
                        owner="intruder", counter="printshop-counter",
                    )
                self.assertEqual(cm2.exception.code, "printshop_item_managed")
                # The reserved prefix is blocked even before the id exists.
                with self.assertRaises(PrintShopError):
                    ps.guard_manual_sticker_id("PSITEM-deadbeef")
            finally:
                ps.close()
                ex.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
