# -*- coding: utf-8 -*-
"""
build_hk_industry.py —— 建「港股行业标签库」

为什么需要自建：
  东财的港股行业分类只在**个股 F10 接口**里（datacenter RPT_HKF10_INFO_ORGPROFILE
  的 BELONG_INDUSTRY），没有"按行业列出成分股"的接口；
  而 push2 的 clist 板块市场（m:124）对连续翻页限流严重，拿不到港股行业板块。

  所以做法是：把港股池里每只票的行业标签**一次性抓下来存本地**，
  之后就能在本地按行业做横截面（板块涨跌、板块内排名、板块资金流），
  不再依赖任何会被限流的接口。

输出：data/hk_industry.json  {code: {"name": 行业名, "ind": 四级行业路径}}

用法：python scripts/build_hk_industry.py [--workers 16]
"""
import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "hk_industry.json"
SNAP = ROOT / "data" / "hk_universe.pkl"

H = {"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"}


def fetch(code, tries=2):
    import requests
    u = ("https://datacenter-web.eastmoney.com/api/data/v1/get"
         "?reportName=RPT_HKF10_INFO_ORGPROFILE&columns=ALL"
         "&filter=(SECUCODE%3D%22" + code + ".HK%22)"
         "&pageNumber=1&pageSize=1&source=WEB&client=WEB")
    for t in range(tries):
        try:
            r = requests.get(u, headers=H, timeout=20)
            r.encoding = "utf-8"
            data = ((r.json() or {}).get("result") or {}).get("data") or []
            if data:
                return code, {"name": data[0].get("BELONG_INDUSTRY") or "",
                              "ind": data[0].get("INDUSTRY_TYPE") or ""}
            return code, None
        except Exception:
            time.sleep(0.5 * (t + 1))
    return code, None


def build(workers=16, verbose=True):
    import pickle
    if not SNAP.exists():
        print("⚠ 找不到港股池，请先运行 python scripts\\update_hk_universe.py")
        return {}
    with open(SNAP, "rb") as fp:
        pool = pickle.load(fp)
    codes = sorted({v.get("code") for v in pool.values() if v.get("code")})
    # 复用已有
    old = {}
    if OUT.exists():
        try:
            old = json.loads(OUT.read_text(encoding="utf-8"))
        except Exception:
            old = {}
    todo = [c for c in codes if c not in old]
    if verbose:
        print(f"港股池 {len(codes)} 只，已有标签 {len(codes) - len(todo)} 只，"
              f"待抓 {len(todo)} 只（{workers} 并发）", flush=True)
    t0 = time.time()
    done = 0
    res = dict(old)
    if todo:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for code, v in ex.map(fetch, todo):
                done += 1
                if v:
                    res[code] = v
                if verbose and done % 200 == 0:
                    print(f"  {done}/{len(todo)} 用时 {time.time()-t0:.0f}s", flush=True)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    if verbose:
        ind = {}
        for v in res.values():
            if v.get("name"):
                ind[v["name"]] = ind.get(v["name"], 0) + 1
        print(f"✓ 港股行业标签库 {len(res)} 只，用时 {time.time()-t0:.0f}s → {OUT}")
        print("  行业数:", len(ind))
        for k, n in sorted(ind.items(), key=lambda x: -x[1])[:12]:
            print("    %-10s %d 只" % (k, n))
    return res


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=16)
    a = ap.parse_args()
    build(workers=a.workers)
