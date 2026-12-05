#!/usr/bin/env python3
"""在同一高峰场景下对比两种巡检策略，并做泄漏检查。

用法:
    python3 run_experiment.py [--seed 7] [--out patrol_state] [--trace]
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys

from ops_patrol.experiment import run_scenario
from ops_patrol.policies import ProbingPolicy, StrictEvidencePolicy

COLUMNS = [
    ("policy", "策略", 8),
    ("first_mitigation", "首次处置", 8),
    ("actions", "动作数", 6),
    ("unnecessary", "不必要", 6),
    ("retries", "重试", 6),
    ("rounds_restricted", "受限轮数", 8),
    ("post_peak_restricted", "峰后受限", 8),
    ("peak_queue", "峰值队列", 8),
    ("queue_area", "超阈面积", 9),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", default="patrol_state")
    ap.add_argument("--trace", action="store_true", help="打印每轮轨迹")
    args = ap.parse_args()

    print(f"场景: 55 轮（高峰 10-28，峰后毛刺 45-46），信号丢失率 25%，延迟 0-2 轮，")
    print(f"      动作静默失败率 写 15% / 删 10%，seed={args.seed}\n")

    header = "".join(name.ljust(w) for _k, name, w in COLUMNS) + "泄漏检查"
    print(header)
    print("-" * len(header))

    all_ok = True
    for policy in (StrictEvidencePolicy(), ProbingPolicy()):
        root = os.path.join(args.out, policy.name)
        shutil.rmtree(root, ignore_errors=True)
        os.makedirs(root, exist_ok=True)
        metrics, leak, _ledger = run_scenario(policy, root, seed=args.seed, trace=args.trace)
        row = metrics.row()
        line = "".join(str(row[k]).ljust(w) for k, _n, w in COLUMNS)
        verdict = "OK 无遗留" if leak.ok else f"LEAK files={leak.leftover_files} open={leak.open_records}"
        print(line + verdict)
        all_ok = all_ok and leak.ok

    print()
    if all_ok:
        print("结论: 高峰结束并排空后，两种策略均未遗留临时限制。")
        return 0
    print("结论: 存在遗留临时限制！")
    return 1


if __name__ == "__main__":
    sys.exit(main())
