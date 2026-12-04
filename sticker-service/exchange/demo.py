"""Reproducible end-to-end scenario for the exchange backend.

Runs entirely in-process (no network) against a temporary data directory and
prints every step with its request id, so the whole fair can be replayed and
inspected.  It covers:

1. sealed works ingested from the original sticker service;
2. counter deposit of physical stickers (one work printed twice);
3. two sessions and preference entries (same sticker in both sessions);
4. organizer opening an optimally packed order and the reservation view;
5. one circle rejecting (release) and re-matching, another settling;
6. ownership transfer, stale entries elsewhere and counter scan-out;
7. idempotent retry with the same request id, and a conflict on reuse.

Run::

    python3 -m exchange.demo
"""

from __future__ import annotations

import json
import shutil
import tempfile

from exchange.fixtures import SealedWorkFactory
from exchange.service import ExchangeService


def line(title: str) -> None:
    print(f"\n=== {title} ===")


def show(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def main() -> None:
    data_dir = tempfile.mkdtemp(prefix="exchange-demo-")
    print(f"data directory: {data_dir}")
    svc = ExchangeService(data_dir, canvas="canvas-1")
    try:
        factory = SealedWorkFactory("canvas-1")
        works = factory.make_many(["fox", "bear", "owl", "deer"])
        wid = {label: info["work_id"] for label, info in works.items()}

        line("1. ingest sealed-work bundles from the drawing service")
        for label, info in works.items():
            res = svc.ingest_bundle(f"req-bundle-{label}", info["bundle"])
            print(f"{label}: {res['status']} work={wid[label]}")

        line("2. counter deposits: the fox work is printed into two stickers")
        svc.deposit_sticker("req-dep-fox-1", sticker_id="STK-FOX-1",
                            work_id=wid["fox"], owner="ann", counter="counter-north")
        svc.deposit_sticker("req-dep-fox-2", sticker_id="STK-FOX-2",
                            work_id=wid["fox"], owner="ann", counter="counter-north")
        svc.deposit_sticker("req-dep-bear", sticker_id="STK-BEAR",
                            work_id=wid["bear"], owner="ben", counter="counter-north")
        svc.deposit_sticker("req-dep-owl", sticker_id="STK-OWL",
                            work_id=wid["owl"], owner="cyra", counter="counter-south")
        svc.deposit_sticker("req-dep-deer", sticker_id="STK-DEER",
                            work_id=wid["deer"], owner="dan", counter="counter-south")
        show(svc.list_stickers())

        line("3. two sessions; ann registers the same fox sticker in both")
        morning = svc.create_session("req-session-morning", name="morning")["session"]["id"]
        afternoon = svc.create_session("req-session-afternoon", name="afternoon")["session"]["id"]
        svc.enter_session("req-enter-ann-m", session_id=morning, student="ann",
                          sticker_id="STK-FOX-1", prefs=[wid["bear"], wid["owl"]])
        svc.enter_session("req-enter-ben", session_id=morning, student="ben",
                          sticker_id="STK-BEAR", prefs=[wid["fox"]])
        svc.enter_session("req-enter-cyra", session_id=morning, student="cyra",
                          sticker_id="STK-OWL", prefs=[wid["fox"], wid["bear"]])
        svc.enter_session("req-enter-dan", session_id=morning, student="dan",
                          sticker_id="STK-DEER", prefs=[wid["owl"]])
        svc.enter_session("req-enter-ann-a", session_id=afternoon, student="ann",
                          sticker_id="STK-FOX-1", prefs=[wid["deer"], wid["owl"]])

        line("4. organizer opens the morning order (optimal packing)")
        order = svc.open_order("req-order-morning", session_id=morning)["order"]
        print(f"order {order['id']}: {len(order['circles'])} circle(s), "
              f"rank_sum={order['rank_sum']}")
        show(svc.get_order(order["id"]))
        print("reserved stickers cannot be collected:")
        try:
            svc.claim_sticker("req-claim-blocked", sticker_id="STK-FOX-1",
                              student="ann", counter="counter-north")
        except Exception as exc:  # noqa: BLE001 - demo narrative
            print(f"  -> {type(exc).__name__}: {exc}")

        line("5. confirmations, a rejection that cancels, then re-matching")
        first_circle = order["circles"][0]["id"]
        members = order["circles"][0]["members"]
        svc.confirm_circle("req-confirm-1", circle_id=first_circle, student=members[0])
        cancelled = svc.reject_circle("req-reject-1", circle_id=first_circle,
                                      student=members[1], reason="demo rejection")
        print(f"{cancelled['status']} by {cancelled['by']}; reservation released")
        show(svc.get_circle(first_circle))
        order2 = svc.open_order("req-order-morning-2", session_id=morning)["order"]
        print(f"re-matched order {order2['id']} with {len(order2['circles'])} circle(s)")

        line("6. settle every circle of the new order; items stay at counters")
        for circle in order2["circles"]:
            for i, student in enumerate(circle["members"]):
                res = svc.confirm_circle(
                    f"req-settle-{circle['id']}-{student}",
                    circle_id=circle["id"], student=student,
                )
                print(f"  {student}: {res['status']}")
        show(svc.get_order(order2["id"]))

        line("7. ownership moved; the afternoon entry is now stale and never revives")
        show(svc.get_session(afternoon))

        line("8. new owner scans the swapped sticker out at its holding counter")
        fox_view = svc.get_sticker("STK-FOX-1")["sticker"]
        new_owner = fox_view["owner"]
        receipt = svc.claim_sticker(
            "req-claim-fox", sticker_id="STK-FOX-1",
            student=new_owner, counter=fox_view["counter"],
        )
        show(receipt)
        print("old receipt stays queryable:")
        show(svc.get_receipt(receipt["receipt"]["id"]))

        line("9. idempotency: same request id + same content, then changed content")
        again = svc.deposit_sticker(
            "req-dep-owl", sticker_id="STK-OWL", work_id=wid["owl"],
            owner="cyra", counter="counter-south",
        )
        print(f"replayed answer carries replayed={again['replayed']}")
        try:
            svc.deposit_sticker(
                "req-dep-owl", sticker_id="STK-OTHER", work_id=wid["owl"],
                owner="cyra", counter="counter-south",
            )
        except Exception as exc:  # noqa: BLE001 - demo narrative
            print(f"  -> {type(exc).__name__}: {exc}")

        line("final snapshot")
        show(svc.snapshot())
    finally:
        svc.close()
        shutil.rmtree(data_dir, ignore_errors=True)
        print(f"\ncleaned up {data_dir}")


if __name__ == "__main__":
    main()
