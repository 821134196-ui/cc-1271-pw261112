# link_sim · 本机双链路链路仿真器（有线 + 无线）

一个**只在本机运行**的离散事件链路仿真器：移动节点（MN）同时接入有线（`wired`）与无线（`wifi`），两条链路的**上行 / 下行质量各自独立随时间变化**。仿真器实现了保序控制报文 ARQ、跨链路大块条带传输、基于双向确认的链路可用判定与控制报文路径保留，并用「来回插拔」「单向失联」「质量波动」三组场景对**整流切换（whole）**与**按类别切换（class）**的丢包与等待进行多种子可复现对比，输出 JSON / CSV / 中文 Markdown / 自包含 HTML 图表报告。

- 仅依赖 **Python 3.11 标准库**，无需安装任何第三方包；
- 不监听端口、不发起网络访问、不创建真实 socket，全部计算在进程内完成；
- 同一场景 / 策略 / 种子的结果**逐字段可复现**（含指标、健康时间线、切换事件）；
- 自带 **8 项需求核验**（`python3 run_sim.py verify`）与 **17 个 unittest 测试**（`python3 run_sim.py test`），当前全部通过。

---

## 一、原始需求 → 实现 → 验证

| 题目要求 | 实现位置 | 自动验证 |
|---|---|---|
| 只在本机运行的链路仿真器 | 纯 stdlib 离散事件引擎 `link_sim/engine.py`；无网络代码 | 代码审查；`meta.local_only=true` |
| MN 同时接入有线和无线，两链路上/下行质量变化不同 | `model.py`（`LinkId` / `Direction` / `Quality`）、`scenarios.py` 四方向独立质量时间线、`links.py` 每方向 FIFO 队列 | 全矩阵运行；时间线 SVG 四方向/两链路状态带 |
| 控制报文需要保序 | `control.py`：单调 csn、接收端 `expected_seq` + 重排缓冲、仅连续序号交付、累计 ACK、重复抑制、RTO 指数退避 | `ordering_is_contiguous()`；测试 `test_fast_matrix_*` / `test_full_matrix_*`；核验 1 |
| 大块传输可跨链路拆分 | `bulk.py`：8192B 分块、节拍注入、加权多路径条带、逐块 ACK/重传、接收端重组 | 测试 `test_class_stripes_across_both_links_in_waves` 等；核验 6 |
| 部署切换前用双向确认判定链路可用 | `health.py` + `strategies.py`：PROBE 上行 + PROBE_ACK 下行；2 次成功 → AVAILABLE，3 次超时 → UNAVAILABLE；所有选路只在 `available_links()` 中进行，事件附 `gate="bidirectional_confirm"` 与证据快照 | 核验 3/4；测试 `TestBidirectionalGate` 全部 4 项 |
| 给未送达的控制报文保留路径 | `control.py`：首发时不可变 `retained_path` 绑定、完整 `path_chain`、重传优先走保留路径、失效才迁移并留痕；`metrics.py` 留存全部记录 | 专用夹具断言 `有线#1 → 有线#2 → 无线#3`；核验 5；测试 `TestPathRetention` |
| 用来回插拔验证 | 场景 `plug_unplug`：有线 6/13/20/27/34/40s 六次物理插拔 | 核验 4；测试 `test_plug_unplug_physical_immediacy_and_reconfirm` |
| 用单向失联验证 | 场景 `one_way_outage`：无线上行 10–24s 单断、有线下行 30–44s 单断 | 核验 3：故障窗口 AVAILABLE 采样占比 0%（各 124 点）；测试同口径 |
| 比对整流切换和按类别切换的丢包与等待 | `strategies.py` 两策略；`compare.py` 8 种子聚合；`report.py` 四类图表 + 时间线 + 中文报告 | `reports/comparison.md`、`reports/report.html`；测试 `test_seed_aggregation_shape` |

---

## 二、快速开始

```bash
# 环境：Python 3.11+（开发与验证使用 Python 3.11.2，仅标准库）
cd /workspace

# 1) 查看场景 / 策略 / 命令
python3 run_sim.py list
#   等价于：python3 -m link_sim list

# 2) 一键完整对比：默认 8 个种子 × 3 场景 × 2 策略 = 48 次仿真
#    随后运行 8 项核验、6 次规范种子详细运行（写 JSONL trace）并生成全部报告
python3 run_sim.py compare

# 3) 只跑需求核验（失败时退出码为 1）
python3 run_sim.py verify

# 4) 运行全部单元测试（17 个，约 7 秒）
python3 run_sim.py test
#    或：python3 -m unittest discover -s tests -v

# 5) 单次运行并打印中文摘要；加 --trace 写逐事件 JSONL
python3 run_sim.py run -s quality_waves -t class --seed 20261202 --trace
```

常用可选参数（`compare`）：

```bash
python3 run_sim.py compare --seeds 2                       # 只用内置种子序列前 2 个
python3 run_sim.py compare --seed-list 20261202,101,202   # 显式种子
python3 run_sim.py compare --scenarios plug_unplug,quality_waves
python3 run_sim.py compare --strategies whole              # 只跑整流
python3 run_sim.py compare --out reports --no-traces        # 改输出目录 / 不写 trace
python3 run_sim.py compare --no-verify                     # 跳过内置核验
```

`run` 子命令的退出码：`0` = 保序连续且三类最终残留（控制未确认、作业未重组、作业未收齐 ACK）均为 0；`2` = 不变量被破坏（可用于 CI 门禁）。`verify` / `compare` 在任一核验失败时返回 `1`。

---

## 三、目录结构

```
/workspace
├── run_sim.py                 # 根入口（等价 python3 -m link_sim）
├── README.md                  # 本文件
├── link_sim/                  # 仿真器包（约 4600 行，纯标准库）
│   ├── __init__.py            # ALL_SCENARIOS / ALL_STRATEGIES / 中文标签
│   ├── model.py               # LinkId/Direction/Quality/Packet/Evt 等基础模型
│   ├── links.py               # 链路状态、每方向 FIFO 序列化队列（256KiB 尾丢）
│   ├── health.py              # 双向探测健康 FSM（UNKNOWN/AVAILABLE/UNAVAILABLE）+ 证据快照
│   ├── control.py             # 可靠保序控制面：csn/重排/累计ACK/退避ARQ/路径保留
│   ├── bulk.py                # 大块分块、节拍注入、加权条带、块 ACK、重组
│   ├── strategies.py          # whole 整流切换 / class 按类别切换
│   ├── scenarios.py           # 3 个正式场景 + fast_scenario + 质量脚本
│   ├── engine.py              # 最小堆离散事件主循环与事件分发
│   ├── metrics.py             # 计数器、等待分布、健康序列、事件/保留记录
│   ├── compare.py             # 多种子运行、均值±标准差聚合、赢家判定、详细运行
│   ├── verify.py               # 8 项需求核验（含 retention_fixture 专用夹具）
│   ├── report.py               # JSON/CSV/Markdown/自包含 HTML+内联 SVG 报告生成
│   ├── cli.py                 # compare / run / verify / list / test 子命令
│   └── __main__.py            # python3 -m link_sim 入口
├── tests/
│   └── test_link_sim.py       # 17 个 unittest（不变量/门控/保留/条带/确定性/报告/CLI）
└── reports/                   # compare 产物（本次 8 种子运行生成）
    ├── comparison.md          # 中文对比报告（结论 + 分场景解读 + 核验表）
    ├── report.html            # 自包含 HTML（4 张分组柱状图 + 3 组场景共 6 张
    │                          #   双链路状态时间线（每场景 whole/class 各一），
    │                          #   悬停提示、键盘可达、浅色/深色主题、无外部依赖）
    ├── comparison.csv         # 48 行 × ~60 指标的各种子明细（UTF-8 BOM，Excel 可开）
    ├── comparison.json        # meta + 聚合 + 48 次运行全量 summary + 8 项核验
    ├── detailed.json          # 6 次规范种子运行的健康序列/事件/保留记录
    └── traces/                # 6 个逐事件 JSONL（trace_<场景>_<策略>_<种子>.jsonl）
```

---

## 四、仿真模型与关键机制

### 4.1 离散事件引擎

- 时间单位为**毫秒**（浮点），`heapq` 最小堆调度；事件类型包括 `TICK`（10ms 节拍）、`CTRL_GEN`（控制报文生成）、`BULK_JOB`（大块作业到达）、`PLUG`（物理插拔）、`TX_DONE`（序列化完成）、`DELIVER`（接收交付）、`END`。
- 每条链路、每个方向各有一个 FIFO 发送队列；序列化时间 = `报文字节 × 8 / (带宽Mbps × 1000)`；队列容量 256 KiB，满则**尾丢并计一次发送尝试**。
- 丢包由独立确定性随机流决定：`random.Random(seed 派生标签)`，标签按 `(全局种子, 链路, 方向)` 区分（有线 tag=0/131 系列、无线 131；上行 0、下行 977），因此四方向的丢包抽样互不相关且可复现。条带化权重抽样使用独立 `bulk_rng`。

### 4.2 四方向独立质量时间线

每个 `Quality` 含 `loss`（丢包率）、`bandwidth_mbps`、`delay_ms` 与状态（好 / 降级 / 差 / 中断），按时间分段插值取值。三个场景都为 `wired-up / wired-down / wifi-up / wifi-down` 分别编写错相脚本，保证「两条链路的上行、下行质量变化不同」是可观测的，而不是同一条曲线的复制。

### 4.3 双向确认门控（部署/切换前置条件）

- 每 50ms 对每条物理在线链路发 PROBE（上行），对端立即回 PROBE_ACK（下行）；探测超时 100ms。
- 健康 FSM：`UNKNOWN`（初始 / 重插后）→ 连续 **2** 次双向成功 → `AVAILABLE`；`AVAILABLE` 下连续 **3** 次超时 → `UNAVAILABLE`（带迟滞，避免抖动翻转）。
- **物理拔出**事件在同一仿真时刻直接置 `UNAVAILABLE`（不等探测）；**物理重插**回到 `UNKNOWN`，必须重新攒够 2 次双向成功。
- 两种策略的一切选路都只在 `health.available_links()` 中进行；每个切换 / 路径事件都带：
  - `gate: "bidirectional_confirm"`、`allowed: true`；
  - `evidence()` 快照：目标链路 `state / ok_streak / fail_streak / last_rtt_ms / physical_present / confirm_streak_required`。
- 关键语义：**单向失联无法通过门控**。例如无线上行单断时 PROBE 有去无回、有线下行单断时 PROBE_ACK 回不来，两类单通都会累计失败；核验实测两个 12.4s 故障窗口内故障链路 AVAILABLE 采样占比均为 **0%**（100ms 采样、各 124 点），窗口外恢复后回到 100%。

### 4.4 保序控制面与路径保留

- 控制报文 csn 从 1 单调递增；MN 发送侧维护 `pending`（含 RTO、attempts、`path_chain`、不可变 `retained_path`）。
- CN 接收侧维护 `expected_seq` 与重排缓冲：乱序报文缓存，只有连续序号按序交付（`delivery_order == [1..N]`），并对每个收到的报文回**累计 ACK** `ack_seq = expected_seq - 1`；MN 收到累计 ACK 后一次清除所有 `csn <= ack_seq` 的待确认报文；重复报文去重并补 ACK。
- 重传 RTO 从 150ms 起按 ×1.8 指数退避，上限 1000ms；**每次路径选择尝试（含被队列尾丢）都计一次 attempt 并重置 RTO 状态**，不做无间隔自旋重发。
- **路径保留**：报文首次被选中发送时绑定 `retained_path`（链路 ID，之后永不改变）；每次实际发送（含重传）向 `path_chain` 追加 `{t_ms, link, attempt, retransmit, queue_accepted}`。重传优先继续走保留路径；仅当保留路径不再 AVAILABLE（或按类别策略的质量重选规则判定迁移）时才迁移到其它已确认链路，记录 `migrated_to_other_path`。仿真结束时仍未确认的报文也会补 `delivered_unacked / pending_at_horizon` 保留记录。
- 专用确定性夹具 `retention_fixture_scenario`（种子 11）：仅一条 csn=1 控制报文在 1.9s 产生，有线下行从 1.9s 起 100% 丢失、无线全程良好。两种策略下该记录都精确为 `retained_path=wired`、链 `有线#1 → 有线#2 → 无线#3`、3 次尝试、430.02ms 后 ACK 确认——把「保留路径 + 失效迁移」的时序钉死。

### 4.5 大块跨链路拆分

- 作业按 8192B 切分（末块为短块）；每个 10ms 节拍、每个作业最多注入 6 个新块（节拍化的发送预算），块进入所选链路队列。
- `class` 策略的条带权重 = 该链路上行**有效带宽** `bw × (1 - loss)`，选路评分 `score = eff_bw / (1 + delay_ms/20)`，在所有 AVAILABLE 链路间按权重抽样分配；`whole` 策略所有块随全局 active 链路。
- 每块有独立块 ACK 与同样的退避重传、重复块抑制；接收端按块集合重组（`chunk_delivered_unique == chunk_generated`），重组完成后作业标记 completed，发送端收齐全部块 ACK 才标记 ack-completed（因此「重组完成但最后一个 ACK 丢失」仍会继续重传）。

### 4.6 指标口径

- `loss_events`（丢包事件总数）= 控制报文 + 大块块的**链路丢包与队列尾丢的发送尝试次数**（一次重传恢复的损失也计数），并拆分为 `loss_events_ctrl` / `loss_events_bulk` 与 `link_loss` / `queue_drop`。
- 等待：控制 `wait_ack_ms`（生成→累计 ACK）的 mean/p50/p95/max；作业 `job_reassembly_wait_ms`（到达→重组完成）与 `job_ack_wait_ms`（到达→块 ACK 齐）。
- **最终交付**口径独立于过程损失：`ctrl_final_undelivered`、`bulk_jobs_incomplete`（重组）、`bulk_jobs_ack_incomplete`（ACK）。本次全部 48 次运行三者均为 0。

---

## 五、验证场景与对比策略

### 5.1 场景（`link_sim/scenarios.py`）

| ID | 中文名 | 时长 | 编排要点 |
|---|---|---|---|
| `plug_unplug` | 来回插拔 | 42s + 9s drain | 有线在 6/13/20/27/34/40s 六次插拔（3 个循环：拔出立即断、重插重新确认）；无线上下行在 15–22s、30–37s 独立质量起伏；4 个 2–6MB 大块在 1.0/5.6/19.6/33.6s 到达，横跨拔线时刻；控制流 100ms 一条共 420 条 |
| `one_way_outage` | 单向失联 | 46s + 10s drain | 物理连接始终保持；无线上行 10.8–23.2s 单断（下行正常）；有线下行 30.8–43.2s 单断（上行正常）；控制 460 条；3 个大块共 1955 块 |
| `quality_waves` | 质量波动 | 44s + 8s drain | 两链路四方向以不同相位在好/降级/差之间阶跃（如有线上行 8–16s、26–34s 降至 18Mbps、丢包 9%）；4 个 2.5–8MB 大块持续施压；控制 440 条 |

另有 `fast_scenario(kind, seed=7)` 缩短版供测试矩阵使用（秒级跑完），以及 `verify.retention_fixture_scenario` 单报文夹具。

### 5.2 两种策略

| 维度 | `whole` 整流切换 | `class` 按类别切换 |
|---|---|---|
| 选路结构 | 全局唯一 `active` 链路承载**所有类别**；首选顺序有线→无线 | 无全局 active；控制与大块各自在 AVAILABLE 链路中决策 |
| 切换触发 | active 被双向门控判 UNAVAILABLE → 整链迁移；首选有线恢复并稳定 1500ms（滞回）后切回 | 控制：保序 + 首发保留路径亲和 + 实时质量评分选路，保留路径失效才迁移并记 `control_path_events`；大块：有效带宽加权条带 |
| 故障窗口行为 | 与 class 一样只能使用门控确认的链路 | 同左，但新报文/新块可逐报文、逐块利用其它已确认链路 |
| 报告中的颜色 | 蓝 `#2a78d6`（深色 `#3987e5`） | 橙 `#eb6834`（深色 `#d95926`） |

---

## 六、实测对比结果（8 种子，2026-12-02 本机）

种子序列 `20261202, 101, 202, 303, 404, 505, 606, 707`；表中为**均值 ± 标准差**（单位：次 / ms）。完整 ~60 项指标与各种子逐行值见 `reports/comparison.json` / `comparison.csv`。

| 场景 | 策略 | 丢包事件 | 控制 ACK 等待均值 | 控制 ACK p95 | 作业重组均值 | 作业重组 p95 | 块重传 |
|---|---|---:|---:|---:|---:|---:|---:|
| 来回插拔 | 整流 whole | 524.9 ± 12.1 | 13.9 ± 1.0 | 69.5 ± 5.9 | 1569.7 ± 95.3 | 2544.0 ± 254.7 | 556.4 ± 16.6 |
| 来回插拔 | 按类别 class | **544.2 ± 21.7** | **13.1 ± 1.2** | **63.2 ± 15.8** | 1578.1 ± 153.0 | 2682.8 ± 350.7 | 582.0 ± 29.1 |
| 单向失联 | 整流 whole | **3.8 ± 1.8** | 6.9 ± 0.6 | 10.0 ± 0.0 | **1081.9 ± 15.5** | **1553.5 ± 0.0** | 110.5 ± 1.6 |
| 单向失联 | 按类别 class | 4.9 ± 2.0 | **6.7 ± 0.6** | 10.0 ± 0.0 | 1084.1 ± 16.1 | 1580.5 ± 44.3 | **66.0 ± 6.5** |
| 质量波动 | 整流 whole | 2388.9 ± 112.0 | 31.1 ± 3.4 | 146.8 ± 10.9 | 2108.1 ± 265.0 | 4563.7 ± 933.5 | 2438.4 ± 117.7 |
| 质量波动 | 按类别 class | **38.2 ± 6.0** | **10.0 ± 0.6** | **18.0 ± 0.0** | **1284.6 ± 37.9** | **1774.2 ± 70.6** | **68.4 ± 7.5** |

6 项核心指标 × 3 场景 = 18 组对比中（均越低越好）：**按类别切换占优 10 组，整流切换占优 7 组，持平 1 组**。全部 48 次运行最终零未送达、零未完成。

### 结果解读（报告中的结论由数据动态生成）

1. **质量波动场景差异最大**：class 相对 whole，丢包事件下降 **98.4%**（2389→38）、控制 ACK p95 下降 **87.7%**（146.8→18.0ms）、作业重组 p95 下降 **61.1%**（4564→1774ms）、块重传下降 **97.2%**（2438→68）。规范种子下 class 块首分配为有线 1526 / 无线 1345，两条链路分别唯一交付 1521 / 1350 块——负载被按有效带宽摊到相位互补的两条链路，避免 whole 钉死有线时的队列尾丢与 RTO 放大。
2. **硬故障窗口内两策略必然收敛**：双向确认门控对两者相同，来回插拔的物理硬中断与单向失联的单通窗口里，故障链路可用占比为 0%，任何策略都只能用幸存链路。因此 `plug_unplug` / `one_way_outage` 的差异是切换瞬间排队与重传的二阶差异、方向不稳定：插拔场景 whole 丢包略低（525 vs 544，+3.7%）但 class 控制 p95 更低（69.5→63.2ms，−9.2%）；单向失联两者绝对损失都只有个位数，class 的块重传少 40.3%（66 vs 110）。报告如实呈现这一结果，而不是虚构「class 全面胜出」。
3. **差异在过程质量而非最终交付率**：ARQ + 累计确认 + drain 期保证两种策略最终都零丢失；切换策略的价值体现在故障过程中的损失事件数与等待分布（尤其 p95/max 和标准差）。
4. **路径保留在两种策略下都成立**：whole 的整链切换自然体现为同一报文 `path_chain` 跨链路；class 还会逐报文迁移并记录 `control_path_events`。规范种子详细运行中，`one_way_outage/class` 与 `whole` 各有 1 条报文级迁移记录（csn=301：`有线#1 → 无线#2`），夹具则给出可精确断言的三段链证据。

---

## 七、报告与图表

`python3 run_sim.py compare` 生成（已随仓库目录提供一份本次 8 种子结果）：

- **`reports/report.html`**：单文件、零外部依赖，双击用浏览器打开即可。包含 KPI、结论摘要、门控证据 chips、4 张分组柱状图（丢包事件、控制 ACK p95、作业重组 p95、块重传；均值柱 + ±标准差须 + 直接数值标签 + 悬停 tooltip + 各种子范围）、6 张双链路状态时间线（3 场景 × 2 策略；状态带合并游程、作业三角、物理插拔菱形、策略切换事件竖线与证据 tooltip）、8 项核验表、路径保留选例表、48 行各种子明细表（`<details>` 折叠）、浅色/深色主题切换（记住 `localStorage` 选择，默认跟随系统）。图表配色已经过色盲安全校验脚本验证（CVD ΔE 与正常视觉 ΔE 均达标），并提供 `aria-label` 与键盘焦点提示。
- **`reports/comparison.md`**：同样数据的中文 Markdown 报告，含动态胜负统计、分场景 6 指标对比表（百分比与胜负徽章）、机制解读、核验证据摘要与复现命令。
- **`reports/comparison.csv`**：表头为场景/策略/种子 + 全部 summary 键，`utf-8-sig` 编码，Excel / pandas 直接读取。
- **`reports/comparison.json`**：`meta`（工具版本、种子、run_count=48、local_only）、`aggregate`（每场景每策略各指标 mean/std/min/max/n 与 data-driven winners）、`runs`（48 次运行 summary）、`checks`（8 项核验）。
- **`reports/detailed.json`**：6 次规范种子运行的完整 `health_series`（100ms 采样）、`switch_events` / `control_path_events`（含证据）、`path_retention`（完整路径链）、`plug_events_log`、不完整作业明细与策略配置。
- **`reports/traces/*.jsonl`**：逐事件 trace（`tick / ctrl_gen / ctrl_send / ctrl_ack / probe / probe_ack / switch / plug / chunk_* / tx / deliver ...`），每行一个 JSON，可供自行分析或画图。

---

## 八、测试与核验

```bash
python3 run_sim.py verify     # 8 项需求核验，退出码 0/1
python3 run_sim.py test       # unittest discover tests/，等价 python3 -m unittest discover -s tests -v
```

`verify.py` 的 8 项检查（当前全部 PASS）：

1. 控制报文严格保序且全部按序交付（3 场景 × 2 策略，420/420、460/460、440/440）；
2. 时限结束时三类最终残留均为 0；
3. 双向确认门控识破单向失联（窗口可用占比 0%、事件全带证据、死窗口内无非法选路）；
4. 来回插拔物理即时性与重插重新确认（6 次物理事件、10 次健康迁移、7 次 whole 切换）；
5. 保留路径夹具精确链 + 全量 420 条记录结构完整；
6. 大块跨链路拆分（waves/class 双链路各 >1300 块；fast 矩阵双链路拆分且零残留）；
7. 确定性（同种子 summary / health_series / switch_events 逐字段相等）；
8. 快速测试矩阵（3 脚本 × 2 策略）全机制通过。

`tests/test_link_sim.py` 的 17 个用例分五组：排序与零残留矩阵（2）、双向门控（4）、路径保留（2）、多路径大块（3）、确定性与报告/CLI（6），其中包括直接解析 `grouped_bar_svg` 输出为 XML 以保证图表良构、以及 `run_all_checks()` 全绿的元测试。

---

## 九、可调参数与扩展

场景脚本与机制参数都在 Python 中、无需配置文件即可修改：

- 探测：`probe_interval_ms=50`、`probe_timeout_ms=100`、`confirm_streak=2`、`fail_streak=3`（`health.py` / 场景构造）；
- ARQ：`rto_initial_ms=150`、`rto_backoff=1.8`、`rto_max_ms=1000`；
- 大块：`chunk_bytes=8192`、`inject_per_tick_per_job=6`、tick=10ms；
- 队列：`queue_bytes=262144`；
- 种子：`compare.py` 的 `DEFAULT_SEEDS`，或 CLI `--seed-list`；
- 新增场景：在 `scenarios.py` 实现 `Scenario`（质量时间线、插拔/作业/控制生成脚本）并加入 `ALL_SCENARIOS` 与中文标签即可被 compare / report / verify 自动收录；新增策略：继承 `Strategy` 实现 `choose_control_path` / `choose_bulk_link` / `on_health` / `on_tick`，加入 `ALL_STRATEGIES`。

## 十、边界与口径说明

- 本项目是**机制级离散事件仿真**，用于验证切换/确认/保序/保留/条带化的逻辑与相对趋势；时延与带宽是脚本设定的模型值，不代表任何真实网卡或协议栈的测量结果。
- 不模拟真实 802.11 / 有线 MAC、TCP/IP 栈与信号传播；队列与序列化是简化的 FIFO 流体 + 报文级模型。
- 所有随机性来自带标签的确定性 PRNG；报告中的标准差只反映种子间随机丢包/抽样差异，不是统计推断意义上的置信区间（8 个种子用于复现与趋势判断）。
- 仿真全程本地运行；`reports/` 下的 HTML 可离线打开，不引用任何 CDN / 字体 / 脚本资源。
