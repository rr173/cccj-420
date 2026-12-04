"""Animal-sticker exchange backend.

Builds on the content-addressed stamped-work service (``sticker``):
physical stickers are prints of sealed works, students register deposited
stickers for exchange sessions, organizers open optimally packed exchange
orders, circles confirm and settle atomically, and counters scan items out
to their current owner.

Entry points:

* :class:`exchange.service.ExchangeService` — in-process, thread-safe API;
* ``python -m exchange.http`` — local HTTP server with the same operations;
* ``python -m exchange.demo`` — reproducible end-to-end scenario.
"""

from .service import ExchangeError, ExchangeService, SESSION_CAP
from .matching import optimal_plan

__all__ = ["ExchangeService", "ExchangeError", "SESSION_CAP", "optimal_plan"]
