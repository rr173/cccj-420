"""Composition root for the shuttle service.

Two wirings are provided:

* :func:`attach_shuttle` — add the shuttle authority to an already opened
  exchange counter (or the print-shop combined bootstrap from
  :func:`printshop.counter.open_combined`).  The shuttle shares the exchange
  lock and installs its unfinished-transfer predicate as the exchange
  claim/entry guard.  The shuttle journal is replayed *after* the exchange
  journal so its counter-location projections win.
* :func:`open_shuttle_only` — exchange counter + shuttle without the
  print-shop subsystem (the ``python3 -m shuttle.http`` entry).
* :func:`open_full` — the complete stack: print-shop + exchange + shuttle,
  used by the shuttle demo and available to tests.
"""

from __future__ import annotations

from typing import Any

from exchange.service import ExchangeService
from printshop.counter import open_combined

from .service import ShuttleService


def attach_shuttle(
    exchange: ExchangeService,
    data_dir: str,
    *,
    canvas: str = "canvas-1",
) -> ShuttleService:
    """Construct (and replay) the shuttle service against ``exchange``."""
    shuttle = ShuttleService(data_dir, exchange=exchange, lock=exchange.lock, canvas=canvas)
    exchange.transfer_blocker = shuttle.has_unfinished_transfer  # type: ignore[attr-defined]
    return shuttle


def open_shuttle_only(
    data_dir: str,
    *,
    canvas: str = "canvas-1",
) -> tuple[ExchangeService, ShuttleService]:
    """Open the exchange counter (replaying its journal) plus shuttle."""
    exchange = ExchangeService(data_dir, canvas=canvas)
    shuttle = attach_shuttle(exchange, data_dir, canvas=canvas)
    return exchange, shuttle


def open_full(
    data_dir: str,
    *,
    canvas: str = "canvas-1",
    default_counter: str = "printshop-counter",
) -> tuple[ExchangeService, Any, ShuttleService]:
    """Open print-shop + exchange (combined bootstrap) and attach shuttle."""
    exchange, printshop = open_combined(
        data_dir, canvas=canvas, default_counter=default_counter
    )
    shuttle = attach_shuttle(exchange, data_dir, canvas=canvas)
    return exchange, printshop, shuttle
