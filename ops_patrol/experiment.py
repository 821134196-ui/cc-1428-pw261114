"""实验：同一高峰场景下运行一种策略，返回指标与泄漏检查结果。"""
from __future__ import annotations

from .actions import Executor
from .decisions import DecisionLedger
from .metrics import Metrics, leak_check
from .patrol import Patrol
from .scenario import SimulatedEnvironment
from .signals import SignalBuffer

TOTAL_ROUNDS = 55
DRAIN_ROUNDS = 40  # 场景结束后的排空轮数：所有限制必须在 TTL 内解除


def run_scenario(policy, root, seed=7, total_rounds=TOTAL_ROUNDS, trace=False):
    env = SimulatedEnvironment(root, seed=seed)
    executor = Executor(root, env.fs)
    ledger = DecisionLedger()
    patrol = Patrol(policy, executor, ledger, SignalBuffer(max_age=2))
    metrics = Metrics(policy.name, peak_end=env.peak_end)

    for r in range(total_rounds):
        env.step(r)
        samples = env.emit(r)
        rep = patrol.run_round(r, samples)
        restricted = env.restrictions_present()
        metrics.record(rep, env.truth, restricted)
        if trace:
            _trace(r, env, rep, restricted)

    # 排空：不再注入任何信号。缺数据不得被视为恢复——
    # 限制只能靠 TTL 过期解除，且回滚回执必须核对通过。
    for r in range(total_rounds, total_rounds + DRAIN_ROUNDS):
        rep = patrol.run_round(r, [])
        metrics.record(rep, env.truth, env.restrictions_present())
        if not ledger.open_records() and not env.restrictions_present():
            break

    leak = leak_check(root, ledger)
    return metrics, leak, ledger


def _trace(r, env, rep, restricted):
    t = env.truth
    print(f"r={r:02d} disk={t['disk']:5.1f} load={t['load']:4.1f} queue={t['queue']:6.1f} "
          f"fresh={''.join('1' if v else '0' for v in rep.fresh.values())} "
          f"restricted={int(restricted)} "
          f"started={[(k, lv) for _i, k, lv, _c in rep.started]} "
          f"rolled={[(i, why) for i, why, _ok in rep.rolled_back]}")
