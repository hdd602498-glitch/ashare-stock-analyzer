# -*- coding: utf-8 -*-
"""
fast_backtest.py —— 回测（与线上模型共用同一份打分逻辑）

✅ 关键设计：**直接调用 predictor.analyze()**，不另写一套打分代码。
   这样回测结果就是线上模型的真实表现，不会出现"回测一套、实盘另一套"。

性能：向量化预计算指标（O(n)），再逐日喂给 analyze()，
       避免每个交易日重算整条指标链（原 backtest.py 的 O(n²) 问题）。

用法：
    python scripts/fast_backtest.py --days 120 --hold 5
"""
import argparse
import json
import math
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import numpy as np

import predictor as pred
import indicators as ind
import config

ROOT = config.ROOT
SRC_GZ = config.market_bars_gz()
OUT = config.DATA_DIR / "fast_backtest.json"

SKIP_NAME = ("ST", "退")
SKIP_PREFIX = ("920", "43", "83", "87")


# ── 向量化指标（与 indicators.feature_snapshot 同口径）────────
def _sma_arr(x, n):
    out = np.full(len(x), np.nan)
    if len(x) < n:
        return out
    c = np.cumsum(np.insert(x, 0, 0.0))
    out[n - 1:] = (c[n:] - c[:-n]) / n
    return out


def _ema_arr(x, n):
    out = np.empty(len(x))
    if len(x) == 0:
        return out
    k = 2.0 / (n + 1)
    e = x[0]
    out[0] = e
    for i in range(1, len(x)):
        e = x[i] * k + e * (1 - k)
        out[i] = e
    return out


def _macd_arr(close):
    dif = _ema_arr(close, 12) - _ema_arr(close, 26)
    dea = _ema_arr(dif, 9)
    return dif, dea, (dif - dea) * 2


def _rsi_arr(close, period=14):
    out = np.full(len(close), np.nan)
    if len(close) < period + 1:
        return out
    d = np.diff(close)
    g = np.where(d > 0, d, 0.0)
    l = np.where(d < 0, -d, 0.0)
    cg = np.cumsum(np.insert(g, 0, 0.0))
    cl = np.cumsum(np.insert(l, 0, 0.0))
    n = period + 1
    ag = (cg[n:] - cg[:-n]) / period
    al = (cl[n:] - cl[:-n]) / period
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = np.where(al > 0, ag / al, np.inf)
        out[n:] = 100 - 100 / (1 + rs)
    return out


def _kdj_arr(high, low, close, n=9):
    K = np.full(len(close), np.nan)
    D = np.full(len(close), np.nan)
    J = np.full(len(close), np.nan)
    if len(close) < n:
        return K, D, J
    k = d = 50.0
    for i in range(n - 1, len(close)):
        hh = high[i - n + 1:i + 1].max()
        ll = low[i - n + 1:i + 1].min()
        rsv = 50.0 if hh == ll else (close[i] - ll) / (hh - ll) * 100
        k = (2.0 / 3.0) * k + (1.0 / 3.0) * rsv
        d = (2.0 / 3.0) * d + (1.0 / 3.0) * k
        K[i], D[i], J[i] = k, d, 3 * k - 2 * d
    return K, D, J


def _atr_arr(high, low, close, period=14):
    out = np.full(len(close), np.nan)
    if len(close) < period + 1:
        return out
    tr = np.maximum(high[1:] - low[1:],
                    np.maximum(np.abs(high[1:] - close[:-1]),
                               np.abs(low[1:] - close[:-1])))
    cs = np.cumsum(np.insert(tr, 0, 0.0))
    n = period + 1
    out[n:] = (cs[n:] - cs[:-n]) / period
    return out


def _slope_arr(close, n=20):
    """斜率（%/日），与 ind.slope_pct 同口径"""
    out = np.full(len(close), np.nan)
    if len(close) < n:
        return out
    xs = np.arange(n)
    xm = xs.mean()
    denom = ((xs - xm) ** 2).sum()
    for i in range(n - 1, len(close)):
        seg = close[i - n + 1:i + 1]
        my = seg.mean()
        if my == 0:
            continue
        out[i] = ((xs - xm) * (seg - my)).sum() / denom / my * 100
    return out


def _vol_arr(close, n=20):
    out = np.full(len(close), np.nan)
    if len(close) < n + 1:
        return out
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.diff(close) / close[:-1]
    for i in range(n, len(close)):
        seg = r[i - n:i]
        out[i] = np.std(seg) * math.sqrt(252) * 100
    return out


def _ret_arr(close, n):
    out = np.full(len(close), np.nan)
    if len(close) > n:
        with np.errstate(divide="ignore", invalid="ignore"):
            out[n:] = (close[n:] / close[:-n] - 1) * 100
    return out


def build_arrays(close, high, low, vol):
    ma5 = _sma_arr(close, 5)
    ma10 = _sma_arr(close, 10)
    ma20 = _sma_arr(close, 20)
    ma60 = _sma_arr(close, 60)
    dif, dea, hist = _macd_arr(close)
    rsi = _rsi_arr(close, 14)
    K, D, J = _kdj_arr(high, low, close)
    atr = _atr_arr(high, low, close, 14)
    with np.errstate(divide="ignore", invalid="ignore"):
        vma5 = _sma_arr(vol, 5)
        vol_ratio = np.where(vma5 > 0, vol / vma5, np.nan)
        bias5 = (close / ma5 - 1) * 100
        bias20 = (close / ma20 - 1) * 100
        bias60 = (close / ma60 - 1) * 100
    slope = _slope_arr(close, 20)
    vola = _vol_arr(close, 20)
    ret5 = _ret_arr(close, 5)
    ret20 = _ret_arr(close, 20)

    align = np.full(len(close), "", dtype=object)
    ok = ~np.isnan(ma5) & ~np.isnan(ma10) & ~np.isnan(ma20)
    align[ok & (ma5 > ma10) & (ma10 > ma20)] = "多头排列"
    align[ok & (ma5 < ma10) & (ma10 < ma20)] = "空头排列"
    align[ok & (align == "")] = "均线纠缠"

    ma5_slope = np.full(len(close), np.nan)
    ma5_slope[1:] = ma5[1:] - ma5[:-1]
    prev_slope = np.full(len(close), np.nan)
    prev_slope[1:] = ma5_slope[:-1]
    ma5_turn = np.nan_to_num((prev_slope < 0) & (ma5_slope > 0),
                              nan=False).astype(bool)
    ma5_turn[:2] = False

    macd_state = np.full(len(close), "中性", dtype=object)
    v = ~np.isnan(dif) & ~np.isnan(dea)
    macd_state[v & (dif > dea)] = "多头区间"
    macd_state[v & (dif < dea)] = "空头区间"
    cu = v.copy(); cu[1:] = v[1:] & v[:-1]
    cu[1:] &= (dif[1:] > dea[1:]) & (dif[:-1] <= dea[:-1])
    macd_state[cu] = "金叉"
    cd = v.copy(); cd[1:] = v[1:] & v[:-1]
    cd[1:] &= (dif[1:] < dea[1:]) & (dif[:-1] >= dea[:-1])
    macd_state[cd] = "死叉"

    return dict(ma5=ma5, ma10=ma10, ma20=ma20, ma60=ma60, align=align,
                dif=dif, dea=dea, hist=hist, macd_state=macd_state,
                rsi=rsi, K=K, D=D, J=J, atr=atr, vol_ratio=vol_ratio,
                slope=slope, vola=vola, ret5=ret5, ret20=ret20,
                ma5_turn=ma5_turn, bias5=bias5, bias20=bias20, bias60=bias60)


def snapshot_at(A, i, close, amount):
    """把向量数组的第 i 位还原成 indicators.feature_snapshot 那种 dict"""
    def g(k):
        v = A[k][i]
        return None if (isinstance(v, float) and math.isnan(v)) else v
    return {
        "date": "", "close": float(close[i]),
        "ma5": g("ma5"), "ma10": g("ma10"), "ma20": g("ma20"), "ma60": g("ma60"),
        "bias5": g("bias5"), "bias20": g("bias20"), "bias60": g("bias60"),
        "macd_dif": g("dif"), "macd_dea": g("dea"), "macd_hist": g("hist"),
        "macd_state": g("macd_state"),
        "rsi14": g("rsi"), "kdj_k": g("K"), "kdj_d": g("D"), "kdj_j": g("J"),
        "atr14": g("atr"), "vol_ratio": g("vol_ratio"),
        "ma_align": g("align"), "ma5_turn_up": bool(A["ma5_turn"][i]),
        "slope20": g("slope"), "volatility20": g("vola"),
        "ret5": g("ret5"), "ret20": g("ret20"),
        "amount": float(amount[i]) if amount is not None else None,
        "bars_count": len(close),
    }


def load_all(limit=None):
    import gzip, csv
    store = {}
    if not SRC_GZ.exists():
        return store
    with gzip.open(SRC_GZ, "rt", encoding="utf-8") as f:
        for row in csv.reader(f):
            if len(row) < 9 or not row[0]:
                continue
            code, name = row[1], row[2]
            if any(x in name for x in SKIP_NAME) or code.startswith(SKIP_PREFIX):
                continue
            try:
                rec = (row[0], float(row[3]), float(row[5]), float(row[6]),
                       float(row[4]), float(row[7]), float(row[8]))
            except ValueError:
                continue
            store.setdefault(code, {"name": name, "rows": []})["rows"].append(rec)
    out = {}
    for code, st in store.items():
        st["rows"].sort(key=lambda r: r[0])
        out[code] = st
        if limit and len(out) >= limit:
            break
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=120)
    ap.add_argument("--hold", type=int, default=5)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--market", default="震荡")
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()

    t0 = time.time()
    allst = load_all(args.limit or None)
    print(f"载入 {len(allst)} 只股票 ({time.time()-t0:.1f}s)", flush=True)

    records = []
    for i, (code, st) in enumerate(allst.items()):
        rows = st["rows"]
        if len(rows) < 70:
            continue
        close = np.array([r[4] for r in rows], dtype=float)
        high = np.array([r[2] for r in rows], dtype=float)
        low = np.array([r[3] for r in rows], dtype=float)
        vol = np.array([r[5] for r in rows], dtype=float)
        amt = np.array([r[6] for r in rows], dtype=float)
        A = build_arrays(close, high, low, vol)
        start = max(60, len(rows) - args.days - args.hold)
        end = len(rows) - args.hold
        for t in range(start, end):
            feats = snapshot_at(A, t, close, amt)
            if not feats.get("close"):
                continue
            # ★ 复用线上模型：回测与实盘同一份打分逻辑
            p = pred.analyze(feats, market=args.market, amount=float(amt[t]),
                             hist=None)
            d = p.get("dir")
            if d not in ("看涨", "看跌"):
                continue
            base = close[t]
            fut = close[t + args.hold]
            if not base:
                continue
            apct = (fut / base - 1) * 100
            correct = (apct > 0) if d == "看涨" else (apct < 0)
            lo, hi = p["range_pct"]
            mid = (lo + hi) / 2
            records.append({
                "code": code, "name": st["name"], "date": rows[t][0],
                "dir": d, "conf": p["confidence"], "score": p["score"],
                "bull": p["bull"], "bear": p["bear"],
                "pred_lo": lo, "pred_hi": hi, "pred_mid": mid,
                "actual_pct": round(apct, 2), "correct": bool(correct),
                "err": round(apct - mid, 2),
            })
        if (i + 1) % 500 == 0:
            print(f"  {i+1}/{len(allst)}  信号 {len(records)}  ({time.time()-t0:.0f}s)",
                  flush=True)

    report(records, args.hold, args.out)


def market_neutral_check(records, hold):
    """
    市场中性检验：把个股收益减去同期沪深300收益，看超额是否还为正。

    ⚠️ 为什么必须做这个检验：
      回测期若处于熊市（沪深300 大跌），「看跌信号」会天然占优
      ——跌的时候本来就容易看对，与模型有没有预测力无关。
      剔除大盘后超额归零 = 模型只是吃到了熊市红利。
    """
    idx_path = config.idx300_json()
    if not idx_path.exists():
        print("\n[市场中性] 未找到沪深300数据，跳过")
        return None
    try:
        raw = json.loads(idx_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    idx = {x["d"]: float(x["c"]) for x in raw}
    ds = sorted(idx)
    pos = {d: i for i, d in enumerate(ds)}

    def idx_ret(date):
        i = pos.get(date)
        if i is None or i + hold >= len(ds):
            return None
        c0, c1 = idx[ds[i]], idx[ds[i + hold]]
        if not c0:
            return None
        return (c1 / c0 - 1) * 100

    enriched = []
    for r in records:
        ir = idx_ret(r["date"])
        if ir is None:
            continue
        r["idx_ret"] = ir
        r["excess"] = r["actual_pct"] - ir
        r["correct_neutral"] = (r["excess"] > 0) if r["dir"] == "看涨" else (r["excess"] < 0)
        enriched.append(r)
    if not enriched:
        return None

    by_day = defaultdict(list)
    for r in enriched:
        by_day[r["date"]].append(r["excess"] > 0)
    dbase = {d: sum(v) / len(v) for d, v in by_day.items()}

    def stat(rs, ckey, rkey):
        if not rs:
            return None
        m = len(rs)
        w = sum(1 for r in rs if r[ckey]) / m * 100
        exp = []
        for r in rs:
            ub = dbase.get(r["date"], 0.5)
            exp.append(ub if r["dir"] == "看涨" else 1 - ub)
        b = sum(exp) / m * 100
        avg = sum(r[rkey] for r in rs) / m
        return m, round(w, 1), round(b, 1), round(w - b, 1), round(avg, 2)

    # 大盘区间涨跌
    d0, d1 = ds[0], ds[-1]
    idx_chg = round((idx[d1] / idx[d0] - 1) * 100, 2) if idx[d0] else None

    print(f"\n{'='*74}\n市场中性检验（剔除沪深300涨跌）\n{'='*74}")
    out = {"index_change": idx_chg, "by_dir": {}}
    for d in ("看涨", "看跌"):
        rs = [r for r in enriched if r["dir"] == d]
        raw_s = stat(rs, "correct", "actual_pct")
        neu_s = stat(rs, "correct_neutral", "excess")
        if not raw_s or not neu_s:
            continue
        print(f"  {d}: 原始超额 {raw_s[3]:+6.1f}pp → 市场中性后 {neu_s[3]:+6.1f}pp "
              f"（中性超额均值 {neu_s[4]:+.2f}%）")
        out["by_dir"][d] = {"n": neu_s[0], "raw_excess": raw_s[3],
                            "neutral_excess": neu_s[3], "neutral_avg": neu_s[4]}
    if idx_chg is not None:
        out["index_change"] = idx_chg
        print(f"\n  参考：回测期沪深300 涨跌 {idx_chg:+.2f}%")
    if out["by_dir"]:
        vals = [v["neutral_excess"] for v in out["by_dir"].values()]
        if all(v <= 0 for v in vals):
            print("  ⚠️ 市场中性后两个方向的超额都不为正 —— 技术面方向预测无正期望。")
            out["verdict"] = "no_edge"
        elif any(v > 0 for v in vals):
            print("  ✓ 市场中性后仍有方向取得正超额。")
            out["verdict"] = "has_edge"
    return out


def report(records, hold, out_path):
    print(f"\n{'='*74}\n回测结果（持有 {hold} 日 · 与线上模型同一份逻辑）\n{'='*74}")
    if not records:
        print("无信号")
        return

    # ── 基准：按日期匹配的无条件上涨率 ────────────────────────
    # ⚠️ 关键：不能用「子集内实际上涨占比」当基准。
    #    对看涨信号，胜率(上涨占比)与该基准按定义完全相等 → 超额恒为 0。
    #    正确基准 = 同一天全样本的上涨占比（当日"随便猜"的胜率）。
    by_day = defaultdict(list)
    for r in records:
        by_day[r["date"]].append(r["actual_pct"] > 0)
    date_base = {d: sum(v) / len(v) for d, v in by_day.items()}

    def stat(rs):
        if not rs:
            return None
        m = len(rs)
        w = sum(1 for r in rs if r["correct"]) / m * 100
        exp = []
        for r in rs:
            ub = date_base.get(r["date"], 0.5)
            exp.append(ub if r["dir"] == "看涨" else 1 - ub)
        b = sum(exp) / m * 100
        a = sum(r["actual_pct"] for r in rs) / m
        pw = [abs(r["actual_pct"]) for r in rs if r["correct"]]
        pl = [abs(r["actual_pct"]) for r in rs if not r["correct"]]
        aw = sum(pw) / len(pw) if pw else 0
        al = sum(pl) / len(pl) if pl else 0
        pf = aw / al if al > 0 else 0
        expect = w / 100 * aw - (1 - w / 100) * al
        mae = sum(abs(r["err"]) for r in rs) / m
        return dict(n=m, winrate=round(w, 1), baseline=round(b, 1),
                    excess=round(w - b, 1), avg=round(a, 2), pf=round(pf, 2),
                    expectancy=round(expect, 2), mae=round(mae, 2))

    overall = stat(records)
    n = overall["n"]
    print(f"总信号 {n} ｜ 方向胜率 {overall['winrate']}% ｜ 当日基准 {overall['baseline']}% "
          f"｜ 超额 {overall['excess']:+}pp ｜ 平均 {overall['avg']:+}%"
          f" ｜ 盈亏比 {overall['pf']} ｜ 期望 {overall['expectancy']:+}%"
          f" ｜ 幅度MAE {overall['mae']}%")

    print("\n分方向：")
    by_dir = defaultdict(list)
    for r in records:
        by_dir[r["dir"]].append(r)
    dir_stats = {}
    for d, rs in sorted(by_dir.items(), key=lambda kv: str(kv[0])):
        st = stat(rs)
        print(f"  {d}: {st['n']:>7} 笔 ｜ 胜率 {st['winrate']:>5.1f}% "
              f"｜ 基准 {st['baseline']:>5.1f}% ｜ 超额 {st['excess']:+6.1f}pp "
              f"｜ 均值 {st['avg']:+6.2f}% ｜ 盈亏比 {st['pf']:.2f} "
              f"｜ 期望 {st['expectancy']:+6.2f}%")
        dir_stats[d] = st

    print("\n分置信度档（检验置信度单调性）：")
    conf_stats = []
    for lo, hi in [(0, 40), (40, 55), (55, 70), (70, 85), (85, 100)]:
        rs = [r for r in records if lo <= r["conf"] < hi]
        if not rs:
            continue
        st = stat(rs)
        print(f"  {lo:>3}-{hi:<3}%: {st['n']:>7} 笔 ｜ 胜率 {st['winrate']:>5.1f}% "
              f"｜ 基准 {st['baseline']:>5.1f}% ｜ 超额 {st['excess']:+6.1f}pp "
              f"｜ 均值 {st['avg']:+6.2f}% ｜ 期望 {st['expectancy']:+6.2f}%")
        conf_stats.append(dict(lo=lo, hi=hi, **st))

    print("\n分时段（检验稳定性）：")
    dates = sorted({r["date"] for r in records})
    time_stats = []
    if len(dates) >= 4:
        q = len(dates) // 2
        for label, rs in (("前半段", [r for r in records if r["date"] < dates[q]]),
                          ("后半段", [r for r in records if r["date"] >= dates[q]])):
            if rs:
                st = stat(rs)
                print(f"  {label}: {st['n']:>7} 笔 ｜ 胜率 {st['winrate']:>5.1f}% "
                      f"｜ 基准 {st['baseline']:>5.1f}% ｜ 超额 {st['excess']:+6.1f}pp "
                      f"｜ 均值 {st['avg']:+6.2f}% ｜ 期望 {st['expectancy']:+6.2f}%")
                time_stats.append(dict(label=label, **st))

    res = {"n": n, "winrate": overall["winrate"], "avg": overall["avg"],
           "mae": overall["mae"], "baseline_up": overall["baseline"],
           "excess": overall["excess"], "pf": overall["pf"],
           "expectancy": overall["expectancy"], "hold": hold,
           "by_dir": dir_stats, "by_conf": conf_stats, "by_period": time_stats}
    Path(out_path).write_text(json.dumps(res, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    print(f"\n已保存 → {out_path}")

    # 逐笔明细（供 factor_mining 做分组挖掘）
    detail = Path(out_path).with_name("backtest_trades.jsonl")
    with open(detail, "w", encoding="utf-8") as fp:
        for r in records:
            fp.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"逐笔明细 → {detail}")

    # 校验：看涨子集的胜率与基准必须能分开（防止基准算法写死成同一值）
    bull_rs = by_dir.get("看涨", [])
    if bull_rs:
        w_direct = sum(1 for r in bull_rs if r["actual_pct"] > 0) / len(bull_rs)
        b_direct = sum(date_base.get(r["date"], 0.5) for r in bull_rs) / len(bull_rs)
        print(f"\n[校验] 看涨子集：直接算胜率 {w_direct:.4f} vs 基准 {b_direct:.4f} "
              f"（两者应不同，若完全相等说明基准算法有 bug）")

    # ── 市场中性检验 ─────────────────────────────────────────
    neutral = market_neutral_check(records, hold)
    if neutral:
        res["market_neutral"] = neutral
        Path(out_path).write_text(json.dumps(res, ensure_ascii=False, indent=1),
                                  encoding="utf-8")


if __name__ == "__main__":
    main()
