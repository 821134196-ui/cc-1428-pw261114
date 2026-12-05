"""信号样本与新鲜度判定。

信号可能延迟（observed_round 早于到达轮次）或丢失（某轮根本没有样本）。
关键规则：缺数据不是恢复。某指标没有新鲜样本时状态为"未知"，
绝不能当作"已恢复正常"；只有新鲜样本才能作为证据。
"""
from __future__ import annotations

from dataclasses import dataclass

DISK = "disk"
LOAD = "load"
QUEUE = "queue"
METRICS = (DISK, LOAD, QUEUE)

# 越限阈值（处置证据）与恢复阈值（解除证据，带回滞）
BREACH = {DISK: 85.0, LOAD: 8.0, QUEUE: 500.0}
RECOVER = {DISK: 75.0, LOAD: 5.0, QUEUE: 200.0}
# 负载硬阈值：触发暂停非关键任务
HARD_LOAD = 10.0


def breach(metric: str, value: float) -> bool:
    return value >= BREACH[metric]


def recovered(metric: str, value: float) -> bool:
    return value < RECOVER[metric]


@dataclass(frozen=True)
class Sample:
    metric: str
    value: float
    observed_round: int  # 测量发生的轮次（可能早于到达轮次 = 延迟信号）


class SignalBuffer:
    """按指标保留观测轮次最新的样本；新鲜度以 observed_round 判定。"""

    def __init__(self, max_age: int = 2):
        self.max_age = max_age
        self._latest: dict[str, Sample] = {}

    def ingest(self, samples) -> None:
        for s in samples:
            cur = self._latest.get(s.metric)
            # 延迟到达的旧样本不能覆盖更新的观测
            if cur is None or s.observed_round > cur.observed_round:
                self._latest[s.metric] = s

    def fresh(self, metric: str, now: int) -> Sample | None:
        s = self._latest.get(metric)
        if s is None or now - s.observed_round > self.max_age:
            return None
        return s

    def snapshot(self, now: int) -> dict[str, Sample | None]:
        """当前各指标的新鲜证据；None 表示未知（缺数据，不等于恢复）。"""
        return {m: self.fresh(m, now) for m in METRICS}
