# -*- coding: utf-8 -*-
"""test_hk.py —— 港股全链路自检"""
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import server

HK = ["00700", "09988", "03690", "01810", "02015", "09866", "01024", "09626"]

if __name__ == "__main__":
    print("=== 港股 ===")
    ok = 0
    for code in HK:
        t = time.time()
        try:
            r = server.analyze_stock(code, "", market="港股")
            if "error" in r:
                print(f"  {code:<8} ERR {r['error']}")
            else:
                ok += 1
                rt = r["realtime"]
                print(f"  {r['name']:<14} {r['prediction']['dir']} {r['prediction']['confidence']:>3}% "
                      f"| 价{rt.get('最新价')} {rt.get('涨跌幅')}% "
                      f"| K线{r['bars_count']}根 src={r['source']} | 新闻{len(r['news'])} "
                      f"| {time.time()-t:.1f}s")
        except Exception as e:
            print(f"  {code:<8} EXC {type(e).__name__}: {e}")
        time.sleep(0.8)
    print(f"  → {ok}/{len(HK)} 成功")
