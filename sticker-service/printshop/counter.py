"""Bridge between print-shop deliveries and the existing exchange counter.

A successful print-shop delivery hands the whole package to *the same*
print-shop consignment counter.  In the combined local backend that counter is
the exchange backend's deposit ledger: every generated physical item is
projected as a ``sticker_deposited`` record whose id is the print-shop item
id, whose sealed work is the cell's artwork and whose owner is the ordering
student.  Students can then use the unchanged existing entries:

* ``POST /claims`` at the counter to scan a package item out;
* exchange sessions/entries to swap those stickers.

The projection is driven by the print-shop journal's
``reservation_delivered`` event (live apply and restart replay alike), so the
two ledgers do not need a cross-service transaction: the delivery event is
the single atomic commit and the counter is its rebuildable projection.
"""

from __future__ import annotations

import os
from typing import Any, Mapping

from exchange.service import ExchangeService

from .service import PrintShopService


class ExchangeCounter:
    """Project delivered print-shop items into an :class:`ExchangeService`."""

    def __init__(self, exchange: ExchangeService, counter_name: str | None = None) -> None:
        self.exchange = exchange
        self.counter_name = counter_name

    def hand_over(self, *, delivery: Mapping[str, Any]) -> None:
        counter = self.counter_name or delivery["counter"]
        for item in delivery["items"]:
            # Same internal apply path used when an exchange journal replays a
            # sticker_deposited event; idempotent by globally unique item id.
            self.exchange._apply({  # noqa: SLF001 - projection into the counter ledger
                "type": "sticker_deposited",
                "sticker_id": item["id"],
                "work_id": item["work_id"],
                "owner": delivery["student"],
                "counter": counter,
                "seal_id": item.get("seal_id"),
            })


def open_combined(
    data_dir: str,
    *,
    canvas: str = "canvas-1",
    default_counter: str = "printshop-counter",
) -> tuple[ExchangeService, PrintShopService]:
    """Open the paired exchange counter + print-shop services.

    Replay order matters for restart: the exchange journal may contain
    scan-outs/exchange operations referencing print-shop generated item ids,
    whose deposit projection is owned by the print-shop delivery journal.
    We therefore construct the exchange service with replay deferred, replay
    the print-shop journal first (which projects every delivered package into
    the counter), and only then replay exchange-native history.  Both
    services share one lock and one stamped-work authority.
    """
    os.makedirs(data_dir, exist_ok=True)
    exchange = ExchangeService(data_dir, canvas=canvas, replay=False)
    printshop = PrintShopService(
        data_dir,
        canvas=canvas,
        lock=exchange.lock,
        sticker_server=exchange.sticker_server,
        counter=ExchangeCounter(exchange),
        default_counter=default_counter,
    )
    exchange.sticker_id_guard = printshop.guard_manual_sticker_id
    exchange.replay_journal()
    return exchange, printshop
