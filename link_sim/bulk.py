"""大块传输：定长分块、跨链路条带化、分块确认与重组。

- 一个大块作业在到达时被切为若干等长块（最后一块可能较短）；
- 注入节奏受 ``inject_per_tick`` 限制（模拟发送侧分段/整形），块进入
  链路方向 FIFO 队列，队列满则尾丢并由扫描器重试；
- 每个块独立确认（``CHUNK_ACK`` 沿该块发送时所用链路的下行返回），
  超时指数退避重传；接收端重组器只关心块集合，乱序/重复均可处理；
- 选路委托给策略：``class`` 策略按各链路上行有效带宽加权条带化
  （跨链路拆分）；``whole`` 策略所有块都走唯一 active 链路。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from .model import Direction, LinkId, PktKind, Packet
from .scenarios import BulkJobSpec

if TYPE_CHECKING:
    from .engine import Simulator


@dataclass
class ChunkState:
    job_id: str
    idx: int
    count: int
    size_bytes: int
    created_at_ms: float
    attempts: int = 0
    status: str = "new"          # new -> sent -> acked
    last_sent_at_ms: Optional[float] = None
    first_link: Optional[LinkId] = None
    chosen_links: list[str] = field(default_factory=list)
    delivered_at_ms: Optional[float] = None
    acked_at_ms: Optional[float] = None


@dataclass
class JobState:
    job_id: str
    spec: BulkJobSpec
    created_at_ms: float
    chunks: dict[int, ChunkState]
    received: set[int] = field(default_factory=set)
    completed_at_ms: Optional[float] = None      # 接收端收齐全部块
    ack_completed_at_ms: Optional[float] = None  # 发送端收齐全部块确认


class BulkScheduler:
    def __init__(self, sim: "Simulator"):
        self.sim = sim
        self.jobs: dict[str, JobState] = {}
        self._job_seq = 0

    # -- 作业到达与分块 ---------------------------------------------------

    def arrive(self, spec: BulkJobSpec, now_ms: float) -> JobState:
        self._job_seq += 1
        job_id = f"B{self._job_seq}"
        chunk_bytes = spec.chunk_bytes
        count = (spec.size_bytes + chunk_bytes - 1) // chunk_bytes
        chunks: dict[int, ChunkState] = {}
        for idx in range(count):
            size = min(chunk_bytes, spec.size_bytes - idx * chunk_bytes)
            chunks[idx] = ChunkState(
                job_id=job_id, idx=idx, count=count,
                size_bytes=size, created_at_ms=now_ms,
            )
        job = JobState(job_id=job_id, spec=spec, created_at_ms=now_ms, chunks=chunks)
        self.jobs[job_id] = job
        m = self.sim.metrics
        m.bulk_jobs_total += 1
        m.chunk_generated += count
        self.sim.trace(
            "bulk_job_arrive", t=now_ms, job=job_id,
            size_bytes=spec.size_bytes, chunks=count, chunk_bytes=chunk_bytes,
        )
        self.sweep(now_ms)
        return job

    # -- 周期扫描 ---------------------------------------------------------

    def sweep(self, now_ms: float) -> None:
        sc = self.sim.scenario
        for job in self.jobs.values():
            # 只有发送方收齐全部块确认后才停止该作业的调度；
            # 接收端重组完成（completed_at_ms）不影响未确认块的重传。
            if job.ack_completed_at_ms is not None:
                continue
            # 1) 按节奏注入新块（序号顺序）
            budget = job.spec.inject_per_tick
            for ch in job.chunks.values():
                if budget <= 0:
                    break
                if ch.status != "new":
                    continue
                sent = self._send_chunk(ch, now_ms)
                if sent is None:
                    # 无双向确认可用路径：本轮停止注入，下轮再试
                    break
                # 无论入队成功还是被队列尾丢，都算一次尝试并消耗注入预算
                budget -= 1
            # 2) 超时重传
            for ch in job.chunks.values():
                if ch.status != "sent" or ch.acked_at_ms is not None:
                    continue
                rto = min(
                    sc.rto_max_ms,
                    sc.rto_initial_ms * (sc.rto_backoff ** max(0, ch.attempts - 1)),
                )
                if ch.last_sent_at_ms is not None and now_ms - ch.last_sent_at_ms >= rto:
                    self._send_chunk(ch, now_ms)

    def _send_chunk(self, ch: ChunkState, now_ms: float) -> Optional[bool]:
        pm = self.sim.health
        link = self.sim.strategy.choose_bulk_link(ch, pm, now_ms)
        if link is None:
            return None
        is_retrans = ch.attempts > 0
        if ch.first_link is None:
            ch.first_link = link
            m0 = self.sim.metrics
            m0.chunk_assigned_by_link[link.value] = m0.chunk_assigned_by_link.get(link.value, 0) + 1
            usage = m0.usage(link.value)
            usage["chunk_first_count"] += 1
            usage["chunk_first_bytes"] += ch.size_bytes
        pkt = Packet(
            pid=self.sim.next_pid(),
            kind=PktKind.CHUNK,
            size_bytes=ch.size_bytes,
            link=link,
            direction=Direction.UP,
            created_at_ms=ch.created_at_ms,
            job_id=ch.job_id,
            chunk_idx=ch.idx,
            chunk_count=ch.count,
            attempt=ch.attempts + 1,
        )
        accepted = self.sim.transmit(pkt)
        # 入队被拒（队列尾丢）也记为一次发送尝试：由 RTO 退避后重传，
        # 避免每个扫描周期无退避地重复制造丢弃计数。
        ch.attempts += 1
        ch.last_sent_at_ms = now_ms
        ch.status = "sent"
        ch.chosen_links.append(link.value)
        m = self.sim.metrics
        if is_retrans:
            m.chunk_retransmissions += 1
        self.sim.trace(
            "chunk_send", t=now_ms, job=ch.job_id, idx=ch.idx, count=ch.count,
            link=link.value, attempt=ch.attempts, retrans=is_retrans, accepted=accepted,
        )
        return True

    # -- CN 重组侧 --------------------------------------------------------

    def on_chunk_packet(self, pkt: Packet, now_ms: float) -> None:
        job = self.jobs.get(pkt.job_id or "")
        if job is None:
            return
        idx = pkt.chunk_idx if pkt.chunk_idx is not None else -1
        ch = job.chunks.get(idx)
        if ch is None:
            return
        m = self.sim.metrics
        if idx in job.received:
            m.chunk_duplicate_rx += 1
            self._send_chunk_ack(now_ms, pkt)
            return
        job.received.add(idx)
        ch.delivered_at_ms = now_ms
        m.chunk_delivered_unique += 1
        m.chunk_latency_ms.append(round(now_ms - ch.created_at_ms, 3))
        m.chunk_delivered_via_link[pkt.link.value] = m.chunk_delivered_via_link.get(pkt.link.value, 0) + 1
        m.usage(pkt.link.value)["chunk_delivered_bytes"] += pkt.size_bytes
        self._send_chunk_ack(now_ms, pkt)
        if len(job.received) == len(job.chunks) and job.completed_at_ms is None:
            job.completed_at_ms = now_ms
            m.bulk_jobs_completed += 1
            m.job_latency_ms.append(round(now_ms - job.created_at_ms, 3))
            self.sim.trace(
                "bulk_job_done", t=now_ms, job=job.job_id,
                latency_ms=round(now_ms - job.created_at_ms, 3),
                chunks=len(job.chunks),
                links=sorted({c.first_link.value for c in job.chunks.values() if c.first_link}),
            )

    def _send_chunk_ack(self, now_ms: float, pkt: Packet) -> None:
        ack = Packet(
            pid=self.sim.next_pid(),
            kind=PktKind.CHUNK_ACK,
            size_bytes=64,
            link=pkt.link,
            direction=Direction.DOWN,
            created_at_ms=now_ms,
            job_id=pkt.job_id,
            chunk_idx=pkt.chunk_idx,
            chunk_count=pkt.chunk_count,
        )
        self.sim.metrics.chunk_ack_sent += 1
        self.sim.transmit(ack)

    # -- MN 确认侧 --------------------------------------------------------

    def on_chunk_ack(self, pkt: Packet, now_ms: float) -> None:
        job = self.jobs.get(pkt.job_id or "")
        if job is None:
            return
        ch = job.chunks.get(pkt.chunk_idx if pkt.chunk_idx is not None else -1)
        if ch is None or ch.acked_at_ms is not None:
            return
        ch.acked_at_ms = now_ms
        ch.status = "acked"
        if job.ack_completed_at_ms is None and all(c.acked_at_ms is not None for c in job.chunks.values()):
            job.ack_completed_at_ms = now_ms
            self.sim.metrics.bulk_jobs_ack_completed += 1
            self.sim.metrics.job_ack_latency_ms.append(round(now_ms - job.created_at_ms, 3))
            self.sim.trace(
                "bulk_job_ack_done", t=now_ms, job=job.job_id,
                ack_latency_ms=round(now_ms - job.created_at_ms, 3),
            )

    # -- 结束时的未完成明细 -----------------------------------------------

    def incomplete_detail(self) -> list[dict[str, Any]]:
        out = []
        for job in self.jobs.values():
            missing = sorted(set(job.chunks) - job.received)
            unacked = sorted(idx for idx, c in job.chunks.items() if c.acked_at_ms is None)
            if not missing and not unacked:
                continue
            out.append({
                "job_id": job.job_id,
                "size_bytes": job.spec.size_bytes,
                "chunks_total": len(job.chunks),
                "chunks_received": len(job.received),
                "chunks_missing": len(missing),
                "chunks_unacked": len(unacked),
                "missing_idx": missing[:50],
                "unacked_idx": unacked[:50],
            })
        return out
