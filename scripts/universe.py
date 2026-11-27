# -*- coding: utf-8 -*-
"""
universe.py —— 全市场特征快照

把「炒股网页」维护的 bt_bars_recent.csv.gz（全市场 4600+ 只日线）
预计算成每只票的关键指标快照，存成 pickle，供选股引擎秒级筛选。

构建：python scripts/universe.py --build
使用：from universe import load_universe
"""
import argparse
import csv
import gzip
import pickle
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config
import indicators as ind

ROOT = config.ROOT
SRC_GZ = config.market_bars_gz()
SNAP = config.DATA_DIR / "universe.pkl"

SKIP_NAME = ("ST", "退")
SKIP_PREFIX = ("920", "43", "83", "87")


def _read_rows():
    """读 csv.gz → {code: {name, rows:[(d,o,h,l,c,v,amt)]}}"""
    store = {}
    if not SRC_GZ.exists():
        return store
    with gzip.open(SRC_GZ, "rt", encoding="utf-8") as f:
        for row in csv.reader(f):
            if len(row) < 9 or not row[0]:
                continue
            code = row[1]
            st = store.setdefault(code, {"name": row[2], "rows": []})
            try:
                st["rows"].append((row[0], float(row[3]), float(row[5]), float(row[6]),
                                   float(row[4]), float(row[7]), float(row[8])))
            except ValueError:
                continue
    return store


def build():
    """构建特征快照 → data/universe.pkl"""
    print("读取全市场日线缓存…", flush=True)
    store = _read_rows()
    print(f"  {len(store)} 只股票", flush=True)
    snap = {}
    for i, (code, st) in enumerate(store.items()):
        name = st["name"] or ""
        if any(x in name for x in SKIP_NAME) or code.startswith(SKIP_PREFIX):
            continue
        rows = st["rows"]
        if len(rows) < 60:
            continue
        rows.sort(key=lambda r: r[0])
        rows = rows[-250:]
        bars = [{"date": d, "open": o, "high": h, "low": l, "close": c,
                 "volume": v, "amount": a} for d, o, h, l, c, v, a in rows]
        f = ind.feature_snapshot(bars)
        if not f:
            continue
        f["code"] = code
        f["name"] = name
        # 扩展：近20日涨幅排名用、成交额趋势
        f["bars_count"] = len(bars)
        snap[code] = f
        if (i + 1) % 1000 == 0:
            print(f"  {i+1}/{len(store)}", flush=True)
    SNAP.parent.mkdir(parents=True, exist_ok=True)
    with open(SNAP, "wb") as fp:
        pickle.dump(snap, fp, protocol=4)
    print(f"✓ 完成：{len(snap)} 只 → {SNAP}", flush=True)
    return snap


_CACHE = None


def load_universe():
    """载入快照（内存缓存）

    ⚠️ 轻量版降级：全市场日线缓存不在时返回空快照，
       个股分析照常可用（名称解析走东财搜索接口），只是选股/回测不可用。
    """
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    if not SNAP.exists():
        if not SRC_GZ.exists():
            print("⚠ 未找到全市场日线缓存：选股/回测不可用（个股分析不受影响）",
                  flush=True)
            _CACHE = {}
            return _CACHE
        print("⚠ 未找到 universe.pkl，正在构建…", flush=True)
        _CACHE = build()
        return _CACHE
    with open(SNAP, "rb") as fp:
        _CACHE = pickle.load(fp)
    return _CACHE


def has_snapshot():
    """全市场快照文件是否已构建（未构建时为 False）"""
    return SNAP.exists()


def universe_date():
    """快照对应的数据日期"""
    u = load_universe()
    if not u:
        return None
    dates = [f.get("date") for f in u.values() if f.get("date")]
    return max(dates) if dates else None


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", action="store_true")
    args = ap.parse_args()
    if args.build:
        build()
    else:
        u = load_universe()
        d = universe_date()
        print(f"已载入 {len(u)} 只，数据日期 {d}")
        if u:
            sample = list(u.values())[0]
            print("样例:", {k: sample[k] for k in
                             ("code", "name", "close", "ma5", "bias5", "macd_state",
                              "vol_ratio", "rsi14", "slope20") if k in sample})
