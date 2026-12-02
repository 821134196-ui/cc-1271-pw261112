"""链路模型：每条链路两个方向各有一个 FIFO 队列与串行化发送器。

- 质量（丢包率 / 带宽 / 时延）来自场景时间线，且有线拔出时物理覆盖为中断；
- 报文先入方向队列，链路空闲时按带宽串行化发送，发送起点按该方向独立
  随机数判定丢包（每个 ``LinkDirection`` 独立 ``Random``，种子由场景种子
  与链路/方向派生，保证可复现且各方向互不干扰）；
- 发送完成后：丢失则计入链路丢包（由发送方超时重传兜底），未丢则再经过
  传播时延投递到对端。
"""
from __future__ import annotations

import random
from collections import deque
from typing import TYPE_CHECKING

from .model import ALL_LINKS, Direction, Evt, LinkId, Packet, Quality, QualityState

if TYPE_CHECKING:
    from .engine import Simulator


class LinkDirection:
    """单条链路单个方向的发送队列与串行化器。"""

    def __init__(self, sim: "Simulator", link: LinkId, direction: Direction):
        self.sim = sim
        self.link = link
        self.direction = direction
        self.queue: deque[Packet] = deque()
        self.queued_bytes = 0
        self.busy_until_ms = 0.0
        link_tag = 0 if link is LinkId.WIRED else 131
        dir_tag = 0 if direction is Direction.UP else 977
        self.rng = random.Random((int(sim.seed) + 17) * 100003 + link_tag + dir_tag)
        self.tx_started = 0

    # -- 质量 -------------------------------------------------------------

    def quality_at(self, now_ms: float) -> Quality:
        sc = self.sim.scenario
        if self.link is LinkId.WIRED and not sc.wired_plugged_at(now_ms):
            # 物理拔出：该链路两个方向都中断（仍串行化并全部丢失，
            # 以便上层观察到发送尝试与重传，而不是静默消失）。
            return Quality(state=QualityState.DOWN, loss=1.0, bandwidth_mbps=100.0, delay_ms=1.0)
        return sc.quality_at(self.link, self.direction, now_ms)

    # -- 入队 -------------------------------------------------------------

    def enqueue(self, pkt: Packet) -> bool:
        max_bytes = self.sim.scenario.queue_max_bytes
        if self.queued_bytes + pkt.size_bytes > max_bytes:
            self.sim.on_queue_drop(pkt, self.link, self.direction, now_ms=self.sim.time_ms)
            return False
        self.queue.append(pkt)
        self.queued_bytes += pkt.size_bytes
        usage = self.sim.metrics.usage(self.link.value)
        if pkt.kind.value.startswith("ctrl"):
            usage["ctrl_attempt_packets"] += 1
            usage["ctrl_attempt_bytes"] += pkt.size_bytes
        else:
            usage["chunk_attempt_packets"] += 1
            usage["chunk_attempt_bytes"] += pkt.size_bytes
        self.pump(self.sim.time_ms)
        return True

    # -- 发送 -------------------------------------------------------------

    def pump(self, now_ms: float) -> None:
        if self.busy_until_ms > now_ms + 1e-9:
            return
        while self.queue:
            pkt = self.queue[0]
            q = self.quality_at(now_ms)
            # 队列头部出队，开始一次串行化发送
            self.queue.popleft()
            self.queued_bytes -= pkt.size_bytes
            self.tx_started += 1
            self.sim.on_tx_start(pkt, q, now_ms)

            if q.bandwidth_mbps > 0:
                ser_ms = pkt.size_bytes * 8.0 / (q.bandwidth_mbps * 1000.0)
            else:
                ser_ms = 1.0
            ser_ms = max(ser_ms, 0.01)
            finish_ms = now_ms + ser_ms
            self.busy_until_ms = finish_ms

            lost = self.rng.random() < min(1.0, max(0.0, q.loss))
            self.sim.schedule(
                finish_ms,
                Evt.TX_DONE,
                {
                    "link": self.link,
                    "direction": self.direction,
                    "pkt": pkt,
                    "lost": lost,
                    "delay_ms": q.delay_ms,
                },
            )
            # 一次只串行化一个报文，等 tx_done 后再 pump 下一个
            return

    def queue_depth_bytes(self) -> int:
        return self.queued_bytes


class LinkModel:
    def __init__(self, sim: "Simulator"):
        self.sim = sim
        self.dirs: dict[LinkId, dict[Direction, LinkDirection]] = {
            link: {direction: LinkDirection(sim, link, direction) for direction in Direction}
            for link in ALL_LINKS
        }

    def direction(self, link: LinkId, direction: Direction) -> LinkDirection:
        return self.dirs[link][direction]

    def queue_bytes(self, link: LinkId, direction: Direction) -> int:
        return self.dirs[link][direction].queue_depth_bytes()
