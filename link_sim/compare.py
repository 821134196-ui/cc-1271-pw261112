"""多场景 × 多策略 × 多种子的对比运行与统计聚合。"""
from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Any, Optional

from . import ALL_SCENARIOS, ALL_STRATEGIES
from .engine import Simulator
from .scenarios import get_scenario

CANONICAL_SEED = 20261202
DEFAULT_SEEDS: tuple[int, ...] = (20261202, 101, 202, 303, 404, 505, 606, 707)

# 越小越好的指标（用于自动判定优胜方）
LOWER_BETTER: frozenset[str] = frozenset({
    "loss_events", "loss_events_ctrl", "loss_events_bulk",
    "ctrl_link_loss", "ctrl_queue_drop", "chunk_link_loss", "chunk_queue_drop",
    "ctrl_retransmissions", "chunk_retransmissions", "signal_link_loss",
    "ctrl_final_undelivered", "bulk_jobs_incomplete", "bulk_jobs_ack_incomplete",
    "ctrl_wait_ack_mean_ms", "ctrl_wait_ack_p95_ms", "ctrl_wait_ack_max_ms",
    "ctrl_deliver_latency_mean_ms", "ctrl_deliver_latency_p95_ms",
    "ctrl_reorder_wait_mean_ms", "ctrl_reorder_wait_p95_ms", "ctrl_reorder_wait_sum_ms",
    "job_wait_mean_ms", "job_wait_p95_ms", "job_wait_max_ms",
    "job_ack_wait_mean_ms", "job_ack_wait_p95_ms", "job_ack_wait_max_ms",
    "chunk_wait_mean_ms", "chunk_wait_p95_ms",
    "probe_timeout", "switch_blocked_count",
})

HEADLINE_METRICS: tuple[str, ...] = (
    "loss_events",
    "loss_events_bulk",
    "loss_events_ctrl",
    "ctrl_wait_ack_mean_ms",
    "ctrl_wait_ack_p95_ms",
    "job_wait_mean_ms",
    "job_wait_p95_ms",
    "chunk_retransmissions",
    "switch_count",
    "control_path_switch_count",
    "ctrl_final_undelivered",
    "bulk_jobs_incomplete",
)


@dataclass
class RunRow:
    scenario: str
    strategy: str
    seed: int
    summary: dict[str, Any]


def run_comparison(
    scenario_ids: tuple[str, ...] | list[str] = ALL_SCENARIOS,
    strategy_ids: tuple[str, ...] | list[str] = ALL_STRATEGIES,
    seeds: tuple[int, ...] | list[int] = DEFAULT_SEEDS,
) -> list[RunRow]:
    rows: list[RunRow] = []
    for sid in scenario_ids:
        for strat in strategy_ids:
            for seed in seeds:
                sc = get_scenario(sid)
                sim = Simulator(sc, strategy=strat, seed=seed)
                result = sim.run()
                rows.append(RunRow(
                    scenario=sid, strategy=strat, seed=seed,
                    summary=result.metrics.summary(),
                ))
    return rows


def _agg_values(values: list[float]) -> dict[str, float]:
    if not values:
        return {"mean": 0.0, "std": 0.0, "min": 0.0, "max": 0.0, "n": 0}
    mean = statistics.fmean(values)
    std = statistics.stdev(values) if len(values) > 1 else 0.0
    return {
        "mean": round(mean, 4),
        "std": round(std, 4),
        "min": round(min(values), 4),
        "max": round(max(values), 4),
        "n": len(values),
    }


def aggregate_rows(rows: list[RunRow]) -> dict[str, Any]:
    """按 (场景, 策略) 对各种子的标量指标做均值/标准差聚合。"""
    by_scenario: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    metric_keys: set[str] = set()
    for row in rows:
        for key, value in row.summary.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                metric_keys.add(key)
    for sid in dict.fromkeys(r.scenario for r in rows):
        by_scenario[sid] = {}
        for strat in dict.fromkeys(r.strategy for r in rows):
            group = [r.summary for r in rows if r.scenario == sid and r.strategy == strat]
            agg: dict[str, Any] = {}
            for key in sorted(metric_keys):
                agg[key] = _agg_values([float(g[key]) for g in group if key in g])
            by_scenario[sid][strat] = agg
    winners: dict[str, dict[str, str]] = {}
    for sid, strats in by_scenario.items():
        winners[sid] = {}
        if "whole" in strats and "class" in strats:
            for key in sorted(metric_keys):
                w_mean = strats["whole"][key]["mean"]
                c_mean = strats["class"][key]["mean"]
                if key in LOWER_BETTER:
                    if abs(w_mean - c_mean) < 1e-9:
                        winners[sid][key] = "tie"
                    else:
                        winners[sid][key] = "class" if c_mean < w_mean else "whole"
                else:
                    winners[sid][key] = "neutral"
    return {
        "seeds": [r.seed for r in rows if r.strategy == rows[0].strategy and r.scenario == rows[0].scenario],
        "scenarios": list(dict.fromkeys(r.scenario for r in rows)),
        "strategies": list(dict.fromkeys(r.strategy for r in rows)),
        "by_scenario": by_scenario,
        "winners": winners,
        "headline_metrics": list(HEADLINE_METRICS),
    }


def run_detailed(
    scenario_ids: tuple[str, ...] | list[str] = ALL_SCENARIOS,
    strategy_ids: tuple[str, ...] | list[str] = ALL_STRATEGIES,
    seed: int = CANONICAL_SEED,
    trace_dir: Optional[str] = None,
) -> list[dict[str, Any]]:
    """跑规范种子的详细运行，保留健康时间线 / 切换证据 / 路径保留记录。

    若给出 ``trace_dir``，同时把逐事件 JSONL 写入
    ``<trace_dir>/trace_<scenario>_<strategy>.jsonl``。
    """
    import os
    detailed: list[dict[str, Any]] = []
    for sid in scenario_ids:
        for strat in strategy_ids:
            trace_path = None
            if trace_dir:
                os.makedirs(trace_dir, exist_ok=True)
                trace_path = os.path.join(trace_dir, f"trace_{sid}_{strat}_{seed}.jsonl")
            sc = get_scenario(sid)
            sim = Simulator(sc, strategy=strat, seed=seed, trace_path=trace_path)
            result = sim.run()
            m = result.metrics
            detailed.append({
                "scenario": sid,
                "strategy": strat,
                "seed": seed,
                "horizon_ms": sc.horizon_ms(),
                "duration_ms": sc.duration_ms,
                "summary": m.summary(),
                "health_series": m.health_series,
                "switch_events": m.switch_events,
                "switch_blocked_events": m.switch_blocked_events,
                "control_path_events": m.control_path_events,
                "path_retention": m.path_retention,
                "plug_events_log": m.plug_events_log,
                "incomplete_bulk": result.incomplete_bulk,
                "strategy_config": result.strategy_config,
            })
    return detailed


def rows_to_jsonable(rows: list[RunRow]) -> list[dict[str, Any]]:
    return [
        {"scenario": r.scenario, "strategy": r.strategy, "seed": r.seed, "summary": r.summary}
        for r in rows
    ]
