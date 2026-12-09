# 当周票据合成分与学员选拔

辅导员在 09:40 把当周校读票据合成学员技能掌握分，按分数线定人选。本文档说明计分口径、
批次回读核对、代次只读、撤票与重试语义，以及对应的性能指标。

## 1. 计分口径：每张票据一次独立复核，等权平均

一张票据先按本行的 `checks`（回读项数）和 `errors`（错项数）独立算分：

```text
score = round(100 * (checks - errors) / checks)
```

学员的当周掌握分是其当周**每张有效票据分数的等权平均**，而不是把所有项数、错项合并后
再算一次。这样长票据不会凭项数多就压掉短票据的分量——每张票据都是一次独立复核。

业务样例：乙有「6 项错 2」和「94 项错 8」两张票据。

| 口径 | 计算 | 分数 | 86 分准入 |
|---|---|---|---|
| 拆票接口只认 94 项那张 | `round(100*86/94)` | 91 | 入选（误判） |
| 按 100 项 10 错合并 | `round(100*90/100)` | 90 | 入选 |
| **每张独立、等权平均（本系统）** | `(67 + 91) / 2` | **79** | **不入选** |

等权模型下可证明的拆票不变量：当各片正确率相同时，把一张票据拆成任意多张，
均分与合票严格相等（见 `test_split_invariance_holds_when_pieces_have_equal_accuracy`）。
而接口「只认其中一张」或「按项数合并」会让准入结论随拆法变化，本系统以等权平均消除这种随意性。

## 2. 批次回读：项数、错项、张数三数一致

票据带 `batch`（批次）。`/v1/weekly/reconcile` 把同一批次各票据的 `checks`、`errors`
求和并统计票据张数，与批次自报总数逐字段核对；任一字段对不上即返回 400 并指出
批次号、字段名、自报值与实拆值。同一批无论拆成几张，三数都必须一致。

## 3. 只覆盖有效票据

计入合成分的票据须同时满足：`status=approved`（未撤票）、学员匹配、周次匹配、
量表版号（`rubric_revision`）匹配，可选技能匹配。撤票（tombstone）后重新发布，
该票据立即从合成分和选拔名单中消失。

## 4. 代次只读、撤票即时、重试不重复计分

- 三个查询接口都从当前发布代次校验过的完整快照（`checked_snapshot`）读取，
  一次请求内看到的是同一代次的完整票据；草稿入库但未发布时不可见。
- 撤票产生新代次后，路线立即少掉该票据（`test_withdrawn_ticket_leaves_route_immediately_in_new_generation`）。
- 写操作走 `journal.once` 的 `Idempotency-Key`：同账号同键同内容重放读回原结果，
  不产生新票据、不重复计分；同键换内容返回 409。

## 5. 性能

发布代次不可变，因此票据在每个代次只完整解析、校验一次并建立按周索引
（`weekly_service.SnapshotCache` + `weekly.build_index`），查询路径只做算术聚合。
基准脚本 `python3 -m tests.bench_weekly` 回放 6000 张票据、32 路并发：

- 95% 查询延迟约 15–35ms（上限 250ms）；
- 峰值内存约 48MiB（上限 256MiB）。

## 6. 接口

| 方法 | 路径 | 角色 | 输入 |
|---|---|---|---|
| POST | /v1/weekly/summary | viewer+ | `learner`、`week`、可选 `rubric_revision`、`skill` |
| POST | /v1/weekly/roster | viewer+ | `week`、可选 `cutoff`（默认 86）、`rubric_revision`、`skill` |
| POST | /v1/weekly/reconcile | viewer+ | `batches`（每项含 `id`、`checks`、`errors`、`tickets`） |

分数线语义：`weekly_score >= cutoff` 入选，因此默认 86 分及以上入选，86 分以下不入选。
CLI 对应 `weekly-summary`、`weekly-roster`、`weekly-reconcile` 三个子命令，输入为 JSON 文件或 `-`。
