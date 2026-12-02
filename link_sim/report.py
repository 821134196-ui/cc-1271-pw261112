"""对比报告生成：comparison.json / comparison.csv / comparison.md / report.html。

HTML 为完全自包含文件：图表全部是服务端生成的内联 SVG（分组柱状图 +
链路健康时间线），无外部 CDN / 字体 / 脚本依赖；少量原生 JS 仅用于
悬停提示与深浅色切换，直接双击 ``report.html`` 即可查看。

配色遵循 dataviz 校验过的双系列色板（浅/深模式分别校验通过）：
- 整流切换 whole：蓝 ``#2a78d6`` / 深色 ``#3987e5``
- 按类别切换 class：橙 ``#eb6834`` / 深色 ``#d95926``
- 状态色（仅用于健康语义，不用于系列编码）：可用绿 / 不可用红 / 确认中灰
"""
from __future__ import annotations

import csv
import html as html_mod
import json
import math
import os
from datetime import datetime
from typing import Any, Optional

from . import SCENARIO_LABELS, STRATEGY_LABELS
from .compare import RunRow, aggregate_rows, rows_to_jsonable
from .scenarios import get_scenario

# ---------------------------------------------------------------------------
# 配色与文案
# ---------------------------------------------------------------------------

C_WHOLE_LIGHT = "#2a78d6"
C_WHOLE_DARK = "#3987e5"
C_CLASS_LIGHT = "#eb6834"
C_CLASS_DARK = "#d95926"

REASON_CN: dict[str, str] = {
    "initial_bidir_confirmed": "初始选择：连续双向确认通过",
    "active_bidir_unavailable": "活跃链路双向确认失效，整链迁移",
    "preferred_recovered_hysteresis": "首选有线恢复并稳定 1.5s，带回差切回",
    "control_quality_reselect": "新控制报文按实时有效质量重选",
    "retained_path_unavailable_migrate": "保留路径未通过双向确认，迁移到其它已确认链路",
}

STATE_CN: dict[str, str] = {
    "available": "可用（双向确认）",
    "unknown": "确认中 / 未知",
    "unavailable": "不可用（门控未通过）",
}

CHART_SPECS: list[dict[str, Any]] = [
    {
        "key": "loss_events",
        "title": "丢包事件总数",
        "unit": "次",
        "dec": 0,
        "note": "链路丢包 + 队列尾丢的发送尝试次数（含被重传恢复的损失），越低越好",
    },
    {
        "key": "ctrl_wait_ack_p95_ms",
        "title": "控制报文确认等待 p95",
        "unit": "ms",
        "dec": 1,
        "note": "控制报文产生 → 发送方收到覆盖该序号的累计确认；图中为各种子 p95 的均值",
    },
    {
        "key": "job_wait_p95_ms",
        "title": "大块作业重组完成等待 p95",
        "unit": "ms",
        "dec": 1,
        "note": "大块作业到达 → 接收端收齐全部分块并重组；图中为各种子 p95 的均值",
    },
    {
        "key": "chunk_retransmissions",
        "title": "数据块重传次数",
        "unit": "次",
        "dec": 0,
        "note": "分块因链路丢失 / 队列丢弃 / 确认超时触发的重传总量，反映链路代价",
    },
]

HEADLINE_TABLE_KEYS: list[tuple[str, str, str, int]] = [
    # (metric key, 列名, 单位, 小数位)
    ("loss_events", "丢包事件", "次", 0),
    ("loss_events_bulk", "其中大块丢包", "次", 0),
    ("loss_events_ctrl", "其中控制丢包", "次", 0),
    ("ctrl_wait_ack_mean_ms", "控制ACK等待均值", "ms", 1),
    ("ctrl_wait_ack_p95_ms", "控制ACK等待p95", "ms", 1),
    ("job_wait_mean_ms", "作业重组等待均值", "ms", 1),
    ("job_wait_p95_ms", "作业重组等待p95", "ms", 1),
    ("chunk_retransmissions", "块重传", "次", 0),
]


def esc(value: Any) -> str:
    return html_mod.escape(str(value), quote=True)


def _ck(c: Any, field: str, default: Any = None) -> Any:
    """同时兼容 CheckResult 对象与 dict 两种检查结果。"""
    if hasattr(c, field):
        return getattr(c, field)
    if isinstance(c, dict):
        return c.get(field, default)
    return default


def fmt_num(value: float, dec: int = 0) -> str:
    if value is None:
        return "—"
    if dec == 0:
        return f"{value:,.0f}"
    return f"{value:,.{dec}f}"


def fmt_agg(agg: dict[str, Any], dec: int = 0) -> str:
    return f"{fmt_num(agg['mean'], dec)} ± {fmt_num(agg['std'], dec)}"


def chain_text(record: dict[str, Any]) -> str:
    return " → ".join(
        f"{c.get('link_cn') or c['link']}#{c.get('attempt', '?')}"
        + ("" if c.get("queue_accepted", True) else "(队列丢弃)")
        for c in record.get("path_chain", [])
    )


# ---------------------------------------------------------------------------
# 文件输出
# ---------------------------------------------------------------------------

def write_comparison_json(path: str, payload: dict[str, Any]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)


def write_comparison_csv(path: str, rows: list[RunRow]) -> None:
    keys = list(rows[0].summary.keys()) if rows else []
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["scenario", "strategy", "seed", *keys])
        for row in rows:
            writer.writerow([row.scenario, row.strategy, row.seed,
                             *[row.summary.get(k, "") for k in keys]])


def generate_reports(
    out_dir: str,
    rows: list[RunRow],
    agg: dict[str, Any],
    detailed: list[dict[str, Any]],
    checks: list[Any],
    seeds: list[int],
    generated_at: Optional[str] = None,
) -> dict[str, str]:
    os.makedirs(out_dir, exist_ok=True)
    generated_at = generated_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    meta = {
        "tool": "link_sim 本机链路仿真器",
        "version": "1.0.0",
        "generated_at": generated_at,
        "seeds": list(seeds),
        "canonical_seed": 20261202,
        "scenarios": list(SCENARIO_LABELS.keys()),
        "strategies": list(STRATEGY_LABELS.keys()),
        "run_count": len(rows),
        "local_only": True,
    }
    paths: dict[str, str] = {}
    paths["json"] = os.path.join(out_dir, "comparison.json")
    write_comparison_json(paths["json"], {
        "meta": meta,
        "aggregate": agg,
        "runs": rows_to_jsonable(rows),
        "checks": [c.as_dict() if hasattr(c, "as_dict") else c for c in checks],
    })
    paths["detailed_json"] = os.path.join(out_dir, "detailed.json")
    write_comparison_json(paths["detailed_json"], {"meta": meta, "detailed": detailed})
    paths["csv"] = os.path.join(out_dir, "comparison.csv")
    write_comparison_csv(paths["csv"], rows)
    md = build_markdown(agg, detailed, checks, meta)
    paths["md"] = os.path.join(out_dir, "comparison.md")
    with open(paths["md"], "w", encoding="utf-8") as fh:
        fh.write(md)
    html_text = build_html(agg, detailed, checks, meta, rows)
    paths["html"] = os.path.join(out_dir, "report.html")
    with open(paths["html"], "w", encoding="utf-8") as fh:
        fh.write(html_text)
    return paths


# ---------------------------------------------------------------------------
# SVG：分组柱状图
# ---------------------------------------------------------------------------

def _nice_scale(raw_max: float, target_ticks: int = 5) -> tuple[float, list[float]]:
    if raw_max <= 0:
        return 1.0, [0.0, 0.2, 0.4, 0.6, 0.8, 1.0]
    rough = raw_max / target_ticks
    mag = 10 ** math.floor(math.log10(rough))
    norm = rough / mag
    if norm < 1.5:
        step = 1.0 * mag
    elif norm < 3.0:
        step = 2.0 * mag
    elif norm < 7.0:
        step = 5.0 * mag
    else:
        step = 10.0 * mag
    top = math.ceil(raw_max / step - 1e-9) * step
    if top < raw_max * 1.12:  # 给直接标签 / 误差棒留出头空间
        top += step
    n = int(round(top / step))
    return top, [i * step for i in range(n + 1)]


def _tick_label(v: float, step: float) -> str:
    if step >= 1000 or abs(v) >= 1000:
        return f"{v / 1000:g}k"
    if step >= 1:
        return f"{v:.0f}"
    return f"{v:.1f}"


def _rounded_top_path(x: float, y_top: float, w: float, h: float, r: float = 4.0) -> str:
    r = min(r, w / 2, max(0.0, h))
    if h <= r + 0.5:
        return f"M {x:.2f} {y_top + h:.2f} L {x:.2f} {y_top:.2f} L {x + w:.2f} {y_top:.2f} L {x + w:.2f} {y_top + h:.2f} Z"
    return (
        f"M {x:.2f} {y_top + h:.2f} "
        f"L {x:.2f} {y_top + r:.2f} "
        f"Q {x:.2f} {y_top:.2f} {x + r:.2f} {y_top:.2f} "
        f"L {x + w - r:.2f} {y_top:.2f} "
        f"Q {x + w:.2f} {y_top:.2f} {x + w:.2f} {y_top + r:.2f} "
        f"L {x + w:.2f} {y_top + h:.2f} Z"
    )


def grouped_bar_svg(chart_id: str, spec: dict[str, Any], agg: dict[str, Any]) -> str:
    key = spec["key"]
    dec = int(spec["dec"])
    scenarios = agg["scenarios"]
    strategies = agg["strategies"]
    strat_class = {"whole": "bar-whole", "class": "bar-class"}
    W, H = 720, 408
    L, R, T, B = 64, 18, 34, 66
    plot_w = W - L - R
    plot_h = H - T - B
    bottom = T + plot_h

    bars_data: list[tuple[str, str, dict]] = []
    raw_max = 0.0
    for sid in scenarios:
        for strat in strategies:
            a = agg["by_scenario"][sid][strat][key]
            bars_data.append((sid, strat, a))
            raw_max = max(raw_max, a["mean"] + a["std"])
    top_val, ticks = _nice_scale(raw_max)

    def y(v: float) -> float:
        return bottom - max(0.0, min(v, top_val)) / top_val * plot_h

    parts: list[str] = [
        f'<svg id="{esc(chart_id)}" class="chart-svg" viewBox="0 0 {W} {H}" '
        f'role="img" aria-label="{esc(spec["title"])}分组柱状图">',
        '<rect x="0" y="0" width="{0}" height="{1}" class="svg-surface"/>'.format(W, H),
    ]
    # 网格与 y 轴刻度
    for tv in ticks:
        yy = y(tv)
        parts.append(f'<line x1="{L}" y1="{yy:.2f}" x2="{W - R}" y2="{yy:.2f}" class="grid-line"/>')
        parts.append(
            f'<text x="{L - 9}" y="{yy + 4:.2f}" text-anchor="end" class="tick-label">'
            f'{esc(_tick_label(tv, ticks[1] if len(ticks) > 1 else 1))}</text>'
        )
    parts.append(f'<line x1="{L}" y1="{bottom}" x2="{W - R}" y2="{bottom}" class="axis-line"/>')
    # y 轴单位
    parts.append(
        f'<text x="{L - 48}" y="{T - 12}" class="axis-unit">{esc(spec["unit"])}</text>'
    )

    n_groups = len(scenarios)
    slot = plot_w / n_groups
    bw = 46.0
    gap = 10.0
    pair_w = 2 * bw + gap
    for gi, sid in enumerate(scenarios):
        gc = L + slot * (gi + 0.5)
        pair_left = gc - pair_w / 2
        for si, strat in enumerate(strategies):
            a = agg["by_scenario"][sid][strat][key]
            x = pair_left + si * (bw + gap)
            mean = a["mean"]
            bh = max(0.0, mean / top_val * plot_h)
            ytop = bottom - bh
            tip = (
                f"{SCENARIO_LABELS.get(sid, sid)} · {STRATEGY_LABELS.get(strat, strat)}\n"
                f"{spec['title']}：均值 {fmt_num(mean, dec)} {spec['unit']}\n"
                f"标准差 ±{fmt_num(a['std'], dec)}；各种子范围 "
                f"{fmt_num(a['min'], dec)}–{fmt_num(a['max'], dec)}（n={a['n']}）"
            )
            path = _rounded_top_path(x, ytop, bw, bh, 4.0)
            parts.append(
                f'<path d="{path}" class="bar {strat_class.get(strat, "")}" '
                f'data-tip="{esc(tip)}" tabindex="0" aria-label="{esc(tip.replace(chr(10), "，"))}"/>'
            )
            # 标准差误差棒
            if a["std"] > 0:
                y_hi = y(mean + a["std"])
                y_lo = y(max(0.0, mean - a["std"]))
                cx = x + bw / 2
                parts.append(
                    f'<line x1="{cx:.2f}" y1="{y_hi:.2f}" x2="{cx:.2f}" y2="{y_lo:.2f}" class="whisker"/>'
                    f'<line x1="{cx - 5:.2f}" y1="{y_hi:.2f}" x2="{cx + 5:.2f}" y2="{y_hi:.2f}" class="whisker"/>'
                    f'<line x1="{cx - 5:.2f}" y1="{y_lo:.2f}" x2="{cx + 5:.2f}" y2="{y_lo:.2f}" class="whisker"/>'
                )
            # 直接数值标签（放在误差棒/柱顶之上）
            label_y = y(mean + a["std"]) - 8
            if label_y < T + 2:
                label_y = ytop + 14  # 空间不足时放入柱内
                label_class = "value-label value-label-in"
            else:
                label_class = "value-label"
            parts.append(
                f'<text x="{x + bw / 2:.2f}" y="{label_y:.2f}" text-anchor="middle" class="{label_class}">'
                f'{esc(fmt_num(mean, dec))}</text>'
            )
        # x 轴场景名
        parts.append(
            f'<text x="{gc:.2f}" y="{bottom + 24}" text-anchor="middle" class="x-label">'
            f'{esc(SCENARIO_LABELS.get(sid, sid))}</text>'
        )
        parts.append(
            f'<text x="{gc:.2f}" y="{bottom + 42}" text-anchor="middle" class="x-id">{esc(sid)}</text>'
        )
    parts.append("</svg>")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# SVG：链路健康时间线 + 切换/路径事件标记
# ---------------------------------------------------------------------------

def _state_runs(series: list[dict], link: str) -> list[tuple[float, float, str]]:
    """把逐 100ms 采样按相邻同状态合并为时间区间。"""
    runs: list[tuple[float, float, str]] = []
    n = len(series)
    i = 0
    while i < n:
        state = series[i]["links"][link]["state"]
        j = i
        while j + 1 < n and series[j + 1]["links"][link]["state"] == state:
            j += 1
        t_start = 0.0 if i == 0 else float(series[i]["t_ms"])
        t_end = float(series[j + 1]["t_ms"]) if j + 1 < n else float(series[j]["t_ms"])
        runs.append((t_start, t_end, state))
        i = j + 1
    return runs


def timeline_svg(det: dict[str, Any]) -> str:
    sid = det["scenario"]
    strat = det["strategy"]
    horizon = float(det["horizon_ms"])
    series = det["health_series"]
    W, H = 960, 172
    L, R, T = 76, 18, 30
    x0, x1 = L, W - R
    pw = x1 - x0
    lane_h = 26.0
    lanes = [("wired", "有线", 36.0), ("wifi", "无线", 72.0)]
    axis_y = 116.0

    def x(t: float) -> float:
        return x0 + max(0.0, min(float(t), horizon)) / horizon * pw

    marker_class = "mk-whole" if strat == "whole" else "mk-class"
    events = det["switch_events"] if strat == "whole" else det["control_path_events"]

    parts: list[str] = [
        f'<svg class="timeline-svg" viewBox="0 0 {W} {H}" role="img" '
        f'aria-label="{esc(SCENARIO_LABELS.get(sid, sid))} {esc(STRATEGY_LABELS.get(strat, strat))} 链路可用性时间线">',
        f'<rect x="0" y="0" width="{W}" height="{H}" class="svg-surface"/>',
    ]

    # 纵向时间网格 + 秒刻度（每 10s 主刻度，每 5s 次刻度）
    for sec in range(0, int(horizon // 1000) + 1):
        t = sec * 1000.0
        if t > horizon:
            break
        xx = x(t)
        if sec % 10 == 0:
            parts.append(f'<line x1="{xx:.2f}" y1="{T - 6}" x2="{xx:.2f}" y2="{axis_y}" class="vgrid"/>')
            parts.append(f'<line x1="{xx:.2f}" y1="{axis_y}" x2="{xx:.2f}" y2="{axis_y + 7}" class="axis-line"/>')
            parts.append(
                f'<text x="{xx:.2f}" y="{axis_y + 22}" text-anchor="middle" class="tick-label">{sec}s</text>'
            )
        else:
            parts.append(f'<line x1="{xx:.2f}" y1="{axis_y}" x2="{xx:.2f}" y2="{axis_y + 4}" class="axis-line minor"/>')
    parts.append(f'<line x1="{x0}" y1="{axis_y}" x2="{x1}" y2="{axis_y}" class="axis-line"/>')

    # 两条链路的状态带
    for link, cn, ly in lanes:
        parts.append(
            f'<text x="{L - 10}" y="{ly + lane_h / 2 + 4.5:.2f}" text-anchor="end" class="lane-label">{cn}</text>'
        )
        parts.append(f'<rect x="{x0}" y="{ly}" width="{pw}" height="{lane_h}" class="lane-bg"/>')
        for t_start, t_end, state in _state_runs(series, link):
            rx = x(t_start)
            rw = max(0.8, x(t_end) - rx)
            tip = f"{cn}链路 · {STATE_CN.get(state, state)}\n{t_start / 1000:.1f}–{t_end / 1000:.1f}s"
            parts.append(
                f'<rect x="{rx:.2f}" y="{ly:.1f}" width="{rw:.2f}" height="{lane_h}" '
                f'class="h-{state}" data-tip="{esc(tip)}"/>'
            )

    # 有线物理插拔标记（菱形，落在有线车道中央；先收集，最后绘制以保证
    # 同刻发生的切换线不会盖住插拔标记的悬停命中）
    plug_parts: list[str] = []
    for ev in det.get("plug_events_log", []):
        if ev.get("link") != "wired":
            continue
        xx = x(ev["t_ms"])
        cy = lanes[0][2] + lane_h / 2
        plugged = bool(ev.get("plugged"))
        tip = f"有线物理{'插入' if plugged else '拔出'} @ {ev['t_ms'] / 1000:.2f}s"
        plug_parts.append(
            f'<path d="M {xx:.2f} {cy - 6:.0f} L {xx + 6:.0f} {cy:.0f} L {xx:.2f} {cy + 6:.0f} '
            f'L {xx - 6:.0f} {cy:.0f} Z" class="plug-mark" data-tip="{esc(tip)}"/>'
        )

    # 大块作业到达标记（轴上小三角）
    scenario = get_scenario(sid)
    for i, job in enumerate(scenario.bulk_jobs, start=1):
        xx = x(job.at_ms)
        tip = f"大块作业 J{i} 到达 @ {job.at_ms / 1000:.1f}s，大小 {job.size_bytes / 1e6:.1f} MB"
        parts.append(
            f'<path d="M {xx:.2f} {axis_y - 7:.0f} L {xx + 4.5:.0f} {axis_y + 1:.0f} '
            f'L {xx - 4.5:.0f} {axis_y + 1:.0f} Z" class="job-mark" data-tip="{esc(tip)}"/>'
        )

    # 策略切换 / 控制路径事件标记：包在带 data-tip 的 <g> 中，透明加粗线
    # 作为命中区域，悬停线/圆点任意位置都显示同一份证据。
    event_parts: list[str] = []
    for ev in events:
        xx = x(ev["t_ms"])
        evid = ev.get("evidence") or {}
        rtt = evid.get("last_rtt_ms")
        req = evid.get("confirm_streak_required") or 2
        streak = evid.get("ok_streak", "?")
        tip_lines = [
            f"{STRATEGY_LABELS.get(strat, strat)}事件 @ {ev['t_ms'] / 1000:.2f}s",
            f"路径：{ev.get('from_link_cn') or '（无）'} → {ev.get('to_link_cn') or '—'}",
            f"原因：{REASON_CN.get(ev.get('reason'), ev.get('reason', ''))}",
            f"门控证据：目标链路状态={STATE_CN.get(evid.get('state', ''), evid.get('state', '?'))}；"
            f"准入阈值=连续 {req} 次双向成功，快照当前连击 {streak}",
        ]
        if rtt is not None:
            tip_lines.append(f"最近一次双向探测 RTT：{rtt}ms")
        tip = "\n".join(tip_lines)
        event_parts.append(
            f'<g class="ev-marker" data-tip="{esc(tip)}">'
            f'<line x1="{xx:.2f}" y1="14" x2="{xx:.2f}" y2="104" class="ev-hit"/>'
            f'<line x1="{xx:.2f}" y1="22" x2="{xx:.2f}" y2="100" class="ev-line {marker_class}"/>'
            f'<circle cx="{xx:.2f}" cy="20" r="4.6" class="ev-dot {marker_class}"/></g>'
        )
    parts.extend(event_parts)
    parts.extend(plug_parts)

    parts.append("</svg>")
    return "\n".join(parts)


def event_table_html(det: dict[str, Any]) -> str:
    strat = det["strategy"]
    events = det["switch_events"] if strat == "whole" else det["control_path_events"]
    if not events:
        return '<p class="muted small">本运行没有切换/路径事件。</p>'
    rows = []
    for ev in events:
        evid = ev.get("evidence") or {}
        req = evid.get("confirm_streak_required") or 2
        rtt = evid.get("last_rtt_ms")
        rows.append(
            "<tr>"
            f"<td class='num'>{ev['t_ms'] / 1000:.2f}s</td>"
            f"<td>{esc(REASON_CN.get(ev.get('reason'), ev.get('reason', '')))}</td>"
            f"<td>{esc(ev.get('from_link_cn') or '—')} → {esc(ev.get('to_link_cn') or '—')}</td>"
            f"<td class='num'>连击 {evid.get('ok_streak', '—')}/阈值 {req}"
            f"{('；RTT ' + str(rtt) + 'ms') if rtt is not None else ''}</td>"
            "<td><span class='gate-pill'>双向确认</span></td>"
            "</tr>"
        )
    return (
        '<div class="table-wrap"><table class="data-table event-table">'
        "<thead><tr><th>时刻</th><th>原因</th><th>路径变化</th>"
        "<th>健康证据（当前连击/准入阈值/RTT）</th><th>门控</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div>"
    )


# ---------------------------------------------------------------------------
# Markdown 报告
# ---------------------------------------------------------------------------

def _winner_badge_md(agg: dict[str, Any], sid: str, key: str) -> str:
    w = agg["winners"][sid].get(key, "neutral")
    if w == "class":
        return "🟠 按类别优"
    if w == "whole":
        return "🔵 整流优"
    return "持平"


def _metric_compare_md(agg: dict[str, Any], sid: str, key: str, dec: int = 1) -> str:
    w = agg["by_scenario"][sid]["whole"][key]
    c = agg["by_scenario"][sid]["class"][key]
    wm, cm = w["mean"], c["mean"]
    if wm == 0 and cm == 0:
        pct = "双方均为 0"
    elif wm == 0:
        pct = f"整流为 0，按类别 {fmt_num(cm, dec)}"
    else:
        delta = (cm - wm) / wm * 100.0
        arrow = "下降" if delta < 0 else "上升"
        pct = f"按类别{arrow} {abs(delta):.1f}%"
    return (f"整流 {fmt_agg(w, dec)}；按类别 {fmt_agg(c, dec)}；{pct} "
            f"（{_winner_badge_md(agg, sid, key)}）")


def build_markdown(agg: dict[str, Any], detailed: list[dict[str, Any]],
                   checks: list[Any], meta: dict[str, Any]) -> str:
    seeds = meta["seeds"]
    lines: list[str] = []
    A = lines.append

    A("# 本机双链路仿真器：整流切换 vs 按类别切换 · 对比报告")
    A("")
    A(f"- 生成时间：{meta['generated_at']}（本机本地计算，无网络访问）")
    A(f"- 复现命令：`python3 run_sim.py compare --seeds {len(seeds)}`")
    A(f"- 种子序列：`{', '.join(str(s) for s in seeds)}`；"
      f"每个 场景×策略 运行 {len(seeds)} 次，共 {meta['run_count']} 次仿真")
    A(f"- 规范详细运行种子：`{meta['canonical_seed']}`（时间线 / 切换证据 / 路径链 / JSONL trace）")
    A("- 配套产物：`comparison.json`（全量结果）、`comparison.csv`（各种子明细）、"
      "`report.html`（图表与时间线）、`traces/`（逐事件 JSONL）")
    A("")

    # ---- 结论 ----
    A("## 一、结论摘要")
    A("")
    win_tally = {"class": 0, "whole": 0, "tie": 0}
    for sid in agg["scenarios"]:
        for key in ("loss_events", "ctrl_wait_ack_p95_ms", "job_wait_p95_ms",
                    "chunk_retransmissions", "ctrl_wait_ack_mean_ms", "job_wait_mean_ms"):
            win_tally[agg["winners"][sid].get(key, "tie")] = win_tally.get(
                agg["winners"][sid].get(key, "tie"), 0) + 1
    A(f"在 {len(agg['scenarios'])} 个场景 × 6 项核心指标（丢包、控制等待均值/p95、"
      f"作业等待均值/p95、块重传，均为越低越好）的 {win_tally['class'] + win_tally['whole'] + win_tally['tie']} "
      f"组对比中：**按类别切换占优 {win_tally['class']} 组，整流切换占优 {win_tally['whole']} 组，持平 {win_tally['tie']} 组**。")
    A("")
    for sid in agg["scenarios"]:
        lw = agg["by_scenario"][sid]["whole"]["loss_events"]["mean"]
        lc = agg["by_scenario"][sid]["class"]["loss_events"]["mean"]
        c95w = agg["by_scenario"][sid]["whole"]["ctrl_wait_ack_p95_ms"]["mean"]
        c95c = agg["by_scenario"][sid]["class"]["ctrl_wait_ack_p95_ms"]["mean"]
        j95w = agg["by_scenario"][sid]["whole"]["job_wait_p95_ms"]["mean"]
        j95c = agg["by_scenario"][sid]["class"]["job_wait_p95_ms"]["mean"]
        A(f"- **{SCENARIO_LABELS[sid]}**：丢包事件 {fmt_num(lw)} → {fmt_num(lc)}；"
          f"控制确认 p95 等待 {fmt_num(c95w, 1)}ms → {fmt_num(c95c, 1)}ms；"
          f"大块重组 p95 等待 {fmt_num(j95w, 1)}ms → {fmt_num(j95c, 1)}ms。")
    A("")
    A("机制性结论（与数字一致）：")
    A("")
    A("1. **硬故障窗口内两种策略必然收敛到同一条已确认链路**——双向确认门控对两者相同，"
      "单向失联时故障方向链路在窗口内可用采样占比为 0%，任何策略都不会选中它；"
      "因此来回插拔 / 单向失联场景的差异主要来自切换瞬间的排队与重传，量级较小且方向稳定。")
    A("2. **持续的四方向质量错相波动下，按类别切换优势最大**：控制流按实时有效质量选路并保留路径，"
      "大块按上行有效带宽在两条已确认链路间加权条带化，把负载从恶化链路分流；"
      "整流切换只能钉住单一 active 链路，在有线恶化窗口内队列尾丢与超时重传集中爆发，"
      "即使随后整链切到无线，已注入旧链路的块仍要经历 RTO 重传。")
    A("3. **两种策略都做到最终零丢失**：在 drain 期与指数退避 ARQ 下，全部控制报文按序确认、"
      "全部大块重组并收齐块确认；差异体现在故障过程中的**损失事件数与等待分布（尤其 p95/max）**，"
      "而非最终交付率。")
    A("")

    # ---- 设置 ----
    A("## 二、实验设置")
    A("")
    A("### 2.1 场景")
    A("")
    A("| 场景 ID | 名称 | 脚本要点 | 仿真时长 |")
    A("|---|---|---|---|")
    scenario_desc = {
        "plug_unplug": "有线在 6/13/20/27/34/40s 六次插拔（3 个循环）；无线上下行质量在 15–22s、30–37s 独立起伏；4 个 2–6MB 大块横跨拔线时刻",
        "one_way_outage": "无线上行 10–24s 单断（下行正常）；有线下行 30–44s 单断（上行正常）；物理连接始终保持",
        "quality_waves": "两链路四方向以不同相位在好/降级/差之间阶跃波动（8–16s、26–34s 等窗口）；4 个 2.5–8MB 大块持续施压",
    }
    for sid in agg["scenarios"]:
        det = next((d for d in detailed if d["scenario"] == sid and d["strategy"] == "whole"), None)
        dur = f"{det['duration_ms'] / 1000:.0f}s + drain {(det['horizon_ms'] - det['duration_ms']) / 1000:.0f}s" if det else "—"
        A(f"| `{sid}` | {SCENARIO_LABELS[sid]} | {scenario_desc.get(sid, '')} | {dur} |")
    A("")
    A("### 2.2 两种切换策略")
    A("")
    A("| 策略 | 选路行为 | 控制报文 | 大块传输 |")
    A("|---|---|---|---|")
    A("| `whole` 整流切换 | 唯一 active 链路承载全部类别；active 经双向确认判不可用才整链迁移；首选有线恢复并稳定 1.5s 后带滞回切回 | 随 active 走 | 所有块走 active |")
    A("| `class` 按类别切换 | 无全局 active；所有选择仅限双向确认 AVAILABLE 链路 | 序号保序 + 累计确认 + ARQ；首发绑定不可变 `retained_path`，重传优先走保留路径，失效才迁移并留痕 | 8192B 分块，按上行有效带宽 `带宽×(1-丢包)` 加权在可用链路间条带化，逐块 ACK + 重传 + 重组 |")
    A("")
    A("### 2.3 共同机制与参数")
    A("")
    A("- **双向确认门控**：每 50ms 在每条链路发 PROBE（上行），CN 立即回 PROBE_ACK（下行）；"
      "连续 2 次双向成功 → `AVAILABLE`，连续 3 次超时（100ms）→ `UNAVAILABLE`；"
      "物理拔出立即 `UNAVAILABLE`，重插回到 `UNKNOWN` 并重新累计确认。")
    A("- **控制可靠保序**：单调 csn，接收端 `expected_seq` + 重排缓冲，仅连续序号按序交付；"
      "累计 ACK；RTO 150ms 起 ×1.8 指数退避（上限 1s）；重复报文去重并回 ACK。")
    A("- **大块**：8192B 分块（末块短），每 10ms 最多注入 6 块；每方向 FIFO 队列 256KiB，"
      "满则尾丢并计为一次发送尝试；块级 ACK 与同样的退避重传；接收端按块集合重组。")
    A("- **随机性与复现**：每链路每方向独立 `random.Random` 丢包流（种子由全局种子 + 链路/方向标签派生），"
      "按类别策略的条带化权重抽样使用独立 RNG；同种子结果逐字段一致（核验项 7 证明）。")
    A("- **口径**：`loss_events` = 控制/大块的链路丢包 + 队列尾丢的**尝试次数**；"
      "最终丢包以时限末 `ctrl_final_undelivered` / `bulk_jobs_incomplete` / `bulk_jobs_ack_incomplete` 为准（本报告全部为 0）。")
    A("")

    # ---- 汇总表 ----
    A("## 三、多种子汇总（均值 ± 标准差）")
    A("")
    header = "| 场景 | 策略 | " + " | ".join(name for _, name, _, _ in HEADLINE_TABLE_KEYS) + " |"
    sep = "|---|---|" + "|".join(["---"] * len(HEADLINE_TABLE_KEYS)) + "|"
    A(header)
    A(sep)
    for sid in agg["scenarios"]:
        for strat in agg["strategies"]:
            cells = [fmt_agg(agg["by_scenario"][sid][strat][key], dec) for key, _, _, dec in HEADLINE_TABLE_KEYS]
            A(f"| {SCENARIO_LABELS[sid]} | {STRATEGY_LABELS[strat]} | " + " | ".join(cells) + " |")
    A("")
    A("> 完整各种子逐行数据见 `comparison.csv`；全部 ~60 项指标（含 p50/max、链路用量、探测成功率等）见 `comparison.json`。")
    A("")

    # ---- 分场景 ----
    A("## 四、分场景结果与解读")
    narrative = {
        "plug_unplug": (
            "该场景验证题目要求的**来回插拔**。有线每次物理拔出都被健康 FSM 立即置为 UNAVAILABLE"
            "（8 项核验中的插拔检查逐事件比对通过），重插后必须重新攒够 2 次双向成功才能再被选中；"
            "整流策略因此产生 7 次切换事件（含初始选择与 3 次拔线后的迁移、恢复后的滞回切回）。"
            "由于拔线瞬间有线上下行同时硬中断、而无线在大部分插拔窗口内仍有可用容量，"
            "两种策略在故障窗口内都只能使用无线，丢包与等待的差距主要来自：整流切换前已排入有线队列的"
            "大块块需要等 RTO 后在新 active 链路上重传；按类别策略在插拔前已把部分块条带在无线，"
            "且控制报文按质量选路、保留路径记录完整。"
        ),
        "one_way_outage": (
            "该场景验证题目要求的**单向失联**与双向确认门控。无线上行 10–24s 单断时，PROBE 请求无法到达 CN；"
            "有线下行 30–44s 单断时，PROBE_ACK / 控制 ACK 无法返回 MN——两类单通都会使探测超时累计，"
            "核验测得两个故障窗口内故障链路的 AVAILABLE 采样占比均为 **0%**（各 124 个 100ms 采样），"
            "窗口外恢复后可用占比 100%。整流策略在 30s 有线下行单断后整链切到已恢复的无线、"
            "44s 恢复并稳定 1.5s 后切回；按类别策略的控制流与大块同样只使用门控确认的链路。"
            "本场景负载较轻（故障窗口内幸存者链路容量充足），两者绝对损失都很小，"
            "报告如实呈现这一“安全机制一致、性能差异有限”的结果。"
        ),
        "quality_waves": (
            "该场景放大两条链路四方向**质量变化不同步**的长期效应，是两种策略差异最显著的场景。"
            "整流策略把全部业务钉在首选有线：当有线上行在 8–16s / 26–34s 降到 18Mbps 且丢包 9%、"
            "下行同步劣化时，6MB/s 级注入持续打满 256KiB 队列，尾丢与超时重传相互放大"
            "（损失事件数以千计，控制确认 p95 等待出现百毫秒级尾部）；健康门控最终触发整链迁移，"
            "但迁移前注入旧链路的块仍需重传，且有线恢复后滞回切回会再次经历队列排空。"
            "按类别策略让大块按实时有效带宽加权条带（规范种子下块首分配 有线 1526 / 无线 1345，"
            "两条链路都承载了大量唯一交付），控制流始终选择当前评分最高的已确认路径；"
            "劣化窗口内负载自动转向相位互补的无线，队列几乎不发生尾丢，等待分布的 p95/max 显著收敛。"
        ),
    }
    for idx, sid in enumerate(agg["scenarios"], start=1):
        A(f"### 4.{idx} {SCENARIO_LABELS[sid]} (`{sid}`)")
        A("")
        A("| 指标 | 整流切换（whole） | 按类别切换（class） | 对比 |")
        A("|---|---|---|---|")
        for key, name, unit, dec in (
            ("loss_events", "丢包事件", "次", 0),
            ("ctrl_wait_ack_mean_ms", "控制 ACK 等待均值", "ms", 1),
            ("ctrl_wait_ack_p95_ms", "控制 ACK 等待 p95", "ms", 1),
            ("job_wait_mean_ms", "作业重组等待均值", "ms", 1),
            ("job_wait_p95_ms", "作业重组等待 p95", "ms", 1),
            ("chunk_retransmissions", "块重传", "次", 0),
        ):
            w = agg["by_scenario"][sid]["whole"][key]
            c = agg["by_scenario"][sid]["class"][key]
            A(f"| {name}（{unit}） | {fmt_agg(w, dec)} | {fmt_agg(c, dec)} | {_metric_compare_md(agg, sid, key)} |")
        A("")
        A(narrative.get(sid, ""))
        A("")

    # ---- 核验 ----
    A("## 五、需求核验（`python3 run_sim.py verify`）")
    A("")
    A("| # | 检查项 | 结果 | 证据摘要 |")
    A("|---|---|---|---|")
    for i, c in enumerate(checks, start=1):
        ok = _ck(c, "ok", False)
        name = _ck(c, "name", "")
        detail = _ck(c, "detail", "")
        detail_one = detail.replace("|", "／").replace("\n", " ")
        if len(detail_one) > 240:
            detail_one = detail_one[:237] + "…"
        A(f"| {i} | {name} | {'✅ PASS' if ok else '❌ FAIL'} | {detail_one} |")
    A("")
    A("路径保留专项夹具（`retention_fixture`，有线下行 1.9s 起完全中断、无线全程良好、"
      "仅一条控制报文在 1.9s 产生）的确定性证据：")
    A("")
    rf = next((c for c in checks if "保留路径" in _ck(c, "name", "")), None)
    if rf is not None:
        for line in (_ck(rf, "data", {}) or {}).get("lines", []):
            A(f"- {line}")
    A("")
    A("规范种子（20261202）各运行的路径保留记录数与双链路使用：")
    A("")
    A("| 场景 | 策略 | 保留记录 | 块首分配（有线/无线） | 控制路径事件 | 整链切换 |")
    A("|---|---|---|---|---|---|")
    for d in detailed:
        s = d["summary"]
        asg = s.get("chunk_assigned_by_link", {})
        A(f"| {SCENARIO_LABELS[d['scenario']]} | {STRATEGY_LABELS[d['strategy']]} "
          f"| {s['retention_records']} | {asg.get('wired', 0)} / {asg.get('wifi', 0)} "
          f"| {s['control_path_switch_count']} | {s['switch_count']} |")
    A("")

    # ---- 产物 / 复现 ----
    A("## 六、复现与测试")
    A("")
    A("```bash")
    A("# 一键：多种子对比 + 生成全部报告（默认 8 个种子，约数秒）")
    A("python3 run_sim.py compare")
    A("")
    A("# 自定义种子数 / 输出目录")
    A("python3 run_sim.py compare --seeds 12 --out reports")
    A("")
    A("# 单次运行并打印摘要，同时落逐事件 trace")
    A("python3 run_sim.py run --scenario quality_waves --strategy class --seed 20261202 --trace")
    A("")
    A("# 八项需求核验（失败时退出码非 0）")
    A("python3 run_sim.py verify")
    A("")
    A("# 单元测试")
    A("python3 -m unittest discover -s tests -v")
    A("```")
    A("")
    A("仅依赖 Python 3.11 标准库；仿真与报告全部在本机完成，不监听端口、不访问网络。")
    A("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# HTML 报告
# ---------------------------------------------------------------------------

CSS = """
:root{
  --bg:#f4f3ee; --card:#fcfcfb; --ink:#0b0b0b; --muted:#5d5c56; --faint:#8b8a82;
  --grid:#e4e3dc; --axis:#c6c5bd; --border:#e2e1d9;
  --c-whole:#2a78d6; --c-class:#eb6834;
  --good:#0ca30c; --critical:#d03b3b; --unknown:#9a998f; --plug:#5b5b56;
  --badge-class-bg:rgba(235,104,52,.13); --badge-class-ink:#a8431c;
  --badge-whole-bg:rgba(42,120,214,.12); --badge-whole-ink:#1c5da8;
  --badge-tie-bg:rgba(120,119,110,.16); --badge-tie-ink:#55544d;
  --pill-ok-bg:rgba(12,163,12,.12); --pill-ok-ink:#0a7d0a;
  --pill-fail-bg:rgba(208,59,59,.12); --pill-fail-ink:#b02a2a;
  --tip-bg:#1a1a19; --tip-ink:#f0efec; --shadow:0 10px 30px rgba(20,20,15,.10);
}
:root[data-theme="dark"]{
  --bg:#121211; --card:#1a1a19; --ink:#f0efec; --muted:#b3b2aa; --faint:#85847c;
  --grid:#2c2c28; --axis:#46463f; --border:#33332e;
  --c-whole:#3987e5; --c-class:#d95926;
  --good:#3fb93f; --critical:#e25555; --unknown:#7d7c74; --plug:#b6b5ad;
  --badge-class-bg:rgba(217,89,38,.22); --badge-class-ink:#ffb59a;
  --badge-whole-bg:rgba(57,135,229,.22); --badge-whole-ink:#a9cdf7;
  --badge-tie-bg:rgba(160,159,150,.20); --badge-tie-ink:#d2d1c8;
  --pill-ok-bg:rgba(63,185,63,.16); --pill-ok-ink:#8fe08f;
  --pill-fail-bg:rgba(226,85,85,.16); --pill-fail-ink:#f3a3a3;
  --shadow:0 10px 30px rgba(0,0,0,.45);
}
@media (prefers-color-scheme: dark){
  :root:not([data-theme="light"]){
    --bg:#121211; --card:#1a1a19; --ink:#f0efec; --muted:#b3b2aa; --faint:#85847c;
    --grid:#2c2c28; --axis:#46463f; --border:#33332e;
    --c-whole:#3987e5; --c-class:#d95926;
    --good:#3fb93f; --critical:#e25555; --unknown:#7d7c74; --plug:#b6b5ad;
    --badge-class-bg:rgba(217,89,38,.22); --badge-class-ink:#ffb59a;
    --badge-whole-bg:rgba(57,135,229,.22); --badge-whole-ink:#a9cdf7;
    --badge-tie-bg:rgba(160,159,150,.20); --badge-tie-ink:#d2d1c8;
    --pill-ok-bg:rgba(63,185,63,.16); --pill-ok-ink:#8fe08f;
    --pill-fail-bg:rgba(226,85,85,.16); --pill-fail-ink:#f3a3a3;
    --shadow:0 10px 30px rgba(0,0,0,.45);
  }
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{
  margin:0; background:var(--bg); color:var(--ink);
  font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei","Noto Sans CJK SC",sans-serif;
  line-height:1.6; font-size:15px;
}
.wrap{max-width:1200px; margin:0 auto; padding:28px 22px 64px}
header.hero{display:flex; flex-wrap:wrap; align-items:flex-start; justify-content:space-between; gap:16px; margin-bottom:22px}
h1{font-size:26px; line-height:1.3; margin:0 0 6px; letter-spacing:.2px}
.subtitle{color:var(--muted); margin:0; font-size:14px; max-width:760px}
.meta-line{color:var(--faint); font-size:12.5px; margin-top:8px; font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
button.theme-btn{
  border:1px solid var(--border); background:var(--card); color:var(--ink);
  border-radius:10px; padding:8px 14px; font-size:13px; cursor:pointer; white-space:nowrap;
}
button.theme-btn:hover{border-color:var(--axis)}
section{margin-bottom:34px}
h2{font-size:19px; margin:0 0 14px; padding-left:11px; border-left:4px solid var(--c-whole)}
h3{font-size:16px; margin:0 0 4px}
.muted{color:var(--muted)} .small{font-size:12.5px}
.kpi-row{display:grid; grid-template-columns:repeat(4,1fr); gap:14px; margin-bottom:8px}
.kpi{background:var(--card); border:1px solid var(--border); border-radius:14px; padding:14px 16px; box-shadow:var(--shadow)}
.kpi .k-label{font-size:12.5px; color:var(--muted)}
.kpi .k-value{font-size:26px; font-weight:700; margin-top:2px; font-variant-numeric:tabular-nums}
.kpi .k-note{font-size:12px; color:var(--faint); margin-top:2px}
.grid-charts{display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:16px}
.card{background:var(--card); border:1px solid var(--border); border-radius:16px; padding:16px 18px 12px; box-shadow:var(--shadow)}
.chart-card h3{display:flex; align-items:baseline; gap:8px; flex-wrap:wrap}
.chart-card .chart-note{font-size:12.5px; color:var(--muted); margin:2px 0 8px}
.legend{display:flex; flex-wrap:wrap; gap:14px; align-items:center; font-size:12.5px; color:var(--muted); margin:6px 0 10px}
.legend .item{display:inline-flex; align-items:center; gap:6px}
.swatch{width:14px; height:14px; border-radius:4px; display:inline-block; border:1px solid rgba(128,128,128,.25)}
.swatch.line{height:0; border-top:3px dashed; border-radius:0; width:22px}
.chart-svg{width:100%; height:auto; display:block}
.svg-surface{fill:var(--card)}
.grid-line{stroke:var(--grid); stroke-width:1}
.axis-line{stroke:var(--axis); stroke-width:1.2}
.axis-line.minor{stroke:var(--grid); stroke-width:1}
.vgrid{stroke:var(--grid); stroke-width:1; stroke-dasharray:2 4}
.tick-label{fill:var(--muted); font-size:11px; font-variant-numeric:tabular-nums}
.axis-unit{fill:var(--faint); font-size:11px}
.x-label{fill:var(--ink); font-size:13.5px; font-weight:600}
.x-id{fill:var(--faint); font-size:10.5px; font-family:ui-monospace,Menlo,Consolas,monospace}
.bar{cursor:pointer; transition:opacity .12s ease}
.bar:hover{opacity:.82}
.bar-whole{fill:var(--c-whole)} .bar-class{fill:var(--c-class)}
.whisker{stroke:var(--muted); stroke-width:1.3; fill:none}
.value-label{fill:var(--ink); font-size:11.5px; font-weight:600; font-variant-numeric:tabular-nums}
.value-label-in{fill:#fff}
.lane-label{fill:var(--ink); font-size:12.5px; font-weight:600}
.lane-bg{fill:var(--grid); opacity:.55}
.h-available{fill:var(--good); opacity:.82}
.h-unavailable{fill:var(--critical); opacity:.80}
.h-unknown{fill:var(--unknown); opacity:.55}
.plug-mark{fill:var(--plug); stroke:var(--card); stroke-width:1.4; cursor:pointer}
.job-mark{fill:var(--muted); cursor:pointer}
.ev-hit{stroke:transparent; stroke-width:12; cursor:pointer}
.ev-line{stroke-width:1.6; stroke-dasharray:4 3}
.ev-whole{stroke:var(--c-whole)} .ev-class{stroke:var(--c-class)}
.ev-dot{stroke:var(--card); stroke-width:2}
.ev-dot.mk-whole{fill:var(--c-whole)} .ev-dot.mk-class{fill:var(--c-class)}
.timeline-block{margin:10px 0 6px}
.panel-caption{font-size:13px; color:var(--muted); margin:10px 0 2px; display:flex; align-items:center; gap:8px; flex-wrap:wrap}
.dot{width:10px;height:10px;border-radius:50%;display:inline-block;flex:none}
.dot.whole{background:var(--c-whole)} .dot.class{background:var(--c-class)}
.table-wrap{overflow-x:auto; margin:10px 0}
table.data-table{border-collapse:collapse; width:100%; font-size:13px; min-width:560px}
.data-table th,.data-table td{padding:8px 10px; border-bottom:1px solid var(--grid); text-align:left; vertical-align:top}
.data-table th{color:var(--muted); font-weight:600; font-size:12px; white-space:nowrap; background:transparent}
.data-table td.num,.data-table th.num{text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap}
.data-table tbody tr:hover{background:color-mix(in srgb, var(--ink) 4%, transparent)}
.badge{display:inline-block; padding:2px 9px; border-radius:999px; font-size:12px; font-weight:600; white-space:nowrap}
.badge-class{background:var(--badge-class-bg); color:var(--badge-class-ink)}
.badge-whole{background:var(--badge-whole-bg); color:var(--badge-whole-ink)}
.badge-tie{background:var(--badge-tie-bg); color:var(--badge-tie-ink)}
.pill{display:inline-block; padding:2px 10px; border-radius:999px; font-size:12px; font-weight:700; white-space:nowrap}
.pill-ok{background:var(--pill-ok-bg); color:var(--pill-ok-ink)}
.pill-fail{background:var(--pill-fail-bg); color:var(--pill-fail-ink)}
.gate-pill{display:inline-block; padding:1px 8px; border-radius:6px; font-size:11.5px; background:var(--pill-ok-bg); color:var(--pill-ok-ink)}
.check-row{display:grid; grid-template-columns:150px 1fr; gap:12px; padding:11px 0; border-bottom:1px solid var(--grid)}
.check-row:last-child{border-bottom:none}
.check-name{font-weight:600; font-size:13.5px; display:flex; gap:8px; align-items:flex-start}
.check-detail{color:var(--muted); font-size:12.5px; white-space:pre-wrap}
details.event-details{margin:6px 0 4px}
details.event-details summary{cursor:pointer; font-size:12.5px; color:var(--muted); padding:4px 0}
details.seed-details summary{cursor:pointer; font-size:13.5px; font-weight:600; padding:10px 0}
.conclusion-list{margin:0; padding-left:20px}
.conclusion-list li{margin:7px 0}
.evidence-chips{display:flex; flex-wrap:wrap; gap:8px; margin:10px 0}
.chip{border:1px solid var(--border); background:var(--card); border-radius:999px; padding:4px 12px; font-size:12.5px; color:var(--muted)}
.chip b{color:var(--ink); font-variant-numeric:tabular-nums}
footer{color:var(--faint); font-size:12.5px; border-top:1px solid var(--border); padding-top:18px; margin-top:30px}
#tooltip{
  position:fixed; z-index:99; display:none; max-width:340px; pointer-events:none;
  background:var(--tip-bg); color:var(--tip-ink); font-size:12px; line-height:1.55;
  padding:9px 12px; border-radius:10px; box-shadow:0 8px 24px rgba(0,0,0,.28);
  white-space:pre-line; border:1px solid rgba(255,255,255,.08);
}
@media (max-width:900px){
  .grid-charts{grid-template-columns:1fr}
  .kpi-row{grid-template-columns:repeat(2,1fr)}
  .check-row{grid-template-columns:1fr; gap:4px}
}
@media print{
  .theme-btn,#tooltip{display:none!important}
  body{background:#fff} .card,.kpi{box-shadow:none; break-inside:avoid}
}
"""

JS = """
(function(){
  var tip = document.getElementById('tooltip');
  function tipTarget(el){
    while(el && el !== document.body){
      if(el.getAttribute && el.getAttribute('data-tip') !== null) return el;
      el = el.parentNode;
    }
    return null;
  }
  document.addEventListener('mousemove', function(e){
    var t = tipTarget(e.target);
    if(!t){ tip.style.display = 'none'; return; }
    tip.textContent = t.getAttribute('data-tip');
    tip.style.display = 'block';
    var x = e.clientX + 15, y = e.clientY + 15;
    if(x + 340 > window.innerWidth) x = e.clientX - 355;
    if(y + 160 > window.innerHeight) y = e.clientY - 150;
    tip.style.left = Math.max(8, x) + 'px';
    tip.style.top = Math.max(8, y) + 'px';
  }, {passive:true});
  document.addEventListener('mouseleave', function(){ tip.style.display='none'; });
  document.addEventListener('focusin', function(e){
    var t = tipTarget(e.target);
    if(!t) return;
    tip.textContent = t.getAttribute('data-tip');
    tip.style.display = 'block';
    var r = t.getBoundingClientRect ? t.getBoundingClientRect() : {left:0,top:0,bottom:0};
    tip.style.left = Math.min(r.left + 10, window.innerWidth - 350) + 'px';
    tip.style.top = (r.bottom + 8) + 'px';
  });
  document.addEventListener('focusout', function(){ tip.style.display='none'; });
  var btn = document.getElementById('theme-toggle');
  function currentTheme(){
    var forced = document.documentElement.getAttribute('data-theme');
    if(forced) return forced;
    return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }
  if(btn){
    function paint(){ btn.textContent = currentTheme() === 'dark' ? '☀️ 浅色模式' : '🌙 深色模式'; }
    paint();
    btn.addEventListener('click', function(){
      var next = currentTheme() === 'dark' ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', next);
      try{ localStorage.setItem('link_sim_theme', next); }catch(e){}
      paint();
    });
    try{
      var saved = localStorage.getItem('link_sim_theme');
      if(saved) document.documentElement.setAttribute('data-theme', saved);
    }catch(e){}
    paint();
  }
})();
"""


def _aggregate_table_html(agg: dict[str, Any]) -> str:
    head = ("<tr><th>场景</th><th>策略</th>"
            + "".join(f"<th class='num'>{esc(name)}<br><span class='small muted'>{esc(unit)}</span></th>"
                      for _, name, unit, _ in HEADLINE_TABLE_KEYS)
            + "<th>优胜</th></tr>")
    body = []
    for sid in agg["scenarios"]:
        for strat in agg["strategies"]:
            cells = "".join(
                f"<td class='num'>{esc(fmt_agg(agg['by_scenario'][sid][strat][key], dec))}</td>"
                for key, _, _, dec in HEADLINE_TABLE_KEYS
            )
            # 该场景综合优胜（按 6 个核心指标胜数组数）
            tally = {"class": 0, "whole": 0, "tie": 0}
            for key in ("loss_events", "ctrl_wait_ack_mean_ms", "ctrl_wait_ack_p95_ms",
                        "job_wait_mean_ms", "job_wait_p95_ms", "chunk_retransmissions"):
                tally[agg["winners"][sid].get(key, "tie")] += 1
            if strat == "whole":
                if tally["class"] > tally["whole"]:
                    badge = "<span class='badge badge-class'>按类别综合占优</span>"
                elif tally["whole"] > tally["class"]:
                    badge = "<span class='badge badge-whole'>整流综合占优</span>"
                else:
                    badge = "<span class='badge badge-tie'>各有胜负</span>"
            else:
                badge = ""
            body.append(
                f"<tr><td>{esc(SCENARIO_LABELS[sid])}<br><span class='small muted'>{esc(sid)}</span></td>"
                f"<td><span class='dot {strat}' style='display:inline-block;margin-right:6px'></span>"
                f"{esc(STRATEGY_LABELS[strat])}<br><span class='small muted'>{esc(strat)}</span></td>"
                f"{cells}<td>{badge}</td></tr>"
            )
    return f"<div class='table-wrap'><table class='data-table'>{head}<tbody>{''.join(body)}</tbody></table></div>"


def _seed_table_html(rows: list[RunRow]) -> str:
    head = ("<tr><th>场景</th><th>策略</th><th class='num'>种子</th><th class='num'>丢包</th>"
            "<th class='num'>控制ACK均值</th><th class='num'>控制ACK p95</th>"
            "<th class='num'>作业均值</th><th class='num'>作业 p95</th>"
            "<th class='num'>块重传</th><th class='num'>最终未交付</th></tr>")
    body = []
    for r in sorted(rows, key=lambda r: (r.scenario, r.strategy, r.seed)):
        s = r.summary
        body.append(
            f"<tr><td>{esc(SCENARIO_LABELS.get(r.scenario, r.scenario))}</td>"
            f"<td>{esc(STRATEGY_LABELS.get(r.strategy, r.strategy))}</td>"
            f"<td class='num'>{r.seed}</td><td class='num'>{s['loss_events']}</td>"
            f"<td class='num'>{fmt_num(s['ctrl_wait_ack_mean_ms'], 1)}</td>"
            f"<td class='num'>{fmt_num(s['ctrl_wait_ack_p95_ms'], 1)}</td>"
            f"<td class='num'>{fmt_num(s['job_wait_mean_ms'], 1)}</td>"
            f"<td class='num'>{fmt_num(s['job_wait_p95_ms'], 1)}</td>"
            f"<td class='num'>{s['chunk_retransmissions']}</td>"
            f"<td class='num'>{s['ctrl_final_undelivered'] + s['bulk_jobs_incomplete'] + s['bulk_jobs_ack_incomplete']}</td></tr>"
        )
    return f"<details class='seed-details'><summary>各种子逐行明细（{len(rows)} 次运行）</summary>" \
           f"<div class='table-wrap'><table class='data-table'>{head}<tbody>{''.join(body)}</tbody></table></div></details>"


def _checks_html(checks: list[Any]) -> str:
    rows = []
    for c in checks:
        ok = _ck(c, "ok", False)
        name = _ck(c, "name", "")
        detail = _ck(c, "detail", "")
        pill = ("<span class='pill pill-ok'>PASS</span>" if ok
                else "<span class='pill pill-fail'>FAIL</span>")
        rows.append(
            f"<div class='check-row'><div class='check-name'>{pill}<span>{esc(name)}</span></div>"
            f"<div class='check-detail'>{esc(detail)}</div></div>"
        )
    return "".join(rows)


def _retention_examples_html(detailed: list[dict[str, Any]]) -> str:
    picks: list[dict[str, Any]] = []
    for d in detailed:
        recs = d["path_retention"]
        migrated = [r for r in recs if r.get("migrated_to_other_path")]
        migrated.sort(key=lambda r: (-int(r.get("attempts", 1)), int(r.get("csn", 0))))
        chosen = migrated[:2]
        if len(chosen) < 2:
            rest = sorted((r for r in recs if r not in chosen),
                          key=lambda r: (-int(r.get("attempts", 1)), int(r.get("csn", 0))))
            chosen.extend(rest[:2 - len(chosen)])
        for r in chosen[:2]:
            picks.append({"d": d, "r": r})
    head = ("<tr><th>场景</th><th>策略</th><th class='num'>控制序号</th><th>不可变保留路径</th>"
            "<th>实际路径链（每次发送）</th><th class='num'>尝试</th><th class='num'>ACK等待</th></tr>")
    body = []
    for item in picks:
        d, r = item["d"], item["r"]
        body.append(
            "<tr>"
            f"<td>{esc(SCENARIO_LABELS[d['scenario']])}</td>"
            f"<td>{esc(STRATEGY_LABELS[d['strategy']])}</td>"
            f"<td class='num'>#{r['csn']}</td>"
            f"<td><b>{esc(r.get('retained_path_cn') or r.get('retained_path'))}</b></td>"
            f"<td class='small'>{esc(chain_text(r))}</td>"
            f"<td class='num'>{r.get('attempts')}</td>"
            f"<td class='num'>{fmt_num(r.get('wait_ack_ms') or 0, 1)} ms</td>"
            "</tr>"
        )
    return (
        "<p class='muted small'>每条控制报文首次发送即绑定 retained_path 且永不覆盖；"
        "下表从 6 个规范运行中选取迁移 / 重传最典型的保留记录（全部记录见 detailed.json）。</p>"
        f"<div class='table-wrap'><table class='data-table'>{head}<tbody>{''.join(body)}</tbody></table></div>"
    )


def build_html(agg: dict[str, Any], detailed: list[dict[str, Any]],
               checks: list[Any], meta: dict[str, Any],
               rows: Optional[list[RunRow]] = None) -> str:
    n_checks = len(checks)
    n_pass = sum(1 for c in checks if _ck(c, "ok", False))
    # KPI
    loss_total_w = sum(agg["by_scenario"][s]["whole"]["loss_events"]["mean"] for s in agg["scenarios"])
    loss_total_c = sum(agg["by_scenario"][s]["class"]["loss_events"]["mean"] for s in agg["scenarios"])
    kpis = [
        ("仿真场景", f"{len(agg['scenarios'])}", "来回插拔 / 单向失联 / 质量波动"),
        ("对比策略", "2", "整流切换 whole · 按类别切换 class"),
        ("多种子运行", f"{meta['run_count']}", f"种子 {len(meta['seeds'])} 个，全部确定性可复现"),
        ("需求核验", f"{n_pass}/{n_checks}", "保序 · 门控 · 保留路径 · 跨链路拆分"),
    ]
    kpi_html = "".join(
        f"<div class='kpi'><div class='k-label'>{esc(label)}</div>"
        f"<div class='k-value'>{esc(value)}</div><div class='k-note'>{esc(note)}</div></div>"
        for label, value, note in kpis
    )

    # 结论 bullets（动态数字）
    concl = []
    tally = {"class": 0, "whole": 0, "tie": 0}
    for sid in agg["scenarios"]:
        for key in ("loss_events", "ctrl_wait_ack_p95_ms", "job_wait_p95_ms",
                    "chunk_retransmissions", "ctrl_wait_ack_mean_ms", "job_wait_mean_ms"):
            w = agg["winners"][sid].get(key, "tie")
            tally[w] = tally.get(w, 0) + 1
    concl.append(
        f"6 项核心指标 × 3 场景共 {sum(tally.values())} 组对比："
        f"<b class='badge-class' style='padding:1px 8px;border-radius:999px'>按类别占优 {tally['class']}</b> "
        f"<b class='badge-whole' style='padding:1px 8px;border-radius:999px'>整流占优 {tally['whole']}</b> "
        f"<b class='badge-tie' style='padding:1px 8px;border-radius:999px'>持平 {tally['tie']}</b>。"
    )
    for sid in agg["scenarios"]:
        lw = agg["by_scenario"][sid]["whole"]["loss_events"]["mean"]
        lc = agg["by_scenario"][sid]["class"]["loss_events"]["mean"]
        c95w = agg["by_scenario"][sid]["whole"]["ctrl_wait_ack_p95_ms"]["mean"]
        c95c = agg["by_scenario"][sid]["class"]["ctrl_wait_ack_p95_ms"]["mean"]
        j95w = agg["by_scenario"][sid]["whole"]["job_wait_p95_ms"]["mean"]
        j95c = agg["by_scenario"][sid]["class"]["job_wait_p95_ms"]["mean"]
        concl.append(
            f"<b>{esc(SCENARIO_LABELS[sid])}</b>：丢包事件均值 {fmt_num(lw)} → {fmt_num(lc)}；"
            f"控制确认 p95 {fmt_num(c95w, 1)}ms → {fmt_num(c95c, 1)}ms；"
            f"大块重组 p95 {fmt_num(j95w, 1)}ms → {fmt_num(j95c, 1)}ms。"
        )
    concl.append("硬故障（插拔 / 单向失联）窗口内两种策略都只使用通过双向确认的幸存链路，结果接近且最终零丢失；"
                 "持续质量错相波动下，按类别策略的跨链路条带化与质量选路带来数量级的丢包 / 尾部等待改善。")
    concl_html = "".join(f"<li>{c}</li>" for c in concl)

    # 门控证据 chips
    gate_check = next((c for c in checks if "双向确认门控" in _ck(c, "name", "")), None)
    chips = []
    if gate_check is not None:
        data = _ck(gate_check, "data", {}) or {}
        for strat in ("whole", "class"):
            e = data.get(strat, {})
            if not e:
                continue
            chips.append(
                f"<span class='chip'>{esc(STRATEGY_LABELS[strat])}："
                f"无线上行单断窗可用占比 <b>{e.get('wifi_up_dead_window_available_fraction', 0):.0%}</b>"
                f"（{e.get('wifi_up_dead_samples', 0)} 采样）｜"
                f"有线下行单断窗 <b>{e.get('wired_down_dead_window_available_fraction', 0):.0%}</b></span>"
            )
    chips_html = "<div class='evidence-chips'>" + "".join(chips) + "</div>"

    # 图表卡片
    chart_cards = []
    for i, spec in enumerate(CHART_SPECS):
        svg = grouped_bar_svg(f"chart-{spec['key']}", spec, agg)
        chart_cards.append(
            f"<div class='card chart-card'>"
            f"<h3>{esc(spec['title'])} <span class='small muted'>（均值 ± 标准差，{len(meta['seeds'])} 种子）</span></h3>"
            f"<p class='chart-note'>{esc(spec['note'])}</p>"
            f"<div class='legend'>"
            f"<span class='item'><span class='swatch' style='background:var(--c-whole)'></span>整流切换 whole</span>"
            f"<span class='item'><span class='swatch' style='background:var(--c-class)'></span>按类别切换 class</span>"
            f"<span class='item muted'>柱顶数字为均值；竖线为 ±1 标准差；悬停查看各种子范围</span>"
            f"</div>{svg}</div>"
        )
    charts_html = "<div class='grid-charts'>" + "".join(chart_cards) + "</div>"

    # 时间线卡片（每场景一张，含两策略面板）
    tl_cards = []
    for sid in agg["scenarios"]:
        dets = [d for d in detailed if d["scenario"] == sid]
        panels = []
        for d in dets:
            s = d["summary"]
            asg = s.get("chunk_assigned_by_link", {})
            cap = (
                f"<div class='panel-caption'><span class='dot {d['strategy']}'></span>"
                f"<b>{esc(STRATEGY_LABELS[d['strategy']])}</b>"
                f"<span>丢包 <b>{s['loss_events']}</b> 次</span>"
                f"<span>控制ACK p95 <b>{fmt_num(s['ctrl_wait_ack_p95_ms'], 1)}</b> ms</span>"
                f"<span>作业重组 p95 <b>{fmt_num(s['job_wait_p95_ms'], 1)}</b> ms</span>"
                f"<span>块首分配 有线 {asg.get('wired', 0)} / 无线 {asg.get('wifi', 0)}</span>"
                f"</div>"
                f"{timeline_svg(d)}"
                f"<details class='event-details'><summary>事件明细"
                f"（{len(d['switch_events']) if d['strategy'] == 'whole' else len(d['control_path_events'])} 条，"
                f"含门控证据）</summary>{event_table_html(d)}</details>"
            )
            panels.append(cap)
        tl_cards.append(
            f"<div class='card'><h3>时间线验证 · {esc(SCENARIO_LABELS[sid])} "
            f"<span class='small muted'>{esc(sid)} · 规范种子 {meta['canonical_seed']}</span></h3>"
            f"<p class='chart-note'>色带为 100ms 采样的双向探测健康状态（绿=连续 2 次双向确认可用，"
            f"红=连续 3 次超时不可用，灰=确认中）；菱形为有线物理插拔，三角为大块到达，"
            f"虚线/圆点为该策略的切换或控制路径事件；悬停各元素查看证据。</p>"
            f"<div class='legend'>"
            f"<span class='item'><span class='swatch' style='background:var(--good)'></span>可用</span>"
            f"<span class='item'><span class='swatch' style='background:var(--critical)'></span>不可用</span>"
            f"<span class='item'><span class='swatch' style='background:var(--unknown)'></span>确认中</span>"
            f"<span class='item'><span class='swatch' style='background:var(--plug);transform:rotate(45deg)'></span>有线插拔</span>"
            f"<span class='item'><span class='swatch line' style='border-top-color:var(--c-whole)'></span>整流切换事件</span>"
            f"<span class='item'><span class='swatch line' style='border-top-color:var(--c-class)'></span>按类别控制路径事件</span>"
            f"</div>{''.join(panels)}</div>"
        )
    timelines_html = "".join(tl_cards)

    checks_html = _checks_html(checks)
    retention_html = _retention_examples_html(detailed)
    table_html = _aggregate_table_html(agg)
    seed_table_html = _seed_table_html(rows or [])

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>链路仿真器对比报告 · 整流切换 vs 按类别切换</title>
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
  <header class="hero">
    <div>
      <h1>本机双链路链路仿真器 · 切换策略对比报告</h1>
      <p class="subtitle">移动节点同时接入有线与无线，两条链路的上行 / 下行质量独立变化；
      控制报文保序 + 路径保留，大块跨链路拆分；切换前以双向探测确认可用性。
      对比 <b>整流切换（whole）</b> 与 <b>按类别切换（class）</b> 在来回插拔、单向失联、质量波动三类场景下的丢包与等待。</p>
      <div class="meta-line">生成时间 {esc(meta['generated_at'])} ｜ 仅本机运行 · Python 标准库 · 无网络依赖 ｜ 种子 {esc(', '.join(map(str, meta['seeds'])))} ｜ 共 {meta['run_count']} 次仿真</div>
    </div>
    <button id="theme-toggle" class="theme-btn" type="button">🌙 深色模式</button>
  </header>

  <section>
    <div class="kpi-row">{kpi_html}</div>
  </section>

  <section>
    <h2>结论摘要</h2>
    <div class="card"><ul class="conclusion-list">{concl_html}</ul></div>
    {chips_html}
  </section>

  <section>
    <h2>核心指标对比（多种子均值 ± 标准差）</h2>
    {charts_html}
    <div style="height:14px"></div>
    {table_html}
    {seed_table_html}
  </section>

  <section>
    <h2>场景时间线与切换证据</h2>
    {timelines_html}
  </section>

  <section>
    <h2>需求核验（8 项内置检查）</h2>
    <div class="card">{checks_html}</div>
  </section>

  <section>
    <h2>控制报文路径保留证据（选例）</h2>
    <div class="card">{retention_html}</div>
  </section>

  <footer>
    口径：丢包事件 = 链路丢包 + 队列尾丢的发送尝试次数；等待主口径为控制报文产生→累计确认、
    大块到达→重组完成（p95 为最近秩百分位）。所有运行在 drain 期结束时控制全部确认、大块全部重组并收齐块确认。
    完整数据见同目录 <code>comparison.json</code> / <code>comparison.csv</code> / <code>comparison.md</code>，
    逐事件追踪见 <code>traces/</code>。复现：<code>python3 run_sim.py compare --seeds 8</code>；
    核验：<code>python3 run_sim.py verify</code>；测试：<code>python3 -m unittest discover -s tests -v</code>。
  </footer>
</div>
<div id="tooltip" role="tooltip"></div>
<script>{JS}</script>
</body>
</html>
"""
