"""Runnable demo of every requirement, with re-runnable reports.

    python3 -m sticker.demo

Each scenario prints a deterministic report.  To reproduce any of the three
outcome classes (accept / reject / wait), run the same command; every id is
a content address, so the output is identical across runs and machines.
Use ``--seed`` to exercise a different part/backdrop arrangement; the
control flow and statuses stay the same.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from . import model
from .compaction import adopt_snapshot, compact
from .merge import merge_bundle, retry_quarantine
from .replica import Replica, part_from_derivation


def show(title: str, payload: Any) -> None:
    print(f"\n== {title} ==")
    print(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True))


def report(r, label: str) -> dict:
    return {
        "label": label,
        "counts": r.counts(),
        "entries": [
            {k: v for k, v in e.items() if k in ("kind", "status", "reason", "work_status")}
            for e in r.entries
        ],
    }


def scenario_derive(seed: int) -> None:
    a = Replica("canvas-demo", "tablet-A", now="t0")
    face = a.add_backdrop_part("face", f"cat-{seed}", "sunset", f"backdrop-face-{seed}")
    body = a.add_backdrop_part("body", f"round-{seed}", "sky", f"backdrop-body-{seed}")
    drag = a.drag(face, body, by="tablet-A")
    show("1. drag face + body -> independent character", {
        "status": drag["status"],
        "work": a.works[drag["work_id"]],
        "face_chain": drag["derivation"]["face_chain"],
        "body_chain": drag["derivation"]["body_chain"],
    })


def scenario_two_tablets(seed: int) -> None:
    a = Replica("canvas-demo", "tablet-A", now="t0")
    b = Replica("canvas-demo", "tablet-B", now="t0")
    f = a.add_backdrop_part("face", f"cat-{seed}", "sunset", f"backdrop-face-{seed}")
    body = a.add_backdrop_part("body", f"round-{seed}", "sky", f"backdrop-body-{seed}")
    b._learn_part(f)
    b._learn_part(body)
    offline_a = a.drag(f, body, by="tablet-A")
    offline_b = b.drag(f, body, by="tablet-B")
    merge_ab = merge_bundle(a, b.export_bundle())
    merge_ba = merge_bundle(b, a.export_bundle())
    derived = model.derived_part("face", f["shape"], offline_b["derivation"])
    b._learn_part(derived)
    child = b.drag(derived, body, by="tablet-B")
    merge_child = merge_bundle(a, b.export_bundle())
    show("2. two tablets offline -> one pending item, two chains kept", {
        "A_draw": offline_a["status"],
        "B_draw": offline_b["status"],
        "same_work_id": offline_a["work_id"] == offline_b["work_id"],
        "merge_A_from_B": report(merge_ab, "A<-B"),
        "merge_B_from_A": report(merge_ba, "B<-A"),
        "pending_works_on_A": len(a.pending_works()),
        "child_merge": report(merge_child, "A<-B(child)"),
        "child_chains": {
            "face_links": len(child["derivation"]["face_chain"]),
            "body_links": len(child["derivation"]["body_chain"]),
        },
    })


def scenario_return(seed: int) -> None:
    a = Replica("canvas-demo", "tablet-A", now="t0")
    f = a.add_backdrop_part("face", f"cat-{seed}", "sunset", f"backdrop-face-{seed}")
    body1 = a.add_backdrop_part("body", f"round-{seed}", "sky", f"backdrop-body-{seed}")
    body2 = a.add_backdrop_part("body", f"tall-{seed}", "mint", f"backdrop-body2-{seed}")
    sealed_work = a.drag(f, body1)
    seal = a.seal(sealed_work["work_id"], by="teacher")
    child_body = model.derived_part("body", {"geom": "star", "color": "gold"}, sealed_work["derivation"])
    a._learn_part(child_body)
    downstream = a.drag(f, child_body)
    returned = a.issue_return(f, by="teacher", at="t-return", material="photo")
    repeat = a.drag(f, body2)
    replacement = a.add_backdrop_part("face", f"cat-{seed}", "sunset", f"backdrop-face2-{seed}")
    new_ok = a.drag(replacement, body2)
    show("3. teacher returns one part; sealed work + replacement source", {
        "seal": {"status": seal["status"], "accepted_epoch": seal["accepted_epoch"]},
        "returned": {"status": returned["status"], "cut_epoch": returned["cut_epoch"]},
        "sealed_work_still": a.work_status(sealed_work["work_id"]),
        "sealed_proof_face": a.seals[sealed_work["work_id"]]["proof"]["face"],
        "downstream_work": a.work_status(downstream["work_id"]),
        "reuse_returned_part": repeat["status"],
        "same_shape_other_source": new_ok["status"],
        "same_shape_part_ids": [f["part_id"], replacement["part_id"]],
    })


def scenario_offline_revision(seed: int) -> None:
    a = Replica("canvas-demo", "tablet-A", now="t0")
    b = Replica("canvas-demo", "tablet-B", now="t0")
    f = a.add_backdrop_part("face", f"cat-{seed}", "sunset", f"backdrop-face-{seed}")
    body = a.add_backdrop_part("body", f"round-{seed}", "sky", f"backdrop-body-{seed}")
    b._learn_part(f)
    b._learn_part(body)
    offline = b.drag(f, body, by="tablet-B")
    derived_body = model.derived_part("body", {"geom": "star", "color": "gold"}, offline["derivation"])
    b._learn_part(derived_body)
    offline_child = b.drag(f, derived_body, by="tablet-B")
    a.issue_return(f, by="teacher", at="t-return")
    report_b = merge_bundle(b, a.export_bundle())
    show("4. offline work drawn before a return -> revision with both chains", {
        "merge": report(report_b, "B<-A"),
        "offline_draw": offline["status"],
        "offline_child": offline_child["status"],
        "child_after_merge": b.works[offline_child["work_id"]]["status"],
        "child_chains_kept": b.works[offline_child["work_id"]]["both_chains_kept"],
        "child_face_links": len(b.derivations[offline_child["derivation_id"]]["face_chain"]),
        "child_body_links": len(b.derivations[offline_child["derivation_id"]]["body_chain"]),
        "seal_revision_attempt": b.seal(offline_child["work_id"])["status"],
    })


def scenario_compaction(seed: int, threshold: int = 4) -> None:
    server = Replica("canvas-demo", "server", compaction_threshold=threshold, now="t0")
    f = server.add_backdrop_part("face", f"cat-{seed}", "sunset", f"backdrop-face-{seed}")
    body = server.add_backdrop_part("body", f"round-{seed}", "sky", f"backdrop-body-{seed}")
    old = server.drag(f, body)
    seal = server.seal(old["work_id"])
    server.issue_return(server.add_backdrop_part("face", "ornament", "slate", f"backdrop-orn-{seed}"), by="teacher")
    recent = []
    for i in range(threshold + 2):
        recent.append(server.drag(server.add_backdrop_part("face", f"face-{i}", "sand", f"bf-{i}"), body))
    snapshot = compact(server, keep_epoch=server.epoch)["snapshot"]
    newcomer = Replica("canvas-demo", "new-tablet", now="t0")
    adopt = adopt_snapshot(newcomer, snapshot)
    show("5. compaction after many drags -> compressed snapshot for a new tablet", {
        "drags": server.drags,
        "action_log_entries": len(server.log),
        "snapshot": {
            "epoch": snapshot["epoch"],
            "cut": snapshot["cutoff"],
            "derivations_kept": len(snapshot["derivations"]),
            "tombstoned": len(snapshot["tombstones"]),
            "works": len(snapshot["works"]),
            "bytes": len(json.dumps(snapshot)),
        },
        "adopt": report(adopt, "new<-snapshot"),
        "new_tablet_derivations": len(newcomer.derivations),
        "old_sealed_work": newcomer.work_status(old["work_id"]),
        "old_seal_still_exact": newcomer.seals[old["work_id"]]["seal_id"] == seal["seal_id"],
        "raw_history_bytes": len(json.dumps(server.log)),
    })
    return snapshot, old, f, body, recent


def scenario_late_tablet(seed: int) -> None:
    server = Replica("canvas-demo", "server", compaction_threshold=3, now="t0")
    sf = server.add_backdrop_part("face", f"cat-{seed}", "sunset", f"backdrop-face-{seed}")
    sb = server.add_backdrop_part("body", f"round-{seed}", "sky", f"backdrop-body-{seed}")
    server.issue_return(sf, by="teacher", at="t-return")
    refused = server.drag(sf, sb)  # refused locally, id remembered for good
    for i in range(3):
        server.drag(server.add_backdrop_part("face", f"f{i}", "sand", f"bf-{i}"), sb)
    snapshot = compact(server, force=True)["snapshot"]
    newcomer = Replica("canvas-demo", "new", now="t0")
    adopt_snapshot(newcomer, snapshot)

    late = Replica("canvas-demo", "never-synced", now="t0")
    lf = late.add_backdrop_part("face", f"cat-{seed}", "sunset", f"backdrop-face-{seed}")
    lb = late.add_backdrop_part("body", f"round-{seed}", "sky", f"backdrop-body-{seed}")
    old_work = late.drag(lf, lb, by="never-synced")
    child_body = model.derived_part("body", {"geom": "star", "color": "gold"}, old_work["derivation"])
    late._learn_part(child_body)
    child = late.drag(lf, child_body, by="never-synced")

    bare = model.make_bundle(
        "never-synced", "canvas-demo", 0, late.action_seq, "t",
        parts=late.parts.values(), derivations=[child["derivation"]],
    )
    wait_report = merge_bundle(newcomer, bare)
    proof = late.build_attestation([child["work_id"]])
    with_proof = model.make_bundle(
        "never-synced", "canvas-demo", 0, late.action_seq, "t",
        parts=late.parts.values(), derivations=[child["derivation"]],
        attestations=[proof["attestation"]],
    )
    # A tampered proof is refused, and nothing is guessed.  Use a fresh
    # receiver so this is visible without being masked by a prior merge.
    tampered = json.loads(json.dumps(proof["attestation"]))
    tampered["parts"][0]["shape"]["geom"] = "guessed"
    fresh_receiver = Replica("canvas-demo", "fresh", now="t0")
    adopt_snapshot(fresh_receiver, snapshot)
    bad = merge_bundle(
        fresh_receiver,
        model.make_bundle("bad", "canvas-demo", 0, 1, "t",
                          parts=late.parts.values(), derivations=[child["derivation"]],
                          attestations=[tampered]),
    )
    attested = merge_bundle(newcomer, with_proof)
    replay = merge_bundle(newcomer, with_proof)
    show("6. never-synced tablet, pre-cut work: wait -> exact proof", {
        "compact_works": len(snapshot["works"]),
        "new_tablet_knows_old_ancestor": server_did_keep(snapshot, old_work),
        "bare_bundle": report(wait_report, "wait"),
        "with_exact_proof": report(attested, "attest"),
        "child_after_attest": newcomer.work_status(child["work_id"]),
        "note": "receiver knows the return, but the work predates it -> kept as revision",
        "child_chains": len(newcomer.derivations[child["derivation_id"]]["body_chain"]),
        "tampered_proof": report(bad, "tamper"),
        "replay_after_attest": report(replay, "replay"),
    })


def server_did_keep(snapshot: dict, work: dict) -> bool:
    return work["derivation_id"] in {d["derivation_id"] for d in snapshot["derivations"]}


def scenario_outcomes(seed: int) -> None:
    r = Replica("canvas-demo", "tablet", now="t0")
    f = r.add_backdrop_part("face", f"cat-{seed}", "sunset", f"backdrop-face-{seed}")
    b1 = r.add_backdrop_part("body", f"round-{seed}", "sky", f"backdrop-body-{seed}")
    b2 = r.add_backdrop_part("body", f"tall-{seed}", "mint", f"backdrop-body2-{seed}")
    accept = r.drag(f, b1)
    r.issue_return(f, by="teacher")
    reject = r.drag(f, b2)
    reject_again = r.drag(f, b2)

    receiver = Replica("canvas-demo", "receiver", now="t0")
    late = Replica("canvas-demo", "late", now="t0")
    lf = late.add_backdrop_part("face", f"lf-{seed}", "rust", f"lb-f-{seed}")
    lb = late.add_backdrop_part("body", f"lb-{seed}", "grey", f"lb-b-{seed}")
    w1 = late.drag(lf, lb)
    nb = model.derived_part("body", {"geom": "leaf", "color": "green"}, w1["derivation"])
    late._learn_part(nb)
    w2 = late.drag(lf, nb)
    waiting = merge_bundle(
        receiver,
        model.make_bundle("late", "canvas-demo", 0, 1, "t",
                          parts=late.parts.values(), derivations=[w2["derivation"]]),
    )
    resolved = merge_bundle(
        receiver,
        model.make_bundle("late", "canvas-demo", 0, 1, "t",
                          parts=late.parts.values(), derivations=late.derivations.values()),
    )
    show("7. accept / reject / wait can each be re-run", {
        "accept": accept.status if hasattr(accept, "status") else accept["status"],
        "reject": reject["status"],
        "reject_replay": reject_again["status"],
        "wait": report(waiting, "wait"),
        "wait_resolved": report(resolved, "resolved"),
        "wait_resolved_status": receiver.work_status(w2["work_id"]),
    })


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--threshold", type=int, default=4)
    args = parser.parse_args()
    scenario_derive(args.seed)
    scenario_two_tablets(args.seed)
    scenario_return(args.seed)
    scenario_offline_revision(args.seed)
    scenario_compaction(args.seed, args.threshold)
    scenario_late_tablet(args.seed)
    scenario_outcomes(args.seed)


if __name__ == "__main__":
    main()
