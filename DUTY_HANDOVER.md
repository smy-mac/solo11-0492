# 值守移交（Duty Handover）设计说明

## 决定：值守责任记在「现场责任范围」层，而不是整张许可层

`Shift(topology, duty_handover=True)` 启用可选的值守移交；默认关闭，关闭时
所有原有方法签名与行为不变（`tests/test_shift.py` 全部保持通过）。

不把整张许可作为唯一交接单位，因为任务要求同一许可下相互牵连的现场责任
不能拆给两人，而独立工区（甲在 A、乙在 B）应当能由白班继续管理。责任的
最小记录单位是**活的现场责任项**：

| 责任项 key | 来源 | 几何范围 |
| --- | --- | --- |
| `crew:<permit>:<crew>` | 尚未撤清（`CrewPhase != CLEARED`）的班组 | 班组区段 |
| `handback:<permit>:<section>` | 该区段仍在 `SectionStatus.pending_handover` 中（交接凭证未签完） | 单个区段 |
| `vehicle:<instruction>` | 未关闭运料指令的**当前占用**（`Transfer.footprint`：在途=整条车路，到货=终点，关闭=空） | 当前占用 |

两项责任在 `Topology.conflicts` 判定下只要存在**共用区段、同一隔离区或共用
防护边界**就有边；沿边求传递闭包得到纠缠组件。每个组件必须只对应一名值班员
——提案生效时，声明范围必须是若干个完整组件的并集。

## 提案生命周期（公开入口）

1. `grant(at, permit, crews, duty_officer=...)`：启用时登记许可的初始值班员，
   并为每个新班组责任项写入初始归属。
2. `propose_handover(at, proposal_id, permit, initiator, crews, outgoing,
   incoming, instructions=None, sections=None, evidence=None)`：由**仍在场**
   （`ON_SITE`）的班组发起；提案文档列明实际移交的 `crews`、未关闭的
   `instructions` 与待交回的 `sections`（后两者缺省时按所选班组区段与当前
   占用自动推导）。
3. `confirm_handover(at, proposal_id, officer, evidence)`：只有 `outgoing`/
   `incoming` 两人能签；每次签字记录当时重算的最终范围指纹。两人的指纹都
   必须等于生效时重算的范围指纹。
4. `effect_handover(at, proposal_id)`：重新计算闭包并校验——
   - 声明范围不得漏掉任何被纠缠进来的责任项（`duty_entanglement`）；
   - 声明项必须仍然存活（`proposal_scope_changed`）；
   - 双方确认齐全且指纹覆盖最终范围（`proposal_confirmation_missing` /
     `proposal_confirmation_stale`）；
   - 闭包内各项当前归属必须是 `outgoing`（`duty_outgoing_mismatch`）。
   通过后只把闭包内责任项的 `duty` 归属改为 `incoming`，并记录
   `duty_handover_effected` 事件。许可号、班组阶段、工具清单、车路、车辆
   阶段一律不变，也不触碰 `pending_handover`。

查询入口区分两类状态：

- 待确认提案：`proposals()` / `pending_proposals()` / `proposal(id)` /
  `proposal_blockers(id)`（可在任意 `cutoff` 回看）。
- 当前生效值守责任：`duty_responsibilities()` / `duty_owners(cutoff=...)`；
  仍在占用的区段与未签完的交接仍直接从 `snapshot().sections[*].pending_handover`、
  `snapshot().permits[*].occupied`、`snapshot().transfers[*].footprint` 查得，
  另有 `pending_section_handovers()`。

所有带值守责任的现场动作都新增末尾关键字参数 `officer=None`：
`grant(duty_officer=...)`、`begin_handover`、`enter / clear_crew /
withdraw_reservation / dispatch / reroute / confirm_arrival / close_transfer /
handover / restore`。启用时省略 `officer` 一律以 `duty_officer_required` 拒绝；
非当前责任人以 `duty_not_responsible` 拒绝；动作的**结果范围**与他人责任纠缠
时以 `duty_scope_entangled` 拒绝；`restore` 在责任项全部消失后的收尾路径还会
校验操作者是已登记值班员（`duty_officer_unknown`）。身份字符串在比较前
strip，`' night '` 等价于 `night`。被拒绝的调用不产生事件、不改状态。
四个预检查询 `entry_blockers / dispatch_blockers / handover_blockers /
restoration_blockers` 也接受可选 `officer=`，可在操作前看到值守拦截项。

`observe_isolation` 与 `observe_signal` 是安全事实/观察记录入口（各自有证据
规则，且基线 demo 依赖其无值班员调用），不转移值守责任、也不参与指挥链；
值守闸门独立于隔离/信号状态，因此观察入口不能绕过任何责任检查。

## 关键缺口的闭合：改道按改道后的实际占用定责

原有 `_claims` 在检查车路时跳过本车所属许可（`key == permit`）和本车
（`transfer == instruction`），所以同一许可内拆分后，只给车加值班员字段、
照跑原检查会放过 `W→X→A` 改道。`reroute` 在原有检查之外新增两道值守闸门：

- 指令归属：`vehicle:<T>` 的当前值班员必须是操作者（旧白班改已接走的车路
  → `duty_not_responsible`）；
- 范围扫描：用**新车路**（改道后的实际占用）对全部活责任项（含同许可的
  班组与未交回区段，不做许可排除）做冲突扫描，凡与他人归属项共用
  区段/隔离区/防护边界即拒绝。

## 同一场演练说明决定（`rail_access/duty_drill.py`）

拓扑：`A(zone_a)`、`B(zone_b, {guard_xb})`、`W(zone_w)`、`X(zone_x,
{guard_xb})`；链接 `W-A`（T 原车路）、`W-X`、`X-A`（合法改道）。
`W/A/B` 互不冲突；`X` 与 `B` 只共用防护边界 `guard_xb`；四区隔离均为
`isolated`；无其他许可/车辆。P1 下甲@A（工具 wrench×1）、乙@B 均已进场且
A/B 交接未签；T 在途 `W→A`，初始值班员 `day`。

选定的拆分分支（`tests/test_duty_handover.py::SplitDecisionDrillTests`）：

1. 甲发起仅含 `{crew 甲, handback A, vehicle T}` 的提案 H1；该组件与乙/B
   独立，双方确认后生效：甲/A/T → `night`，乙/B 仍归 `day`。
2. 夜班申请 T 改道 `W→X→A`：新占用经 `guard_xb` 与白班名下乙/B 相连，
   `duty_scope_entangled` 被挡，车路保持 `W→A`，无 `transfer_rerouted`
   事件；白班再改道/替甲撤清/签 A 均被 `duty_not_responsible` 拒绝。
3. 夜班办 T 到货（占用缩为终点 A）、关闭；用错误工具数 `wrench:2` 撤清甲
   得到 `tool_inventory_mismatch` 且甲仍 `on_site`；报齐 `wrench:1` 后
   甲 `cleared`。
4. A 仍待交回：白班签 A 被拒；当前负责人夜班按原有现场条件完成
   `handover('A','P1',...)`。
5. 夜班新派 T2 走 `W→X→A` 借白班 B 范围，被 `duty_scope_entangled` 挡；
   省略 `officer` 的各类动作全部被 `duty_officer_required` 挡下。
6. 回查生效前截止时刻（第 12 分钟）：`duty` 中甲仍属 `day`、甲 `on_site`、
   T 仍在 `('W','A')` 且 `dispatched`。

纠缠与到货复核（`EntanglementRevalidationTests`）：把 T 初始车路换成
`W→X→A` 时，仅列甲/A/T 的提案其闭包还包含乙/B，生效被
`duty_entanglement` 拒绝；T 实际到货后占用只剩 `{A}`，旧通道不再连接乙，
此前签字的指纹失效（`proposal_confirmation_stale`），双方重新确认后才
生效；到货后新建的甲-only 提案因范围确实与乙独立可直接生效。

对照分支（同一范围层机制，不是第二种模式）：若提案明确把甲、乙两个独立
组件都列入并由双方确认（即演练中「授权覆盖整张许可」），生效后夜班同时
拥有 B，同一 `W→X→A` 改道通过（`test_whole_scope_proposal_covering_yi_too_allows_the_x_reroute`
与 `run_whole_permit_narrative()`）。

## 测试

```
python3 -m unittest discover -s tests -v
```

共 24 个用例：原有 7 个基线用例不变，新增 `tests/test_duty_handover.py`
17 个用例覆盖上述全部公开入口、加固面（`begin_handover` 闸门、身份归一化、
预检查询、收尾恢复身份）与截止时刻回查；`python3 -m rail_access.duty_drill`
可打印两条分支的演练 transcript。
