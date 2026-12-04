"""End-to-end HTTP tests for shuttle routes mounted in the combined
print-shop + exchange server, plus the standalone exchange+shuttle server:
routing, request-id conventions, the full clock/depart/sign/claim flow,
query endpoints, concurrent applications and restart recovery.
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
from shuttle.http import build_shuttle_server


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


class CombinedShuttleHttpCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="shuttle-http-")
        self.factory = SealedWorkFactory("canvas-1")
        self.work = self.factory.make_many(["fox"])["fox"]
        self.server = build_combined_server(self.tmp, host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.base = f"http://{host}:{port}"
        status, body = post(self.base, "/bundles", {"bundle": self.work["bundle"]}, "bundle-1")
        self.assertEqual(status, 200, body)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.shuttle.close()
        self.server.printshop.close()
        self.server.service.close()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def deposit(self, sid, counter="north", owner="ann", rid=None):
        status, body = post(self.base, "/stickers", {
            "sticker_id": sid, "work_id": self.work["work_id"],
            "owner": owner, "counter": counter,
        }, rid or f"dep-{sid}")
        self.assertEqual(status, 200, body)
        return body

    def register_network(self):
        for rid, tid, frm, to, dep, arr, cap in [
            ("rt1", "T1", "north", "central", 10, 20, 2),
            ("rt2", "T2", "central", "south", 20, 30, 2),
            ("rt3", "T3", "north", "south", 12, 40, 1),
        ]:
            status, body = post(self.base, "/shuttle/trips", {
                "trip_id": tid, "from_counter": frm, "to_counter": to,
                "depart_minute": dep, "arrive_minute": arr, "capacity": cap,
            }, rid)
            self.assertEqual(status, 200, body)

    def test_full_http_flow_queries_and_claim_at_target(self):
        self.deposit("STK-1")
        self.register_network()

        status, clock = get(self.base, "/shuttle/clock")
        self.assertEqual(status, 200)
        self.assertEqual(clock["minute"], 0)

        # Read-only route preview needs no request id.
        status, preview = post(self.base, "/shuttle/route-plan", {
            "sticker_id": "STK-1", "target_counter": "south", "latest_arrive_minute": 35,
        })
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview["route"]["trip_ids"], ["T1", "T2"])

        # Apply with a request id; the optimal route T1+T2 arrives at 30.
        status, applied = post(self.base, "/shuttle/transfers", {
            "sticker_id": "STK-1", "target_counter": "south",
            "latest_arrive_minute": 35,
        }, "x1")
        self.assertEqual(status, 200, applied)
        self.assertEqual(applied["status"], "accepted")
        self.assertEqual(applied["route"]["trip_ids"], ["T1", "T2"])
        tid = applied["transfer"]["id"]

        # Query endpoints.
        status, transfers = get(self.base, "/shuttle/transfers")
        self.assertEqual(status, 200)
        self.assertEqual(len(transfers["transfers"]), 1)
        status, transfer = get(self.base, f"/shuttle/transfers/{tid}")
        self.assertEqual(status, 200)
        self.assertEqual([l["trip_id"] for l in transfer["transfer"]["current_route"]],
                         ["T1", "T2"])
        status, trip = get(self.base, "/shuttle/trips/T1")
        self.assertEqual(status, 200)
        self.assertEqual(trip["trip"]["seat_counts"]["reserved"], 1)
        status, loc = get(self.base, "/shuttle/stickers/STK-1/location")
        self.assertEqual(status, 200)
        self.assertEqual(loc["transfer_id"], tid)
        self.assertEqual(loc["location"]["kind"], "counter")
        status, snap = get(self.base, "/shuttle/snapshot")
        self.assertEqual(status, 200)
        self.assertEqual(len(snap["trips"]), 3)
        self.assertEqual(snap["clock_minute"], 0)
        status, transit = get(self.base, "/shuttle/in-transit")
        self.assertEqual(transit["in_transit"], [])

        # The unchanged scan entry is blocked while the transfer is open.
        status, blocked = post(self.base, "/claims", {
            "sticker_id": "STK-1", "student": "ann", "counter": "north",
        }, "claim-blocked")
        self.assertEqual(status, 409)
        self.assertEqual(blocked["error"], "sticker_in_transfer")

        # Drive the choreography over HTTP.
        status, _ = post(self.base, "/shuttle/clock/advance", {"minute": 10}, "clk1")
        self.assertEqual(status, 200)
        status, dep1 = post(self.base, "/shuttle/trips/depart", {"trip_id": "T1"}, "d1")
        self.assertEqual(status, 200, dep1)
        self.assertEqual(dep1["loaded"], 1)

        status, early = post(self.base, "/shuttle/signoffs", {
            "trip_id": "T1", "sticker_id": "STK-1", "counter": "central",
        }, "s-early")
        self.assertEqual(status, 409)
        self.assertEqual(early["error"], "signoff_before_arrival")

        status, _ = post(self.base, "/shuttle/clock/advance", {"minute": 20}, "clk2")
        status, s1 = post(self.base, "/shuttle/signoffs", {
            "trip_id": "T1", "sticker_id": "STK-1", "counter": "central",
        }, "s1")
        self.assertEqual(status, 200, s1)
        self.assertEqual(s1["status"], "signed")

        # Same-minute connection departs after the intermediate sign-off.
        status, dep2 = post(self.base, "/shuttle/trips/depart", {"trip_id": "T2"}, "d2")
        self.assertEqual(status, 200, dep2)
        self.assertEqual(dep2["loaded"], 1)

        status, _ = post(self.base, "/shuttle/clock/advance", {"minute": 30}, "clk3")
        status, s2 = post(self.base, "/shuttle/signoffs", {
            "trip_id": "T2", "sticker_id": "STK-1", "counter": "south",
        }, "s2")
        self.assertEqual(status, 200, s2)
        self.assertEqual(s2["status"], "completed")

        status, loc = get(self.base, "/shuttle/stickers/STK-1/location")
        self.assertEqual(status, 200)
        self.assertIsNone(loc["transfer_id"])
        self.assertEqual(loc["location"], {"kind": "counter", "counter": "south"})
        status, trip2 = get(self.base, "/shuttle/trips/T2")
        self.assertEqual(trip2["trip"]["seat_counts"]["signed"], 1)
        self.assertEqual(trip2["trip"]["signoffs"][0]["counter"], "south")

        # The original scan entry now works at the target counter.
        status, claim = post(self.base, "/claims", {
            "sticker_id": "STK-1", "student": "ann", "counter": "south",
        }, "claim-ok")
        self.assertEqual(status, 200, claim)
        self.assertEqual(claim["status"], "claimed")

        # Request-id replay returns the original acceptance answer.
        status, replay = post(self.base, "/shuttle/transfers", {
            "sticker_id": "STK-1", "target_counter": "south",
            "latest_arrive_minute": 35,
        }, "x1")
        self.assertEqual(status, 200)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["transfer"]["id"], tid)

    def test_request_id_required_conflict_and_combined_health(self):
        self.deposit("STK-1")
        self.register_network()
        # Missing request id on a write -> 400.
        status, body = post(self.base, "/shuttle/trips", {
            "trip_id": "T9", "from_counter": "A", "to_counter": "B",
            "depart_minute": 0, "arrive_minute": 1, "capacity": 1,
        })
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "bad_request")
        # Same id + different content -> 409 conflict.
        post(self.base, "/shuttle/trips", {
            "trip_id": "T9", "from_counter": "A", "to_counter": "B",
            "depart_minute": 0, "arrive_minute": 1, "capacity": 1,
        }, "dup-id")
        status, conflict = post(self.base, "/shuttle/trips", {
            "trip_id": "T9", "from_counter": "A", "to_counter": "C",
            "depart_minute": 0, "arrive_minute": 2, "capacity": 1,
        }, "dup-id")
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"], "request_id_conflict")
        # Combined health advertises all three backends; printshop routes
        # still coexist on the same port.
        status, health = get(self.base, "/health")
        self.assertEqual(status, 200)
        self.assertIn("shuttle", health["backends"])
        status, ps_snap = get(self.base, "/printshop/snapshot")
        self.assertEqual(status, 200)
        self.assertEqual(ps_snap["reservations"], [])

    def test_concurrent_http_applies_capacity_one_settle_once(self):
        post(self.base, "/shuttle/trips", {
            "trip_id": "CAP", "from_counter": "north", "to_counter": "south",
            "depart_minute": 10, "arrive_minute": 20, "capacity": 1,
        }, "cap-trip")
        n = 8
        for i in range(n):
            self.deposit(f"STK-{i}", owner=f"stu-{i}", rid=f"dep-{i}")

        def apply(i):
            status, body = post(self.base, "/shuttle/transfers", {
                "sticker_id": f"STK-{i}", "target_counter": "south",
                "latest_arrive_minute": 30,
            }, f"conc-x-{i}")
            return status, body.get("status")

        with ThreadPoolExecutor(max_workers=n) as pool:
            outcomes = list(pool.map(apply, range(n)))
        self.assertTrue(all(status == 200 for status, _ in outcomes), outcomes)
        accepted = [i for i, st in outcomes if st == "accepted"]
        no_route = [i for i, st in outcomes if st == "no_route"]
        self.assertEqual(len(accepted), 1, outcomes)
        self.assertEqual(len(no_route), n - 1, outcomes)
        status, trip = get(self.base, "/shuttle/trips/CAP")
        self.assertEqual(trip["trip"]["seat_counts"]["reserved"], 1)


class ShuttleHttpRestartCase(unittest.TestCase):
    def test_http_server_restart_recovers_shuttle_and_replays_answer(self):
        tmp = tempfile.mkdtemp(prefix="shuttle-http-restart-")
        server = thread = None
        try:
            factory = SealedWorkFactory("canvas-1")
            work = factory.make_many(["fox"])["fox"]
            server = build_combined_server(tmp, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://{server.server_address[0]}:{server.server_address[1]}"
            status, body = post(base, "/bundles", {"bundle": work["bundle"]}, "b")
            self.assertEqual(status, 200, body)
            post(base, "/stickers", {
                "sticker_id": "STK-1", "work_id": work["work_id"],
                "owner": "ann", "counter": "north",
            }, "dep")
            for rid, tid, frm, to, dep, arr in [
                ("rt1", "T1", "north", "central", 10, 20),
                ("rt2", "T2", "central", "south", 20, 30),
            ]:
                post(base, "/shuttle/trips", {
                    "trip_id": tid, "from_counter": frm, "to_counter": to,
                    "depart_minute": dep, "arrive_minute": arr, "capacity": 2,
                }, rid)
            status, applied = post(base, "/shuttle/transfers", {
                "sticker_id": "STK-1", "target_counter": "south",
                "latest_arrive_minute": 40,
            }, "x1")
            self.assertEqual(status, 200, applied)
            tid = applied["transfer"]["id"]
            post(base, "/shuttle/clock/advance", {"minute": 10}, "c1")
            post(base, "/shuttle/trips/depart", {"trip_id": "T1"}, "d1")
            post(base, "/shuttle/clock/advance", {"minute": 20}, "c2")
            post(base, "/shuttle/signoffs", {
                "trip_id": "T1", "sticker_id": "STK-1", "counter": "central",
            }, "s1")

            # Restart the whole combined server on the same data directory.
            server.shutdown()
            thread.join(timeout=5)
            server.shuttle.close()
            server.printshop.close()
            server.service.close()
            server.server_close()
            server = None

            server = build_combined_server(tmp, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://{server.server_address[0]}:{server.server_address[1]}"

            status, clock = get(base, "/shuttle/clock")
            self.assertEqual(clock["minute"], 20)
            status, trip1 = get(base, "/shuttle/trips/T1")
            self.assertEqual(trip1["trip"]["status"], "departed")
            self.assertEqual(trip1["trip"]["seat_counts"]["signed"], 1)
            status, transfer = get(base, f"/shuttle/transfers/{tid}")
            self.assertEqual(transfer["transfer"]["status"], "active")
            self.assertEqual(transfer["transfer"]["location"]["counter"], "central")
            # Original answer recoverable.
            status, replay = post(base, "/shuttle/transfers", {
                "sticker_id": "STK-1", "target_counter": "south",
                "latest_arrive_minute": 40,
            }, "x1")
            self.assertEqual(status, 200)
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["transfer"]["id"], tid)
            # Continue and finish, then claim via the existing entry.
            post(base, "/shuttle/trips/depart", {"trip_id": "T2"}, "d2")
            post(base, "/shuttle/clock/advance", {"minute": 30}, "c3")
            status, done = post(base, "/shuttle/signoffs", {
                "trip_id": "T2", "sticker_id": "STK-1", "counter": "south",
            }, "s2")
            self.assertEqual(status, 200, done)
            self.assertEqual(done["status"], "completed")
            status, claim = post(base, "/claims", {
                "sticker_id": "STK-1", "student": "ann", "counter": "south",
            }, "claim")
            self.assertEqual(status, 200, msg=json.dumps(claim, ensure_ascii=False))
            self.assertEqual(claim["status"], "claimed")
        finally:
            if server is not None:
                server.shutdown()
                if thread is not None:
                    thread.join(timeout=5)
                server.shuttle.close()
                server.printshop.close()
                server.service.close()
                server.server_close()
            shutil.rmtree(tmp, ignore_errors=True)


class StandaloneShuttleHttpCase(unittest.TestCase):
    def test_shuttle_only_server_serves_exchange_and_shuttle_routes(self):
        tmp = tempfile.mkdtemp(prefix="shuttle-only-http-")
        server = thread = None
        try:
            factory = SealedWorkFactory("canvas-1")
            work = factory.make_many(["fox"])["fox"]
            server = build_shuttle_server(tmp, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://{server.server_address[0]}:{server.server_address[1]}"
            status, health = get(base, "/health")
            self.assertEqual(status, 200)
            self.assertEqual(health["canvas"], "canvas-1")
            post(base, "/bundles", {"bundle": work["bundle"]}, "b")
            post(base, "/stickers", {
                "sticker_id": "S1", "work_id": work["work_id"],
                "owner": "ann", "counter": "desk-a",
            }, "dep")
            post(base, "/shuttle/trips", {
                "trip_id": "T1", "from_counter": "desk-a", "to_counter": "desk-b",
                "depart_minute": 0, "arrive_minute": 5, "capacity": 1,
            }, "t1")
            status, applied = post(base, "/shuttle/transfers", {
                "sticker_id": "S1", "target_counter": "desk-b",
                "latest_arrive_minute": 5,
            }, "x1")
            self.assertEqual(status, 200, applied)
            self.assertEqual(applied["status"], "accepted")
            # Clock starts at 0 == registered depart minute.
            status, dep = post(base, "/shuttle/trips/depart", {"trip_id": "T1"}, "d1")
            self.assertEqual(status, 200, dep)
            post(base, "/shuttle/clock/advance", {"minute": 5}, "c1")
            status, sign = post(base, "/shuttle/signoffs", {
                "trip_id": "T1", "sticker_id": "S1", "counter": "desk-b",
            }, "s1")
            self.assertEqual(status, 200, sign)
            self.assertEqual(sign["status"], "completed")
            status, claim = post(base, "/claims", {
                "sticker_id": "S1", "student": "ann", "counter": "desk-b",
            }, "claim")
            self.assertEqual(status, 200, claim)
        finally:
            if server is not None:
                server.shutdown()
                if thread is not None:
                    thread.join(timeout=5)
                server.shuttle.close()
                server.service.close()
                server.server_close()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
