"""内置需求核验：把题目要求变成可重复执行的 PASS/FAIL 检查。

被三处共用：
- ``python run_sim.py verify`` 命令行核验（失败退出码 1）；
- 报告生成时把检查结果写入 ``comparison.json`` / ``comparison.md`` / ``report.html``；
- ``tests/`` 中的单元测试直接调用这里的构造函数与断言辅助。

检查覆盖：
1. 控制报文在所有运行中严格保序交付；
2. 仿真时限结束时控制报文全部确认、大块全部重组且全部收齐确认；
3. 单向失联场景中，方向级故障窗口内故障链路从不被双向确认判为可用，
   且所有切换事件都带 ``gate=bidirectional_confirm`` 证据；
4. 来回插拔场景中拔出立即 UNAVAILABLE、重插后必须重新确认；
5. 控制报文 ``retained_path`` 不可变、``path_chain`` 完整，保留路径失效
   后迁移到其它已确认链路（专用确定性夹具）；
6. 按类别策略的大块在两条链路上条带化，且重组/确认完整；
7. 同一种子两次运行结果完全一致（可复现）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .compare import CANONICAL_SEED
from .engine import Simulator
from .model import Direction, LinkId, QualityState, q
from .scenarios import (
    W_GOOD_DOWN,
    W_GOOD_UP,
    WIFI_GOOD_DOWN,
    WIFI_GOOD_UP,
    fast_scenario,
    get_scenario,
)


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str
    data: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail, "data": self.data}


def _run(sid: str, strategy: str, seed: int = CANONICAL_SEED, scenario=None) -> Simulator:
    sc = scenario if scenario is not None else get_scenario(sid)
    sim = Simulator(sc, strategy=strategy, seed=seed)
    sim.run()
    return sim


def _available_fraction(series: list[dict], link: str, t0: float, t1: float) -> tuple[float, int]:
    """时间线采样中，[t0,t1] 窗口内该链路处于 AVAILABLE 的采样占比。"""
    pts = [s for s in series if t0 <= s["t_ms"] <= t1]
    if not pts:
        return 0.0, 0
    avail = sum(1 for s in pts if s["links"][link]["available"])
    return avail / len(pts), len(pts)


# -- 专用确定性夹具：有线下行在 1.9s 单断，一条控制报文恰好绑定有线 -------

def retention_fixture_scenario(seed: int = 11):
    """构造“控制报文已绑定保留路径，随后该路径方向级失联”的最小场景。

    - 有线：上行全程零丢包好质量；下行 0–1.9s 好，1.9s 起 loss=1 中断
      （上行探测能到 CN，但探测应答 / 控制确认的下行回不来）；
    - 无线：上下行全程好质量；
    - 只在 1900ms 产生**一条**控制报文（csn=1）：其首次确认在下行被
      丢，150ms 后沿保留路径有线重传、确认再次被丢；约 2.11s 有线经
      三次探测超时被判 UNAVAILABLE；270ms 退避后第三次发送迁移到无线，
      确认经无线下行返回。路径链精确为 有线#1 → 有线#2 → 无线#3。
      （只放一条报文，避免后续报文的累计确认把目标序号捎带确认。）
    """
    from .scenarios import Scenario, _empty_quality_map

    qm = _empty_quality_map()
    qm[LinkId.WIRED][Direction.UP] = [(0, q(QualityState.UP, loss=0.0, bandwidth_mbps=100.0, delay_ms=1.5))]
    qm[LinkId.WIRED][Direction.DOWN] = [
        (0, q(QualityState.UP, loss=0.0, bandwidth_mbps=100.0, delay_ms=1.2)),
        (1_900, q(QualityState.DOWN, loss=1.0, bandwidth_mbps=100.0, delay_ms=1.2)),
    ]
    qm[LinkId.WIFI][Direction.UP] = [(0, q(QualityState.UP, loss=0.0, bandwidth_mbps=62.0, delay_ms=6.0))]
    qm[LinkId.WIFI][Direction.DOWN] = [(0, q(QualityState.UP, loss=0.0, bandwidth_mbps=84.0, delay_ms=4.0))]
    return Scenario(
        id="retention_fixture",
        name="路径保留夹具",
        description="有线下行 1.9s 单断，验证控制报文保留路径与迁移",
        duration_ms=6_000,
        drain_ms=3_000,
        control_interval_ms=5_000,
        control_first_ms=1_900,
        control_size_bytes=96,
        probe_interval_ms=50,
        probe_timeout_ms=100,
        confirm_streak=2,
        fail_streak=3,
        rto_initial_ms=150.0,
        rto_max_ms=1000.0,
        rto_backoff=1.8,
        sweep_ms=10,
        queue_max_bytes=262_144,
        seed=seed,
        quality=qm,
        plug_events=[],
        bulk_jobs=[],
    )


def _retention_record_for_csn(sim: Simulator, csn: int) -> Optional[dict]:
    for rec in sim.metrics.path_retention:
        if rec.get("csn") == csn:
            return rec
    return None


# -- 各项检查 ---------------------------------------------------------------

def check_ordering_and_delivery() -> CheckResult:
    failures: list[str] = []
    runs_info = []
    for sid in ("plug_unplug", "one_way_outage", "quality_waves"):
        for strat in ("whole", "class"):
            sim = _run(sid, strat)
            s = sim.metrics.summary()
            contiguous = sim.control.ordering_is_contiguous()
            runs_info.append(f"{sid}/{strat}: order={contiguous} "
                             f"delivered={s['ctrl_delivered']}/{s['ctrl_generated']}")
            if not contiguous:
                failures.append(f"{sid}/{strat} 交付序号不连续: {sim.control.delivery_order[:20]}...")
            if s["ctrl_delivered"] != s["ctrl_generated"]:
                failures.append(f"{sid}/{strat} 控制交付不全 {s['ctrl_delivered']}/{s['ctrl_generated']}")
    return CheckResult(
        name="控制报文严格保序且全部按序交付",
        ok=not failures,
        detail="；".join(runs_info) if not failures else " | ".join(failures),
        data={"runs": runs_info},
    )


def check_final_zero_loss() -> CheckResult:
    failures: list[str] = []
    lines = []
    for sid in ("plug_unplug", "one_way_outage", "quality_waves"):
        for strat in ("whole", "class"):
            sim = _run(sid, strat)
            s = sim.metrics.summary()
            line = (f"{sid}/{strat}: 未确认控制={s['ctrl_final_undelivered']}, "
                    f"重组未完成作业={s['bulk_jobs_incomplete']}, "
                    f"确认未完成作业={s['bulk_jobs_ack_incomplete']}")
            lines.append(line)
            if (s["ctrl_final_undelivered"] != 0
                    or s["bulk_jobs_incomplete"] != 0
                    or s["bulk_jobs_ack_incomplete"] != 0):
                failures.append(line)
    return CheckResult(
        name="时限结束时最终丢包为零（ARQ +  drain 期恢复）",
        ok=not failures,
        detail="；".join(lines) if not failures else " | ".join(failures),
        data={"runs": lines},
    )


def check_bidirectional_gate() -> CheckResult:
    """单向失联场景：故障方向窗口内故障链路 AVAILABLE 采样占比必须为 0。"""
    details: list[str] = []
    evidence: dict[str, Any] = {}
    ok_all = True
    for strat in ("whole", "class"):
        sim = _run("one_way_outage", strat)
        series = sim.metrics.health_series
        # 留 800ms 检测/恢复裕量
        wifi_dead_frac, wifi_n = _available_fraction(series, "wifi", 10_800, 23_200)
        wired_dead_frac, wired_n = _available_fraction(series, "wired", 30_800, 43_200)
        wifi_healthy_frac, _ = _available_fraction(series, "wifi", 25_000, 42_000)
        wired_healthy_frac, _ = _available_fraction(series, "wired", 1_000, 9_000)
        evidence[strat] = {
            "wifi_up_dead_window_available_fraction": round(wifi_dead_frac, 3),
            "wifi_up_dead_samples": wifi_n,
            "wired_down_dead_window_available_fraction": round(wired_dead_frac, 3),
            "wired_down_dead_samples": wired_n,
            "wifi_recovery_available_fraction": round(wifi_healthy_frac, 3),
            "wired_healthy_available_fraction": round(wired_healthy_frac, 3),
        }
        bad = (wifi_dead_frac != 0.0 or wired_dead_frac != 0.0
               or wifi_healthy_frac < 0.5 or wired_healthy_frac < 0.5)
        ok_all &= not bad
        details.append(
            f"{strat}: 无线上行单断窗(10.8-23.2s)可用占比 {wifi_dead_frac:.0%}(n={wifi_n})；"
            f"有线下行单断窗(30.8-43.2s) {wired_dead_frac:.0%}(n={wired_n})；"
            f"恢复后无线 {wifi_healthy_frac:.0%} / 前期有线 {wired_healthy_frac:.0%}"
        )
        # 所有切换/路径事件必须带双向门控证据，且目标链路当时确为 AVAILABLE
        events = list(sim.metrics.switch_events) + list(sim.metrics.control_path_events)
        for ev in events:
            if ev.get("gate") != "bidirectional_confirm" or not ev.get("allowed", True):
                ok_all = False
                details.append(f"{strat}: 事件缺少门控标记 {ev.get('t_ms')} {ev}")
            ev_state = (ev.get("evidence") or {}).get("state")
            if ev_state is not None and ev_state != "available":
                ok_all = False
                details.append(f"{strat}: 切换目标证据状态={ev_state} @ {ev.get('t_ms')}")
        # 不得在故障窗口内把流量切到单断链路
        for ev in sim.metrics.switch_events:
            t = ev["t_ms"]
            if ev.get("to_link") == "wifi" and 10_000 <= t <= 24_000:
                ok_all = False
                details.append(f"{strat}: 无线上行单断窗口内切向无线 @ {t}")
            if ev.get("to_link") == "wired" and 30_000 <= t <= 44_000:
                ok_all = False
                details.append(f"{strat}: 有线下行单断窗口内切向有线 @ {t}")
    return CheckResult(
        name="双向确认门控识破单向失联（单通链路绝不被选中）",
        ok=ok_all,
        detail="；".join(details),
        data=evidence,
    )


def check_plug_gating() -> CheckResult:
    sim = _run("plug_unplug", "whole")
    transitions = sim.metrics.health_transitions
    unplug_ts = [6_000, 20_000, 34_000]
    replug_ts = [13_000, 27_000, 40_000]
    problems: list[str] = []
    for t in unplug_ts:
        hit = [e for e in transitions if e["link"] == "wired" and e["t_ms"] == t
               and e["to"] == "unavailable" and e["reason"] == "physical_unplug"]
        if not hit:
            problems.append(f"拔出@{t}ms 未立即 UNAVAILABLE")
    for t in replug_ts:
        hit_unknown = [e for e in transitions if e["link"] == "wired" and e["t_ms"] == t
                       and e["to"] == "unknown" and e["reason"] == "physical_replug"]
        if not hit_unknown:
            problems.append(f"重插@{t}ms 未回到 UNKNOWN 待确认")
        later_avail = [e for e in transitions if e["link"] == "wired"
                       and e["to"] == "available" and e["t_ms"] >= t
                       and e["reason"] == "bidir_confirmed"]
        if not later_avail:
            problems.append(f"重插@{t}ms 后未重新通过双向确认")
        else:
            first = later_avail[0]
            if first["evidence"]["ok_streak"] < 2:
                problems.append(f"重插@{t}ms 后确认次数不足 2 次")
    # 切换事件门控
    for ev in sim.metrics.switch_events:
        if ev.get("gate") != "bidirectional_confirm":
            problems.append(f"切换@{ev['t_ms']} 无门控标记")
    detail = (f"物理事件 {len(sim.metrics.plug_events_log)} 次；"
              f"有线健康迁移 {sum(1 for e in transitions if e['link']=='wired')} 次；"
              f"整链切换 {len(sim.metrics.switch_events)} 次，全部附带双向确认证据")
    return CheckResult(
        name="来回插拔：拔出立即判定、重插重新双向确认",
        ok=not problems,
        detail=detail if not problems else "；".join(problems),
        data={"problems": problems,
              "switch_events": sim.metrics.switch_events},
    )


def check_path_retention() -> CheckResult:
    """专用夹具：唯一控制报文 csn=1 的保留路径必须始终是 wired，链上留下 wired→wired→wifi。"""
    lines: list[str] = []
    ok_all = True
    for strat in ("class", "whole"):
        sim = _run("retention_fixture", strat, scenario=retention_fixture_scenario())
        rec = _retention_record_for_csn(sim, 1)
        if rec is None:
            ok_all = False
            lines.append(f"{strat}: 未找到 csn=1 的保留记录")
            continue
        chain_links = [c["link"] for c in rec["path_chain"]]
        chain_text = " → ".join(f"{c['link_cn']}#{c['attempt']}" for c in rec["path_chain"])
        expect_chain = ["wired", "wired", "wifi"]
        ok = (
            rec["retained_path"] == "wired"
            and chain_links == expect_chain
            and rec["migrated_to_other_path"] is True
            and rec["attempts"] == 3
            and rec["status"] == "delivered_acked"
        )
        ok_all &= ok
        lines.append(
            f"{strat}: csn=1 保留路径={rec['retained_path_cn']}（不可变），"
            f"路径链 {chain_text}，迁移={rec['migrated_to_other_path']}，"
            f"ACK 等待={rec['wait_ack_ms']}ms => {'符合' if ok else '不符合'}"
        )
        if not ok:
            lines.append(f"  记录原文: {rec}")
    # 正式插拔场景中所有保留记录结构完整
    sim = _run("plug_unplug", "class")
    bad_recs = [r for r in sim.metrics.path_retention
                if not r.get("retained_path") or not r.get("path_chain")]
    if bad_recs:
        ok_all = False
        lines.append(f"plug/class: {len(bad_recs)} 条保留记录缺少 retained_path/path_chain")
    lines.append(f"plug/class: 保留记录共 {len(sim.metrics.path_retention)} 条，结构完整")
    return CheckResult(
        name="未送达控制报文保留路径（不可变绑定 + 完整路径链 + 失效迁移）",
        ok=ok_all,
        detail="；".join(lines),
        data={"lines": lines},
    )


def check_bulk_multipath_split() -> CheckResult:
    lines: list[str] = []
    ok_all = True
    # 旗舰质量波动场景：class 必须真正跨两条链路首分配并经两条链路交付
    sim = _run("quality_waves", "class")
    s = sim.metrics.summary()
    assigned = s["chunk_assigned_by_link"]
    delivered = s["chunk_delivered_via_link"]
    both_assign = assigned.get("wired", 0) > 0 and assigned.get("wifi", 0) > 0
    both_deliver = delivered.get("wired", 0) > 0 and delivered.get("wifi", 0) > 0
    complete = s["bulk_jobs_incomplete"] == 0 and s["bulk_jobs_ack_incomplete"] == 0
    ok = both_assign and both_deliver and complete
    ok_all &= ok
    lines.append(
        f"quality_waves/class: 块首分配 有线={assigned.get('wired', 0)} "
        f"无线={assigned.get('wifi', 0)}；唯一交付经由 有线={delivered.get('wired', 0)} "
        f"无线={delivered.get('wifi', 0)}；作业全完成={complete}"
    )
    # 快速场景（测试夹具）下 class 在插拔 / 波动两种脚本里都应双链路拆分
    for kind in ("plug_unplug", "quality_waves"):
        sim_f = Simulator(fast_scenario(kind=kind, seed=7), strategy="class", seed=7)
        sim_f.run()
        sf = sim_f.metrics.summary()
        af = sf["chunk_assigned_by_link"]
        split = af.get("wired", 0) > 0 and af.get("wifi", 0) > 0
        zeros = sf["bulk_jobs_incomplete"] == 0 and sf["bulk_jobs_ack_incomplete"] == 0
        ordered = sim_f.control.ordering_is_contiguous()
        ok_all &= split and zeros and ordered
        lines.append(f"fast_{kind}/class: 首分配 {af} 双链路拆分={split}，零残留={zeros}，保序={ordered}")
    return CheckResult(
        name="大块传输跨链路拆分（分块条带化 + 重组 + 块确认）",
        ok=ok_all,
        detail="；".join(lines),
        data={"lines": lines},
    )


def check_determinism() -> CheckResult:
    a = _run("plug_unplug", "class", seed=20261202)
    b = _run("plug_unplug", "class", seed=20261202)
    sa, sb = a.metrics.summary(), b.metrics.summary()
    same_summary = sa == sb
    same_series = a.metrics.health_series == b.metrics.health_series
    same_events = a.metrics.switch_events == b.metrics.switch_events
    ok = same_summary and same_series and same_events
    return CheckResult(
        name="确定性可复现（同场景/策略/种子结果逐字段一致）",
        ok=ok,
        detail=(f"summary 一致={same_summary}；健康时间线一致={same_series}；"
                f"切换事件一致={same_events}；丢包事件={sa['loss_events']}"),
    )


def check_fast_matrix() -> CheckResult:
    """快速场景全矩阵：3 脚本 × 2 策略，全部保序 + 零残留。"""
    lines = []
    ok_all = True
    for kind in ("plug_unplug", "one_way_outage", "quality_waves"):
        for strat in ("whole", "class"):
            sim = Simulator(fast_scenario(kind=kind, seed=7), strategy=strat, seed=7)
            sim.run()
            s = sim.metrics.summary()
            ok = (sim.control.ordering_is_contiguous()
                  and s["ctrl_final_undelivered"] == 0
                  and s["bulk_jobs_incomplete"] == 0
                  and s["bulk_jobs_ack_incomplete"] == 0)
            ok_all &= ok
            lines.append(f"fast_{kind}/{strat}: {'PASS' if ok else 'FAIL'} "
                         f"(loss={s['loss_events']}, ctrl_p95={s['ctrl_wait_ack_p95_ms']}ms)")
    return CheckResult(
        name="快速测试矩阵全机制通过",
        ok=ok_all,
        detail="；".join(lines),
        data={"lines": lines},
    )


ALL_CHECKS = (
    check_ordering_and_delivery,
    check_final_zero_loss,
    check_bidirectional_gate,
    check_plug_gating,
    check_path_retention,
    check_bulk_multipath_split,
    check_determinism,
    check_fast_matrix,
)


def run_all_checks() -> list[CheckResult]:
    return [fn() for fn in ALL_CHECKS]
