# -*- coding: utf-8 -*-
"""
update_universe.py —— 用网络重建 A 股全市场特征快照（更新到昨收）

为什么要重写：
  原来 universe.pkl 依赖上游静态 CSV（bt_bars_recent.csv.gz），
  数据停在 2026-11-09 → 选股结果滞后 10 天，没法验证「筛出来的票今天涨没涨」。

  现在改成：**直接从东财抓全市场日线**（并发 ~8~12，4200+ 只约 2~4 分钟），
  每次重建都拿到昨收为止的最新数据。

写出的 universe.pkl 字段与原版一致，另外多带：
  · last_price / last_pct / vol_ratio / turnover → 今日实时快照（东财 clist）
  · close / date → 昨收价与昨收日（筛选的技术面基准）

用法：
  python scripts/update_universe.py            # 重建（默认 12 并发）
  python scripts/update_universe.py --workers 8
  python scripts/update_universe.py --live     # 同时刷新今日实时快照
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
import market_snapshot as ms

ROOT = Path(__file__).resolve().parent.parent
SNAP = ROOT / "data" / "universe.pkl"

# 与 universe.py 一致：剔除 ST / 退市 / 北交所
SKIP_NAME = ("ST", "退")
SKIP_PREFIX = ("920", "43", "83", "87")

H = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}


def secid(code):
    return ("1." if code.startswith(("60", "68", "11", "13", "5")) else "0.") + code


def fetch_bars(code, days=180, tries=3):
    """东财日线（前复权）→ [(date,open,high,low,close,volume,amount)]"""
    import requests
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=%s"
           "&fields1=f1,f2,f3,f4,f5,f6"
           "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
           "&klt=101&fqt=1&beg=0&end=20500101&lmt=%d" % (secid(code), days))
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


# 抓取结果暂存（ex.map 里不能直接写回，闭包外用）
_BARS = {}


def _etf_features(verbose=True):
    """
    场内 ETF 的特征（放进 A 股快照里，用 market='ETF' 标记）。
    代码清单在 hk_universe.ETF_LIST；行情走腾讯批量（sh/sz 前缀）。
    """
    import market_ids as mid
    try:
        import hk_universe
    except Exception:
        return {}
    lst = hk_universe.ETF_LIST
    codes = [c.strip() for c in lst if c.strip()]
    out = {}
    if not codes:
        return out
    if verbose:
        print(f"  ETF {len(codes)} 只…", flush=True)
    live = ms.fetch_hk(codes)
    for code in codes:
        try:
            bars, _err = fetch_bars(code, days=180)
        except Exception:
            bars = []
        if not bars or len(bars) < 60:
            continue
        bars = ind.cut_to_last_closed(bars)
        f = ind.feature_snapshot(bars)
        if not f:
            continue
        lv = live.get(code) or {}
        f["code"] = code
        f["name"] = lv.get("name") or lst.get(code) or ""
        f["market"] = mid.MKT_ETF
        f["market_label"] = mid.suffix_label(mid.MKT_ETF)
        f["last_price"] = lv.get("price")
        f["last_pct"] = lv.get("pct")
        f["vol_ratio"] = lv.get("vol_ratio")
        f["turnover"] = lv.get("turnover")
        f["amount"] = lv.get("amount")
        f["bars_count"] = len(bars)
        out[code] = f
    return out


def build_with_bars(days=180, workers=12, live=True, verbose=True):
    """带缓存的 build（避免重复抓取）"""
    global _BARS
    if verbose:
        print("抓取全市场实时快照…", flush=True)
    snap = ms.fetch()
    rows = snap.get("rows") or {}
    pool = {}
    for code, v in rows.items():
        name = (v.get("name") or "").strip()
        if any(x in name for x in SKIP_NAME) or code.startswith(SKIP_PREFIX):
            continue
        pool[code] = name
    if verbose:
        print(f"  股票池 {len(pool)} 只（过滤 ST/退/北交所）", flush=True)

    codes = list(pool.keys())
    if verbose:
        print(f"抓取最近 {days} 根日线（{workers} 并发）…", flush=True)
    t0 = time.time()
    done = ok = 0
    errors = {}

    def work(code):
        return code, fetch_bars(code, days=days)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for code, (bars, err) in ex.map(work, codes):
            done += 1
            if err and not bars:
                errors[err] = errors.get(err, 0) + 1
            if bars and len(bars) >= 60:
                ok += 1
            _BARS[code] = (bars, err)
            if verbose and done % 500 == 0:
                print(f"  {done}/{len(codes)} 成功{ok} ({time.time()-t0:.0f}s)", flush=True)

    if verbose:
        print("计算技术指标…", flush=True)
    out = {}
    dates = set()
    for code in codes:
        bars, _err = _BARS.get(code, ([], None))
        if not bars or len(bars) < 60:
            continue
        # ⚠️ 剔除当日未完成的K线 → 基准价统一是「昨收」
        bars = ind.cut_to_last_closed(bars)
        f = ind.feature_snapshot(bars)
        if not f:
            continue
        f["code"] = code
        f["name"] = pool.get(code) or ""
        f["bars_count"] = len(bars)
        r = rows.get(code) or {}
        f["last_price"] = r.get("price")
        f["last_pct"] = r.get("pct")
        f["vol_ratio"] = r.get("vol_ratio")
        f["turnover"] = r.get("turnover")
        f["amount"] = r.get("amount")
        out[code] = f
        if f.get("date"):
            dates.add(f["date"])

    # ④ ETF（场内港股/中概 ETF）—— 属于 A 股市场口径，但单独标记
    out.update(_etf_features(verbose))

    SNAP.parent.mkdir(parents=True, exist_ok=True)
    with open(SNAP, "wb") as fp:
        pickle.dump(out, fp, protocol=4)
    if verbose:
        d = max(dates) if dates else "—"
        print(f"✓ 全市场快照 {len(out)} 只 @ {d}，用时 {time.time()-t0:.0f}s → {SNAP}")
        if errors:
            print("  抓取错误分布:", errors)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=180)
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--live", action="store_true", help="同时刷新今日实时快照（默认就会刷新）")
    a = ap.parse_args()
    build_with_bars(days=a.days, workers=a.workers)
