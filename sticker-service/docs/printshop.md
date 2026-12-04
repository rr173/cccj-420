# 学校印房补印后端 — 操作说明

在现有内容寻址贴纸画服务（`sticker`：作品/盖章权威）与动物贴纸交换后端
（`exchange`：寄存柜台、扫码领取、交换场次）之上，`printshop` 包实现学校
印房的「汇总订套 → 按实际缺货排印 → 格子验收 → 停印/补印 → 按登记顺序
发放入柜台」闭环。纯 Python 标准库，无第三方依赖；持久化、请求号幂等、
并发串行化、重启恢复全部沿用 `exchange` 包已验证的约定。

- 领域规则与优化器原理见本文 §3–§5；
- 与现有领取/交换入口的衔接见 §6；
- 完整路由与 curl 示例见 §7；
- 可复跑用例索引见 §10。

## 1. 本地运行

```bash
cd sticker-service

# 组合后端（推荐）：一个端口同时提供印房路由 + 现有 exchange 全部路由
# 数据落在 ./printshop-data 下的 printshop.journal 与 exchange.journal
python3 -m printshop.http --data-dir ./printshop-data --port 8090

# 只跑印房（自带盖章权威与内存柜台，用于隔离调试）
python3 -m printshop.http --printshop-only --data-dir ./printshop-only-data --port 8091

# 不启服务、一条命令复跑完整叙事（临时目录，结束自动清理）
python3 -m printshop.demo

# 印房全部测试（求解器对拍 + 服务 + HTTP/并发/重启）
python3 -m unittest tests.test_printshop_solver tests.test_printshop_service tests.test_printshop_http -v

# 全仓库测试（含原有 sticker / exchange，共 119 个）
python3 -m unittest discover -s tests
```

组合后端启动后：

- 印房接口前缀就是下列路径（`/reservations`、`/print-orders`、…）；
- 现有接口路径完全不变：`/bundles`、`/stickers`、`/claims`、`/sessions`、
  `/entries`、`/orders`、`/circles/...`、`/receipts`、`/snapshot`；
- 两个子系统共用一把可重入锁、同一个 `sticker.Server` 盖章权威；
- 印房发放的实物以印房实物号作为 `sticker_id` 投影进 exchange 寄存柜台
  （柜台名固定为 `printshop-counter`，发放请求也可显式传 `counter`）。

## 2. 领域对象

| 对象 | 说明 |
| --- | --- |
| **预订 reservation** | 一名学生一份预订：`student` + `items: {已盖章作品 work_id: 数量}`。服务端按受理顺序分配单调 `seq`（FIFO 优先级依据）与 `R…` 内容 id。交入柜台前可整份取消；已发放后不可取消，只能走现有领取/交换入口。 |
| **版式 layout** | 调用方在排印时给出的候选版式：整数 `layout_no`（编号，唯一，升序用于第三目标）、`cells`（每格对应的已盖章作品 work_id，1–8 格，格号即数组下标 +1）、`setup_fee`（非负整数开版费，每种被使用的版式只收一次）、`sheet_cost`（正整数每张纸成本）、可选 `label`。 |
| **缺口 shortage** | 逐款计算，见 §3。 |
| **印单 print order** | 一次排印生成一张单，含若干**纸张 sheet**（`sheet_no` 单内连续编号 1..N）；每张纸记录固定的 `layout_no` 快照与全部格（`cell_no` + `work_id` + 验收状态）。印单状态 `open` / `stopped`。 |
| **格 cell** | 状态 `pending`（待验）→ `qualified` / `waste`（已验）；停印时仍为 `pending` 的格变 `invalid`（失效）。 |
| **实物 item** | 每个**合格格**恰好生成一枚印房实物，`item_id = PSITEM-<sha256(order,sheet,cell) 前16hex>`，可追溯到唯一 `(印单, 纸张, 格号)` 与版式/作品/盖章 id。状态 `available` → `delivered`。废品格与失效格不产生实物。 |
| **交付 delivery** | 一次成功发放生成一条交付记录：预订↔实物编号映射、柜台、学生、以及本次 FIFO 前置保留审计 `predecessor_holds`。 |

印房实物号统一在 `PSITEM-` 命名空间；组合后端在现有 `POST /stickers`
人工寄存入口安装守卫：任何 `PSITEM-` 前缀或印房已生成的实物号都返回
`409 printshop_item_managed`，因此印房实物**只能**经发放进入柜台，
不能被人工寄存入口另行登记。

## 3. 缺口汇总

对每款作品 `d`（仅统计出现在任一活跃预订/实物/待验格中的作品）：

```
需求 D_d = Σ 未取消(cancelled)、未交付(delivered) 预订中 d 的数量
合格库存 Q_d = 状态 available 的印房合格实物数（已验合格、尚未发放）
待验格 P_d = 状态 open 的印单中状态 pending 的格数（按格对应作品）
缺口 G_d = max(0, D_d − Q_d − P_d)
```

要点：

- 已交付预订不再计入需求（其实物已入柜台、归学生所有）；已取消预订整份
  退出；
- 已验收 `waste` 的格、停印后 `invalid` 的格既不是库存也不是待验，
  **从补印可用量中消失**；
- 已验合格但尚未发放的实物无论是否曾在 FIFO 计算中被「保留」，都计入
  `Q_d`（它本来就对应某份未交付预订的需求）；
- 缺口最低为零；`GET /shortage` 返回逐款明细与 `total_gap`。

学校每轮规模上限：缺口总量 ≤ 24、候选版式 ≤ 12、每张 ≤ 8 格；求解器在
该规模下为毫秒级（`tests/test_printshop_solver.py::test_round_scale_performance`）。

## 4. 排印优化（`printshop/solver.py`）

一次 `POST /print-orders`（或 `POST /print-plan` 预览）在**提交时刻**
重算全部缺口，并用调用方给的候选版式求一个计数向量
`x_i = 版式 i 印的纸张数`（按 `layout_no` 升序，含未使用的 0）。
约束：对每款缺口作品 `d`，所有纸张上该作品格数之和 ≥ `G_d`。

目标按字典序逐级优化：

1. **总费用最低**：
   `cost = Σ_{i: x_i>0} setup_fee_i + Σ_i x_i * sheet_cost_i`
   （同版式印多张只付一次开版费）；
2. 费用并列时，**超出缺口的格子总数最少**。覆盖约束都是「≥」，故
   `excess = 总印刷格数 − 缺口总数`（印到无缺口作品的格、以及某款
   多印的格都算超出）；
3. 仍并列时，**按候选版式编号升序的用纸张数序列（含未使用的零）
   字典序最小**。注意这是字面规则：例如两方案费用/格数相同，
   `(0,2)` 会优于 `(1,0)`，因为第一个坐标 0 < 1（见
   `test_lexicographic_vector_is_third_objective_including_zeros`）。

算法是按版式顺序处理的**记忆化 DP**，状态为残余缺口向量；在每个状态只
枚举到「饱和点」（把当前版式能覆盖的残余款全部清零所需的最小张数），
更大的张数得到相同残余状态且在三个目标上都严格更差。返回方案包含
`count_vector`、`counts`（含零）、费用分项、`total_cells/excess_cells/
coverage` 与逐张纸的 `sheets`（纸张编号、版式编号、格号）。

不可行处理：若某款缺口作品不出现在任何候选版式的任何格中，返回
`{"feasible": false, "missing": [work_id, ...]}`；开单接口据此返回
`409 uncoverable_shortage`（错误体带 `missing` 与当时缺口明细），
**不写任何印单**。无缺口时开单接口返回 `status: no_shortage` 且
`order: null`，**不产生印单**（请求号记录仍按幂等约定保存，可找回应答）。

求解器有 300 组随机小实例与独立暴力枚举（枚举全部计数向量）逐项对拍，
以及三级目标的定向用例。

## 5. 验收与停印

- `POST /print-orders/accept` 一次可报多条 `{sheet_no, cell_no, verdict}`，
  支持分批、乱序；一个批次内同一格不得出现两次（`400 duplicate_report_in_batch`）。
- 格不存在（纸张/格号越界）→ `404 unknown_cell`；作品/版式在开单时已
  校验为已盖章作品。
- 格已是 `qualified`/`waste`：
  - 新上报与原结果**相同** → 不产生任何新效果，结果项 `effect: "duplicate"`
    （用新请求号重报亦然；用原请求号重送则走幂等重放，返回原应答
    并带 `replayed: true`）；
  - 上报**相反**结果 → `409 verdict_conflict`（带 `previous_verdict`/
    `requested_verdict`），状态不变。
- `POST /print-orders/stop` 停印：该单所有 `pending` 格原子变为
  `invalid`，响应给出 `invalidated_cells` 与保留的合格/废品数；
  已停印单重复停印返回 `already_stopped`。
- 停印后对失效格的迟到验收 → `409 cell_invalid`，不得入库；对已合格格
  的同结果重复仍按重复处理；**已验合格的实物继续可用、可发放**。
- 未办完的印单重启后可继续验收（日志重放恢复全部格状态）。

## 6. 发放与 FIFO 保留（`POST /reservations/deliver`）

发放目标预订 `R` 时，在同一把锁、同一个原子事务内：

1. 取当前全部 `available` 实物，按 `item_id` 确定性排序，按作品分组；
2. 找出所有 `seq < R.seq` 且状态 `active` 的预订（即登记在 R 之前、
   未取消、未交付者），按 `seq` 升序、每单内按作品 id 升序，**逐款
   贪心保留**：每款取 `min(需求, 当前余量)` 枚——「有多少先保留多少」；
   这次保留的明细记入交付审计 `predecessor_holds`；
3. 检查保留之后的余量是否**足额**覆盖 R 的全部款式数量；不足则返回
   `409 package_incomplete`，错误体带每款 `shortfalls`
   （`need` 与 `remaining_after_predecessors`）和前置保留审计，
   **不改变任何状态、不消耗实物**；
4. 足额则提交：从剩余池中按确定性顺序取出 R 的全套实物，生成唯一
   `delivery`，把这些实物置为 `delivered`，预订置 `delivered` 并保存
   预订↔实物编号映射；同时把整套实物投影到 exchange 寄存柜台
   （每枚 `sticker_id = 印房实物号`、`work_id = 格子作品`、
   `owner = 订购学生`、`counter = printshop-counter`）。

并发语义：所有印房写操作与 exchange 写操作共用同一把 `RLock`，每个
写请求在请求号边界内「校验 → 写请求号记录 → 追加业务事件并应用」，
因此值班员并发办理时，结果等价于某一次确定的串行顺序；同一批格子不会
被重复承诺或发放（`test_twelve_bookings_twenty_four_items_no_double_promise`、
`test_concurrent_http_deliveries_settle_without_double_use`、
`test_same_reservation_concurrent_deliveries_settle_once` 覆盖）。

崩溃语义：一次发放的全部状态（预订、实物、交付记录、柜台投影）来自
**同一条** `reservation_delivered` 日志事件；组合启动时先重放印房日志
（重放交付事件即重建柜台投影），再重放 exchange 日志（其中可能有对
印房实物的扫码/交换事件）。因此进程退出后重启，要么该交付事件已落盘
→ 柜台已有完整一套且预订已交付；要么事件未完整提交 → 预订仍未发放、
合格品仍在池中可再次办理。日志行带 sha256 校验与连续序号，截断/损坏
会在启动时被检出并拒绝启动（与 exchange 日志同策略）。

发放之后，学生直接沿用现有入口：

```bash
# 到 printshop-counter 扫码领取（现有路由，行为不变）
curl -s -X POST localhost:8090/claims -H 'X-Request-Id: claim-1' \
  -H 'Content-Type: application/json' \
  -d '{"sticker_id":"PSITEM-...","student":"ann","counter":"printshop-counter"}'

# 或把该实物用于现有交换会：POST /sessions、POST /entries（sticker_id 用印房实物号）
```

## 7. HTTP 路由

写为 POST + JSON；读为 GET。错误统一 `{"error": 代码, "message": 说明, ...}`。
所有印房写请求必须带请求号：HTTP 头 `X-Request-Id` 或 JSON 字段
`request_id`。同号 + 同规范化内容重送返回**原应答**且带
`"replayed": true`；同号 + 不同内容返回 `409 request_id_conflict`。
请求号幂等表写入日志，重启后仍可找回原应答。

| 方法/路径 | 说明 | 关键字段 |
| --- | --- | --- |
| POST `/bundles` | 接入平板 bundle（组合模式下走现有 exchange 权威，印房共享其盖章状态） | `bundle` |
| POST `/reservations` | 学生下单 | `student`、`items`（work_id→正整数数量，作品须已盖章） |
| GET `/reservations`、GET `/reservations/{id}` | 预订列表/详情（含状态与发放映射） | — |
| POST `/reservations/cancel` | 整份取消（仅未交付） | `reservation_id` |
| POST `/reservations/deliver` | FIFO 校验并发放入柜台 | `reservation_id`、可选 `counter` |
| GET `/shortage` | 当前逐款缺口汇总 | — |
| POST `/print-plan` | 试排预览（**不要求请求号、不开单**） | `layouts` |
| POST `/print-orders` | 汇总+求优+开单（无缺口返回 `no_shortage`；不可覆盖 409） | `layouts` |
| GET `/print-orders`、GET `/print-orders/{id}` | 印单与每张纸/每格状态、方案费用 | — |
| POST `/print-orders/accept` | 批量/乱序验收 | `order_id`、`reports:[{sheet_no,cell_no,verdict}]` |
| POST `/print-orders/stop` | 停印并失效未验格 | `order_id`、可选 `reason` |
| GET `/items`、GET `/items/{id}` | 印房实物及唯一格子追溯 | — |
| GET `/deliveries`、GET `/deliveries/{id}` | 交付记录与预订↔实物映射、FIFO 审计 | — |
| GET `/printshop/snapshot` | 印房一致快照 | — |
| GET `/health` | 组合健康检查 | — |
| 现有 `/stickers` `/claims` `/sessions` `/entries` `/orders` `/circles/*` `/receipts` `/snapshot` | 交换后端全部原路由，行为不变；`POST /stickers` 额外拒绝印房实物号 | 见 [`exchange.md`](exchange.md) |

### curl 完整示例

```bash
BASE=http://127.0.0.1:8090

# 0) 接入含已盖章作品的 bundle（用 exchange/fixtures 或平板导出）
curl -s -X POST $BASE/bundles -H 'X-Request-Id: b1' \
  -H 'Content-Type: application/json' -d @bundle-fox.json

# 1) 两份预订（顺序即 FIFO 优先级）
curl -s -X POST $BASE/reservations -H 'X-Request-Id: r1' -H 'Content-Type: application/json' \
  -d '{"student":"ann","items":{"W-FOX":2,"W-BEAR":1}}'
curl -s -X POST $BASE/reservations -H 'X-Request-Id: r2' -H 'Content-Type: application/json' \
  -d '{"student":"ben","items":{"W-FOX":1}}'

# 2) 看缺口
curl -s $BASE/shortage

# 3) 给候选版式，先预览
curl -s -X POST $BASE/print-plan -H 'Content-Type: application/json' \
  -d '{"layouts":[
    {"layout_no":1,"cells":["W-FOX","W-FOX","W-BEAR"],"setup_fee":0,"sheet_cost":3},
    {"layout_no":2,"cells":["W-FOX"],"setup_fee":0,"sheet_cost":1}]}'

# 4) 正式开单（请求号约定）
curl -s -X POST $BASE/print-orders -H 'X-Request-Id: o1' -H 'Content-Type: application/json' \
  -d '{"layouts":[
    {"layout_no":1,"cells":["W-FOX","W-FOX","W-BEAR"],"setup_fee":0,"sheet_cost":3},
    {"layout_no":2,"cells":["W-FOX"],"setup_fee":0,"sheet_cost":1}]}'

# 5) 按纸号/格号分批验收（合格/废品）
curl -s -X POST $BASE/print-orders/accept -H 'X-Request-Id: a1' -H 'Content-Type: application/json' \
  -d '{"order_id":"P...","reports":[
    {"sheet_no":1,"cell_no":1,"verdict":"qualified"},
    {"sheet_no":1,"cell_no":2,"verdict":"qualified"},
    {"sheet_no":1,"cell_no":3,"verdict":"qualified"},
    {"sheet_no":2,"cell_no":1,"verdict":"qualified"}]}'

# 6) 发放（先晚后早也可以，服务端按登记顺序做前置保留）
curl -s -X POST $BASE/reservations/deliver -H 'X-Request-Id: d1' -H 'Content-Type: application/json' \
  -d '{"reservation_id":"R..."}'

# 7) 学生在现有柜台扫码领取（sticker_id 即返回的 PSITEM-... 实物号）
curl -s -X POST $BASE/claims -H 'X-Request-Id: c1' -H 'Content-Type: application/json' \
  -d '{"sticker_id":"PSITEM-...","student":"ann","counter":"printshop-counter"}'
```

## 8. 持久化与重启

- 数据目录下两个仅追加日志：`printshop.journal`（印房全部事件 +
  请求号应答表）与 `exchange.journal`（原有交换事件，含对印房实物的
  领取/交换事件）。
- 每次提交先写请求号记录再写业务事件，逐行 sha256 校验、连续序号、
  `flush + fsync` 后才应答。
- 组合入口启动顺序（`printshop.counter.open_combined`）：构造 exchange
  但延迟重放 → 构造印房（重放 `printshop.journal` 并把交付投影进柜台）
  → 重放 `exchange.journal`。这样重启后引用印房实物的领取/交换事件也能
  正确解析。
- 重启后：未完印单可继续验收；预订/印单/实物/交付/回执可查；旧请求号
  重送返回原应答；`python3 -m printshop.http --data-dir <同一目录>` 即可
  继续服务。

## 9. 代码结构

```
printshop/
  solver.py      缺口排印精确优化（费用→超格→编号向量字典序；记忆化 DP）
  service.py     PrintShopService：预订/汇总/开单/验收/停印/FIFO 发放/幂等/日志重放
  journal.py     逐行校验 + fsync 的仅追加事件日志（与 exchange.journal 同契约）
  counter.py     ExchangeCounter：交付包投影进现有 exchange 柜台；open_combined 引导
  http.py        组合 HTTP 入口（印房路由 + 原 exchange 路由）与 --printshop-only 入口
  demo.py        一条命令复跑的完整叙事（含故障、补印、停印、FIFO、领取、守卫、重启）
tests/
  test_printshop_solver.py   三级目标定向用例 + 300 组暴力对拍 + 上限规模性能
  test_printshop_service.py   生命周期/汇总/开单/验收/停印/FIFO/并发/重启/柜台衔接（24 例）
  test_printshop_http.py      组合 HTTP 端到端、请求号、现有领取与交换入口、并发、重启（4 例）
docs/printshop.md            本文件
```

## 10. 可复跑用例索引

| 想验证的规则 | 复跑方式 |
| --- | --- |
| 费用优先 / 超格次之 / 编号向量字典序 | `python3 -m unittest tests.test_printshop_solver -v`（`TestSolverHandCases`） |
| 最优性与独立暴力枚举一致 | 同前 `SolverBruteForce.test_random_small_instances_match_bruteforce` |
| 24 缺口 / 12 版式 / 8 格规模性能 | `... test_round_scale_performance` |
| 缺口扣库存/待验、废品与失效消失、下限 0 | `TestShortageAggregation` |
| 不可覆盖报告欠缺款式且不开单；无缺口不开单 | `TestPrintOrderCreation`、HTTP `test_infeasible_preview_reports_missing_without_order` |
| 分批乱序验收、重复无效、改报拒绝、批次校验 | `TestAcceptanceAndStop` |
| 停印失效 + 迟到验收拒绝 + 合格留存 | `test_stop_invalidates_pending_and_late_acceptance_refused` |
| FIFO 前置保留、晚单被挡/可发、部分保留后补印闭环 | `TestFifoDelivery` |
| 并发不重复承诺/发放（服务层 12 单 24 格、HTTP 12 并发） | `TestConcurrentBatchDelivery`、`test_concurrent_http_deliveries_settle_without_double_use` |
| 发放原子性、重启恢复、原应答找回、重启后续验 | `TestRestartAndExchangeBridge`、`HttpRestartCase` |
| 印房实物进入现有柜台并可 `/claims`、`/entries`；人工登记被拒 | `test_full_flow_into_existing_counter_claim_and_exchange`、`test_manual_counter_entry_cannot_register_printshop_items` |
| 端到端叙事（所有规则串一遍，确定性输出） | `python3 -m printshop.demo` |
