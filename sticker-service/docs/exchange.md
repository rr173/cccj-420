# 动物贴纸交换会后端 — 操作说明

在现有内容寻址贴纸画服务（`sticker` 包：作品、盖章、退回、bundle、快照）之上，
`exchange` 包实现了实体贴纸的寄存、报名、撮合开单、圈确认/拒绝、柜台扫码领取。
纯 Python 标准库，无第三方依赖。

- 领域与撮合规则、持久化设计见 [`exchange-design.md`](exchange-design.md)。
- 原作画服务的记录格式与盖章语义见 [`design.md`](design.md)。

## 1. 本地运行

```bash
cd sticker-service

# HTTP 后端（默认 127.0.0.1:8080，数据落在 ./exchange-data）
python3 -m exchange.http --data-dir ./exchange-data --port 8080

# 不启服务、可直接复跑的端到端场景（临时目录，结束自动清理）
python3 -m exchange.demo

# 全部测试（含与独立暴力枚举对拍的撮合最优性测试）
python3 -m unittest discover -s tests -v
```

重启后用同一个 `--data-dir` 启动即可：未完交换继续可确认，已办理结果与旧回执
照旧可查。日志文件为数据目录下的 `exchange.journal`，每行一个带 sha256 校验和
的 JSON 信封，序号连续；损坏/截断行会在启动时被检出并拒绝启动，不会被静默修复。

## 2. 与原服务的衔接

交换后端内嵌一个原 `sticker.server.Server` 作为盖章结果权威。平板照旧导出
bundle，POST 到 `/bundles`：只有该 Server 中状态为 `sealed` 的作品才能

- 作为实体贴纸的「原盖章作品」寄存；
- 出现在报名的可接受作品清单里。

老师后来退回部件仍走原规则：盖章作品的 seal 不可变，作品保持 `sealed`，
已印出的贴纸继续有效；退回只阻断新作画（见 `tests/test_exchange_service.py`
中的 `TestLaterReturnStillUsesOriginalSealRules`）。

## 3. 请求号幂等

**所有写请求**必须带请求号：HTTP 头 `X-Request-Id` 或 JSON 字段 `request_id`。

- 同号 + 同内容重送：不重复执行，返回**原应答**，应答里带 `"replayed": true`；
- 同号 + 不同内容：返回 `409 request_id_conflict`，不产生任何状态变更；
- 内容按规范化 JSON 取哈希比较，字段顺序不影响判定。

幂等表本身也写入日志，因此重启后重送仍返回原应答。

## 4. HTTP 路由

写为 POST + JSON；读为 GET。错误统一为 `{"error": 代码, "message": 说明}`。

### 4.1 盖章结果接入

| 方法/路径 | 说明 | 关键字段 |
| --- | --- | --- |
| POST `/bundles` | 接入平板 bundle（原合并规则） | `bundle` |

### 4.2 寄存柜台

| 方法/路径 | 说明 | 关键字段 |
| --- | --- | --- |
| POST `/stickers` | 登记一枚实体贴纸 | `sticker_id`（全局唯一）、`work_id`（须已盖章）、`owner`、`counter` |
| GET `/stickers` | 全部贴纸的当前归属/寄存/保留/领取状态 | — |
| GET `/stickers/{id}` | 单枚贴纸，含历次转手与回执号 | — |
| POST `/claims` | 柜台扫码领取，仅交给当前所有人且须在实际寄存柜台 | `sticker_id`、`student`、`counter` |
| GET `/receipts`、GET `/receipts/{id}` | 领取回执，永久可查 | — |

领取后贴纸 `status` 变 `claimed` 并退出寄存；保留中的贴纸不能领取。

### 4.3 场次与报名

| 方法/路径 | 说明 | 关键字段 |
| --- | --- | --- |
| POST `/sessions` | 建一场交换会 | `name` |
| GET `/sessions`、GET `/sessions/{id}` | 场次与全部报名（含状态） | — |
| POST `/entries` | 报名：一枚本人拥有且未被保留的寄存贴纸 + 偏好清单 | `session_id`、`student`、`sticker_id`、`prefs`（作品 id 有序、不重复） |
| POST `/entries/replace` | 未开单报名的撤换（原子先撤后报） | 同上 |
| POST `/entries/withdraw` | 撤销未开单报名 | `session_id`、`student` |

规则：每人每场至多一份**有效（active）**报名；每场至多 18 份有效报名；
同一枚贴纸可报名多场。报名只对提交时的归属有效：贴纸一旦转手，其它场次中
仍 active 的同物报名立即变 `stale`，即使日后物归原主也不恢复。

### 4.4 组织者开单与圈子

| 方法/路径 | 说明 | 关键字段 |
| --- | --- | --- |
| POST `/orders` | 为指定场次开交换单，返回最优整批圈子 | `session_id` |
| GET `/orders`、GET `/orders/{id}` | 交换单及各圈名单、轮换、确认、终局 | — |
| GET `/circles/{id}` | 单圈：成员、每人交给谁、收到作品及偏好名次、确认/拒绝 | — |
| POST `/circles/confirm` | 成员确认；最后一人确认时整圈一次性转手 | `circle_id`、`student` |
| POST `/circles/reject` | 交割前任一成员拒绝：取消该圈、解除保留 | `circle_id`、`student`、`reason?` |

撮合目标（按顺序）：① 换成学生数最多；② 所有人收到作品在各自清单上的名次
之和最小（首选计 1）；③ 仍并列时，按学生编号升序的
`(学生编号, 收到实物编号)` 序列字典序最小。圈子 2–4 人，圈间不共用学生或实物。

被保留贴纸在其它场次不可用、不能领取、不能撤报名；拒绝取消后保留解除，
仍有效的报名可再次开单撮合。交割只改归属，实物仍留在原柜台。

### 4.5 总览

| 方法/路径 | 说明 |
| --- | --- |
| GET `/snapshot` | 盖章作品、贴纸、场次、单据、回执的一致快照 |
| GET `/health` | 存活检查 |

## 5. curl 示例

```bash
# 1) 接入一个含盖章作品的 bundle（bundle.json 由平板 export_bundle 得到）
curl -s -X POST localhost:8080/bundles -H 'X-Request-Id: req-1' \
  -H 'Content-Type: application/json' -d @bundle.json

# 2) 柜台寄存两枚同一盖章作品印出的贴纸
curl -s -X POST localhost:8080/stickers -H 'X-Request-Id: req-2' -H 'Content-Type: application/json' \
  -d '{"sticker_id":"STK-1","work_id":"W...","owner":"ann","counter":"north"}'

# 3) 建场次并报名（prefs 为有序偏好，每件作品只列一次）
curl -s -X POST localhost:8080/sessions -H 'X-Request-Id: req-3' \
  -H 'Content-Type: application/json' -d '{"name":"morning"}'
curl -s -X POST localhost:8080/entries -H 'X-Request-Id: req-4' -H 'Content-Type: application/json' \
  -d '{"session_id":"E...","student":"ann","sticker_id":"STK-1","prefs":["W...","W..."]}'

# 4) 开单、逐人确认、查询终局
curl -s -X POST localhost:8080/orders -H 'X-Request-Id: req-5' \
  -H 'Content-Type: application/json' -d '{"session_id":"E..."}'
curl -s -X POST localhost:8080/circles/confirm -H 'X-Request-Id: req-6' \
  -H 'Content-Type: application/json' -d '{"circle_id":"O...-c1","student":"ann"}'
curl -s localhost:8080/circles/O...-c1

# 5) 新主人到实际寄存柜台扫码领取
curl -s -X POST localhost:8080/claims -H 'X-Request-Id: req-7' -H 'Content-Type: application/json' \
  -d '{"sticker_id":"STK-1","student":"ben","counter":"north"}'
```

## 6. 并发与崩溃语义

- 服务内一把可重入锁覆盖全部写路径；HTTP 用线程化服务器，不同场次的开单、
  确认、拒绝、扫码并发到达时，结果等价于某一次顺序办理（测试见
  `test_concurrent_writes_serialize_and_preserve_every_request` 与
  `test_concurrent_confirmations_settle_exactly_once`）。
- 每次提交先写请求号记录再写业务事件，全部 `fsync` 后才应答；圈的
  「最后确认 → 一次性转手」是同一批事件，崩溃不会出现半圈转手。
- 重启重放日志恢复全部状态与幂等表；旧交换单、旧领取回执永久可查。

## 7. 可复跑用例索引

| 测试文件 | 覆盖内容 |
| --- | --- |
| `tests/test_exchange_matching.py` | 圈规模、最大成交、名次和、字典序、确定性、输入校验 |
| `tests/test_exchange_bruteforce.py` | 80 组随机小实例与独立暴力枚举逐项对拍；18 人上限性能与最优性 |
| `tests/test_exchange_service.py` | 寄存/唯一编号/同作多枚、报名规则与 18 人上限、保留、确认/拒绝、归属失效与不复活、领取、幂等、重启恢复、后期退回沿用原 seal 规则 |
| `tests/test_exchange_http.py` | 路由、请求号缺失/冲突、HTTP 幂等重送、并发序列化、并发确认只交割一次、重启后继续与原应答找回 |
| `exchange/demo.py` | 一条命令复跑的完整交换会叙事场景 |
