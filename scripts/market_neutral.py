# -*- coding: utf-8 -*-
"""
market_neutral.py —— 市场中性检验（剔除大盘涨跌影响）

问题：回测期沪深300 跌了 -16.5%（熊市），
      这会让"看跌信号"天然占优（跌的时候本来就容易看对），
      与模型是否真的有预测力无关。

方法：把每笔信号的「个股收益」减去「同期沪深300收益」，
      得到超额收益，再用超额收益重算胜率：
        - 看涨信号：超额 > 0 算对
        - 看跌信号：超额 < 0 算对
      如果市场中性后超额归零，说明模型的"看跌优势"只是熊市给的。

用法：python scripts/market_neutral.py [逐笔明细.jsonl]
"""
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import config

ROOT = config.ROOT
SRC = config.DATA_DIR / "backtest_trades.jsonl"
IDX = config.idx300_json()


def load_idx():
    """沪深300 日线 → {date: close}"""
    if not IDX.exists():
        return {}
    d = json.loads(IDX.read_text(encoding="utf-8"))
    return {x["d"]: float(x["c"]) for x in d}


def index_return(idx, date, hold):
    """信号日 → 未来 hold 日的指数收益（找不到就返回 None）"""
    ds = sorted(idx)
    try:
        i = ds.index(date)
    except ValueError:
        return None
    j = i + hold
    if j >= len(ds):
        return None
    c0, c1 = idx[ds[i]], idx[ds[j]]
    if not c0:
        return None
    return (c1 / c0 - 1) * 100


def main():
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else SRC
    if not path.exists():
        print(f"找不到 {path}")
        return
    idx = load_idx()
    if not idx:
        print("找不到沪深300数据")
        return

    hold = 5
    recs = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                recs.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    print(f"载入 {len(recs)} 笔信号 ｜ 沪深300 数据 {len(idx)} 条")

    # 计算指数收益
    enriched = []
    for r in recs:
        ir = index_return(idx, r["date"], hold)
        if ir is None:
            continue
        r["idx_ret"] = ir
        r["excess"] = r["actual_pct"] - ir
        # 市场中性下的方向对错
        r["correct_neutral"] = (r["excess"] > 0) if r["dir"] == "看涨" else (r["excess"] < 0)
        enriched.append(r)
    print(f"成功匹配指数 {len(enriched)} 笔")

    # 基准：同日期全样本的超额为正的比例
    by_day = defaultdict(list)
    for r in enriched:
        by_day[r["date"]].append(r["excess"] > 0)
    date_base = {d: sum(v) / len(v) for d, v in by_day.items()}

    def stat(rs, key_correct, key_ret):
        if not rs:
            return None
        m = len(rs)
        w = sum(1 for r in rs if r[key_correct]) / m * 100
        exp = []
        for r in rs:
            ub = date_base.get(r["date"], 0.5)
            exp.append(ub if r["dir"] == "看涨" else 1 - ub)
        b = sum(exp) / m * 100
        avg = sum(r[key_ret] for r in rs) / m
        pw = [abs(r[key_ret]) for r in rs if r[key_correct]]
        pl = [abs(r[key_ret]) for r in rs if not r[key_correct]]
        aw = sum(pw) / len(pw) if pw else 0
        al = sum(pl) / len(pl) if pl else 0
        expect = w / 100 * aw - (1 - w / 100) * al
        return m, w, b, w - b, avg, expect

    print(f"\n{'='*78}")
    print("市场中性检验：剔除沪深300涨跌后的超额收益表现")
    print(f"{'='*78}")

    # 1) 原始口径
    print("\n【原始口径】用个股绝对涨跌幅")
    for d in ("看涨", "看跌"):
        rs = [r for r in enriched if r["dir"] == d]
        s = stat(rs, "correct", "actual_pct")
        if s:
            print(f"  {d}: {s[0]:>7} 笔 ｜ 胜率 {s[1]:>5.1f}% ｜ 基准 {s[2]:>5.1f}% "
                  f"｜ 超额 {s[3]:+6.1f}pp ｜ 均值 {s[4]:+6.2f}% ｜ 期望 {s[5]:+6.2f}%")

    # 2) 市场中性口径
    print("\n【市场中性口径】用相对沪深300的超额收益")
    for d in ("看涨", "看跌"):
        rs = [r for r in enriched if r["dir"] == d]
        s = stat(rs, "correct_neutral", "excess")
        if s:
            print(f"  {d}: {s[0]:>7} 笔 ｜ 胜率 {s[1]:>5.1f}% ｜ 基准 {s[2]:>5.1f}% "
                  f"｜ 超额 {s[3]:+6.1f}pp ｜ 超额均值 {s[4]:+6.2f}% ｜ 期望 {s[5]:+6.2f}%")

    # 3) 结论
    bull_raw = stat([r for r in enriched if r["dir"] == "看涨"], "correct", "actual_pct")
    bull_neu = stat([r for r in enriched if r["dir"] == "看涨"], "correct_neutral", "excess")
    bear_raw = stat([r for r in enriched if r["dir"] == "看跌"], "correct", "actual_pct")
    bear_neu = stat([r for r in enriched if r["dir"] == "看跌"], "correct_neutral", "excess")

    print("\n" + "=" * 78)
    print("结论")
    print("=" * 78)
    print(f"  看涨：原始超额 {bull_raw[3]:+.1f}pp → 市场中性后 {bull_neu[3]:+.1f}pp")
    print(f"  看跌：原始超额 {bear_raw[3]:+.1f}pp → 市场中性后 {bear_neu[3]:+.1f}pp")
    if abs(bear_neu[3]) < abs(bear_raw[3]) * 0.5:
        print("\n  ⚠️ 看跌信号的超额收益在剔除大盘后大幅衰减 ——")
        print("     说明其\"优势\"主要来自回测期处于熊市（沪深300 -16.5%），")
        print("     而非模型真的有预测力。")
    if bull_neu[3] <= 0 and bear_neu[3] <= 0:
        print("\n  ⚠️ 市场中性后两个方向的超额都不为正 ——")
        print("     技术面方向预测在本回测窗口内没有可验证的正期望。")
        print("     平台应定位为趋势监控与研究参考，而非买卖信号。")


if __name__ == "__main__":
    main()
