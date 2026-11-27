# -*- coding: utf-8 -*-
"""
update_hk_universe.py —— 用东财全市场港股重建港股/中概池

为什么要重建：
  原港股池是手工维护的 59 只常用标的 → 覆盖面太窄，
  「今日参考」「选股」在港股上常常一只都选不出来。
  东财港股全市场有 4745 只（fs=m:128+t:3,...），可以直接建全市场池。

数据：
  · 代码池 + 实时行情 + 资金流：东财 clist（fs=m:128+t:3,m:128+t:4,m:128+t:1,m:128+t:2）
  · 日线：东财 push2his（secid=116.<code>，前复权 180 根）
  · 特征：indicators.feature_snapshot（剔除当日未收盘K线）

用法：python scripts/update_hk_universe.py --workers 12
"""
import argparse
import pickle
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import indicators as ind
import market_ids as mid
import market_snapshot as ms

ROOT = Path(__file__).resolve().parent.parent
SNAP = ROOT / "data" / "hk_universe.pkl"

H = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}


def hk_code(code):
    return str(code).zfill(5)


def fetch_bars(code, days=180, tries=3):
    import requests
    secid = "116." + hk_code(code)
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=%s"
           "&fields1=f1,f2,f3,f4,f5,f6"
           "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
           "&klt=101&fqt=1&beg=0&end=20500101&lmt=%d" % (secid, days))
    last = None
    for t in range(tries):
        try:
            r = requests.get(url, headers=H, timeout=15)
            r.encoding = "utf-8"
            ks = (r.json().get("data") or {}).get("klines") or []
            out = []
            for k in ks:
                p = k.split(",")
                out.append({"date": p[0], "open": float(p[1]), "close": float(p[2]),
                            "high": float(p[3]), "low": float(p[4]),
                            "volume": float(p[5]), "amount": float(p[6])})
            return out, None
        except Exception as e:
            last = e
            time.sleep(0.6 * (t + 1))
    return [], str(last)[:120] if last else "fail"


def build(days=180, workers=12, verbose=True):
    # ① 全市场港股代码池（东财 m:128）
    if verbose:
        print("抓取港股全市场列表…", flush=True)
    rows = ms._page_all(ms.FS_HK)
    pool_meta = {}
    for raw in rows:
        it = ms._row(raw)
        code = str(it.get("f12") or "").strip()
        name = (it.get("f14") or "").strip()
        if not code or not name:
            continue
        if any(x in name for x in ("退",)) or len(code) != 5:
            continue
        def _f(k):
            try:
                v = it.get(k)
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None
        pool_meta[code] = {
            "name": name,
            "price": _f("f2"), "pct": _f("f3"),
            "turnover": _f("f8"), "vol_ratio": _f("f10"),
            "amount": _f("f6"),
            "main_net": _f("f62"), "main_pct": _f("f184"),
        }
    if verbose:
        print(f"  港股股票池 {len(pool_meta)} 只", flush=True)

    # ② 日线
    codes = list(pool_meta.keys())
    if verbose:
        print(f"抓取最近 {days} 根日线（{workers} 并发）…", flush=True)
    t0 = time.time()
    done = ok = 0
    errors = {}
    bars_map = {}

    def work(code):
        return code, fetch_bars(code, days=days)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for code, (bars, err) in ex.map(work, codes):
            done += 1
            if err and not bars:
                errors[err] = errors.get(err, 0) + 1
            if bars and len(bars) >= 60:
                ok += 1
            bars_map[code] = bars
            if verbose and done % 500 == 0:
                print(f"  {done}/{len(codes)} 成功{ok} ({time.time()-t0:.0f}s)", flush=True)

    # ③ 特征
    if verbose:
        print("计算技术指标…", flush=True)
    out = {}
    dates = set()
    for code in codes:
        bars = bars_map.get(code) or []
        if len(bars) < 60:
            continue
        bars = ind.cut_to_last_closed(bars)
        f = ind.feature_snapshot(bars)
        if not f:
            continue
        m = pool_meta[code]
        f["code"] = hk_code(code)
        f["name"] = m["name"]
        f["market"] = mid.MKT_HK
        f["market_label"] = mid.suffix_label(mid.MKT_HK)
        f["secid"] = "116." + hk_code(code)
        f["last_price"] = m.get("price")
        f["last_pct"] = m.get("pct")
        f["turnover"] = m.get("turnover")
        f["vol_ratio"] = m.get("vol_ratio")
        f["amount"] = m.get("amount")
        f["main_net"] = m.get("main_net")
        f["main_pct"] = m.get("main_pct")
        f["bars_count"] = len(bars)
        f["px_date"] = ""
        out[f["market"] + ":" + f["code"]] = f
        if f.get("date"):
            dates.add(f["date"])

    SNAP.parent.mkdir(parents=True, exist_ok=True)
    with open(SNAP, "wb") as fp:
        pickle.dump(out, fp, protocol=4)
    if verbose:
        d = max(dates) if dates else "—"
        print(f"✓ 港股池 {len(out)} 只 @ {d}，用时 {time.time()-t0:.0f}s → {SNAP}")
        if errors:
            print("  抓取错误分布:", errors)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=180)
    ap.add_argument("--workers", type=int, default=12)
    a = ap.parse_args()
    build(days=a.days, workers=a.workers)
