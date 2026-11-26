# -*- coding: utf-8 -*-
"""
daily_task.py —— 每日自动化任务

做三件事：
  1. 验证昨日及更早的待验证预测（拉最新收盘价，算实际涨跌、胜率）
  2. 更新全市场特征快照（重新读日线缓存并计算指标）
  3. 输出当日复盘摘要

用法：
  python scripts/daily_task.py --verify       只做验证
  python scripts/daily_task.py --rebuild      重建全市场快照
  python scripts/daily_task.py --all          全做
"""
import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import predictor as pred
import universe as uni


def do_verify():
    print("验证待验证预测…", flush=True)
    r = pred.verify_pending(timeout=180)
    print(f"  本次验证 {r['verified']} 条，累计 {r['total']} 条")
    g = pred.stats()
    if g.get("n"):
        print(f"  方向胜率 {g['winrate']}% ｜ 平均 {g['avg']:+.2f}% ｜ "
              f"止损触发 {g.get('hit_stop_rate')}% ｜ 目标达成 {g.get('target_rate')}%")


def do_rebuild():
    print("重建全市场特征快照…", flush=True)
    uni._CACHE = None
    snap = uni.build()
    print(f"  {len(snap)} 只，数据日期 {uni.universe_date()}")


def summary():
    g = pred.stats()
    u = uni.load_universe()
    print("\n===== 平台状态 =====")
    print(f"全市场快照：{len(u)} 只 @ {uni.universe_date()}")
    print(f"预测记录：{len(pred.load_predictions())} 条（已验证 {g.get('n', 0)} 条）")
    if g.get("n"):
        print(f"方向胜率：{g['winrate']}% ｜ 平均涨跌：{g['avg']:+.2f}%")


def do_refresh_hk():
    """刷新港股/中概池的行情与指标"""
    try:
        import refresh_hk
    except Exception as e:
        print(f"  跳过（refresh_hk 不可用）: {e}")
        return
    print("刷新港股池…", flush=True)
    refresh_hk.refresh(prices_only=True)


def do_warm_cache():
    """预热K线缓存（数据源限流时的保底）"""
    try:
        import warm_cache
    except Exception as e:
        print(f"  跳过（warm_cache 不可用）: {e}")
        return
    print("预热K线缓存…", flush=True)
    warm_cache.warm(warm_cache.HK_CODES, "港股", batch=12, cool=15)


def do_verify_screen():
    """回填选股结果的次日涨幅 → 筛选验证页的正确率"""
    try:
        import screen_log
    except Exception as e:
        print(f"  跳过（screen_log 不可用）: {e}")
        return
    print("验证选股结果（次日涨幅）…", flush=True)
    v = screen_log.verify(verbose=False, max_fetch=60)
    sm = v.get("summary", {})
    if sm.get("samples"):
        print(f"  {sm['records']} 次筛选 / {sm['samples']} 个样本 / "
              f"上涨占比 {sm['win_rate']}% / 平均次日 {sm['avg_ret']:+.2f}%")
    else:
        print("  暂无已验证样本（等次日收盘后再看）")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--refresh-hk", action="store_true")
    ap.add_argument("--warm", action="store_true")
    ap.add_argument("--verify-screen", action="store_true",
                    help="回填选股结果的次日涨幅（筛选验证页）")
    ap.add_argument("--all", action="store_true")
    a = ap.parse_args()
    if a.all or a.verify:
        do_verify()
    if a.all or a.refresh_hk:
        do_refresh_hk()
    if a.all or a.warm:
        do_warm_cache()
    if a.all or a.verify_screen:
        do_verify_screen()
    if a.all or a.rebuild:
        do_rebuild()
    summary()
