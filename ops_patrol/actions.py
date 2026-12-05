"""实际本地动作与回执核对。

动作是真实的本地文件操作（沙箱目录内）：
  throttle      -> restrictions/throttle.json        临时限流（可回滚）
  pause_workers -> restrictions/pause_workers.flag   暂停非关键任务（可回滚）
  cleanup       -> 清空 tmp/ 并写 receipts/<id>.json  一次性清理

回执 = 动作后立即读回目标并记录内容哈希；下一轮 verify() 再核对一次。
"执行了动作但没有明确结果"（FlakyFS 静默丢写/丢删）时回执为 None，
巡检器不得视为成功，也不得视为恢复，下一轮重试（动作幂等）。
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Receipt:
    action_id: str
    path: str
    sha256: str | None  # None 表示期望目标不存在（回滚类动作）
    round: int


class LocalFS:
    """真实本地文件系统。"""

    def write(self, path: str, content: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)

    def read(self, path: str) -> str | None:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
        except OSError:
            return None

    def remove(self, path: str) -> None:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    def exists(self, path: str) -> bool:
        return os.path.exists(path)


class FlakyFS(LocalFS):
    """模拟"动作执行了但没有明确结果"：按概率静默丢弃写/删。"""

    def __init__(self, rng, write_fail_prob: float = 0.15, remove_fail_prob: float = 0.10):
        self.rng = rng
        self.write_fail_prob = write_fail_prob
        self.remove_fail_prob = remove_fail_prob

    def write(self, path: str, content: str) -> None:
        if self.rng.random() < self.write_fail_prob:
            return  # 静默失败：调用方不会收到任何错误
        super().write(path, content)

    def remove(self, path: str) -> None:
        if self.rng.random() < self.remove_fail_prob:
            return
        super().remove(path)


def _sha(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


class Executor:
    KIND_FILE = {"throttle": "throttle.json", "pause_workers": "pause_workers.flag"}

    def __init__(self, root: str, fs: LocalFS | None = None):
        self.root = root
        self.fs = fs or LocalFS()
        self.restrictions_dir = os.path.join(root, "restrictions")
        self.receipts_dir = os.path.join(root, "receipts")
        self.tmp_dir = os.path.join(root, "tmp")
        for d in (self.restrictions_dir, self.receipts_dir, self.tmp_dir):
            os.makedirs(d, exist_ok=True)

    # ---- 动作 ----
    def apply(self, kind: str, level: float, action_id: str, now: int) -> Receipt | None:
        """执行动作并立即读回核对；无明确结果时返回 None。"""
        if kind == "cleanup":
            return self._cleanup(action_id, now)
        path = os.path.join(self.restrictions_dir, self.KIND_FILE[kind])
        if kind == "throttle":
            content = json.dumps({"level": level, "by": action_id, "round": now})
        else:
            content = f"paused by {action_id} at round {now}\n"
        self.fs.write(path, content)
        return self._receipt_after_write(action_id, path, content, now)

    def rollback(self, kind: str, now: int) -> Receipt | None:
        """回滚临时限制并核对目标已不存在；无明确结果时返回 None。"""
        assert kind != "cleanup", "一次性动作无回滚"
        path = os.path.join(self.restrictions_dir, self.KIND_FILE[kind])
        self.fs.remove(path)
        if self.fs.exists(path):
            return None
        return Receipt(f"rollback-{kind}", path, None, now)

    # ---- 回执核对 ----
    def verify(self, receipt: Receipt) -> bool:
        if receipt.sha256 is None:
            return not self.fs.exists(receipt.path)
        actual = self.fs.read(receipt.path)
        return actual is not None and _sha(actual) == receipt.sha256

    # ---- 内部 ----
    def _cleanup(self, action_id: str, now: int) -> Receipt | None:
        for name in list(os.listdir(self.tmp_dir)):
            self.fs.remove(os.path.join(self.tmp_dir, name))
        remaining = len(os.listdir(self.tmp_dir))
        content = json.dumps({"by": action_id, "round": now, "remaining": remaining})
        path = os.path.join(self.receipts_dir, f"{action_id}.json")
        self.fs.write(path, content)
        return self._receipt_after_write(action_id, path, content, now)

    def _receipt_after_write(self, action_id: str, path: str, expected: str, now: int) -> Receipt | None:
        actual = self.fs.read(path)
        if actual is None or actual != expected:
            return None  # 动作没有明确结果
        return Receipt(action_id, path, _sha(expected), now)
