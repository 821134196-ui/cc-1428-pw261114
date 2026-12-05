"""可过期的决定记录（DecisionRecord）与台账（DecisionLedger）。

每条处置决定都有 TTL：
- 有新鲜越限证据 -> 续期（refreshed_round 前移）；
- 有新鲜全量恢复证据 -> 提前解除（LIFTED）；
- 两者都没有 -> 到期自动过期（EXPIRED），强制回滚。
这保证"高峰结束后不会遗留临时限制"：即使没有恢复信号，
限制的生命周期也被 TTL 封顶，而不是靠"缺数据"被误判为恢复。
"""
from __future__ import annotations

from dataclasses import dataclass, field

ACTIVE = "active"        # 生效中（可能尚未拿到回执）
CLOSING = "closing"      # 已发出回滚，但回执未核对通过，下轮继续
LIFTED = "lifted"        # 有新鲜恢复证据，提前解除（回滚已核对）
EXPIRED = "expired"      # TTL 到期解除（回滚已核对）
SUPERSEDED = "superseded"  # 被更强的决定取代（试探升级为正式处置）
DONE = "done"            # 一次性动作（如清理）回执已核对

OPEN_STATES = (ACTIVE, CLOSING)


@dataclass
class DecisionRecord:
    id: str
    kind: str               # throttle / pause_workers / cleanup
    level: float            # 强度：试探小、强证据大
    created_round: int
    refreshed_round: int
    ttl: int
    evidence: dict = field(default_factory=dict)  # 触发时的新鲜证据快照
    one_shot: bool = False  # 一次性动作：无回滚、无续期、无过期
    status: str = ACTIVE
    confirmed: bool = False       # 动作回执是否已核对通过
    receipt: object = None        # 动作回执
    rollback_receipt: object = None
    rollback_reason: str = ""
    retries: int = 0

    @property
    def expires_round(self) -> int:
        return self.refreshed_round + self.ttl


class DecisionLedger:
    def __init__(self):
        self._records: dict[str, DecisionRecord] = {}
        self._seq = 0

    def new_id(self, kind: str) -> str:
        self._seq += 1
        return f"{kind}-{self._seq}"

    def add(self, rec: DecisionRecord) -> None:
        self._records[rec.id] = rec

    def get(self, rid: str) -> DecisionRecord | None:
        return self._records.get(rid)

    def all(self) -> list[DecisionRecord]:
        return list(self._records.values())

    def active(self, kind: str | None = None) -> list[DecisionRecord]:
        return [
            r for r in self._records.values()
            if r.status == ACTIVE and (kind is None or r.kind == kind)
        ]

    def closing(self) -> list[DecisionRecord]:
        return [r for r in self._records.values() if r.status == CLOSING]

    def open_records(self) -> list[DecisionRecord]:
        return [r for r in self._records.values() if r.status in OPEN_STATES]

    def due_for_expiry(self, now: int) -> list[DecisionRecord]:
        return [
            r for r in self.active()
            if not r.one_shot and now >= r.expires_round
        ]

    def recent(self, kind: str, now: int, within: int) -> bool:
        """某类决定近 within 轮内是否出现过（用于一次性动作的冷却）。"""
        return any(
            r.kind == kind and now - r.created_round < within
            for r in self._records.values()
        )
