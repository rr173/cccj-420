"""Merge paths: bundle in, return in, exact attestation in.

Every merge is idempotent.  The replica never consults its current shape
library to *fill in* missing ancestry, and never treats an unknown id as
valid.  It either proves the closure exactly or reports ``waiting``.
"""

from __future__ import annotations

from typing import Any, Mapping

from . import model
from .replica import Report, Replica, part_from_derivation


# ---------------------------------------------------------------------------
# Bundle merge
# ---------------------------------------------------------------------------

def merge_bundle(replica: Replica, bundle: Mapping[str, Any]) -> Report:
    """Import one tablet's bundle.  Order is fixed so replay is deterministic:

    1. validate the envelope and canvas;
    2. returns (so work cut off by this tablet's era is classified correctly);
    3. exact attestations — pre-cut-off material only;
    4. derivations, each classified locally (never from shapes);
    5. seals, only for a work whose proof still matches exactly.

    Repeating any of these steps never creates a second pending item; every
    record has a content address and a local status already held.
    """
    report = Report()
    if not isinstance(bundle, dict):
        report.add("bundle", "?", "refused", "bundle is not an object")
        return report
    if bundle.get("canvas") != replica.canvas:
        report.add("bundle", bundle.get("bundle_id", "?"), "refused", "bundle is for another canvas")
        return report
    if model.bundle_digest(bundle) != bundle.get("bundle_id"):
        report.add("bundle", bundle.get("bundle_id", "?"), "refused", "bundle id does not match its content")
        return report

    for ret in bundle.get("returns") or []:
        _merge_return(replica, ret, report)

    for att in bundle.get("attestations") or []:
        _merge_attestation(replica, att, report)

    for derivation in bundle.get("derivations") or []:
        _merge_derivation(replica, derivation, report)

    for seal in bundle.get("seals") or []:
        _merge_seal(replica, seal, report)

    return report


def _merge_return(replica: Replica, ret: Mapping[str, Any], report: Report) -> None:
    errors = model.check_return(ret)
    rid = ret.get("return_id", "?") if isinstance(ret, dict) else "?"
    if errors:
        report.add("return", rid, "refused", "; ".join(errors))
        return
    if rid in replica.returns:
        report.add("return", rid, "duplicate", "already known")
        return
    for other in replica.returns.values():
        if other["part"] == ret["part"] and other["cut_epoch"] == ret["cut_epoch"]:
            report.add("return", rid, "duplicate", "same part and era already returned")
            return
    replica.returns[rid] = dict(ret)
    replica.known["return"].add(rid)
    replica.epoch = max(replica.epoch, ret["cut_epoch"])
    replica._closure_cache.clear()
    changed = replica._reconcile_after_return()
    report.add(
        "return",
        rid,
        "applied",
        f"cut_epoch={ret['cut_epoch']}",
        reconciled=[c["work_id"] for c in changed],
    )


# ---------------------------------------------------------------------------
# Attestation merge
# ---------------------------------------------------------------------------

def _merge_attestation(
    replica: Replica,
    att: Mapping[str, Any],
    report: Report,
) -> bool:
    """Validate and absorb exact provenance for pre-cut-off material.

    Returns True when the material is complete and consistent.  A single
    inexact item fails the whole attestation — partial material is not
    merged, because a partially-merged closure would tempt later code to
    fill the gap from the current shape library.
    """
    aid = att.get("attestation_id", "?") if isinstance(att, dict) else "?"
    # Validate content before treating an id as "already merged": an id is a
    # content address, so a known id with different content is a collision,
    # not a duplicate.
    errors = model.check_attestation(att)
    if errors:
        report.add("attestation", aid, "refused", "; ".join(errors))
        return False
    if aid in replica.known_attestations:
        report.add("attestation", aid, "duplicate", "already merged")
        return True

    local_derivs = dict(replica.derivations)
    local_parts = dict(replica.parts)

    candidate_derivs: dict[str, dict] = {}
    for derivation in att["derivations"]:
        if not isinstance(derivation, dict):
            report.add("attestation", aid, "refused", "derivation entry is malformed")
            return False
        dev = model.check_derivation(derivation, replica.canvas)
        if dev:
            report.add(
                "attestation",
                aid,
                "refused",
                f"inexact derivation {derivation.get('derivation_id', '?')}: {'; '.join(dev)}",
            )
            return False
        did = derivation["derivation_id"]
        prior = candidate_derivs.get(did) or local_derivs.get(did)
        if prior is not None and _identity(prior) != _identity(derivation):
            report.add("attestation", aid, "refused", f"derivation {did} contradicts local history")
            return False
        candidate_derivs[did] = derivation

    candidate_parts: dict[str, dict] = {}
    for part in att["parts"]:
        if not isinstance(part, dict):
            report.add("attestation", aid, "refused", "part entry is malformed")
            return False
        errors = model.check_part(part)
        if errors:
            report.add(
                "attestation",
                aid,
                "refused",
                f"inexact part {part.get('part_id', '?')}: {'; '.join(errors)}",
            )
            return False
        pid = part["part_id"]
        prior = candidate_parts.get(pid) or local_parts.get(pid)
        if prior is not None and model.canonical(prior) != model.canonical(part):
            report.add("attestation", aid, "refused", f"part {pid} contradicts local history")
            return False
        candidate_parts[pid] = part

    for derivation in candidate_derivs.values():
        for side in ("face", "body"):
            pid = derivation[side]
            if pid not in candidate_parts:
                report.add(
                    "attestation",
                    aid,
                    "refused",
                    f"proof omits part {pid} referenced by {derivation['derivation_id']}",
                )
                return False
            reconstructed = part_from_derivation(derivation, side)
            if model.canonical(candidate_parts[pid]) != model.canonical(reconstructed):
                report.add(
                    "attestation",
                    aid,
                    "refused",
                    f"proof part {pid} disagrees with the shape/chain copied into the derivation",
                )
                return False
            for link in derivation[f"{side}_chain"]:
                if link.get("kind") == "derive" and link["id"] not in candidate_derivs and link["id"] not in local_derivs:
                    report.add(
                        "attestation",
                        aid,
                        "refused",
                        f"proof omits ancestor derivation {link['id']}",
                    )
                    return False

    closed = set(candidate_derivs) | set(local_derivs)
    for claim in att["claims"]:
        if claim not in closed:
            report.add("attestation", aid, "refused", f"proof does not contain claimed derivation {claim}")
            return False

    # Historical seals travel inside the proof.  Each must be exact and must
    # refer to a derivation this attestation proves.  They are applied only
    # when we have no newer local knowledge of that work; a locally known
    # return still wins, so an old seal cannot resurrect a returned part.
    seal_by_work: dict[str, dict] = {}
    for seal in att.get("seals", []):
        target = candidate_derivs.get(seal.get("derivation"))
        if target is None:
            report.add("attestation", aid, "refused", "attestation seal is for an unproven derivation")
            return False
        seal_errors = model.check_seal(seal, target)
        if seal_errors:
            report.add("attestation", aid, "refused", "; ".join(seal_errors))
            return False
        seal_by_work[target["work_id"]] = seal

    # Commit atomically: install every proven derivation and part first, so
    # the closure is complete before any work is classified.  Classifying a
    # child before its ancestor is installed would wrongly quarantine it.
    for part in candidate_parts.values():
        replica._learn_part(part)
    for derivation in candidate_derivs.values():
        if derivation["derivation_id"] in local_derivs:
            continue
        replica._learn_derivation_parts(derivation)
        replica.derivations[derivation["derivation_id"]] = dict(derivation)
        replica.known["derivation"].add(derivation["derivation_id"])
        replica.known["work"].add(derivation["work_id"])
    replica._closure_cache.clear()

    # Only the claimed works become canvas items; ancestors are material.
    for claim in att["claims"]:
        derivation = replica.derivations[claim]
        wid = derivation["work_id"]
        if replica.works.get(wid, {}).get("status") == "sealed":
            continue
        replica.quarantine.pop(wid, None)
        replica.rejected.pop(wid, None)
        outcome = replica._classify(derivation, derivation_view=replica.derivations, recheck=True)
        status = {"accepted": "pending", "revision": "revision"}.get(outcome["status"], "rejected")
        replica.works[wid] = {
            "work_id": wid,
            "derivation_id": claim,
            "status": status,
            "reason": outcome["reason"] or "exact provenance supplied by attestation",
            "base_epoch": derivation.get("base_epoch"),
            "created_by": derivation.get("by") or att.get("declared_by"),
            "both_chains_kept": True,
        }
        if status == "rejected":
            replica.rejected[wid] = {
                "work_id": wid,
                "derivation_id": claim,
                "reason": outcome["reason"],
                "status": "blocked",
            }
    for wid, seal in seal_by_work.items():
        work = replica.works.get(wid)
        if work is None:
            continue
        if work["status"] in ("sealed", "rejected"):
            continue
        replica.seals[wid] = dict(seal)
        replica.known["seal"].add(seal["seal_id"])
        work["status"] = "sealed"
        work["seal_id"] = seal["seal_id"]
        work["reason"] = "imported with exact historical proof"
    replica.known_attestations.add(aid)
    report.add(
        "attestation",
        aid,
        "applied",
        f"{len(candidate_derivs)} derivation(s), {len(candidate_parts)} part(s)",
    )
    return True


def _identity(derivation: Mapping[str, Any]) -> str:
    """Fields that define a derivation; provenance metadata is not identity."""
    return model.canonical(
        {
            k: derivation.get(k)
            for k in (
                "derivation_id",
                "work_id",
                "canvas",
                "face",
                "body",
                "face_shape",
                "body_shape",
                "face_chain",
                "body_chain",
            )
        }
    )


# ---------------------------------------------------------------------------
# Derivation / work merge
# ---------------------------------------------------------------------------

def _merge_derivation(replica: Replica, derivation: Mapping[str, Any], report: Report) -> None:
    did = derivation.get("derivation_id", "?") if isinstance(derivation, dict) else "?"
    wid = derivation.get("work_id", "?") if isinstance(derivation, dict) else "?"
    errors = model.check_derivation(derivation, replica.canvas)
    if errors:
        report.add("derivation", did, "refused", "; ".join(errors))
        return
    work = replica.works.get(wid)
    if work is not None:
        report.add("work", wid, "duplicate", f"already {work['status']}")
        return
    if wid in replica.rejected:
        report.add("work", wid, "duplicate", "already refused; replay ignored")
        return
    if did in replica.tombstones:
        report.add("work", wid, "duplicate", "derivation is in compacted history")
        return
    outcome = replica._classify(derivation)
    if outcome["status"] == "waiting":
        # A waiting stub is recorded for retry, not as a refusal.  A replay
        # of the same waiting bundle never creates a second entry.
        replica.quarantine[wid] = {
            "work_id": wid,
            "derivation_id": did,
            "reason": outcome["reason"],
            "missing_derivations": outcome.get("missing_derivations", []),
            "derivation": dict(derivation),
        }
        report.add(
            "work",
            wid,
            "waiting",
            outcome["reason"],
            missing=outcome.get("missing_derivations", []),
        )
        return
    if outcome["status"] == "refused":
        report.add("work", wid, "refused", outcome["reason"])
        return
    # A quarantined waiting stub, if any, is superseded by real material.
    replica.quarantine.pop(wid, None)
    replica._commit_derivation(derivation, outcome["status"], outcome["reason"])
    if outcome["status"] == "revision":
        report.add("work", wid, "revision", outcome["reason"], both_chains_kept=True)
    elif outcome["status"] == "blocked":
        report.add("work", wid, "blocked", outcome["reason"], both_chains_kept=False)
    else:
        report.add("work", wid, "accepted", "new work awaiting the teacher")


# ---------------------------------------------------------------------------
# Seal merge
# ---------------------------------------------------------------------------

def _merge_seal(replica: Replica, seal: Mapping[str, Any], report: Report) -> None:
    sid = seal.get("seal_id", "?") if isinstance(seal, dict) else "?"
    if sid in replica.known["seal"]:
        report.add("seal", sid, "duplicate", "already present")
        return
    errors = model.check_seal(seal)
    if errors:
        report.add("seal", sid, "refused", "; ".join(errors))
        return
    wid = seal.get("work")
    work = replica.works.get(wid)
    derivation = replica.derivations.get(seal.get("derivation"))
    if derivation is None:
        report.add("seal", sid, "refused", "seal proof names a derivation that is not present")
        return
    errors = model.check_seal(seal, derivation)
    if errors:
        report.add("seal", sid, "refused", "; ".join(errors))
        return
    if work is not None and work["status"] == "sealed":
        if replica.seals.get(wid, {}).get("seal_id") != sid:
            report.add("seal", sid, "refused", "work already carries a different seal")
            return
        report.add("seal", sid, "duplicate", "already present")
        return
    if work is not None and work["status"] == "revision":
        # A revision can only be sealed again by the teacher in the new era;
        # a stale seal proves only the old era.
        report.add("seal", sid, "refused", "work is under revision; old proof does not seal it")
        return
    if work is not None and work["status"] == "rejected":
        report.add("seal", sid, "refused", "work was refused; seal cannot revive it")
        return
    replica.seals[wid] = dict(seal)
    replica.known["seal"].add(sid)
    if work is None:
        replica.works[wid] = {
            "work_id": wid,
            "derivation_id": seal.get("derivation"),
            "status": "sealed",
            "reason": "seal imported with exact proof",
            "base_epoch": derivation.get("base_epoch"),
            "created_by": derivation.get("by"),
            "seal_id": sid,
            "both_chains_kept": True,
        }
    else:
        work["status"] = "sealed"
        work["seal_id"] = sid
        work["reason"] = "sealed with proof"
    report.add("seal", sid, "sealed", "proof matches derivation exactly")


def retry_quarantine(replica: Replica) -> Report:
    """Re-examine works that were waiting for exact ancestry."""
    report = Report()
    for wid, item in list(replica.quarantine.items()):
        derivation = item["derivation"]
        outcome = replica._classify(derivation)
        if outcome["status"] == "waiting":
            report.add("work", wid, "waiting", outcome["reason"])
            continue
        del replica.quarantine[wid]
        if outcome["status"] in ("accepted", "revision", "blocked"):
            replica._commit_derivation(derivation, outcome["status"], outcome["reason"])
            status = outcome["status"]
            report.add("work", wid, status, outcome["reason"])
        elif outcome["status"] == "duplicate":
            report.add("work", wid, "duplicate", outcome["reason"])
    return report
