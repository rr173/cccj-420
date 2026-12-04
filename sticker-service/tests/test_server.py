"""Server-level integration test: two tablets, teacher return, seals, compaction."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sticker import model
from sticker.compaction import compact
from sticker.merge import merge_bundle
from sticker.replica import Replica
from sticker.server import Server, new_tablet_from_snapshot


class TestServerFlow(unittest.TestCase):
    def setUp(self):
        self.server = Server("canvas-s", compaction_threshold=10_000, now="t0")
        self.a = Replica("canvas-s", "A", now="t0")
        self.b = Replica("canvas-s", "B", now="t0")
        face = self.a.add_backdrop_part("face", "cat", "red", "bd-face")
        body = self.a.add_backdrop_part("body", "round", "blue", "bd-body")
        for r in (self.b,):
            r._learn_part(face)
            r._learn_part(body)

    def test_offline_derivations_merge_and_teacher_cut_reaches_both(self):
        fa = self.a.parts[[p for p in self.a.parts if self.a.parts[p]["kind"] == "face"][0]]
        bo = self.a.parts[[p for p in self.a.parts if self.a.parts[p]["kind"] == "body"][0]]
        wa = self.a.drag(fa, bo, by="A")
        wb = self.b.drag(fa, bo, by="B")
        self.assertEqual(wa["work_id"], wb["work_id"])
        ra = self.server.ingest(self.a.export_bundle())
        rb = self.server.ingest(self.b.export_bundle())
        self.assertEqual(ra.counts(), {"accepted": 1})
        self.assertEqual(rb.counts(), {"duplicate": 1})
        self.assertEqual(self.server.state.work_status(wa["work_id"]), "pending")

        cut = self.server.teacher_return(fa["part_id"], by="teacher", at="t-cut")
        self.assertEqual(cut["status"], "applied")
        self.assertEqual(
            self.server.state.work_status(wa["work_id"]),
            "revision",
            "work drawn before the cut is listed for revision, not silently accepted",
        )
        broadcast = self.server.teacher_bundle()
        self.a_report = merge_bundle(self.a, broadcast)
        self.b_report = merge_bundle(self.b, broadcast)
        self.assertEqual(self.a.work_status(wa["work_id"]), "revision")
        self.assertEqual(self.b.work_status(wb["work_id"]), "revision")
        # both source chains survive the cut on both tablets
        for replica in (self.a, self.b):
            d = replica.derivations[wa["derivation_id"]]
            self.assertEqual(len(d["face_chain"]), 1)
            self.assertEqual(len(d["body_chain"]), 1)

    def test_stamping_then_cut_keeps_proof_and_blocks_future_reuse(self):
        fa = self.a.parts[[p for p in self.a.parts if self.a.parts[p]["kind"] == "face"][0]]
        bo = self.a.parts[[p for p in self.a.parts if self.a.parts[p]["kind"] == "body"][0]]
        work = self.a.drag(fa, bo, by="A")
        sealed = self.a.seal(work["work_id"], by="teacher")
        self.assertEqual(sealed["status"], "sealed")
        report = self.server.ingest(self.a.export_bundle())
        self.assertIn("sealed", report.counts())
        self.assertEqual(self.server.state.work_status(work["work_id"]), "sealed")
        self.server.teacher_return(fa["part_id"], by="teacher")
        # server reconciliation must not touch the sealed work
        self.assertEqual(self.server.state.work_status(work["work_id"]), "sealed")
        self.assertEqual(
            self.server.state.seals[work["work_id"]]["proof"]["face"], fa["part_id"]
        )
        # but the sealed work's part cannot be used for a new drawing
        reused = model.derived_part("face", {"geom": "cat", "color": "red"}, work["derivation"])
        self.server.state._learn_part(reused)
        other_body = self.server.state.add_backdrop_part("body", "tall", "grey", "bd-other")
        blocked = self.server.state.drag(reused, other_body, by="teacher")
        self.assertEqual(blocked["status"], "blocked")

    def test_new_tablet_from_snapshot_replays_open_work(self):
        fa = self.a.parts[[p for p in self.a.parts if self.a.parts[p]["kind"] == "face"][0]]
        bo = self.a.parts[[p for p in self.a.parts if self.a.parts[p]["kind"] == "body"][0]]
        for _ in range(5):
            self.server.ingest(self.a.export_bundle())
            self.server.state.drag(fa, bo)
        self.server.publish_snapshot(force=True)
        snap = self.server.snapshot()
        c = new_tablet_from_snapshot("canvas-s", snap, "C")
        self.assertGreaterEqual(len(c.works), 1)
        # C can draw from the restored material without any attestation
        face_part = c.parts[fa["part_id"]]
        body_part = c.parts[bo["part_id"]]
        res = c.drag(face_part, body_part)
        self.assertIn(res["status"], ("accepted", "duplicate"))
        # and a new tablet does not receive every historical derivation
        self.assertLessEqual(len(c.derivations), len(self.server.state.derivations))


if __name__ == "__main__":
    unittest.main()
