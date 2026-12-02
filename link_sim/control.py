"""控制报文的可靠、保序传输与路径保留。

要点：
- 每条控制流使用单调递增序号 ``csn``；接收方维护 ``expected_seq`` 与
  重排缓冲，**只有连续序号才按序交付应用**，因此任何链路/切换/重传
  乱序都不会破坏保序性（乱序报文在重排缓冲中等待，计入重排等待）。
- 发送方维护 ``pending[csn]``，收到累计确认 ``ack_seq``（表示接收方已
  按序交付到该序号）后清除；超时按指数退避重传，重传路径由策略决定。
- 每条控制报文首次发送时绑定 ``retained_path``（保留路径），之后永不
  覆盖；``path_chain`` 记录每次实际发送所用路径。按类别策略重传时优先
  走保留路径；整链路策略则随全局 active 迁移，但保留路径记录依然完整
  保留在 ``metrics.path_retention`` 中，供“未送达控制报文保留路径”
  验证与报告使用。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from .model import Direction, LinkId, PktKind, Packet

if TYPE_CHECKING:
    from .engine import Simulator


@dataclass
class PendingCtrl:
    csn: int
    size_bytes: int
    created_at_ms: float
    attempts: int = 0
    first_sent_at_ms: Optional[float] = None
    last_sent_at_ms: Optional[float] = None
    retained_path: Optional[LinkId] = None
    path_chain: list[dict[str, Any]] = field(default_factory=list)
    migration_logged: bool = False
    delivered_at_ms: Optional[float] = None   # 接收方按序交付时刻
    acked_at_ms: Optional[float] = None      # 发送方收到累计确认时刻


class ControlPlane:
    """同时模拟 MN 侧发送器与 CN 侧接收/确认器（同一仿真时钟）。"""

    def __init__(self, sim: "Simulator"):
        self.sim = sim
        self.next_csn = 0
        self.pending: dict[int, PendingCtrl] = {}
        # 接收方状态
        self.expected_seq = 1
        self.reorder: dict[int, Packet] = {}
        self.delivery_order: list[int] = []
        self.delivered_count = 0

    # -- 产生 -------------------------------------------------------------

    def generate(self, now_ms: float) -> None:
        sc = self.sim.scenario
        self.next_csn += 1
        csn = self.next_csn
        self.pending[csn] = PendingCtrl(
            csn=csn, size_bytes=sc.control_size_bytes, created_at_ms=now_ms,
        )
        self.sim.metrics.ctrl_generated += 1
        self.sim.trace("ctrl_gen", t=now_ms, csn=csn)
        self.sweep(now_ms)

    # -- 周期扫描：发送新报文 + 超时重传 ----------------------------------

    def sweep(self, now_ms: float) -> None:
        sc = self.sim.scenario
        # 1) 新报文按序号顺序尝试发送
        for p in list(self.pending.values()):
            if p.attempts == 0 and p.acked_at_ms is None:
                self._try_send(p, now_ms)
        # 2) 超时重传（指数退避）
        for p in list(self.pending.values()):
            if p.attempts == 0 or p.acked_at_ms is not None:
                continue
            backoff_rto = min(
                sc.rto_max_ms,
                sc.rto_initial_ms * (sc.rto_backoff ** max(0, p.attempts - 1)),
            )
            if p.last_sent_at_ms is not None and now_ms - p.last_sent_at_ms >= backoff_rto:
                self._try_send(p, now_ms)

    def _try_send(self, p: PendingCtrl, now_ms: float) -> bool:
        pm = self.sim.health
        link = self.sim.strategy.choose_control_path(p, pm, now_ms)
        if link is None:
            return False  # 尚无双向确认可用路径，继续等待
        is_retrans = p.attempts > 0
        if p.retained_path is None:
            # 首次选路即绑定保留路径（即使本次入队被尾丢，路径绑定也保留）
            p.retained_path = link
            p.first_sent_at_ms = now_ms
        pkt = Packet(
            pid=self.sim.next_pid(),
            kind=PktKind.CTRL,
            size_bytes=p.size_bytes,
            link=link,
            direction=Direction.UP,
            created_at_ms=p.created_at_ms,
            csn=p.csn,
            attempt=p.attempts + 1,
        )
        accepted = self.sim.transmit(pkt)
        # 入队被拒（队列尾丢，指标已在 LinkDirection 记账）同样消耗一次
        # 尝试并设置 RTO 起点，由退避重传兜底，而不是每 10ms 空转重试。
        p.attempts += 1
        p.last_sent_at_ms = now_ms
        p.path_chain.append({
            "t_ms": round(now_ms, 3),
            "link": link.value,
            "link_cn": link.cn,
            "attempt": p.attempts,
            "retransmit": is_retrans,
            "queue_accepted": accepted,
        })
        if is_retrans:
            self.sim.metrics.ctrl_retransmissions += 1
        self.sim.trace(
            "ctrl_send", t=now_ms, csn=p.csn, link=link.value,
            attempt=p.attempts, retrans=is_retrans, accepted=accepted,
            retained=p.retained_path.value if p.retained_path else None,
        )
        return True

    # -- CN 接收侧 --------------------------------------------------------

    def on_ctrl_packet(self, pkt: Packet, now_ms: float) -> None:
        csn = pkt.csn
        m = self.sim.metrics
        if csn < self.expected_seq:
            # 重复报文（重传 / 旧路径副本迟到）：去重并再次回累计确认
            m.ctrl_duplicate_rx += 1
            self._send_cumulative_ack(now_ms, pkt.link)
            self.sim.trace("ctrl_dup", t=now_ms, csn=csn, link=pkt.link.value)
            return
        if csn > self.expected_seq:
            # 乱序缺口：缓存，等待保序交付
            pkt.extra["first_rx_at_ms"] = now_ms
            self.reorder[csn] = pkt
            self._send_cumulative_ack(now_ms, pkt.link)
            self.sim.trace("ctrl_reorder_buffer", t=now_ms, csn=csn,
                           expected=self.expected_seq, link=pkt.link.value)
            return
        # csn == expected：可以按序交付
        self._deliver_in_order(csn, now_ms, pkt)
        # 冲刷连续的后续缓存
        while self.expected_seq in self.reorder:
            buffered = self.reorder.pop(self.expected_seq)
            self._deliver_in_order(self.expected_seq, now_ms, buffered,
                                   first_rx=buffered.extra.get("first_rx_at_ms", now_ms))
        self._send_cumulative_ack(now_ms, pkt.link)

    def _deliver_in_order(self, csn: int, now_ms: float, pkt: Packet,
                          first_rx: Optional[float] = None) -> None:
        m = self.sim.metrics
        self.expected_seq = csn + 1
        self.delivery_order.append(csn)
        self.delivered_count += 1
        m.ctrl_delivered += 1
        p = self.pending.get(csn)
        created = p.created_at_ms if p is not None else pkt.created_at_ms
        m.ctrl_latency_deliver_ms.append(round(now_ms - created, 3))
        if p is not None:
            p.delivered_at_ms = now_ms
        if first_rx is not None:
            m.ctrl_reorder_wait_ms.append(round(now_ms - first_rx, 3))
        self.sim.trace("ctrl_deliver", t=now_ms, csn=csn, link=pkt.link.value,
                       latency_ms=round(now_ms - created, 3))

    def _send_cumulative_ack(self, now_ms: float, link: LinkId) -> None:
        ack_seq = self.expected_seq - 1
        ack = Packet(
            pid=self.sim.next_pid(),
            kind=PktKind.CTRL_ACK,
            size_bytes=64,
            link=link,
            direction=Direction.DOWN,
            created_at_ms=now_ms,
            csn=ack_seq,
            extra={"ack_seq": ack_seq},
        )
        self.sim.metrics.ctrl_ack_sent += 1
        self.sim.transmit(ack)

    # -- MN 接收确认侧 ----------------------------------------------------

    def on_ctrl_ack(self, pkt: Packet, now_ms: float) -> None:
        ack_seq = int(pkt.extra.get("ack_seq", pkt.csn or 0))
        m = self.sim.metrics
        for csn in list(self.pending.keys()):
            p = self.pending[csn]
            if csn <= ack_seq and p.acked_at_ms is None:
                p.acked_at_ms = now_ms
                m.ctrl_acked += 1
                m.ctrl_latency_ack_ms.append(round(now_ms - p.created_at_ms, 3))
                m.add_retention(self._retention_record(p, now_ms, "delivered_acked"))
                del self.pending[csn]
        self.sim.trace("ctrl_ack", t=now_ms, ack_seq=ack_seq, link=pkt.link.value)

    def _retention_record(self, p: PendingCtrl, end_ms: float, status: str) -> dict[str, Any]:
        return {
            "csn": p.csn,
            "status": status,
            "created_at_ms": round(p.created_at_ms, 2),
            "first_sent_at_ms": round(p.first_sent_at_ms, 2) if p.first_sent_at_ms is not None else None,
            "ended_at_ms": round(end_ms, 2),
            "wait_ack_ms": round(end_ms - p.created_at_ms, 2) if status == "delivered_acked" else None,
            "delivered_at_ms": round(p.delivered_at_ms, 2) if p.delivered_at_ms is not None else None,
            "retained_path": p.retained_path.value if p.retained_path is not None else None,
            "retained_path_cn": p.retained_path.cn if p.retained_path is not None else None,
            "path_chain": p.path_chain,
            # 只要实际发送链上出现过保留路径之外的链路，即说明该报文发生过
            # 路径迁移（class 的逐报文迁移会置 migration_logged；whole 的
            # 整链切换则体现为 path_chain 跨链路）。
            "migrated_to_other_path": (
                p.migration_logged
                or len({c["link"] for c in p.path_chain}) > 1
            ),
            "attempts": p.attempts,
        }

    # -- 仿真结束时为仍未确认的报文补保留记录 -----------------------------

    def finalize_retention(self, now_ms: float) -> list[dict[str, Any]]:
        records = []
        for p in self.pending.values():
            status = "delivered_unacked" if p.delivered_at_ms is not None else "pending_at_horizon"
            rec = self._retention_record(p, now_ms, status)
            self.sim.metrics.add_retention(rec)
            records.append(rec)
        return records

    # -- 不变量校验（测试 / verify 使用）----------------------------------

    def ordering_is_contiguous(self) -> bool:
        return self.delivery_order == list(range(1, len(self.delivery_order) + 1))
