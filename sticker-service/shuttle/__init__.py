"""School shuttle-transfer backend (校车调拨).

Built on top of the existing print-shop + exchange combined backend: every
physical sticker in the exchange consignment ledger — both manually
deposited stickers and print-shop delivered items — can be moved between
campus counters on registered one-way bus trips.

The package owns:

* **trips** — duty-officer registered one-way legs with unique ids, origin
  /destination counters, registered departure/arrival business minutes
  (arrival strictly later) and a carried-item capacity;
* **business clock** — minutes starting at 0, advanced monotonically by
  the duty officer;
* **transfer applications** — an owner asks to move one sticker (that is
  neither claimed nor exchange-reserved and has no unfinished transfer) to
  a different counter with a latest acceptable arrival minute;
* **route planning** — exact enumeration of feasible scheduled paths using
  only scheduled, non-stopped trips with free seats, connecting at the same
  counter with ``prev.arrive <= next.depart`` (same-minute connections
  allowed), choosing by ``(earliest arrival, fewest legs, lex-smallest
  trip-id sequence)``; acceptance occupies one seat on every leg;
* **departure / loading manifest / sign-off** — departure is processed at
  the registered minute and emits the durable loading list; only stickers
  actually at the origin counter and due for that leg load; arrival
  counters sign for each loaded item at/after the registered arrival
  minute;
* **seat release and re-routing** — booked but unloaded items at departure,
  stickers on stopped not-yet-departed trips and bookings whose departure
  minute the clock has crossed release every still-unloaded leg; loaded
  stickers stay in transit until signed; a sticker back at a counter can
  re-route against the original deadline or cancel;
* **integration** — an unfinished transfer blocks scan-out, new exchange
  entries and inclusion in new exchange orders (old entries stay active and
  are judged again after the transfer ends); completion moves the exchange
  ledger counter to the target so the unchanged ``/claims`` entry hands the
  sticker to its unchanged owner.

Persistence, request-id idempotency, shared-lock serialisation and restart
replay follow the established ``exchange`` / ``printshop`` conventions.
"""

from .service import ShuttleError, ShuttleService

__all__ = ["ShuttleService", "ShuttleError"]
