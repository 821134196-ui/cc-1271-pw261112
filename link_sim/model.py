"""领域模型：链路、方向、质量、报文与事件类型。

时间单位统一为毫秒（ms），仿真时钟为浮点毫秒，事件按时间堆调度。
"""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any, Optional


class LinkId(str, enum.Enum):
    """两条物理链路。"""

    WIRED = "wired"   # 有线（以太网 / 底座）
    WIFI = "wifi"     # 无线（Wi-Fi）

    @property
    def cn(self) -> str:
        return "有线" if self is LinkId.WIRED else "无线"


ALL_LINKS: tuple[LinkId, ...] = (LinkId.WIRED, LinkId.WIFI)


class Direction(str, enum.Enum):
    """传输方向（相对于移动节点 MN）。"""

    UP = "up"     # 上行：移动节点 -> 对端节点 CN
    DOWN = "down"  # 下行：对端节点 CN -> 移动节点

    @property
    def cn(self) -> str:
        return "上行" if self is Direction.UP else "下行"

    @property
    def opposite(self) -> "Direction":
        return Direction.DOWN if self is Direction.UP else Direction.UP


class QualityState(str, enum.Enum):
    UP = "up"            # 正常
    DEGRADED = "degraded"  # 降级（高丢包 / 低带宽 / 高时延）
    DOWN = "down"        # 中断（该方向不可用）


@dataclass(frozen=True)
class Quality:
    """单个链路单个方向在某一时刻的质量参数。"""

    state: QualityState = QualityState.UP
    loss: float = 0.001          # 每报文独立丢包概率 [0, 1]
    bandwidth_mbps: float = 100.0  # 该方向带宽
    delay_ms: float = 2.0        # 传播 / 基础时延

    @property
    def usable(self) -> bool:
        return self.state is not QualityState.DOWN and self.bandwidth_mbps > 0.0

    @property
    def effective_bandwidth_mbps(self) -> float:
        """考虑丢包后的有效吞吐，用于跨链路选路权重。"""
        return max(0.0, self.bandwidth_mbps * max(0.0, 1.0 - self.loss))

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "loss": round(self.loss, 6),
            "bandwidth_mbps": self.bandwidth_mbps,
            "delay_ms": self.delay_ms,
        }


def q(
    state: QualityState | str = QualityState.UP,
    loss: float = 0.001,
    bandwidth_mbps: float = 100.0,
    delay_ms: float = 2.0,
) -> Quality:
    """构造 Quality 的便捷函数（字符串状态自动转换）。"""
    if isinstance(state, str):
        state = QualityState(state)
    return Quality(state=state, loss=loss, bandwidth_mbps=bandwidth_mbps, delay_ms=delay_ms)


# ---- 报文类型 -------------------------------------------------------------

class PktKind(str, enum.Enum):
    CTRL = "ctrl"                # 控制报文（MN -> CN，需保序可靠）
    CTRL_ACK = "ctrl_ack"        # 控制确认（CN -> MN，累计确认）
    PROBE = "probe"              # 双向探测请求（MN -> CN，走上行）
    PROBE_ACK = "probe_ack"      # 双向探测应答（CN -> MN，走下行）
    CHUNK = "chunk"              # 大块拆分后的数据块（MN -> CN）
    CHUNK_ACK = "chunk_ack"      # 数据块确认（CN -> MN）


# 哪些报文属于“用户业务”（用于丢包/等待统计的主口径）
TRAFFIC_KINDS = frozenset({PktKind.CTRL, PktKind.CHUNK})
SIGNAL_KINDS = frozenset({PktKind.CTRL_ACK, PktKind.PROBE, PktKind.PROBE_ACK, PktKind.CHUNK_ACK})


@dataclass
class Packet:
    """仿真中的一个报文（每次重传都是一个新的 Packet 实例，带相同业务键）。"""

    pid: int
    kind: PktKind
    size_bytes: int
    link: LinkId
    direction: Direction
    created_at_ms: float
    # 控制报文序号（每条控制流单调递增）
    csn: Optional[int] = None
    # 大块传输
    job_id: Optional[str] = None
    chunk_idx: Optional[int] = None
    chunk_count: Optional[int] = None
    # 探测
    probe_seq: Optional[int] = None
    # 发送尝试序号（同一业务报文的第几次网络发送）
    attempt: int = 1
    extra: dict[str, Any] = field(default_factory=dict)

    def key(self) -> tuple[Any, ...]:
        """业务身份：控制用 csn，块用 (job_id, chunk_idx)，探测用 probe_seq。"""
        if self.kind in (PktKind.CTRL, PktKind.CTRL_ACK):
            return ("ctrl", self.csn)
        if self.kind in (PktKind.CHUNK, PktKind.CHUNK_ACK):
            return ("chunk", self.job_id, self.chunk_idx)
        if self.kind in (PktKind.PROBE, PktKind.PROBE_ACK):
            return ("probe", self.link, self.probe_seq)
        return ("pkt", self.pid)

    def label(self) -> str:
        if self.kind in (PktKind.CTRL, PktKind.CTRL_ACK):
            return f"CTRL#{self.csn}"
        if self.kind in (PktKind.CHUNK, PktKind.CHUNK_ACK):
            return f"CHUNK {self.job_id}#{self.chunk_idx}/{self.chunk_count}"
        if self.kind in (PktKind.PROBE, PktKind.PROBE_ACK):
            return f"PROBE {self.link.cn}#{self.probe_seq}"
        return self.kind.value


# ---- 离散事件类型 ---------------------------------------------------------

class Evt(str, enum.Enum):
    CTRL_GEN = "ctrl_gen"      # 周期产生控制报文
    BULK_JOB = "bulk_job"      # 大块传输到达
    TICK = "tick"              # 周期驱动（探测 / 重传扫描 / 采样）
    PLUG = "plug"              # 有线插拔物理事件
    TX_DONE = "tx_done"        # 一个报文串行化发送完成（判定丢包 / 安排到达）
    DELIVER = "deliver"        # 报文经过链路传播后到达对端
    END = "end"                # 仿真时限到达
