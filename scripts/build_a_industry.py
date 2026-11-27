# -*- coding: utf-8 -*-
"""
build_a_industry.py —— 建「A股行业板块成分库」

为什么需要自建（和港股同理由）：
  东财 push2 的 clist 对**连续翻页/连续请求**会按 IP 限流（实测 RemoteDisconnected），
  而「某只票属于哪个板块 + 这个板块里有哪些票」正是板块共振判断的必需输入。
  把成分表**一次性抓下来存本地**，之后运行时不再依赖会被限流的接口。

数据源：
  · 板块列表 → push2 clist fs=m:90+t:2（行业板块，496 个）
  · 成分股   → push2 clist fs=b:BKxxxx（分页）
  · 个股归属 → 同一份成分表反查（一只票可能属于多个行业板块，取最细的那个）

输出：data/a_industry.json
  {
    "ts": "2026-11-25 10:00:00",
    "boards": {
      "BK1222": {"name": "影视院线", "members": ["600977", ...], "n": 18},
      ...
    },
    "stock_boards": {"600977": [["BK1222","影视院线",18], ["BK1299","影视动漫制作",14]], ...},
    "stock_board": {"600977": "BK1222", ...}     # 主板块（选板口径见 sector.pick_board）
  }

用法：python scripts/build_a_industry.py [--workers 4] [--pages 6]
  · 断点续跑：已抓到的板块会跳过（--force 可强制重来）
  · 限流容忍：每页换域名重试 + 完整性校验，失败板块记录在 "failed" 里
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
OUT = ROOT / "data" / "a_industry.json"

BOARD_FS = "m:90+t:2"          # 东财行业板块
BOARD_FIELDS = "f12,f14"       # 板块代码、板块名
MEMBER_FIELDS = "f12,f14,f3"   # 成分代码、名称、涨跌幅
MEMBER_PZ = 100


def _load(p):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def fetch_boards(tries=6):
    """
    行业板块列表 → {板块名: BK代码}

    ⚠️ 优先复用本地缓存 data/sector_boards.json：
       那里已经有完整的 496 个板块（板块代码 BKxxxx 是稳定的，不随行情变），
       而现打东财 clist 翻页经常中途被限流（实测只拿到 300 个）。
    """
    disk = _load(ROOT / "data" / "sector_boards.json")
    cached = ((disk.get(BOARD_FS) or {}).get("map") or {})
    out = {}
    for name, v in cached.items():
        c = (v or {}).get("code")
        if c:
            out[name] = c
    if len(out) >= 400:
        print(f"✓ 复用本地板块列表缓存 {len(out)} 个板块")
        return out

    # 缓存不全 → 现抓（补齐缺的）
    import market_snapshot as ms
    for pn in range(1, 8):          # 496 个板块 / 100 一页 ≈ 5 页
        rows, total = ms.clist_page(pn, BOARD_FS, BOARD_FIELDS, pz=100, tries=tries)
        for r in rows:
            code, name = r.get("f12"), r.get("f14")
            if code and name:
                out[name] = code
        if total and len(out) >= total:
            break
        time.sleep(0.4)
    return out


def fetch_members(bk, max_pages=6, tries=4):
    """板块成分 → [代码...]"""
    import market_snapshot as ms
    out = []
    seen = set()
    for pn in range(1, max_pages + 1):
        rows, total = ms.clist_page(pn, "b:" + bk, MEMBER_FIELDS,
                                    pz=MEMBER_PZ, tries=tries)
        if not rows:
            break
        for r in rows:
            c = r.get("f12")
            if c and c not in seen:
                seen.add(c)
                out.append(c)
        if total and len(out) >= total:
            break
        time.sleep(0.25)
    return out


def _one(args):
    """抓一个板块的成分（供线程池用）"""
    name, bk = args
    try:
        mem = fetch_members(bk)
        if mem:
            return (name, bk, mem, "")
        return (name, bk, [], "成分取不到（限流）")
    except Exception as e:
        return (name, bk, [], type(e).__name__)


def build(workers=4, force=False, verbose=True):
    old = _load(OUT)
    boards = old.get("boards") or {}
    failed = old.get("failed") or {}
    ts = old.get("ts") or ""

    # ① 板块列表：**总是**取完整列表（fetch_boards 内部优先复用本地缓存，
    #    不会额外打东财）—— 否则上一轮只抓到一半时，本轮会以为列表就这么多，
    #    永远补不齐剩下的板块。
    name2bk = {v.get("name"): k for k, v in boards.items() if v.get("name")}
    try:
        fresh = fetch_boards()
        if fresh:
            name2bk = fresh
            if verbose:
                print(f"✓ 行业板块列表 {len(name2bk)} 个", flush=True)
    except Exception as e:
        if verbose:
            print(f"⚠ 板块列表取不到（{type(e).__name__}），"
                  f"沿用本地缓存 {len(name2bk)} 个", flush=True)
    if not name2bk:
        print("✗ 没有行业板块列表，无法建库")
        return {}

    todo = [(n, bk) for n, bk in name2bk.items()
            if force or not (boards.get(bk, {}).get("members"))]
    if verbose:
        print(f"板块 {len(name2bk)} 个，已有成分 {len(name2bk) - len(todo)} 个，"
              f"待抓 {len(todo)} 个（{workers} 并发）", flush=True)

    t0 = time.time()
    done = 0
    # 多轮重试：限流是 IP 级的，第一轮失败的板块在下一轮（域名池轮过一圈后）
    # 通常就能取到。最多 4 轮。
    for rnd in range(1, 5):
        todo = [(n, bk) for n, bk in name2bk.items()
                if not (boards.get(bk, {}).get("members"))]
        if not todo:
            break
        if verbose:
            print(f"── 第 {rnd} 轮：待抓 {len(todo)} 个板块 ──", flush=True)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for name, bk, mem, err in ex.map(_one, todo):
                done += 1
                if mem:
                    boards[bk] = {"name": name, "members": mem, "n": len(mem)}
                    failed.pop(bk, None)
                else:
                    failed[bk] = err
                if verbose and done % 25 == 0:
                    print(f"  {done}/{len(todo)} 已抓 {len(boards)} 个板块 "
                          f"用时 {time.time()-t0:.0f}s", flush=True)
                # 断点续跑：每 25 个存一次
                if done % 25 == 0:
                    _save(OUT, {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                "boards": boards, "failed": failed,
                                "stock_boards": _reverse(boards),
                                "stock_board": _primary(boards)})
        if verbose and len(boards) == len(name2bk):
            break
        time.sleep(3.0)   # 让限流窗口缓一缓再打下一轮

    sb = _reverse(boards)
    _save(OUT, {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "boards": boards, "failed": failed,
                "stock_boards": sb, "stock_board": _primary(boards)})
    if verbose:
        print(f"✓ A股行业成分库：{len(boards)} 个板块 / {len(sb)} 只票，"
              f"用时 {time.time()-t0:.0f}s → {OUT}")
        if failed:
            print(f"  ⚠ {len(failed)} 个板块没抓到（限流），重跑本脚本会补齐："
                  f"{list(failed.values())[:3]}")
    return boards


def _reverse(boards):
    """
    成分表反查：一只票 → 它所属的**所有**板块
      {code: [[BK代码, 板块名, 成分数], ...]}
    ⚠️ 一只票会同时属于多个层级（601899 → 铜17 / 工业金属58 / 有色金属146），
       到底用哪个板块做「共振」判断，由 sector.py 的 pick_board() 按口径选，
       这里保留全部，不做取舍。
    """
    out = {}
    for bk, v in boards.items():
        n = v.get("n") or len(v.get("members") or [])
        name = v.get("name") or ""
        for c in v.get("members") or []:
            out.setdefault(c, []).append([bk, name, n])
    for c in out:
        out[c].sort(key=lambda x: x[2])
    return out


def _primary(boards):
    """兼容字段：只留一个主板块（选板规则与 sector.pick_board 一致）"""
    out = {}
    for c, lst in _reverse(boards).items():
        best = None
        for bk, name, n in lst:
            if 20 <= n <= 120:
                cand = (0, -n, bk)
            else:
                dist = (20 - n) if n < 20 else (n - 120)
                cand = (1, dist, bk)
            if best is None or cand < best:
                best = cand
        if best:
            out[c] = best[2]
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    build(workers=a.workers, force=a.force)
