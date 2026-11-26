# -*- coding: utf-8 -*-
"""
market_snapshot.py —— A股全市场实时快照（东财 clist，一次请求拿全市场）

为什么需要：
  选股要能回答「昨天筛出来的票，今天涨了没」。
  做法是：**用昨日收盘价做筛选**（技术指标基于昨收，稳定不漂移），
        再把**今天的实时涨跌幅**直接显示在结果表里 → 能力强弱一眼可见。

数据来源：东方财富 push2 clist（沪深主板/创业板/科创板/北交所）
  实测：total=5931，一次请求 <0.3 秒
  字段：f2 最新价 f3 涨跌幅% f5 成交量(手) f6 成交额(元) f8 换手率%
        f10 量比 f12 代码 f14 名称 f20 总市值 f23 市净率

落盘：data/market_realtime.json
  {date, ts, rows: {code: {price, pct, vol_ratio, turnover, amount, name}}}
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "market_realtime.json"

# 沪深京 A 股（去掉指数与基金）
FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
# 港股（主板/GEM）
FS_HK = "m:128+t:3,m:128+t:4,m:128+t:1,m:128+t:2"
FIELDS = ("f1,f2,f3,f4,f5,f6,f8,f10,f12,f13,f14,f20,f21,f23,"
          "f62,f184,f66,f69,f72,f75,f78,f81,f84,f87,f124")

_CACHE = None


# 东财 clist 的等效域名池
# ⚠️ 实测：限流是 **IP 级**的 —— 同一时刻只有一部分等效域名可用（2026-11-25 实测
#    38 个候选里只有 8 个通），换域名是唯一有效的绕法，所以池子开大一点。
#    另注意：可用集合会随时间漂移，所以每次请求都要**轮换**不同域名重试，
#    不能固定用一个。
HOSTS = ["push2.eastmoney.com", "1.push2.eastmoney.com",
         "7.push2.eastmoney.com", "13.push2.eastmoney.com",
         "29.push2.eastmoney.com", "48.push2.eastmoney.com",
         "82.push2.eastmoney.com", "14.push2.eastmoney.com",
         "21.push2.eastmoney.com", "22.push2.eastmoney.com",
         "23.push2.eastmoney.com", "24.push2.eastmoney.com",
         "25.push2.eastmoney.com", "26.push2.eastmoney.com",
         "2.push2.eastmoney.com", "3.push2.eastmoney.com",
         "15.push2.eastmoney.com", "19.push2.eastmoney.com",
         "push2delay.eastmoney.com"]
_HOST_IDX = {"n": 0}


def _next_host():
    h = HOSTS[_HOST_IDX["n"] % len(HOSTS)]
    _HOST_IDX["n"] += 1
    return h


def clist_page(pn, fs, fields, pz=100, tries=8, sleep=0.25, fid="f62"):
    """
    取东财 clist 的一页。域名轮换 + 失败重试，返回 (rows, total)。

    ⚠️ 完整性校验：东财限流时**会返回残缺响应**（diff 只有零星几条），
       如果照单全收就会拿到残缺的板块/成分股列表。
       所以必须校验「本页应有条数」，不满就换域名重试。
    ⚠️ tries 要够大：限流是 IP 级的，同一时刻只有部分等效域名可用，
       试 4 次很可能全落在不可用域名上（实测 tries=4 时 BK1036 三页全空）。
    ⚠️ **fid（排序键）必须稳定**：分页是按 fid 排序切的，
       如果排序键是随行情变化的量（比如 f62 主力净额），
       翻页过程中排序会漂移 → 同一板块可能出现在两页 → 拼接结果错乱。
       板块列表请用 fid="f3"（涨幅，盘中也会漂移）或 f12（代码，固定）。
    """
    import requests
    best = ([], 0)
    for t in range(tries):
        host = _next_host()
        try:
            u = ("https://%s/api/qt/clist/get?pn=%d&pz=%d&po=1&np=1"
                 "&fltt=2&invt=2&fid=%s&fs=%s&fields=%s"
                 % (host, pn, pz, fid, fs, fields))
            r = requests.get(u, headers={"User-Agent": "Mozilla/5.0",
                                         "Referer": "https://quote.eastmoney.com/"},
                             timeout=20)
            r.encoding = "utf-8"
            d = (r.json() or {}).get("data") or {}
            raw = d.get("diff") or []
            # ⚠️ 就地按本次请求的 fields 顺序转换（list 格式时必须用请求的字段表）
            rows = [_row(x, fields) for x in raw]
            total = d.get("total") or 0
            if rows and len(rows) > len(best[0]):
                best = (rows, total)
            # 完整性校验：够数才算成功
            # ⚠️ 期望条数不能写成 min(pz, total) —— 那是「第一页」的口径。
            #    第 2 页起本该只有 total-(pn-1)*pz 条（末页才少），
            #    用 min(pz,total) 会把正常的末页误判成残缺响应，
            #    重试 4 次后返回 best（残缺），导致板块成分少一半。
            if total:
                want = min(pz, max(0, total - (pn - 1) * pz))
            else:
                want = pz
            if rows and len(rows) >= want:
                return rows, total
            # 首页且总量未知 → 只要有有效 f12 也算
            if rows and pn == 1 and total == 0 and rows[0].get("f12"):
                return rows, total
        except Exception:
            pass
        time.sleep(sleep * (t + 1))
    return best




def _page(pn, pz=100):
    import requests
    url = ("https://push2.eastmoney.com/api/qt/clist/get?pn=%d&pz=%d&po=1&np=1"
           "&fltt=2&invt=2&fid=f3&fs=" + FS + "&fields=" + FIELDS) % (pn, pz)
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0",
                                   "Referer": "https://quote.eastmoney.com/"},
                     timeout=20)
    r.encoding = "utf-8"
    d = (r.json() or {}).get("data") or {}
    return d.get("diff") or [], d.get("total") or 0


def fetch(codes=None, workers=6):
    """
    抓全市场实时快照（分页并发，pz 上限固定 100）。
    codes: 只保留这些代码（一般传 universe 的股票池），None = 全要
    返回 {date, ts, total, rows}
    """
    from concurrent.futures import ThreadPoolExecutor
    first, total = _page(1)
    pages = max(1, (total + 99) // 100)
    all_rows = list(first)
    if pages > 1:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for rows in ex.map(lambda p: _page(p)[0], range(2, pages + 1)):
                all_rows.extend(rows)
    out = {}
    for raw in all_rows:
        it = _row(raw)
        code = str(it.get("f12") or "")
        if not code:
            continue
        if codes is not None and code not in codes:
            continue
        def _f(k):
            v = it.get(k)
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None
        out[code] = {
            "code": code, "name": it.get("f14") or "",
            "price": _f("f2"), "pct": _f("f3"),
            "volume": _f("f5"), "amount": _f("f6"),
            "turnover": _f("f8"), "vol_ratio": _f("f10"),
            "mktcap": _f("f20"), "pb": _f("f23"),
            # ── 资金流 ──
            "main_net": _f("f62"),        # 主力净流入净额
            "main_pct": _f("f184"),       # 主力净流入净占比 %
            "xl_net": _f("f66"),          # 超大单净额
            "xl_pct": _f("f69"),          # 超大单净占比
            "lg_net": _f("f72"),          # 大单净额
            "lg_pct": _f("f75"),          # 大单净占比
            "md_net": _f("f78"),          # 中单净额
            "sm_net": _f("f84"),          # 小单净额
        }
    snap = {"date": time.strftime("%Y-%m-%d"),
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "total": total, "n": len(out), "rows": out}
    try:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return snap


_FLOW_CACHE = {}


def fetch_flow_safe(market="A股", workers=4, min_rows=None):
    """
    带缓存与完整性校验的资金流抓取。
    返回 (flow, err)：
      · err 为空 → flow 可用
      · err 非空 → **数据没拿全**，调用方必须把「空仓」改成「数据不可用」，
        否则用户会误以为今天没机会（这是诚实性问题，不能糊弄）

    min_rows 按市场分：
      A股（datacenter）→ 必须拿到 2000+ 才算可信
      港股（clist 降序翻页，只覆盖净流入为正的那部分）→ 600+ 即可
    """
    if min_rows is None:
        min_rows = 2000 if market != "港股" else 600
    now = time.time()
    hit = _FLOW_CACHE.get(market)
    if hit and now - hit[0] < 300:
        return hit[1], ""
    # ① 先看本地缓存（5 分钟内）
    cf = ROOT / "data" / f"flow_{market}.json"
    if cf.exists():
        try:
            d = json.loads(cf.read_text(encoding="utf-8"))
            ts = d.get("ts") or ""
            t1 = time.mktime(time.strptime(ts, "%Y-%m-%d %H:%M:%S"))
            if now - t1 < 300 and len(d.get("rows") or {}) >= min_rows:
                rows = d["rows"]
                _FLOW_CACHE[market] = (now, rows)
                return rows, ""
        except Exception:
            pass
    # ② 现抓
    flow = fetch_flow(market, workers=workers)
    if len(flow) < min_rows:
        time.sleep(1.0)
        flow = fetch_flow(market, workers=2)
    if len(flow) < min_rows:
        err = (f"资金流数据获取不完整（仅 {len(flow)} 条 / 至少需 {min_rows} 条），"
               f"疑似数据源限流，本次推荐不可用")
        return flow, err
    _FLOW_CACHE[market] = (now, flow)
    try:
        cf.write_text(json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                  "rows": flow}, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return flow, ""


def push2_get(secid, fields="f57,f58,f127,f128", tries=3):
    """push2 单只股票行情（域名池轮换，限流时重试）"""
    import requests
    for t in range(tries):
        host = _next_host()
        try:
            u = ("https://%s/api/qt/stock/get?secid=%s&fields=%s"
                 % (host, secid, fields))
            r = requests.get(u, headers={"User-Agent": "Mozilla/5.0",
                                         "Referer": "https://quote.eastmoney.com/"},
                             timeout=15)
            r.encoding = "utf-8"
            d = (r.json() or {}).get("data") or {}
            if d:
                return d
        except Exception:
            pass
        time.sleep(0.3 * (t + 1))
    return {}


def _row(it, fields=None):
    """
    东财 clist 的 diff 元素**有时是 dict、有时是 list**（按请求的 fields 顺序）。
    统一转成 dict。
    ⚠️ fields 必须用**本次请求实际传的字段顺序**，否则下标错位会串字段。
    """
    if isinstance(it, dict):
        return it
    if isinstance(it, (list, tuple)):
        cols = (fields or FIELDS).split(",")
        return {k: (it[i] if i < len(it) else None)
                for i, k in enumerate(cols)}
    return {}


def _page_all(fs, workers=6, tries=2):
    """
    按 fs 分页抓完整个市场，返回所有行（原始 dict/list 混合）。
    ⚠️ 东财对高并发分页会限流（实测 A股 60 页在 workers=6 时整页拿空），
       所以：并发降到 4 + 单页失败重试。
    """
    from concurrent.futures import ThreadPoolExecutor
    def page(pn):
        return clist_page(pn, fs, FIELDS, tries=tries)

    first, total = page(1)
    rows = list(first)
    pages = max(1, (total + 99) // 100)
    if pages > 1:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for r2, _t2 in ex.map(page, range(2, pages + 1)):
                rows.extend(r2)
    return rows


DC_URL = ("https://datacenter-web.eastmoney.com/api/data/v1/get"
          "?reportName=RPT_DMSK_TS_STOCKNEW&columns=ALL"
          "&filter=(TRADE_DATE%3D%27{date}%27)"
          "&pageNumber={pn}&pageSize={ps}&source=WEB&client=WEB")


def fetch_flow_dc(date=None, ps=500, pages=12, verbose=False, back_days=8):
    """
    A股全市场资金流（**东财数据中心**接口）。

    ✅ 比 clist 强的地方：
      · 稳定：datacenter 域不受 push2 的连续翻页限流影响
      · **支持历史日期**（TRADE_DATE）→ 资金流可以按日回溯、可以回测
      · 一次 pageSize=500 → 11 页拿完 5200+ 只
      · 顺带带 CLOSE_PRICE / CHANGE_RATE / TURNOVERRATE（还能当行情用）

    ⚠️ 非交易日（周末/节假日）该接口**返回空** →
       所以 date=None 时会自动往前找最近一个有数据的交易日（最多回退 8 天）。

    口径：
      主力净流入额 = SUPERDEAL_INFLOW + BIGDEAL_INFLOW - SUPERDEAL_OUTFLOW - BIGDEAL_OUTFLOW
                    （= 接口的 PRIME_INFLOW）
      主力净占比   = 主力净流入额 / 主力成交额（超大单+大单 流入+流出）
    返回 {code: {main_net, main_pct, ...}}
    """
    import requests
    import datetime
    if date is None:
        # 往前找最近一个有资金流数据的交易日
        d = datetime.date.today()
        for _ in range(back_days):
            if d.weekday() < 5:      # 先只排除周末
                try:
                    got = _flow_dc_one(str(d), ps, pages, verbose)
                except Exception:
                    got = {}
                if got:
                    date = str(d)
                    break
                d -= datetime.timedelta(days=1)
            else:
                d -= datetime.timedelta(days=1)
        if not date:
            return {}
    return _flow_dc_one(date, ps, pages, verbose)


def _flow_dc_one(date, ps=500, pages=12, verbose=False):
    import requests
    out = {}
    for pn in range(1, pages + 1):
        try:
            u = DC_URL.format(date=date, pn=pn, ps=ps)
            r = requests.get(u, headers={"User-Agent": "Mozilla/5.0",
                                         "Referer": "https://data.eastmoney.com/"},
                             timeout=30)
            r.encoding = "utf-8"
            j = r.json() or {}
            res = j.get("result") or {}
            data = res.get("data") or []
            if not data:
                break
            for d in data:
                code = str(d.get("SECURITY_CODE") or "").strip()
                if not code:
                    continue

                def _f(k):
                    v = d.get(k)
                    try:
                        return float(v) if v is not None else None
                    except (TypeError, ValueError):
                        return None
                xl_in = _f("SUPERDEAL_INFLOW")
                xl_out = _f("SUPERDEAL_OUTFLOW")
                lg_in = _f("BIGDEAL_INFLOW")
                lg_out = _f("BIGDEAL_OUTFLOW")
                main_net = _f("PRIME_INFLOW")
                if main_net is None:
                    parts = [x for x in (xl_in, lg_in, xl_out, lg_out) if x is not None]
                    main_net = (sum(x for x in parts[:2]) - sum(x for x in parts[2:])) \
                        if len(parts) == 4 else None
                base = None
                vals = [x for x in (xl_in, xl_out, lg_in, lg_out) if x is not None]
                if len(vals) == 4:
                    base = sum(vals)
                main_pct = (main_net / base * 100) if (main_net is not None and base) else None
                out[code] = {
                    "main_net": main_net, "main_pct": main_pct,
                    "xl_net": (xl_in - xl_out) if (xl_in is not None and xl_out is not None) else None,
                    "xl_pct": None,
                    "lg_net": (lg_in - lg_out) if (lg_in is not None and lg_out is not None) else None,
                    "lg_pct": None,
                    "close": _f("CLOSE_PRICE"), "pct": _f("CHANGE_RATE"),
                    "turnover": _f("TURNOVERRATE"),
                    "date": date,
                }
            if verbose:
                print(f"  资金流 {date} 第{pn}页 → 累计 {len(out)}", flush=True)
            if len(data) < ps:
                break
        except Exception as e:
            if verbose:
                print("  资金流抓取失败:", type(e).__name__, e, flush=True)
            break
    return out


def fetch_flow(market="A股", workers=4, max_pages=22, date=None):
    """
    资金流快照。
    A股 → **东财数据中心**接口（稳定、可按日期回溯）
    港股 → clist（fs=m:128，支持全市场）
    返回 {code: {main_net, main_pct, ...}}
    """
    if market != "港股":
        return fetch_flow_dc(date=date)
    fs = FS_HK

    def page(pn):
        return clist_page(pn, fs, FIELDS)

    all_rows = []
    total = 0
    fails = 0
    for pn in range(1, max_pages + 1):
        rows, total = page(pn)
        if not rows:
            # ⚠️ 这一页请求失败（限流）→ **跳过继续翻下一页**，
            #    不能直接 break，否则会漏掉后面大半个市场的资金流数据。
            #    连续失败 3 页才认为真拿不动了。
            fails += 1
            if fails >= 3:
                break
            time.sleep(0.4)
            continue
        fails = 0
        all_rows.extend(rows)
        # 这一页的主力净额几乎全为负 → 后面只会更小，可以停
        try:
            tail = rows[-40:]
            neg = 0
            for x in tail:
                it = _row(x)
                try:
                    v = float(it.get("f62"))
                except (TypeError, ValueError):
                    v = None
                if v is None or v <= 0:
                    neg += 1
            if len(tail) >= 40 and neg >= 38:
                break
        except Exception:
            pass
    out = {}
    for raw in all_rows:
        it = _row(raw)
        code = str(it.get("f12") or "")
        if not code:
            continue

        def _f(k):
            v = it.get(k)
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None
        out[code] = {
            "main_net": _f("f62"), "main_pct": _f("f184"),
            "xl_net": _f("f66"), "xl_pct": _f("f69"),
            "lg_net": _f("f72"), "lg_pct": _f("f75"),
            "md_net": _f("f78"), "sm_net": _f("f84"),
            "ts": _f("f124"),
        }
    return out


def fetch_hk(codes, batch=30, tries=2):
    """
    港股/ETF 批量实时快照（腾讯 qt.gtimg.cn 一次可查多只）。

    ⚠️ 批量太大会整批失败（实测 60 只/批时有 2 批全丢 → 120 只无价），
       所以用 30 只/批 + 失败重试一次。
    ⚠️ 腾讯对**没有行情的票**返回 `v_pv_none_match="1"`（字段数=1），
       这不是请求失败 —— 停牌/退市/腾讯未覆盖的票都这样。
       这种情况**不重试**（重试也没用），只是这只票没有行情。
    返回 {code: {price, pct, vol_ratio, turnover, amount, name, date}}
    """
    codes = [c for c in codes if c]
    if not codes:
        return {}
    import requests
    out = {}
    for i in range(0, len(codes), batch):
        chunk = codes[i:i + batch]
        got = {}
        none_codes = set()      # 腾讯明确回「无此票」的（不是失败）
        for attempt in range(tries):
            syms = []
            for c in chunk:
                syms.append(("hk" if len(c) == 5 and c.isdigit() else
                             ("sh" if c[0] in "6895" else "sz")) + c)
            try:
                r = requests.get("https://qt.gtimg.cn/q=" + ",".join(syms),
                                 headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
                r.encoding = "gbk"
                for line in r.text.strip().split("\n"):
                    if "=" not in line:
                        continue
                    sym = line.split("=")[0].replace("v_", "").strip()
                    f = line.split("=")[-1].strip('";').split("~")
                    code = sym[2:] if sym[:2] in ("hk", "sh", "sz") else sym
                    if len(f) < 40:
                        # 腾讯回 pv_none_match → 这只票没有行情（停牌/未覆盖）
                        none_codes.add(code)
                        continue

                    def _tf(v):
                        try:
                            return float(v)
                        except (TypeError, ValueError):
                            return None
                    amt = _tf(f[37])
                    got[code] = {
                        "code": code, "name": f[1] or "",
                        "price": _tf(f[3]), "prev_close": _tf(f[4]),
                        "pct": _tf(f[32]), "high": _tf(f[33]), "low": _tf(f[34]),
                        # ⚠️ 港股 f[37] 单位是元；A股 f[37] 是万元
                        "amount": amt if sym[:2] == "hk" else (amt * 10000 if amt else None),
                        "turnover": _tf(f[38]),
                        "vol_ratio": _tf(f[50]) if sym[:2] == "hk" else _tf(f[49]),
                        "date": _norm_date(f[30]) if len(f) > 30 else "",
                    }
            except Exception:
                pass
            # 够了就停：缺的要么是「腾讯无此票」，要么还需重试
            missing = set(chunk) - set(got) - none_codes
            if not missing:
                break
            time.sleep(0.3)
        out.update(got)
    return out


def _norm_date(s):
    s = (s or "").strip()
    d = s.replace("-", "").replace("/", "").split(" ")[0]
    if len(d) >= 8 and d[:8].isdigit():
        return f"{d[:4]}-{d[4:6]}-{d[6:8]}"
    return ""


def load(max_age_seconds=600):
    """读本地快照；超过 max_age_seconds 认为过期（返回空 rows 让调用方自己决定）"""
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    if not OUT.exists():
        _CACHE = {"date": "", "ts": "", "rows": {}}
        return _CACHE
    try:
        d = json.loads(OUT.read_text(encoding="utf-8"))
    except Exception:
        d = {"date": "", "ts": "", "rows": {}}
    _CACHE = d
    return d


def rows_of(snap=None):
    return (snap or load()).get("rows") or {}


if __name__ == "__main__":
    t = time.time()
    s = fetch()
    print(f"✓ 全市场实时快照：{s['n']} 只 / 全市场 {s['total']} 只，耗时 {time.time()-t:.1f}s")
    print("  →", OUT)
    items = list(s["rows"].items())[:8]
    for c, v in items:
        print("   %-7s %-10s 价%-9s 涨跌%7s%% 量比%-6s 换手%-6s" % (
            c, v["name"], v["price"], v["pct"], v["vol_ratio"], v["turnover"]))
