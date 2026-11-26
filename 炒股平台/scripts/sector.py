# -*- coding: utf-8 -*-
"""
sector.py —— 板块共振 / 板块内强弱

回答两个问题（用户原话：「是否有板块共振」「在板块里是否强势」）：
  ① 这只票所属的板块，今天整体是涨是跌？主力资金是在进还是在出？
  ② 这只票在板块里排第几？追趋势要买的是**板块里的强势股**。

════════════════════════════════════════════════════════════════════
数据策略：**成分表离线建库 + 运行时本地自算**
════════════════════════════════════════════════════════════════════
为什么不用「每次请求都打东财」：
  东财 push2 的 clist 是 **IP 级限流**（实测 38 个等效域名里同一时刻只有
  8 个可用，连续请求会被 RemoteDisconnected）。而板块判断的核心输入
  （谁属于哪个板块、板块里有哪些票）是**准静态**的，没必要每次现抓。

所以：
  · A股 行业板块成分表 → scripts/build_a_industry.py 一次性建库
                       → data/a_industry.json
  · 港股 行业标签库   → scripts/build_hk_industry.py 建库
                       → data/hk_industry.json
  · 运行时横截面     → 腾讯批量行情（限流宽松，实测 170 只 1 秒全中）
                       + 本地资金流文件（东财 datacenter，A 股全市场）

板块涨跌 = 成分股实时涨跌幅的等权平均
个股排名 = 该股在成分股里的涨跌幅排名
板块资金 = 成分股主力净额之和（东财 datacenter 全市场资金流，A 股可用）

⚠️ 诚实性：拿不到的数据一律显示「未知 / 不可用」，**不编造、不用 0 冒充**。
   港股的主力资金流在东财是 null（港股没有 A 股口径的主力净额），
   因此港股板块的资金项显示「该数据源不提供」，而不是显示 0。
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import market_snapshot as ms

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
BOARDS_CACHE = DATA / "sector_boards.json"
MEMBERS_CACHE = DATA / "sector_members.json"
A_IND_FILE = DATA / "a_industry.json"      # A股行业板块成分库
HK_IND_FILE = DATA / "hk_industry.json"    # 港股行业标签库

BOARDS_FS = {"A股": "m:90+t:2", "港股": "m:124", "ETF": "m:90+t:2"}
BOARD_FIELDS = "f12,f14,f3,f62,f184"
MEMBER_FIELDS = "f12,f14,f3,f62,f184"

BOARDS_TTL = 1800      # 板块列表缓存 30 分钟
MEMBERS_TTL = 300      # 成分股缓存 5 分钟

# ── 板块扫描的网络时间预算 ──────────────────────────────────
# ⚠️ 东财 push2 是 **IP 级限流**：实测 IP 被封时，5 个等效域名全部
#    「连接被意外关闭」，而 clist_page 每页会重试 8 次并递增退避，
#    板块列表 ×2 轮 + 龙头榜 ×20 个板块 = 实测能拖到 3 分钟以上。
#    所以：① 降重试降页数 ② 给整次扫描一个总预算 ③ 收盘后直接用缓存。
SCAN_BUDGET = 12          # 板块列表 + 龙头榜的总网络预算（秒）
BOARD_PAGE_TRIES = 3      # 每页重试次数（8 次在 IP 被封时纯属烧时间）
BOARD_MAX_PAGES = 2       # 每轮抓几页

_NET = {"deadline": 0.0, "force": False}  # 网络截止时间戳（0=不限）/ 是否强制刷新


def _net_left():
    """剩余网络预算（秒）；<= 0 表示已超时，应立即回退缓存"""
    if not _NET["deadline"]:
        return 999.0
    return _NET["deadline"] - time.time()


def _after_close(now=None):
    """是否已收盘（含周末）—— 收盘后板块数据一天内基本不变"""
    import datetime
    d = now or datetime.datetime.now()
    if d.weekday() >= 5:      # 周末
        return True
    return d.hour >= 15       # A股 15:00 收盘


def _boards_ts(market="A股"):
    """板块列表缓存里的**数据时间**（格式化字符串）——用于在页面标注新鲜度"""
    fs = BOARDS_FS.get(market, "m:90+t:2")
    ts = _cache["boards_ts"].get((market, fs, "f62"))
    if ts:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    return ""


_cache = {"boards": {}, "boards_ts": {}, "members": {}, "a_ind": None,
          "hk_ind": None, "live": {}}


def _load_json(p):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_json(p, obj):
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _f(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


# ══════════════════════════════════════════════════════════════
#  板块列表（东财：板块级涨跌幅 + 主力净额）
# ══════════════════════════════════════════════════════════════
def boards(market="A股", max_pages=8, pz=100, verbose=False, fid="f62"):
    """
    行业板块列表 → {板块名: {"code":"BK1222","pct":-2.69,"main_net":-2.4e8,"n":58}}
    带本地缓存（30 分钟）。

    ⚠️ 排序键决定了这个列表「能用在哪」：
      · fid="f62"（主力净额降序）→ 拿到的是**资金榜**。
        即使限流只拿到前 2~3 页，也正好覆盖"今天资金在进/在出的板块"，
        这正是板块扫描最需要的（实测 496 个板块翻页限流严重，
        但资金榜前 100~300 个已经够用）。
      · fid="f3"（涨幅降序）→ 拿到的是**涨幅榜**，
        但涨幅榜前列是渔业/旅游零售这类小板块（实测通信设备只涨 1.79%
        却排在 300 名开外），翻不全就会漏掉真正的主线板块。
    所以：资金榜用 boards()，涨幅榜用 boards_by_pct()。

    ⚠️ 部分页失败时**不覆盖磁盘缓存** —— 残缺结果会把原来完整的
       496 个板块覆盖成 296 个，导致板块凭空消失（实测踩过）。
    """
    fs = BOARDS_FS.get(market, "m:90+t:2")
    ck = (market, fs, fid)
    hit = _cache["boards"].get(ck)
    if hit and time.time() - hit[0] < BOARDS_TTL:
        return hit[1], ""
    disk = _load_json(BOARDS_CACHE)
    key = "%s|%s" % (fs, fid)
    ent = disk.get(key)
    if ent and time.time() - ent.get("ts", 0) < BOARDS_TTL:
        _cache["boards"][ck] = (time.time(), ent["map"])
        _cache["boards_ts"][ck] = ent.get("ts", 0)
        return ent["map"], ""

    # ⚠️ 收盘后（含周末）板块数据一天内基本不变，而东财 push2 是 IP 级限流：
    #    这时反复重抓既烧时间、几乎又拿不到更新后的数据（实测 IP 被封时
    #    一个接口能拖 3 分钟以上）。所以收盘后直接用磁盘缓存 —— 秒开。
    if _after_close() and not _NET["force"] and ent and ent.get("map"):
        _cache["boards"][ck] = (time.time(), ent["map"])
        _cache["boards_ts"][ck] = ent.get("ts", 0)
        return ent["map"], ""

    out = {}
    total = 0
    for pn in range(1, max_pages + 1):
        if _net_left() <= 0:
            break        # 网络预算耗尽 → 走下面的旧缓存兜底，不空转
        try:
            rows, t = ms.clist_page(pn, fs, BOARD_FIELDS, pz=pz, fid=fid,
                                    tries=BOARD_PAGE_TRIES)
        except Exception:
            rows, t = [], 0
        if not rows:
            if verbose:
                print(f"  板块 pn={pn} 取不到（限流）", flush=True)
            continue
        total = t or total
        for it in rows:
            nm = it.get("f14")
            if not nm:
                continue
            out[nm] = {"code": it.get("f12"),
                       "pct": _f(it.get("f3")),
                       "main_net": _f(it.get("f62")),
                       "main_pct": _f(it.get("f184"))}
        if verbose:
            print(f"  板块 pn={pn} → 累计 {len(out)}", flush=True)
        if total and len(out) >= total:
            break
        time.sleep(0.25)

    if not out:
        # 完全取不到 → 沿用旧缓存（并说明数据是旧的），不要装作"没有数据"
        if ent and ent.get("map"):
            _cache["boards"][ck] = (time.time(), ent["map"])
            _cache["boards_ts"][ck] = ent.get("ts", 0)
            return ent["map"], ""
        return {}, "板块列表取不到（数据源限流）"

    # ⚠️ 抓不全就不覆盖缓存（见上方说明）
    if total and len(out) < total and ent and ent.get("map") \
            and len(ent["map"]) > len(out):
        if verbose:
            print(f"  ⚠ 只抓到 {len(out)}/{total} 个板块，保留旧缓存", flush=True)
        _cache["boards"][ck] = (time.time(), ent["map"])
        _cache["boards_ts"][ck] = ent.get("ts", 0)
        return ent["map"], ""
    disk[key] = {"ts": time.time(), "map": out}
    _save_json(BOARDS_CACHE, disk)
    _cache["boards"][ck] = (time.time(), out)
    _cache["boards_ts"][ck] = time.time()
    return out, ""


def boards_by_pct(market="A股", max_pages=8, pz=100, verbose=False):
    """涨幅榜（fid=f3 排序）—— 见 boards() 的说明：只适合看涨幅，漏主线板块"""
    return boards(market, max_pages=max_pages, pz=pz, verbose=verbose, fid="f3")


# ══════════════════════════════════════════════════════════════
#  行业成分库（离线建库产物）
# ══════════════════════════════════════════════════════════════
def a_library():
    """data/a_industry.json → {"boards": {BK: {name, members}}, "stock_board": {code: BK}}"""
    if _cache["a_ind"] is None:
        _cache["a_ind"] = _load_json(A_IND_FILE)
    return _cache["a_ind"]


def hk_library():
    """data/hk_industry.json → {code: {"name": 行业, "ind": 行业路径}}"""
    if _cache["hk_ind"] is None:
        _cache["hk_ind"] = _load_json(HK_IND_FILE)
    return _cache["hk_ind"]


def a_board_of(code):
    """
    A股：这只票属于哪些行业板块
    → (主板块名, BK代码, [成分], [全部所属板块])
    ⚠️ 东财行业板块是分层的，一只票会同时属于多个层级
       （601899 → 铜17 / 工业金属58 / 有色金属146），
       所以这里返回**全部**所属板块，由 pick_board 选主板块。
    """
    lib = a_library()
    boards = lib.get("boards") or {}
    lst = (lib.get("stock_boards") or {}).get(code)
    if not lst:
        bk = (lib.get("stock_board") or {}).get(code)
        if not bk:
            return "", "", [], []
        b = boards.get(bk) or {}
        lst = [[bk, b.get("name") or "", b.get("n") or 0]]
    name, bk = pick_board(lst)
    b = boards.get(bk) or {}
    return name, bk, b.get("members") or [], lst


def pick_board(lst):
    """
    从一只票所属的多个板块里选「主板块」。

    东财行业板块是**分层**的：同一只票会同时属于多个层级，例如
      601899 → 铜(17) / 工业金属(58) / 有色金属(146)
      600977 → 影视院线(18) / 影视动漫制作(14)

    选板口径（成分数太少统计意义不足，太宽又失去针对性）：
      · 优先取成分数落在 **20~120** 的板块
      · 同区间内取成分数**最大**的（层级更细、更有针对性）
      · 没有落在区间内的 → 取离区间最近的
    返回 (板块名, BK代码)
    """
    if not lst:
        return "", ""
    best = None
    for item in lst:
        bk, name, n = item[0], item[1], (item[2] or 0)
        if 20 <= n <= 120:
            cand = (0, -n, bk, name)
        else:
            dist = (20 - n) if n < 20 else (n - 120)
            cand = (1, dist, bk, name)
        if best is None or cand < best:
            best = cand
    return (best[3], best[2]) if best else ("", "")


def hk_members_of(industry):
    """港股：同行业的所有票"""
    imap = hk_library()
    return [c for c, v in imap.items() if (v or {}).get("name") == industry]


# ══════════════════════════════════════════════════════════════
#  个股所属行业名
# ══════════════════════════════════════════════════════════════
def industry_of(code, market="A股"):
    """
    → (行业名, 概念名, 错误信息)
    A股：优先用**本地成分库反查**（不依赖网络）→ push2 f127 → datacenter 兜底
    港股：datacenter RPT_HKF10_INFO_ORGPROFILE 的 BELONG_INDUSTRY
    """
    try:
        import requests
        if market == "港股":
            u = ("https://datacenter-web.eastmoney.com/api/data/v1/get"
                 "?reportName=RPT_HKF10_INFO_ORGPROFILE&columns=ALL"
                 "&filter=(SECUCODE%3D%22" + code + ".HK%22)"
                 "&pageNumber=1&pageSize=1&source=WEB&client=WEB")
            r = requests.get(u, headers={"User-Agent": "Mozilla/5.0",
                                         "Referer": "https://data.eastmoney.com/"},
                             timeout=20)
            r.encoding = "utf-8"
            data = ((r.json() or {}).get("result") or {}).get("data") or []
            if not data:
                return "", "", "港股行业取不到"
            return (data[0].get("BELONG_INDUSTRY") or "",
                    data[0].get("INDUSTRY_TYPE") or "", "")
        # A股 / ETF
        secid = ("116." + code if market == "港股" else
                 ("1." if code[0] in "6895" else "0.") + code)
        d = ms.push2_get(secid, "f57,f58,f127,f128")
        ind = d.get("f127") or ""
        concept = d.get("f128") or ""
        if ind:
            return ind, concept, ""
        # ── 兜底：东财 F10 主题板块接口（push2 限流时用）──
        try:
            u = ("https://datacenter-web.eastmoney.com/api/data/v1/get"
                 "?reportName=RPT_F10_CORETHEME_BOARDTYPE&columns=ALL"
                 "&filter=(SECUCODE%3D%22" + code + "." +
                 ("HK" if market == "港股" else "SH") + "%22)"
                 "&pageNumber=1&pageSize=30&source=WEB&client=WEB")
            r = requests.get(u, headers={"User-Agent": "Mozilla/5.0",
                                         "Referer": "https://data.eastmoney.com/"},
                             timeout=20)
            r.encoding = "utf-8"
            data = ((r.json() or {}).get("result") or {}).get("data") or []
            if data:
                # rank 小的偏行业/细分行业，大的偏概念/地区
                data.sort(key=lambda x: (x.get("BOARD_RANK") or 999))
                first = data[0]
                return (first.get("BOARD_NAME") or "",
                        first.get("BOARD_NAME") or "", "")
        except Exception:
            pass
        return "", "", ""
    except Exception as e:
        return "", "", f"{type(e).__name__}"


# ══════════════════════════════════════════════════════════════
#  实时行情（腾讯批量，限流宽松）
# ══════════════════════════════════════════════════════════════
_LIVE_TTL = 60
_LIVE = {}          # code → {price, pct, ...}
_LIVE_TS = 0


def live_quotes(codes):
    """
    批量取实时行情（腾讯 qt.gtimg.cn，A 股/港股/ETF 都支持）。
    带 60 秒缓存；**增量合并**（新结果并入缓存，不整体替换）。

    ⚠️ 缓存命中时也必须补抓「缓存里没有的代码」——
       否则先看 A 股、再看港股时，港股代码全都不在 A 股缓存里，
       会直接返回空 → 误报成「限流取不到」。
    """
    global _LIVE, _LIVE_TS
    codes = [c for c in codes if c]
    if not codes:
        return {}
    fresh = time.time() - _LIVE_TS < _LIVE_TTL
    if fresh:
        missing = [c for c in codes if c not in _LIVE]
    else:
        missing = list(codes)
    if missing:
        try:
            got = ms.fetch_hk(missing)
        except Exception:
            got = {}
        if got:
            _LIVE.update(got)
            _LIVE_TS = time.time()
    return {c: _LIVE[c] for c in codes if c in _LIVE}


def board_flow(bk, max_pages=3):
    """
    板块今日主力净额（**实时**，成分股 f62 求和）。

    ⚠️ 为什么不用 data/flow_A股.json：
       那个文件是 datacenter 的**每日收盘**数据（日期可能是几天前），
       拿它当"今天的板块资金"会给出完全错误的结论（实测相差 19 亿）。
    ⚠️ 口径已验证：成分股 f62 求和 与 东财板块级 f62 一致
       （工业金属 +8.39亿 vs +8.38亿；通信设备 +29.16亿 vs +29.16亿），
       差异 < 0.1%。
    返回 (主力净额, 覆盖数, 板块总成分数, 成交额合计, 成分明细)
    """
    if not bk:
        return None, 0, 0, None, {}
    rows_all = []
    for pn in range(1, max_pages + 1):
        try:
            rows, total = ms.clist_page(pn, "b:" + bk,
                                        "f12,f14,f3,f62,f184,f6", pz=100)
        except Exception:
            rows, total = [], 0
        if not rows:
            break
        rows_all.extend(rows)
        if total and len(rows_all) >= total:
            break
        time.sleep(0.2)
    if not rows_all:
        return None, 0, 0, None, {}
    net = 0.0
    cov = 0
    amt = 0.0
    detail = {}
    for r in rows_all:
        c = r.get("f12")
        n = _f(r.get("f62"))
        if c:
            detail[c] = {"name": r.get("f14") or "", "pct": _f(r.get("f3")),
                         "main_net": n, "main_pct": _f(r.get("f184")),
                         "amount": _f(r.get("f6"))}
        if n is not None:
            net += n
            cov += 1
        a = _f(r.get("f6"))
        if a:
            amt += a
    return net, cov, len(rows_all), amt, detail


def flow_main_net(market):
    """
    全市场主力净额 {code: net}（东财 datacenter，A股可用）。
    港股在东财没有主力净额口径 → 返回 (None, 说明)

    ⚠️ 这是**每日收盘**数据（TRADE_DATE 口径），不是盘中实时。
       板块资金请优先用 board_flow()。
    """
    if market == "港股":
        return None, "港股在东财没有「主力净额」口径，板块资金项无法计算"
    try:
        rows = _load_json(DATA / "flow_A股.json").get("rows") or {}
        out = {}
        for c, v in rows.items():
            n = _f((v or {}).get("main_net"))
            if n is not None:
                out[c] = n
        return out, ""
    except Exception:
        return None, "A股资金流文件读不到"


# ══════════════════════════════════════════════════════════════
#  共振判定
# ══════════════════════════════════════════════════════════════
def _judge(out, bp, sp):
    """
    共振判定（A股/港股共用）

    ⚠️ 关键：必须同时看**板块涨跌**和**个股自身涨跌**。
       板块微涨 + 个股在板块内排名靠前，但个股自己是跌的 ——
       那叫「相对抗跌」，不是「共振领先」。
    """
    rank = out.get("rank")
    total = out.get("total") or 0
    pctile = out.get("pctile")
    nm = out.get("board_name") or ""
    if bp is None or sp is None:
        out["resonance"] = "未知"
        out["level"] = ""
        out["reasons"].append("板块或个股涨跌数据不全，本页不做共振判断")
        return out
    up_stock = sp > 0
    if bp > 0 and up_stock and pctile is not None and pctile >= 70:
        out["resonance"] = "板块共振·个股领先"
        out["level"] = "good"
        out["reasons"].append(
            "板块「%s」今日 %+.2f%%，该股 %+.2f%% 同向走强，在板块内排第 %d/%d"
            "（强于 %.0f%% 成分股）—— 追趋势要买的就是这种"
            % (nm, bp, sp, rank, total, pctile))
    elif bp > 0 and not up_stock and pctile is not None and pctile >= 70:
        out["resonance"] = "板块走强·个股相对抗跌"
        out["level"] = "warn"
        out["reasons"].append(
            "板块「%s」今日 %+.2f%% 走强，但该股 %+.2f%% 自身在跌，"
            "只是排名靠前（第 %d/%d）—— 是抗跌，不是共振"
            % (nm, bp, sp, rank, total))
    elif bp > 0 and up_stock:
        out["resonance"] = "板块走强·个股同步"
        out["level"] = "good"
        out["reasons"].append(
            "板块「%s」今日 %+.2f%%，该股 %+.2f%% 同向走强，"
            "板块内排第 %d/%d" % (nm, bp, sp, rank, total))
    elif bp > 0 and not up_stock and pctile is not None and pctile < 40:
        out["resonance"] = "板块走强·个股偏弱"
        out["level"] = "warn"
        out["reasons"].append(
            "板块「%s」今日 %+.2f%% 走强，但该股 %+.2f%% 且在板块内只排第 %d/%d"
            "（弱于 %.0f%% 成分股）—— 跟板块但不是龙头"
            % (nm, bp, sp, rank, total, pctile))
    elif bp < 0 and up_stock:
        out["resonance"] = "个股独立走强·板块未共振"
        out["level"] = "warn"
        out["reasons"].append(
            "板块「%s」今日 %+.2f%% 走弱，该股 %+.2f%% 逆势上涨 —— 是独立行情，"
            "没有板块共振，追涨风险高" % (nm, bp, sp))
    elif bp < 0:
        out["resonance"] = "板块回调"
        out["level"] = "bad"
        out["reasons"].append(
            "板块「%s」今日 %+.2f%% 整体走弱，该股 %+.2f%%" % (nm, bp, sp))
    else:
        # 板块几乎没动（|bp| < 0.3%）—— 再看个股在板块内的位置
        if pctile is not None and pctile >= 70 and up_stock:
            out["resonance"] = "板块平淡·个股独立走强"
            out["level"] = "warn"
            out["reasons"].append(
                "板块「%s」今日 %+.2f%% 基本没动，但该股 %+.2f%% 在板块内排第 %d/%d"
                "（强于 %.0f%% 成分股）—— 是个股自己的行情，不是板块共振"
                % (nm, bp, sp, rank, total, pctile))
        elif pctile is not None and pctile < 40 and not up_stock:
            out["resonance"] = "板块平淡·个股偏弱"
            out["level"] = "warn"
            out["reasons"].append(
                "板块「%s」今日 %+.2f%% 基本没动，该股 %+.2f%% 在板块内排第 %d/%d"
                "（弱于 %.0f%% 成分股）—— 板块没起色，个股也偏弱，追趋势没有共振"
                % (nm, bp, sp, rank, total, pctile))
        else:
            out["resonance"] = "板块平淡"
            out["level"] = ""
            out["reasons"].append(
                "板块「%s」今日 %+.2f%%，该股 %+.2f%%，板块内排第 %d/%d"
                % (nm, bp, sp, rank, total))
    mnet = out.get("board_main_net")
    if mnet is not None:
        if mnet > 0:
            out["reasons"].append("板块主力资金净流入 %+.2f 亿（资金在进板块）"
                                  % (mnet / 1e8))
        else:
            out["reasons"].append("板块主力资金净流出 %.2f 亿（资金在流出板块）"
                                  % (abs(mnet) / 1e8))
    elif out.get("flow_note"):
        out["reasons"].append("板块资金：" + out["flow_note"])
    if out.get("concept"):
        out["reasons"].append("概念标签：%s" % out["concept"])
    return out


def _cross_section(members, code, quotes, pct_now=None):
    """
    本地算横截面 → (板块涨跌幅, 个股排名, 有行情成分数, 百分位, 个股涨跌幅, 领涨股)
    板块涨跌幅 = 成分股实时涨跌幅等权平均（只算取到行情的成分）
    ⚠️ 排名分母是「**取到行情的**成分数」，不是板块全部成分数 ——
       腾讯对停牌/未覆盖的票不返回行情（实测软件服务 170 只里只有 163 只有行情），
       用全量做分母会低估排名。
    """
    rows = []
    for c in members:
        q = quotes.get(c) or {}
        p = _f(q.get("pct"))
        if p is not None:
            rows.append((c, p, q.get("name") or ""))
    if not rows:
        return None, None, 0, None, None, None
    rows.sort(key=lambda x: -x[1])
    board_pct = round(sum(p for _, p, _ in rows) / len(rows), 2)
    total = len(rows)
    rank = pctile = stock_pct = None
    for i, (c, p, nm) in enumerate(rows):
        if c == code:
            rank = i + 1
            pctile = round((1 - i / max(1, total)) * 100, 1)
            stock_pct = p
            break
    if stock_pct is None:
        stock_pct = pct_now
    top = [rows[0][0], rows[0][1]] if rows else None
    return board_pct, rank, total, pctile, stock_pct, top


# ══════════════════════════════════════════════════════════════
#  主入口
# ══════════════════════════════════════════════════════════════
def analyze(code, market="A股", pct_now=None, price_now=None, name=""):
    """
    板块共振分析。
    返回 {ok, board_name, board_code, board_pct, board_main_net, rank, total,
          pctile, resonance, level, reasons, note}
    """
    if market == "港股":
        try:
            return hk_analyze(code, pct_now=pct_now)
        except Exception as e:
            return {"ok": False, "reasons": [],
                    "note": "港股板块分析暂不可用：%s" % type(e).__name__,
                    "resonance": "未知", "level": ""}
    return a_analyze(code, market=market, pct_now=pct_now)


def a_analyze(code, market="A股", pct_now=None):
    """A股：本地成分库 + 腾讯实时行情 → 本地横截面"""
    out = {"ok": False, "reasons": [], "note": "",
           "source": ("ETF 无行业分类概念" if market == "ETF"
                      else "A股行业板块(本地成分库)")}

    board_name, bk, members, all_boards = a_board_of(code)
    if not board_name:
        if market == "ETF":
            # ETF 是基金，没有行业板块概念 —— 如实说明，不硬套板块
            out["note"] = "ETF 是基金，没有行业板块分类，板块共振判断不适用"
            out["resonance"] = "不适用"
            out["level"] = ""
            return out
        # 本地库里没有 → 现查一次行业名（可能库里漏了这只票）
        ind, concept, err = industry_of(code, market)
        if not ind:
            out["note"] = "取不到行业分类" + ("（%s）" % err if err else "")
            out["resonance"] = "未知"
            out["level"] = ""
            return out
        out["industry"] = ind
        out["concept"] = concept
        bmap, berr = boards(market)
        b = bmap.get(ind)
        if not b:
            out["note"] = ("行业「%s」不在板块列表里%s"
                           % (ind, "（%s）" % berr if berr else ""))
            out["resonance"] = "未知"
            out["level"] = ""
            out["reasons"].append("行业「%s」未取到板块行情，本页不做板块强弱判断" % ind)
            out["ok"] = True
            return out
        out["ok"] = True
        out["board_name"] = ind
        out["board_code"] = b.get("code")
        out["board_pct"] = b.get("pct")
        out["board_main_net"] = b.get("main_net")
        out["board_main_pct"] = b.get("main_pct")
        # 成分用东财实时成分接口
        rows, merr = members_remote(b["code"])
        if rows:
            members = [r["code"] for r in rows]
        else:
            out["note"] = "成分股取不到（%s）" % (merr or "限流")
        quotes = live_quotes(members)
        bp, rank, total, pctile, sp, top = _cross_section(members, code, quotes,
                                                          pct_now=pct_now)
        out.update({"rank": rank, "total": total, "pctile": pctile,
                    "stock_pct": sp, "board_top": top})
        return _judge(out, bp if bp is not None else out.get("board_pct"), sp)

    # ── 正常路径：本地成分库 ──
    out["ok"] = True
    out["industry"] = board_name
    out["board_name"] = board_name
    out["board_code"] = bk
    out["total"] = len(members)

    quotes = live_quotes(members)
    bp, rank, total, pctile, sp, top = _cross_section(members, code, quotes,
                                                      pct_now=pct_now)
    if bp is None:
        out["note"] = "板块成分股实时行情取不到（数据源限流）"
        out["resonance"] = "未知"
        out["level"] = ""
        out["reasons"].append("成分股行情缺失，本页不做板块强弱判断")
        return out
    out["board_pct"] = bp
    out["rank"] = rank
    out["total"] = total
    out["pctile"] = pctile
    out["stock_pct"] = sp
    out["board_top"] = top
    out["board_pct_local"] = bp      # 本地等权平均（口径不同，留作对照）
    # 排名分母是「有行情的成分数」，板块总成分数另外给出，避免口径混淆
    out["board_size"] = len(members)
    if len(members) != total:
        out["board_quote_cover"] = "%d/%d" % (total, len(members))

    # 该票所属的全部层级板块（一票多板块）→ 让用户看到「它在几层板块里的位置」
    if all_boards:
        out["also_boards"] = [{"name": x[1], "code": x[0], "n": x[2]}
                              for x in all_boards if x[0] != bk]

    # 板块涨跌口径：优先用东财官方板块指数（市值加权，更贴近「板块整体」），
    # 取不到才用本地等权平均，并在 reasons 里注明口径。
    bmap, berr = boards(market)
    bd = bmap.get(board_name) or {}
    off_pct = _f(bd.get("pct"))
    if off_pct is not None:
        out["board_pct"] = off_pct
        out["board_code"] = bd.get("code") or bk
        out["board_main_pct"] = _f(bd.get("main_pct"))
        out["board_pct_source"] = "东财板块指数（市值加权）"
    else:
        out["board_pct_source"] = "成分股等权平均"

    # 板块资金流：**实时**成分股主力净额求和（口径已验证与东财板块级一致）。
    # ⚠️ 不用 data/flow_A股.json —— 那是收盘数据，会给出错误的"今日资金"。
    net, cov, tot, amt, detail = board_flow(bk)
    if net is not None and cov:
        out["board_main_net"] = net
        out["board_flow_cover"] = "%d/%d" % (cov, tot)
        if amt:
            out["board_amount"] = amt
        # 板块内主力净流入最多的几只 —— 回答"钱在买板块里的哪只"
        inflow = sorted([(c, v) for c, v in detail.items()
                         if v.get("main_net") is not None],
                        key=lambda x: -x[1]["main_net"])[:3]
        out["board_money_top"] = [
            {"code": c, "name": v["name"], "main_net": v["main_net"],
             "pct": v["pct"], "main_pct": v["main_pct"]}
            for c, v in inflow if v["main_net"] > 0]
    else:
        _, fnote = flow_main_net("A股")
        out["flow_note"] = fnote or "板块成分股资金流取不到"
    out["flow_label"] = "板块主力资金"
    r = _judge(out, out.get("board_pct"), sp)
    # 附上其它层级板块的今日表现（帮用户看这只票在更大/更小的圈里的位置）
    if out.get("also_boards"):
        extra = []
        for ab in out["also_boards"][:3]:
            bb = bmap.get(ab["name"]) or {}
            p = _f(bb.get("pct"))
            if p is not None:
                extra.append("%s %+.2f%%（%d只）" % (ab["name"], p, ab["n"]))
        if extra:
            r["reasons"].append("该股还属于其他层级板块：" + "；".join(extra))
    # 板块里资金买得最多的三只
    if r.get("board_money_top"):
        txt = "；".join("%s(%s) %+.2f%% 主力%+.2f亿" %
                        (m["name"], m["code"], m["pct"] or 0,
                         m["main_net"] / 1e8)
                        for m in r["board_money_top"])
        r["reasons"].append("板块里主力买得最多：" + txt)
    return r


def members_remote(bk, pz=200, max_pages=3):
    """板块成分股 → [{code,name,pct,main_net}]（东财实时，含涨跌幅）"""
    hit = _cache["members"].get(bk)
    if hit and time.time() - hit[0] < MEMBERS_TTL:
        return hit[1], ""
    out = []
    for pn in range(1, max_pages + 1):
        try:
            rows, total = ms.clist_page(pn, "b:" + bk, MEMBER_FIELDS, pz=pz)
        except Exception:
            rows, total = [], 0
        if not rows:
            break
        for it in rows:
            c = it.get("f12")
            if not c:
                continue
            out.append({"code": c, "name": it.get("f14") or "",
                        "pct": _f(it.get("f3")),
                        "main_net": _f(it.get("f62"))})
        if total and len(out) >= total:
            break
        time.sleep(0.2)
    if not out:
        return [], "成分股取不到（数据源限流）"
    out.sort(key=lambda x: -(x["pct"] if x["pct"] is not None else -999))
    _cache["members"][bk] = (time.time(), out)
    return out, ""


def hk_analyze(code, pct_now=None):
    """
    港股板块（行业）横截面 —— **本地自算**：
      · 行业标签来自本地标签库 data/hk_industry.json
      · 板块今日涨跌 = 成员实时涨跌幅的等权平均
      · 个股排名    = 该股在成员里的涨跌幅排名
      · 板块资金    = 港股无「主力净额」口径 → 明确标注不可用
    """
    out = {"ok": False, "reasons": [], "note": "",
           "level": "", "source": "港股行业(本地标签库自算)"}
    imap = hk_library()
    me = imap.get(code)
    if not me:
        out["note"] = "港股行业标签库里没有这只票（可运行 build_hk_industry.py 补齐）"
        out["resonance"] = "未知"
        return out
    ind = me.get("name") or ""
    out["industry"] = ind
    out["concept"] = me.get("ind") or ""
    if not ind:
        out["note"] = "取不到行业分类"
        out["resonance"] = "未知"
        return out
    members = hk_members_of(ind)
    out["board_name"] = ind
    out["total"] = len(members)
    out["ok"] = True

    quotes = live_quotes(members)
    bp, rank, total, pctile, sp, top = _cross_section(members, code, quotes,
                                                      pct_now=pct_now)
    if bp is None:
        out["note"] = "行业成员实时行情取不到（限流）"
        out["resonance"] = "未知"
        return out
    out["board_pct"] = bp
    out["rank"] = rank
    out["total"] = total
    out["pctile"] = pctile
    out["stock_pct"] = sp
    out["board_top"] = top
    out["board_size"] = len(members)
    if len(members) != total:
        out["board_quote_cover"] = "%d/%d" % (total, len(members))
    # 港股没有东财行业板块接口，板块涨跌一律用本地成分股等权平均
    out["board_pct_source"] = "成分股等权平均"

    # 港股资金：东财没有主力净额口径 → 用**成交额**做资金活跃度代理，
    # 并明确标注口径（不是净流入，别当成资金进出）。
    out["flow_label"] = "板块成交额"
    amt = 0.0
    cov = 0
    for c in members:
        q = quotes.get(c) or {}
        a = _f(q.get("amount"))
        if a is not None and a > 0:
            amt += a
            cov += 1
    if cov:
        out["board_amount"] = amt
        out["board_amount_cover"] = "%d/%d" % (cov, len(members))
        q0 = quotes.get(code) or {}
        a0 = _f(q0.get("amount"))
        if a0 is not None and amt > 0:
            # ⚠️ 分母是「**有成交额的成分**」，不是整个板块 ——
            #    否则覆盖不全时会把占比算得虚高。口径写进 stock_amount_note。
            out["stock_amount_share"] = round(a0 / amt * 100, 2)
            out["stock_amount_note"] = ("该股占已覆盖成分成交额的 %.1f%%"
                                        % out["stock_amount_share"])
        out["flow_note"] = ("港股无「主力净额」口径，改用板块成交额 %.1f 亿"
                            "（覆盖 %d/%d 只）作资金活跃度参考" %
                            (amt / 1e8, cov, len(members)))
    else:
        out["flow_note"] = "港股无「主力净额」口径，且成交额取不到，板块资金项不可用"
    return _judge(out, bp, sp)


def top_boards(market="A股", limit=10, with_leaders=True, leaders=3,
               force=False):
    """
    今日板块扫描 —— 回答「今天大盘有哪个板块起色，里面的龙头是谁」。

    返回：
      {
        "market": "A股",
        "ts": "2026-11-26 10:50:00",
        "by_money": [ {板块, 涨跌, 主力净额, 主力占比, 成分数, 龙头[]} ],   # 资金榜
        "by_pct":   [ ... ],                                            # 涨幅榜
        "note": "..."
      }

    ⚠️ 榜单口径：
      · by_money 用 fid=f62 排序翻页 —— 限流下也能覆盖资金流入最集中的板块
      · by_pct   用 fid=f3 排序翻页 —— 涨幅榜前列常是小板块，漏主线很正常
      · 龙头 = 该板块成分里「今日涨幅 + 主力净额」综合最靠前的
    """
    out = {"market": market, "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
           "by_money": [], "by_pct": [], "note": ""}
    if market == "港股":
        out["note"] = "港股板块扫描暂不支持（港股没有东财行业板块接口）"
        return out

    # ⚠️ 整次扫描一个总网络预算：东财 push2 是 IP 级限流，
    #    逐页重试叠加（板块列表 2 轮 × 龙头榜 20 个板块）能拖到几分钟。
    #    超预算就立刻用缓存兜底，页面秒开。
    #    force=True：忽略「收盘后锁缓存」，强制走网络（页面上的刷新按钮）。
    _NET["deadline"] = time.time() + SCAN_BUDGET
    _NET["force"] = bool(force)
    try:
        bmoney, err1 = boards(market, max_pages=BOARD_MAX_PAGES, fid="f62")
        bpct, err2 = boards_by_pct(market, max_pages=BOARD_MAX_PAGES)
        if not bmoney and not bpct:
            out["note"] = "板块列表取不到（数据源限流）"
            return out

        lib = a_library()
        boards_lib = lib.get("boards") or {}

        def build(bmap, key):
            rows = []
            for nm, v in bmap.items():
                pct = v.get("pct")
                if pct is None:
                    continue
                bk = v.get("code")
                n = (boards_lib.get(bk) or {}).get("n") or 0
                rows.append({"name": nm, "code": bk, "pct": pct,
                             "main_net": v.get("main_net"),
                             "main_pct": v.get("main_pct"), "n": n})
            return rows

        money_rows = build(bmoney, "money")
        money_rows.sort(key=lambda x: -((x["main_net"] if x["main_net"] is not None
                                         else -1e18)))
        pct_rows = build(bpct, "pct")
        pct_rows.sort(key=lambda x: -(x["pct"] if x["pct"] is not None else -999))

        def enrich(rows, want_leaders):
            res = []
            for r in rows:
                item = dict(r)
                item["leaders"] = []
                if want_leaders and r["code"] and _net_left() > 0:
                    item["leaders"] = board_leaders(r["code"], limit=leaders)
                res.append(item)
            return res

        out["by_money"] = enrich(money_rows[:limit], with_leaders)
        out["by_pct"] = enrich(pct_rows[:limit], with_leaders)
        if err1 or err2:
            out["note"] = "部分板块列表取不到（数据源限流），榜单可能不完整"
        # 数据时间：收盘后/限流时榜单用的是缓存，标出来才不误导
        ts = _boards_ts(market)
        if ts:
            out["data_ts"] = ts
        # 龙头榜缺失的原因要说清楚，别让用户以为是"没有龙头"
        if with_leaders:
            allb = (out["by_money"] + out["by_pct"])
            with_l = sum(1 for b in allb if b.get("leaders"))
            if with_l == 0:
                why = ("数据源限流，龙头榜暂不可用" if _net_left() <= 0
                       else "收盘后用缓存榜单，龙头需盘中刷新")
                out["note"] = ((out["note"] + "；") if out["note"] else "") + why
            elif with_l < len(allb):
                out["note"] = ((out["note"] + "；") if out["note"] else "") + \
                    "部分板块龙头暂无缓存（数据源限流）"
        return out
    finally:
        _NET["deadline"] = 0.0
        _NET["force"] = False


def _norm_leader(r):
    """统一龙头字段（缓存里的旧格式字段可能缺，缺就是 None，不编造）"""
    return {"code": r.get("code"), "name": r.get("name") or "",
            "price": _f(r.get("price")), "pct": _f(r.get("pct")),
            "main_net": _f(r.get("main_net")), "main_pct": _f(r.get("main_pct")),
            "amount": _f(r.get("amount"))}


def board_leaders(bk, limit=3, tries=2):
    """
    板块内的龙头（今日涨幅 + 主力净额综合）。
    用东财成分股实时数据（f3 涨跌幅 / f62 主力净额 / f6 成交额）。

    ⚠️ 磁盘缓存 data/sector_members.json：按板块代码存 {ts, rows}。
       龙头榜和板块榜**同源**（东财 push2），所以 IP 被封时是一起挂的 ——
       板块榜已经改走缓存，龙头榜就不能再傻等：收盘后有缓存就用缓存，
       没缓存就直接放弃（页面标注），绝不让用户盯着转圈。
    """
    # ── 1) 内存缓存 ──
    hit = _cache["members"].get(bk)
    if hit and time.time() - hit[0] < MEMBERS_TTL:
        return hit[1][:limit]

    # ── 2) 磁盘缓存 ──
    disk = _load_json(MEMBERS_CACHE)
    ent = disk.get(bk)
    cached_rows = [_norm_leader(r) for r in (ent or {}).get("rows") or []]
    if cached_rows:
        fresh = time.time() - ent.get("ts", 0) < MEMBERS_TTL
        if fresh or (_after_close() and not _NET["force"]):
            _cache["members"][bk] = (time.time(), cached_rows)
            return cached_rows[:limit]

    # ── 3) 收盘后且无缓存 → 不去撞限流了 ──
    if _after_close() and not _NET["force"]:
        return []

    # ── 4) 现抓 ──
    rows_all = []
    for attempt in range(tries):
        if _net_left() <= 0:
            break            # 网络预算耗尽 → 放弃龙头，不要拖住整页
        rows_all = []
        for pn in (1, 2):
            if _net_left() <= 0:
                break
            try:
                rows, total = ms.clist_page(pn, "b:" + bk,
                                            "f12,f14,f3,f62,f184,f6,f2", pz=100,
                                            tries=BOARD_PAGE_TRIES)
            except Exception:
                rows, total = [], 0
            if not rows:
                break
            rows_all.extend(rows)
            if total and len(rows_all) >= total:
                break
            time.sleep(0.2)
        if rows_all:
            break
        time.sleep(0.8)      # 限流窗口缓一下再试

    if not rows_all:
        # 取不到 → 用旧缓存兜底（哪怕是旧的，也比空着强，且会标注时间）
        if cached_rows:
            return cached_rows[:limit]
        return []

    out = []
    for r in rows_all:
        pct = _f(r.get("f3"))
        net = _f(r.get("f62"))
        if pct is None:
            continue
        out.append({"code": r.get("f12"), "name": r.get("f14") or "",
                    "price": _f(r.get("f2")), "pct": pct, "main_net": net,
                    "main_pct": _f(r.get("f184")), "amount": _f(r.get("f6"))})
    # 龙头排序：主力净流入优先，涨幅次之（真龙头是"有钱在买"，
    # 不是单纯涨得最多的那只 —— 后者往往是没量的妖股）
    out.sort(key=lambda x: -((x["main_net"] if x["main_net"] is not None
                               else -1e18)))
    # 写磁盘缓存（整份存，limit 只影响返回条数）
    try:
        disk[bk] = {"ts": time.time(), "rows": out}
        _save_json(MEMBERS_CACHE, disk)
    except Exception:
        pass
    _cache["members"][bk] = (time.time(), out)
    return out[:limit]


if __name__ == "__main__":
    import sys as _s
    cases = [("600977", "A股"), ("00700", "港股"), ("513050", "ETF")]
    if len(_s.argv) > 1:
        cases = [(a, "港股" if len(a) == 5 else "A股") for a in _s.argv[1:]]
    for code, market in cases:
        r = analyze(code, market)
        print("=" * 66)
        print(code, market, "→", r.get("industry"), "|", r.get("resonance"),
              "|", r.get("note"))
        for x in r.get("reasons", []):
            print("   ·", x)
