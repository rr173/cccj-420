"""Compaction by cut-off epoch, and receiving a compressed snapshot.

Trigger: ``drags >= replica.compaction_threshold`` (10,000 by default).
Compaction keeps a *state view*, not an action log:

* pending and revision works are retained in full, with both source chains
  and every ancestor their chains reach;
* sealed works are retained as a teacher seal; the seal's proof restates the
  exact parts, shapes and both chains, so the derivation itself can be
  compressed away and reconstructed by re-hashing the proof;
* returns are retained in full, so their part ids stay exact;
* every other derivation becomes a **tombstone** — id, work id, the two part
  ids — which is enough to recognise a replay as settled but never enough to
  fabricate a shape.

Everything a receiver does *not* get is either (a) provably settled by a
tombstone / seal proof / id list, or (b) material before the cut, for which
exact provenance must be supplied by the sender.  The receiver never reads
the local shape library to fill gaps.
"""

from __future__ import annotations

from typing import Any

from . import model
from .replica import Report, Replica, part_from_derivation


def should_compact(replica: Replica) -> bool:
    return replica.drags >= replica.compaction_threshold


def compact(
    replica: Replica,
    *,
    created_at: str | None = None,
    force: bool = False,
    keep_epoch: int | None = None,
) -> dict[str, Any]:
    """Build a snapshot and return it.

    Returns the snapshot, or ``{"status": "skipped"}`` below the threshold.
    ``force`` compacts even below the threshold so tests and demos can
    exercise the path cheaply.  The replica keeps its current view too: it
    may still owe exact proof for material it created before the cut.

    ``keep_epoch`` raises the cut for this compaction: derivations drawn in
    an era at or after it stay in full.
    """
    if not force and not should_compact(replica):
        return {"status": "skipped", "reason": f"{replica.drags} drags below threshold"}
    epoch = replica.epoch
    keep_from = max(replica.cut_epoch, keep_epoch or 0, replica.compacted_epoch)

    open_works = [w for w in replica.works.values() if w["status"] in ("pending", "revision")]
    # Sealed and refused works are both settled history.  Their checks are
    # exact (proof / part id), so they do not need the derivation in full.
    sealed_works = [w for w in replica.works.values() if w["status"] == "sealed"]
    settled_works = [
        w for w in replica.works.values() if w["status"] in ("sealed", "rejected")
    ]
    sealed_work_ids = {w["work_id"] for w in sealed_works}
    open_work_ids = {w["work_id"] for w in open_works}

    # Derivation records that must stay in full:
    #  * every open work's own derivation;
    #  * every ancestor reached through the parts those works use;
    #  * derivations from the current era, so a fresh receiver can replay.
    live: set[str] = {w["derivation_id"] for w in open_works}
    stack = list(live)
    while stack:
        did = stack.pop()
        derivation = replica.derivations.get(did)
        if derivation is None:
            continue
        for side in ("face", "body"):
            for link in derivation[f"{side}_chain"]:
                if link.get("kind") == "derive" and link["id"] not in live:
                    live.add(link["id"])
                    stack.append(link["id"])
    recent_ids = {
        did
        for did, derivation in replica.derivations.items()
        if keep_from > 0 and int(derivation.get("base_epoch") or 0) >= keep_from
    }
    live |= recent_ids

    # A refused work is settled by its part ids and the return; the full
    # derivation is not needed to keep blocking it.  Compress it away.
    for work in replica.works.values():
        if work["status"] == "rejected":
            live.discard(work["derivation_id"])
    # A returned *revision* is also settled once its era is known: the work
    # stays listed for the teacher, but the derivation is reconstructible
    # from the part ids already recorded in the return + tombstone.

    kept_derivations = [replica.derivations[d] for d in sorted(live) if d in replica.derivations]

    kept_part_ids: set[str] = set()
    for derivation in kept_derivations:
        kept_part_ids.add(derivation["face"])
        kept_part_ids.add(derivation["body"])
    for ret in replica.returns.values():
        kept_part_ids.add(ret["part"])
    for work in sealed_works:
        seal = replica.seals.get(work["work_id"])
        if seal is None:
            continue
        proof = seal["proof"]
        kept_part_ids.add(proof["face"])
        kept_part_ids.add(proof["body"])
    kept_parts = [replica.parts[p] for p in sorted(kept_part_ids) if p in replica.parts]

    # Sealed works: keep the proof, compress the derivation.  A proof that
    # does not re-derive its own ids is refused here rather than shipped.
    kept_seals: list[dict] = []
    for work in sealed_works:
        seal = replica.seals.get(work["work_id"])
        if seal is None:
            continue
        errors = model.check_seal(seal)
        if errors:
            raise ValueError(f"sealed work {work['work_id']} has an invalid proof: {'; '.join(errors)}")
        kept_seals.append(seal)

    tombstones: dict[str, dict] = {}
    for did, derivation in replica.derivations.items():
        if did in live:
            continue
        tombstones[did] = {
            "derivation_id": did,
            "work_id": derivation["work_id"],
            "face": derivation["face"],
            "body": derivation["body"],
        }

    rejected = {
        wid: item["reason"]
        for wid, item in replica.rejected.items()
        if wid not in open_work_ids and wid not in sealed_work_ids
    }
    quarantine = [
        {
            "work_id": item["work_id"],
            "derivation_id": item["derivation_id"],
            "reason": item["reason"],
            "missing_derivations": item["missing_derivations"],
        }
        for item in replica.quarantine.values()
    ]
    kept_works = [replica.works[w["work_id"]] for w in open_works + settled_works]

    known = {
        "derivation": sorted(set(replica.derivations) | set(tombstones)),
        "work": sorted(set(replica.works) | set(replica.rejected)),
        "part": sorted(set(replica.parts)),
        "seal": sorted(set(replica.known["seal"])),
        "return": sorted(set(replica.known["return"])),
    }

    snapshot = model.make_snapshot(
        replica.canvas,
        epoch,
        {"retained_epoch": keep_from, "snapshot_epoch": epoch},
        kept_parts,
        kept_derivations,
        kept_seals,
        replica.returns.values(),
        kept_works,
        quarantine,
        rejected,
        tombstones,
        known,
        created_at or replica.stamp(),
    )

    replica.snapshot = snapshot
    replica.tombstones = dict(tombstones)
    replica.compacted_epoch = epoch
    replica.cut_epoch = epoch + 1
    return {"status": "snapshotted", "snapshot": snapshot, "snapshot_id": snapshot["snapshot_id"]}


def export_snapshot(replica: Replica) -> dict | None:
    return getattr(replica, "snapshot", None)


# ---------------------------------------------------------------------------
# Receiving a snapshot
# ---------------------------------------------------------------------------

def adopt_snapshot(replica: Replica, snapshot: Any) -> Report:
    """Start from a compressed state (e.g. a newly joined tablet).

    Sealed works are reconstructed only by re-hashing their proofs.  If any
    proof does not reproduce its own derivation ids, the whole snapshot is
    refused: a partially-adopted compressed view is worse than none, because
    later code would be tempted to guess the missing half.
    """
    report = Report()
    if not isinstance(snapshot, dict):
        report.add("snapshot", "?", "refused", "snapshot is not an object")
        return report
    sid = snapshot.get("snapshot_id", "?")
    errors = model.check_snapshot(snapshot)
    if errors:
        report.add("snapshot", sid, "refused", "; ".join(errors))
        return report
    if snapshot.get("canvas") != replica.canvas:
        report.add("snapshot", sid, "refused", "snapshot is for another canvas")
        return report
    if snapshot.get("epoch", 0) < replica.epoch:
        report.add(
            "snapshot",
            sid,
            "refused",
            "snapshot is older than local returns; adopting it would lose cuts",
        )
        return report

    for part in snapshot["parts"]:
        errs = model.check_part(part)
        if errs:
            report.add("snapshot", sid, "refused", f"bad part: {'; '.join(errs)}")
            return report
    for derivation in snapshot["derivations"]:
        errs = model.check_derivation(derivation, replica.canvas)
        if errs:
            report.add("snapshot", sid, "refused", f"bad derivation: {'; '.join(errs)}")
            return report
    for seal in snapshot["seals"]:
        errs = model.check_seal(seal)
        if errs:
            report.add("snapshot", sid, "refused", f"bad seal: {'; '.join(errs)}")
            return report
        if model.derivation_from_seal(seal, replica.canvas) is None:
            report.add("snapshot", sid, "refused", f"seal {seal.get('seal_id')} does not reconstruct its derivation")
            return report
    for ret in snapshot["returns"]:
        errs = model.check_return(ret)
        if errs:
            report.add("snapshot", sid, "refused", f"bad return: {'; '.join(errs)}")
            return report
    for work in snapshot["works"]:
        if not isinstance(work, dict) or work.get("status") not in ("pending", "revision", "sealed"):
            report.add("snapshot", sid, "refused", "snapshot holds a work in an unknown state")
            return report

    replica.parts = {p["part_id"]: dict(p) for p in snapshot["parts"]}
    replica.derivations = {d["derivation_id"]: dict(d) for d in snapshot["derivations"]}
    replica.works = {w["work_id"]: dict(w) for w in snapshot["works"]}
    replica.seals = {s["work"]: dict(s) for s in snapshot["seals"]}
    replica.returns = {r["return_id"]: dict(r) for r in snapshot["returns"]}
    replica.rejected = {
        wid: {"work_id": wid, "reason": reason, "status": "rejected"}
        for wid, reason in snapshot["rejected"].items()
    }
    replica.tombstones = {did: dict(t) for did, t in snapshot["tombstones"].items()}
    replica.quarantine = {q["work_id"]: dict(q) for q in snapshot["quarantine"]}
    for field in ("derivation", "work", "part", "seal", "return"):
        replica.known[field] = set(snapshot["known"].get(field, []))

    # Seals are exact material: reconstruct their derivations and the parts
    # they name.  This is content-addressed verification, never shape guessing.
    for seal in snapshot["seals"]:
        derivation = model.derivation_from_seal(seal, replica.canvas)
        replica.derivations.setdefault(derivation["derivation_id"], derivation)
        for side in ("face", "body"):
            replica.parts.setdefault(derivation[side], part_from_derivation(derivation, side))

    replica.epoch = max(replica.epoch, snapshot["epoch"])
    replica.compacted_epoch = max(replica.compacted_epoch, snapshot["cutoff"].get("retained_epoch", 0))
    replica.cut_epoch = snapshot["epoch"]
    replica.cut_id = snapshot["snapshot_id"]
    replica.snapshot = dict(snapshot)
    report.add(
        "snapshot",
        sid,
        "applied",
        f"epoch={snapshot['epoch']}, works={len(replica.works)}, tombstoned={len(replica.tombstones)}",
    )
    return report
