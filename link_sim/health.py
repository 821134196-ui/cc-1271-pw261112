"""双向探测与链路可用性判定。

判定方法（题目要求的“部署切换前用双向确认判定链路可用”）：

1. 移动节点周期性在每条链路上发送 ``PROBE``（走**上行** MN→CN）；
2. 对端收到后立即回 ``PROBE_ACK``（走**下行** CN→MN）；
3. 只有当一次探测的应答回到 MN，才证明“上行探测 + 下行应答”两个方向
   同时连通。连续 ``confirm_streak`` 次双向成功 → 链路状态 ``AVAILABLE``；
   连续 ``fail_streak`` 次超时 → ``UNAVAILABLE``；
4. 物理插拔事件可立即把被拔出链路置为 ``UNAVAILABLE``，但重新插入后
   必须重新通过双向确认才能再次成为切换目标；
5. 任何切换策略都只能选择 ``AVAILABLE`` 链路（由 ``Strategy`` 选择函数
   与引擎共同保证），每次切换事件都附带探测证据（连续成功次数、RTT）。

这样“单向失联”（例如只有上行断、下行仍通）时，探测请求根本到不了对端，
或应答回不来，链路永远不会被误判为可用。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Optional

from .model import ALL_LINKS, Direction, LinkId, PktKind, Packet

if TYPE_CHECKING:
    from .engine import Simulator


class HealthState(str, Enum):
    UNKNOWN = "unknown"
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


@dataclass
class ProbeRec:
    probe_seq: int
    sent_at_ms: float


@dataclass
class LinkHealth:
    link: LinkId
    state: HealthState = HealthState.UNKNOWN
    ok_streak: int = 0
    fail_streak: int = 0
    probe_seq: int = 0
    last_probe_sent_ms: float = -1.0e9
    last_success_ms: Optional[float] = None
    last_rtt_ms: Optional[float] = None
    last_failure_reason: Optional[str] = None
    physical_present: bool = True
    outstanding: dict[int, ProbeRec] = field(default_factory=dict)
    success_count: int = 0
    timeout_count: int = 0

    def evidence(self) -> dict:
        return {
            "link": self.link.value,
            "link_cn": self.link.cn,
            "state": self.state.value,
            "ok_streak": self.ok_streak,
            "fail_streak": self.fail_streak,
            "confirm_streak_required": None,  # 由管理器填充
            "last_rtt_ms": round(self.last_rtt_ms, 3) if self.last_rtt_ms is not None else None,
            "last_success_ms": self.last_success_ms,
            "success_count": self.success_count,
            "timeout_count": self.timeout_count,
            "physical_present": self.physical_present,
            "last_failure_reason": self.last_failure_reason,
        }


class ProbeManager:
    def __init__(self, sim: "Simulator"):
        self.sim = sim
        self.health: dict[LinkId, LinkHealth] = {
            link: LinkHealth(link=link) for link in ALL_LINKS
        }

    # -- 周期驱动 ---------------------------------------------------------

    def tick(self, now_ms: float) -> None:
        sc = self.sim.scenario
        for link in ALL_LINKS:
            h = self.health[link]
            # 1) 过期未应答的探测
            expired = [
                seq for seq, rec in h.outstanding.items()
                if now_ms - rec.sent_at_ms >= sc.probe_timeout_ms
            ]
            for seq in expired:
                rec = h.outstanding.pop(seq)
                self._record_failure(link, now_ms, reason="probe_timeout", probe_seq=seq)
            # 2) 到点发送新探测
            if now_ms - h.last_probe_sent_ms >= sc.probe_interval_ms:
                self.send_probe(link, now_ms)

    def send_probe(self, link: LinkId, now_ms: float) -> None:
        h = self.health[link]
        h.probe_seq += 1
        seq = h.probe_seq
        h.last_probe_sent_ms = now_ms
        h.outstanding[seq] = ProbeRec(probe_seq=seq, sent_at_ms=now_ms)
        pkt = Packet(
            pid=self.sim.next_pid(),
            kind=PktKind.PROBE,
            size_bytes=48,
            link=link,
            direction=Direction.UP,
            created_at_ms=now_ms,
            probe_seq=seq,
        )
        self.sim.metrics.probe_sent += 1
        self.sim.transmit(pkt)
        self.sim.trace("probe_send", t=now_ms, link=link.value, probe_seq=seq)

    # -- 对端行为（CN）：收到探测立即回应答 -------------------------------

    def on_probe_received(self, pkt: Packet, now_ms: float) -> None:
        ack = Packet(
            pid=self.sim.next_pid(),
            kind=PktKind.PROBE_ACK,
            size_bytes=48,
            link=pkt.link,
            direction=Direction.DOWN,
            created_at_ms=now_ms,
            probe_seq=pkt.probe_seq,
        )
        self.sim.transmit(ack)

    # -- 移动节点收到应答：一次双向确认完成 --------------------------------

    def on_probe_ack_received(self, pkt: Packet, now_ms: float) -> None:
        link = pkt.link
        h = self.health[link]
        rec = h.outstanding.pop(pkt.probe_seq, None)
        rtt = (now_ms - rec.sent_at_ms) if rec is not None else None
        self._record_success(link, now_ms, rtt=rtt, probe_seq=pkt.probe_seq)

    # -- 状态迁移 ---------------------------------------------------------

    def _record_success(self, link: LinkId, now_ms: float, rtt: Optional[float], probe_seq: int) -> None:
        sc = self.sim.scenario
        h = self.health[link]
        h.success_count += 1
        h.ok_streak += 1
        h.fail_streak = 0
        h.last_success_ms = now_ms
        if rtt is not None:
            h.last_rtt_ms = rtt
        self.sim.metrics.probe_ack_ok += 1
        self.sim.trace(
            "probe_ok", t=now_ms, link=link.value, probe_seq=probe_seq,
            rtt_ms=round(rtt, 3) if rtt is not None else None,
            ok_streak=h.ok_streak,
        )
        if h.state is not HealthState.AVAILABLE and h.ok_streak >= sc.confirm_streak:
            self._transition(link, HealthState.AVAILABLE, now_ms, reason="bidir_confirmed")

    def _record_failure(self, link: LinkId, now_ms: float, reason: str, probe_seq: int) -> None:
        sc = self.sim.scenario
        h = self.health[link]
        h.timeout_count += 1
        h.fail_streak += 1
        h.ok_streak = 0
        h.last_failure_reason = reason
        self.sim.metrics.probe_timeout += 1
        self.sim.trace(
            "probe_fail", t=now_ms, link=link.value, probe_seq=probe_seq,
            reason=reason, fail_streak=h.fail_streak,
        )
        if h.state is HealthState.AVAILABLE and h.fail_streak >= sc.fail_streak:
            self._transition(link, HealthState.UNAVAILABLE, now_ms, reason=reason)
        elif h.state is HealthState.UNKNOWN and h.fail_streak >= sc.fail_streak:
            self._transition(link, HealthState.UNAVAILABLE, now_ms, reason=reason)

    def mark_physical(self, link: LinkId, present: bool, now_ms: float) -> None:
        """物理插拔事件：拔出立即不可用；插入回到未知，等待双向确认。"""
        h = self.health[link]
        h.physical_present = present
        h.outstanding.clear()
        if not present:
            h.ok_streak = 0
            h.fail_streak = self.sim.scenario.fail_streak
            h.last_failure_reason = "physical_unplug"
            if h.state is not HealthState.UNAVAILABLE:
                self._transition(link, HealthState.UNAVAILABLE, now_ms, reason="physical_unplug")
        else:
            h.ok_streak = 0
            h.fail_streak = 0
            h.last_failure_reason = None
            h.last_probe_sent_ms = now_ms - self.sim.scenario.probe_interval_ms  # 下个 tick 立即探测
            if h.state is not HealthState.UNKNOWN:
                self._transition(link, HealthState.UNKNOWN, now_ms, reason="physical_replug")

    def _transition(self, link: LinkId, new_state: HealthState, now_ms: float, reason: str) -> None:
        h = self.health[link]
        old = h.state
        h.state = new_state
        ev = {
            "t_ms": round(now_ms, 3),
            "link": link.value,
            "link_cn": link.cn,
            "from": old.value,
            "to": new_state.value,
            "reason": reason,
            "evidence": self.health[link].evidence(),
        }
        ev["evidence"]["confirm_streak_required"] = self.sim.scenario.confirm_streak
        self.sim.metrics.health_transitions.append(ev)
        self.sim.trace("health", **{k: v for k, v in ev.items() if k != "evidence"},
                       evidence=ev["evidence"])
        # 通知切换策略（策略只能依据 AVAILABLE 状态做选择）
        self.sim.strategy.on_health(now_ms, self)

    # -- 查询 -------------------------------------------------------------

    def is_available(self, link: LinkId) -> bool:
        return self.health[link].state is HealthState.AVAILABLE

    def available_links(self) -> list[LinkId]:
        return [link for link in ALL_LINKS if self.health[link].state is HealthState.AVAILABLE]

    def snapshot(self, now_ms: float) -> dict:
        return {
            "t_ms": round(now_ms, 1),
            "links": {
                link.value: {
                    "state": h.state.value,
                    "available": h.state is HealthState.AVAILABLE,
                    "ok_streak": h.ok_streak,
                    "fail_streak": h.fail_streak,
                    "last_rtt_ms": round(h.last_rtt_ms, 2) if h.last_rtt_ms is not None else None,
                    "physical_present": h.physical_present,
                }
                for link, h in self.health.items()
            },
        }
