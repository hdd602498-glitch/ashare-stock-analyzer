# -*- coding: utf-8 -*-
"""
warm_cache.py —— 预热K线缓存

用途：把常用标的的K线一次性抓下来存到本地，
      之后即使数据源被限流，平台仍能正常显示（标注为缓存数据）。

分批抓取，遵守限流：每批之间留冷却。

用法：python scripts/warm_cache.py [--market 港股] [--batch 15] [--cool 20]
"""
import argparse
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ifind_client as ic
import kline_cache
import market_ids as mid

ROOT = Path(__file__).resolve().parent.parent

# 常用标的清单（港股为主 + 用户关注的中概）
HK_CODES = [
    "00700", "09988", "03690", "09618", "01810", "09626", "01024", "09888",
    "09866", "09868", "02015", "09880", "09890", "02269", "02359", "01801",
    "06618", "09992", "06862", "01211", "00175", "02333", "00322", "02319",
    "06808", "00005", "02318", "00388", "01299", "00939", "00941", "00728",
    "03988", "01398", "02628", "00883", "00857", "00386", "01088", "02899",
    "01787", "01818", "01193", "01918", "02018", "02208", "09961", "09869",
    "06690", "06618", "00992", "00151", "06098", "03908", "01109", "00016",
]
ETF_CODES = ["513050", "513010", "513130", "159740", "513180", "513330",
             "513360", "513090", "159892", "159741", "513120"]
A_CODES = ["600977", "002739", "300750", "601318", "600519", "000001",
           "300059", "600036", "002558", "601899", "600900", "000858"]


def warm(codes, market, batch, cool, days=180):
    ok = skip = fail = 0
    t0 = time.time()
    for i, code in enumerate(codes):
        bars, meta = kline_cache.load(market, code)
        if bars and meta and not meta.get("stale"):
            skip += 1
            continue
        try:
            b, src = ic.daily_bars(code, "", days=days, market=market,
                                   max_seconds=40)
            if b and len(b) >= kline_cache.MIN_BARS:
                kline_cache.save(market, code, b, src)
                ok += 1
                print(f"  [{i+1}/{len(codes)}] {code} ✓ {len(b)}根 ({src})", flush=True)
            else:
                fail += 1
                print(f"  [{i+1}/{len(codes)}] {code} ✗ {src} ({len(b) if b else 0}根不完整)", flush=True)
        except Exception as e:
            fail += 1
            print(f"  [{i+1}/{len(codes)}] {code} ✗ {type(e).__name__}", flush=True)
        if (i + 1) % batch == 0:
            print(f"  —— {i+1}/{len(codes)} 完成，冷却 {cool}s 防限流 ——", flush=True)
            time.sleep(cool)
    print(f"✓ {market}: 成功{ok} 跳过{skip} 失败{fail}，用时{time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", default="港股")
    ap.add_argument("--batch", type=int, default=15)
    ap.add_argument("--cool", type=int, default=20)
    a = ap.parse_args()
    m = a.market
    codes = {"港股": HK_CODES, "ETF": ETF_CODES,
             "A股": A_CODES}.get(m, HK_CODES)
    warm(codes, m, a.batch, a.cool)
    print(kline_cache.stats())
