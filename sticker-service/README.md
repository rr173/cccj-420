# 儿童动物贴纸画 · 协作服务

合成图形的儿童动物贴纸：从背景库拖出一个贴纸，用选定的「脸」与「躯体」部件
生成独立角色。两台平板可离线编辑、合并、派生；老师可退回部件；作品可盖章；
拖动达到 10,000 次后使用压缩同步历史；从未同步的旧平板可附**精确来源证明**
送回压缩截点之前的作品。

在盖章服务之上另有**动物贴纸交换会后端**（`exchange` 包）：学生把盖章作品
印出的实体贴纸寄存到柜台、按偏好报名场次，组织者开单撮合 2–4 人的交换圈，
逐圈确认后一次性转手，最后到实际寄存柜台扫码领取。详见
[`docs/exchange.md`](docs/exchange.md) 与 [`docs/exchange-design.md`](docs/exchange-design.md)。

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
tests/test_service.py
tests/test_exchange_*.py
docs/design.md  docs/exchange.md  docs/exchange-design.md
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
