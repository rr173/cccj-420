# 交换后端设计说明

本文件解释 `exchange` 包如何把题目规则落成确定、可持久化、可并发的后端。
操作入口与路由见 [`exchange.md`](exchange.md)；底层记录的内容寻址语义见
[`design.md`](design.md)。

## 1. 分层

```
HTTP 线程服务器 (exchange/http.py)
        │  每请求一线程；请求号取自 X-Request-Id 头或 request_id 字段
        ▼
ExchangeService (exchange/service.py)
   ├─ 内嵌 sticker.server.Server：盖章结果唯一权威（seal/return 原规则）
   ├─ 内存状态：stickers / sessions / orders / receipts / requests
   ├─ matching.optimal_plan：精确最优整圈撮合
   └─ Journal：仅追加、逐行 sha256 校验、fsync 的事件日志
```

领域代码不依赖 HTTP：`ExchangeService` 的方法可直接在进程内调用
（`demo.py` 与服务级测试即如此），HTTP 层只做 JSON 适配。

## 2. 状态模型与不变量

### 2.1 实体贴纸 `stickers[id]`

```
id（全局唯一）、work（原盖章作品）、seal_id、owner、counter、
status = deposited | claimed、reserved（派生视图）、transfers[]、receipt
```

- 寄存时校验 `work` 在原服务中确为 `sealed`；同一 `work` 可寄存任意多枚，
  唯一性只约束物理编号（重复编号报 `sticker_exists`）。
- `reserved` 不是存储字段，而是「存在 pending 订单的 pending 圈把它列为
  交出物」的实时派生结果，因此取消/交割后无需反向修补。
- 交割只改 `owner` 并追加一条带订单/圈标识的 `transfers`；`counter` 不变
  （实物仍留原柜台），直到当前所有人在该柜台扫码，`status` 才变 `claimed`。

### 2.2 场次与报名 `sessions[id].entries[student]`

每人每场只保留一条报名槽位，状态机：

```
active ──withdraw──▶ withdrawn
active ──开单时发现归属/可用性失效──▶ stale        （终态，不复活）
active ──所在圈交割──▶ settled                     （终态）
```

- 偏好清单在写入时校验：非空、每项是已盖章作品、无重复
  （`duplicate_preference`）。
- 18 人上限按 **active 报名数** 实时计数；撤换（`replace_entry`）是同一请求号
  事务内的「先 withdraw 再 submit」两个事件，不会出现中间超限。
- 「报名只对提交时的归属有效」实现为撮合前的资格判定而不是快照字段：
  报名有效当且仅当贴纸仍 `deposited`、`owner == 报名学生`、未被任何 pending 圈
  保留。开单时不合格的 active 报名落 `entry_stale` 事件；交割转手后，其它场次
  引用该实物的 active 报名同样落 stale。物归原主不会回退状态，因为 stale 是
  终态且没有任何事件把它改回 active。
- 同一枚贴纸可在多个场次报名：资格是按贴纸实时判定的，报名之间不互斥；
  一旦它在某场被保留，其它场次只是撮合时不可用，无需修改那些报名。

### 2.3 订单与圈 `orders[id].circles[]`

- 一个场次同时至多一个 `pending` 订单（`order_open`）。订单内每个圈固定 2–4 人，
  记录 `members`（轮换顺序即交接顺序）、`givers`（每人交出的实物）、
  `assignments`（每个收取人 → 收到实物/来自谁/作品/偏好名次）。
- 圈状态机：`pending → settled`（全员确认，最后一人确认触发）或
  `pending → cancelled`（交割前任一成员拒绝）。订单在全部圈离开 pending 后
  置 `closed`。
- 拒绝幂等等效：同一人重复拒绝报 `already_rejected`；取消是单事件，保留随
  `reserved` 派生视图自动解除，原主人仍持贴纸，active 报名可再次开单。
- 交割事件 `circle_settled` 同时携带全部归属变更，服务在一次加锁、一次日志
  批次内应用，保证「整圈一次性转手」。

### 2.4 回执 `receipts[id]`

领取成功即生成内容派生编号的回执并永久保留；贴纸记录回执号，双向可查。
旧订单、旧回执没有任何删除路径。

## 3. 撮合最优性（`exchange/matching.py`）

输入是当场**当前可用**的报名（学生、交出实物、实物作品、有序偏好）。
边 `i → j` 成立当且仅当 j 的偏好清单包含 i 交出的作品；一个圈就是 2–4 个
顶点的有向环，环上每人收到的都是清单内作品。

三级目标按题意字典序比较：

1. 成交学生数最大；
2. 总偏好名次最小（首选 = 1）；
3. 按学生编号升序排列的 `(学生, 收到实物)` 序列字典序最小。

算法：状态是至多 18 位的学生覆盖掩码，记忆化 DFS。每个状态取剩余最小编号学生
为锚点，枚举以它为最小成员的全部可行环（其余成员编号严格更大，故每个环只生成
一次），锚点要么放弃（留空）要么属于恰好一个环。环枚举只在当前剩余集合内进行，
保证跳过锚点后子问题能继续推进。名次和可加，第三级在拼接完整配对序列后整体比较，
因此跨子问题的并列也能正确打破。`tests/test_exchange_bruteforce.py` 用独立的
全枚举（规范化去重环 + 不相交集搜索）对 80 组随机实例逐项对拍。

## 4. 持久化与重放

- 日志每行一个信封：`{version, seq, event, checksum}`，`checksum` 覆盖除自身外
  的规范化 JSON。启动时逐行校验序号连续与校验和，任何损坏直接报错拒启。
- 写路径在服务锁内执行：先追加 `request_record`（请求号、内容哈希、**原始应答
  规范化文本**），再依次追加业务事件并应用；全部 fsync 完成后返回。因此重放能
  同时恢复领域状态与幂等表，同号重送在重启后仍拿回原应答。
- `_apply` 是唯一的状态变更入口，在线处理与重放共用，避免两套逻辑漂移。
- 原贴纸画服务的状态同样由 `bundle_ingested` 事件重放（重放时走原合并逻辑，
  内容寻址天然幂等）。

## 5. 并发等价性

- 全部公开写方法经 `_guarded`：同一把 `RLock` 内完成「查重 → 校验 → 日志 → 应用」，
  所以跨场次并发的开单/确认/拒绝/扫码等价于某个全序执行；读方法也取同一把锁，
  永远读到一致快照。
- 请求号冲突在任何业务事件写入之前判定，冲突调用不留痕迹。
- HTTP 层线程化但无自身可变状态；异常一律转成 JSON 错误信封，不会断连。

## 6. 关键取舍与边界

- 偏好与寄存只承认本服务已知的 `sealed` 作品，杜绝用陌生 id 伪造可接受作品。
- 不提供「强制转让/管理员改归属」路径：归属只由整圈交割或扫码领取改变。
- 18 人上限使位掩码 DFS 精确且快速；若未来放宽上限，应替换为带界搜索，
  三级比较器与事件协议无需改动。
- 日志为单文件追加，适合单机本地后端；多实例部署应把 `Journal` 换成共享
  事务日志，领域层与协议保持不变。
