"""End-to-end HTTP tests: routing, idempotency, concurrency and restart."""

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

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from exchange.fixtures import SealedWorkFactory
from exchange.http import build_server


def post(url, payload, request_id=None):
    data = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if request_id is not None:
        headers["X-Request-Id"] = request_id
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def get(url):
    with urllib.request.urlopen(url) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class HttpCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="exchange-http-")
        self.factory = SealedWorkFactory("canvas-1")
        self.works = self.factory.make_many(["w1", "w2", "w3", "w4"])
        self.wid = {k: v["work_id"] for k, v in self.works.items()}
        self.server = build_server(self.tmp, host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.base = f"http://{host}:{port}"
        for label, info in self.works.items():
            post(f"{self.base}/bundles", {"bundle": info["bundle"]}, f"req-b-{label}")

    def tearDown(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.service.close()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _deposit(self, req, sticker, work_label, owner, counter="north"):
        return post(f"{self.base}/stickers", {
            "sticker_id": sticker, "work_id": self.wid[work_label],
            "owner": owner, "counter": counter,
        }, req)

    def test_health_and_deposit_flow(self):
        status, body = get(f"{self.base}/health")
        self.assertEqual(status, 200)
        status, body = self._deposit("req-d1", "t1", "w1", "s1")
        self.assertEqual(status, 200)
        self.assertEqual(body["sticker"]["id"], "t1")
        status, body = get(f"{self.base}/stickers/t1")
        self.assertEqual(body["sticker"]["owner"], "s1")

    def test_idempotent_retry_over_http_and_conflict(self):
        status, first = self._deposit("req-same", "t1", "w1", "s1")
        status, second = self._deposit("req-same", "t1", "w1", "s1")
        self.assertTrue(second["replayed"])
        self.assertEqual(first["sticker"], second["sticker"])
        status, conflict = self._deposit("req-same", "t2", "w1", "s1")
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"], "request_id_conflict")

    def test_missing_request_id_is_rejected(self):
        status, body = post(f"{self.base}/stickers", {
            "sticker_id": "t9", "work_id": self.wid["w1"],
            "owner": "s1", "counter": "north",
        })
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "bad_request")

    def test_full_swap_over_http(self):
        for i in range(1, 3):
            self._deposit(f"req-d{i}", f"t{i}", f"w{i}", f"s{i}")
        _, sess = post(f"{self.base}/sessions", {"name": "fair"}, "req-sess")
        sid = sess["session"]["id"]
        post(f"{self.base}/entries", {
            "session_id": sid, "student": "s1", "sticker_id": "t1",
            "prefs": [self.wid["w2"]],
        }, "req-e1")
        post(f"{self.base}/entries", {
            "session_id": sid, "student": "s2", "sticker_id": "t2",
            "prefs": [self.wid["w1"]],
        }, "req-e2")
        _, order = post(f"{self.base}/orders", {"session_id": sid}, "req-order")
        circle_id = order["order"]["circles"][0]["id"]
        _, c1 = post(f"{self.base}/circles/confirm",
                     {"circle_id": circle_id, "student": "s1"}, "req-c1")
        self.assertEqual(c1["status"], "confirmed")
        _, c2 = post(f"{self.base}/circles/confirm",
                     {"circle_id": circle_id, "student": "s2"}, "req-c2")
        self.assertEqual(c2["status"], "settled")
        _, circle = get(f"{self.base}/circles/{circle_id}")
        self.assertEqual(circle["circle"]["status"], "settled")
        # new owner scans out at the holding counter
        _, claim = post(f"{self.base}/claims", {
            "sticker_id": "t1", "student": "s2", "counter": "north",
        }, "req-claim")
        self.assertEqual(claim["receipt"]["owner"], "s2")
        _, receipts = get(f"{self.base}/receipts")
        self.assertEqual(len(receipts["receipts"]), 1)

    def test_concurrent_writes_serialize_and_preserve_every_request(self):
        # Many parallel deposits with distinct request ids must all land
        # exactly once; the service lock makes the outcome equivalent to
        # some serial order.
        errors = []

        def deposit(i):
            try:
                status, body = self._deposit(f"req-par-{i}", f"pt{i}", "w1", f"s{i}")
                if status != 200:
                    errors.append((i, status, body))
            except Exception as exc:  # pragma: no cover - failure reporting
                errors.append((i, "exception", str(exc)))

        threads = [threading.Thread(target=deposit, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        _, listing = get(f"{self.base}/stickers")
        ids = {s["id"] for s in listing["stickers"]}
        self.assertEqual({f"pt{i}" for i in range(20)} <= ids, True)

    def test_concurrent_confirmations_settle_exactly_once(self):
        for i in range(1, 3):
            self._deposit(f"req-d{i}", f"t{i}", f"w{i}", f"s{i}")
        _, sess = post(f"{self.base}/sessions", {"name": "race"}, "req-sess")
        sid = sess["session"]["id"]
        post(f"{self.base}/entries", {
            "session_id": sid, "student": "s1", "sticker_id": "t1",
            "prefs": [self.wid["w2"]],
        }, "req-e1")
        post(f"{self.base}/entries", {
            "session_id": sid, "student": "s2", "sticker_id": "t2",
            "prefs": [self.wid["w1"]],
        }, "req-e2")
        _, order = post(f"{self.base}/orders", {"session_id": sid}, "req-order")
        circle_id = order["order"]["circles"][0]["id"]
        results = []

        def confirm(student, req):
            results.append(post(f"{self.base}/circles/confirm",
                                {"circle_id": circle_id, "student": student}, req))

        t1 = threading.Thread(target=confirm, args=("s1", "req-cc1"))
        t2 = threading.Thread(target=confirm, args=("s2", "req-cc2"))
        t1.start(); t2.start(); t1.join(); t2.join()
        statuses = sorted(body["status"] for _, body in results)
        self.assertEqual(statuses, ["confirmed", "settled"])
        _, circle = get(f"{self.base}/circles/{circle_id}")
        self.assertEqual(circle["circle"]["status"], "settled")
        self.assertEqual(len(circle["circle"]["confirms"]), 2)

    def test_state_survives_server_restart(self):
        self._deposit("req-d1", "t1", "w1", "s1")
        _, sess = post(f"{self.base}/sessions", {"name": "restart"}, "req-sess")
        sid = sess["session"]["id"]
        post(f"{self.base}/entries", {
            "session_id": sid, "student": "s1", "sticker_id": "t1",
            "prefs": [self.wid["w2"], self.wid["w3"]],
        }, "req-e1")
        # restart a fresh server over the same journal directory
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.service.close()
        self.server.server_close()
        self.server = build_server(self.tmp, host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.base = f"http://{host}:{port}"
        _, snapshot = get(f"{self.base}/snapshot")
        self.assertEqual(snapshot["stickers"][0]["id"], "t1")
        self.assertEqual(snapshot["sessions"][0]["entries"][0]["status"], "active")
        # re-sending the original request returns the stored answer
        _, again = post(f"{self.base}/stickers", {
            "sticker_id": "t1", "work_id": self.wid["w1"],
            "owner": "s1", "counter": "north",
        }, "req-d1")
        self.assertTrue(again["replayed"])


if __name__ == "__main__":
    unittest.main()
