"""Reproducible end-to-end narrative for the school print-shop backend.

Runs entirely in-process against a fresh temporary data directory using the
same combined wiring as ``python3 -m printshop.http`` (print-shop service +
the existing exchange counter sharing one lock and sealed-work authority).

The story covers every rule in the task:

1. sealed works come from the existing sticker-art service;
2. students place ordered reservations (whole-booking cancellation exists);
3. shortage aggregation deducts qualified stock and pending press cells;
4. the caller gives candidate layouts; the solver picks min cost -> min
   excess cells -> lex-smallest count vector;
5. an uncovered design is reported and no order is opened;
6. batch/out-of-order acceptance, duplicate no-op, opposite-verdict refusal;
7. a partly bad sheet creates a real reprint round;
8. stopping an order invalidates pending cells and refuses late acceptance;
9. FIFO predecessor retention gates delivery (later booking tried first);
10. delivered sets land in the existing consignment counter; the unchanged
    claim entry hands items to students; manual registration of print-shop
    item ids is refused;
11. request-id replay recovers the original answer; restart rebuilds everything.

Run::

    python3 -m printshop.demo
"""

from __future__ import annotations

import json
import shutil
import tempfile

from exchange.fixtures import SealedWorkFactory
from printshop.counter import open_combined
from printshop.service import PrintShopError


def line(title: str) -> None:
    print(f"\n=== {title} ===")


def show(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def main() -> None:
    data_dir = tempfile.mkdtemp(prefix="printshop-demo-")
    print(f"data directory: {data_dir} (fresh run; delete anytime)")

    factory = SealedWorkFactory("canvas-1")
    works = factory.make_many(["fox", "bear", "owl", "panda"])
    wid = {label: info["work_id"] for label, info in works.items()}

    exchange, ps = open_combined(data_dir, canvas="canvas-1")
    try:
        line("1. 接入现有贴纸画后端的已盖章作品（bundle 走原合并/盖章权威）")
        for label, info in works.items():
            res = exchange.ingest_bundle(f"demo-bundle-{label}", info["bundle"])
            print(f"{label:5s} sealed work {wid[label]}  (sealed count={len(res['sealed_works'])})")

        line("2. 学生预订（seq 即登记顺序；交入柜台前可整份取消）")
        r_ann = ps.register_reservation(
            "demo-r-ann", student="ann",
            items={wid["fox"]: 2, wid["bear"]: 1},
        )["reservation"]
        r_ben = ps.register_reservation(
            "demo-r-ben", student="ben",
            items={wid["fox"]: 1, wid["owl"]: 1},
        )["reservation"]
        r_cyra = ps.register_reservation(
            "demo-r-cyra", student="cyra",
            items={wid["panda"]: 1},
        )["reservation"]
        print(f"ann  seq={r_ann['seq']} {r_ann['id']}  fox x2 + bear x1")
        print(f"ben  seq={r_ben['seq']} {r_ben['id']}  fox x1 + owl x1")
        print(f"cyra seq={r_cyra['seq']} {r_cyra['id']}  panda x1")

        line("3. 汇总实际缺口（未取消/未交付需求 - 合格实物 - 待验收格子，下限 0）")
        shortage = ps.shortage()
        show(shortage)

        layouts = [
            {"layout_no": 1, "label": "L1 三联",
             "cells": [wid["fox"], wid["fox"], wid["bear"]],
             "setup_fee": 0, "sheet_cost": 3},
            {"layout_no": 2, "label": "L2 双联",
             "cells": [wid["fox"], wid["owl"]],
             "setup_fee": 2, "sheet_cost": 1},
            {"layout_no": 3, "label": "L3 单格省费",
             "cells": [wid["panda"]],
             "setup_fee": 0, "sheet_cost": 2},
            {"layout_no": 4, "label": "L4 熊猫八格（同价但多出 3 个废格）",
             "cells": [wid["panda"]] * 4,
             "setup_fee": 0, "sheet_cost": 2},
        ]

        line("4. 先用缺熊猫版式的候选集试排：报告欠缺款式且不开单")
        try:
            ps.create_print_order("demo-o-bad", layouts=layouts[:2])
        except PrintShopError as exc:
            print("refused:", json.dumps(exc.to_dict(), ensure_ascii=False))
        print("orders so far:", len(ps.list_orders()["orders"]))

        line("5. 调用方给出完整候选版式；求解器按 费用 -> 超缺口格数 -> 编号向量字典序 选优")
        preview = ps.preview_plan(layouts=layouts)
        plan = preview["plan"]
        print("chosen count vector (layout_no 1..4):", plan["count_vector"])
        print("cost:", plan["total_cost"],
              "= setup", plan["setup_total"], "+ paper", plan["paper_total"],
              "| cells:", plan["total_cells"], "| gap:", plan["gap_total"],
              "| excess:", plan["excess_cells"])
        print("note: panda uses L3 x1 (cost 2, excess 0) over L4 x1 (same cost, excess 3)")

        opened = ps.create_print_order("demo-o1", layouts=layouts)
        order = opened["order"]
        oid = order["id"]
        print(f"print order {oid} opened; sheets={order['sheet_count']}; "
              f"each sheet fixes layout/paper/cell identity:")
        for sheet in ps.get_order(oid)["order"]["sheets"]:
            cells = ", ".join(f"格{c['cell_no']}={c['work_id'][-6:]}" for c in sheet["cells"])
            print(f"  纸张编号 {sheet['sheet_no']} -> 版式编号 {sheet['layout_no']}: {cells}")

        line("6. 分批、乱序验收；第 2 张纸的第 1 格（fox）印坏记废品")
        reports = [
            {"sheet_no": 3, "cell_no": 1, "verdict": "qualified"},  # panda, reported first
            {"sheet_no": 2, "cell_no": 2, "verdict": "qualified"},  # owl
            {"sheet_no": 1, "cell_no": 3, "verdict": "qualified"},  # bear
            {"sheet_no": 1, "cell_no": 2, "verdict": "qualified"},  # fox
            {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"},  # fox
            {"sheet_no": 2, "cell_no": 1, "verdict": "waste"},      # fox broken
        ]
        acc = ps.accept_cells("demo-acc-1", order_id=oid, reports=reports)
        print(f"accepted={acc['accepted']} qualified={acc['qualified']} waste={acc['waste']}")

        line("7. 同格重复上报同结果无效；改报相反结果被拒")
        dup = ps.accept_cells("demo-acc-dup", order_id=oid, reports=[
            {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"}
        ])
        print("repeat same verdict ->", dup["results"][0]["effect"],
              "item:", dup["results"][0]["item_id"])
        try:
            ps.accept_cells("demo-acc-conflict", order_id=oid, reports=[
                {"sheet_no": 1, "cell_no": 1, "verdict": "waste"}
            ])
        except PrintShopError as exc:
            print("opposite verdict refused:", exc.code, "-", exc.message)

        line("8. 废品使 fox 出现 1 枚真实缺口；先开一张补印单又停印 -> 待验格失效、迟到验收拒绝")
        gap_after_defect = ps.shortage()
        print("shortage after the bad cell:")
        show([r for r in gap_after_defect["shortage"] if r["gap"] > 0])
        o_stop = ps.create_print_order("demo-o-stop", layouts=[
            {"layout_no": 10, "cells": [wid["fox"]], "setup_fee": 0, "sheet_cost": 1}
        ])["order"]
        stop_res = ps.stop_order("demo-stop", order_id=o_stop["id"], reason="临时停印")
        print("stop:", stop_res)
        try:
            ps.accept_cells("demo-acc-late", order_id=o_stop["id"], reports=[
                {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"}
            ])
        except PrintShopError as exc:
            print("late acceptance refused:", exc.code)

        line("9. 按实际缺货再补印一张 fox 并验收合格")
        o_reprint = ps.create_print_order("demo-o-reprint", layouts=[
            {"layout_no": 11, "cells": [wid["fox"]], "setup_fee": 0, "sheet_cost": 1}
        ])["order"]
        re_acc = ps.accept_cells("demo-acc-reprint", order_id=o_reprint["id"], reports=[
            {"sheet_no": 1, "cell_no": 1, "verdict": "qualified"}
        ])
        print("reprint qualified item:", re_acc["results"][0]["item_id"])
        print("final shortage:", [(r["work_id"][-6:], r["gap"])
                                 for r in ps.shortage()["shortage"] if r["gap"] > 0] or "无缺口")

        line("10. 发放：先办登记最晚的 cyra，系统仍先为 ann/ben 逐款保留，余下才凑齐 cyra 套包")
        d_cyra = ps.deliver_reservation("demo-d-cyra", reservation_id=r_cyra["id"])["delivery"]
        print("cyra package:", [(l["work_id"][-6:], l["item_ids"]) for l in d_cyra["package"]])
        print("FIFO predecessor retention audited for cyra:")
        for hold in d_cyra["predecessor_holds"]:
            print(f"  seq={hold['seq']} {hold['student']}: "
                  + ", ".join(f"{w[-6:]} -> {ids}" for w, ids in hold["retained"].items()))

        d_ann = ps.deliver_reservation("demo-d-ann", reservation_id=r_ann["id"])["delivery"]
        d_ben = ps.deliver_reservation("demo-d-ben", reservation_id=r_ben["id"])["delivery"]
        print("ann delivered items:", [item_id for line in d_ann["package"] for item_id in line["item_ids"]])
        print("ben delivered items:", [item_id for line in d_ben["package"] for item_id in line["item_ids"]])

        line("11. 整套实物进入同一个印房寄存柜台（现有 exchange 柜台台账），归学生所有")
        stickers = exchange.list_stickers()["stickers"]
        for st in stickers:
            print(f"  {st['id']}  work={st['work'][-6:]}  owner={st['owner']}  "
                  f"counter={st['counter']}  status={st['status']}")
        print("reservation <-> item mapping queryable via GET /reservations/{id} and /deliveries/{id}")

        line("12. 学生沿用现有领取入口扫码（POST /claims）")
        bear_item = next(
            line["item_ids"][0]
            for line in d_ann["package"]
            if line["work_id"] == wid["bear"]
        )
        claim = exchange.claim_sticker(
            "demo-claim-ann-bear", sticker_id=bear_item, student="ann",
            counter="printshop-counter",
        )
        print("claim receipt:", claim["receipt"]["id"], "status:", claim["status"])

        line("13. 印房生成的实物号不能被人工寄存入口另行登记")
        fox_generated = d_ann["package"][0]["item_ids"][0]
        try:
            exchange.deposit_sticker(
                "demo-manual-guard", sticker_id=fox_generated, work_id=wid["fox"],
                owner="stranger", counter="printshop-counter",
            )
        except PrintShopError as exc:
            print("manual registration refused:", exc.code)

        line("14. 丢失的成功应答可凭原请求号找回（同号同内容重送 -> 原应答 + replayed）")
        replay = ps.deliver_reservation("demo-d-ann", reservation_id=r_ann["id"])
        print("replay demo-d-ann -> replayed =", replay["replayed"],
              "| delivery id =", replay["delivery"]["id"])

        line("15. 重启：关闭后用同一数据目录按组合引导重开，状态/投影/回执全部恢复")
        ps.close()
        exchange.close()
        exchange2, ps2 = open_combined(data_dir, canvas="canvas-1")
        print("reservations after restart:",
              [(r["student"], r["status"]) for r in ps2.list_reservations()["reservations"]])
        print("counter stickers after restart:", len(exchange2.list_stickers()["stickers"]),
              "| receipts:", len(exchange2.list_receipts()["receipts"]))
        print("replayed answer after restart:",
              ps2.deliver_reservation("demo-d-ann", reservation_id=r_ann["id"])["replayed"])
        ps2.close()
        exchange2.close()
        shutil.rmtree(data_dir, ignore_errors=True)
        print("\nDEMO COMPLETE. 复跑：python3 -m printshop.demo")
        print("HTTP 入口：python3 -m printshop.http --data-dir ./printshop-data --port 8090")
        print("测试：python3 -m unittest discover -s tests -p 'test_printshop_*.py' -v")
    finally:
        # Only reached on an unexpected failure before the clean restart block.
        try:
            ps.close()
        except Exception:
            pass
        try:
            exchange.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
