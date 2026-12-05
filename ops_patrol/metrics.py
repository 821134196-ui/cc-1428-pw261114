"""运行指标与泄漏检查。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from .signals import METRICS, QUEUE, BREACH, breach

_RESTRICTION_KINDS = ("throttle", "pause_workers")


class Metrics:
    def __init__(self, policy_name: str, peak_end: int):
        self.policy = policy_name
        self.peak_end = peak_end
        self.first_mitigation: int | None = None  # 首次施加限制的轮次
        self.actions = 0               # 动作总数
        self.unnecessary = 0           # 执行时真值并未越限的动作数
        self.retries = 0               # 回执未确认导致的重试次数
        self.rounds_restricted = 0     # 受限（存在临时限制文件）的轮数
        self.post_peak_restricted = 0  # 高峰结束后仍受限的轮数
        self.peak_queue = 0.0
        self.queue_area = 0.0          # 队列超阈值面积（积压压力）

    def record(self, rep, truth, restricted: bool) -> None:
        for _rid, kind, _level, _confirmed in rep.started:
            self.actions += 1
            if self.first_mitigation is None and kind in _RESTRICTION_KINDS:
                self.first_mitigation = rep.round
            if not any(breach(m, truth[m]) for m in METRICS):
                self.unnecessary += 1
        self.retries += len(rep.retried) + len(rep.rollback_retried)
        if restricted:
            self.rounds_restricted += 1
            if rep.round > self.peak_end:
                self.post_peak_restricted += 1
        self.peak_queue = max(self.peak_queue, truth[QUEUE])
        self.queue_area += max(0.0, truth[QUEUE] - BREACH[QUEUE])

    def row(self) -> dict:
        return {
            "policy": self.policy,
            "first_mitigation": self.first_mitigation,
            "actions": self.actions,
            "unnecessary": self.unnecessary,
            "retries": self.retries,
            "rounds_restricted": self.rounds_restricted,
            "post_peak_restricted": self.post_peak_restricted,
            "peak_queue": round(self.peak_queue, 1),
            "queue_area": round(self.queue_area, 1),
        }


@dataclass
class LeakReport:
    leftover_files: list = field(default_factory=list)   # restrictions/ 残留文件
    open_records: list = field(default_factory=list)     # 仍未关闭的决定记录

    @property
    def ok(self) -> bool:
        return not self.leftover_files and not self.open_records


def leak_check(root: str, ledger) -> LeakReport:
    """高峰结束并排空后：不得遗留任何临时限制文件或未关闭的决定记录。"""
    restrictions = os.path.join(root, "restrictions")
    files = sorted(os.listdir(restrictions)) if os.path.isdir(restrictions) else []
    open_records = [r.id for r in ledger.open_records()]
    return LeakReport(files, open_records)
