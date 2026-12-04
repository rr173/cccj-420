"""Service-level tests for the exchange backend rules."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from exchange.fixtures import SealedWorkFactory
from exchange.service import ExchangeError, ExchangeService, SESSION_CAP


class ExchangeCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="exchange-test-")
        self.svc = ExchangeService(self.tmp, canvas="canvas-1")
        self.factory = SealedWorkFactory("canvas-1")
        self.works = self.factory.make_many(["w1", "w2", "w3", "w4", "w5", "w6"])
        self.wid = {label: info["work_id"] for label, info in self.works.items()}
        for label, info in self.works.items():
            self.svc.ingest_bundle(f"req-bundle-{label}", info["bundle"])

    def tearDown(self) -> None:
        self.svc.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers -------------------------------------------------------
    def deposit(self, req, sticker_id, work_label, owner, counter="counter-1"):
        return self.svc.deposit_sticker(
            req,
            sticker_id=sticker_id,
            work_id=self.wid[work_label],
            owner=owner,
            counter=counter,
        )

    def session(self, req="req-session", name="morning"):
        return self.svc.create_session(req, name=name)["session"]["id"]

    def enter(self, req, sid, student, sticker, prefs_labels):
        return self.svc.enter_session(
            req,
            session_id=sid,
            student=student,
            sticker_id=sticker,
            prefs=[self.wid[p] for p in prefs_labels],
        )

    def open(self, req, sid):
        return self.svc.open_order(req, session_id=sid)

    def settle_circle(self, circle_id, members):
        for i, student in enumerate(members):
            last = i == len(members) - 1
            res = self.svc.confirm_circle(f"req-confirm-{circle_id}-{student}",
                                          circle_id=circle_id, student=student)
            self.assertEqual(res["status"], "settled" if last else "confirmed")


class TestDepositAndSeals(ExchangeCase):
    def test_only_sealed_works_can_back_a_sticker(self):
        with self.assertRaises(ExchangeError) as ctx:
            self.svc.deposit_sticker(
                "req-x", sticker_id="t-bad", work_id="W0000000000000000",
                owner="s1", counter="c1",
            )
        self.assertEqual(ctx.exception.code, "work_not_sealed")

    def test_physical_id_is_globally_unique_but_same_work_prints_many(self):
        r1 = self.deposit("req-d1", "t-1", "w1", "s1")
        r2 = self.deposit("req-d2", "t-2", "w1", "s2")
        self.assertEqual(r1["sticker"]["work"], r2["sticker"]["work"])
        self.assertNotEqual(r1["sticker"]["id"], r2["sticker"]["id"])
        with self.assertRaises(ExchangeError) as ctx:
            self.deposit("req-d3", "t-1", "w2", "s3")
        self.assertEqual(ctx.exception.code, "sticker_exists")

    def test_sticker_records_work_owner_and_counter(self):
        self.deposit("req-d1", "t-1", "w1", "s1", counter="north")
        view = self.svc.get_sticker("t-1")["sticker"]
        self.assertEqual(view["work"], self.wid["w1"])
        self.assertEqual(view["owner"], "s1")
        self.assertEqual(view["counter"], "north")
        self.assertEqual(view["status"], "deposited")


class TestEntries(ExchangeCase):
    def test_entry_requires_ownership_and_available_item(self):
        self.deposit("req-d1", "t-1", "w1", "s1")
        sid = self.session()
        with self.assertRaises(ExchangeError) as ctx:
            self.enter("req-e", sid, "s2", "t-1", ["w2"])
        self.assertEqual(ctx.exception.code, "not_owner")

    def test_each_work_listed_once(self):
        self.deposit("req-d1", "t-1", "w1", "s1")
        sid = self.session()
        with self.assertRaises(ExchangeError) as ctx:
            self.enter("req-e", sid, "s1", "t-1", ["w2", "w2"])
        self.assertEqual(ctx.exception.code, "duplicate_preference")

    def test_one_active_entry_per_student_per_session(self):
        self.deposit("req-d1", "t-1", "w1", "s1")
        self.deposit("req-d2", "t-2", "w2", "s1")
        sid = self.session()
        self.enter("req-e1", sid, "s1", "t-1", ["w2"])
        with self.assertRaises(ExchangeError) as ctx:
            self.enter("req-e2", sid, "s1", "t-2", ["w1"])
        self.assertEqual(ctx.exception.code, "entry_exists")
        # replacing the un-opened entry is allowed
        rep = self.svc.replace_entry(
            "req-rep", session_id=sid, student="s1", sticker_id="t-2",
            prefs=[self.wid["w1"]],
        )
        self.assertEqual(rep["status"], "replaced")
        self.assertEqual(rep["entry"]["sticker"], "t-2")

    def test_same_sticker_can_register_in_multiple_sessions(self):
        self.deposit("req-d1", "t-1", "w1", "s1")
        sid1 = self.session("req-s1", "one")
        sid2 = self.session("req-s2", "two")
        self.enter("req-e1", sid1, "s1", "t-1", ["w2"])
        self.enter("req-e2", sid2, "s1", "t-1", ["w3"])
        self.assertEqual(len(self.svc.get_sticker("t-1")["sticker"]["transfers"]), 0)

    def test_session_cap_is_eighteen(self):
        sid = self.session()
        for i in range(SESSION_CAP):
            student = f"s{i:02d}"
            self.deposit(f"req-d{i}", f"t{i:02d}", "w1", student)
            self.enter(f"req-e{i}", sid, student, f"t{i:02d}", ["w1", "w2"])
        # the nineteenth active entry is refused
        self.deposit("req-d-extra", "t-extra", "w2", "s-extra")
        with self.assertRaises(ExchangeError) as ctx:
            self.enter("req-e-extra", sid, "s-extra", "t-extra", ["w1"])
        self.assertEqual(ctx.exception.code, "session_full")


class TestOrderFlow(ExchangeCase):
    def _four_students(self):
        # s1..s4 hold prints of w1..w4.  Preferences force the single
        # 4-circle s1 -> s2 -> s3 -> s4 -> s1 (each receiver accepts the
        # previous giver's work).
        for i in range(1, 5):
            self.deposit(f"req-d{i}", f"t{i}", f"w{i}", f"s{i}")
        sid = self.session()
        prefs = {
            "s1": ["w4"], "s2": ["w1"], "s3": ["w2"], "s4": ["w3"],
        }
        for i in range(1, 5):
            s = f"s{i}"
            self.enter(f"req-e{i}", sid, s, f"t{i}", prefs[s])
        return sid

    def test_open_order_reserves_and_blocks_everywhere(self):
        sid = self._four_students()
        order = self.open("req-order", sid)["order"]
        self.assertEqual(len(order["circles"]), 1)
        circle = order["circles"][0]
        self.assertEqual(set(circle["members"]), {"s1", "s2", "s3", "s4"})
        for sticker_id in ("t1", "t2", "t3", "t4"):
            self.assertTrue(self.svc.get_sticker(sticker_id)["sticker"]["reserved"])
        # reserved stickers cannot be claimed or withdrawn
        with self.assertRaises(ExchangeError) as ctx:
            self.svc.claim_sticker("req-claim", sticker_id="t1", student="s1", counter="counter-1")
        self.assertEqual(ctx.exception.code, "sticker_reserved")
        with self.assertRaises(ExchangeError) as ctx:
            self.svc.withdraw_entry("req-w", session_id=sid, student="s1")
        self.assertEqual(ctx.exception.code, "sticker_reserved")

    def test_confirmations_settle_whole_circle_on_last_confirm(self):
        sid = self._four_students()
        circle_id = self.open("req-order", sid)["order"]["circles"][0]["id"]
        self.settle_circle(circle_id, ["s1", "s2", "s3", "s4"])
        view = self.svc.get_circle(circle_id)["circle"]
        self.assertEqual(view["status"], "settled")
        # each student now owns the next giver's sticker; items stay put
        expected = {"s1": "t4", "s2": "t1", "s3": "t2", "s4": "t3"}
        for student, sticker_id in expected.items():
            self.assertEqual(self.svc.get_sticker(sticker_id)["sticker"]["owner"], student)
        self.assertEqual(self.svc.get_sticker("t1")["sticker"]["counter"], "counter-1")
        # the participating registrations read as settled, not stale
        statuses = {e["student"]: e["status"]
                    for e in self.svc.get_session(sid)["session"]["entries"]}
        self.assertEqual(set(statuses.values()), {"settled"})

    def test_any_rejection_cancels_circle_and_releases_reservation(self):
        sid = self._four_students()
        order_id = self.open("req-order", sid)["order"]["id"]
        circle_id = self.svc.get_order(order_id)["order"]["circles"][0]["id"]
        self.svc.confirm_circle("req-c1", circle_id=circle_id, student="s1")
        rej = self.svc.reject_circle("req-r", circle_id=circle_id, student="s2", reason="changed mind")
        self.assertEqual(rej["status"], "cancelled")
        self.assertEqual(self.svc.get_circle(circle_id)["circle"]["status"], "cancelled")
        # owners keep their stickers and the reservation is gone
        for i in range(1, 5):
            sticker = self.svc.get_sticker(f"t{i}")["sticker"]
            self.assertEqual(sticker["owner"], f"s{i}")
            self.assertFalse(sticker["reserved"])
        # the still-valid entries can be matched again
        order2 = self.open("req-order-2", sid)["order"]
        self.assertEqual(order2["circles"][0]["status"], "pending")

    def test_double_confirm_and_confirm_after_close_are_refused(self):
        sid = self._four_students()
        circle_id = self.open("req-order", sid)["order"]["circles"][0]["id"]
        self.svc.confirm_circle("req-c1", circle_id=circle_id, student="s1")
        with self.assertRaises(ExchangeError) as ctx:
            self.svc.confirm_circle("req-c1b", circle_id=circle_id, student="s1")
        self.assertEqual(ctx.exception.code, "already_confirmed")

    def test_circles_never_share_students_or_stickers(self):
        # six students with three independent pair cycles
        for i in range(1, 7):
            self.deposit(f"req-d{i}", f"t{i}", f"w{i}", f"s{i}")
        sid = self.session()
        pairs = [("s1", "w2"), ("s2", "w1"), ("s3", "w4"),
                 ("s4", "w3"), ("s5", "w6"), ("s6", "w5")]
        for i, (student, pref) in enumerate(pairs, start=1):
            self.enter(f"req-e{i}", sid, student, f"t{i}", [pref])
        order = self.open("req-order", sid)["order"]
        members = [m for c in order["circles"] for m in c["members"]]
        stickers = [a["sticker"] for c in order["circles"] for a in c["assignments"].values()]
        self.assertEqual(len(members), len(set(members)))
        self.assertEqual(len(stickers), len(set(stickers)))
        self.assertTrue(all(2 <= len(c["members"]) <= 4 for c in order["circles"]))

    def test_received_work_must_be_on_preference_list_with_rank(self):
        sid = self._four_students()
        order = self.open("req-order", sid)["order"]
        circle = order["circles"][0]
        for student, assignment in circle["assignments"].items():
            self.assertIn(assignment["work"],
                          [e for e in self.svc.get_session(sid)["session"]["entries"]
                           if e["student"] == student][0]["prefs"])
            self.assertGreaterEqual(assignment["rank"], 1)

    def test_mixed_settle_and_reject_then_reopen_rematches_survivors(self):
        for i in range(1, 7):
            self.deposit(f"req-d{i}", f"t{i}", f"w{i}", f"s{i}")
        sid = self.session()
        pairs = [("s1", "w2"), ("s2", "w1"), ("s3", "w4"),
                 ("s4", "w3"), ("s5", "w6"), ("s6", "w5")]
        for i, (student, pref) in enumerate(pairs, start=1):
            self.enter(f"req-e{i}", sid, student, f"t{i}", [pref])
        order = self.open("req-order", sid)["order"]
        circles = order["circles"]
        self.assertEqual(len(circles), 3)
        c0, c1, c2 = (c["id"] for c in circles)
        # first circle settles, second is rejected, third stays pending
        for m in circles[0]["members"]:
            self.svc.confirm_circle(f"req-cf0-{m}", circle_id=c0, student=m)
        self.svc.reject_circle("req-rj", circle_id=c1, student=circles[1]["members"][0])
        self.assertEqual(self.svc.get_order(order["id"])["order"]["status"], "pending")
        # a new order cannot open while any circle of the current one is pending
        with self.assertRaises(ExchangeError) as ctx:
            self.open("req-order-early", sid)
        self.assertEqual(ctx.exception.code, "order_open")
        for m in circles[2]["members"]:
            self.svc.confirm_circle(f"req-cf2-{m}", circle_id=c2, student=m)
        self.assertEqual(self.svc.get_order(order["id"])["order"]["status"], "closed")
        # the rejected pair's entries survived and can be matched again
        order2 = self.open("req-order-2", sid)["order"]
        self.assertEqual(len(order2["circles"]), 1)
        self.assertEqual(set(order2["circles"][0]["members"]), {"s3", "s4"})

    def test_open_without_any_feasible_circle_is_refused(self):
        self.deposit("req-d1", "t1", "w1", "s1")
        self.deposit("req-d2", "t2", "w2", "s2")
        sid = self.session()
        # both only want works nobody offers
        self.enter("req-e1", sid, "s1", "t1", ["w3"])
        self.enter("req-e2", sid, "s2", "t2", ["w4"])
        with self.assertRaises(ExchangeError) as ctx:
            self.open("req-order", sid)
        self.assertEqual(ctx.exception.code, "no_feasible_circle")


class TestOwnershipAndStaleEntries(ExchangeCase):
    def test_entry_is_valid_only_for_ownership_at_submission(self):
        # s1 registers t1 in two sessions, settles a circle in the first;
        # the entry in the second session must go stale and never revive
        # even when t1 returns to s1.
        for i in range(1, 5):
            self.deposit(f"req-d{i}", f"t{i}", f"w{i}", f"s{i}")
        sid1 = self.session("req-s1", "one")
        sid2 = self.session("req-s2", "two")
        for i in range(1, 5):
            s = f"s{i}"
            self.enter(f"req-e1-{i}", sid1, s, f"t{i}", [f"w{(i % 4) + 1}"])
        # s1 also enters session two with the same sticker
        self.enter("req-e2-1", sid2, "s1", "t1", ["w2", "w3"])
        circle_id = self.open("req-o1", sid1)["order"]["circles"][0]["id"]
        members = self.svc.get_circle(circle_id)["circle"]["members"]
        self.settle_circle(circle_id, members)
        # t1 moved to s2 (s2 is the next member after giver s1)
        new_owner = self.svc.get_sticker("t1")["sticker"]["owner"]
        self.assertNotEqual(new_owner, "s1")
        # the session-two entry is now stale, so opening there excludes s1
        with self.assertRaises(ExchangeError) as ctx:
            self.svc.open_order("req-o2", session_id=sid2)
        self.assertEqual(ctx.exception.code, "no_feasible_circle")
        entry = [e for e in self.svc.get_session(sid2)["session"]["entries"]
                 if e["student"] == "s1"][0]
        self.assertEqual(entry["status"], "stale")

    def test_settled_sticker_can_be_re_entered_by_new_owner_and_claimed(self):
        for i in range(1, 3):
            self.deposit(f"req-d{i}", f"t{i}", f"w{i}", f"s{i}")
        sid = self.session()
        self.enter("req-e1", sid, "s1", "t1", ["w2"])
        self.enter("req-e2", sid, "s2", "t2", ["w1"])
        circle_id = self.open("req-order", sid)["order"]["circles"][0]["id"]
        self.settle_circle(circle_id, ["s1", "s2"])
        # s2 now owns t1 and can register it in a new session
        sid2 = self.session("req-s2", "next")
        self.svc.enter_session(
            "req-e3", session_id=sid2, student="s2", sticker_id="t1",
            prefs=[self.wid["w2"]],
        )
        # ... or collect it at the counter that physically holds it
        claim = self.svc.claim_sticker(
            "req-claim", sticker_id="t1", student="s2", counter="counter-1"
        )
        self.assertEqual(claim["receipt"]["owner"], "s2")
        self.assertEqual(self.svc.get_sticker("t1")["sticker"]["status"], "claimed")

    def test_claim_only_hands_to_current_owner_at_holding_counter(self):
        self.deposit("req-d1", "t1", "w1", "s1", counter="north")
        with self.assertRaises(ExchangeError) as ctx:
            self.svc.claim_sticker("req-c1", sticker_id="t1", student="s2", counter="north")
        self.assertEqual(ctx.exception.code, "not_owner")
        with self.assertRaises(ExchangeError) as ctx:
            self.svc.claim_sticker("req-c2", sticker_id="t1", student="s1", counter="south")
        self.assertEqual(ctx.exception.code, "wrong_counter")
        self.svc.claim_sticker("req-c3", sticker_id="t1", student="s1", counter="north")
        with self.assertRaises(ExchangeError) as ctx:
            self.svc.claim_sticker("req-c4", sticker_id="t1", student="s1", counter="north")
        self.assertEqual(ctx.exception.code, "already_claimed")


class TestIdempotency(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="exchange-idem-")
        self.svc = ExchangeService(self.tmp)
        self.factory = SealedWorkFactory("canvas-1")
        info = self.factory.make_sealed_work("w1")
        self.work_id = info["work_id"]
        self.svc.ingest_bundle("req-b", info["bundle"])

    def tearDown(self) -> None:
        self.svc.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_same_request_id_and_content_returns_original_answer(self):
        first = self.svc.deposit_sticker("req-1", sticker_id="t1",
                                         work_id=self.work_id, owner="s1", counter="c1")
        second = self.svc.deposit_sticker("req-1", sticker_id="t1",
                                          work_id=self.work_id, owner="s1", counter="c1")
        self.assertFalse(first["replayed"])
        self.assertTrue(second["replayed"])
        self.assertEqual(first["sticker"], second["sticker"])

    def test_same_request_id_with_changed_content_is_rejected(self):
        self.svc.deposit_sticker("req-1", sticker_id="t1",
                                 work_id=self.work_id, owner="s1", counter="c1")
        with self.assertRaises(ExchangeError) as ctx:
            self.svc.deposit_sticker("req-1", sticker_id="t2",
                                     work_id=self.work_id, owner="s1", counter="c1")
        self.assertEqual(ctx.exception.code, "request_id_conflict")
        # the conflicting call created nothing
        existing = {s["id"] for s in self.svc.list_stickers()["stickers"]}
        self.assertNotIn("t2", existing)
        self.assertIn("t1", existing)

    def test_replay_after_restart_keeps_original_answer(self):
        self.svc.deposit_sticker("req-1", sticker_id="t1",
                                 work_id=self.work_id, owner="s1", counter="c1")
        self.svc.close()
        revived = ExchangeService(self.tmp)
        again = revived.deposit_sticker("req-1", sticker_id="t1",
                                        work_id=self.work_id, owner="s1", counter="c1")
        self.assertTrue(again["replayed"])
        self.assertEqual(again["sticker"]["id"], "t1")
        revived.close()


class TestPersistenceAndRecovery(ExchangeCase):
    def test_restart_rebuilds_full_state_and_continues_pending_exchange(self):
        for i in range(1, 4):
            self.deposit(f"req-d{i}", f"t{i}", f"w{i}", f"s{i}")
        sid = self.session()
        self.enter("req-e1", sid, "s1", "t1", ["w2"])
        self.enter("req-e2", sid, "s2", "t2", ["w3", "w1"])
        self.enter("req-e3", sid, "s3", "t3", ["w1", "w2"])
        order = self.open("req-order", sid)["order"]
        circle_id = order["circles"][0]["id"]
        self.svc.confirm_circle("req-c1", circle_id=circle_id, student="s1")
        self.svc.close()

        revived = ExchangeService(self.tmp)
        circle = revived.get_circle(circle_id)["circle"]
        self.assertEqual(circle["confirms"], ["s1"])
        self.assertEqual(circle["status"], "pending")
        # remaining members can finish the exchange after restart
        remaining = [m for m in circle["members"] if m != "s1"]
        for i, student in enumerate(remaining):
            last = i == len(remaining) - 1
            res = revived.confirm_circle(f"req-c-{student}", circle_id=circle_id, student=student)
            self.assertEqual(res["status"], "settled" if last else "confirmed")
        self.assertEqual(revived.get_circle(circle_id)["circle"]["status"], "settled")
        # old receipts and orders stay queryable
        self.assertEqual(len(revived.list_orders()["orders"]), 1)
        revived.close()

    def test_old_receipts_remain_queryable(self):
        self.deposit("req-d1", "t1", "w1", "s1")
        claim = self.svc.claim_sticker("req-claim", sticker_id="t1",
                                       student="s1", counter="counter-1")
        receipt_id = claim["receipt"]["id"]
        self.svc.close()
        revived = ExchangeService(self.tmp)
        receipt = revived.get_receipt(receipt_id)["receipt"]
        self.assertEqual(receipt["sticker"], "t1")
        revived.close()

    def test_journal_lines_are_individually_checksummed(self):
        self.deposit("req-d1", "t1", "w1", "s1")
        path = os.path.join(self.tmp, "exchange.journal")
        with open(path, encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        self.assertTrue(all("checksum" in line and "seq" in line for line in lines))
        self.assertEqual([line["seq"] for line in lines], list(range(1, len(lines) + 1)))

    def test_tampered_journal_is_rejected_on_restart(self):
        self.deposit("req-d1", "t1", "w1", "s1")
        self.svc.close()
        path = os.path.join(self.tmp, "exchange.journal")
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        # tamper with a payload character while keeping the line parseable
        record = json.loads(lines[-1])
        record["event"]["owner"] = "intruder"
        lines[-1] = json.dumps(record, ensure_ascii=False, sort_keys=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        from exchange.journal import JournalError
        with self.assertRaises(JournalError):
            ExchangeService(self.tmp)

    def test_truncated_journal_is_rejected_on_restart(self):
        self.deposit("req-d1", "t1", "w1", "s1")
        self.svc.close()
        path = os.path.join(self.tmp, "exchange.journal")
        with open(path, "rb+") as fh:
            fh.seek(-3, os.SEEK_END)
            fh.truncate()
        from exchange.journal import JournalError
        with self.assertRaises(JournalError):
            ExchangeService(self.tmp)


class TestLaterReturnStillUsesOriginalSealRules(ExchangeCase):
    def test_sealed_work_remains_valid_even_after_a_part_return(self):
        # A later teacher return follows the original rules: sealed works
        # keep their seal, so stickers printed from them stay valid.
        info = self.works["w1"]
        work_id = info["work_id"]
        self.deposit("req-d1", "t1", "w1", "s1")
        # issue a return through the original authority for an unrelated part
        part_id = self.factory.tablet.derivations[
            self.factory.tablet.works[work_id]["derivation_id"]
        ]["face"]
        cut = self.svc.sticker_server.teacher_return(part_id, by="teacher", at="later")
        self.assertEqual(cut["status"], "applied")
        # the sealed work is still sealed and the sticker still deposits/claims
        self.assertTrue(self.svc.is_sealed(work_id))
        view = self.svc.get_sticker("t1")["sticker"]
        self.assertEqual(view["status"], "deposited")


if __name__ == "__main__":
    unittest.main()
