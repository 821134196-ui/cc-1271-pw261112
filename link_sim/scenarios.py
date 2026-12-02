"""验证场景脚本。

每个场景为两条链路（有线/无线）的两个方向（上行/下行）分别给出
独立的质量变化时间线 ``[(生效时刻 ms, Quality), ...]``，以及：

- 有线物理插拔事件 ``plug_events``（拔出时有线上下行同时中断）；
- 周期性控制报文与大块传输任务；
- 探测 / ARQ / 队列等仿真参数。

场景设计对应题目要求的两类验证：
- ``plug_unplug``   来回插拔：有线反复插拔，无线质量另有起伏；
- ``one_way_outage`` 单向失联：不动物理连接，只让某一方向单独中断，
  用来检验“双向确认”能否识破单通链路；
- ``quality_waves`` 质量波动：四条时间线相位不同，检验跨链路拆分与
  两种切换策略在连续质量变化下的丢包 / 等待差异。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .model import (
    ALL_LINKS,
    Direction,
    LinkId,
    Quality,
    QualityState as QS,
    q,
)


@dataclass(frozen=True)
class BulkJobSpec:
    at_ms: int
    size_bytes: int
    chunk_bytes: int = 8192
    inject_per_tick: int = 6   # 每个 10ms 扫描周期最多注入的新块数（发送节奏）


@dataclass
class Scenario:
    id: str
    name: str
    description: str
    duration_ms: int
    drain_ms: int = 9000
    # 控制报文
    control_interval_ms: int = 100
    control_size_bytes: int = 96
    control_first_ms: int = 100
    # 探测与可用性判定
    probe_interval_ms: int = 50
    probe_timeout_ms: int = 100
    confirm_streak: int = 2       # 连续多少次双向成功才判定可用
    fail_streak: int = 3           # 连续多少次探测超时才判定不可用
    # 可靠传输
    rto_initial_ms: float = 150.0
    rto_max_ms: float = 1000.0
    rto_backoff: float = 1.8
    sweep_ms: int = 10
    # 队列（每链路每方向一个 FIFO）
    queue_max_bytes: int = 262_144   # 256 KiB
    # 随机种子
    seed: int = 20261202
    # 链路质量时间线：link -> direction -> [(at_ms, Quality), ...]
    quality: dict[LinkId, dict[Direction, list[tuple[int, Quality]]]] = field(default_factory=dict)
    # 有线插拔：(t_ms, plugged: bool)
    plug_events: list[tuple[int, bool]] = field(default_factory=list)
    bulk_jobs: list[BulkJobSpec] = field(default_factory=list)

    def quality_at(self, link: LinkId, direction: Direction, t_ms: float) -> Quality:
        """取某链路某方向在 t 时刻的质量（最近一个已生效的变更点）。"""
        tl = self.quality.get(link, {}).get(direction)
        if not tl:
            return q()
        current = tl[0][1]
        for at, quality in tl:
            if at <= t_ms:
                current = quality
            else:
                break
        return current

    def wired_plugged_at(self, t_ms: float) -> bool:
        """有线在 t 时刻是否物理插入（无事件时默认插入）。"""
        plugged = True
        for at, is_plugged in self.plug_events:
            if at <= t_ms:
                plugged = is_plugged
            else:
                break
        return plugged

    def horizon_ms(self) -> float:
        return float(self.duration_ms + self.drain_ms)

    def config_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "duration_ms": self.duration_ms,
            "drain_ms": self.drain_ms,
            "control_interval_ms": self.control_interval_ms,
            "control_size_bytes": self.control_size_bytes,
            "probe_interval_ms": self.probe_interval_ms,
            "probe_timeout_ms": self.probe_timeout_ms,
            "confirm_streak": self.confirm_streak,
            "fail_streak": self.fail_streak,
            "rto_initial_ms": self.rto_initial_ms,
            "rto_max_ms": self.rto_max_ms,
            "queue_max_bytes": self.queue_max_bytes,
            "seed": self.seed,
            "plug_events": self.plug_events,
            "bulk_jobs": [
                {"at_ms": j.at_ms, "size_bytes": j.size_bytes, "chunk_bytes": j.chunk_bytes}
                for j in self.bulk_jobs
            ],
            "quality": {
                link.value: {
                    d.value: [{"at_ms": at, **quality.as_dict()} for at, quality in tl]
                    for d, tl in dirs.items()
                }
                for link, dirs in self.quality.items()
            },
        }


def _empty_quality_map() -> dict[LinkId, dict[Direction, list[tuple[int, Quality]]]]:
    return {
        LinkId.WIRED: {Direction.UP: [], Direction.DOWN: []},
        LinkId.WIFI: {Direction.UP: [], Direction.DOWN: []},
    }


# 常用质量档 ----------------------------------------------------------------

W_GOOD_UP = q(QS.UP, loss=0.001, bandwidth_mbps=100.0, delay_ms=1.5)
W_GOOD_DOWN = q(QS.UP, loss=0.0008, bandwidth_mbps=100.0, delay_ms=1.2)
WIFI_GOOD_UP = q(QS.UP, loss=0.004, bandwidth_mbps=62.0, delay_ms=6.0)
WIFI_GOOD_DOWN = q(QS.UP, loss=0.002, bandwidth_mbps=84.0, delay_ms=4.0)
WIFI_DEGRADED_UP = q(QS.DEGRADED, loss=0.06, bandwidth_mbps=26.0, delay_ms=18.0)
WIFI_DEGRADED_DOWN = q(QS.DEGRADED, loss=0.04, bandwidth_mbps=42.0, delay_ms=10.0)
WIFI_MILD_UP = q(QS.DEGRADED, loss=0.028, bandwidth_mbps=34.0, delay_ms=12.0)
WIFI_RECOVER_UP = q(QS.UP, loss=0.006, bandwidth_mbps=56.0, delay_ms=7.0)
DIR_DEAD = q(QS.DOWN, loss=1.0, bandwidth_mbps=100.0, delay_ms=2.0)
WIFI_UP_DEAD = q(QS.DOWN, loss=1.0, bandwidth_mbps=62.0, delay_ms=6.0)
W_WAVE_BAD_UP = q(QS.DEGRADED, loss=0.09, bandwidth_mbps=18.0, delay_ms=22.0)
W_WAVE_BAD_DOWN = q(QS.DEGRADED, loss=0.07, bandwidth_mbps=22.0, delay_ms=16.0)
WIFI_WAVE_BAD_UP = q(QS.DEGRADED, loss=0.08, bandwidth_mbps=20.0, delay_ms=20.0)
WIFI_WAVE_BAD_DOWN = q(QS.DEGRADED, loss=0.05, bandwidth_mbps=30.0, delay_ms=12.0)


def plug_unplug_scenario() -> Scenario:
    """来回插拔：有线在 6/13/20/27/34/40 秒反复拔出插入。

    无线质量在 15–22s、30–36s 有两段独立起伏（上下行变化不同步）。
    三个 3MB 大块分别横跨第 1、2、3 次拔线时刻，用于观察跨链路拆分
    与整链路切换在中断瞬间的丢包 / 等待差异。
    """
    qm = _empty_quality_map()
    qm[LinkId.WIRED][Direction.UP] = [(0, W_GOOD_UP)]
    qm[LinkId.WIRED][Direction.DOWN] = [(0, W_GOOD_DOWN)]
    qm[LinkId.WIFI][Direction.UP] = [
        (0, WIFI_GOOD_UP),
        (15_000, WIFI_DEGRADED_UP),
        (22_000, WIFI_RECOVER_UP),
        (30_000, WIFI_MILD_UP),
        (36_000, WIFI_GOOD_UP),
    ]
    qm[LinkId.WIFI][Direction.DOWN] = [
        (0, WIFI_GOOD_DOWN),
        (18_000, WIFI_DEGRADED_DOWN),
        (24_000, WIFI_GOOD_DOWN),
        (31_000, q(QS.DEGRADED, loss=0.03, bandwidth_mbps=46.0, delay_ms=9.0)),
        (37_000, WIFI_GOOD_DOWN),
    ]
    return Scenario(
        id="plug_unplug",
        name="来回插拔",
        description="有线反复插拔 3 个循环；无线上下行质量各自起伏；大块横跨拔线时刻。",
        duration_ms=42_000,
        drain_ms=9_000,
        quality=qm,
        plug_events=[
            (6_000, False), (13_000, True),
            (20_000, False), (27_000, True),
            (34_000, False), (40_000, True),
        ],
        bulk_jobs=[
            BulkJobSpec(at_ms=1_000, size_bytes=2_000_000),
            BulkJobSpec(at_ms=5_600, size_bytes=6_000_000),   # 横跨 6s 拔出
            BulkJobSpec(at_ms=19_600, size_bytes=6_000_000),  # 横跨 20s 拔出 + 无线劣化
            BulkJobSpec(at_ms=33_600, size_bytes=6_000_000),  # 横跨 34s 拔出
        ],
    )


def one_way_outage_scenario() -> Scenario:
    """单向失联：物理连接始终保持，仅方向级故障。

    - 10–24s：无线**上行**单独中断（下行正常）——单通的无线；
    - 30–44s：有线**下行**单独中断（上行正常）——单通的有线。
    双向探测必须两次都走通才能判定链路可用，因此这两条“看起来还通”
    的链路在故障窗口内都不会被选为切换目标。
    """
    qm = _empty_quality_map()
    qm[LinkId.WIRED][Direction.UP] = [(0, W_GOOD_UP)]
    qm[LinkId.WIRED][Direction.DOWN] = [
        (0, W_GOOD_DOWN),
        (30_000, DIR_DEAD),
        (44_000, W_GOOD_DOWN),
    ]
    qm[LinkId.WIFI][Direction.UP] = [
        (0, WIFI_GOOD_UP),
        (10_000, WIFI_UP_DEAD),
        (24_000, WIFI_GOOD_UP),
    ]
    qm[LinkId.WIFI][Direction.DOWN] = [(0, WIFI_GOOD_DOWN)]
    return Scenario(
        id="one_way_outage",
        name="单向失联",
        description="无线上行单断(10-24s)、有线下行单断(30-44s)，验证双向确认门控。",
        duration_ms=46_000,
        drain_ms=10_000,
        quality=qm,
        plug_events=[],
        bulk_jobs=[
            BulkJobSpec(at_ms=2_000, size_bytes=3_000_000),
            BulkJobSpec(at_ms=16_500, size_bytes=5_000_000),  # 无线上行单断窗口
            BulkJobSpec(at_ms=28_500, size_bytes=8_000_000),  # 横跨有线下行单断 30s
        ],
    )


def quality_waves_scenario() -> Scenario:
    """质量波动：两条链路四个方向以不同相位在好/差之间波动。

    没有硬插拔，链路始终“物理在线”，但质量持续变化。整链路切换只能
    钉住一条链路、在质量恶化且探测失败时整体迁移；按类别切换则让大块
    按实时有效容量在两条链路上条带化，并让控制流保持在已确认的好路径。
    """
    qm = _empty_quality_map()
    # 有线上行：0-8 好，8-16 差，16-26 好，26-34 差，34-44 好
    qm[LinkId.WIRED][Direction.UP] = [
        (0, W_GOOD_UP),
        (8_000, W_WAVE_BAD_UP),
        (16_000, W_GOOD_UP),
        (26_000, W_WAVE_BAD_UP),
        (34_000, W_GOOD_UP),
    ]
    # 有线下行：相位错开 2s，幅度略小
    qm[LinkId.WIRED][Direction.DOWN] = [
        (0, W_GOOD_DOWN),
        (10_000, W_WAVE_BAD_DOWN),
        (18_000, W_GOOD_DOWN),
        (28_000, W_WAVE_BAD_DOWN),
        (36_000, W_GOOD_DOWN),
    ]
    # 无线上行：与有线上行近似反相
    qm[LinkId.WIFI][Direction.UP] = [
        (0, WIFI_WAVE_BAD_UP),
        (6_000, WIFI_GOOD_UP),
        (16_000, WIFI_WAVE_BAD_UP),
        (24_000, WIFI_GOOD_UP),
        (34_000, WIFI_WAVE_BAD_UP),
        (42_000, WIFI_GOOD_UP),
    ]
    # 无线下行：又一组相位
    qm[LinkId.WIFI][Direction.DOWN] = [
        (0, WIFI_GOOD_DOWN),
        (12_000, WIFI_WAVE_BAD_DOWN),
        (20_000, WIFI_GOOD_DOWN),
        (30_000, WIFI_WAVE_BAD_DOWN),
        (38_000, WIFI_GOOD_DOWN),
    ]
    return Scenario(
        id="quality_waves",
        name="质量波动",
        description="四方向质量相位错落地持续波动，比较整链路切换与按类别拆分切换。",
        duration_ms=44_000,
        drain_ms=8_000,
        quality=qm,
        plug_events=[],
        bulk_jobs=[
            BulkJobSpec(at_ms=1_500, size_bytes=2_500_000),
            BulkJobSpec(at_ms=9_000, size_bytes=8_000_000),   # 横跨有线第一个差质量窗口
            BulkJobSpec(at_ms=24_500, size_bytes=8_000_000),  # 横跨有线第二个差质量窗口
            BulkJobSpec(at_ms=35_500, size_bytes=5_000_000),   # 相位反转，无线变差
        ],
    )


SCENARIO_FACTORIES = {
    "plug_unplug": plug_unplug_scenario,
    "one_way_outage": one_way_outage_scenario,
    "quality_waves": quality_waves_scenario,
}


def get_scenario(scenario_id: str) -> Scenario:
    if scenario_id not in SCENARIO_FACTORIES:
        raise KeyError(f"未知场景 {scenario_id!r}，可选：{sorted(SCENARIO_FACTORIES)}")
    return SCENARIO_FACTORIES[scenario_id]()


def all_scenarios() -> list[Scenario]:
    return [factory() for factory in SCENARIO_FACTORIES.values()]


def fast_scenario(kind: str = "plug_unplug", seed: int = 7) -> Scenario:
    """测试用短场景：压缩时间线与流量，但保留全部机制。"""
    base = get_scenario(kind)
    sc = Scenario(
        id=f"fast_{kind}",
        name=f"快速测试-{base.name}",
        description="单元测试用压缩场景",
        duration_ms=6_000,
        drain_ms=2_500,
        control_interval_ms=100,
        control_first_ms=100,
        probe_interval_ms=40,
        probe_timeout_ms=80,
        confirm_streak=2,
        fail_streak=2,
        rto_initial_ms=80,
        rto_max_ms=400,
        rto_backoff=1.6,
        sweep_ms=10,
        queue_max_bytes=65_536,
        seed=seed,
        quality=_empty_quality_map(),
        plug_events=[],
        bulk_jobs=[BulkJobSpec(at_ms=500, size_bytes=200_000, chunk_bytes=4096, inject_per_tick=8)],
    )
    qm = sc.quality
    if kind == "plug_unplug":
        qm[LinkId.WIRED][Direction.UP] = [(0, W_GOOD_UP), (2_000, q(QS.DOWN, 1.0, 100, 1.5)), (4_000, W_GOOD_UP)]
        qm[LinkId.WIRED][Direction.DOWN] = [(0, W_GOOD_DOWN), (2_000, q(QS.DOWN, 1.0, 100, 1.2)), (4_000, W_GOOD_DOWN)]
        qm[LinkId.WIFI][Direction.UP] = [(0, WIFI_GOOD_UP)]
        qm[LinkId.WIFI][Direction.DOWN] = [(0, WIFI_GOOD_DOWN)]
        sc.plug_events = [(2_000, False), (4_000, True)]
    elif kind == "one_way_outage":
        qm[LinkId.WIRED][Direction.UP] = [(0, W_GOOD_UP)]
        qm[LinkId.WIRED][Direction.DOWN] = [(0, W_GOOD_DOWN), (2_000, DIR_DEAD), (5_000, W_GOOD_DOWN)]
        qm[LinkId.WIFI][Direction.UP] = [(0, WIFI_GOOD_UP), (1_000, WIFI_UP_DEAD), (3_500, WIFI_GOOD_UP)]
        qm[LinkId.WIFI][Direction.DOWN] = [(0, WIFI_GOOD_DOWN)]
    else:
        qm[LinkId.WIRED][Direction.UP] = [(0, W_GOOD_UP), (2_000, W_WAVE_BAD_UP), (4_000, W_GOOD_UP)]
        qm[LinkId.WIRED][Direction.DOWN] = [(0, W_GOOD_DOWN)]
        qm[LinkId.WIFI][Direction.UP] = [(0, WIFI_GOOD_UP), (1_500, WIFI_WAVE_BAD_UP), (3_500, WIFI_GOOD_UP)]
        qm[LinkId.WIFI][Direction.DOWN] = [(0, WIFI_GOOD_DOWN)]
    return sc
