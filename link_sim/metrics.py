"""仿真指标采集与统计。

口径说明（报告中也会写明）：
- ``loss_events``：链路丢包 + 队列尾部丢弃的**发送尝试次数**（含随后被
  重传恢复的报文），衡量切换/质量造成的实际报文损失与浪费；
- ``final_undelivered_ctrl`` / ``jobs_incomplete``：仿真时限结束时仍未被
  对端按序 / 完整接收的业务量，即最终丢包；
- 控制等待主口径为 ``ctrl_ack_wait_ms``：从报文产生到发送方收到覆盖该
  序号的累计确认（发送方确认完成）的时长；同时给出接收方按序交付时长
  ``ctrl_deliver_latency_ms`` 与重排等待 ``ctrl_reorder_wait_ms``；
- 大块等待主口径为每个作业从创建到重组完成的 ``job_latency_ms``。
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from typing import Any, Optional


def percentile(sorted_values: list[float], p: float) -> float:
    """最近秩百分位（p∈[0,100]），空列表返回 0。"""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    k = (p / 100.0) * (len(sorted_values) - 1)
    lo = int(k)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = k - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"n": 0, "mean": 0.0, "p50": 0.0, "p95": 0.0, "max": 0.0, "sum": 0.0}
    s = sorted(values)
    return {
        "n": len(values),
        "mean": round(statistics.fmean(values), 3),
        "p50": round(percentile(s, 50), 3),
        "p95": round(percentile(s, 95), 3),
        "max": round(s[-1], 3),
        "sum": round(sum(values), 3),
    }


@dataclass
class Metrics:
    scenario_id: str
    strategy: str
    seed: int
    horizon_ms: float = 0.0

    # ---- 控制报文 ----
    ctrl_generated: int = 0
    ctrl_delivered: int = 0          # 接收方按序交付的不同序号数
    ctrl_acked: int = 0             # 发送方已收到累计确认的序号数
    ctrl_retransmissions: int = 0
    ctrl_tx_attempts: int = 0
    ctrl_link_loss: int = 0
    ctrl_queue_drop: int = 0
    ctrl_duplicate_rx: int = 0
    ctrl_latency_deliver_ms: list[float] = field(default_factory=list)
    ctrl_latency_ack_ms: list[float] = field(default_factory=list)
    ctrl_reorder_wait_ms: list[float] = field(default_factory=list)

    # ---- 大块传输 ----
    bulk_jobs_total: int = 0
    bulk_jobs_completed: int = 0          # 接收端收齐全部块（重组完成）
    bulk_jobs_ack_completed: int = 0       # 发送端收齐全部块确认
    chunk_generated: int = 0
    chunk_delivered_unique: int = 0  # 重组侧收到的不同块数
    chunk_retransmissions: int = 0
    chunk_tx_attempts: int = 0
    chunk_link_loss: int = 0
    chunk_queue_drop: int = 0
    chunk_duplicate_rx: int = 0
    job_latency_ms: list[float] = field(default_factory=list)       # 接收重组完成（收到全部块）
    job_ack_latency_ms: list[float] = field(default_factory=list)  # 发送方收齐全部块确认
    chunk_latency_ms: list[float] = field(default_factory=list)

    # ---- 信令 / 探测 ----
    probe_sent: int = 0
    probe_ack_ok: int = 0
    probe_timeout: int = 0
    ctrl_ack_sent: int = 0
    chunk_ack_sent: int = 0
    signal_link_loss: int = 0       # ACK / 探测等信令报文的链路丢失

    # ---- 切换与路径 ----
    switch_events: list[dict[str, Any]] = field(default_factory=list)
    switch_blocked_events: list[dict[str, Any]] = field(default_factory=list)
    control_path_events: list[dict[str, Any]] = field(default_factory=list)
    path_retention: list[dict[str, Any]] = field(default_factory=list)
    health_transitions: list[dict[str, Any]] = field(default_factory=list)
    health_series: list[dict[str, Any]] = field(default_factory=list)

    # ---- 链路使用量（按业务类别 / 链路 / 方向）----
    # link -> {"ctrl_attempt_bytes":..., "chunk_first_bytes":..., "chunk_delivered_bytes":...}
    link_usage: dict[str, dict[str, int]] = field(default_factory=dict)
    # link -> 首次发送的块数 / 最终唯一交付经由的链路块数
    chunk_assigned_by_link: dict[str, int] = field(default_factory=dict)
    chunk_delivered_via_link: dict[str, int] = field(default_factory=dict)

    # ---- 时间线里的关键事件计数（便于报告）----
    plug_events_log: list[dict[str, Any]] = field(default_factory=list)

    def usage(self, link: str) -> dict[str, int]:
        if link not in self.link_usage:
            self.link_usage[link] = {
                "ctrl_attempt_bytes": 0,
                "ctrl_attempt_packets": 0,
                "chunk_attempt_bytes": 0,
                "chunk_attempt_packets": 0,
                "chunk_first_bytes": 0,
                "chunk_first_count": 0,
                "chunk_delivered_bytes": 0,
            }
        return self.link_usage[link]

    def add_switch(self, event: dict[str, Any]) -> None:
        self.switch_events.append(event)

    def add_control_path_event(self, event: dict[str, Any]) -> None:
        self.control_path_events.append(event)

    def add_retention(self, record: dict[str, Any]) -> None:
        self.path_retention.append(record)

    def loss_events_total(self) -> int:
        return (
            self.ctrl_link_loss + self.ctrl_queue_drop
            + self.chunk_link_loss + self.chunk_queue_drop
        )

    def final_undelivered_ctrl(self) -> int:
        return max(0, self.ctrl_generated - self.ctrl_acked)

    def jobs_incomplete(self) -> int:
        return self.bulk_jobs_total - self.bulk_jobs_completed

    def summary(self) -> dict[str, Any]:
        ctrl_ack = stats(self.ctrl_latency_ack_ms)
        ctrl_del = stats(self.ctrl_latency_deliver_ms)
        ctrl_reorder = stats(self.ctrl_reorder_wait_ms)
        jobs = stats(self.job_latency_ms)
        job_acks = stats(self.job_ack_latency_ms)
        chunks = stats(self.chunk_latency_ms)
        return {
            "scenario_id": self.scenario_id,
            "strategy": self.strategy,
            "seed": self.seed,
            "horizon_ms": self.horizon_ms,
            # 控制
            "ctrl_generated": self.ctrl_generated,
            "ctrl_delivered": self.ctrl_delivered,
            "ctrl_acked": self.ctrl_acked,
            "ctrl_final_undelivered": self.final_undelivered_ctrl(),
            "ctrl_delivery_rate": round(self.ctrl_delivered / self.ctrl_generated, 4) if self.ctrl_generated else 1.0,
            "ctrl_ack_rate": round(self.ctrl_acked / self.ctrl_generated, 4) if self.ctrl_generated else 1.0,
            "ctrl_retransmissions": self.ctrl_retransmissions,
            "ctrl_link_loss": self.ctrl_link_loss,
            "ctrl_queue_drop": self.ctrl_queue_drop,
            "ctrl_duplicate_rx": self.ctrl_duplicate_rx,
            "ctrl_wait_ack_mean_ms": ctrl_ack["mean"],
            "ctrl_wait_ack_p95_ms": ctrl_ack["p95"],
            "ctrl_wait_ack_max_ms": ctrl_ack["max"],
            "ctrl_deliver_latency_mean_ms": ctrl_del["mean"],
            "ctrl_deliver_latency_p95_ms": ctrl_del["p95"],
            "ctrl_reorder_wait_mean_ms": ctrl_reorder["mean"],
            "ctrl_reorder_wait_p95_ms": ctrl_reorder["p95"],
            "ctrl_reorder_wait_sum_ms": ctrl_reorder["sum"],
            # 大块
            "bulk_jobs_total": self.bulk_jobs_total,
            "bulk_jobs_completed": self.bulk_jobs_completed,
            "bulk_jobs_incomplete": self.jobs_incomplete(),
            "bulk_jobs_ack_completed": self.bulk_jobs_ack_completed,
            "bulk_jobs_ack_incomplete": self.bulk_jobs_total - self.bulk_jobs_ack_completed,
            "chunk_generated": self.chunk_generated,
            "chunk_delivered_unique": self.chunk_delivered_unique,
            "chunk_retransmissions": self.chunk_retransmissions,
            "chunk_link_loss": self.chunk_link_loss,
            "chunk_queue_drop": self.chunk_queue_drop,
            "chunk_duplicate_rx": self.chunk_duplicate_rx,
            "job_wait_mean_ms": jobs["mean"],
            "job_wait_p95_ms": jobs["p95"],
            "job_wait_max_ms": jobs["max"],
            "job_ack_wait_mean_ms": job_acks["mean"],
            "job_ack_wait_p95_ms": job_acks["p95"],
            "job_ack_wait_max_ms": job_acks["max"],
            "chunk_wait_mean_ms": chunks["mean"],
            "chunk_wait_p95_ms": chunks["p95"],
            # 总丢包口径
            "loss_events": self.loss_events_total(),
            "loss_events_ctrl": self.ctrl_link_loss + self.ctrl_queue_drop,
            "loss_events_bulk": self.chunk_link_loss + self.chunk_queue_drop,
            "signal_link_loss": self.signal_link_loss,
            # 探测
            "probe_sent": self.probe_sent,
            "probe_ack_ok": self.probe_ack_ok,
            "probe_timeout": self.probe_timeout,
            "probe_success_rate": round(self.probe_ack_ok / self.probe_sent, 4) if self.probe_sent else 1.0,
            # 切换
            "switch_count": len(self.switch_events),
            "switch_blocked_count": len(self.switch_blocked_events),
            "control_path_switch_count": len(self.control_path_events),
            "retention_records": len(self.path_retention),
            # 链路使用
            "chunk_assigned_by_link": dict(self.chunk_assigned_by_link),
            "chunk_delivered_via_link": dict(self.chunk_delivered_via_link),
            "link_usage": {k: dict(v) for k, v in self.link_usage.items()},
        }

    def to_result_dict(self, extra: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "summary": self.summary(),
            "switch_events": self.switch_events,
            "control_path_events": self.control_path_events,
            "path_retention": self.path_retention,
            "health_transitions": self.health_transitions,
            "health_series": self.health_series,
            "plug_events_log": self.plug_events_log,
        }
        if extra:
            out.update(extra)
        return out
