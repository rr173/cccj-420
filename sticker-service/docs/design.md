# 儿童动物贴纸画服务 — 设计说明

本项目实现一个可协作的儿童动物贴纸画服务：背景库拖出贴纸，用「脸」和「躯体」
两个部件合成一个独立角色；两台平板可以离线编辑、合并；老师可以「退回」部件；
作品可以「盖章」；历史在 10,000 次拖动后压缩同步；从未同步的旧平板可以带着
压缩截点之前的作品回来，但必须附**精确来源证明**。

代码是不依赖第三方包的纯 Python，所有记录**内容寻址**（sha256 十六进制短 id），
因此：同一派生的 id 永远相同；篡改任何形状/链条都会使 id 对不上；重放天然幂等。

---

## 1. 领域模型（`sticker/model.py`）

| 概念 | 说明 |
| --- | --- |
| **shape** | `(geom, color)`。只描述几何与颜色，可被多个来源复用。 |
| **part** | 具体部件：`kind`（face/body）、`shape`、`chain`（来源链）。`part_id = H(kind, shape, chain)`。 |
| **derivation** | 一次拖动：把**一个确切脸部件**和一个**确切躯体部件**合成为角色。记录 `face`/`body` 的 part id、当时看到的 shape，以及**两条来源链**（复制进记录，不引用）。`derivation_id = H(canvas, face_id, body_id, face_shape, body_shape, face_chain, body_chain)`。 |
| **work** | 派生在画布上的一次实例：`work_id = H(canvas, derivation_id)`。同一次派生在两台平板上得到同一 work id。 |
| **seal** | 老师的盖章 + **当时有效的证明**（确切部件、形状、两条来源链、接受时的 epoch）。证明本身内容寻址，永不删除。 |
| **return** | 老师退回**一个确切部件**（按 part id，不按形状）。`cut_epoch` 是发放退回时的权威纪元（逻辑时钟，不用墙钟）。 |
| **attestation** | 给压缩截点之前的作品使用的、自包含的精确来源证明：完整闭包（所有可达派生）+ 所有具体部件 + 声明的工作 id（+ 历史 seal）。 |

关键点：

- **来源链是派生的身份的一部分**。同几何同颜色的部件，从不同背景拖出就是不同的
  part id，因此退回旧部件不会碰到替换来源的新部件（见 `test_same_geometry_and_colour_from_another_source_is_unaffected`）。
- **派生身份只看两个确切 part id**，与作者、时间、离线状态无关 —— 这是重复派生
  不产生两个待处理件的根本原因。
- 部件的 shape 和 chain 会被重新哈希校验；`check_derivation` 会从复制进派生的
  `face_shape + face_chain` 重算 part id，偷换几何立刻被拒（`test_attestation_with_wrong_shape_is_refused_and_not_guessed`）。

## 2. 拖动与派生（`sticker/replica.py`）

`Replica.drag(face, body)`：

1. `drags += 1`（这是压缩计数的唯一来源，重复拖动也算）；
2. 校验两个部件；用 `make_derivation` 生成派生（记录两条链）；
3. 用**本机已知的退回**分类；
4. 若部件已被退回 → `blocked`（并且记住这次拒绝，重放会是 `duplicate`，不会反复“新拒绝”）；
5. 否则提交：`work` 状态 `pending`，链条完整保留。

派生出来的部件（`model.derived_part`）把父派生的 id + work id 接到来源链末端，
于是「继承」是可以逐环检查的。

## 3. 退回与继承

- 退回按 **part id**（provenance），不按 shape。这直接满足「换成另一来源但几何和
  颜色相同的部件不受影响」。
- 「它和所有继承它的尚未盖章部件都不能再用于新画」：分类时沿**两条来源链的全部祖先**
  找出被退回的 part id（`_ancestry`），任何一条到达它 → 不能用于新画。
- **已盖章作品保留旧部件和当时通过的证明**：seal 的 proof 是不可变的，退回不会改动
  它；作品状态仍是 `sealed`。但**已盖章作品的部件也不得用于新派生** —— 所以
  `test_sealed_work_cannot_be_used_to_evade_a_return` 中，从已盖章派生出来的部件再
  用于新画会被 `blocked`。盖章保护「已经完成的画」，不保护「拿它的部件去画新的」。
- 退回后本机重新评估所有 `pending` 工作：会被挡的变成 `revision`（保留两条链），
  等老师处理；`sealed` 工作不动。

## 4. 离线派生与重新联网

两台平板各自离线拖动。合并 bundle 时：

- work id 由内容决定，相同派生 → `duplicate`，**不产生第二个待处理件**。
- 如果平板上画的时候还没见过退回，而合并时拿到了退回：该 work 被判为 `revision`
  （**不是静默接受，也不是丢弃**），保留 `face_chain` 与 `body_chain` 两条链。
- 如果合并时这台平板**早已**知道该退回（`derivation.base_epoch < return.cut_epoch`），
  该 work 会被判为 `blocked` 并记录拒绝原因 —— 不能「补画」一个本该被挡的作品。

判断「见过没」不靠墙钟：派生记录 `base_epoch`（作画时本机已知的最新权威退回纪元），
退回记录 `cut_epoch`。两台平板的系统时间可以完全不同，纪元是唯一比较依据。

## 5. 盖章（`seal`）

- 只有 `pending` 的工作能盖章；`revision` 必须先处理（`test_revision_can_still_be_reviewed_but_not_sealed_until_replaced`）。
- seal 的 proof 固化了确切部件与两条链，`proof_id` 内容寻址；篡改会被 `check_seal` 检出。
- 已盖章作品不因后续退回而改变，**也不会成为新派生的合法性来源**（见 §3）。
- 合并 seal 时要求对应派生存在且证明逐字段匹配；revision / rejected 的工作不会被旧
  seal 复活。

## 6. 压缩同步（`sticker/compaction.py`）

触发：`replica.drags >= compaction_threshold`（默认 10,000）。`compact()` 也接受
`force=True` 便于演示。

快照保留一个**状态视图**，而非动作日志：

- 所有 `pending` / `revision` 工作，连同其两条链**和链上全部祖先**（否则接收方无法
  重放闭包）；
- 所有 `sealed` 工作：保留 seal proof，**派生本身可以压缩掉**，因为 proof 足以
  重建（`model.derivation_from_seal` 会重算 part/derivation/work id，任何篡改都重建失败）；
- 所有 `return`，以及它们命中的确切 part id；
- 当前纪元（`>= cut_epoch`）的派生全量保留，供刚加入的平板重放；
- 其余派生只保留 **tombstone**（`derivation_id`、`work_id`、两个 part id），足以
  「认出这是已处理过的重放」，绝不足以伪造形状；
- 已拒绝的工作只保留 `work_id -> 原因`。

新平板 `adopt_snapshot`：先整体校验信封与每条记录；任何不可重建的 seal 都会导致
**整份快照被拒**（部分采纳比不采纳更危险）。接收后派生数量 = 快照保留数 + seal 重建数，
**不会拿到全部中间动作**。

## 7. 从未同步的旧平板 + 压缩截点之前的作品

旧平板（`base_epoch=0`）送来早于压缩截点的作品时：

1. 接收方先走普通合并。若作品的来源链上引用了**已被压缩掉**的祖先，它既无法验证
   也无法重放 → 该 work 进入 `quarantine`，报告 `waiting`，**绝不按当前形状猜测**，
   **绝不把未知当有效**。
2. 旧平板用 `build_attestation` 附上**精确来源证明**：整个可达派生的闭包 + 所有具体
   部件 + 声明的 work id（+ 历史 seal）。接收方校验：
   - attestation id 与内容一致；
   - 每个派生重新哈希通过、每个部件的 id 与其 shape+chain 一致、且与派生里复制的
     形状一致；
   - 闭包完整（祖先全部在内或被本地已有）；
   - 声明的 work 在闭包内。
   全部通过才**原子地**吸收（任何一项不过，整份证明被拒，什么都不吸收）。
3. `merge_attested_drag` 允许在接收方直接重放一个有证明依赖的派生：证明不过就是
   `waiting`，不会落成作品。

若接收方本来就知道退回，即使证明有效，该作品仍会按纪元正确分类：作品画于退回
之前 → `revision`（保留两条链）；画于退回之后 → `rejected`
（`test_never_synced_tablet_with_pre_cut_work_is_asked_for_exact_proof` 中接收方知道
退回，但作品早于退回，故为 `revision`）。

## 8. 重放不重复

三种保护同时生效：

- 派生 / work / seal / return 全部内容寻址：同一个记录重放就是同一个 id；
- 本地已有 `works[work_id]` → `duplicate`；已拒绝的 work id 同样被记住 → `duplicate`；
- 已合并的 attestation id → `duplicate`（但仍会先校验内容，防止 id 碰撞被当成重复）。

`tests/test_service.py::TestTwoTabletsOffline::test_replaying_the_same_bundle_never_duplicates_pending_work`
覆盖了重复 bundle 五连放，待处理件始终只有 1 个。

## 9. 如何复跑接受 / 拒绝 / 等待更多材料

```bash
cd sticker-service

# 全部单元测试
python3 -m unittest discover -s tests -v

# 七个可复现场景（含 accept / block / waiting / 证明 / 压缩 / 盖章）
python3 -m sticker.demo
python3 -m sticker.demo --seed 7 --threshold 3

# 单独跑某一类（discover 方式，无需 tests 成为包）
python3 -m unittest discover -s tests -p "test_service.py" -v -k TestReportReruns
```

Demo 第 7 节就是三种结果的同一份输出：

- **接受**：`drag` 返回 `accepted`，work 变 `pending`；
- **拒绝**：作画时本机已知道该退回 → `drag` 返回 `blocked`（重复同一拖动返回
  `duplicate`，不会变成两件待处理）；
- **等待更多材料**：把只含派生、不含祖先闭包的 bundle 发进压缩过的接收方，报告
  `waiting` 且 work 进入 `quarantine`；补发精确证明后同一 work 转为
  `pending` / `revision`（`retry_quarantine` 在后续 bundle 到达时会自动重试）。

每个状态都来自内容地址与证明校验的确定性结果，因此同一 seed、同一命令重复运行会
得到相同 id 与相同分类。

## 10. 已知边界

- 退回纪元 `cut_epoch` 是单调度逻辑时钟：服务端发放退回时应保证纪元单调递增
  （`Replica.issue_return` 用 `epoch+1`，合并时取 `max`）。
- 压缩快照是「视图」，服务端可保留多个历史快照；`compacted_epoch` 只用于防护旧
  快照回滚（`adopt_snapshot` 拒绝 epoch 更小的快照）。
- 部件「来源链」是线性追加的；如果未来需要 DAG 合并（同一部件有两个父），链应改为
  父 id 列表，当前实现不受影响的是内容寻址部分。
