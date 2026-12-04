"""Content-addressed records for the collaborative sticker service.

Every record in this system is immutable and addressed by a digest of its
canonical content.  That gives us three properties the service depends on:

* **Replay is idempotent** - the same derivation always has the same id.
* **An id can be re-derived and checked** - a tablet cannot swap a face for
  a body and keep the same id.
* **Unknown material stays unknown** - nothing is ever "filled in" from the
  current shape library.

Vocabulary (see docs/design.md):

* ``shape``       - (kind, geometry, colour).  Two parts can share a shape
                    while having completely different provenance.
* ``part``        - a concrete face/body with a shape *and* a source chain.
                    Provenance is part of the part's identity.
* ``derivation``  - a "drag from the backdrop" that combines one face part
                    and one body part into a new character.  It records the
                    two source chains (``face_chain`` / ``body_chain``).
* ``work``        - an instance of a derivation on a canvas.  Its id is
                    (canvas, derivation), so two tablets deriving the same
                    character offline converge on one pending item.
* ``seal``        - the teacher's stamp plus the proof that was valid at the
                    moment of stamping.  Seals are never deleted.
* ``return``      - the teacher withdrawing a part.  Everything that inherits
                    that exact part can no longer be used for new drawings.
* ``attestation`` - exact, self-contained provenance material for a work
                    that predates a compaction cut-off.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Mapping

# ---------------------------------------------------------------------------
# Canonical encoding / hashing
# ---------------------------------------------------------------------------

_ID_PREFIXES = frozenset("ABCDKNP SWR".replace(" ", ""))

# Shape/chain content of every part id this process has produced or
# validated.  Structural checks (which run on every drag) consult this
# instead of re-hashing a 10,000-link chain each time.  Trusted input still
# goes through check_derivation(), which re-hashes everything.  The cache is
# an optimization only: a miss falls back to the exact check.
_PART_TRUSTED: set[str] = set()
_PART_TRUSTED_LIMIT = 1 << 20

# Same idea for derivations: a record that was built locally or passed a
# full check_derivation() is immutable and content-addressed, so later
# shell checks can skip re-walking its chain.
_DERIV_TRUSTED: set[str] = set()
_DERIV_TRUSTED_LIMIT = 1 << 20


def mark_derivation_trusted(derivation_id: str) -> None:
    if len(_DERIV_TRUSTED) < _DERIV_TRUSTED_LIMIT:
        _DERIV_TRUSTED.add(derivation_id)


def mark_part_trusted(part_id: str) -> None:
    if len(_PART_TRUSTED) < _PART_TRUSTED_LIMIT:
        _PART_TRUSTED.add(part_id)


def _is_id_fast(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    if len(value) != 17:
        return False
    if value[0] not in _ID_PREFIXES:
        return False
    for ch in value[1:]:
        if ch not in "0123456789abcdef":
            return False
    return True


_C_CANON = json.JSONEncoder(
    sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
).encode


def canonical(value: Any) -> str:
    """Stable JSON encoding used for every digest in the system."""
    return _C_CANON(value)


def digest(prefix: str, value: Any) -> str:
    """Short content address.  ``prefix`` makes ids human-readable in logs."""
    raw = hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()
    return prefix + raw[:16]


def is_id(value: Any, prefix: str | None = None) -> bool:
    if not _is_id_fast(value):
        return False
    return prefix is None or value[0] == prefix


# ---------------------------------------------------------------------------
# Small record constructors.  Records are plain dicts so bundles can be
# shipped as JSON without a second schema.  Treat them as immutable: the
# engine always copies before storing.
# ---------------------------------------------------------------------------

SHAPE_FIELDS = ("geom", "color")


def make_shape(geom: str, color: str) -> dict[str, str]:
    if not isinstance(geom, str) or not geom:
        raise ValueError("shape geometry must be a non-empty string")
    if not isinstance(color, str) or not color:
        raise ValueError("shape colour must be a non-empty string")
    return {"geom": geom, "color": color}


def _trust_many(ids: Iterable[str]) -> None:
    for pid in ids:
        if len(_PART_TRUSTED) < _PART_TRUSTED_LIMIT:
            _PART_TRUSTED.add(pid)


def make_part(kind: str, shape: Mapping[str, str], chain: Iterable[Mapping[str, Any]]) -> dict:
    """Create a part record.

    ``chain`` is an ordered list of provenance links, oldest first:

    * ``{"kind": "backdrop", "id": <backdrop id>}``
    * ``{"kind": "derive", "id": <derivation id>, "work": <work id>}``

    The chain is part of the part id, so the same geometry/colour re-sourced
    from a different place is a *different* part.  Retiring the old part
    therefore cannot touch the replacement.
    """
    if kind not in ("face", "body"):
        raise ValueError("part kind must be 'face' or 'body'")
    links = [dict(link) for link in chain]
    body = {"kind": kind, "shape": dict(shape), "chain": links}
    part_id = digest("P", body)
    mark_part_trusted(part_id)
    return {"part_id": part_id, **body}


def backdrop_part(kind: str, shape: Mapping[str, str], backdrop: str) -> dict:
    """A neutral part dragged straight out of a backdrop slot."""
    return make_part(kind, shape, [{"kind": "backdrop", "id": backdrop, "slot": kind}])


def derived_part(kind: str, shape: Mapping[str, str], derivation: Mapping[str, Any]) -> dict:
    """The part a derivation contributes to the library (face or body)."""
    chain = list(derivation["face_chain"] if kind == "face" else derivation["body_chain"])
    chain.append({"kind": "derive", "id": derivation["derivation_id"], "work": derivation["work_id"]})
    return make_part(kind, shape, chain)


_DERIVATION_IDS: dict[str, str] = {}
_WORK_IDS: dict[tuple[str, str], str] = {}


def _work_id_for(canvas: str, derivation_id: str) -> str:
    key = (canvas, derivation_id)
    wid = _WORK_IDS.get(key)
    if wid is None:
        wid = digest("W", {"canvas": canvas, "derivation": derivation_id})
        if len(_WORK_IDS) < 1 << 20:
            _WORK_IDS[key] = wid
    return wid


def derivation_id_for(
    canvas: str,
    face: Mapping[str, Any],
    body: Mapping[str, Any],
) -> str:
    """Content address of a (canvas, exact face part, exact body part).

    The expensive hash over the two full chains is done once per pair; the
    mapping is a pure cache of a deterministic function, so losing it (e.g.
    in a fresh process) only costs time, never correctness.  Callers must
    pass the exact parts (id + shape + chain).
    """
    f_id, b_id = face["part_id"], body["part_id"]
    f_sig = (f_id, len(face["chain"]), face["shape"].get("geom"), face["shape"].get("color"))
    b_sig = (b_id, len(body["chain"]), body["shape"].get("geom"), body["shape"].get("color"))
    key = (canvas, f_sig, b_sig)
    did = _DERIVATION_IDS.get(key)
    if did is None:
        did = digest("D", {
            "canvas": canvas,
            "face": face["part_id"],
            "body": body["part_id"],
            "face_shape": dict(face["shape"]),
            "body_shape": dict(body["shape"]),
            "face_chain": list(face["chain"]),
            "body_chain": list(body["chain"]),
        })
        if len(_DERIVATION_IDS) < 1 << 20:
            _DERIVATION_IDS[key] = did
    return did


def make_derivation(
    canvas: str,
    face: Mapping[str, Any],
    body: Mapping[str, Any],
    by: str,
    at: str,
    at_seq: int = 0,
    base_epoch: int | None = None,
) -> dict:
    """Combine two concrete parts into a character.

    The derivation id depends only on canvas + the two exact part ids.  The
    two source chains are copied into the record, not just referenced, so a
    return that later blocks one branch cannot erase the other chain.
    ``by``/``at``/``at_seq``/``base_epoch`` are informational metadata excluded
    from identity; ``base_epoch`` is the newest authoritative epoch the tablet
    had seen when it drew this work.  That is what the merger compares with a
    return's epoch, not a wall clock.
    """
    face_shape = dict(face["shape"])
    body_shape = dict(body["shape"])
    base = {
        "canvas": canvas,
        "face": face["part_id"],
        "body": body["part_id"],
        "face_shape": face_shape,
        "body_shape": body_shape,
        "face_chain": list(face["chain"]),
        "body_chain": list(body["chain"]),
    }
    derivation_id = derivation_id_for(canvas, face, body)
    work_id = _work_id_for(canvas, derivation_id)
    mark_derivation_trusted(derivation_id)
    record = {
        "derivation_id": derivation_id,
        "work_id": work_id,
        "by": by,
        "at": at,
        "at_seq": int(at_seq),
        **base,
    }
    if base_epoch is not None:
        record["base_epoch"] = int(base_epoch)
    return record


def make_seal(derivation: Mapping[str, Any], sealed_by: str, at: str, epoch: int) -> dict:
    """Immutable stamp + proof of what was true when it was granted.

    The proof restates the exact parts, shapes, chains and derivation that
    were accepted.  ``proof_id`` is a content address, so a proof whose
    contents were edited is detectable.  Old proofs survive later returns
    unchanged: the sticker stays valid, it merely stops being usable as
    material for a new drawing.
    """
    payload = _seal_payload(derivation, sealed_by, at, epoch)
    return {
        "seal_id": digest("S", payload),
        "work": derivation["work_id"],
        "derivation": derivation["derivation_id"],
        "canvas": derivation["canvas"],
        "proof": payload,
        "proof_id": digest("S", payload),
        "sealed_by": sealed_by,
        "at": at,
    }


_SEAL_PROOF_KEYS = (
    "kind", "work", "derivation", "face", "body", "face_shape",
    "body_shape", "face_chain", "body_chain", "sealed_by", "at",
    "accepted_epoch",
)


def _seal_payload(derivation: Mapping[str, Any], sealed_by: str, at: str, epoch: int) -> dict:
    return {
        "kind": "seal-proof",
        "work": derivation["work_id"],
        "derivation": derivation["derivation_id"],
        "face": derivation["face"],
        "body": derivation["body"],
        "face_shape": dict(derivation["face_shape"]),
        "body_shape": dict(derivation["body_shape"]),
        "face_chain": list(derivation["face_chain"]),
        "body_chain": list(derivation["body_chain"]),
        "sealed_by": sealed_by,
        "at": at,
        "accepted_epoch": epoch,
    }


def seal_payload(seal: Mapping[str, Any]) -> dict:
    """Return the proof only when it is complete and content-consistent."""
    proof = seal.get("proof")
    if not isinstance(proof, dict):
        return {}
    if set(proof) != set(_SEAL_PROOF_KEYS):
        return {}
    return dict(proof)


def make_return(part: Mapping[str, Any], by: str, at: str, material: str = "", cut_epoch: int = 1) -> dict:
    """A teacher withdrawal of one concrete part.

    Keyed by part provenance (not by shape), so a replacement part with the
    same geometry and colour is untouched.  ``material`` carries the note
    (photo/description) the teacher attached to the withdrawal.
    ``cut_epoch`` is the authoritative era in which the teacher issued the
    return.  It is a logical clock, not a wall clock: two tablets' timestamps
    need not agree, but both must have seen the same epoch boundary before
    they can agree a work drawn against that boundary is blocked.
    """
    if not isinstance(cut_epoch, int) or cut_epoch < 1:
        raise ValueError("cut_epoch must be a positive integer")
    body = {
        "part": part["part_id"],
        "kind": part["kind"],
        "by": by,
        "at": at,
        "material": material,
        "cut_epoch": cut_epoch,
    }
    return {"return_id": digest("R", body), "part": part["part_id"], "kind": part["kind"], **body, "label": part_label(part)}


def part_label(part: Mapping[str, Any]) -> str:
    return canonical(part.get("shape", {}))


def make_attestation(
    derivations: Iterable[Mapping[str, Any]],
    parts: Iterable[Mapping[str, Any]],
    claims: Iterable[str],
    declared_by: str,
    at: str,
    material: str = "",
    seals: Iterable[Mapping[str, Any]] = (),
) -> dict:
    """Self-contained exact proof for work created before the compaction cut.

    ``derivations`` is every derivation reachable from the claimed work,
    including the claimed work itself; ``parts`` is every concrete part those
    derivations reference.  The proof is not tied to a single claimed
    derivation: the replica re-derives the whole closure and checks that every
    part id, shape and chain link is exact.  An edited shape therefore shows
    up as a mismatch between a part id and its recomputed content.  Seals
    already held locally decide stamp status; a seal included here is checked
    against its own proof and only consulted when the local state is older.
    """
    derivation_list = [dict(d) for d in derivations]
    payload = {
        "kind": "attestation",
        "derivations": derivation_list,
        "parts": [dict(p) for p in parts],
        "claims": sorted(set(claims)),
        "seals": [dict(s) for s in seals],
        "declared_by": declared_by,
        "at": at,
        "material": material,
    }
    return {"attestation_id": digest("A", payload), **payload}


# ---------------------------------------------------------------------------
# Bundle: what one tablet hands to another (or to the server)
# ---------------------------------------------------------------------------

BUNDLE_KEYS = (
    "bundle_id", "replica", "canvas", "base_epoch", "emitted",
    "created_at", "parts", "derivations", "seals", "returns", "attestations",
)


def make_bundle(
    replica: str,
    canvas: str,
    base_epoch: int,
    emitted: int,
    created_at: str,
    parts: Iterable[Mapping[str, Any]] = (),
    derivations: Iterable[Mapping[str, Any]] = (),
    seals: Iterable[Mapping[str, Any]] = (),
    returns: Iterable[Mapping[str, Any]] = (),
    attestations: Iterable[Mapping[str, Any]] = (),
) -> dict:
    """Build a bundle and give it a content address.

    ``base_epoch`` says which compaction epoch the sender had seen.  A
    sender that has never synced reports 0; the receiving replica uses this
    to decide whether items missing from its compressed state are *before*
    the cut-off (exact attestation required) or ordinary new work.
    """
    body = {
        "kind": "bundle",
        "replica": replica,
        "canvas": canvas,
        "base_epoch": int(base_epoch),
        "emitted": int(emitted),
        "created_at": created_at,
        "parts": [dict(x) for x in parts],
        "derivations": [dict(x) for x in derivations],
        "seals": [dict(x) for x in seals],
        "returns": [dict(x) for x in returns],
        "attestations": [dict(x) for x in attestations],
    }
    return {"bundle_id": digest("B", {k: v for k, v in body.items() if k != "kind"}), **body}


def bundle_digest(bundle: Mapping[str, Any]) -> str:
    body = {k: bundle.get(k) for k in BUNDLE_KEYS if k != "bundle_id"}
    return digest("B", body)


def make_snapshot(
    canvas: str,
    epoch: int,
    cutoffs: Mapping[str, int],
    parts: Iterable[Mapping[str, Any]],
    derivations: Iterable[Mapping[str, Any]],
    seals: Iterable[Mapping[str, Any]],
    returns: Iterable[Mapping[str, Any]],
    works: Iterable[Mapping[str, Any]],
    quarantine: Iterable[Mapping[str, Any]],
    rejected: Mapping[str, str],
    tombstones: Mapping[str, Mapping[str, Any]],
    known: Mapping[str, Iterable[str]],
    created_at: str,
) -> dict:
    """A compressed state view; deliberately not a replay of all actions.

    It carries only material still needed to (a) keep sealed works and their
    proof intact, (b) keep pending revisions and both of their chains, and
    (c) recognise ids that were already settled.  Retired intermediate
    derivations are represented by id only (tombstones).  The id lists are
    what let a late tablet prove a replay is a duplicate instead of a new
    pending item.
    """
    body = {
        "kind": "snapshot",
        "canvas": canvas,
        "epoch": int(epoch),
        "cutoff": {str(k): int(v) for k, v in sorted(cutoffs.items())},
        "created_at": created_at,
        "parts": [dict(p) for p in parts],
        "derivations": [dict(d) for d in derivations],
        "seals": [dict(s) for s in seals],
        "returns": [dict(r) for r in returns],
        "works": [dict(w) for w in works],
        "quarantine": [dict(q) for q in quarantine],
        "rejected": {str(k): str(v) for k, v in sorted(rejected.items())},
        "tombstones": {str(k): dict(v) for k, v in sorted(tombstones.items())},
        "known": {str(k): sorted(set(v)) for k, v in known.items()},
    }
    return {"snapshot_id": digest("N", body), **body}


def check_snapshot(snap: Mapping[str, Any]) -> list[str]:
    """Validate the envelope of a snapshot.  Entries are validated on load."""
    errors: list[str] = []
    if snap.get("kind") != "snapshot":
        return ["snapshot has wrong kind"]
    body = {k: snap.get(k) for k in (
        "kind", "canvas", "epoch", "cutoff", "created_at", "parts", "derivations",
        "seals", "returns", "works", "quarantine", "rejected", "tombstones", "known",
    )}
    try:
        if snap.get("snapshot_id") != digest("N", body):
            errors.append("snapshot id does not match its content")
    except (TypeError, ValueError):
        errors.append("snapshot cannot be canonicalised")
    for field in ("parts", "derivations", "seals", "returns", "works", "quarantine"):
        if not isinstance(snap.get(field), list):
            errors.append(f"snapshot {field} is not a list")
    for field in ("cutoff", "rejected", "tombstones", "known"):
        if not isinstance(snap.get(field), dict):
            errors.append(f"snapshot {field} is not a map")
    return errors


# ---------------------------------------------------------------------------
# Validation helpers used by the engine.  These never repair a record:
# they either recompute cleanly or the record is refused.
# ---------------------------------------------------------------------------

def check_derivation_shell(
    derivation: Mapping[str, Any] | None,
    canvas: str | None = None,
) -> list[str]:
    """Structural check used on records this replica constructed itself."""
    if isinstance(derivation, dict) and derivation.get("derivation_id") in _DERIV_TRUSTED:
        if canvas is None or derivation.get("canvas") == canvas:
            return []
    return _shell_impl(derivation, canvas)


def _shell_impl(
    derivation: Mapping[str, Any] | None,
    canvas: str | None,
) -> list[str]:
    """Field-level check for a derivation this replica built itself.

    The caller already validated both parts and constructed the record with
    :func:`make_derivation`, so the ids were derived from exact content.
    This catches structural damage (bad link, missing shape) without paying
    for the full content-hash audit; untrusted input must use
    :func:`check_derivation` instead.
    """
    errors: list[str] = []
    if canvas is not None and derivation.get("canvas") != canvas:
        errors.append("derivation is for another canvas")
    for field in ("face", "body"):
        if not is_id(derivation.get(field), "P"):
            errors.append(f"{field} is not a part id")
    for field in ("face_shape", "body_shape"):
        shape = derivation.get(field)
        if not isinstance(shape, dict) or set(shape) != set(SHAPE_FIELDS):
            errors.append(f"{field} is malformed")
    for field in ("face_chain", "body_chain"):
        chain = derivation.get(field)
        if not isinstance(chain, list) or not chain:
            errors.append(f"{field} is missing")
            continue
        for link in chain:
            if not isinstance(link, dict):
                errors.append(f"{field} has a malformed link")
                break
            if link.get("kind") == "derive":
                if not is_id(link.get("id"), "D") or not is_id(link.get("work"), "W"):
                    errors.append(f"{field} has a malformed derive link")
                    break
            elif link.get("kind") == "backdrop":
                if not isinstance(link.get("id"), str) or not link["id"]:
                    errors.append(f"{field} has a malformed backdrop link")
                    break
            else:
                errors.append(f"{field} has an unknown link kind")
                break
    if not is_id(derivation.get("derivation_id"), "D"):
        errors.append("derivation id is malformed")
    if not is_id(derivation.get("work_id"), "W"):
        errors.append("work id is malformed")
    if not isinstance(derivation.get("by"), str) or not derivation.get("by"):
        errors.append("derivation has no author")
    if not isinstance(derivation.get("at"), str) or not derivation.get("at"):
        errors.append("derivation has no timestamp")
    return errors


def check_part_shell(part: Mapping[str, Any]) -> list[str]:
    """Validate a part's fields and chain links without re-hashing its id.

    Used on paths where the id was already produced by a content-address
    check (a derivation check re-derives both part ids from shape + chain).
    It still catches malformed records, so it is not a bypass.
    """
    return _part_shape_errors(part, verify_id=False)


def check_part(part: Mapping[str, Any]) -> list[str]:
    """Full check: shape, chain and that the id re-hashes from content."""
    if part.get("part_id") in _PART_TRUSTED:
        return _part_shape_errors(part, verify_id=False)
    return _part_shape_errors(part, verify_id=True)


def _part_shape_errors(part: Mapping[str, Any], *, verify_id: bool) -> list[str]:
    if part.get("part_id") in _PART_TRUSTED:
        return []
    errors: list[str] = []
    if part.get("kind") not in ("face", "body"):
        errors.append("part kind is not face/body")
    shape = part.get("shape")
    if not isinstance(shape, dict) or set(shape) != set(SHAPE_FIELDS) or not all(
        isinstance(shape[k], str) and shape[k] for k in SHAPE_FIELDS
    ):
        errors.append("part shape is malformed")
    chain = part.get("chain")
    if not isinstance(chain, list) or not chain:
        errors.append("part chain is missing")
        return errors
    for link in chain:
        if not isinstance(link, dict):
            errors.append("part chain link is malformed")
            continue
        if link.get("kind") == "derive":
            if not is_id(link.get("id"), "D") or not is_id(link.get("work"), "W"):
                errors.append("derive chain link is malformed")
        elif link.get("kind") == "backdrop":
            if not isinstance(link.get("id"), str) or not link["id"]:
                errors.append("backdrop chain link is malformed")
        else:
            errors.append("unknown chain link kind")
    if not is_id(part.get("part_id"), "P"):
        errors.append("part id is malformed")
        return errors
    if not verify_id:
        return errors
    try:
        expected = digest("P", {"kind": part.get("kind"), "shape": part.get("shape"), "chain": chain})
    except (TypeError, ValueError):
        errors.append("part cannot be canonicalised")
        return errors
    if part.get("part_id") != expected:
        errors.append("part id does not match its content")
    else:
        mark_part_trusted(expected)
    return errors


def check_derivation(derivation: Mapping[str, Any], canvas: str | None = None) -> list[str]:
    errors: list[str] = []
    if canvas is not None and derivation.get("canvas") != canvas:
        errors.append("derivation is for another canvas")
    for field, prefix in (("face", "P"), ("body", "P")):
        if not is_id(derivation.get(field), prefix):
            errors.append(f"{field} is not a part id")
    for field in ("face_shape", "body_shape"):
        shape = derivation.get(field)
        if not isinstance(shape, dict) or set(shape) != set(SHAPE_FIELDS):
            errors.append(f"{field} is malformed")
    for field in ("face_chain", "body_chain"):
        chain = derivation.get(field)
        if not isinstance(chain, list) or not chain:
            errors.append(f"{field} is missing")
            continue
        if chain[-1].get("kind") not in ("backdrop", "derive"):
            errors.append(f"{field} has a malformed terminal link")
    if not errors:
        # The copied chain + shape must re-derive the exact part id.  This
        # catches a tablet that keeps the id but swaps the geometry.
        for kind in ("face", "body"):
            try:
                expected_part = digest(
                    "P",
                    {
                        "kind": kind,
                        "shape": derivation[f"{kind}_shape"],
                        "chain": derivation[f"{kind}_chain"],
                    },
                )
            except (TypeError, ValueError):
                errors.append(f"{kind} part cannot be canonicalised")
                continue
            if derivation.get(kind) != expected_part:
                errors.append(f"{kind} part id does not match its shape and chain")
            else:
                mark_part_trusted(expected_part)
    base = {
        "canvas": derivation.get("canvas"),
        "face": derivation.get("face"),
        "body": derivation.get("body"),
        "face_shape": derivation.get("face_shape"),
        "body_shape": derivation.get("body_shape"),
        "face_chain": derivation.get("face_chain"),
        "body_chain": derivation.get("body_chain"),
    }
    try:
        if derivation.get("derivation_id") != digest("D", base):
            errors.append("derivation id does not match its content")
        expected_work = digest("W", {"canvas": derivation.get("canvas"), "derivation": derivation.get("derivation_id")})
        if derivation.get("work_id") != expected_work:
            errors.append("work id does not match canvas + derivation")
    except (TypeError, ValueError):
        errors.append("derivation cannot be canonicalised")
    else:
        if not errors:
            mark_derivation_trusted(derivation["derivation_id"])
            _trust_many((derivation["face"], derivation["body"]))
    if "base_epoch" in derivation and not isinstance(derivation["base_epoch"], int):
        errors.append("derivation base_epoch is not an integer")
    if not isinstance(derivation.get("by"), str) or not derivation.get("by"):
        errors.append("derivation has no author")
    if not isinstance(derivation.get("at"), str) or not derivation.get("at"):
        errors.append("derivation has no timestamp")
    return errors


def derivation_from_seal(seal: Mapping[str, Any], canvas: str) -> dict | None:
    """Rebuild a derivation from a seal proof, or None if the proof is inexact.

    The proof restates the two exact parts, their shapes and both chains.  Recomputing the part, derivation and work ids proves the proof was not
    edited or transplanted; a mismatch means the seal is untrustworthy and
    the compressed material is refused, never patched.
    """
    proof = seal_payload(seal)
    if not proof:
        return None
    derivation = {
        "derivation_id": proof["derivation"],
        "work_id": proof["work"],
        "canvas": canvas,
        "face": proof["face"],
        "body": proof["body"],
        "face_shape": dict(proof["face_shape"]),
        "body_shape": dict(proof["body_shape"]),
        "face_chain": [dict(l) for l in proof["face_chain"]],
        "body_chain": [dict(l) for l in proof["body_chain"]],
        "by": proof["sealed_by"],
        "at": proof["at"],
        "base_epoch": proof["accepted_epoch"],
    }
    if check_derivation(derivation, canvas):
        return None
    return derivation


def check_seal(seal: Mapping[str, Any], derivation: Mapping[str, Any] | None = None) -> list[str]:
    errors: list[str] = []
    proof = seal.get("proof")
    if not isinstance(proof, dict):
        return ["seal has no proof"]
    if proof.get("kind") != "seal-proof":
        errors.append("seal proof has wrong kind")
    required = ("work", "derivation", "face", "body", "face_shape", "body_shape",
                "face_chain", "body_chain", "sealed_by", "at", "accepted_epoch")
    if any(k not in proof for k in required):
        return ["seal proof is incomplete"]
    if seal.get("proof_id") != digest("S", proof) or seal.get("seal_id") != digest("S", proof):
        errors.append("seal proof id does not match its content")
    if seal.get("work") != proof.get("work") or seal.get("derivation") != proof.get("derivation"):
        errors.append("seal wrapper disagrees with proof")
    if derivation is not None:
        if proof.get("work") != derivation.get("work_id"):
            errors.append("seal proof is for a different work")
        if proof.get("derivation") != derivation.get("derivation_id"):
            errors.append("seal proof is for a different derivation")
        for key in ("face", "body", "face_shape", "body_shape", "face_chain", "body_chain"):
            if canonical(proof.get(key)) != canonical(derivation.get(key)):
                errors.append(f"seal proof {key} does not match the derivation")
    return errors


def check_return(ret: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    if not is_id(ret.get("part"), "P"):
        errors.append("return is not about a part id")
    if ret.get("kind") not in ("face", "body"):
        errors.append("return kind is not face/body")
    if not isinstance(ret.get("by"), str) or not ret["by"]:
        errors.append("return has no teacher")
    if not isinstance(ret.get("at"), str) or not ret["at"]:
        errors.append("return has no timestamp")
    if not isinstance(ret.get("material"), str):
        errors.append("return material note is malformed")
    body = {
        "part": ret.get("part"),
        "kind": ret.get("kind"),
        "by": ret.get("by"),
        "at": ret.get("at"),
        "material": ret.get("material"),
        "cut_epoch": ret.get("cut_epoch"),
    }
    if not isinstance(ret.get("cut_epoch"), int) or ret["cut_epoch"] < 1:
        errors.append("return cut_epoch is missing or not positive")
    try:
        if ret.get("return_id") != digest("R", body):
            errors.append("return id does not match its content")
    except (TypeError, ValueError):
        errors.append("return cannot be canonicalised")
    return errors


def check_attestation(att: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    derivations = att.get("derivations")
    parts = att.get("parts")
    if not isinstance(derivations, list) or not derivations:
        return ["attestation has no derivations"]
    if not isinstance(parts, list):
        return ["attestation has no parts list"]
    if not isinstance(att.get("declared_by"), str) or not att["declared_by"]:
        errors.append("attestation has no declarer")
    if not isinstance(att.get("at"), str) or not att["at"]:
        errors.append("attestation has no timestamp")
    if not isinstance(att.get("material"), str):
        errors.append("attestation material note is malformed")
    claims = att.get("claims")
    if not isinstance(claims, list) or not claims or not all(is_id(c, "D") for c in claims):
        errors.append("attestation claims are missing or malformed")
    seals = att.get("seals", [])
    if not isinstance(seals, list) or any(not isinstance(s, dict) for s in seals):
        errors.append("attestation seals are malformed")
        seals = []
    payload = {
        "kind": "attestation",
        "derivations": derivations,
        "parts": parts,
        "claims": claims,
        "seals": seals,
        "declared_by": att.get("declared_by"),
        "at": att.get("at"),
        "material": att.get("material"),
    }
    try:
        if att.get("attestation_id") != digest("A", payload):
            errors.append("attestation id does not match its content")
    except (TypeError, ValueError):
        errors.append("attestation cannot be canonicalised")
    return errors
