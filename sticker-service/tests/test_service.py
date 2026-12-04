"""End-to-end tests for the sticker service requirements.

Run with:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sticker import model
from sticker.compaction import adopt_snapshot, compact
from sticker.merge import merge_bundle, retry_quarantine
from sticker.replica import Replica


def fresh(name: str, threshold: int = 10_000) -> Replica:
    return Replica("canvas-1", name, compaction_threshold=threshold, now="t0")


def backdrop_face(r: Replica, geom="cat", color="red", source="bd-face"):
    return r.add_backdrop_part("face", geom, color, source)


def backdrop_body(r: Replica, geom="round", color="blue", source="bd-body"):
    return r.add_backdrop_part("body", geom, color, source)


class Base(unittest.TestCase):
    def assertStatus(self, result, status):
        self.assertEqual(result["status"], status, msg=json.dumps(result, ensure_ascii=False))

    def work(self, r: Replica, wid: str):
        return r.works[wid]


class TestDerivationAndChains(Base):
    def test_face_plus_body_makes_a_character_with_two_chains(self):
        r = fresh("A")
        f = backdrop_face(r)
        b = backdrop_body(r)
        res = r.drag(f, b)
        self.assertStatus(res, "accepted")
        d = res["derivation"]
        self.assertEqual(d["face"], f["part_id"])
        self.assertEqual(d["body"], b["part_id"])
        self.assertEqual(len(d["face_chain"]), 1)
        self.assertEqual(len(d["body_chain"]), 1)
        self.assertEqual(d["face_chain"][0]["kind"], "backdrop")
        self.assertEqual(r.work_status(res["work_id"]), "pending")

    def test_derived_part_extends_the_source_chain(self):
        r = fresh("A")
        f = backdrop_face(r)
        b = backdrop_body(r)
        first = r.drag(f, b)
        derived_body = model.derived_part("body", {"geom": "star", "color": "green"}, first["derivation"])
        r._learn_part(derived_body)
        second = r.drag(f, derived_body)
        self.assertStatus(second, "accepted")
        self.assertEqual(len(second["derivation"]["body_chain"]), 2)
        self.assertEqual(second["derivation"]["body_chain"][1]["kind"], "derive")
        self.assertEqual(second["derivation"]["body_chain"][1]["id"], first["derivation_id"])

    def test_same_shape_different_source_is_a_different_part(self):
        r = fresh("A")
        f1 = backdrop_face(r, source="bd-1")
        f2 = backdrop_face(r, source="bd-2")
        self.assertNotEqual(f1["part_id"], f2["part_id"])
        self.assertEqual(f1["shape"], f2["shape"])


class TestTwoTabletsOffline(Base):
    def test_same_offline_derivation_converges_on_one_pending_item(self):
        a = fresh("A")
        b = fresh("B")
        f = backdrop_face(a)
        body = backdrop_body(a)
        b._learn_part(f)
        b._learn_part(body)
        ra = a.drag(f, body)
        rb = b.drag(f, body)
        self.assertStatus(ra, "accepted")
        self.assertStatus(rb, "accepted")
        self.assertEqual(ra["derivation_id"], rb["derivation_id"])
        self.assertEqual(ra["work_id"], rb["work_id"])
        # merging each other's bundles does not create a second item
        a_report = merge_bundle(a, b.export_bundle())
        b_report = merge_bundle(b, a.export_bundle())
        self.assertEqual(a_report.counts(), {"duplicate": 1})
        self.assertEqual(b_report.counts(), {"duplicate": 1})
        self.assertEqual(len([w for w in a.works.values() if w["status"] == "pending"]), 1)

    def test_replaying_the_same_bundle_never_duplicates_pending_work(self):
        a = fresh("A")
        b = fresh("B")
        f = backdrop_face(a)
        body = backdrop_body(a)
        r = a.drag(f, body)
        bundle = a.export_bundle()
        first = merge_bundle(b, bundle)
        self.assertStatus(first.entries[0], "accepted")
        for _ in range(5):
            again = merge_bundle(b, bundle)
            self.assertEqual(again.counts(), {"duplicate": 1})
        self.assertEqual(len([w for w in b.works.values() if w["status"] == "pending"]), 1)

    def test_both_tablets_can_edit_and_swap_parts_offline(self):
        a = fresh("A")
        b = fresh("B")
        f = backdrop_face(a)
        body1 = backdrop_body(a, geom="round", source="bd-body")
        body2 = backdrop_body(a, geom="tall", source="bd-other")
        b._learn_part(f)
        b._learn_part(body1)
        b._learn_part(body2)
        ra = a.drag(f, body1)
        rb = b.drag(f, body2)  # swapped body, offline
        self.assertStatus(ra, "accepted")
        self.assertStatus(rb, "accepted")
        self.assertNotEqual(ra["work_id"], rb["work_id"])
        # A never had B's work, so each side simply accepts the other's one.
        # The second direction also replays the bundle it just received.
        report_a = merge_bundle(a, b.export_bundle())
        self.assertEqual(report_a.counts(), {"accepted": 1})
        report_b = merge_bundle(b, a.export_bundle())
        self.assertEqual(report_b.counts(), {"accepted": 1, "duplicate": 1})
        self.assertEqual(len(a.works), 2)
        self.assertEqual(len(b.works), 2)


class TestReturn(Base):
    def test_return_blocks_the_part_and_descendants_for_new_work(self):
        r = fresh("A")
        f = backdrop_face(r)
        body1 = backdrop_body(r, source="bd-1")
        body2 = backdrop_body(r, geom="tall", source="bd-2")
        first = r.drag(f, body1)
        derived_face = model.derived_part("face", {"geom": "cat", "color": "red"}, first["derivation"])
        r._learn_part(derived_face)
        r.issue_return(f, by="teacher", at="t-return")
        # direct reuse of the returned part (fresh body so this is a new work)
        self.assertStatus(r.drag(f, body2), "blocked")
        # inherited use through a derived part
        self.assertStatus(r.drag(derived_face, body1), "blocked")

    def test_same_geometry_and_colour_from_another_source_is_unaffected(self):
        r = fresh("A")
        f_old = backdrop_face(r, source="bd-old")
        f_new = backdrop_face(r, source="bd-new")
        body = backdrop_body(r)
        self.assertEqual(f_old["shape"], f_new["shape"])
        self.assertNotEqual(f_old["part_id"], f_new["part_id"])
        r.issue_return(f_old)
        self.assertStatus(r.drag(f_old, body), "blocked")
        self.assertStatus(r.drag(f_new, body), "accepted")

    def test_return_is_keyed_by_provenance_not_by_shape(self):
        a = fresh("A")
        b = fresh("B")
        f = backdrop_face(a)
        body = backdrop_body(a)
        b._learn_part(f)
        b._learn_part(body)
        a_work = a.drag(f, body)
        b_report = merge_bundle(b, a.export_bundle())
        self.assertStatus(b_report.entries[0], "accepted")
        ret = a.issue_return(f, by="teacher", at="t1")
        self.assertStatus(ret, "applied")
        b_after = merge_bundle(b, a.export_bundle())
        self.assertEqual(b_after.counts()["applied"], 1)
        self.assertEqual(b.work_status(a_work["work_id"]), "revision")


class TestOfflineReturnRevisions(Base):
    def test_offline_work_created_before_seeing_return_becomes_revision(self):
        a = fresh("A")
        b = fresh("B")
        f = backdrop_face(a)
        body = backdrop_body(a)
        b._learn_part(f)
        b._learn_part(body)
        # B draws offline while it has never seen the return
        r = b.drag(f, body)
        self.assertStatus(r, "accepted")
        # A (teacher side) returns the face
        a.issue_return(f, by="teacher", at="t1")
        # B reconnects and receives A's bundle
        report = merge_bundle(b, a.export_bundle())
        self.assertEqual(report.counts(), {"applied": 1})
        work = b.works[r["work_id"]]
        self.assertEqual(work["status"], "revision")
        self.assertTrue(work["both_chains_kept"])
        deriv = b.derivations[r["derivation_id"]]
        self.assertEqual(len(deriv["face_chain"]), 1)
        self.assertEqual(len(deriv["body_chain"]), 1)

    def test_offline_child_keeps_both_chains_through_revision(self):
        a = fresh("A")
        b = fresh("B")
        f = backdrop_face(a)
        body = backdrop_body(a)
        b._learn_part(f)
        b._learn_part(body)
        first_b = b.drag(f, body)
        derived = model.derived_part("body", {"geom": "star", "color": "green"}, first_b["derivation"])
        b._learn_part(derived)
        child = b.drag(f, derived)
        self.assertStatus(child, "accepted")
        a.issue_return(f, by="teacher", at="t1")
        merge_bundle(b, a.export_bundle())
        self.assertEqual(b.work_status(child["work_id"]), "revision")
        d = b.derivations[child["derivation_id"]]
        self.assertEqual(len(d["face_chain"]), 1)
        self.assertEqual(len(d["body_chain"]), 2, "the child must keep its two-link body chain")

    def test_revision_can_still_be_reviewed_but_not_sealed_until_replaced(self):
        r = fresh("A")
        f = backdrop_face(r)
        body = backdrop_body(r)
        res = r.drag(f, body)
        r.issue_return(f, by="teacher", at="t1")
        self.assertEqual(r.work_status(res["work_id"]), "revision")
        self.assertStatus(r.seal(res["work_id"]), "refused")

    def test_work_created_after_seeing_the_return_is_refused_not_revision(self):
        r = fresh("A")
        f = backdrop_face(r)
        body = backdrop_body(r)
        r.issue_return(f, by="teacher", at="t1")  # tablet now has the return
        self.assertStatus(r.drag(f, body), "blocked")


class TestSeals(Base):
    def test_sealed_work_keeps_old_parts_and_proof_after_return(self):
        r = fresh("A")
        f = backdrop_face(r)
        body = backdrop_body(r)
        res = r.drag(f, body)
        seal = r.seal(res["work_id"])
        self.assertStatus(seal, "sealed")
        proof = r.seals[res["work_id"]]["proof"]
        self.assertEqual(proof["face"], f["part_id"])
        self.assertEqual(proof["face_shape"], f["shape"])
        r.issue_return(f, by="teacher", at="t1")
        self.assertEqual(r.work_status(res["work_id"]), "sealed")
        self.assertEqual(r.seals[res["work_id"]]["seal_id"], seal["seal_id"])
        # the proof itself is unchanged
        self.assertEqual(r.seals[res["work_id"]]["proof"], proof)

    def test_sealed_work_cannot_be_used_to_evade_a_return(self):
        r = fresh("A")
        f = backdrop_face(r)
        body = backdrop_body(r)
        res = r.drag(f, body)
        r.seal(res["work_id"])
        r.issue_return(f, by="teacher", at="t1")
        reused_face = model.derived_part("face", {"geom": "cat", "color": "red"}, res["derivation"])
        r._learn_part(reused_face)
        other_body = backdrop_body(r, source="bd-other")
        self.assertStatus(r.drag(reused_face, other_body), "blocked")

    def test_a_tampered_proof_is_detected(self):
        r = fresh("A")
        f = backdrop_face(r)
        body = backdrop_body(r)
        res = r.drag(f, body)
        r.seal(res["work_id"])
        stored = r.seals[res["work_id"]]
        tampered = json.loads(json.dumps(stored))
        tampered["proof"]["face_shape"]["geom"] = "dog"
        self.assertIn("seal proof id does not match its content", "; ".join(model.check_seal(tampered)))
        self.assertIsNone(model.derivation_from_seal(tampered, r.canvas))


class TestCompaction(Base):
    def _build_server(self, n=12, threshold=10_000):
        s = fresh("S", threshold=threshold)
        f = backdrop_face(s, source="server-face")
        body = backdrop_body(s, source="server-body")
        works = [s.drag(f, body) for _ in range(n)]
        return s, f, body, works

    def test_compaction_only_runs_at_or_after_ten_thousand_drags(self):
        r = fresh("A", threshold=10_000)
        f = backdrop_face(r)
        body = backdrop_body(r)
        for _ in range(9_999):
            r.drag(f, body)
        self.assertEqual(compact(r)["status"], "skipped")
        r.drag(f, body)  # 10,000th drag (a duplicate is still a drag)
        result = compact(r)
        self.assertEqual(result["status"], "snapshotted")
        self.assertIn("snapshot_id", result)

    def test_new_tablet_gets_compressed_state_not_every_action(self):
        s, f, body, works = self._build_server(n=12)
        # seal one, then move the era forward with an unrelated return
        s.seal(works[0]["work_id"])
        other = backdrop_face(s, source="server-other")
        s.issue_return(other, by="teacher", at="t1")
        later = [s.drag(f, body) for _ in range(6)]
        snap = compact(s, force=True)["snapshot"]
        # raw action history is much larger than the retained view
        raw = json.dumps(s.log) + json.dumps(list(s.derivations.values()))
        self.assertLess(len(json.dumps(snap)), len(raw))
        self.assertGreater(len(snap["tombstones"]), 0, "settled intermediate derivations are compressed to ids")
        # a newly joining tablet adopts the compressed view
        n = Replica("canvas-1", "new", now="t0")
        report = adopt_snapshot(n, snap)
        self.assertStatus(report.entries[0], "applied")
        self.assertEqual(n.work_status(works[0]["work_id"]), "sealed")
        self.assertEqual(
            len(n.derivations),
            len(snap["derivations"]) + len(snap["seals"]),
            "does not receive all intermediate actions",
        )
        # every pending/revision work arrives with both chains
        for work in snap["works"]:
            if work["status"] in ("pending", "revision"):
                d = n.derivations[work["derivation_id"]]
                self.assertTrue(d["face_chain"])
                self.assertTrue(d["body_chain"])

    def test_snapshot_is_content_addressed_and_tampering_is_refused(self):
        s, f, body, works = self._build_server(n=12)
        snap = compact(s, force=True)["snapshot"]
        tampered = json.loads(json.dumps(snap))
        tampered["works"][0]["status"] = "sealed"
        report = adopt_snapshot(fresh("N"), tampered)
        self.assertStatus(report.entries[0], "refused")

    def test_sealed_work_survives_compaction_of_its_derivation(self):
        s, f, body, works = self._build_server(n=6)
        sealed_id = s.seal(works[0]["work_id"])["seal_id"]
        # era moves on; the sealed derivation becomes old material
        s.issue_return(backdrop_face(s, source="unrelated"), by="teacher", at="t1")
        for _ in range(4):
            s.drag(f, body)
        snap = compact(s, force=True, keep_epoch=s.epoch)["snapshot"]
        n = Replica("canvas-1", "N", now="t0")
        adopt_snapshot(n, snap)
        self.assertEqual(n.work_status(works[0]["work_id"]), "sealed")
        self.assertEqual(n.seals[works[0]["work_id"]]["seal_id"], sealed_id)
        # the proof still proves the exact old parts
        proof = n.seals[works[0]["work_id"]]["proof"]
        self.assertEqual(proof["face"], f["part_id"])
        self.assertEqual(proof["face_shape"], f["shape"])


class TestLateUnsyncedTablet(Base):
    def _compacted_receiver(self):
        """Server whose only old derivation was refused before compaction.

        The refused work is compressed to a tombstone, so a receiver keeps
        the part ids but not the derivation content.  That is the honest
        "unknown" case: the receiver has no way to reconstruct the shape.
        """
        s = fresh("S", threshold=2)
        f = backdrop_face(s, source="server-face")
        body = backdrop_body(s, source="server-body")
        s.issue_return(f, by="teacher", at="t1")
        blocked = s.drag(f, body)
        self.assertStatus(blocked, "blocked")
        for i in range(4):
            s.drag(backdrop_face(s, source=f"server-f{i}"), body)
        snapshot = compact(s, force=True)["snapshot"]
        n = Replica("canvas-1", "N", now="t0")
        adopt_snapshot(n, snapshot)
        self.assertNotIn(blocked["derivation_id"], n.derivations)
        self.assertIn(blocked["work_id"], n.rejected)
        return s, n, blocked

    def _late_tablet_with_child(self, face_source="server-face", body_source="server-body"):
        late = fresh("Late")
        lf = backdrop_face(late, source=face_source)
        lb = backdrop_body(late, source=body_source)
        w1 = late.drag(lf, lb)  # same work the server refused
        derived = model.derived_part("body", {"geom": "star", "color": "green"}, w1["derivation"])
        late._learn_part(derived)
        w2 = late.drag(lf, derived)
        self.assertStatus(w2, "accepted")
        return late, w1, w2

    def test_never_synced_tablet_with_pre_cut_work_is_asked_for_exact_proof(self):
        server, receiver, server_blocked = self._compacted_receiver()
        late, w1, w2 = self._late_tablet_with_child()
        self.assertEqual(w1["work_id"], server_blocked["work_id"], "the two tablets derived the same work")

        # First bundle: the exact old ancestor is compressed away, so the
        # receiver demands provenance and does not guess its shape.
        bare = model.make_bundle(
            "Late", "canvas-1", 0, late.action_seq, "t",
            parts=late.parts.values(), derivations=[w2["derivation"]],
        )
        report = merge_bundle(receiver, bare)
        self.assertEqual(report.counts(), {"waiting": 1})
        self.assertIn(w2["work_id"], receiver.quarantine)
        self.assertEqual(
            receiver.quarantine[w2["work_id"]]["missing_derivations"], [w1["derivation_id"]]
        )

        # Second bundle: the tablet attaches a self-contained exact proof.
        attested = late.build_attestation([w2["work_id"]])
        self.assertStatus(attested, "attested")
        with_proof = model.make_bundle(
            "Late", "canvas-1", 0, late.action_seq, "t",
            parts=late.parts.values(), derivations=[w2["derivation"]],
            attestations=[attested["attestation"]],
        )
        report2 = merge_bundle(receiver, with_proof)
        self.assertIn("applied", report2.counts())
        # the receiver knows the return the late tablet never saw, but the
        # work was drawn before that return: it is kept for revision, never
        # silently admitted and never dropped.
        self.assertEqual(receiver.work_status(w2["work_id"]), "revision")
        self.assertTrue(receiver.works[w2["work_id"]]["both_chains_kept"])
        d = receiver.derivations[w2["derivation_id"]]
        self.assertEqual(len(d["body_chain"]), 2)
        self.assertEqual(d["body_chain"][1]["id"], w1["derivation_id"])

    def test_attestation_with_wrong_shape_is_refused_and_not_guessed(self):
        server, receiver, server_blocked = self._compacted_receiver()
        late, w1, w2 = self._late_tablet_with_child()
        att = late.build_attestation([w2["work_id"]])["attestation"]
        tampered = json.loads(json.dumps(att))
        # pretend the two-part closure is the only material, then corrupt a shape
        tampered["parts"][1]["shape"]["geom"] = "guessed"
        report = merge_bundle(
            receiver,
            model.make_bundle("Late2", "canvas-1", 0, 1, "t",
                              parts=late.parts.values(), derivations=[w2["derivation"]],
                              attestations=[tampered]),
        )
        self.assertEqual(report.counts(), {"refused": 1, "waiting": 1})
        self.assertNotIn(w2["work_id"], receiver.works, "nothing is admitted from an inexact proof")

    def test_exact_attestation_replay_is_idempotent(self):
        server, receiver, server_blocked = self._compacted_receiver()
        late, w1, w2 = self._late_tablet_with_child()
        att = late.build_attestation([w2["work_id"]])["attestation"]
        bundle = model.make_bundle("Late3", "canvas-1", 0, 1, "t",
                                   parts=late.parts.values(), derivations=[w2["derivation"]],
                                   attestations=[att])
        first = merge_bundle(receiver, bundle)
        self.assertIn("applied", first.counts())
        before = len(receiver.works)
        for _ in range(3):
            report = merge_bundle(receiver, bundle)
            self.assertEqual(set(report.counts()), {"duplicate"})
        self.assertEqual(len(receiver.works), before)

    def test_receiver_with_full_history_accepts_without_attestation(self):
        server = fresh("S")
        f = backdrop_face(server)
        body = backdrop_body(server)
        base = server.drag(f, body)
        late = fresh("Late4")
        merge_bundle(late, server.export_bundle())
        derived_body = model.derived_part("body", {"geom": "star", "color": "green"}, base["derivation"])
        late._learn_part(derived_body)
        w = late.drag(late.parts[f["part_id"]], derived_body)
        self.assertStatus(w, "accepted")
        report = merge_bundle(server, late.export_bundle())
        self.assertEqual(report.counts(), {"accepted": 1, "duplicate": 1})
        self.assertEqual(server.work_status(w["work_id"]), "pending")


class TestReportReruns(Base):
    """The three outcome classes the brief asks to be demonstrable."""

    def test_accept_reject_wait_can_all_be_reproduced(self):
        # accept
        r = fresh("A")
        f = backdrop_face(r)
        body1 = backdrop_body(r, source="bd-1")
        body2 = backdrop_body(r, geom="tall", source="bd-2")
        self.assertStatus(r.drag(f, body1), "accepted")

        # reject: the part was already returned when the work was drawn
        r.issue_return(f, by="teacher", at="t1")
        self.assertStatus(r.drag(f, body2), "blocked")
        # replaying that exact drag stays refused, never new pending work
        self.assertStatus(r.drag(f, body2), "duplicate")

        # wait -> accept: the missing ancestor arrives as exact material
        receiver = fresh("N")
        late = fresh("L")
        lf = backdrop_face(late, source="late-f")
        lb = backdrop_body(late, source="late-b")
        w1 = late.drag(lf, lb)
        derived = model.derived_part("body", {"geom": "star", "color": "g"}, w1["derivation"])
        late._learn_part(derived)
        w2 = late.drag(lf, derived)
        waiting = merge_bundle(
            receiver,
            model.make_bundle("L", "canvas-1", 0, 1, "t",
                              parts=late.parts.values(), derivations=[w2["derivation"]]),
        )
        self.assertStatus(waiting.entries[0], "waiting")
        retried = merge_bundle(
            receiver,
            model.make_bundle("L", "canvas-1", 0, 1, "t",
                              parts=late.parts.values(), derivations=late.derivations.values()),
        )
        self.assertTrue(any(e["status"] in ("accepted", "revision") for e in retried.entries))
        again = merge_bundle(
            receiver,
            model.make_bundle("L", "canvas-1", 0, 1, "t",
                              parts=late.parts.values(), derivations=late.derivations.values()),
        )
        self.assertEqual(set(again.counts()), {"duplicate"})

    def test_a_return_does_not_reject_a_pending_work_drawn_before_it(self):
        # An unreviewed work drawn in the era *before* the return must be
        # kept as a revision — never silently rejected, never dropped.
        r = fresh("A")
        f = backdrop_face(r)
        body = backdrop_body(r)
        work = r.drag(f, body)
        self.assertStatus(work, "accepted")
        r.issue_return(f, by="teacher", at="t1")
        self.assertEqual(r.work_status(work["work_id"]), "revision")

    def test_work_drawn_after_the_return_is_rejected(self):
        r = fresh("A")
        f = backdrop_face(r)
        body = backdrop_body(r)
        r.issue_return(f, by="teacher", at="t1")
        blocked = r.drag(f, body)
        self.assertStatus(blocked, "blocked")
        self.assertIn(blocked["work_id"], r.rejected)


if __name__ == "__main__":
    unittest.main()
