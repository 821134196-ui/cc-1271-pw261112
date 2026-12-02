"""本机链路仿真器（双链路：有线 + 无线，上下行质量独立变化）。

模块划分：
- model      领域类型（链路、方向、质量、报文）
- scenarios  验证场景脚本（来回插拔 / 单向失联 / 质量波动）
- links      链路方向队列、串行化传输与丢包模型
- health     双向探测与链路可用性判定（SwitchGate 证据）
- control    控制报文：序号、保序交付、累计确认、超时重传、路径保留
- bulk       大块传输：定长分块、跨链路条带化、分块确认与重组
- strategies 两种切换策略：whole（整流/整链路切换）与 class（按类别切换）
- engine     离散事件引擎，把各部件装配起来
- metrics    指标采集与统计
- report     JSON / CSV / Markdown / 自包含 HTML 对比报告
- cli        命令行入口

仅依赖 Python 标准库，全部计算在本机完成，不访问网络。
"""

__version__ = "1.0.0"

STRATEGY_WHOLE = "whole"   # 整流切换（整链路 / 全类别一起切）
STRATEGY_CLASS = "class"   # 按类别切换（控制保序留路径，大块跨链路拆分）

STRATEGY_LABELS = {
    STRATEGY_WHOLE: "整流切换",
    STRATEGY_CLASS: "按类别切换",
}

SCENARIO_PLUG = "plug_unplug"        # 来回插拔
SCENARIO_ONEWAY = "one_way_outage"   # 单向失联
SCENARIO_WAVES = "quality_waves"     # 上下行质量差异化波动

SCENARIO_LABELS = {
    SCENARIO_PLUG: "来回插拔",
    SCENARIO_ONEWAY: "单向失联",
    SCENARIO_WAVES: "质量波动",
}

ALL_SCENARIOS = (SCENARIO_PLUG, SCENARIO_ONEWAY, SCENARIO_WAVES)
ALL_STRATEGIES = (STRATEGY_WHOLE, STRATEGY_CLASS)
