# -*- coding: utf-8 -*-
"""
backtest.py —— 预测模型的历史回测验证（参考实现 / 交叉校验用）

⚠️ 日常请用 `fast_backtest.py`：
   本文件每个交易日都重算完整指标链（O(n²)），4200 只 × 120 天要跑几十分钟；
   fast_backtest.py 用 numpy 向量化预计算（O(n)），约 10 分钟跑完全市场。
   两者口径一致（都调用 predictor.analyze），
   fast_backtest 跑完后可用本脚本抽样交叉校验，确认结果可复现。

方法：逐日遍历（walk-forward），每个交易日只使用该日之前的数据生成特征，
      再看未来 N 日的实际收益。无未来函数。

用法：python scripts/backtest.py --days 120 --hold 5
"""
import argparse
import gzip
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import indicators as ind
import predictor as pred
import config

ROOT = config.ROOT
SRC_GZ = config.market_bars_gz()
OUT = config.DATA_DIR / "backtest_result.json"

SKIP_NAME = ("ST", "退")
SKIP_PREFIX = ("920", "43", "83", "87")


def load_all(limit_stocks=None):
    """读全市场日线 → {code: {name, bars:[(date,o,h,l,c,v)]}}"""
    store = {}
    if not SRC_GZ.exists():
        return store
    with gzip.open(SRC_GZ, "rt", encoding="utf-8") as f:
        for row in csv.reader(f):
            if len(row) < 9 or not row[0]:
                continue
            code = row[1]
            name = row[2]
            if any(x in name for x in SKIP_NAME) or code.startswith(SKIP_PREFIX):
                continue
            try:
                rec = (row[0], float(row[3]), float(row[5]), float(row[6]),
                       float(row[4]), float(row[7]))
            except ValueError:
                continue
            store.setdefault(code, {"name": name, "bars": []})["bars"].append(rec)
    out = {}
    for code, st in store.items():
        st["bars"].sort(key=lambda r: r[0])
        out[code] = st
        if limit_stocks and len(out) >= limit_stocks:
            break
    return out


def bars_to_dicts(rows):
    return [{"date": d, "open": o, "high": h, "low": l, "close": c, "volume": v}
            for d, o, h, l, c, v in rows]


def run(days=120, hold=5, min_conf=0, market="震荡", limit_stocks=None):
    """
    逐日回测。
    对每只票，在窗口内每个交易日 t（需至少 60 根历史）生成一次预测，
    看 t+hold 日的涨跌幅。
    """
    allst = load_all()
    print(f"载入 {len(allst)} 只股票", flush=True)
    records = []
    for i, (code, st) in enumerate(allst.items()):
        rows = st["bars"]
        if len(rows) < 60 + hold:
            continue
        # 只回测最近 days 个交易日
        start = max(60, len(rows) - days - hold)
        for t in range(start, len(rows) - hold):
            hist = bars_to_dicts(rows[:t + 1])
            f = ind.feature_snapshot(hist)
            if not f or not f.get("close"):
                continue
            p = pred.analyze(f, market=market, amount=None, hist=None)
            if p.get("dir") not in ("看涨", "看跌"):
                continue
            if p.get("confidence", 0) < min_conf:
                continue
            base = rows[t][4]                       # 信号日收盘
            future = rows[t + hold][4]
            if not base:
                continue
            actual_pct = (future / base - 1) * 100
            d = p["dir"]
            correct = (actual_pct > 0) if d == "看涨" else (actual_pct < 0)
            # 幅度对比：预测区间 [lo, hi]，看实际是否落在区间附近
            lo, hi = p["range_pct"]
            pred_mid = (lo + hi) / 2
            records.append({
                "code": code, "name": st["name"], "date": rows[t][0],
                "dir": d, "conf": p["confidence"], "score": p["score"],
                "pred_lo": lo, "pred_hi": hi, "pred_mid": pred_mid,
                "actual_pct": round(actual_pct, 2),
                "correct": bool(correct),
                "err": round(actual_pct - pred_mid, 2),
            })
        if (i + 1) % 500 == 0:
            print(f"  {i+1}/{len(allst)}  信号 {len(records)}", flush=True)
    return records


def report(records, hold):
    print(f"\n{'='*68}\n回测结果（持有 {hold} 日）\n{'='*68}")
    if not records:
        print("无信号")
        return {}
    n = len(records)
    wins = sum(1 for r in records if r["correct"])
    winrate = wins / n * 100
    avg = sum(r["actual_pct"] for r in records) / n
    err = sum(abs(r["err"]) for r in records) / n
    print(f"总信号 {n} ｜ 方向胜率 {winrate:.1f}% ｜ 平均实际涨跌 {avg:+.2f}% ｜ 幅度平均误差 {err:.2f}%")

    # 分方向
    print("\n分方向：")
    by_dir = defaultdict(list)
    for r in records:
        by_dir[r["dir"]].append(r)
    dir_stats = {}
    for d, rs in by_dir.items():
        w = sum(1 for r in rs if r["correct"]) / len(rs) * 100
        a = sum(r["actual_pct"] for r in rs) / len(rs)
        print(f"  {d}: {len(rs)} 笔 ｜ 胜率 {w:.1f}% ｜ 均值 {a:+.2f}%")
        dir_stats[d] = {"n": len(rs), "winrate": round(w, 1), "avg": round(a, 2)}

    # 分置信度档 —— 检验置信度是否单调
    print("\n分置信度档（检验置信度有效性）：")
    buckets = [(0, 50), (50, 65), (65, 75), (75, 85), (85, 100)]
    conf_stats = []
    for lo, hi in buckets:
        rs = [r for r in records if lo <= r["conf"] < hi]
        if not rs:
            continue
        w = sum(1 for r in rs if r["correct"]) / len(rs) * 100
        a = sum(r["actual_pct"] for r in rs) / len(rs)
        print(f"  {lo}-{hi}%: {len(rs):5d} 笔 ｜ 胜率 {w:5.1f}% ｜ 均值 {a:+.2f}%")
        conf_stats.append({"lo": lo, "hi": hi, "n": len(rs),
                           "winrate": round(w, 1), "avg": round(a, 2)})

    # 分日期（近期 vs 早期）—— 检验稳定性
    print("\n分时间段（检验稳定性）：")
    dates = sorted({r["date"] for r in records})
    if len(dates) >= 4:
        q = len(dates) // 2
        early = [r for r in records if r["date"] < dates[q]]
        late = [r for r in records if r["date"] >= dates[q]]
        for label, rs in (("前半段", early), ("后半段", late)):
            if rs:
                w = sum(1 for r in rs if r["correct"]) / len(rs) * 100
                a = sum(r["actual_pct"] for r in rs) / len(rs)
                print(f"  {label} ({dates[0]}~{dates[q-1]} / {dates[q]}~{dates[-1]}): "
                      f"{len(rs)} 笔 ｜ 胜率 {w:.1f}% ｜ 均值 {a:+.2f}%")

    return {"n": n, "winrate": round(winrate, 1), "avg": round(avg, 2),
            "mae": round(err, 2), "hold": hold,
            "by_dir": dir_stats, "by_conf": conf_stats}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=120)
    ap.add_argument("--hold", type=int, default=5)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    recs = run(days=args.days, hold=args.hold,
               limit_stocks=args.limit or None)
    res = report(recs, args.hold)
    if res:
        res["records_sample"] = recs[:200]
        OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n已保存 → {OUT}")


if __name__ == "__main__":
    main()
