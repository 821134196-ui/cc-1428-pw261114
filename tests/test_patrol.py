"""巡检器行为测试（全部确定性，stdlib unittest）。

运行: python3 -m unittest discover -s tests -v
"""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ops_patrol.actions import Executor, LocalFS
from ops_patrol.decisions import (
    ACTIVE, CLOSING, DONE, EXPIRED, LIFTED, DecisionLedger,
)
from ops_patrol.experiment import run_scenario
from ops_patrol.patrol import Patrol
from ops_patrol.policies import ProbingPolicy, StrictEvidencePolicy
from ops_patrol.signals import DISK, LOAD, QUEUE, Sample, SignalBuffer


def breach_samples(r, disk=50.0, load=9.0, queue=600.0):
    """load+queue 越限、disk 正常（避免触发 cleanup，聚焦 throttle）。"""
    return [Sample(DISK, disk, r), Sample(LOAD, load, r), Sample(QUEUE, queue, r)]


def recovery_samples(r):
    return [Sample(DISK, 60.0, r), Sample(LOAD, 2.0, r), Sample(QUEUE, 100.0, r)]


class ScriptedFS(LocalFS):
    """可编程失败：前 drop_writes 次写、前 drop_removes 次删被静默丢弃。"""

    def __init__(self, drop_writes=0, drop_removes=0):
        self.drop_writes = drop_writes
        self.drop_removes = drop_removes

    def write(self, path, content):
        if self.drop_writes > 0:
            self.drop_writes -= 1
            return
        super().write(path, content)

    def remove(self, path):
        if self.drop_removes > 0:
            self.drop_removes -= 1
            return
        super().remove(path)


class PatrolTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="patrol-test-")
        self.addCleanup(shutil.rmtree, self.root, True)

    def make_patrol(self, fs=None, policy=None):
        executor = Executor(self.root, fs or LocalFS())
        ledger = DecisionLedger()
        patrol = Patrol(policy or StrictEvidencePolicy(), executor, ledger,
                        SignalBuffer(max_age=2))
        return patrol, ledger, executor

    def throttle_file(self):
        return os.path.join(self.root, "restrictions", "throttle.json")

    # 1. 缺数据不等于恢复：限制保持到期
    def test_missing_signal_is_not_recovery(self):
        patrol, ledger, _ = self.make_patrol()
        rep = patrol.run_round(0, breach_samples(0))
        self.assertIn("throttle", [k for _i, k, _l, _c in rep.started])
        self.assertTrue(os.path.exists(self.throttle_file()))
        for r in range(1, 6):  # TTL=6 之前，连续无信号
            rep = patrol.run_round(r, [])
            self.assertEqual(rep.rolled_back, [])
            rec = ledger.active("throttle")[0]
            self.assertEqual(rec.status, ACTIVE)
            self.assertTrue(os.path.exists(self.throttle_file()))

    # 2. 无新鲜证据续期 -> TTL 到期自动过期并回滚
    # 注：第 0 轮的样本在 max_age=2 内仍是新鲜证据，第 1、2 轮会正常续期，
    # 因此过期点为 refreshed_round(2) + TTL(6) = 第 8 轮。
    def test_decision_expires_and_rolls_back(self):
        patrol, ledger, _ = self.make_patrol()
        patrol.run_round(0, breach_samples(0))
        for r in range(1, 8):
            patrol.run_round(r, [])
        rep = patrol.run_round(8, [])
        thr = [x for x in ledger.all() if x.kind == "throttle"][0]
        self.assertEqual(thr.status, EXPIRED)
        self.assertFalse(os.path.exists(self.throttle_file()))
        self.assertIn((thr.id, EXPIRED, True), rep.rolled_back)

    # 3. 延迟/过期样本不算新鲜证据，不能续期
    def test_stale_sample_does_not_refresh(self):
        patrol, ledger, _ = self.make_patrol()
        patrol.run_round(0, breach_samples(0))
        # 第 5 轮到达一个 observed_round=2 的旧样本（age=3 > max_age=2）
        patrol.run_round(5, [Sample(LOAD, 9.0, observed_round=2)])
        rep = patrol.run_round(6, [])
        thr = [x for x in ledger.all() if x.kind == "throttle"][0]
        self.assertEqual(thr.status, EXPIRED)

    # 4. 新鲜全量恢复证据 -> TTL 之前提前解除
    def test_fresh_recovery_lifts_early(self):
        patrol, ledger, _ = self.make_patrol()
        patrol.run_round(0, breach_samples(0))
        rep = patrol.run_round(1, recovery_samples(1))
        thr = [x for x in ledger.all() if x.kind == "throttle"][0]
        self.assertEqual(thr.status, LIFTED)
        self.assertFalse(os.path.exists(self.throttle_file()))
        self.assertIn((thr.id, LIFTED, True), rep.rolled_back)

    # 5. 动作无明确结果（写被静默丢弃）-> 不视为成功，下轮重试
    def test_unconfirmed_action_retried(self):
        fs = ScriptedFS(drop_writes=1)
        patrol, ledger, _ = self.make_patrol(fs=fs)
        rep0 = patrol.run_round(0, breach_samples(0))
        started = {k: c for _i, k, _l, c in rep0.started}
        self.assertFalse(started["throttle"])  # 回执未确认
        self.assertFalse(os.path.exists(self.throttle_file()))
        rep1 = patrol.run_round(1, breach_samples(1))
        thr = [x for x in ledger.all() if x.kind == "throttle"][0]
        self.assertIn(thr.id, rep1.retried)
        self.assertTrue(thr.confirmed)
        self.assertTrue(os.path.exists(self.throttle_file()))

    # 6. 限制文件被外部删除（漂移）-> 回执核对发现并重新执行
    def test_vanished_restriction_reapplied(self):
        patrol, ledger, _ = self.make_patrol()
        patrol.run_round(0, breach_samples(0))
        os.remove(self.throttle_file())  # 模拟外部漂移
        rep = patrol.run_round(1, breach_samples(1))
        thr = [x for x in ledger.all() if x.kind == "throttle"][0]
        self.assertIn(thr.id, rep.retried)
        self.assertTrue(os.path.exists(self.throttle_file()))

    # 7. 回滚被静默丢弃 -> CLOSING 状态持续重试直到核对通过
    # 注：过期与回执核对在同一轮内进行，一轮最多消耗两次删除失败。
    def test_rollback_retried_until_verified(self):
        fs = ScriptedFS(drop_removes=3)
        patrol, ledger, _ = self.make_patrol(fs=fs)
        patrol.run_round(0, breach_samples(0))
        for r in range(1, 8):
            patrol.run_round(r, [])
        patrol.run_round(8, [])   # 过期回滚被丢弃（同轮重试也被丢弃）-> CLOSING
        thr = [x for x in ledger.all() if x.kind == "throttle"][0]
        self.assertEqual(thr.status, CLOSING)
        self.assertTrue(os.path.exists(self.throttle_file()))
        patrol.run_round(9, [])   # 第三次删除仍被丢弃
        self.assertEqual(thr.status, CLOSING)
        patrol.run_round(10, [])  # 重试成功并核对通过
        self.assertEqual(thr.status, EXPIRED)
        self.assertFalse(os.path.exists(self.throttle_file()))

    # 8. 试探策略：单指标弱证据 -> 小强度短窗口试探；证据增强 -> 升级
    def test_probe_escalates_and_expires_fast(self):
        patrol, ledger, _ = self.make_patrol(policy=ProbingPolicy())
        # 只有 load 越限（弱证据）
        rep = patrol.run_round(0, [Sample(LOAD, 9.0, 0)])
        started = {k: lv for _i, k, lv, _c in rep.started}
        self.assertEqual(started.get("throttle"), 0.25)
        thr = [x for x in ledger.all() if x.kind == "throttle"][0]
        self.assertEqual(thr.ttl, 2)
        # 证据增强为两个指标 -> 升级为 1.0
        patrol.run_round(1, breach_samples(1))
        thrs = [x for x in ledger.all() if x.kind == "throttle"]
        self.assertEqual(thr.status, "superseded")
        self.assertEqual(thrs[-1].level, 1.0)
        # 证据消失后短窗口内过期（第 1 轮样本续期到第 3 轮，过期点 3+4=7）
        for r in range(2, 7):
            patrol.run_round(r, [])
        self.assertEqual(thrs[-1].status, ACTIVE)
        patrol.run_round(7, [])
        self.assertEqual(thrs[-1].status, EXPIRED)
        self.assertFalse(os.path.exists(self.throttle_file()))


class ScenarioIntegrationTest(unittest.TestCase):
    """完整高峰场景：两种策略都不得在高峰结束后遗留临时限制。"""

    def run_both(self):
        self.root = tempfile.mkdtemp(prefix="patrol-it-")
        self.addCleanup(shutil.rmtree, self.root, True)
        results = {}
        for policy in (StrictEvidencePolicy(), ProbingPolicy()):
            metrics, leak, _ = run_scenario(policy, os.path.join(self.root, policy.name))
            results[policy.name] = (metrics, leak)
        return results

    def test_no_leftover_restrictions_after_peak(self):
        for name, (metrics, leak) in self.run_both().items():
            with self.subTest(policy=name):
                self.assertTrue(leak.ok,
                                f"{name} 遗留: files={leak.leftover_files} open={leak.open_records}")
                self.assertEqual(leak.leftover_files, [])
                self.assertEqual(leak.open_records, [])

    def test_both_policies_act_and_stay_sane(self):
        for name, (metrics, leak) in self.run_both().items():
            with self.subTest(policy=name):
                self.assertIsNotNone(metrics.first_mitigation)
                self.assertGreater(metrics.actions, 0)
                # 峰后受限轮数有限（TTL 封顶 + 少量回执重试）
                self.assertLessEqual(metrics.post_peak_restricted, 20)


if __name__ == "__main__":
    unittest.main()
