"""离散事件仿真引擎。

事件堆按仿真时间（毫秒，浮点）排序；引擎负责：
- 编排周期事件（控制产生、10ms 扫描、插拔、作业到达、结束）；
- 报文在链路方向队列上的发送完成 / 到达投递路由；
- 丢包 / 队列丢弃的指标记账与追踪；
- 运行到 ``duration + drain`` 时限，收尾保留路径记录并产出 RunResult。

一次运行 = 一个场景脚本 + 一种策略 + 一个种子，完全确定性。
"""
from __future__ import annotations

import heapq
import json
from dataclasses import dataclass, field
from typing import Any, Optional

from .bulk import BulkScheduler
from .control import ControlPlane
from .health import ProbeManager
from .links import LinkModel
from .metrics import Metrics
from .model import (
    ALL_LINKS,
    Evt,
    PktKind,
    Packet,
    Quality,
)
from .scenarios import Scenario, get_scenario
from .strategies import Strategy, make_strategy


class TraceRecorder:
    """关键事件追踪：可选内存列表 + 可选 JSONL 文件（供逐事件核查）。"""

    def __init__(self, keep_memory: bool = False, path: Optional[str] = None):
        self.keep_memory = keep_memory
        self.path = path
        self.events: list[dict[str, Any]] = []
        self._fh = open(path, "w", encoding="utf-8") if path else None

    def record(self, kind: str, **fields: Any) -> None:
        event = {"ev": kind, **fields}
        if self.keep_memory:
            self.events.append(event)
        if self._fh is not None:
            self._fh.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


@dataclass
class RunResult:
    scenario: Scenario
    strategy_name: str
    seed: int
    metrics: Metrics
    finished_at_ms: float
    strategy_config: dict[str, Any] = field(default_factory=dict)
    incomplete_bulk: list[dict[str, Any]] = field(default_factory=list)
    trace_events: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return self.metrics.to_result_dict(extra={
            "scenario": self.scenario.config_dict(),
            "strategy_config": self.strategy_config,
            "incomplete_bulk": self.incomplete_bulk,
            "trace_events": self.trace_events,
        })


class Simulator:
    def __init__(
        self,
        scenario: Scenario,
        strategy: str = "class",
        seed: Optional[int] = None,
        keep_trace: bool = False,
        trace_path: Optional[str] = None,
        sample_interval_ms: float = 100.0,
    ):
        self.scenario = scenario
        self.strategy_name = strategy
        self.seed = int(scenario.seed if seed is None else seed)
        self.sample_interval_ms = sample_interval_ms

        self.metrics = Metrics(
            scenario_id=scenario.id, strategy=strategy, seed=self.seed,
            horizon_ms=scenario.horizon_ms(),
        )
        self.tracer = TraceRecorder(keep_memory=keep_trace, path=trace_path)

        self.link_model = LinkModel(self)
        self.health = ProbeManager(self)
        self.strategy: Strategy = make_strategy(strategy, self)
        self.control = ControlPlane(self)
        self.bulk = BulkScheduler(self)

        self._heap: list[tuple[float, int, Evt, Any]] = []
        self._counter = 0
        self._pid_counter = 0
        self.time_ms = 0.0
        self._last_sample_ms = -sample_interval_ms
        self.finished_at_ms = 0.0

        self._schedule_initial()

    # -- 基础设施 ---------------------------------------------------------

    def next_pid(self) -> int:
        self._pid_counter += 1
        return self._pid_counter

    def schedule(self, at_ms: float, evt: Evt, data: Any = None) -> None:
        self._counter += 1
        heapq.heappush(self._heap, (float(at_ms), self._counter, evt, data))

    def trace(self, kind: str, **fields: Any) -> None:
        self.tracer.record(kind, **fields)

    def transmit(self, pkt: Packet) -> bool:
        """把报文送入对应链路方向队列；返回是否被队列接受。"""
        ld = self.link_model.direction(pkt.link, pkt.direction)
        return ld.enqueue(pkt)

    # -- 链路层回调（由 LinkDirection 调用）--------------------------------

    def on_tx_start(self, pkt: Packet, quality: Quality, now_ms: float) -> None:
        if pkt.kind is PktKind.CTRL:
            self.metrics.ctrl_tx_attempts += 1
        elif pkt.kind is PktKind.CHUNK:
            self.metrics.chunk_tx_attempts += 1

    def on_queue_drop(self, pkt: Packet, link, direction, now_ms: float) -> None:
        m = self.metrics
        if pkt.kind is PktKind.CTRL:
            m.ctrl_queue_drop += 1
        elif pkt.kind is PktKind.CHUNK:
            m.chunk_queue_drop += 1
        else:
            m.signal_link_loss += 1
        self.trace("queue_drop", t=round(now_ms, 3), pkt_kind=pkt.kind.value,
                   label=pkt.label(), link=link.value, direction=direction.value,
                   size=pkt.size_bytes)

    def _account_link_loss(self, pkt: Packet, now_ms: float) -> None:
        m = self.metrics
        if pkt.kind is PktKind.CTRL:
            m.ctrl_link_loss += 1
        elif pkt.kind is PktKind.CHUNK:
            m.chunk_link_loss += 1
        else:
            m.signal_link_loss += 1
        self.trace("link_loss", t=round(now_ms, 3), pkt_kind=pkt.kind.value,
                   label=pkt.label(), link=pkt.link.value,
                   direction=pkt.direction.value, attempt=pkt.attempt)

    # -- 初始事件 ---------------------------------------------------------

    def _schedule_initial(self) -> None:
        sc = self.scenario
        self.schedule(sc.sweep_ms, Evt.TICK)
        self.schedule(sc.control_first_ms, Evt.CTRL_GEN)
        for job in sc.bulk_jobs:
            self.schedule(job.at_ms, Evt.BULK_JOB, job)
        for at_ms, plugged in sc.plug_events:
            self.schedule(at_ms, Evt.PLUG, {"link": ALL_LINKS[0], "plugged": plugged})
        self.schedule(sc.horizon_ms(), Evt.END)

    # -- 主循环 -----------------------------------------------------------

    def run(self) -> RunResult:
        horizon = self.scenario.horizon_ms()
        while self._heap:
            at, _order, evt, data = heapq.heappop(self._heap)
            if at > horizon + 1e-9:
                break
            self.time_ms = at
            self._dispatch(evt, data)
        self.finished_at_ms = self.time_ms
        # 末点采样 + 未确认控制报文的路径保留收尾
        if not self.metrics.health_series or self.metrics.health_series[-1]["t_ms"] < horizon - 1e-6:
            self.metrics.health_series.append(self.health.snapshot(horizon))
        self.control.finalize_retention(horizon)
        incomplete = self.bulk.incomplete_detail()
        result = RunResult(
            scenario=self.scenario,
            strategy_name=self.strategy_name,
            seed=self.seed,
            metrics=self.metrics,
            finished_at_ms=self.finished_at_ms,
            strategy_config=self.strategy.config(),
            incomplete_bulk=incomplete,
            trace_events=list(self.tracer.events),
        )
        self.tracer.close()
        return result

    def _dispatch(self, evt: Evt, data: Any) -> None:
        evt = Evt(evt)
        now = self.time_ms
        sc = self.scenario
        if evt is Evt.TICK:
            self.health.tick(now)
            self.strategy.on_tick(now, self.health)
            self.control.sweep(now)
            self.bulk.sweep(now)
            if now - self._last_sample_ms >= self.sample_interval_ms - 1e-9:
                self.metrics.health_series.append(self.health.snapshot(now))
                self._last_sample_ms = now
            if now + sc.sweep_ms <= sc.horizon_ms() + 1e-9:
                self.schedule(now + sc.sweep_ms, Evt.TICK)
            return

        if evt is Evt.CTRL_GEN:
            self.control.generate(now)
            if now + sc.control_interval_ms <= sc.duration_ms + 1e-9:
                self.schedule(now + sc.control_interval_ms, Evt.CTRL_GEN)
            return

        if evt is Evt.BULK_JOB:
            self.bulk.arrive(data, now)
            return

        if evt is Evt.PLUG:
            link = data["link"]
            plugged = bool(data["plugged"])
            self.metrics.plug_events_log.append({
                "t_ms": round(now, 3), "link": link.value, "plugged": plugged,
            })
            self.trace("plug", t=now, link=link.value, plugged=plugged)
            self.health.mark_physical(link, plugged, now)
            return

        if evt is Evt.TX_DONE:
            self._on_tx_done(data)
            return

        if evt is Evt.DELIVER:
            self._on_deliver(data["pkt"])
            return

        if evt is Evt.END:
            self.trace("end", t=now)
            return

    def _on_tx_done(self, data: dict[str, Any]) -> None:
        now = self.time_ms
        pkt: Packet = data["pkt"]
        if data["lost"]:
            self._account_link_loss(pkt, now)
        else:
            self.schedule(now + float(data["delay_ms"]), Evt.DELIVER, {"pkt": pkt})
        # 无论得失，驱动该方向队列发送下一个报文
        ld = self.link_model.direction(data["link"], data["direction"])
        ld.pump(now)

    def _on_deliver(self, pkt: Packet) -> None:
        now = self.time_ms
        if pkt.kind is PktKind.CTRL:
            self.control.on_ctrl_packet(pkt, now)
        elif pkt.kind is PktKind.CTRL_ACK:
            self.control.on_ctrl_ack(pkt, now)
        elif pkt.kind is PktKind.PROBE:
            self.health.on_probe_received(pkt, now)
        elif pkt.kind is PktKind.PROBE_ACK:
            self.health.on_probe_ack_received(pkt, now)
        elif pkt.kind is PktKind.CHUNK:
            self.bulk.on_chunk_packet(pkt, now)
        elif pkt.kind is PktKind.CHUNK_ACK:
            self.bulk.on_chunk_ack(pkt, now)


# -- 便捷入口 ----------------------------------------------------------------

def run_simulation(
    scenario: str | Scenario,
    strategy: str = "class",
    seed: Optional[int] = None,
    keep_trace: bool = False,
    trace_path: Optional[str] = None,
) -> RunResult:
    sc = get_scenario(scenario) if isinstance(scenario, str) else scenario
    return Simulator(sc, strategy=strategy, seed=seed,
                     keep_trace=keep_trace, trace_path=trace_path).run()
