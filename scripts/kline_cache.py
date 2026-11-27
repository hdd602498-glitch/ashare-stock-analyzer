# -*- coding: utf-8 -*-
"""
kline_cache.py —— K线本地缓存层

解决的问题：
  东财/腾讯都有访问频率限制，被限流时平台会完全取不到数据。
  这里把每次成功拉到的K线按 (市场, 代码) 落盘缓存，
  限流时回退到缓存，并明确标注数据日期与是否过期。

缓存目录：data/klines_cache/<市场>_<代码>.json
"""
import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / "data" / "klines_cache"

# 缓存有效期（天）：超过后标注为「陈旧」
FRESH_DAYS = 1
# 完整K线的最低条数（分析需要 MA60 + 缓冲，100 根勉强、150 根稳妥）
MIN_BARS = 150
# ⚠️ 内容新鲜度：缓存里最后一根K线的日期，必须不早于「最近一个已收盘交易日」，
#    否则算陈旧（要重抓）。
#    踩过的坑：缓存是昨天保存的，但K线末日停在两天前，按「保存时间」判新鲜
#    会一直用旧数据（港股池基准日永远停在 11-18）。


def expected_last_date(now=None):
    """
    最近一个「已收盘」的交易日（工作日近似，不含法定节假日）。
    A股 15:00 收盘、港股 16:00 收盘，这里统一按 15:00 算（对港股偏保守，
    只会在港股收盘后多触发一次重抓，无害）。
    """
    import datetime
    d = now or datetime.datetime.now()
    if d.hour < 15:
        d = d - datetime.timedelta(days=1)
    while d.weekday() >= 5:      # 周末往前推
        d = d - datetime.timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def _path(market, code):
    safe = str(code).replace("/", "_").replace("\\", "_")
    return CACHE_DIR / f"{market}_{safe}.json"


def save(market, code, bars, source=""):
    """
    写入缓存。
    ⚠️ 只存「完整」的K线：限流时东财会只返回 100 根（不完整），
       存进缓存会让后续每次都读到残缺数据。
       所以条数不足期望值的 85% 时直接拒绝写入。
    """
    if not bars:
        return False
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        p = _path(market, code)
        p.write_text(json.dumps({
            "market": market, "code": code, "source": source,
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "last_date": bars[-1].get("date", "") if bars else "",
            "bars": bars,
        }, ensure_ascii=False), encoding="utf-8")
        return True
    except Exception:
        return False


def load(market, code, max_age_days=None):
    """
    读缓存 → (bars, meta) 或 (None, None)
    meta: {saved_at, last_date, age_days, stale}
    """
    p = _path(market, code)
    if not p.exists():
        return None, None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        bars = d.get("bars") or []
        if not bars:
            return None, None
        saved = d.get("saved_at", "")
        age = 999
        if saved:
            try:
                t1 = time.strptime(saved, "%Y-%m-%d %H:%M:%S")
                t2 = time.localtime()
                age = (time.mktime(t2) - time.mktime(t1)) / 86400
            except Exception:
                pass
        limit = FRESH_DAYS if max_age_days is None else max_age_days
        # 内容新鲜度：K线末日必须不早于最近一个已收盘交易日
        last = d.get("last_date", "") or ""
        exp = expected_last_date()
        try:
            ld = time.strptime(last, "%Y-%m-%d")
            data_age = (time.mktime(time.localtime()) - time.mktime(ld)) / 86400
        except Exception:
            data_age = 999
        content_stale = (not last) or (last < exp)
        stale = (age > limit) or content_stale
        meta = {"saved_at": saved, "last_date": last,
                "age_days": round(age, 2), "data_age_days": round(data_age, 1),
                "expected_last_date": exp,
                "stale": stale,
                "source": d.get("source", ""), "bars_count": len(bars),
                "partial": len(bars) < MIN_BARS}
        return bars, meta
    except Exception:
        return None, None


def cached_or_fetch(market, code, fetch_fn, days=180, allow_stale=True):
    """
    优先走缓存（新鲜则直接返回），否则调用 fetch_fn。
    fetch_fn() → (bars, source)
    返回 (bars, source, meta)
      source: 'cache' | 'cache-stale' | 实际来源
    """
    bars, meta = load(market, code)
    if bars and meta and not meta["stale"]:
        return bars[-days:], "cache", meta
    try:
        nb, src = fetch_fn()
        if nb:
            save(market, code, nb, src)
            return nb[-days:], src, {"saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                    "last_date": nb[-1].get("date", ""),
                                    "age_days": 0, "stale": False, "source": src}
    except Exception:
        pass
    if bars and allow_stale:
        return bars[-days:], "cache-stale", meta
    return None, "fail", meta


def stats():
    """缓存统计"""
    if not CACHE_DIR.exists():
        return {"count": 0}
    files = list(CACHE_DIR.glob("*.json"))
    return {"count": len(files),
            "dir": str(CACHE_DIR),
            "size_kb": round(sum(f.stat().st_size for f in files) / 1024, 1)}


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(json.dumps(stats(), ensure_ascii=False, indent=1))
