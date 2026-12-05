"""脚本化高峰环境。

- 真值按脚本演化：基线 -> 上升 -> 高峰 -> 下降 -> 冷却，外加一次峰后瞬时毛刺。
- 信号延迟 0~delay_max 轮、按概率丢失。
- 动作效果通过真实文件系统闭环：巡检器写 restrictions/ 下的限制文件，
  环境下一轮动力学读取它们（限流降低队列流入与负载，暂停降低负载但略降产能，
  清理删除 tmp/ 文件降低磁盘）。动作写/删可能被 FlakyFS 静默丢弃，
  即"执行了动作但没有明确结果"。
"""
from __future__ import annotations

import json
import os
import random
from collections import defaultdict

from .actions import FlakyFS
from .signals import DISK, LOAD, QUEUE, METRICS, Sample

CAPACITY = 70.0  # 队列每轮消费能力


def profile(r: int):
    """返回 (disk_base, load_base, queue_inflow)。高峰区间 [10, 28]。"""
    if r < 10:
        return 52.0, 3.0, 40.0
    if r < 15:  # 上升
        t = (r - 10) / 5.0
        return 52.0 + 15.0 * t, 3.0 + 6.5 * t, 40.0 + 100.0 * t
    if r < 28:  # 高峰平台
        return 67.0, 9.5, 140.0
    if r < 38:  # 下降
        t = (r - 28) / 10.0
        return 67.0 - 15.0 * t, 9.5 - 6.5 * t, 140.0 - 100.0 * t
    if 45 <= r < 47:  # 峰后瞬时负载毛刺（检验试探策略的误动成本）
        return 52.0, 8.6, 40.0
    return 52.0, 3.0, 40.0


class SimulatedEnvironment:
    PEAK_END = 28

    def __init__(self, root, seed=7, drop_prob=0.25, delay_max=2,
                 write_fail_prob=0.15, remove_fail_prob=0.10):
        self.root = root
        self.rng = random.Random(seed)
        self.fs = FlakyFS(self.rng, write_fail_prob, remove_fail_prob)
        self.drop_prob = drop_prob
        self.delay_max = delay_max
        self.peak_end = self.PEAK_END
        self.restrictions_dir = os.path.join(root, "restrictions")
        self.tmp_dir = os.path.join(root, "tmp")
        os.makedirs(self.restrictions_dir, exist_ok=True)
        os.makedirs(self.tmp_dir, exist_ok=True)
        self._tmp_seq = 0
        for _ in range(20):  # 应用长期积累的临时文件
            self._grow_tmp_file()
        self.queue = 0.0
        self.truth = {DISK: 52.0, LOAD: 3.0, QUEUE: 0.0}
        self._deliveries = defaultdict(list)

    # ---- 动力学：每轮先演化真值（读取上一轮的限制文件，效果延迟一轮）----
    def step(self, r: int) -> None:
        disk_base, load_base, inflow = profile(r)
        thr = self._throttle_level()
        paused = self._paused()
        inflow_eff = inflow * (1.0 - 0.7 * thr)
        cap = CAPACITY * (0.85 if paused else 1.0)
        self.queue = max(0.0, self.queue + inflow_eff - cap)
        if 10 <= r < 28:  # 高峰期应用持续产生临时文件
            self._grow_tmp_file()
            self._grow_tmp_file()
            self._grow_tmp_file()
        tmp_n = len(os.listdir(self.tmp_dir))
        disk = disk_base + 0.6 * tmp_n + self.rng.uniform(-0.8, 0.8)
        load = max(0.1, load_base - 3.0 * thr - (2.5 if paused else 0.0)
                   + self.queue / 500.0 + self.rng.uniform(-0.3, 0.3))
        self.truth = {DISK: disk, LOAD: load, QUEUE: self.queue}

    # ---- 信号发射：延迟 + 丢失 ----
    def emit(self, r: int) -> list[Sample]:
        out = self._deliveries.pop(r, [])
        for m in METRICS:
            if self.rng.random() < self.drop_prob:
                continue  # 丢失：本轮该指标无数据
            s = Sample(m, self.truth[m], observed_round=r)
            d = self.rng.randint(0, self.delay_max)
            if d == 0:
                out.append(s)
            else:
                self._deliveries[r + d].append(s)
        return out

    # ---- 巡检器动作在环境中的真实效果 ----
    def restrictions_present(self) -> bool:
        return bool(os.listdir(self.restrictions_dir))

    def _throttle_level(self) -> float:
        try:
            with open(os.path.join(self.restrictions_dir, "throttle.json"),
                      "r", encoding="utf-8") as f:
                return float(json.load(f)["level"])
        except (OSError, ValueError, KeyError):
            return 0.0

    def _paused(self) -> bool:
        return os.path.exists(os.path.join(self.restrictions_dir, "pause_workers.flag"))

    def _grow_tmp_file(self) -> None:
        self._tmp_seq += 1
        path = os.path.join(self.tmp_dir, f"app-{self._tmp_seq}.tmp")
        with open(path, "w", encoding="utf-8") as f:
            f.write("x" * 64)
