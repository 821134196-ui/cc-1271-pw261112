"""link_sim 需求不变量与机制测试。

运行（在 /workspace 下）：
    python3 -m unittest discover -s tests -v

测试分五层：
1. 快速场景全矩阵（3 脚本 × 2 策略）保序 + 零残留；
2. 正式场景规范种子全矩阵同样满足；
3. 双向确认门控对单向失联的拦截（含事件证据）；
4. 控制报文保留路径的不可变绑定 / 路径链 / 迁移（专用夹具）；
5. 大块跨链路条带化与确定性复现、报告 SVG 良构、CLI 冒烟、内置核验全过。
"""
from __future__ import annotations

import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from link_sim import ALL_SCENARIOS, ALL_STRATEGIES  # noqa: E402
from link_sim.compare import aggregate_rows, run_comparison  # noqa: E402
from link_sim.engine import Simulator  # noqa: E402
from link_sim.report import CHART_SPECS, grouped_bar_svg  # noqa: E402
from link_sim.scenarios import fast_scenario, get_scenario  # noqa: E402
from link_sim.verify import (  # noqa: E402
    _available_fraction,
    retention_fixture_scenario,
    run_all_checks,
)

CANONICAL = 20261202


def run(sid: str, strategy: str, seed: int = CANONICAL, scenario=None) -> Simulator:
    sc = scenario if scenario is not None else get_scenario(sid)
    sim = Simulator(sc, strategy=strategy, seed=seed)
    sim.run()
    return sim


class TestOrderingAndFinalDelivery(unittest.TestCase):
    def test_fast_matrix_ordered_and_zero_residual(self) -> None:
        for kind in ("plug_unplug", "one_way_outage", "quality_waves"):
            for strat in ALL_STRATEGIES:
                with self.subTest(kind=kind, strategy=strat):
                    sim = Simulator(fast_scenario(kind=kind, seed=7), strategy=strat, seed=7)
                    sim.run()
                    s = sim.metrics.summary()
                    self.assertTrue(sim.control.ordering_is_contiguous(),
                                    f"{kind}/{strat} 交付序号不连续")
                    self.assertEqual(s["ctrl_delivered"], s["ctrl_generated"])
                    self.assertEqual(s["ctrl_final_undelivered"], 0)
                    self.assertEqual(s["bulk_jobs_incomplete"], 0)
                    self.assertEqual(s["bulk_jobs_ack_incomplete"], 0)

    def test_full_matrix_canonical_seed(self) -> None:
        for sid in ALL_SCENARIOS:
            for strat in ALL_STRATEGIES:
                with self.subTest(scenario=sid, strategy=strat):
                    sim = run(sid, strat)
                    s = sim.metrics.summary()
                    self.assertTrue(sim.control.ordering_is_contiguous())
                    self.assertEqual(s["ctrl_delivered"], s["ctrl_generated"])
                    self.assertEqual(s["ctrl_final_undelivered"], 0)
                    self.assertEqual(s["bulk_jobs_incomplete"], 0)
                    self.assertEqual(s["bulk_jobs_ack_incomplete"], 0)


class TestBidirectionalGate(unittest.TestCase):
    def test_one_way_outage_dead_direction_never_available(self) -> None:
        for strat in ALL_STRATEGIES:
            with self.subTest(strategy=strat):
                sim = run("one_way_outage", strat)
                series = sim.metrics.health_series
                wifi_frac, n_wifi = _available_fraction(series, "wifi", 10_800, 23_200)
                wired_frac, n_wired = _available_fraction(series, "wired", 30_800, 43_200)
                self.assertGreater(n_wifi, 50)
                self.assertGreater(n_wired, 50)
                self.assertEqual(wifi_frac, 0.0, "无线上行单断窗口内无线被误判可用")
                self.assertEqual(wired_frac, 0.0, "有线下行单断窗口内有线被误判可用")
                # 窗口外恢复后必须重新可用（证明不是链路永远坏）
                wifi_back, _ = _available_fraction(series, "wifi", 25_000, 42_000)
                wired_ok, _ = _available_fraction(series, "wired", 1_000, 9_000)
                self.assertGreater(wifi_back, 0.5)
                self.assertGreater(wired_ok, 0.5)

    def test_all_switch_events_carry_bidir_evidence(self) -> None:
        for sid in ALL_SCENARIOS:
            for strat in ALL_STRATEGIES:
                sim = run(sid, strat)
                events = list(sim.metrics.switch_events) + list(sim.metrics.control_path_events)
                self.assertTrue(events, f"{sid}/{strat} 应当至少有初始选路事件")
                for ev in events:
                    self.assertEqual(ev["gate"], "bidirectional_confirm")
                    self.assertTrue(ev.get("allowed", True))
                    self.assertEqual(ev["evidence"]["state"], "available")
                    self.assertGreaterEqual(ev["evidence"]["confirm_streak_required"], 2)

    def test_no_select_dead_link_inside_outage_windows(self) -> None:
        sim = run("one_way_outage", "whole")
        for ev in sim.metrics.switch_events:
            t = ev["t_ms"]
            if ev.get("to_link") == "wifi":
                self.assertFalse(10_000 <= t <= 24_000,
                                 f"无线上行单断窗口内切向无线 @{t}")
            if ev.get("to_link") == "wired":
                self.assertFalse(30_000 <= t <= 44_000,
                                 f"有线下行单断窗口内切向有线 @{t}")

    def test_plug_unplug_physical_immediacy_and_reconfirm(self) -> None:
        sim = run("plug_unplug", "whole")
        tr = sim.metrics.health_transitions
        for t in (6_000, 20_000, 34_000):
            self.assertTrue(any(
                e["link"] == "wired" and e["t_ms"] == t
                and e["to"] == "unavailable" and e["reason"] == "physical_unplug"
                for e in tr), f"拔出@{t} 未立即 UNAVAILABLE")
        for t in (13_000, 27_000, 40_000):
            self.assertTrue(any(
                e["link"] == "wired" and e["t_ms"] == t
                and e["to"] == "unknown" and e["reason"] == "physical_replug"
                for e in tr), f"重插@{t} 未回到 UNKNOWN")
            again = [e for e in tr if e["link"] == "wired" and e["to"] == "available"
                     and e["reason"] == "bidir_confirmed" and e["t_ms"] >= t]
            self.assertTrue(again, f"重插@{t} 后未重新双向确认")
            self.assertGreaterEqual(again[0]["evidence"]["ok_streak"], 2)


class TestPathRetention(unittest.TestCase):
    def test_retention_fixture_chain_both_strategies(self) -> None:
        for strat in ALL_STRATEGIES:
            with self.subTest(strategy=strat):
                sim = Simulator(retention_fixture_scenario(), strategy=strat, seed=11)
                sim.run()
                rec = next((r for r in sim.metrics.path_retention if r["csn"] == 1), None)
                self.assertIsNotNone(rec, "缺少 csn=1 保留记录")
                # 保留路径首次绑定后不可变
                self.assertEqual(rec["retained_path"], "wired")
                self.assertEqual(rec["retained_path_cn"], "有线")
                # 完整路径链：保留路径上两次尝试（确认均丢）→ 迁移无线第三次
                self.assertEqual(
                    [c["link"] for c in rec["path_chain"]],
                    ["wired", "wired", "wifi"],
                )
                self.assertEqual([c["attempt"] for c in rec["path_chain"]], [1, 2, 3])
                self.assertTrue(rec["migrated_to_other_path"])
                self.assertEqual(rec["attempts"], 3)
                self.assertEqual(rec["status"], "delivered_acked")
                self.assertGreater(rec["wait_ack_ms"], 400)

    def test_all_retention_records_complete_in_full_run(self) -> None:
        sim = run("plug_unplug", "class")
        self.assertGreater(len(sim.metrics.path_retention), 300)
        for rec in sim.metrics.path_retention:
            self.assertIn(rec["retained_path"], ("wired", "wifi"))
            # 不可变绑定必须等于首次实际发送链路
            self.assertEqual(rec["retained_path"], rec["path_chain"][0]["link"])
            self.assertTrue(rec["path_chain"])
            for chain in rec["path_chain"]:
                self.assertIn(chain["link"], ("wired", "wifi"))
                self.assertGreaterEqual(chain["attempt"], 1)
        # 插拔场景下策略级选路必然在两条链路间变化（跨报文的路径切换）
        path_events = sim.metrics.control_path_events
        self.assertGreaterEqual(len(path_events), 2)
        self.assertTrue(any(e.get("from_link") != e.get("to_link")
                            for e in path_events))

    def test_real_one_way_outage_has_inflight_path_migration(self) -> None:
        # 真实场景中的端到端迁移：单向失联窗口内，已在保留路径上发出但未获确认
        # 的 csn=301 被重传迁移到另一已确认链路（规范种子下确定性复现）。
        sim = run("one_way_outage", "class")
        mig = [r for r in sim.metrics.path_retention
               if r["migrated_to_other_path"]]
        self.assertTrue(mig, "单向失联场景应出现报文级跨链路迁移记录")
        rec = next(r for r in mig if r["csn"] == 301)
        self.assertEqual(rec["retained_path"], "wired")
        self.assertEqual([c["link"] for c in rec["path_chain"]],
                         ["wired", "wifi"])
        self.assertEqual(rec["status"], "delivered_acked")


class TestMultipathBulk(unittest.TestCase):
    def test_class_stripes_across_both_links_in_waves(self) -> None:
        sim = run("quality_waves", "class")
        s = sim.metrics.summary()
        assigned = s["chunk_assigned_by_link"]
        delivered = s["chunk_delivered_via_link"]
        self.assertGreater(assigned.get("wired", 0), 100)
        self.assertGreater(assigned.get("wifi", 0), 100)
        self.assertGreater(delivered.get("wired", 0), 100)
        self.assertGreater(delivered.get("wifi", 0), 100)
        # 两条链路的分配比例不应极端失衡到只剩一条（条带化确实生效）
        total = sum(assigned.values())
        self.assertGreater(min(assigned.values()) / total, 0.2)

    def test_whole_fast_job_all_first_assigned_wired(self) -> None:
        sim = Simulator(fast_scenario("plug_unplug", seed=7), strategy="whole", seed=7)
        sim.run()
        s = sim.metrics.summary()
        # 200_000B / 4096B => 49 块；作业在 500ms 注入完毕，早于 2000ms 拔线
        self.assertEqual(s["chunk_assigned_by_link"], {"wired": 49})

    def test_chunk_reassembly_and_ack_exact(self) -> None:
        sim = run("quality_waves", "class")
        s = sim.metrics.summary()
        self.assertEqual(s["chunk_delivered_unique"], s["chunk_generated"])
        self.assertEqual(s["bulk_jobs_completed"], s["bulk_jobs_total"])
        self.assertEqual(s["bulk_jobs_ack_completed"], s["bulk_jobs_total"])


class TestDeterminism(unittest.TestCase):
    def test_same_seed_byte_identical_metrics(self) -> None:
        def one():
            sim = run("quality_waves", "class", seed=999)
            return sim
        a, b = one(), one()
        self.assertEqual(a.metrics.summary(), b.metrics.summary())
        self.assertEqual(a.metrics.health_series, b.metrics.health_series)
        self.assertEqual(a.metrics.switch_events, b.metrics.switch_events)
        self.assertEqual(a.metrics.control_path_events, b.metrics.control_path_events)

    def test_seed_aggregation_shape(self) -> None:
        rows = run_comparison(("one_way_outage",), ("whole", "class"), (1, 2, 3))
        agg = aggregate_rows(rows)
        self.assertEqual(agg["seeds"], [1, 2, 3])
        for strat in ("whole", "class"):
            loss = agg["by_scenario"]["one_way_outage"][strat]["loss_events"]
            self.assertEqual(loss["n"], 3)
            self.assertGreaterEqual(loss["mean"], 0.0)


class TestReportingAndCLI(unittest.TestCase):
    def test_bar_svg_is_well_formed_xml(self) -> None:
        rows = run_comparison(("quality_waves",), ("whole", "class"), (CANONICAL,))
        agg = aggregate_rows(rows)
        for spec in CHART_SPECS:
            svg = grouped_bar_svg("t-" + spec["key"], spec, agg)
            root = ET.fromstring(svg)  # 不抛异常即良构
            self.assertEqual(root.tag, "svg")
            self.assertIn("data-tip", svg)

    def test_cli_list_and_run_smoke(self) -> None:
        from link_sim.cli import main
        self.assertEqual(main(["list"]), 0)
        rc = main(["run", "-s", "one_way_outage", "-t", "class", "--seed", "7"])
        self.assertEqual(rc, 0)

    def test_builtin_checks_all_pass(self) -> None:
        checks = run_all_checks()
        failed = [(c.name, c.detail) for c in checks if not c.ok]
        self.assertEqual(failed, [], f"内置核验存在失败项：{failed}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
