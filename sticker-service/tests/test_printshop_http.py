"""End-to-end HTTP tests for the combined print-shop + exchange backend:
routing, request-id conventions, the full print→accept→deliver→existing
claim/exchange flow, manual-id guard, concurrent writes and restart.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from exchange.fixtures import SealedWorkFactory
from printshop.http import build_combined_server


def request(base, method, path, payload=None, request_id=None):
    url = f"{base}{path}"
    data = None
    headers = {"Content-Type": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    if request_id is not None:
        headers["X-Request-Id"] = request_id
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def post(base, path, payload, request_id=None):
    return request(base, "POST", path, payload, request_id)


def get(base, path):
    return request(base, "GET", path)


class CombinedHttpCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="printshop-http-")
        self.factory = SealedWorkFactory("canvas-1")
        self.works = self.factory.make_many(["fox", "bear", "owl", "panda"])
        self.wid = {label: info["work_id"] for label, info in self.works.items()}
        self.server = build_combined_server(self.tmp, host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.base = f"http://{host}:{port}"
        for label, info in self.works.items():
            status, body = post(self.base, "/bundles", {"bundle": info["bundle"]}, f"bundle-{label}")
            self.assertEqual(status, 200, body)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=5)
        if hasattr(self.server, "shuttle"):
            self.server.shuttle.close()
        self.server.printshop.close()
        self.server.service.close()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _layouts(self):
        return [
            {"layout_no": 1,
             "cells": [self.wid["fox"], self.wid["fox"], self.wid["bear"]],
             "setup_fee": 0, "sheet_cost": 3},
            {"layout_no": 2,
             "cells": [self.wid["fox"], self.wid["owl"]],
             "setup_fee": 2, "sheet_cost": 1},
        ]

    def test_full_flow_into_existing_counter_claim_and_exchange(self):
        # 1) Reservations in registration order.
        s, r1 = post(self.base, "/reservations",
                     {"student": "ann", "items": {self.wid["fox"]: 2, self.wid["bear"]: 1}},
                     "http-r1")
        self.assertEqual(s, 200, r1)
        r1id = r1["reservation"]["id"]
        s, r2 = post(self.base, "/reservations",
                     {"student": "ben", "items": {self.wid["fox"]: 1}}, "http-r2")
        self.assertEqual(s, 200, r2)
        r2id = r2["reservation"]["id"]

        # 2) Aggregated shortage.
        s, short = get(self.base, "/shortage")
        self.assertEqual(s, 200)
        self.assertEqual(short["total_gap"], 4)

        # 3) Dry-run preview needs no request id and returns the optimum.
        s, preview = post(self.base, "/print-plan", {"layouts": self._layouts()})
        self.assertEqual(s, 200, preview)
        self.assertEqual(preview["status"], "plan")
        self.assertEqual(preview["plan"]["count_vector"], [1, 1])
        self.assertEqual(preview["plan"]["total_cost"], 6)

        # 4) Open the real print order with the same caller layouts.
        s, opened = post(self.base, "/print-orders", {"layouts": self._layouts()}, "http-o1")
        self.assertEqual(s, 200, opened)
        self.assertEqual(opened["status"], "opened")
        oid = opened["order"]["id"]
        self.assertEqual(opened["order"]["plan"]["count_vector"], [1, 1])

        # 5) Accept every cell; the owl cell on sheet 2 is waste.
        s, order_body = get(self.base, f"/print-orders/{oid}")
        self.assertEqual(s, 200)
        reports = []
        for sheet in order_body["order"]["sheets"]:
            for cell in sheet["cells"]:
                verdict = ("waste" if sheet["sheet_no"] == 2 and cell["cell_no"] == 2
                           else "qualified")
                reports.append({"sheet_no": sheet["sheet_no"], "cell_no": cell["cell_no"],
                                 "verdict": verdict})
        s, acc = post(self.base, "/print-orders/accept",
                     {"order_id": oid, "reports": reports}, "http-a1")
        self.assertEqual(s, 200, acc)
        self.assertEqual((acc["qualified"], acc["waste"]), (4, 1))

        # 6) Deliver the later booking first (FIFO gate still passes).
        s, d2 = post(self.base, "/reservations/deliver",
                     {"reservation_id": r2id}, "http-d2")
        self.assertEqual(s, 200, d2)
        self.assertEqual(d2["status"], "delivered")
        ben_item = d2["delivery"]["package"][0]["item_ids"][0]

        s, d1 = post(self.base, "/reservations/deliver",
                     {"reservation_id": r1id}, "http-d1")
        self.assertEqual(s, 200, d1)
        ann_package = {line["work_id"]: line["item_ids"] for line in d1["delivery"]["package"]}
        ann_fox = ann_package[self.wid["fox"]]
        ann_bear = ann_package[self.wid["bear"]][0]
        self.assertEqual(len(ann_fox), 2)

        # 7) The existing exchange counter now lists the generated items as
        #    deposited stickers owned by the students.
        s, stickers = get(self.base, "/stickers")
        self.assertEqual(s, 200)
        by_id = {st["id"]: st for st in stickers["stickers"]}
        for item_id in [ben_item, ann_bear, *ann_fox]:
            self.assertIn(item_id, by_id)
            self.assertEqual(by_id[item_id]["counter"], "printshop-counter")
        self.assertEqual(by_id[ben_item]["owner"], "ben")
        self.assertEqual(by_id[ann_bear]["owner"], "ann")
        # Every item traces to a unique qualified cell via /items.
        s, item_view = get(self.base, f"/items/{ann_bear}")
        self.assertEqual(s, 200)
        self.assertEqual(item_view["item"]["order_id"], oid)
        self.assertIn("sheet_no", item_view["item"])
        self.assertIn("cell_no", item_view["item"])

        # 8) Existing pickup entry works unchanged for the printed set.
        s, claim = post(self.base, "/claims",
                        {"sticker_id": ann_bear, "student": "ann",
                         "counter": "printshop-counter"}, "http-claim")
        self.assertEqual(s, 200, claim)
        self.assertEqual(claim["status"], "claimed")
        s, stickers = get(self.base, "/stickers")
        self.assertEqual({st["id"]: st["status"] for st in stickers["stickers"]}[ann_bear],
                         "claimed")

        # 9) Existing exchange entry can register a remaining printed sticker.
        s, sess = post(self.base, "/sessions", {"name": "after-print-fair"}, "http-sess")
        self.assertEqual(s, 200, sess)
        session_id = sess["session"]["id"]
        s, entry = post(self.base, "/entries",
                        {"session_id": session_id, "student": "ann",
                         "sticker_id": ann_fox[0], "prefs": [self.wid["bear"]]},
                        "http-entry")
        self.assertEqual(s, 200, entry)
        self.assertEqual(entry["entry"]["status"], "active")

        # 10) Manual consignment registration of a print-shop id is refused.
        s, manual = post(self.base, "/stickers",
                         {"sticker_id": ann_fox[1], "work_id": self.wid["fox"],
                          "owner": "someone-else", "counter": "printshop-counter"},
                         "http-manual")
        self.assertEqual(s, 409)
        self.assertEqual(manual["error"], "printshop_item_managed")

        # 11) Request-id conventions over HTTP: missing id -> 400; same id
        #     same content -> original answer with replayed; same id different
        #     content -> 409.
        s, no_rid = post(self.base, "/reservations",
                         {"student": "x", "items": {self.wid["fox"]: 1}})
        self.assertEqual(s, 400)
        self.assertEqual(no_rid["error"], "bad_request")
        s, replay = post(self.base, "/print-orders", {"layouts": self._layouts()}, "http-o1")
        self.assertEqual(s, 200, replay)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["order"]["id"], oid)
        s, conflict = post(self.base, "/reservations",
                           {"student": "intruder", "items": {self.wid["fox"]: 1}}, "http-r1")
        self.assertEqual(s, 409)
        self.assertEqual(conflict["error"], "request_id_conflict")

        # 12) Combined snapshot exposes the print-shop state.
        s, snap = get(self.base, "/printshop/snapshot")
        self.assertEqual(s, 200)
        self.assertEqual(len(snap["reservations"]), 2)
        self.assertEqual(len(snap["orders"]), 1)
        self.assertEqual(len(snap["deliveries"]), 2)

    def test_infeasible_preview_reports_missing_without_order(self):
        post(self.base, "/reservations",
             {"student": "ann", "items": {self.wid["fox"]: 1, self.wid["panda"]: 1}},
             "r-miss")
        s, preview = post(self.base, "/print-plan", {"layouts": [
            {"layout_no": 1, "cells": [self.wid["fox"]], "setup_fee": 0, "sheet_cost": 1}
        ]})
        self.assertEqual(s, 200)
        self.assertFalse(preview["plan"]["feasible"])
        self.assertEqual(preview["plan"]["missing"], [self.wid["panda"]])
        # The create call is a hard failure and opens no order.
        s, err = post(self.base, "/print-orders", {"layouts": [
            {"layout_no": 1, "cells": [self.wid["fox"]], "setup_fee": 0, "sheet_cost": 1}
        ]}, "o-miss")
        self.assertEqual(s, 409)
        self.assertEqual(err["error"], "uncoverable_shortage")
        self.assertEqual(err["missing"], [self.wid["panda"]])
        s, orders = get(self.base, "/print-orders")
        self.assertEqual(orders["orders"], [])

    def test_concurrent_http_deliveries_settle_without_double_use(self):
        n = 12
        for i in range(n):
            s, body = post(self.base, "/reservations",
                           {"student": f"stu-{i}", "items": {self.wid["fox"]: 1}},
                           f"reg-{i}")
            self.assertEqual(s, 200, body)
        # 12 fox gap units; one 8-cell layout -> two sheets (16 cells).
        s, opened = post(self.base, "/print-orders", {"layouts": [
            {"layout_no": 1, "cells": [self.wid["fox"]] * 8, "setup_fee": 0, "sheet_cost": 1}
        ]}, "o-conc")
        self.assertEqual(s, 200, opened)
        oid = opened["order"]["id"]
        s, order_body = get(self.base, f"/print-orders/{oid}")
        reports = [
            {"sheet_no": sheet["sheet_no"], "cell_no": cell["cell_no"], "verdict": "qualified"}
            for sheet in order_body["order"]["sheets"] for cell in sheet["cells"]
        ]
        s, acc = post(self.base, "/print-orders/accept",
                     {"order_id": oid, "reports": reports}, "a-conc")
        self.assertEqual(s, 200, acc)
        self.assertEqual(acc["qualified"], 16)

        s, reservations = get(self.base, "/reservations")
        rids = [r["id"] for r in reservations["reservations"]]
        self.assertEqual(len(rids), n)

        def deliver(idx_rid):
            idx, rid = idx_rid
            status, body = post(self.base, "/reservations/deliver",
                                {"reservation_id": rid}, f"d-conc-{idx}")
            return status, body

        with ThreadPoolExecutor(max_workers=12) as pool:
            outcomes = list(pool.map(deliver, enumerate(rids)))
        self.assertTrue(all(status == 200 for status, _ in outcomes), outcomes)

        s, items = get(self.base, "/items")
        delivered = [it for it in items["items"] if it["status"] == "delivered"]
        self.assertEqual(len(delivered), n)
        self.assertEqual(len({it["id"] for it in delivered}), n)
        s, reservations = get(self.base, "/reservations")
        self.assertTrue(all(r["status"] == "delivered" for r in reservations["reservations"]))


class HttpRestartCase(unittest.TestCase):
    def test_server_restart_recovers_state_and_replays_answer(self):
        tmp = tempfile.mkdtemp(prefix="printshop-http-restart-")
        server = None
        thread = None
        try:
            factory = SealedWorkFactory("canvas-1")
            info = factory.make_many(["fox"])["fox"]
            server = build_combined_server(tmp, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host, port = server.server_address
            base = f"http://{host}:{port}"
            status, body = post(base, "/bundles", {"bundle": info["bundle"]}, "b")
            self.assertEqual(status, 200, body)
            status, reg = post(base, "/reservations",
                               {"student": "ann", "items": {info["work_id"]: 1}}, "r1")
            self.assertEqual(status, 200, reg)
            rid = reg["reservation"]["id"]
            status, opened = post(base, "/print-orders", {"layouts": [
                {"layout_no": 1, "cells": [info["work_id"]], "setup_fee": 0, "sheet_cost": 1}
            ]}, "o1")
            self.assertEqual(status, 200, opened)
            oid = opened["order"]["id"]
            status, acc = post(base, "/print-orders/accept", {"order_id": oid, "reports": [
                {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"}
            ]}, "a1")
            self.assertEqual(status, 200, acc)
            status, delivered = post(base, "/reservations/deliver",
                                     {"reservation_id": rid}, "d1")
            self.assertEqual(status, 200, delivered)
            original_delivery = delivered["delivery"]["id"]

            # Clean restart with the same data directory.
            server.shutdown()
            thread.join(timeout=5)
            if hasattr(server, "shuttle"):
                server.shuttle.close()
            server.printshop.close()
            server.service.close()
            server.server_close()
            server = None

            server = build_combined_server(tmp, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host, port = server.server_address
            base = f"http://{host}:{port}"

            status, reservations = get(base, "/reservations")
            self.assertEqual(status, 200)
            self.assertEqual(reservations["reservations"][0]["status"], "delivered")
            status, stickers = get(base, "/stickers")
            self.assertEqual(status, 200)
            self.assertEqual(len(stickers["stickers"]), 1)
            self.assertEqual(stickers["stickers"][0]["owner"], "ann")
            # Lost success answer is recoverable with the same request id.
            status, replay = post(base, "/reservations/deliver",
                                  {"reservation_id": rid}, "d1")
            self.assertEqual(status, 200, replay)
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["delivery"]["id"], original_delivery)
            # The existing claim entry still works after restart.
            item_id = stickers["stickers"][0]["id"]
            status, claim = post(base, "/claims",
                                 {"sticker_id": item_id, "student": "ann",
                                  "counter": "printshop-counter"}, "c1")
            self.assertEqual(status, 200, claim)
        finally:
            if server is not None:
                server.shutdown()
                if thread is not None:
                    thread.join(timeout=5)
                if hasattr(server, "shuttle"):
                    server.shuttle.close()
                server.printshop.close()
                server.service.close()
                server.server_close()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
