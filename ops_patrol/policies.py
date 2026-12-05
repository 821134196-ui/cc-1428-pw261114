"""两种处置策略。

StrictEvidencePolicy（仅强证据才执行）：
  所有指标都有新鲜样本、且至少两个同时越限，才施加处置；
  续期同样要求强证据。反应慢、误动少，且信号缺失时只能等 TTL 过期。

ProbingPolicy（短窗口内试探处置）：
  任一新鲜指标越限即施加小强度、短 TTL 的可逆试探；
  证据增强则升级为正式处置，证据消失则短窗口内自动过期。
  反应快，代价是可能有不必要的试探动作。

两者共享同一套可过期决定记录 + 回执核对机制，只有触发条件不同。
解除限制的条件对两者一致：全部指标新鲜且低于恢复阈值（缺数据不算恢复）。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .signals import DISK, LOAD, METRICS, HARD_LOAD, breach


@dataclass
class Decision:
    kind: str
    level: float
    ttl: int
    evidence: dict = field(default_factory=dict)
    one_shot: bool = False
    supersedes: str | None = None  # 取代的决定记录 id（试探升级）


def _breaches(snap) -> dict:
    return {m: s.value for m, s in snap.items() if s is not None and breach(m, s.value)}


class StrictEvidencePolicy:
    name = "strict"
    TTL = 6
    CLEANUP_COOLDOWN = 8

    def decide(self, snap, now, ledger) -> list[Decision]:
        # 证据不完整（任一指标缺新鲜数据）-> 不动
        if any(snap[m] is None for m in METRICS):
            return []
        b = _breaches(snap)
        if len(b) < 2:
            return []
        out: list[Decision] = []
        if not ledger.active("throttle"):
            out.append(Decision("throttle", 1.0, self.TTL, evidence=b))
        if b.get(LOAD, 0.0) >= HARD_LOAD and not ledger.active("pause_workers"):
            out.append(Decision("pause_workers", 1.0, self.TTL, evidence=b))
        if DISK in b and not ledger.recent("cleanup", now, within=self.CLEANUP_COOLDOWN):
            out.append(Decision("cleanup", 1.0, 0, evidence=b, one_shot=True))
        return out

    def should_refresh(self, rec, snap) -> bool:
        if any(snap[m] is None for m in METRICS):
            return False
        return len(_breaches(snap)) >= 2


class ProbingPolicy:
    name = "probe"
    PROBE_TTL = 2   # 试探窗口：短
    FULL_TTL = 4
    CLEANUP_COOLDOWN = 8

    def decide(self, snap, now, ledger) -> list[Decision]:
        b = _breaches(snap)
        if not b:
            return []
        out: list[Decision] = []
        thr = ledger.active("throttle")
        if not thr:
            level = 1.0 if len(b) >= 2 else 0.25
            ttl = self.FULL_TTL if len(b) >= 2 else self.PROBE_TTL
            out.append(Decision("throttle", level, ttl, evidence=b))
        elif thr[0].level < 1.0 and self._should_escalate(thr[0], b, now):
            # 试探窗口内证据增强或越限持续存在 -> 升级为正式处置
            out.append(Decision("throttle", 1.0, self.FULL_TTL, evidence=b, supersedes=thr[0].id))
        if b.get(LOAD, 0.0) >= HARD_LOAD and not ledger.active("pause_workers"):
            out.append(Decision("pause_workers", 1.0, self.PROBE_TTL, evidence=b))
        if DISK in b and not ledger.recent("cleanup", now, within=self.CLEANUP_COOLDOWN):
            out.append(Decision("cleanup", 1.0, 0, evidence=b, one_shot=True))
        return out

    def should_refresh(self, rec, snap) -> bool:
        # 任一新鲜越限即可续期；但 TTL 短，证据消失后很快过期
        return bool(_breaches(snap))

    @staticmethod
    def _should_escalate(probe_rec, breaches, now) -> bool:
        # 证据增强（>=2 指标越限），或越限在试探窗口内持续存在（持续性即证据）
        return len(breaches) >= 2 or (
            bool(breaches) and now - probe_rec.created_round >= ProbingPolicy.PROBE_TTL
        )
