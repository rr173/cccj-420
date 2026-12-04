"""Reproducible end-to-end narrative for the school shuttle-transfer service.

Runs entirely in-process against a fresh temporary data directory using the
same full combined wiring as ``python3 -m printshop.http`` (print-shop +
exchange counter + shuttle sharing one lock and stamped-work authority).

The story follows one monotonic business-minute timeline and exercises:

1. manual counter deposits *and* a print-shop delivered item are both
   transferable;
2. trip registration validation (arrival later than departure, unique ids);
3. route choice by earliest arrival -> fewest legs -> lex trip-id sequence,
   with one seat occupied on every leg at acceptance;
4. an open transfer blocks scan-out / new entries; an old exchange entry is
   deferred (not stale) while a circle of the other students opens;
5. the clock/departure/manifest/sign-off choreography, including a
   same-minute connection and early/late sign-off rules;
6. a booked sticker that fails to load because the previous leg was not
   signed releases all its unloaded legs; the surviving loaded leg is
   signed at an intermediate counter and the sticker re-routes under the
   original deadline;
7. stopping a future trip releases every unloaded leg; cancellation returns
   the item to the counter that holds it;
8. jumping the clock past a registered departure releases the booking; a
   new trip enables re-routing;
9. completion projects the counter into the existing exchange ledger so the
   unchanged ``/claims`` scan works at the target counter;
10. request-id replay and clean restart recover clock, trips, manifests,
    seats, locations and the original success answers.

Run::

    python3 -m shuttle.demo
"""

from __future__ import annotations

import json
import shutil
import tempfile

from exchange.fixtures import SealedWorkFactory
from exchange.service import ExchangeError
from shuttle.bootstrap import open_full
from shuttle.service import ShuttleError


def line(title: str) -> None:
    print(f"\n=== {title} ===")


def say(text: str) -> None:
    print(text)


def show(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def expect_error(fn, code: str) -> None:
    try:
        fn()
    except (ShuttleError, ExchangeError) as exc:
        assert exc.code == code, f"expected {code}, got {exc.code}: {exc.message}"
        print(f"  refused as {exc.code}: {exc.message}")
        return
    raise AssertionError(f"expected error {code}")


def main() -> None:
    data_dir = tempfile.mkdtemp(prefix="shuttle-demo-")
    print(f"data directory: {data_dir} (fresh run; delete anytime)")

    factory = SealedWorkFactory("canvas-1")
    work = factory.make_many(["fox"])["fox"]
    wid = work["work_id"]

    ex, ps, sh = open_full(data_dir, canvas="canvas-1")
    try:
        line("0. 接入已盖章作品；人工寄存两枚贴纸（exchange 柜台台账）")
        ex.ingest_bundle("demo-bundle-fox", work["bundle"])
        ex.deposit_sticker("demo-dep-ann", sticker_id="STK-ANN", work_id=wid,
                           owner="ann", counter="north")
        ex.deposit_sticker("demo-dep-ben", sticker_id="STK-BEN", work_id=wid,
                           owner="ben", counter="north")
        ex.deposit_sticker("demo-dep-cyra", sticker_id="STK-CYRA", work_id=wid,
                           owner="cyra", counter="north")
        ex.deposit_sticker("demo-dep-bob", sticker_id="STK-BOB", work_id=wid,
                           owner="ben", counter="north")
        ex.deposit_sticker("demo-dep-dana", sticker_id="STK-DANA", work_id=wid,
                           owner="dana", counter="north")
        ex.deposit_sticker("demo-dep-eli", sticker_id="STK-ELI", work_id=wid,
                           owner="eli", counter="north")
        say("manual deposits at counter 'north': STK-ANN(ann), STK-BEN(ben), "
            "STK-CYRA(cyra), STK-BOB(ben), STK-DANA(dana), STK-ELI(eli)")

        line("1. 交换会旧报名：三人同场报名（调拨期间 ann 的报名应被暂缓而非失效）")
        session = ex.create_session("demo-session", name="morning-fair")["session"]
        sid = session["id"]
        ex.enter_session("demo-e-ann", session_id=sid, student="ann",
                          sticker_id="STK-ANN", prefs=[wid])
        ex.enter_session("demo-e-ben", session_id=sid, student="ben",
                          sticker_id="STK-BEN", prefs=[wid])
        ex.enter_session("demo-e-cyra", session_id=sid, student="cyra",
                          sticker_id="STK-CYRA", prefs=[wid])
        say(f"session {sid} with 3 active entries")

        line("2. 值班员登记趟次（起讫柜台 / 发车分钟 / 到站分钟 / 承运枚数）")
        sh.register_trip("demo-rt1", trip_id="T1", from_counter="north",
                         to_counter="central", depart_minute=10, arrive_minute=20, capacity=2)
        sh.register_trip("demo-rt2", trip_id="T2", from_counter="central",
                         to_counter="south", depart_minute=20, arrive_minute=30, capacity=2)
        sh.register_trip("demo-rt3", trip_id="T3", from_counter="north",
                         to_counter="south", depart_minute=12, arrive_minute=35, capacity=1)
        expect_error(
            lambda: sh.register_trip("demo-rt-bad", trip_id="T-BAD",
                                      from_counter="A", to_counter="B",
                                      depart_minute=20, arrive_minute=20, capacity=1),
            "bad_request",
        )
        expect_error(
            lambda: sh.register_trip("demo-rt1-dup", trip_id="T1",
                                      from_counter="A", to_counter="B",
                                      depart_minute=1, arrive_minute=2, capacity=1),
            "trip_exists",
        )

        line("3. ann 申请 STK-ANN 北->南，最晚 35 分钟到站")
        applied = sh.apply_transfer(
            "demo-x-ann", sticker_id="STK-ANN", target_counter="south",
            latest_arrive_minute=35, student="ann",
        )
        assert applied["status"] == "accepted", applied
        say(f"chosen route: {' -> '.join(applied['route']['trip_ids'])} "
            f"(predicted arrival minute {applied['arrival_minute']}, "
            f"{applied['leg_count']} leg(s))")
        say("T1+T2 预计 30 分到站，优于直达 T3 的 35 分（即使 T3 只有 1 趟，"
            "第一目标最早到达优先）；受理即占住 T1/T2 各 1 个余位")
        show(applied["route"])
        tid_ann = applied["transfer"]["id"]
        assert sh.get_trip("T1")["trip"]["seat_counts"]["reserved"] == 1
        assert sh.get_trip("T2")["trip"]["seat_counts"]["reserved"] == 1

        line("4. 受理后约束生效：扫码领取被拒；开交换单时 ann 的旧报名暂缓保留")
        expect_error(
            lambda: ex.claim_sticker("demo-claim-blocked", sticker_id="STK-ANN",
                                     student="ann", counter="north"),
            "sticker_in_transfer",
        )
        opened = ex.open_order("demo-order", session_id=sid)
        members = sorted(m for c in opened["order"]["circles"] for m in c["members"])
        say(f"open order circle members: {members} (ben<->cyra 成圈)")
        say(f"deferred entries: {opened['deferred_entries']}；"
            f"excluded(stale): {opened['excluded_entries']}")
        assert members == ["ben", "cyra"]
        assert len(opened["deferred_entries"]) == 1 and opened["excluded_entries"] == []
        ann_entry = next(e for e in ex.sessions[sid]["entries"].values()
                         if e["student"] == "ann")
        assert ann_entry["status"] == "active"
        say("ann 的报名仍是 active：调拨结束后按原归属资格重新判断，不会变 stale")

        line("5. 业务分钟推进到 10，T1 准点发车并当场生成装车清单")
        sh.advance_clock("demo-clk-10", minute=10)
        dep1 = sh.depart_trip("demo-dep-T1", trip_id="T1")
        say(f"T1 manifest: loaded={dep1['loaded']} not_loaded={dep1['not_loaded']}")
        assert dep1["loaded"] == 1
        expect_error(
            lambda: sh.sign_off("demo-sign-early", trip_id="T1",
                                sticker_id="STK-ANN", counter="central"),
            "signoff_before_arrival",
        )

        line("6. 推进到 20：central 逐件签收 T1；同一分钟接 T2 发车")
        sh.advance_clock("demo-clk-20", minute=20)
        sign1 = sh.sign_off("demo-sign-T1", trip_id="T1", sticker_id="STK-ANN",
                            counter="central")
        say(f"T1 sign-off at minute {sign1['signoff']['minute']} -> "
            f"transfer status {sign1['transfer_status']}")
        dep2 = sh.depart_trip("demo-dep-T2", trip_id="T2")
        assert dep2["loaded"] == 1
        say("same-minute connection allowed: T1 arrived (registered 20) and "
            "T2 departs at 20 after the physical sign-off")

        line("7. 推进到 30，south 签收 T2 -> 调拨完成；沿用原扫码入口在目标柜台领取")
        sh.advance_clock("demo-clk-30", minute=30)
        sign2 = sh.sign_off("demo-sign-T2", trip_id="T2", sticker_id="STK-ANN",
                            counter="south")
        assert sign2["status"] == "completed", sign2
        loc = sh.get_sticker_location("STK-ANN")
        say(f"location now: {loc['location']} (transfer_id={loc['transfer_id']})")
        assert loc["location"] == {"kind": "counter", "counter": "south"}
        claim_ann = ex.claim_sticker("demo-claim-ann", sticker_id="STK-ANN",
                                     student="ann", counter="south")
        assert claim_ann["status"] == "claimed"
        say(f"existing /claims at south -> receipt {claim_ann['receipt']['id']} "
            f"（owner 全程不变，途中仍归 ann）")
        replay = sh.apply_transfer("demo-x-ann", sticker_id="STK-ANN",
                                    target_counter="south", latest_arrive_minute=35,
                                    student="ann")
        assert replay["replayed"] and replay["transfer"]["id"] == tid_ann
        say("same request id resend -> original acceptance answer with replayed=true")

        line("8. 场景 B：前一程未签收导致下一程未能装车 -> 释放未装座位 -> 重新订路")
        sh.register_trip("demo-rt4", trip_id="T4", from_counter="north",
                         to_counter="hub", depart_minute=40, arrive_minute=50, capacity=2)
        sh.register_trip("demo-rt5", trip_id="T5", from_counter="hub",
                         to_counter="south", depart_minute=50, arrive_minute=60, capacity=2)
        bob = sh.apply_transfer("demo-x-bob", sticker_id="STK-BOB",
                                target_counter="south", latest_arrive_minute=70)
        assert bob["status"] == "accepted"
        tid_bob = bob["transfer"]["id"]
        sh.advance_clock("demo-clk-40", minute=40)
        sh.depart_trip("demo-dep-T4", trip_id="T4")
        sh.advance_clock("demo-clk-50", minute=50)
        # Deliberately do NOT sign T4 before T5's departure at minute 50.
        dep5 = sh.depart_trip("demo-dep-T5", trip_id="T5")
        entry = dep5["trip"]["manifest"][0]
        say(f"T5 manifest for STK-BOB: loaded={entry['loaded']} reason={entry['reason']}")
        assert entry["loaded"] is False and entry["reason"] == "preceding_leg_not_signed"
        say("rule 1: 发车时未能装车的预订件释放全部尚未装车的行程座位；"
            "T4 已装车，仍在途")
        assert sh.get_trip("T5")["trip"]["seat_counts"]["released"] == 1
        assert sh.get_trip("T4")["trip"]["seat_counts"]["loaded"] == 1
        sh.sign_off("demo-sign-T4", trip_id="T4", sticker_id="STK-BOB", counter="hub")
        tr_bob = sh.get_transfer(tid_bob)["transfer"]
        assert tr_bob["status"] == "awaiting_route", tr_bob["status"]
        say("T4 在 hub 签收（中间柜台只结束这一程）；无后续路线 -> awaiting_route")
        sh.register_trip("demo-rt6", trip_id="T6", from_counter="hub",
                         to_counter="south", depart_minute=55, arrive_minute=65, capacity=2)
        reroute = sh.reroute_transfer("demo-rr-bob", transfer_id=tid_bob)
        assert reroute["status"] == "rerouted", reroute
        say(f"re-route under ORIGINAL deadline 70 -> {reroute['route']['trip_ids']} "
            f"(attempt {reroute['transfer']['attempt']})")
        sh.advance_clock("demo-clk-55", minute=55)
        sh.depart_trip("demo-dep-T6", trip_id="T6")
        sh.advance_clock("demo-clk-65", minute=65)
        done_bob = sh.sign_off("demo-sign-T6", trip_id="T6", sticker_id="STK-BOB",
                               counter="south")
        assert done_bob["status"] == "completed"
        ex.claim_sticker("demo-claim-bob", sticker_id="STK-BOB", student="ben",
                         counter="south")
        say("STK-BOB 经新路线抵达 south 并由 ben 扫码领取")

        line("9. 场景 C1：未发车趟次停运 -> 全部未装座位释放 -> 柜台取消，实物归该柜台")
        sh.register_trip("demo-rt7", trip_id="T7", from_counter="north",
                         to_counter="east", depart_minute=70, arrive_minute=80, capacity=2)
        sh.register_trip("demo-rt8", trip_id="T8", from_counter="east",
                         to_counter="south", depart_minute=80, arrive_minute=90, capacity=2)
        dana = sh.apply_transfer("demo-x-dana", sticker_id="STK-DANA",
                                 target_counter="south", latest_arrive_minute=100)
        tid_dana = dana["transfer"]["id"]
        stopped = sh.stop_trip("demo-stop-T8", trip_id="T8", reason="校车检修")
        say(f"stop T8 released legs per transfer: "
            f"{[(r['transfer_id'][:10], r['released_legs']) for r in stopped['released']]}")
        assert stopped["released"][0]["released_legs"] == 2
        assert sh.get_transfer(tid_dana)["transfer"]["status"] == "awaiting_route"
        cancelled = sh.cancel_transfer("demo-cx-dana", transfer_id=tid_dana)
        assert cancelled["status"] == "cancelled" and cancelled["counter"] == "north"
        ex.claim_sticker("demo-claim-dana", sticker_id="STK-DANA", student="dana",
                         counter="north")
        say("cancel while at north -> STK-DANA 归 north 保管，原扫码入口在 north 领取成功")

        line("10. 场景 C2：业务时间越过所订未发趟次发车分钟 -> 座位释放 -> 新趟次重订")
        sh.register_trip("demo-rt9", trip_id="T9", from_counter="north",
                         to_counter="south", depart_minute=70, arrive_minute=80, capacity=1)
        eli = sh.apply_transfer("demo-x-eli", sticker_id="STK-ELI",
                                target_counter="south", latest_arrive_minute=100)
        tid_eli = eli["transfer"]["id"]
        adv = sh.advance_clock("demo-clk-71", minute=71)
        assert adv["released"][0]["reason"] == "clock_crossed_departure"
        say(f"clock 65 -> 71 crossed T9 depart 70; released: {adv['released']}")
        assert sh.get_transfer(tid_eli)["transfer"]["status"] == "awaiting_route"
        expect_error(
            lambda: sh.advance_clock("demo-clk-back", minute=50),
            "clock_monotonic",
        )
        sh.register_trip("demo-rt10", trip_id="T10", from_counter="north",
                         to_counter="south", depart_minute=72, arrive_minute=78, capacity=1)
        rr_eli = sh.reroute_transfer("demo-rr-eli", transfer_id=tid_eli)
        assert rr_eli["status"] == "rerouted"
        sh.advance_clock("demo-clk-72", minute=72)
        sh.depart_trip("demo-dep-T10", trip_id="T10")
        sh.advance_clock("demo-clk-78", minute=78)
        sh.sign_off("demo-sign-T10", trip_id="T10", sticker_id="STK-ELI", counter="south")
        ex.claim_sticker("demo-claim-eli", sticker_id="STK-ELI", student="eli",
                         counter="south")
        say("STK-ELI 改乘 T10 完成调拨并在 south 领取")

        line("11. 场景 D：印房发放的实物（PSITEM-*）同样可调拨")
        reg = ps.register_reservation("demo-r-ann", student="ann",
                                      items={wid: 1})
        rid = reg["reservation"]["id"]
        print_order = ps.create_print_order("demo-po", layouts=[
            {"layout_no": 1, "cells": [wid], "setup_fee": 0, "sheet_cost": 1},
        ])["order"]
        ps.accept_cells("demo-accept", order_id=print_order["id"], reports=[
            {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"},
        ])
        delivery = ps.deliver_reservation("demo-deliver", reservation_id=rid)
        ps_item = delivery["delivery"]["package"][0]["item_ids"][0]
        assert ex.stickers[ps_item]["counter"] == "printshop-counter"
        say(f"print-shop item {ps_item} delivered into printshop-counter, owner ann")
        sh.register_trip("demo-rt-ps", trip_id="T-PS",
                          from_counter="printshop-counter", to_counter="library",
                          depart_minute=80, arrive_minute=85, capacity=1)
        ps_x = sh.apply_transfer("demo-x-ps", sticker_id=ps_item,
                                 target_counter="library", latest_arrive_minute=90)
        assert ps_x["status"] == "accepted", ps_x
        sh.advance_clock("demo-clk-80", minute=80)
        sh.depart_trip("demo-dep-ps", trip_id="T-PS")
        sh.advance_clock("demo-clk-85", minute=85)
        ps_done = sh.sign_off("demo-sign-ps", trip_id="T-PS", sticker_id=ps_item,
                              counter="library")
        assert ps_done["status"] == "completed"
        ps_claim = ex.claim_sticker("demo-claim-ps", sticker_id=ps_item,
                                    student="ann", counter="library")
        assert ps_claim["status"] == "claimed"
        say("PSITEM 经 T-PS 调到 library，沿用 /claims 在 library 领取成功")

        line("12. 重启：同一数据目录按组合引导重开，全部状态/清单/占位/应答一致")
        sh.close()
        ps.close()
        ex.close()
        ex2, ps2, sh2 = open_full(data_dir, canvas="canvas-1")
        try:
            assert sh2.get_clock()["minute"] == 85
            trips = {t["id"]: t for t in sh2.list_trips()["trips"]}
            assert trips["T2"]["status"] == "departed"
            assert len(trips["T2"]["manifest"]) == 1
            assert trips["T2"]["seat_counts"]["signed"] == 1
            assert trips["T8"]["status"] == "stopped"
            transfers = {t["id"]: t for t in sh2.list_transfers()["transfers"]}
            statuses = {t["sticker_id"]: t["status"] for t in transfers.values()}
            say(f"restored clock=85; trips={len(trips)}; transfers={len(transfers)}")
            say(f"transfer terminal states: {json.dumps(statuses, ensure_ascii=False, sort_keys=True)}")
            assert statuses["STK-ANN"] == "completed"
            assert statuses["STK-BOB"] == "completed"
            assert statuses["STK-DANA"] == "cancelled"
            assert statuses["STK-ELI"] == "completed"
            assert statuses[ps_item] == "completed"
            # The original acceptance answer is still retrievable.
            replay = sh2.apply_transfer("demo-x-ann", sticker_id="STK-ANN",
                                         target_counter="south", latest_arrive_minute=35,
                                         student="ann")
            assert replay["replayed"] and replay["transfer"]["id"] == tid_ann
            say("restart replay of demo-x-ann -> original answer with replayed=true")
            say(f"exchange ledger stickers after restart: "
                f"{len(ex2.list_stickers()['stickers'])}; "
                f"receipts: {len(ex2.list_receipts()['receipts'])}")
        finally:
            sh2.close()
            ps2.close()
            ex2.close()
        shutil.rmtree(data_dir, ignore_errors=True)

        print("\nDEMO COMPLETE. 复跑：python3 -m shuttle.demo")
        print("本地 API（组合后端，含印房+交换+调拨）：")
        print("  python3 -m printshop.http --data-dir ./combined-data --port 8090")
        print("仅交换+调拨：python3 -m shuttle.http --data-dir ./shuttle-data --port 8092")
        print("测试：python3 -m unittest tests.test_shuttle_routes tests.test_shuttle_service "
              "tests.test_shuttle_http -v")
    finally:
        # Only reached on an unexpected failure before the clean restart block.
        for closer in (lambda: sh.close(), lambda: ps.close(), lambda: ex.close()):
            try:
                closer()
            except Exception:
                pass


if __name__ == "__main__":
    main()
