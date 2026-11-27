# -*- coding: utf-8 -*-
"""
refresh_hk.py —— 刷新港股/中概池的行情与指标

⚠️ 港股池现在是**全市场 3000+ 只**（不再是 59 只手工清单），
   所以必须走**批量接口**，逐只 requests 会跑 20 分钟。

用法：
  python scripts/refresh_hk.py                     # 全部刷新（价格批量 + 指标需重建）
  python scripts/refresh_hk.py --prices            # 只刷价格（批量，约 20 秒）
  python scripts/refresh_hk.py --rebuild           # 重建全市场特征（约 3.5 分钟）
  python scripts\refresh_hk.py --only 00700 09988   # 只刷指定港股

指标重建走 update_hk_universe.py（东财并发抓日线 + 重算特征）。
"""
import argparse
import pickle
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import indicators as ind
import market_ids as mid
import market_snapshot as ms

ROOT = Path(__file__).resolve().parent.parent
SNAP = ROOT / "data" / "hk_universe.pkl"


def refresh_prices(only=None):
    """批量刷新港股/ETF 的实时价格（腾讯 qt.gtimg.cn 一次 60 只）"""
    if not SNAP.exists():
        print("⚠ 找不到港股池，请先运行 python scripts\\update_hk_universe.py")
        return
    with open(SNAP, "rb") as fp:
        pool = pickle.load(fp)
    targets = [(k, v) for k, v in pool.items()
               if not only or v.get("code") in only or k in only]
    print(f"批量刷新 {len(targets)} 只的实时价格…", flush=True)
    t0 = time.time()
    ok = 0
    BATCH = 60
    for i in range(0, len(targets), BATCH):
        chunk = targets[i:i + BATCH]
        codes = [v.get("code") for _k, v in chunk if v.get("code")]
        live = ms.fetch_hk(codes)
        for _k, v in chunk:
            q = live.get(v.get("code")) or {}
            if q.get("price") is not None:
                v["last_price"] = q.get("price")
                v["last_pct"] = q.get("pct")
                v["amount"] = q.get("amount")
                v["turnover"] = q.get("turnover")
                v["vol_ratio"] = q.get("vol_ratio")
                v["px_date"] = q.get("date") or ""
                if q.get("name"):
                    v["name"] = q["name"]
                ok += 1
            else:
                # ⚠️ 没抓到新数据也要清掉旧值，否则会留下历史字符串导致前端比较报错
                v["last_price"] = None
                v["last_pct"] = None
                v["vol_ratio"] = None
                v["px_date"] = ""
        if (i // BATCH) % 8 == 0:
            print(f"  {i + len(chunk)}/{len(targets)} ({time.time() - t0:.0f}s)",
                  flush=True)
    with open(SNAP, "wb") as fp:
        pickle.dump(pool, fp, protocol=4)
    print(f"✓ 价格刷新完成：{ok}/{len(targets)} 只，用时 {time.time() - t0:.0f}s")


def rebuild(days=180, workers=12):
    """重建全市场特征（东财并发抓日线 + 重算指标）"""
    import update_hk_universe
    update_hk_universe.build(days=days, workers=workers)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*", help="只刷新指定代码")
    ap.add_argument("--prices", action="store_true", help="只刷价格（批量）")
    ap.add_argument("--rebuild", action="store_true", help="重建全市场特征快照")
    ap.add_argument("--workers", type=int, default=12)
    a = ap.parse_args()
    if a.rebuild:
        rebuild(workers=a.workers)
    else:
        refresh_prices(only=a.only)
