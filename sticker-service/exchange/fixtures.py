"""Test/demo fixtures: build sealed works with the existing sticker service.

Everything here goes through the ordinary tablet + server flow of the
original service — drag, seal, export bundle — so the exchange backend only
ever sees records that passed the original content-address checks.
"""

from __future__ import annotations

from typing import Any

from sticker.replica import Replica
from sticker.server import Server


class SealedWorkFactory:
    """Produces distinct sealed works on one canvas and their bundles."""

    def __init__(self, canvas: str = "canvas-1") -> None:
        self.canvas = canvas
        self.server = Server(canvas, now="fixture-tick")
        self.tablet = Replica(canvas, "fixture-tablet", now="t0")
        self._face_idx = 0
        self._body_idx = 0

    def make_sealed_work(self, label: str) -> dict[str, Any]:
        """Drag one character, seal it, and return work ids plus a bundle."""
        self._face_idx += 1
        self._body_idx += 1
        face = self.tablet.add_backdrop_part(
            "face", f"{label}-face-geom", f"{label}-face-color", f"bd-face-{self._face_idx}"
        )
        body = self.tablet.add_backdrop_part(
            "body", f"{label}-body-geom", f"{label}-body-color", f"bd-body-{self._body_idx}"
        )
        drag = self.tablet.drag(face, body, by=f"artist-{label}")
        assert drag["status"] == "accepted", drag
        seal = self.tablet.seal(drag["work_id"], by="teacher")
        assert seal["status"] == "sealed", seal
        bundle = self.tablet.export_bundle(created_at=f"seal-{label}")
        return {
            "work_id": drag["work_id"],
            "derivation_id": drag["derivation_id"],
            "seal_id": seal["seal_id"],
            "bundle": bundle,
        }

    def make_many(self, labels: list[str]) -> dict[str, dict[str, Any]]:
        return {label: self.make_sealed_work(label) for label in labels}
