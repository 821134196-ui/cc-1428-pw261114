"""巡检器主循环。

每轮顺序（顺序有意为之）：
  1. 接收信号（可能延迟/丢失）
  2. 解除：全部指标新鲜且低于恢复阈值 -> 提前回滚（缺数据不算恢复）
  3. 续期：仍有新鲜越限证据 -> 推迟过期点
  4. 过期：TTL 到期且未续期 -> 强制回滚（限制生命周期被封顶）
  5. 回执核对：验证上一轮动作/回滚的回执；无明确结果或漂移 -> 重试
  6. 新决策：按策略触发新动作
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .decisions import (
    ACTIVE,
    CLOSING,
    DONE,
    EXPIRED,
    LIFTED,
    SUPERSEDED,
    DecisionRecord,
)
from .signals import METRICS, recovered


@dataclass
class RoundReport:
    round: int
    fresh: dict = field(default_factory=dict)   # 各指标本轮是否有新鲜证据
    started: list = field(default_factory=list)  # (id, kind, level, 回执是否确认)
    retried: list = field(default_factory=list)  # 动作重试的记录 id
    rollback_retried: list = field(default_factory=list)
    refreshed: list = field(default_factory=list)
    rolled_back: list = field(default_factory=list)  # (id, 原因, 回执是否确认)
    stuck: list = field(default_factory=list)    # 超过最大重试次数的记录 id


class Patrol:
    def __init__(self, policy, executor, ledger, buffer, max_retries: int = 8):
        self.policy = policy
        self.executor = executor
        self.ledger = ledger
        self.buffer = buffer
        self.max_retries = max_retries

    def run_round(self, now: int, samples) -> RoundReport:
        rep = RoundReport(round=now)
        self.buffer.ingest(samples)
        snap = self.buffer.snapshot(now)
        rep.fresh = {m: snap[m] is not None for m in METRICS}
        self._lift_if_recovered(snap, now, rep)
        self._refresh(snap, now, rep)
        self._expire(now, rep)
        self._reconcile(now, rep)
        for d in self.policy.decide(snap, now, self.ledger):
            self._start(d, now, rep)
        return rep

    # ---- 2. 解除：需要新鲜的全量恢复证据 ----
    def _lift_if_recovered(self, snap, now, rep) -> None:
        if not all(snap[m] is not None and recovered(m, snap[m].value) for m in METRICS):
            return
        for rec in self.ledger.active():
            if rec.one_shot:
                continue
            self._begin_rollback(rec, now, LIFTED, rep)

    # ---- 3. 续期 ----
    def _refresh(self, snap, now, rep) -> None:
        for rec in self.ledger.active():
            if rec.one_shot:
                continue
            if self.policy.should_refresh(rec, snap):
                rec.refreshed_round = now
                rep.refreshed.append(rec.id)

    # ---- 4. 过期 ----
    def _expire(self, now, rep) -> None:
        for rec in self.ledger.due_for_expiry(now):
            self._begin_rollback(rec, now, EXPIRED, rep)

    # ---- 5. 回执核对 ----
    def _reconcile(self, now, rep) -> None:
        for rec in self.ledger.active():
            if rec.receipt is None:
                self._retry(rec, now, rep)  # 上一轮动作没有明确结果
            elif not self.executor.verify(rec.receipt):
                # 漂移：限制文件丢失（被外部删除/未生效）
                rec.receipt = None
                rec.confirmed = False
                self._retry(rec, now, rep)
        for rec in self.ledger.closing():
            if rec.rollback_receipt is not None and self.executor.verify(rec.rollback_receipt):
                rec.status = rec.rollback_reason
                continue
            rep.rollback_retried.append(rec.id)
            receipt = self.executor.rollback(rec.kind, now)
            rec.rollback_receipt = receipt
            if receipt is not None:
                rec.status = rec.rollback_reason

    def _retry(self, rec, now, rep) -> None:
        if rec.retries >= self.max_retries:
            rep.stuck.append(rec.id)
            return
        rec.retries += 1
        rep.retried.append(rec.id)
        receipt = self.executor.apply(rec.kind, rec.level, rec.id, now)
        if receipt is not None:
            rec.receipt = receipt
            rec.confirmed = True
            if rec.one_shot:
                rec.status = DONE

    # ---- 6. 新决策 ----
    def _start(self, d, now, rep) -> None:
        if d.supersedes:
            old = self.ledger.get(d.supersedes)
            if old is not None and old.status == ACTIVE:
                old.status = SUPERSEDED
        rec = DecisionRecord(
            id=self.ledger.new_id(d.kind),
            kind=d.kind,
            level=d.level,
            created_round=now,
            refreshed_round=now,
            ttl=d.ttl,
            evidence=d.evidence,
            one_shot=d.one_shot,
        )
        receipt = self.executor.apply(d.kind, d.level, rec.id, now)
        if receipt is not None:
            rec.receipt = receipt
            rec.confirmed = True
            if d.one_shot:
                rec.status = DONE
        self.ledger.add(rec)
        rep.started.append((rec.id, d.kind, d.level, receipt is not None))

    # ---- 内部 ----
    def _begin_rollback(self, rec, now, reason, rep) -> None:
        receipt = self.executor.rollback(rec.kind, now)
        rec.rollback_reason = reason
        rec.rollback_receipt = receipt
        rec.status = reason if receipt is not None else CLOSING
        rep.rolled_back.append((rec.id, reason, receipt is not None))
