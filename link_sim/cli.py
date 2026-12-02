"""命令行入口：compare / run / verify / list / test。

用法示例（在 /workspace 下）：
    python3 run_sim.py compare                 # 8 种子全量对比并生成 reports/
    python3 run_sim.py compare --seeds 3        # 取默认种子序列前 3 个
    python3 run_sim.py compare --seed-list 20261202,7
    python3 run_sim.py run -s quality_waves -t class --trace
    python3 run_sim.py verify                   # 八项需求核验
    python3 run_sim.py list
    python3 run_sim.py test                     # 运行 tests/ 下 unittest
也可以：python3 -m link_sim compare ...
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Optional, Sequence

from . import (
    ALL_SCENARIOS,
    ALL_STRATEGIES,
    SCENARIO_LABELS,
    STRATEGY_LABELS,
    __version__,
)
from .compare import (
    CANONICAL_SEED,
    DEFAULT_SEEDS,
    aggregate_rows,
    run_comparison,
    run_detailed,
)
from .engine import Simulator
from .report import REASON_CN, generate_reports
from .scenarios import get_scenario
from .verify import run_all_checks


def _parse_seed_arg(text: Optional[str], n: int) -> list[int]:
    if text:
        seeds = [int(x.strip()) for x in text.split(",") if x.strip()]
        if not seeds:
            raise argparse.ArgumentTypeError("--seed-list 不能为空")
        return seeds
    return list(DEFAULT_SEEDS[: max(1, n)])


def _parse_id_list(text: Optional[str], default: tuple[str, ...]) -> list[str]:
    if not text:
        return list(default)
    ids = [x.strip() for x in text.split(",") if x.strip()]
    for sid in ids:
        if sid not in default:
            raise argparse.ArgumentTypeError(f"未知 ID {sid!r}，可选：{list(default)}")
    return ids


# -- 各子命令 ---------------------------------------------------------------

def cmd_compare(args: argparse.Namespace) -> int:
    seeds = _parse_seed_arg(args.seed_list, args.seeds)
    sids = _parse_id_list(args.scenarios, ALL_SCENARIOS)
    strats = _parse_id_list(args.strategies, ALL_STRATEGIES)
    out_dir = os.path.abspath(args.out)
    print(f"[compare] 场景={sids} 策略={strats} 种子={seeds}")
    print(f"[compare] 共 {len(sids) * len(strats) * len(seeds)} 次仿真，开始运行 ...")
    rows = run_comparison(sids, strats, seeds)
    agg = aggregate_rows(rows)
    print("[compare] 多种子统计完成。")

    checks = []
    if not args.no_verify:
        print("[compare] 运行内置需求核验 ...")
        checks = run_all_checks()
        for c in checks:
            print(f"    [{'PASS' if c.ok else 'FAIL'}] {c.name}")

    trace_dir = os.path.join(out_dir, "traces") if args.traces else None
    print(f"[compare] 运行规范种子 {CANONICAL_SEED} 的详细运行"
          f"{'并写出 JSONL trace' if trace_dir else ''} ...")
    detailed = run_detailed(sids, strats, seed=CANONICAL_SEED, trace_dir=trace_dir)

    paths = generate_reports(out_dir, rows, agg, detailed, checks, seeds)
    print("[compare] 报告已生成：")
    for label, key in (("JSON 全量", "json"), ("详细时间线", "detailed_json"),
                       ("CSV 明细", "csv"), ("Markdown", "md"), ("HTML 图表", "html")):
        print(f"    {label:<10} {paths[key]}")
    if trace_dir:
        print(f"    {'Trace 目录':<10} {trace_dir}")

    # 控制台简表
    print("\n场景 / 策略        丢包事件(均值±σ)   控制ACK p95(ms)   作业重组 p95(ms)   块重传")
    for sid in sids:
        for strat in strats:
            la = agg["by_scenario"][sid][strat]["loss_events"]
            ca = agg["by_scenario"][sid][strat]["ctrl_wait_ack_p95_ms"]
            ja = agg["by_scenario"][sid][strat]["job_wait_p95_ms"]
            ra = agg["by_scenario"][sid][strat]["chunk_retransmissions"]
            print(f"{SCENARIO_LABELS[sid]:<6}/{STRATEGY_LABELS[strat]:<6} "
                  f"{la['mean']:>9.1f}±{la['std']:<6.1f} {ca['mean']:>14.1f} "
                  f"{ja['mean']:>16.1f} {ra['mean']:>10.1f}")

    if checks and any(not c.ok for c in checks):
        print("\n[compare] 警告：存在未通过的核验项，请运行 `python3 run_sim.py verify` 查看。")
        return 1
    print("\n[compare] 完成。用浏览器打开 report.html 查看图表与时间线。")
    return 0


def _print_single_result(sim: Simulator, as_json: bool = False, trace_path: Optional[str] = None) -> None:
    result = sim.run()
    s = result.metrics.summary()
    if as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str))
        return
    print("=" * 72)
    print(f"场景 {s['scenario_id']}（{get_scenario(s['scenario_id']).name}）"
          f"  策略 {s['strategy']}（{STRATEGY_LABELS.get(s['strategy'], s['strategy'])}）"
          f"  种子 {s['seed']}")
    print("-" * 72)
    print(f"控制报文：生成 {s['ctrl_generated']} / 按序交付 {s['ctrl_delivered']} / "
          f"累计确认 {s['ctrl_acked']}（最终未确认 {s['ctrl_final_undelivered']}），"
          f"重传 {s['ctrl_retransmissions']}，保序连续={sim.control.ordering_is_contiguous()}")
    print(f"控制等待：ACK 均值 {s['ctrl_wait_ack_mean_ms']}ms / p95 {s['ctrl_wait_ack_p95_ms']}ms "
          f"/ max {s['ctrl_wait_ack_max_ms']}ms；重排等待 p95 {s['ctrl_reorder_wait_p95_ms']}ms")
    print(f"大块传输：作业 {s['bulk_jobs_completed']}/{s['bulk_jobs_total']} 重组完成，"
          f"{s['bulk_jobs_ack_completed']}/{s['bulk_jobs_total']} 收齐块确认"
          f"（残留作业 {s['bulk_jobs_incomplete'] + s['bulk_jobs_ack_incomplete']}）；"
          f"块 {s['chunk_delivered_unique']}/{s['chunk_generated']} 唯一交付，重传 {s['chunk_retransmissions']}")
    print(f"作业等待：重组均值 {s['job_wait_mean_ms']}ms / p95 {s['job_wait_p95_ms']}ms / "
          f"max {s['job_wait_max_ms']}ms；ACK 完成 p95 {s['job_ack_wait_p95_ms']}ms")
    print(f"丢包口径：总事件 {s['loss_events']}（控制链路丢 {s['loss_events_ctrl']} 中 "
          f"link={s['ctrl_link_loss']} 队列={s['ctrl_queue_drop']}；"
          f"大块链路丢 {s['chunk_link_loss']} 队列={s['chunk_queue_drop']}）；"
          f"信令丢失 {s['signal_link_loss']}")
    print(f"双向探测：发送 {s['probe_sent']}，成功应答 {s['probe_ack_ok']}，超时 {s['probe_timeout']}，"
          f"成功率 {s['probe_success_rate']:.2%}")
    asg = s["chunk_assigned_by_link"]
    print(f"链路使用：块首分配 有线={asg.get('wired', 0)} 无线={asg.get('wifi', 0)}；"
          f"唯一交付经由 {s['chunk_delivered_via_link']}")
    print(f"切换/路径：整链切换事件 {s['switch_count']}（被阻 {s['switch_blocked_count']}），"
          f"控制路径事件 {s['control_path_switch_count']}，路径保留记录 {s['retention_records']}")
    print("-" * 72)
    if result.metrics.switch_events:
        print("整链切换事件：")
        for ev in result.metrics.switch_events:
            print(f"  @{ev['t_ms'] / 1000:7.2f}s  {ev.get('from_link_cn') or '—'} → "
                  f"{ev.get('to_link_cn')}  [{REASON_CN.get(ev['reason'], ev['reason'])}]  "
                  f"gate={ev['gate']} streak={ev['evidence'].get('ok_streak')}")
    if result.metrics.control_path_events:
        print("控制路径事件：")
        for ev in result.metrics.control_path_events:
            print(f"  @{ev['t_ms'] / 1000:7.2f}s  csn={ev.get('csn')}  "
                  f"{ev.get('from_link_cn') or '—'} → {ev.get('to_link_cn')}  "
                  f"[{REASON_CN.get(ev['reason'], ev['reason'])}]")
    mig = [r for r in result.metrics.path_retention if r.get("migrated_to_other_path")]
    if mig:
        print(f"发生跨路径迁移的保留记录（{len(mig)} 条，列前 5 条）：")
        for r in mig[:5]:
            chain = " → ".join(f"{c['link_cn']}#{c['attempt']}" for c in r["path_chain"])
            print(f"  csn=#{r['csn']:<4} 保留={r.get('retained_path_cn')} 链={chain} "
                  f"ACK等待={r.get('wait_ack_ms')}ms")
    if result.incomplete_bulk:
        print("未完成大块明细：", json.dumps(result.incomplete_bulk, ensure_ascii=False))
    if trace_path:
        print(f"逐事件 trace 已写入：{trace_path}")
    print("=" * 72)


def cmd_run(args: argparse.Namespace) -> int:
    sc = get_scenario(args.scenario)
    trace_path = args.trace_path
    if args.trace and not trace_path:
        os.makedirs("reports/traces", exist_ok=True)
        trace_path = os.path.join(
            "reports", "traces",
            f"run_{args.scenario}_{args.strategy}_{args.seed}.jsonl",
        )
    sim = Simulator(sc, strategy=args.strategy, seed=args.seed, trace_path=trace_path)
    _print_single_result(sim, as_json=args.json, trace_path=trace_path)
    s = sim.metrics.summary()
    ok = (sim.control.ordering_is_contiguous()
          and s["ctrl_final_undelivered"] == 0
          and s["bulk_jobs_incomplete"] == 0
          and s["bulk_jobs_ack_incomplete"] == 0)
    return 0 if ok else 2


def cmd_verify(args: argparse.Namespace) -> int:
    checks = run_all_checks()
    failed = 0
    for i, c in enumerate(checks, start=1):
        print(f"[{'PASS' if c.ok else 'FAIL'}] {i}. {c.name}")
        print(f"       {c.detail}")
        if not c.ok:
            failed += 1
    print("-" * 72)
    if failed:
        print(f"核验未通过：{failed}/{len(checks)} 项失败。")
        return 1
    print(f"全部 {len(checks)} 项需求核验通过。")
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump([c.as_dict() for c in checks], fh, ensure_ascii=False, indent=2)
        print(f"核验结果 JSON 已写入：{args.json_out}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    print(f"link_sim v{__version__} — 本机双链路仿真器（仅标准库）\n")
    print("场景：")
    for sid in ALL_SCENARIOS:
        sc = get_scenario(sid)
        print(f"  {sid:<16} {SCENARIO_LABELS[sid]}：{sc.description}")
    print("\n策略：")
    for sid in ALL_STRATEGIES:
        print(f"  {sid:<8} {STRATEGY_LABELS[sid]}")
    print("\n常用命令：python3 run_sim.py compare | run -s <场景> -t <策略> | verify | test")
    return 0


def cmd_test(args: argparse.Namespace) -> int:
    import unittest

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    loader = unittest.TestLoader()
    suite = loader.discover(os.path.join(root, "tests"), pattern="test_*.py")
    runner = unittest.TextTestRunner(verbosity=args.verbosity)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


# -- 参数解析 ---------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_sim.py",
        description="只在本机运行的双链路（有线+无线）仿真器：保序控制、跨链路大块、"
                    "双向确认门控、路径保留；对比整流切换与按类别切换的丢包与等待。",
    )
    parser.add_argument("--version", action="version", version=f"link_sim {__version__}")
    sub = parser.add_subparsers(dest="command")

    p_cmp = sub.add_parser("compare", help="多场景×策略×种子对比并生成 reports/ 全部报告")
    p_cmp.add_argument("--seeds", type=int, default=8, help="使用内置种子序列的前 N 个（默认 8）")
    p_cmp.add_argument("--seed-list", default=None, help="逗号分隔的显式种子列表，如 20261202,101")
    p_cmp.add_argument("--scenarios", default=None, help="逗号分隔场景 ID（默认全部）")
    p_cmp.add_argument("--strategies", default=None, help="逗号分隔策略 ID（默认 whole,class）")
    p_cmp.add_argument("--out", default="reports", help="报告输出目录（默认 reports）")
    p_cmp.add_argument("--no-verify", action="store_true", help="跳过内置需求核验")
    p_cmp.add_argument("--no-traces", action="store_true", help="不写规范运行的逐事件 JSONL")
    p_cmp.set_defaults(func=cmd_compare)

    p_run = sub.add_parser("run", help="运行单个场景×策略并打印摘要")
    p_run.add_argument("-s", "--scenario", required=True, choices=list(ALL_SCENARIOS), help="场景 ID")
    p_run.add_argument("-t", "--strategy", default="class", choices=list(ALL_STRATEGIES), help="策略 ID")
    p_run.add_argument("--seed", type=int, default=CANONICAL_SEED, help="随机种子（默认 20261202）")
    p_run.add_argument("--trace", action="store_true", help="把逐事件 JSONL 写到 reports/traces/")
    p_run.add_argument("--trace-path", default=None, help="自定义 trace 文件路径（隐含记录 trace）")
    p_run.add_argument("--json", action="store_true", help="输出完整 RunResult JSON")
    p_run.set_defaults(func=cmd_run)

    p_ver = sub.add_parser("verify", help="运行八项需求核验检查")
    p_ver.add_argument("--json-out", default=None, help="把核验结果写入指定 JSON 文件")
    p_ver.set_defaults(func=cmd_verify)

    p_list = sub.add_parser("list", help="列出场景与策略")
    p_list.set_defaults(func=cmd_list)

    p_test = sub.add_parser("test", help="运行 tests/ 下的 unittest 测试")
    p_test.add_argument("-v", "--verbosity", type=int, default=2, help="unittest 详细度（默认 2）")
    p_test.set_defaults(func=cmd_test)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        argv = ["compare"]
    parser = build_parser()
    args = parser.parse_args(list(argv))
    if not hasattr(args, "func"):
        parser.print_help()
        return 0
    # compare 的 --no-traces 处理（argparse 无天然反向开关，这里按属性判断）
    if args.command == "compare":
        args.traces = not args.no_traces
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
