"""切换策略。

两种策略共享同一套双向探测健康状态与可靠传输机制，差别只在“选路决策”：

- ``whole`` 整流切换（整链路 / 全类别一起切）：
  维护唯一 ``active`` 链路，控制报文与大块的所有块都走它；active 经双向
  确认判定不可用后，才把整股流量切到另一条已确认可用的链路；首选链路
  （有线）恢复并稳定 ``stable_ms`` 后整链切回（带回差，抑制抖动）。
  切换事件附带双向确认证据，任何时候都不会切到未通过双向确认的链路。

- ``class`` 按类别切换：
  * 控制报文：每条报文在首次发送时绑定 ``retained_path``（保留路径，
    永不覆盖）；重传优先走保留路径——若该路径重新通过双向确认，未送达
    控制报文仍沿原路径补送；保留路径不可用时才迁移到其它已确认链路，
    迁移轨迹完整记录；新控制报文保持控制亲和路径，不随大块一起抖动。
  * 大块传输：分块按各链路**上行有效带宽**（带宽×(1-丢包)）加权，在所有
    已通过双向确认的链路间条带化，实现跨链路拆分与负载分担。
"""
from __future__ import annotations

import random
from typing import TYPE_CHECKING, Optional

from .model import ALL_LINKS, Direction, LinkId

if TYPE_CHECKING:
    from .health import ProbeManager
    from .engine import Simulator


class Strategy:
    id = "base"
    label = "基类"

    def __init__(self, sim: "Simulator"):
        self.sim = sim

    # -- 健康事件（状态迁移时由 ProbeManager 回调）------------------------
    def on_health(self, now_ms: float, pm: "ProbeManager") -> None:
        pass

    # -- 每个扫描周期回调（用于基于时间的回差判断等）----------------------
    def on_tick(self, now_ms: float, pm: "ProbeManager") -> None:
        pass

    # -- 选路：返回 None 表示当前没有可用路径，报文继续等待 ---------------
    def choose_control_path(self, pending, pm: "ProbeManager", now_ms: float) -> Optional[LinkId]:
        raise NotImplementedError

    def choose_bulk_link(self, chunk, pm: "ProbeManager", now_ms: float) -> Optional[LinkId]:
        raise NotImplementedError

    def config(self) -> dict:
        return {"kind": self.id}


class WholeSwitchStrategy(Strategy):
    """整流切换：单一活跃链路承载全部类别。"""

    id = "whole"
    label = "整流切换"

    def __init__(self, sim: "Simulator"):
        super().__init__(sim)
        self.preferred: tuple[LinkId, ...] = (LinkId.WIRED, LinkId.WIFI)
        self.active: Optional[LinkId] = None
        self.preferred_ready_since_ms: Optional[float] = None
        self.stable_ms = 1500.0

    def on_health(self, now_ms: float, pm: "ProbeManager") -> None:
        if self.active is None:
            self._initial_select(now_ms, pm)
            return
        active_h = pm.health[self.active]
        if active_h.state.value == "unavailable":
            candidate = next(
                (L for L in self.preferred if L != self.active and pm.is_available(L)),
                None,
            )
            if candidate is not None:
                self._switch(now_ms, self.active, candidate, "active_bidir_unavailable", pm)
                self.preferred_ready_since_ms = None
            else:
                self.sim.trace(
                    "switch_blocked", t=now_ms, strategy=self.id,
                    active=self.active.value, reason="no_bidir_confirmed_candidate",
                )
                self.sim.metrics.switch_blocked_events.append({
                    "t_ms": round(now_ms, 3), "strategy": self.id,
                    "active": self.active.value,
                    "reason": "no_bidir_confirmed_candidate",
                })
            return
        # active 仍可用：检查是否该整链切回首选（带稳定回差）
        pref = self.preferred[0]
        if self.active != pref and pm.is_available(pref):
            if self.preferred_ready_since_ms is None:
                self.preferred_ready_since_ms = now_ms
        else:
            self.preferred_ready_since_ms = None

    def on_tick(self, now_ms: float, pm: "ProbeManager") -> None:
        if self.active is None:
            self._initial_select(now_ms, pm)
            return
        pref = self.preferred[0]
        if (
            self.active != pref
            and pm.is_available(pref)
            and self.preferred_ready_since_ms is not None
            and now_ms - self.preferred_ready_since_ms >= self.stable_ms
        ):
            self._switch(
                now_ms, self.active, pref,
                "preferred_recovered_hysteresis", pm,
            )
            self.preferred_ready_since_ms = None

    def _initial_select(self, now_ms: float, pm: "ProbeManager") -> None:
        for link in self.preferred:
            if pm.is_available(link):
                self._switch(now_ms, None, link, "initial_bidir_confirmed", pm)
                return

    def _switch(self, now_ms: float, old: Optional[LinkId], new: LinkId,
                reason: str, pm: "ProbeManager") -> None:
        self.active = new
        ev = {
            "t_ms": round(now_ms, 3),
            "strategy": self.id,
            "mode": "whole_link",
            "from_link": old.value if old is not None else None,
            "from_link_cn": old.cn if old is not None else None,
            "to_link": new.value,
            "to_link_cn": new.cn,
            "reason": reason,
            "gate": "bidirectional_confirm",
            "allowed": True,
            "evidence": pm.health[new].evidence(),
        }
        ev["evidence"]["confirm_streak_required"] = self.sim.scenario.confirm_streak
        self.sim.metrics.add_switch(ev)
        self.sim.trace("switch", **ev)

    def choose_control_path(self, pending, pm: "ProbeManager", now_ms: float) -> Optional[LinkId]:
        return self.active

    def choose_bulk_link(self, chunk, pm: "ProbeManager", now_ms: float) -> Optional[LinkId]:
        return self.active

    def config(self) -> dict:
        return {
            "kind": self.id,
            "label": self.label,
            "mode": "single_active_link_for_all_classes",
            "preferred_order": [L.value for L in self.preferred],
            "switch_back_stable_ms": self.stable_ms,
            "gate": "bidirectional_probe_confirm",
        }


class ClassSwitchStrategy(Strategy):
    """按类别切换：控制保序 + 路径保留；大块跨链路加权条带化。"""

    id = "class"
    label = "按类别切换"

    def __init__(self, sim: "Simulator"):
        super().__init__(sim)
        # 上一条“新控制报文”选用的链路（仅用于切换事件记录 / 亲和观察）
        self.control_active: Optional[LinkId] = None
        # 大块加权选路专用 RNG（与链路丢包 RNG 分离，保证可复现）
        self.bulk_rng = random.Random((int(sim.seed) * 7919 + 104729) & 0x7FFFFFFF)

    def on_health(self, now_ms: float, pm: "ProbeManager") -> None:
        # 类别策略没有全局 active 链路；控制 / 大块各自在选路时依据健康状态
        # 决策，并把控制路径迁移记入 control_path_events。
        return

    def on_tick(self, now_ms: float, pm: "ProbeManager") -> None:
        return

    def _link_score(self, link: LinkId, now_ms: float) -> float:
        q = self.sim.scenario.quality_at(link, Direction.UP, now_ms)
        # 有效带宽为主，时延作为小幅惩罚
        return q.effective_bandwidth_mbps / (1.0 + q.delay_ms / 20.0)

    def _best(self, links: list[LinkId], now_ms: float) -> LinkId:
        order = {L: i for i, L in enumerate(ALL_LINKS)}
        return max(links, key=lambda L: (self._link_score(L, now_ms), -order[L]))

    def _record_control_switch(self, now_ms: float, csn: int,
                               old: Optional[LinkId], new: LinkId, reason: str,
                               pm: "ProbeManager") -> None:
        ev = {
            "t_ms": round(now_ms, 3),
            "strategy": self.id,
            "class": "control",
            "csn": csn,
            "from_link": old.value if old is not None else None,
            "from_link_cn": old.cn if old is not None else None,
            "to_link": new.value,
            "to_link_cn": new.cn,
            "reason": reason,
            "gate": "bidirectional_confirm",
            "evidence": pm.health[new].evidence(),
        }
        ev["evidence"]["confirm_streak_required"] = self.sim.scenario.confirm_streak
        self.sim.metrics.add_control_path_event(ev)
        self.sim.trace("control_switch", **ev)

    def choose_control_path(self, pending, pm: "ProbeManager", now_ms: float) -> Optional[LinkId]:
        avail = pm.available_links()
        if not avail:
            return None

        if pending.retained_path is None:
            # 新控制报文：只在通过双向确认的链路中按实时质量选最优；
            # 质量阶跃式变化，故稳态下路径保持稳定，不会逐报文抖动。
            best = self._best(avail, now_ms)
            if self.control_active is not None and best != self.control_active:
                self._record_control_switch(
                    now_ms, pending.csn, self.control_active, best,
                    "control_quality_reselect", pm,
                )
            self.control_active = best
            return best

        # 未送达控制报文的重传：优先使用其保留路径（路径保留机制）
        if pm.is_available(pending.retained_path):
            return pending.retained_path

        # 保留路径当前未通过双向确认：迁移到其它可用链路，
        # 但 retained_path 与 path_chain 始终保留，不做覆盖。
        candidates = [L for L in avail if L != pending.retained_path]
        if not candidates:
            return None
        best = self._best(candidates, now_ms)
        if not pending.migration_logged:
            pending.migration_logged = True
            self._record_control_switch(
                now_ms, pending.csn, pending.retained_path, best,
                "retained_path_unavailable_migrate", pm,
            )
        return best

    def choose_bulk_link(self, chunk, pm: "ProbeManager", now_ms: float) -> Optional[LinkId]:
        avail = pm.available_links()
        if not avail:
            return None
        weights = [max(self.sim.scenario.quality_at(L, Direction.UP, now_ms).effective_bandwidth_mbps, 0.05)
                   for L in avail]
        total = sum(weights)
        draw = self.bulk_rng.random() * total
        acc = 0.0
        for link, weight in zip(avail, weights):
            acc += weight
            if draw <= acc:
                return link
        return avail[-1]

    def config(self) -> dict:
        return {
            "kind": self.id,
            "label": self.label,
            "control": "ordered_reliable_with_retained_path_affinity",
            "bulk": "weighted_striping_across_bidir_confirmed_links",
            "weight_metric": "uplink_bandwidth_x(1-loss)",
            "gate": "bidirectional_probe_confirm",
        }


def make_strategy(name: str, sim: "Simulator") -> Strategy:
    if name == "whole":
        return WholeSwitchStrategy(sim)
    if name == "class":
        return ClassSwitchStrategy(sim)
    raise KeyError(f"未知策略 {name!r}，可选：whole / class")
