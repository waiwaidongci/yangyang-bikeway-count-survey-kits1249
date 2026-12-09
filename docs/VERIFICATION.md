# 两秒一拍校验台：错拍判定、处置与借盒

## 基本模型

- **校验台（bench）**：每 `BEAT_SECONDS = 2` 秒打一拍，是盒上记录拍数的时间基准。
- **单（order）**：某只盒在某台台上连续测量的一段，含 `start_at`、`end_at`、`ticks`（实测拍数）。
- **盒（box）**：被测计数盒。同一只盒在同一台台上的多张单组成一个校验组。
- **合格证（certificate）**：由台签发、挂在盒上，状态为 `in_use` / `revoked` / `reinstated`。

## 合格判据（修复后的校验接口）

`record-counter-verification` 把同盒同台的单按起始时刻排序，作为**一条连续序列**整体判定，
只有同时满足下列条件才合格（无任何 finding）：

1. **同一起拍时刻**：每张单的起点对 2 秒取模得到同一个相位（`beat_origin_mismatch` 之外）。
2. **连续无缺口、无重叠**：后一张单的起点恰为前一张单的终点（违反记 `beat_sequence_gap`）。
3. **整组不超速**：序列的总拍数不超过整段时长按 2 秒折算的容量（违反记 `beat_overspeed`）。

### 为什么旧接口"拆单就报超速"

旧实现对每张单独立做 `ticks > (end_at - start_at) // 2` 的整数折算。拆单后，落在共享边界上的
那一拍无法归属于任一段的独立容量，奇数秒片段的取整又会丢掉半拍余数，于是一段本来合格的连续测量
被切成两张单后各自越限，整盒明明合格却报超速。新接口只在整组层面比较总拍数与整段容量，逐单只保留
相位与连续性检查，拆分本身不再产生超速。

## 错拍、停盒与停台

一次不合格的校验在 `(box, bench)` 上留下一条错拍边。错拍的根因只有两种：**盒坏**或**台坏**。
处置必须为每条边至少停掉其中一端，即盒/台二分图上的一个点覆盖。

- **停盒（box suspension）**：该盒退出可借盒池，代价是少一个可借单位，不直接撤证。
- **停台（bench suspension）**：撤掉这台签发的所有**在用**合格证（`in_use → revoked`，
  原因 `bench_stopped`）。撤证数即该台当前的在用证负载。

`plan-misbeat-disposition` 在错拍二分图上枚举连通分量并做确定性搜索，输出：

- `tradeoff`：每种停盒数量 `stopped_boxes` 下，最少需要撤的证数 `revoked_certificates`；
- `recommended`：在最小撤证数前提下取停盒数最少的那套覆盖，并给出具体的停盒、停台清单与代价。

`apply-misbeat-disposition` 校验所选集合确实覆盖全部错拍边后落盘：登记停用、按台批量撤证。
覆盖不完整返回 422 `disposition_incomplete`；试图停一台已被健康复检证明完好的台返回 409
`bench_certified`。

## 晚到复检与借盒

`record-bench-reinspection` 记录某台的复检结论：

- `healthy=true`：删除挂在该台上的全部错拍边、解除该台停用，并把因 `bench_stopped` 误撤的证
  恢复为 `reinstated`（`revoked_at`/`revoke_reason` 清空，记 `reinstated_at`）。
- `healthy=false`：只登记结论，不清错拍、不恢复证。

`lend-counter-box` 的借出门限按当前状态实时判定：

1. 盒已停用 → 409 `box_suspended`；
2. 盒仍挂着未被健康复检洗清的错拍 → 409 `misbeat_open`（仍有问题的盒借不走）；
3. 没有 `in_use` 或 `reinstated` 的证 → 409 `no_valid_certificate`；
4. 否则放行并返回可用证清单。被健康复检恢复的证可正常用于借盒。

## 动作一览

| 动作 | 用途 |
| --- | --- |
| `register-verification-bench` | 登记校验台 |
| `record-counter-verification` | 提交一批校验单，按整组判定错拍并落盘证据 |
| `issue-conformity-certificate` | 由台给盒签合格证 |
| `list-conformity-certificates` | 按盒/台/状态筛选合格证 |
| `plan-misbeat-disposition` | 输出停盒数→最少撤证数前沿与推荐处置 |
| `apply-misbeat-disposition` | 执行停用与撤证 |
| `record-bench-reinspection` | 晚到复检，健康则恢复误撤证、洗清错拍 |
| `lend-counter-box` | 借盒出门校验 |
| `inspect-verification-status` | 台、停用、复检、错拍与可借性总览 |

完整可重放流程见 `fixtures/verification.json`，可用
`python3 -m service --db state/verification.sqlite3 demo --scenario fixtures/verification.json` 运行。

## 并发与性能

所有动作经 `Application` 在单条 `BEGIN IMMEDIATE` 事务内提交，WAL 模式下读不阻塞写、写串行化，
重复提交靠约束与幂等响应收敛。6 名查验人员并发只读总览时，实测 95 分位延迟约个位数毫秒，
满足 95% 响应在 100 毫秒以内的要求。
