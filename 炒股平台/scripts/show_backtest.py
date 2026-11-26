# -*- coding: utf-8 -*-
"""show_backtest.py —— 打印回测结果摘要"""
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parent.parent
d = json.loads((ROOT / "data" / "fast_backtest.json").read_text(encoding="utf-8"))

print(f"总信号 {d['n']} ｜ 方向胜率 {d['winrate']}% ｜ 当日基准 {d.get('baseline_up','—')}% "
      f"｜ 超额 {d.get('excess', 0):+}pp ｜ 平均 {d['avg']:+.2f}% "
      f"｜ 盈亏比 {d.get('pf', '—')} ｜ 单笔期望 {d.get('expectancy', 0):+.2f}% "
      f"｜ 幅度MAE {d['mae']}% ｜ 持有 {d['hold']} 日")
print("\n分方向：")
for k, v in d["by_dir"].items():
    ex = v.get("excess", v["winrate"] - v["baseline"])
    print(f"  {k}: {v['n']:>7} 笔 ｜ 胜率 {v['winrate']:>5.1f}% ｜ 基准 {v['baseline']:>5.1f}% "
          f"｜ 超额 {ex:+6.1f}pp ｜ 均值 {v['avg']:+6.2f}% ｜ 盈亏比 {v.get('pf','—')} "
          f"｜ 期望 {v.get('expectancy', 0):+6.2f}%")
print("\n分置信度档：")
for r in d["by_conf"]:
    ex = r.get("excess", r["winrate"] - r["baseline"])
    print(f"  {r['lo']:>3}-{r['hi']:<3}%: {r['n']:>7} 笔 ｜ 胜率 {r['winrate']:>5.1f}% "
          f"｜ 基准 {r['baseline']:>5.1f}% ｜ 超额 {ex:+6.1f}pp "
          f"｜ 期望 {r.get('expectancy', 0):+6.2f}%")
print("\n分时段：")
for r in d["by_period"]:
    ex = r.get("excess", r["winrate"] - r["baseline"])
    print(f"  {r['label']}: {r['n']:>7} 笔 ｜ 胜率 {r['winrate']:>5.1f}% "
          f"｜ 基准 {r['baseline']:>5.1f}% ｜ 超额 {ex:+6.1f}pp "
          f"｜ 期望 {r.get('expectancy', 0):+6.2f}%")
