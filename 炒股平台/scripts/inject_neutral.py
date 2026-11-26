# -*- coding: utf-8 -*-
"""
inject_neutral.py —— 把市场中性检验结果写进 fast_backtest.json

供网页直接读取展示。
"""
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import config

ROOT = config.ROOT
RES = config.DATA_DIR / "fast_backtest.json"
TRADES = config.DATA_DIR / "backtest_trades.jsonl"
IDX = config.idx300_json()


def main():
    if not RES.exists() or not TRADES.exists():
        print("缺少回测结果文件")
        return
    res = json.loads(RES.read_text(encoding="utf-8"))
    hold = res.get("hold", 5)

    idx = {x["d"]: float(x["c"]) for x in json.loads(IDX.read_text(encoding="utf-8"))}
    ds = sorted(idx)
    pos = {d: i for i, d in enumerate(ds)}

    def idx_ret(date):
        i = pos.get(date)
        if i is None or i + hold >= len(ds):
            return None
        c0, c1 = idx[ds[i]], idx[ds[i + hold]]
        return (c1 / c0 - 1) * 100 if c0 else None

    enriched = []
    with open(TRADES, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            ir = idx_ret(r["date"])
            if ir is None:
                continue
            r["idx_ret"] = ir
            r["excess"] = r["actual_pct"] - ir
            r["correct_neutral"] = (r["excess"] > 0) if r["dir"] == "看涨" else (r["excess"] < 0)
            enriched.append(r)

    by_day = defaultdict(list)
    for r in enriched:
        by_day[r["date"]].append(r["excess"] > 0)
    dbase = {d: sum(v) / len(v) for d, v in by_day.items()}

    def stat(rs, ckey, rkey):
        m = len(rs)
        w = sum(1 for r in rs if r[ckey]) / m * 100
        exp = []
        for r in rs:
            ub = dbase.get(r["date"], 0.5)
            exp.append(ub if r["dir"] == "看涨" else 1 - ub)
        b = sum(exp) / m * 100
        avg = sum(r[rkey] for r in rs) / m
        return m, round(w, 1), round(b, 1), round(w - b, 1), round(avg, 2)

    # 大盘区间涨跌：只看【回测窗口】内的，不是全历史
    win_dates = sorted({r["date"] for r in enriched})
    idx_change = None
    if win_dates:
        d0, d1 = win_dates[0], win_dates[-1]
        i0, i1 = pos.get(d0), pos.get(d1)
        if i0 is not None and i1 is not None and idx[ds[i0]]:
            idx_change = round((idx[ds[i1]] / idx[ds[i0]] - 1) * 100, 2)

    out = {"index_change": idx_change,
           "window": [win_dates[0], win_dates[-1]] if win_dates else None,
           "by_dir": {}}
    for d in ("看涨", "看跌"):
        rs = [r for r in enriched if r["dir"] == d]
        raw = stat(rs, "correct", "actual_pct")
        neu = stat(rs, "correct_neutral", "excess")
        out["by_dir"][d] = {"n": neu[0], "raw_excess": raw[3],
                            "neutral_excess": neu[3], "neutral_avg": neu[4],
                            "raw_winrate": raw[1], "neutral_winrate": neu[1]}
    vals = [v["neutral_excess"] for v in out["by_dir"].values()]
    out["verdict"] = "has_edge" if any(v > 0 for v in vals) else "no_edge"

    res["market_neutral"] = out
    RES.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=1))
    print(f"\n已写入 {RES}")


if __name__ == "__main__":
    main()
