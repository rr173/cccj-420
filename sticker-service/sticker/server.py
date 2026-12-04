"""Server view for a canvas: the merge authority and compaction source.

The server is an ordinary :class:`~sticker.replica.Replica` with two extra
jobs:

* it receives all bundles for the canvas and hands out compressed
  snapshots so a newly joined tablet does not download every action;
* it records which works it has stamped, with the proof valid at that time.

Nothing here is authoritative by fiat.  A snapshot is accepted by a
receiver only after its content addresses and proofs re-compute; a bundle
is merged through the same classification the tablets use.  The server
cannot silently reinterpret an unknown id as valid or guess a shape.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from . import model
from .compaction import adopt_snapshot, compact
from .merge import merge_bundle, retry_quarantine
from .replica import Report, Replica


class Server:
    """One canvas's merge point."""

    def __init__(self, canvas: str, *, compaction_threshold: int = 10_000, now: str | None = None) -> None:
        self.canvas = canvas
        self.state = Replica(canvas, "server", compaction_threshold=compaction_threshold, now=now)
        self.reports: list[dict[str, Any]] = []
        self.stamped_works: set[str] = set()

    # -- ingest -------------------------------------------------------
    def ingest(self, bundle: Mapping[str, Any]) -> Report:
        report = merge_bundle(self.state, bundle)
        self.reports.append({"bundle": bundle.get("bundle_id"), **report.to_dict()})
        retried = retry_quarantine(self.state)
        if retried.entries:
            self.reports.append({"bundle": bundle.get("bundle_id"), "retry": retried.to_dict()})
        return report

    def ingest_many(self, bundles: Iterable[Mapping[str, Any]]) -> list[Report]:
        return [self.ingest(b) for b in bundles]

    # -- teacher -----------------------------------------------------
    def teacher_return(self, part_id: str, **kwargs: Any) -> dict[str, Any]:
        """The server-side cut.  Returns are broadcast to tablets as bundles."""
        return self.state.issue_return(part_id, **kwargs)

    def seal(self, work_id: str, *, by: str = "teacher", at: str | None = None) -> dict[str, Any]:
        result = self.state.seal(work_id, by=by, at=at)
        if result.get("status") == "sealed":
            self.stamped_works.add(work_id)
        return result

    def teacher_bundle(self, *, created_at: str | None = None) -> dict[str, Any]:
        """Everything the server wants every tablet to know (returns, seals)."""
        return model.make_bundle(
            "server",
            self.canvas,
            self.state.epoch,
            self.state.action_seq,
            created_at or "server-tick",
            parts=self.state.parts.values(),
            derivations=self.state.derivations.values(),
            seals=self.state.seals.values(),
            returns=self.state.returns.values(),
        )

    # -- compaction --------------------------------------------------
    def publish_snapshot(self, *, keep_epoch: int | None = None, force: bool = False) -> dict[str, Any]:
        return compact(self.state, keep_epoch=keep_epoch, force=force)

    def snapshot(self) -> dict | None:
        return getattr(self.state, "snapshot", None)


def new_tablet_from_snapshot(canvas: str, snapshot: Mapping[str, Any], name: str = "tablet") -> Replica:
    """Convenience: a freshly joined tablet that starts from compressed state."""
    replica = Replica(canvas, name, compaction_threshold=10_000)
    adopt_snapshot(replica, snapshot)
    return replica
