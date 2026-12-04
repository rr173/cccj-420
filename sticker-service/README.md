# 儿童动物贴纸画 · 协作服务

合成图形的儿童动物贴纸：从背景库拖出一个贴纸，用选定的「脸」与「躯体」部件
生成独立角色。两台平板可离线编辑、合并、派生；老师可退回部件；作品可盖章；
拖动达到 10,000 次后使用压缩同步历史；从未同步的旧平板可附**精确来源证明**
送回压缩截点之前的作品。

在盖章服务之上另有**动物贴纸交换会后端**（`exchange` 包）：学生把盖章作品
印出的实体贴纸寄存到柜台、按偏好报名场次，组织者开单撮合 2–4 人的交换圈，
逐圈确认后一次性转手，最后到实际寄存柜台扫码领取。详见
[`docs/exchange.md`](docs/exchange.md) 与 [`docs/exchange-design.md`](docs/exchange-design.md)。

在同一套约定上还有**学校印房补印后端**（`printshop` 包）：汇总未取消、未交付
预订的逐款缺口（扣除合格实物与印单待验格），按「总费用最低 → 超缺口格数
最少 → 版式编号计数向量字典序最小」求最优排版开单；按纸号/格号分批验收
合格或废品、可停印使未验格失效；发放时按登记顺序为更早预订逐款保留，
套包足额才原子交付到同一寄存柜台，印房实物号可追溯到唯一合格格且不能被
人工寄存入口另行登记；学生随后沿用现有领取（`/claims`）与交换（`/entries`）
入口。详见 [`docs/printshop.md`](docs/printshop.md)。

实现是无第三方依赖的纯 Python，全部作画记录内容寻址（sha256），设计见
[`docs/design.md`](docs/design.md)。

## 运行

```bash
cd sticker-service

# 单元测试（覆盖作画服务与交换后端，含撮合最优性暴力对拍）
python3 -m unittest discover -s tests -v

# 交互式复现：接受 / 拒绝 / 等待材料、离线修订、盖章、压缩、旧平板证明
python3 -m sticker.demo
python3 -m sticker.demo --seed 7 --threshold 3

# 交换会：端到端叙事场景（寄存 → 报名 → 开单 → 拒绝/重撮合 → 交割 → 领取）
python3 -m exchange.demo

# 交换会：本地 HTTP 后端（写操作带请求号，同号同内容重送返回原应答）
python3 -m exchange.http --data-dir ./exchange-data --port 8080

# 印房：一条命令复跑完整补印/验收/停印/FIFO 发放/柜台衔接叙事
python3 -m printshop.demo

# 印房：组合 HTTP 后端（印房路由 + 现有 exchange 路由同端口，默认 8090）
python3 -m printshop.http --data-dir ./printshop-data --port 8090
# 仅印房（独立盖章权威 + 内存柜台）：
python3 -m printshop.http --printshop-only --data-dir ./printshop-only-data --port 8091
```

> 不需要安装依赖，也不需要在项目目录内运行解释器加载外部文件；`sticker`
> 与 `tests` 都是本地源码。

## 代码结构

```
sticker/
  model.py        内容寻址记录：part / derivation / seal / return / attestation / bundle / snapshot
  replica.py      单台平板：库、拖动、分类、退回、盖章、导出 bundle
  merge.py        bundle / return / attestation 的幂等合并，等待队列重试
  compaction.py   10,000 次拖动后的状态视图压缩，快照接收与 seal 重建
  server.py       画布合并点：接收 bundle、发放快照（交换后端复用为盖章权威）
  demo.py         七个可复现场景
exchange/
  service.py      交换领域服务：寄存、报名、开单、确认/拒绝、领取，请求号幂等
  matching.py     精确最优整圈撮合（最大成交 → 最小名次和 → 字典序）
  journal.py      仅追加、逐行校验、fsync 的持久化事件日志与重放
  http.py            标准库线程化 HTTP 入口
  fixtures.py     用原作画流程造盖章作品的测试夹具
  demo.py         可复跑的完整交换会场景
printshop/
  solver.py       缺口排印精确优化（费用 → 超格数 → 编号计数向量字典序，记忆化 DP + 暴力对拍）
  service.py      印房领域服务：预订、缺口汇总、开单、分批验收、停印、FIFO 发放、请求号幂等
  journal.py      印房事件日志（与 exchange.journal 同校验/fsync 契约）
  counter.py      交付包投影进现有 exchange 寄存柜台；组合引导 open_combined（重启重放顺序）
  http.py         组合 HTTP 入口（印房 + 原 exchange 路由同端口）与 --printshop-only 入口
  demo.py         可复跑的完整印房叙事（坏格补印、停印、FIFO、领取/交换衔接、重启）
tests/test_service.py
tests/test_server.py
tests/test_exchange_*.py
tests/test_printshop_solver.py  tests/test_printshop_service.py  tests/test_printshop_http.py
docs/design.md  docs/exchange.md  docs/exchange-design.md  docs/printshop.md
```

## 三种结果的复跑方式

| 结果 | 触发 | Demo / 测试 |
| --- | --- | --- |
| **接受** | 两个部件未被退回、祖先闭包完整 | `demo` §1、§2；`TestDerivationAndChains` |
| **拒绝（blocked）** | 作画时本机已知该部件被退回 | `demo` §3、§7；`TestReturn` |
| **等待更多材料（waiting）** | 接收方缺少祖先内容，且没有精确证明 | `demo` §6、§7；`TestLateUnsyncedTablet` |

`demo` §7 在同一段输出里同时给出 `accept` / `blocked`（重复为 `duplicate`）/
`waiting` → 补齐来源后 `pending`，说明三类结果都可以用同一条命令复跑，且同一
seed 输出一致。
