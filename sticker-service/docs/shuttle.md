# 学校校车调拨后端 — 操作说明

在现有内容寻址贴纸画服务（`sticker`）、动物贴纸交换会后端（`exchange`：
寄存柜台、扫码领取、交换场次）与学校印房后端（`printshop`：补印、验收、
FIFO 发放进柜台）组成的**组合后端**上，`shuttle` 包实现跨校区柜台的
**校车单程趟次调拨**：学生把已寄存的某枚贴纸（人工寄存或印房发放的实物
均可）申请调到指定柜台，沿值班员登记的校车趟次网络中转，到达目标柜台后
仍用原来的 `/claims` 扫码入口领取；途中实物始终归原主人。

纯 Python 标准库，无第三方依赖；持久化、请求号幂等、共享锁并发串行化、
重启重放全部沿用 `exchange` / `printshop` 已验证的约定。

- 路线选择器（三级目标 + 暴力对拍）见 [`shuttle/routes.py`](../shuttle/routes.py)；
- 领域服务与事件重放见 [`shuttle/service.py`](../shuttle/service.py)；
- 与组合后端的接线见 [`shuttle/bootstrap.py`](../shuttle/bootstrap.py) 与
  [`printshop/http.py`](../printshop/http.py)。

## 1. 本地运行

```bash
cd sticker-service

# 推荐：一个端口同时提供 印房 + 交换会 + 校车调拨 全部路由（默认 8090）
# 数据目录下新增 shuttle.journal，与既有 exchange.journal / printshop.journal 并存；
# 已有数据目录可直接继续使用。
python3 -m printshop.http --data-dir ./combined-data --port 8090

# 只跑 交换柜台 + 校车调拨（不带印房；人工 /stickers 寄存照常可用）
python3 -m shuttle.http --data-dir ./shuttle-data --port 8092

# 不启服务、一条命令复跑完整叙事（临时目录，结束自动清理；输出确定性可 diff）
python3 -m shuttle.demo

# 调拨全部测试（路线对拍 + 领域服务 + HTTP/并发/重启，共 46 例）
python3 -m unittest tests.test_shuttle_routes tests.test_shuttle_service tests.test_shuttle_http -v

# 全仓库测试（原 119 例 + 调拨 46 例 = 165 例）
python3 -m unittest discover -s tests
```

组合后端启动后，调拨接口前缀为 `/shuttle/...`；现有路由路径与行为不变
（`/bundles`、`/stickers`、`/claims`、`/sessions`、`/entries`、`/orders`、
`/circles/*`、`/receipts`、`/printshop/*` 等）。三个子系统共用同一把
可重入锁、同一个 `sticker.Server` 盖章权威与同一个 exchange 柜台台账：

- 人工寄存的贴纸是 exchange 台账里的 `sticker_deposited`；
- 印房发放的 `PSITEM-*` 实物由 `printshop.journal` 的交付事件投影进同一台账；
- 调拨服务只读该台账判断实物是否存在/已领取/被交换单保留/当前柜台，
  并把每次到站/取消后的实际柜台作为 `sticker_counter_projected` 投影回台账
  （该投影不是 exchange 日志事件；重启时由 `shuttle.journal` 重放重新投影，
  顺序为 printshop → exchange → shuttle）。

## 2. 领域对象与状态机

| 对象 | 说明 |
| --- | --- |
| **业务分钟 clock** | 从 `0` 开始的整数业务时间，只有值班员调用 `POST /shuttle/clock/advance` 单调推进；回退被拒（`clock_monotonic`）。 |
| **趟次 trip** | 值班员登记的唯一编号单程趟次：`trip_id`（调用方给定的唯一字符串编号）、`from_counter`、`to_counter`、`depart_minute`、`arrive_minute`（**必须严格晚于**发车分钟）、`capacity`（正整数，最多承运枚数）。状态 `scheduled` → `departed`；`scheduled` 可被 `stop` 置为 `stopped`（已发车不可停运）。 |
| **座位 seat** | 受理调拨时在路线每一趟上各占 1 座，挂在趟次的 `seats` 清单里，状态 `reserved`（已占未装）→ `loaded`（上了装车清单）→ `signed`（到站签收）；或 `reserved` → `released`（行程座位释放）。 |
| **调拨单 transfer** | 一枚实物一笔申请：`sticker_id`、`owner`（取自台账，全程不变）、`origin_counter`、`target_counter`、`deadline`（最晚预计到站分钟）。状态：`no_route`（首次申请无可行路线，不阻塞原业务）、`active`（有当前路线尝试，含在途）、`awaiting_route`（当前路线已失去且实物在柜台，可重订/取消）、`completed`（目标柜台签收）、`cancelled`（柜台取消）。每件贴纸至多一笔**未结束**（`active`/`awaiting_route`）调拨。 |
| **路线尝试 attempt / 行程腿 leg** | 一次受理产生 attempt 1 的有序腿序列；每次重订产生新 attempt，旧腿与旧尝试保留在 `legs`/`attempts` 历史中。每条腿快照趟次编号、起讫柜台、发车/到站分钟与自身状态、装车/签收分钟与柜台。 |
| **装车清单 manifest** | 趟次在登记发车分钟办理发车时当场生成并随 `trip_departed` 事件持久化；逐条记录每个约在该趟的预订件是否 `loaded` 及未装原因。发车后可经 `GET /shuttle/trips/{id}` 回查。 |
| **签收 sign-off** | 到站柜台在 `now >= arrive_minute` 时对清单中实际装车的每件逐件签收（晚点也可签）；记录签收分钟与柜台（必须等于趟次 `to_counter`）。 |

调拨单的位置 `location` 是权威的实物位置：

- 受理/在柜台：`{"kind":"counter","counter": <柜台>}`；
- 装车后：`{"kind":"transit","trip_id":...,"leg_id":...}`；
- 签收后更新为到站柜台；目标柜台签收 → `completed`；中间柜台签收且无后续
  未释放腿 → `awaiting_route`。

## 3. 路线规划与选优

申请时（以及柜台重订时）从贴纸**实际所在柜台**出发，在当前业务分钟 `now`
下枚举所有满足以下条件的有序趟次序列：

1. 趟次状态为 `scheduled`（未发车、未停运）；
2. `depart_minute >= now`（已越过登记发车分钟的未发趟次不可能再在登记分钟
   办理发车，不进入新路线；恰等于 `now` 仍可用）；
3. 该趟当前 `reserved` 座位数 `< capacity`（受理即占座，规划与占座在同一把
   锁内原子完成）；
4. 相邻趟次在同一柜台衔接，且 `前一趟.arrive_minute <= 后一趟.depart_minute`
   —— **同一分钟接得上**（相等允许）；
5. 末趟 `arrive_minute <= latest_arrive_minute`（途中各腿到站时间严格递增，
   因此逐腿截止剪枝安全）。

可行路线按题目给定顺序逐级选优：

```
(末趟预计到站分钟 升序, 腿数 升序, 趟次编号字符串序列 字典序 升序)
```

字典序就是 Python 元组字符串比较（即字面字典序，例如 `"T-10" < "T-2"`）。
`shuttle/routes.py` 是无状态精确枚举器；`tests/test_shuttle_routes.py` 含
定向手例与 300 组随机小网络、与独立暴力枚举（全部排列）逐项对拍。

**首次申请无可行路线**：返回 `200 {"status":"no_route", ...}` 并落一条
`no_route` 调拨记录（留痕、可查历史），但**不占任何座位、不安装阻塞钩子**，
实物照常办理原业务（可领取、可报名、可进交换单）；之后新增趟次可再次申请，
生成新调拨单。

## 4. 时间编排、发车清单与签收

业务分钟由值班员推进。标准编排（同一分钟可完成「到站签收 → 下一趟发车」）：

```bash
# 时钟走到发车分钟（不会自动发车；发车是单独的办理动作）
curl -s -X POST $BASE/shuttle/clock/advance -H 'X-Request-Id: c1' \
  -H 'Content-Type: application/json' -d '{"minute":10}'

# 在登记的发车分钟办理发车（now 必须恰好等于 depart_minute，否则 409）
curl -s -X POST $BASE/shuttle/trips/depart -H 'X-Request-Id: d1' \
  -H 'Content-Type: application/json' -d '{"trip_id":"T1"}'
# -> 当场生成 manifest：所有约在 T1 的预订件逐一判定
#    loaded=true 当且仅当：前序腿全部 signed（轮到这一程）
#    且 transfer.location 正是 T1.from_counter（已实际位于始发柜台）

# 时钟走到/超过到站分钟后，到站柜台逐件签收
curl -s -X POST $BASE/shuttle/clock/advance -H 'X-Request-Id: c2' \
  -H 'Content-Type: application/json' -d '{"minute":20}'
curl -s -X POST $BASE/shuttle/signoffs -H 'X-Request-Id: s1' \
  -H 'Content-Type: application/json' \
  -d '{"trip_id":"T1","sticker_id":"STK-1","counter":"central"}'
```

规则要点：

- 发车分钟不匹配（早于或晚于登记分钟）→ `409 departure_minute_mismatch`，
  错误体带 `current_minute` / `depart_minute`。时钟一旦越过某未发趟次的发车
  分钟，见下节释放规则；
- 早于到站分钟签收 → `409 signoff_before_arrival`；晚到（`now` 更大）照常签收；
- 签收柜台与趟次到站柜台不一致 → `409 wrong_counter`；
- 签收的贴纸不在该车**实际装车记录**中：清单里判定未装 →
  `409 signoff_not_loaded`（带原因）；根本没有该贴纸记录 → `404 unknown_loading_record`；
  趟次未发车/无清单 → `409 trip_not_departed`；
- 同一装车记录重复签收（新请求号）返回 `200 {"status":"already_signed","effect":"duplicate"}`；
  用原请求号重送则走幂等重放，返回原应答并带 `replayed:true`；
- 签收落在**目标柜台** → 调拨 `completed`，exchange 台账柜台投影为目标；
  落在中间柜台 → 只结束这一程；若后面还有已占腿，调拨仍 `active`
  （实物此刻在该中间柜台，下一趟仍需在其发车前完成签收才能装车）。

## 5. 座位释放、重订与取消

三类事件会释放某贴纸「**全部尚未装车的行程座位**」（即当前尝试中所有
`reserved` 腿；已 `loaded`/`signed` 的腿不受影响，已装车贴纸仍在途直到实际
签收）。释放与触发事件在**同一条日志事件**内原子应用：

| 触发 | 入口 | 原因码 |
| --- | --- | --- |
| 发车时预订件未能装车（不在始发柜台 / 前一程未签收等） | `POST /shuttle/trips/depart`（清单中 `loaded:false`） | `departure_not_loaded` |
| 未发车趟次被停运 | `POST /shuttle/trips/stop` | `trip_stopped` |
| 业务时间严格越过所订未发趟次的发车分钟（`advance` 扫描，`depart < now`） | `POST /shuttle/clock/advance` | `clock_crossed_departure` |

释放后的状态收敛：

- 若当前尝试还有 `loaded` 腿（贴纸仍在途）→ 调拨保持 `active`，位置仍是在途趟次；
  该幸存腿到站签收后，若无后续腿 → `awaiting_route`，位置为签收柜台；
- 若所有腿都已释放/签收且没有在途腿 → 直接 `awaiting_route`，位置为最后所在
  柜台（首程即失败时仍是始发柜台）。

`awaiting_route` 且实物在柜台时：

- `POST /shuttle/transfers/reroute {"transfer_id":...}`：**沿用申请时的
  原截止分钟**重新选路并占座，产生新 attempt（旧路线/腿状态全部留史）；
  仍无可行路线时返回 `200 {"status":"awaiting_route","route":null}`，状态不变，
  可继续重试；
- `POST /shuttle/transfers/cancel {"transfer_id":...,"student"?:...}`：取消未完成
  调拨，释放全部仍 `reserved` 的座位，调拨 `cancelled`，并把 exchange 台账柜台
  投影为实物当前所在柜台——「取消后实物归该柜台保管」，之后即可在该柜台用
  原 `/claims` 领取。实物在途（位置 `transit`）时取消被拒
  `409 sticker_in_transit`。

## 6. 与领取 / 交换会 / 印房的衔接（阻塞与暂缓）

调拨申请本身的前置校验（`POST /shuttle/transfers`）：

- 实物必须存在于 exchange 台账（`404 unknown_sticker`）；
- 已 `claimed` → `409 sticker_claimed`；
- 正被未结束交换单的圈子保留（`exchange._is_reserved`）→ `409 sticker_reserved`；
- 已有未结束调拨 → `409 transfer_exists`（带 `transfer_id`）；
- 目标柜台必须与台账当前柜台不同 → `400 same_counter`；
- 传 `student` 时必须等于台账 owner，否则 `409 not_owner`。

受理后（`active`/`awaiting_route` 期间）通过安装在 exchange 服务上的
`transfer_blocker` 谓词（`ShuttleService.has_unfinished_transfer`，与各写路径
共用同一把 RLock）实现：

1. **扫码领走被拒**：`POST /claims` → `409 sticker_in_transfer`；完成或取消后
   阻塞解除，且台账柜台已是实际所在柜台，因此
   `POST /claims` 的 `counter` 必须等于该柜台——「完成或取消后只能在贴纸实际
   所在的柜台领取」；
2. **提交新报名 / 撤换被拒**：`POST /entries`、`POST /entries/replace` 对该
   贴纸返回 `409 sticker_in_transfer`；
3. **纳入新交换单被排除**：`POST /orders` 的资格计算把调拨中的 active 报名
   归入第三类 `deferred_entries`——**不写 `entry_stale` 事件、不改报名状态**，
   只是本次撮合不含它；响应体新增 `deferred_entries`（原有 `excluded_entries`
   仍是因易主/已领取/被圈子保留而失效的 stale 报名）。调拨结束后该报名仍为
   `active`，`_entry_is_eligible` 按原归属（owner 未变）与柜台资格重新判断；
4. **旧报名可撤销**：`POST /entries/withdraw` 只按交换圈子保留状态判断，
   调拨阻塞不阻止撤销；
5. 调拨**不改 owner**（途中仍归原主人），也不触碰交换圈子；被交换单保留的实物
   根本不能申请调拨，因此两条保留链不会交叉冲突。

印房实物（`PSITEM-*`）与人工寄存物走同一台账、同一套调拨规则
（`tests/test_shuttle_service.py::TestPrintshopItemTransfer` 与
`tests/test_shuttle_http.py` 覆盖）。

## 7. HTTP 路由

写为 POST + JSON；读为 GET。错误统一 `{"error": 代码, "message": 说明, ...}`，
状态码与既有后端一致（校验类 400、冲突/状态类 409、不存在 404）。
除 `POST /shuttle/route-plan` 外，所有调拨写请求必须带请求号
（`X-Request-Id` 头或 JSON `request_id` 字段）：同号同规范化内容重送返回
原应答并带 `"replayed": true`；同号不同内容 → `409 request_id_conflict`；
幂等表写入 `shuttle.journal`，重启后仍可找回原应答。

| 方法/路径 | 说明 | 关键字段 |
| --- | --- | --- |
| `GET /shuttle/clock` | 当前业务分钟 | — |
| `POST /shuttle/clock/advance` | 单调推进时钟并执行越点释放扫描 | `minute` |
| `POST /shuttle/trips` | 值班员登记唯一编号趟次 | `trip_id`、`from_counter`、`to_counter`、`depart_minute`、`arrive_minute`、`capacity` |
| `GET /shuttle/trips` | 全部趟次（按登记序号）含占位计数/清单/签收 | — |
| `GET /shuttle/trips/{trip_id}` | 单趟详情：`seats` 占位明细、`manifest` 装车判定、`signoffs` | — |
| `POST /shuttle/trips/depart` | 在登记分钟办理发车，生成装车清单 | `trip_id` |
| `POST /shuttle/trips/stop` | 停运未发趟次并释放关联全部未装座位 | `trip_id`、可选 `reason` |
| `POST /shuttle/signoffs` | 到站柜台逐件签收（须对应实际装车记录） | `trip_id`、`sticker_id`、可选 `counter`（缺省取趟次到站柜台） |
| `POST /shuttle/transfers` | 主人申请调拨并选路占座；无路线返回 `no_route` | `sticker_id`、`target_counter`、`latest_arrive_minute`、可选 `student` |
| `GET /shuttle/transfers` | 全部调拨单（当前行程 + 全部尝试/腿历史 + 位置 + 可操作标志） | — |
| `GET /shuttle/transfers/{transfer_id}` | 单调拨单详情与历史 | — |
| `POST /shuttle/transfers/reroute` | 失去路线后在柜台按原截止时间重订 | `transfer_id` |
| `POST /shuttle/transfers/cancel` | 在柜台取消未完成调拨 | `transfer_id`、可选 `student` |
| `POST /shuttle/route-plan` | 只读试算最优路线（**不要求请求号、不占座**） | `target_counter`、`latest_arrive_minute`、`from_counter` 或 `sticker_id` |
| `GET /shuttle/stickers/{sticker_id}/location` | 查实物实际位置：在柜台（含台账状态）或在途趟次/调拨 | — |
| `GET /shuttle/in-transit` | 全部当前在途实物及其所在趟次视图 | — |
| `GET /shuttle/snapshot` | 时钟 + 全部趟次 + 全部调拨的一致快照 | — |
| `GET /health` | 组合健康检查，`backends` 含 `shuttle` | — |

### 视图字段约定

- 趟次 `seat_counts`：`{reserved, loaded, signed, released}`；
  `reserved_seats` 与 `remaining_capacity`（仅 `scheduled`）用于占位查询；
  `seats[]` 每条含 `leg_id/trip_id/transfer_id/sticker_id/attempt/leg_index/state`；
  `manifest[]` 每条含 `sticker_id/transfer_id/leg_id/loaded/reason/minute`；
  `signoffs[]` 含 `sticker_id/minute/counter`。
- 调拨单 `current_route[]` 是当前 attempt 的腿（含时刻与状态），`legs[]` 是
  跨全部尝试的完整行程历史，`attempts[]` 是每次选路的趟次序列与结局
  （`active/interrupted/completed`），`location` 为权威位置，
  `can_cancel`/`can_reroute` 为当前可操作标志。

## 8. curl 完整示例

```bash
BASE=http://127.0.0.1:8090

# 0) 接入盖章作品 bundle（可用 exchange/fixtures 或平板导出）
curl -s -X POST $BASE/bundles -H 'X-Request-Id: b1' \
  -H 'Content-Type: application/json' -d @bundle-fox.json

# 1) 人工寄存一枚贴纸到 north 柜台（印房实物则跳过本步，走 /reservations/deliver）
curl -s -X POST $BASE/stickers -H 'X-Request-Id: dep1' \
  -H 'Content-Type: application/json' \
  -d '{"sticker_id":"STK-1","work_id":"W-FOX","owner":"ann","counter":"north"}'

# 2) 登记两趟衔接班车与一趟直达
curl -s -X POST $BASE/shuttle/trips -H 'X-Request-Id: t1' \
  -H 'Content-Type: application/json' \
  -d '{"trip_id":"T1","from_counter":"north","to_counter":"central",
       "depart_minute":10,"arrive_minute":20,"capacity":2}'
curl -s -X POST $BASE/shuttle/trips -H 'X-Request-Id: t2' \
  -H 'Content-Type: application/json' \
  -d '{"trip_id":"T2","from_counter":"central","to_counter":"south",
       "depart_minute":20,"arrive_minute":30,"capacity":2}'

# 3) 申请调拨（目标不同、截止 35）；返回选中路线与 transfer id
curl -s -X POST $BASE/shuttle/transfers -H 'X-Request-Id: x1' \
  -H 'Content-Type: application/json' \
  -d '{"sticker_id":"STK-1","target_counter":"south","latest_arrive_minute":35}'

# 4) 时间编排：发车 -> 到站签收（同分钟接下一程）-> 发车 -> 到站签收完成
curl -s -X POST $BASE/shuttle/clock/advance -H 'X-Request-Id: c1' \
  -H 'Content-Type: application/json' -d '{"minute":10}'
curl -s -X POST $BASE/shuttle/trips/depart -H 'X-Request-Id: d1' \
  -H 'Content-Type: application/json' -d '{"trip_id":"T1"}'
curl -s -X POST $BASE/shuttle/clock/advance -H 'X-Request-Id: c2' \
  -H 'Content-Type: application/json' -d '{"minute":20}'
curl -s -X POST $BASE/shuttle/signoffs -H 'X-Request-Id: s1' \
  -H 'Content-Type: application/json' \
  -d '{"trip_id":"T1","sticker_id":"STK-1","counter":"central"}'
curl -s -X POST $BASE/shuttle/trips/depart -H 'X-Request-Id: d2' \
  -H 'Content-Type: application/json' -d '{"trip_id":"T2"}'
curl -s -X POST $BASE/shuttle/clock/advance -H 'X-Request-Id: c3' \
  -H 'Content-Type: application/json' -d '{"minute":30}'
curl -s -X POST $BASE/shuttle/signoffs -H 'X-Request-Id: s2' \
  -H 'Content-Type: application/json' \
  -d '{"trip_id":"T2","sticker_id":"STK-1","counter":"south"}'

# 5) 查询位置/行程历史/趟次占位与装车签收
curl -s $BASE/shuttle/stickers/STK-1/location
curl -s $BASE/shuttle/transfers
curl -s $BASE/shuttle/trips/T1

# 6) 在目标柜台沿用原扫码入口领取
curl -s -X POST $BASE/claims -H 'X-Request-Id: claim1' \
  -H 'Content-Type: application/json' \
  -d '{"sticker_id":"STK-1","student":"ann","counter":"south"}'
```

失败处置示例（任一释放规则触发后）：

```bash
# 实物在中间柜台 awaiting_route：查单调拨，重订或取消
curl -s -X POST $BASE/shuttle/transfers/reroute -H 'X-Request-Id: rr1' \
  -H 'Content-Type: application/json' -d '{"transfer_id":"TR..."}'
curl -s -X POST $BASE/shuttle/transfers/cancel -H 'X-Request-Id: cx1' \
  -H 'Content-Type: application/json' -d '{"transfer_id":"TR..."}'
```

## 9. 并发、崩溃与重启语义

- 组合后端内 exchange / printshop / shuttle **共用同一把 `RLock`**；每个写请求
  在请求号边界内「校验 → 写请求号记录 → 追加业务事件并应用」，HTTP 线程化
  服务器下并发到达的调拨申请/发车/签收/取消与既有领取/报名/开单写操作，
  结果等价于某一次确定的串行顺序（并发占座测试见
  `test_concurrent_applies_to_capacity_one_settle_once` 与
  `test_concurrent_http_applies_capacity_one_settle_once`：容量 1 时 8/10 个
  并发申请恰好 1 个受理、其余 `no_route`，无超卖）。
- `shuttle.journal` 与既有日志同契约：每行带 sha256 校验信封、序号连续，
  每次 append `flush + fsync`；截断/损坏/断号在启动时被检出并拒绝启动，
  不静默修复。
- 每个业务操作把全部状态变化（如发车事件同时携带清单与本次释放清单；签收
  事件同时携带签收、腿/座状态、柜台投影与是否完成）收敛为**一条**业务事件，
  重放即原子重建；请求号应答表也在日志中，重启后重送返回原应答。
- 重启引导顺序（`shuttle.bootstrap.open_full` / `printshop.http.build_combined_server`）：
  构造 exchange（延迟重放）→ 重放 `printshop.journal`（交付投影进柜台）→
  重放 `exchange.journal` → 构造并正交重放 `shuttle.journal`（重建时钟/趟次/
  调拨/占位/清单/签收/幂等表，并把到站与取消的柜台投影重新应用到 exchange
  台账、重装阻塞钩子）。因此重启后「装运清单、在途/到站、占位、可领取状态、
  成功应答」彼此一致，未完成调拨可继续办理，旧清单与历史永久可查。
- 已有数据目录直接用同一 `--data-dir` 启动新版即可：只会新增
  `shuttle.journal`，旧两份日志格式不变。

## 10. 代码结构与可复跑用例索引

```
shuttle/
  routes.py     精确路线枚举 + 三级选优（最早到达 -> 最少趟数 -> 编号序列字典序）
  service.py    ShuttleService：时钟/趟次/申请选路占座/发车清单/签收/三类释放/
                重订/取消/查询/请求号幂等/日志重放/交换台账阻塞钩子
  journal.py    shuttle.journal 校验 + fsync 仅追加日志（同 exchange 契约）
  bootstrap.py   attach_shuttle / open_shuttle_only / open_full 组合接线
  http.py       /shuttle/* 路由分发（可挂进 CombinedHandler）+ shuttle.http 独立服务器
  demo.py       一条命令复跑的 12 幕完整叙事（单一单调时间线，输出确定性）
tests/
  test_shuttle_routes.py    13 例：三级目标手例 + 同分钟衔接/容量/时钟过滤 + 300 组暴力对拍
  test_shuttle_service.py   28 例：登记校验/选路占座/阻塞与暂缓/完整编排/三类释放/
                            重订/取消/并发/重启/印房实物调拨/晚点签收/整线越点合并
  test_shuttle_http.py       5 例：组合服务器端到端、请求号约定、并发 HTTP、
                            CLI 组合服务器重启、shuttle-only 服务器
docs/shuttle.md             本文件
```

| 想验证的规则 | 复跑方式 |
| --- | --- |
| 最早到达 → 趟数最少 → 编号字典序；同分钟衔接；300 组暴力对拍 | `python3 -m unittest tests.test_shuttle_routes -v` |
| 到站晚于发车、唯一编号、请求号冲突 | `TestTripRegistration` |
| 受理占全程余位；容量满后第二件 `no_route`；首次无路不阻塞原业务 | `TestApplyAndRouteChoice` |
| 调拨中不能领取/新报名；旧报名暂缓不 stale、结束后恢复资格、可撤销 | `TestExchangeBlocking` |
| 准点发车清单、提前签收拒绝、错柜台拒绝、无装车记录拒签、重复签收 | `TestDepartureAndSignoff` |
| 未装发车释放全部未装腿、在途腿幸存、中间签收后按原截止重订 | `TestSeatReleaseAndReroute` |
| 停运释放、越点释放、时钟单调、无路线重订保持待调拨、在途不可取消 | 同上 |
| 并发申请容量 1 不超卖（服务层 10 线程 / HTTP 8 线程） | `TestConcurrency`、`CombinedShuttleHttpCase` |
| 重启恢复时钟/清单/占位/位置/原应答并可续办 | `TestRestart`、`ShuttleHttpRestartCase` |
| 印房 `PSITEM-*` 实物可调拨并在目标柜台 `/claims` | `TestPrintshopItemTransfer`、demo §11 |
| 全部规则串一遍且输出可复现 | `python3 -m shuttle.demo`（连跑两次归一化后 `diff` 为空） |
