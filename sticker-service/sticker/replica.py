"""Local replica of one canvas.

A replica is what a tablet holds.  It can create derivations, respond to a
teacher's return, stamp work and — with the helpers in :mod:`sticker.sync`
and :mod:`sticker.snapshot` — exchange bundles and receive compressed
snapshots.  All operations are deterministic and idempotent on content
addresses, so the same bundle can be replayed safely.

Statuses used throughout reports:

===========  ==============================================================
accepted     new work admitted, waiting for the teacher
revision     work admitted but a later return blocks one of its parts;
             kept with both source chains and marked for revision
blocked      refused because the replica had already seen the return that
             blocks the part
duplicate    already present; replay did not create a second item
waiting      nothing admitted; exact provenance material is required
refused      invalid or contradictory records; recorded, never reinterpreted
sealed       work carries a teacher seal (the seal stays even if its parts
             are later returned)
applied      a return was accepted and pending work re-evaluated
===========  ==============================================================
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from . import model


class Report:
    """Result of any merge action: one entry per examined item."""

    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def add(self, kind: str, item_id: str, status: str, reason: str = "", **extra: Any) -> dict:
        entry = {"kind": kind, "id": item_id, "status": status, "reason": reason, **extra}
        self.entries.append(entry)
        return entry

    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for entry in self.entries:
            counts[entry["status"]] = counts.get(entry["status"], 0) + 1
        return counts

    def of(self, status: str) -> list[dict[str, Any]]:
        return [e for e in self.entries if e["status"] == status]

    def to_dict(self) -> dict[str, Any]:
        return {"counts": self.counts(), "entries": self.entries}

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Report({self.counts()})"


def part_from_derivation(derivation: Mapping[str, Any], side: str) -> dict[str, Any]:
    """Reconstruct a concrete part from the exact fields copied in a derivation."""
    return {
        "part_id": derivation[side],
        "kind": side,
        "shape": dict(derivation[f"{side}_shape"]),
        "chain": [dict(link) for link in derivation[f"{side}_chain"]],
    }


class Replica:
    """One tablet's (or the server's) view of a single canvas."""

    COMPACT_AFTER_DRAGS = 10_000

    def __init__(
        self,
        canvas: str,
        name: str = "replica",
        *,
        compaction_threshold: int = COMPACT_AFTER_DRAGS,
        now: str | None = None,
    ) -> None:
        if not isinstance(canvas, str) or not canvas:
            raise ValueError("canvas must be a non-empty string")
        self.canvas = canvas
        self.name = name
        self.compaction_threshold = int(compaction_threshold)
        self.now = now
        self.epoch = 0              # advances only when a return becomes known
        self.action_seq = 0
        self.drags = 0              # local drag attempts, the compaction trigger
        self.compacted_epoch = 0
        self.cut_epoch = 0          # era this replica last published a snapshot
        self.cut_id: str | None = None

        self.parts: dict[str, dict] = {}
        self.derivations: dict[str, dict] = {}
        self.works: dict[str, dict] = {}
        self.seals: dict[str, dict] = {}
        self.returns: dict[str, dict] = {}
        self.rejected: dict[str, dict] = {}
        self.quarantine: dict[str, dict] = {}
        self.tombstones: dict[str, dict] = {}
        self.known: dict[str, set[str]] = {
            "derivation": set(),
            "work": set(),
            "part": set(),
            "seal": set(),
            "return": set(),
        }
        self.known_attestations: set[str] = set()
        # Structural closure cache: derivation id -> (all derivation ids,
        # all part ids, missing ancestor ids).  Complete entries are stable;
        # incomplete ones are not cached, so new material is picked up.
        self._closure_cache: dict[str, tuple[frozenset[str], frozenset[str], frozenset[str]]] = {}
        self.log: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Small utilities
    # ------------------------------------------------------------------
    def stamp(self) -> str:
        if self.now is not None:
            return self.now
        self.action_seq += 1
        return f"seq-{self.action_seq}"

    def _record_log(self, entry: Mapping[str, Any]) -> None:
        self.log.append(dict(entry))

    def part(self, part_id: str) -> dict | None:
        return self.parts.get(part_id)

    def work_status(self, work_id: str) -> str | None:
        work = self.works.get(work_id)
        return work["status"] if work else None

    def blocked_part_ids(self) -> set[str]:
        return {r["part"] for r in self.returns.values()}

    def pending_works(self) -> list[dict]:
        return [w for w in self.works.values() if w["status"] == "pending"]

    def revision_works(self) -> list[dict]:
        return [w for w in self.works.values() if w["status"] == "revision"]

    def sealed_works(self) -> list[dict]:
        return [w for w in self.works.values() if w["status"] == "sealed"]

    # ------------------------------------------------------------------
    # Material library
    # ------------------------------------------------------------------
    def add_backdrop_part(self, kind: str, geom: str, color: str, backdrop: str) -> dict:
        """Put a neutral item into the backdrop library."""
        part = model.backdrop_part(kind, model.make_shape(geom, color), backdrop)
        self._learn_part(part)
        return self.parts[part["part_id"]]

    def _learn_part(self, part: Mapping[str, Any], *, verified: bool = False) -> list[str]:
        existing = self.parts.get(part.get("part_id"))
        if existing is not None:
            # Content-addressed: an existing id can only mean the same
            # content was already validated.
            return []
        errors = model.check_part_shell(part) if verified else model.check_part(part)
        if errors:
            return errors
        self.parts[part["part_id"]] = dict(part)
        self.known["part"].add(part["part_id"])
        return []

    def _learn_derivation_parts(self, derivation: Mapping[str, Any]) -> None:
        # The derivation check already re-derived both part ids from shape
        # and chain, so the parts need only structural validation here.
        for side in ("face", "body"):
            self._learn_part(part_from_derivation(derivation, side), verified=True)

    # ------------------------------------------------------------------
    # Dragging (creating a derived character)
    # ------------------------------------------------------------------
    def drag(
        self,
        face: Mapping[str, Any] | str,
        body: Mapping[str, Any] | str,
        *,
        by: str = "tablet",
        at: str | None = None,
    ) -> dict[str, Any]:
        """Perform one drag locally.

        The work is created against the return knowledge this tablet has
        *right now*.  A tablet that already holds the return gets a refusal;
        a tablet that does not will be classified on merge (usually as a
        revision) instead of being silently dropped.
        """
        self.drags += 1
        if isinstance(face, str):
            if face not in self.parts:
                return {"status": "refused", "reason": "face part is not in this tablet's library"}
            face = self.parts[face]
        if isinstance(body, str):
            if body not in self.parts:
                return {"status": "refused", "reason": "body part is not in this tablet's library"}
            body = self.parts[body]
        for part in (face, body):
            errors = model.check_part(part)
            if errors:
                return {"status": "refused", "reason": "; ".join(errors)}
            if part["kind"] != ("face" if part is face else "body"):
                return {"status": "refused", "reason": "face/body slot mismatch"}
        derivation = model.make_derivation(
            self.canvas,
            face,
            body,
            by,
            at or self.stamp(),
            at_seq=self.action_seq,
            base_epoch=self.epoch,
        )
        shell_errors = model.check_derivation_shell(derivation, self.canvas)
        if shell_errors:
            return {"status": "refused", "reason": "; ".join(shell_errors)}

        # A local tablet knows every return it holds.  Refuse immediately;
        # it must not push the work as if it were merely pending.
        outcome = self._classify(derivation)
        if outcome["status"] == "blocked":
            # A refusal is remembered so replaying the same drag is a
            # duplicate, not a fresh "blocked" each time.
            self.rejected[derivation["work_id"]] = {
                "work_id": derivation["work_id"],
                "derivation_id": derivation["derivation_id"],
                "reason": outcome["reason"],
                "at": derivation.get("at"),
                "by": derivation.get("by"),
                "status": "blocked",
            }
            self.known["work"].add(derivation["work_id"])
            result = {
                "status": "blocked",
                "reason": outcome["reason"],
                "derivation_id": derivation["derivation_id"],
                "work_id": derivation["work_id"],
                "blocking_returns": outcome.get("blocking_returns", []),
            }
            self._record_log({"kind": "drag", **result})
            return result
        if outcome["status"] == "waiting":
            result = {
                "status": "waiting",
                "reason": outcome["reason"],
                "derivation_id": derivation["derivation_id"],
            }
            self._record_log({"kind": "drag", **result})
            return result
        if outcome["status"] == "duplicate":
            result = {
                "status": "duplicate",
                "work_status": outcome.get("work_status"),
                "derivation_id": derivation["derivation_id"],
                "work_id": derivation["work_id"],
            }
            self._record_log({"kind": "drag", **result})
            return result

        self._commit_derivation(derivation, outcome["status"], outcome["reason"])
        result = {
            "status": "revision" if outcome["status"] == "revision" else "accepted",
            "derivation_id": derivation["derivation_id"],
            "work_id": derivation["work_id"],
            "derivation": derivation,
            "both_chains_kept": True,
        }
        self._record_log({"kind": "drag", **{k: v for k, v in result.items() if k != "derivation"}})
        return result

    def merge_attested_drag(
        self,
        derivation: Mapping[str, Any],
        attestation: Mapping[str, Any],
        *,
        by: str = "tablet",
        at: str | None = None,
    ) -> dict[str, Any]:
        """Create a work that depends on ancestry this tablet does not hold.

        The sender must have supplied exact provenance for the closure.  It
        is merged first; if it is incomplete, inexact, or contradicts what we
        already hold, the drag waits for material and no part is guessed.
        """
        self.drags += 1
        from .merge import _merge_attestation  # local import avoids a cycle

        merged = Report()
        _merge_attestation(self, attestation, merged)
        if merged.entries and merged.entries[0]["status"] in ("refused", "waiting"):
            result = {
                "status": "waiting",
                "reason": f"exact provenance not established: {merged.entries[0]['reason']}",
                "derivation_id": derivation.get("derivation_id"),
            }
            self._record_log({"kind": "drag", **result})
            return result
        errors = model.check_derivation(derivation, self.canvas)
        if errors:
            result = {"status": "refused", "reason": "; ".join(errors)}
            self._record_log({"kind": "drag", **result})
            return result
        outcome = self._classify(derivation)
        if outcome["status"] == "waiting":
            result = {
                "status": "waiting",
                "reason": outcome["reason"],
                "derivation_id": derivation["derivation_id"],
                "missing_derivations": outcome.get("missing_derivations", []),
            }
            self._record_log({"kind": "drag", **result})
            return result
        if outcome["status"] == "duplicate":
            result = {
                "status": "duplicate",
                "work_status": outcome.get("work_status"),
                "derivation_id": derivation["derivation_id"],
                "work_id": derivation["work_id"],
            }
            self._record_log({"kind": "drag", **result})
            return result
        if outcome["status"] == "blocked":
            result = {
                "status": "blocked",
                "reason": outcome["reason"],
                "derivation_id": derivation["derivation_id"],
            }
            self._record_log({"kind": "drag", **result})
            return result
        self._commit_derivation(derivation, outcome["status"], outcome["reason"])
        result = {
            "status": "revision" if outcome["status"] == "revision" else "accepted",
            "derivation_id": derivation["derivation_id"],
            "work_id": derivation["work_id"],
            "derivation": derivation,
            "both_chains_kept": True,
        }
        self._record_log({"kind": "drag", **{k: v for k, v in result.items() if k != "derivation"}})
        return result

    # ------------------------------------------------------------------
    # Classification (shared with merge paths)
    # ------------------------------------------------------------------
    def _closure(
        self,
        target: str,
        derivation_view: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, tuple[frozenset[str], frozenset[str]]]:
        """Cache each derivation's *frontier* provenance summary.

        Entry = (missing ancestor ids, returned part ids reached).  Only the
        frontier is stored, so a 10,000-link chain does not cost O(n^2) memory:
        a node's summary is the union of its two sides' direct links' summaries
        plus its own part ids.  Cached summaries are cleared whenever a return
        arrives (returns are rare) and are never used to invent content.
        """
        cache = self._closure_cache
        blocked = self.blocked_part_ids()
        if target not in cache:
            # Iterative post-order over the ancestry.
            stack: list[tuple[str, bool]] = [(target, False)]
            while stack:
                cur, expanded = stack.pop()
                if cur in cache:
                    continue
                derivation = derivation_view.get(cur)
                if derivation is None:
                    continue
                if not expanded:
                    stack.append((cur, True))
                    for side in ("face", "body"):
                        for link in derivation[f"{side}_chain"]:
                            if link.get("kind") == "derive" and link["id"] not in cache and link["id"] in derivation_view:
                                stack.append((link["id"], False))
                    continue
                missing: set[str] = set()
                hits: set[str] = set()
                for part_id in (derivation["face"], derivation["body"]):
                    if part_id in blocked:
                        hits.add(part_id)
                for side in ("face", "body"):
                    for link in derivation[f"{side}_chain"]:
                        if link.get("kind") != "derive":
                            continue
                        child = cache.get(link["id"])
                        if child is None:
                            missing.add(link["id"])
                        else:
                            missing |= child[0]
                            hits |= child[1]
                entry = (frozenset(missing), frozenset(hits))
                if not missing:
                    cache[cur] = entry
        return cache

    def _ancestry(
        self,
        derivation: Mapping[str, Any],
        derivation_view: Mapping[str, Mapping[str, Any]],
    ) -> tuple[list[str], set[str]]:
        """Return ``(missing_derivation_ids, returned_part_ids_reached)``."""
        cache = self._closure(derivation["derivation_id"], derivation_view)
        entry = cache.get(derivation["derivation_id"])
        if entry is None:
            # The new derivation is not in the cache yet (it is the work
            # being drawn).  Summarise it directly from its two sides, using
            # cached summaries for ancestors.  Only genuinely absent ids are
            # missing; present ancestors are always consulted, never guessed.
            missing: set[str] = set()
            hits: set[str] = set()
            blocked = self.blocked_part_ids()
            for part_id in (derivation["face"], derivation["body"]):
                if part_id in blocked:
                    hits.add(part_id)
            for side in ("face", "body"):
                for link in derivation[f"{side}_chain"]:
                    if link.get("kind") != "derive":
                        continue
                    if link["id"] not in derivation_view:
                        missing.add(link["id"])
                        continue
                    child = cache.get(link["id"])
                    if child is None:
                        # Ancestry present but its own closure was incomplete.
                        sub_missing, sub_hits = self._ancestry(
                            derivation_view[link["id"]], derivation_view
                        )
                        missing.update(sub_missing)
                        hits.update(sub_hits)
                    else:
                        missing |= child[0]
                        hits |= child[1]
            entry = (frozenset(missing), frozenset(hits))
        missing, hits = entry
        return sorted(missing), set(hits)

    def _classify(
        self,
        derivation: Mapping[str, Any],
        *,
        derivation_view: Mapping[str, Mapping[str, Any]] | None = None,
        recheck: bool = False,
    ) -> dict[str, Any]:
        """Decide what a derivation means right now.

        ``recheck`` is used when new evidence (a return or exact attestation)
        arrives for a work that already exists: the duplicate shortcut must be
        skipped and the era re-evaluated.
        """
        work_id = derivation["work_id"]
        existing = self.works.get(work_id)
        # "Waiting" is not a final refusal: a work quarantined for missing
        # exact material must be re-classified when that material arrives.
        if existing is not None and not recheck and work_id not in self.quarantine:
            return {
                "status": "duplicate",
                "reason": f"work already {existing['status']}",
                "work_status": existing["status"],
            }
        if work_id in self.rejected and not recheck:
            return {
                "status": "duplicate",
                "reason": f"work already refused: {self.rejected[work_id]['reason']}",
                "work_status": "rejected",
            }
        if derivation["derivation_id"] in self.tombstones:
            return {
                "status": "duplicate",
                "reason": "derivation is in compacted history",
                "work_status": "compacted",
            }
        view_derivs = derivation_view if derivation_view is not None else self.derivations
        missing, return_hits = self._ancestry(derivation, view_derivs)
        if missing:
            return {
                "status": "waiting",
                "reason": "exact provenance required: missing ancestor content",
                "missing_derivations": missing,
            }
        if return_hits:
            cut_epochs = [
                r["cut_epoch"] for r in self.returns.values() if r["part"] in return_hits
            ]
            base_epoch = derivation.get("base_epoch")
            if base_epoch is None:
                return {
                    "status": "waiting",
                    "reason": "returned part reached but no observed epoch; exact era evidence required",
                    "blocking_parts": sorted(return_hits),
                }
            # The work was drawn *after* this replica knew the return when
            # every blocking cut is older than the base era.  Drawn *before*
            # the return was seen (cut newer than the base era) is a
            # revision: keep it, mark it, do not silently accept or drop.
            if base_epoch >= max(cut_epochs):
                return {
                    "status": "blocked",
                    "reason": "part was already returned when this derivation was drawn",
                    "blocking_parts": sorted(return_hits),
                    "blocking_returns": [
                        r["return_id"] for r in self.returns.values() if r["part"] in return_hits
                    ],
                }
            return {
                "status": "revision",
                "reason": "drawn offline before the return was seen; listed for revision",
                "blocking_parts": sorted(return_hits),
            }
        return {"status": "accepted", "reason": ""}

    def _commit_derivation(self, derivation: Mapping[str, Any], status: str, reason: str) -> None:
        did = derivation["derivation_id"]
        wid = derivation["work_id"]
        # A work that was only waiting for material is not a settled refusal.
        self.quarantine.pop(wid, None)
        if wid in self.rejected and self.rejected[wid].get("status") == "waiting":
            self.rejected.pop(wid, None)
            self.works.pop(wid, None)
        self._learn_derivation_parts(derivation)
        self.derivations[did] = dict(derivation)
        self.known["derivation"].add(did)
        self.known["work"].add(wid)
        # The work just committed is part of the view; make its closure
        # available to the next drag.
        self._closure(did, self.derivations)
        if status == "blocked":
            self.rejected[wid] = {
                "work_id": wid,
                "derivation_id": did,
                "reason": reason,
                "at": derivation.get("at"),
                "by": derivation.get("by"),
                "status": "blocked",
            }
            self.works[wid] = {
                "work_id": wid,
                "derivation_id": did,
                "status": "rejected",
                "reason": reason,
                "base_epoch": derivation.get("base_epoch"),
                "created_by": derivation.get("by"),
                "both_chains_kept": True,
            }
            return
        if status not in ("accepted", "revision"):
            raise ValueError(f"cannot commit derivation with status {status}")
        self.works[wid] = {
            "work_id": wid,
            "derivation_id": did,
            "status": status if status == "revision" else "pending",
            "reason": reason,
            "base_epoch": derivation.get("base_epoch"),
            "created_by": derivation.get("by"),
            "both_chains_kept": True,
        }
        if reason.startswith("drawn offline") and self.epoch > 0:
            self.works[wid]["seen_return_epoch"] = self.epoch

    # ------------------------------------------------------------------
    # Teacher actions
    # ------------------------------------------------------------------
    def issue_return(
        self,
        part: Mapping[str, Any] | str,
        *,
        by: str = "teacher",
        at: str | None = None,
        material: str = "",
    ) -> dict[str, Any]:
        """Withdraw one concrete part (by provenance, not by shape)."""
        if isinstance(part, str):
            record = self.parts.get(part)
            if record is None:
                return {"status": "refused", "reason": "unknown part; cannot return it by content"}
        else:
            record = dict(part)
            errors = model.check_part(record)
            if errors:
                return {"status": "refused", "reason": "; ".join(errors)}
        cut_epoch = self.epoch + 1
        ret = model.make_return(record, by, at or self.stamp(), material, cut_epoch)
        if ret["return_id"] in self.returns:
            return {"status": "duplicate", "return_id": ret["return_id"]}
        self.returns[ret["return_id"]] = ret
        self.known["return"].add(ret["return_id"])
        self.epoch = cut_epoch
        self._learn_part(record)
        self._closure_cache.clear()
        reconciled = self._reconcile_after_return()
        result = {
            "status": "applied",
            "return_id": ret["return_id"],
            "part": ret["part"],
            "cut_epoch": cut_epoch,
            "reconciled": reconciled,
        }
        self._record_log({"kind": "return", **result})
        return result

    def _reconcile_after_return(self) -> list[dict[str, Any]]:
        """Re-evaluate pending work after a return.  Sealed work is untouched."""
        changed: list[dict[str, Any]] = []
        for work in self.works.values():
            if work["status"] not in ("pending", "revision"):
                continue
            derivation = self.derivations.get(work["derivation_id"])
            if derivation is None:
                continue
            outcome = self._classify(derivation, derivation_view=self.derivations, recheck=True)
            if outcome["status"] in ("revision", "blocked"):
                work["status"] = "revision"
                work["reason"] = outcome["reason"]
                work["both_chains_kept"] = True
                changed.append({
                    "work_id": work["work_id"],
                    "status": "revision",
                    "reason": outcome["reason"],
                })
        return changed

    def seal(self, work_id: str, *, by: str = "teacher", at: str | None = None) -> dict[str, Any]:
        """Stamp a pending work, recording the proof that is valid today."""
        work = self.works.get(work_id)
        if work is None:
            return {"status": "refused", "reason": "unknown work"}
        if work["status"] == "sealed":
            return {"status": "duplicate", "seal_id": self.seals[work_id]["seal_id"]}
        if work["status"] != "pending":
            return {
                "status": "refused",
                "reason": f"cannot seal a {work['status']} work; revise the parts first",
            }
        derivation = self.derivations.get(work["derivation_id"])
        if derivation is None:
            return {"status": "refused", "reason": "work derivation is not present"}
        outcome = self._classify(derivation, derivation_view=self.derivations)
        if outcome["status"] == "blocked":
            return {"status": "refused", "reason": "a part is returned; sealing would evade the return"}
        seal = model.make_seal(derivation, by, at or self.stamp(), self.epoch)
        self.seals[work_id] = seal
        self.known["seal"].add(seal["seal_id"])
        work["status"] = "sealed"
        work["seal_id"] = seal["seal_id"]
        result = {
            "status": "sealed",
            "seal_id": seal["seal_id"],
            "work_id": work_id,
            "accepted_epoch": self.epoch,
        }
        self._record_log({"kind": "seal", **result})
        return result

    # ------------------------------------------------------------------
    # Provenance proof building (used by an unsynced tablet)
    # ------------------------------------------------------------------
    def build_attestation(
        self,
        work_ids: Iterable[str],
        *,
        declared_by: str | None = None,
        at: str | None = None,
        material: str = "",
    ) -> dict[str, Any]:
        """Build exact provenance proof for one or more local works.

        It includes the whole reachable derivation closure and every concrete
        part, so the receiver never has to guess a shape from its own
        library.  If this tablet no longer holds an ancestor (e.g. it has
        itself compacted), the proof cannot be exact and building is refused.
        """
        work_ids_set = list(work_ids)
        derivations: dict[str, dict] = {}
        missing: list[str] = []
        stack: list[str] = []
        for wid in work_ids_set:
            work = self.works.get(wid)
            if work is None:
                return {"status": "refused", "reason": f"work {wid} is not local"}
            stack.append(work["derivation_id"])
        while stack:
            did = stack.pop()
            if did in derivations:
                continue
            derivation = self.derivations.get(did)
            if derivation is None:
                if did not in missing:
                    missing.append(did)
                continue
            derivations[did] = derivation
            for side in ("face", "body"):
                for link in derivation[f"{side}_chain"]:
                    if link.get("kind") == "derive":
                        stack.append(link["id"])
        if missing:
            return {
                "status": "waiting",
                "reason": "this tablet no longer holds the full ancestry; exact proof impossible",
                "missing_derivations": missing,
            }
        parts: dict[str, dict] = {}
        for derivation in derivations.values():
            for side in ("face", "body"):
                part = part_from_derivation(derivation, side)
                parts[part["part_id"]] = part
        claims = sorted({self.works[wid]["derivation_id"] for wid in work_ids_set if wid in self.works})
        attestation = model.make_attestation(
            derivations.values(),
            parts.values(),
            claims,
            declared_by or self.name,
            at or self.stamp(),
            material,
            seals=[self.seals[wid] for wid in work_ids_set if wid in self.seals],
        )
        return {"status": "attested", "attestation": attestation}

    # ------------------------------------------------------------------
    # Exports
    # ------------------------------------------------------------------
    def export_bundle(
        self,
        *,
        replica: str | None = None,
        created_at: str | None = None,
        attestations: Iterable[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        """Package everything this tablet knows for another replica.

        Duplicates are harmless; the receiver's content addresses make the
        merge idempotent.
        """
        return model.make_bundle(
            replica or self.name,
            self.canvas,
            self.epoch,
            self.action_seq,
            created_at or self.stamp(),
            parts=self.parts.values(),
            derivations=self.derivations.values(),
            seals=self.seals.values(),
            returns=self.returns.values(),
            attestations=attestations,
        )
