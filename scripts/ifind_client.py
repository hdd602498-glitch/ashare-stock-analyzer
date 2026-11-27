# -*- coding: utf-8 -*-
"""
ifind_client.py —— iFinD（同花顺）数据客户端

封装 3 类能力：
  1) 实时快照   security_highfreq_quotes   → 现价/涨跌幅/量比/换手率/成交额/高低开
  2) 日频指标   get_security_indicators     → K线 + MA/MACD/RSI（表头 markdown 格式）
  3) 资讯       search_news / search_notice / search_trending_news → 利好消息面

同时提供东财/腾讯兜底（iFinD 不可用时自动切换，保证页面永远能出数）。

调用方式：mcode-tools CLI 子进程（Windows 下 .cmd 必须 shell=True）。
"""
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config
import market_ids as mid

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = config.ROOT
# mcode-tools CLI 路径：config 统一管理（环境变量 / config.local.json / 自动探测）
CLI = config.mcode_tools_cli()

# ── 内存缓存（同一次刷新周期内不重复打接口）────────────────────
_CACHE = {}
_CACHE_TTL = 300  # 秒


def _cli_json(*args, timeout=300):
    """调用 mcode-tools 并解包 JSON（兼容裸 JSON / MCP 双层包装）"""
    try:
        r = subprocess.run(
            [CLI] + list(args),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(ROOT), shell=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None, "TIMEOUT"
    out = (r.stdout or "").strip()
    if r.returncode != 0 and not out:
        return None, (r.stderr or "")[:300]
    obj = _parse_json_any(out)
    if obj is None:
        return None, (out or r.stderr or "")[:300]
    return obj, None


def _parse_json_any(text):
    s = (text or "").strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        pass
    dec = json.JSONDecoder()
    for i, ch in enumerate(s):
        if ch not in "{[":
            continue
        try:
            obj, _ = dec.raw_decode(s, i)
            return obj
        except ValueError:
            continue
    return None


_QUOTA_FLAG = {"exhausted": False, "checked_at": 0}


def quota_exhausted(data):
    """
    检测 iFinD 返回的「请求用量已耗尽」提示。
    iFinD MCP 有每日配额，用完后所有接口都返回这段文字而不是报错，
    必须单独识别，否则会被当成"接口故障"反复重试。
    """
    if not data:
        return False
    txt = str(data)
    if "用量已耗尽" in txt or "额度" in txt and "耗尽" in txt:
        _QUOTA_FLAG["exhausted"] = True
        _QUOTA_FLAG["checked_at"] = time.time()
        return True
    return False


def quota_status():
    """返回配额状态描述"""
    if _QUOTA_FLAG["exhausted"]:
        return {
            "exhausted": True,
            "message": "iFinD MCP 每日请求额度已用完（所有 iFinD 接口均不可用）。"
                       "需到 https://mcp.51ifind.com/ 加购额度或次日自动恢复。",
            "hint": "港股行情走腾讯与东财，不受影响；A股实时快照暂不可用。",
        }
    return {"exhausted": False, "message": "", "hint": ""}


def call(name, args=None, timeout=300, cache=True):
    """
    调用 connector 工具，返回 (data, err)
    ⚠️ 缓存命中时也必须返回二元组，否则调用方 `d, err = call(...)` 会报
       "too many values to unpack (expected 2)"。
    """
    key = name + json.dumps(args or {}, ensure_ascii=False, sort_keys=True)
    if cache and key in _CACHE:
        ts, val, cached_err = _CACHE[key]
        if time.time() - ts < _CACHE_TTL:
            return val, cached_err
    obj, err = _cli_json("connector", "call", name, "--args",
                         json.dumps(args or {}, ensure_ascii=False), timeout=timeout)
    if err:
        if cache:
            _CACHE[key] = (time.time(), None, err)
        return None, err
    # ⚠️ iFinD 配额耗尽时返回的是一段说明文字，不是 JSON 数据
    if quota_exhausted(obj):
        if cache:
            _CACHE[key] = (time.time(), None, "quota_exhausted")
        return None, "quota_exhausted"
    data = obj
    # 剥 MCP 双层包装
    if isinstance(data, list) and data and isinstance(data[0], dict) and "text" in data[0]:
        inner = _parse_json_any(data[0].get("text") or "")
        data = inner if inner is not None else data
    if isinstance(data, dict) and "data" in data and isinstance(data["data"], dict):
        data = data["data"]
    if cache:
        _CACHE[key] = (time.time(), data, None)
    return data, None


# ── 1. 实时快照 ──────────────────────────────────────────────
def realtime(symbols, indicators=None, market="A股"):
    """
    实时行情快照。symbols 支持 600977.SH / 600977 / 600977.SH,600999.SH
    返回 {代码: {指标: 值}}
    """
    if indicators is None:
        indicators = "最新价,涨跌幅,量比,换手率,成交额,最高价,最低价,开盘价,昨收价"
    d, err = call("connector__thsifind__security_highfreq_quotes", {
        "market": market, "symbols": symbols, "indicators": indicators,
        "data_mode": "real_time",
    }, timeout=120)
    if err or not d:
        return {}, err or "no data"
    tables = d.get("tables")
    if not tables:
        return {}, "no tables"
    head, rows = tables[0], tables[1:]
    out = {}
    for r in rows:
        rec = dict(zip(head, r))
        out[rec.get("证券代码", "")] = rec
    return out, None


# ── 2. 日频指标（K线 + 技术指标）─────────────────────────────
def _md_tables(answer):
    """
    解析 markdown 表格 → list[list[rows]]
    ⚠️ 表头可能含带 | 的表达式列，split 后单元格数会与表头对不上，
       这里统一按表头长度裁剪/补齐，避免下游 zip/unpack 报
       "too many values to unpack"。
    """
    tables = []
    cur = []
    for line in (answer or "").splitlines():
        line = line.strip()
        if not line.startswith("|"):
            if cur:
                tables.append(cur)
                cur = []
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if all(set(c) <= set("-: ") for c in cells):
            continue  # 分隔行
        cur.append(cells)
    if cur:
        tables.append(cur)
    # 统一每张表的行长度
    out = []
    for tb in tables:
        if not tb:
            continue
        n = len(tb[0])
        tb = [tb[0]] + [(list(r) + [""] * n)[:n] for r in tb[1:]]
        out.append(tb)
    return out


def daily_indicators(query, market="A股", timeout=240):
    """
    日频指标查询。返回 list[table]，每个 table = [header, row, row...]
    口径提醒：iFinD 日频指标在盘中返回的是「昨日收盘后」的数据。
    """
    d, err = call("connector__thsifind__get_security_indicators",
                  {"market": market, "query": query}, timeout=timeout)
    if err or not d:
        return [], err or "no data"
    answer = d.get("answer") or ""
    tables = _md_tables(answer)
    return tables, None


def _tencent_kline(urls, mkt, code, days):
    """
    腾讯日线：多域名轮询。
    ⚠️ 实测 web.ifzq.gtimg.cn 会被 WAF 拦（HTTP 501），
       而 ifzq.gtimg.cn（去掉 web 前缀）正常 —— 与此前记录的坑一致。
    """
    import requests
    last = None
    for url in urls:
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=25)
            if r.status_code != 200:
                last = f"HTTP{r.status_code}"
                continue
            d = r.json()
            data = (d.get("data") or {}).get(mkt) or {}
            ks = data.get("qfqday") or data.get("day") or []
            out = []
            for row in ks:
                if len(row) < 6:
                    continue
                try:
                    out.append({
                        "date": row[0], "open": float(row[1]), "close": float(row[2]),
                        "high": float(row[3]), "low": float(row[4]),
                        "volume": float(row[5]),
                        "amount": float(row[7]) if len(row) > 7 else 0.0,
                    })
                except (ValueError, IndexError):
                    continue
            if out:
                return out
            last = "空数据"
        except Exception as e:
            last = type(e).__name__
    return []


def _bars_from_tencent(code, days=120, mkt=None):
    """
    腾讯行情日线（东财/iFinD 不可用时的兜底源）。
    港股：hk00700 ｜ A股/ETF：sh600977 / sz159740

    ⚠️ 腾讯字段顺序是 [日期, 开, 收, 高, 低, 量]，与东财一致。
    ⚠️ WAF 规则按标的类型不同：
       个股/港股 → ifzq.gtimg.cn（去 web 前缀）正常
       ETF/基金  → web.ifzq.gtimg.cn 正常，去前缀反而 501
       所以两个域名都要试。
    """
    if mkt == mid.MKT_HK:
        sym = "hk" + code
    else:
        sym = ("sh" if code[0] in "6895" else "sz") + code
    urls = [f"https://{h}/appstock/app/fqkline/get?param={sym},day,,,{days},qfq"
            for h in ("ifzq.gtimg.cn", "web.ifzq.gtimg.cn")]
    return _tencent_kline(urls, sym, code, days)


def _cache_save(market, code, bars, source):
    """写入K线缓存（限流时保底用）"""
    try:
        import kline_cache
        kline_cache.save(market or "A股", code, bars, source)
    except Exception:
        pass


def _cache_load(market, code, max_age_days=None):
    """读K线缓存 → (bars, meta)"""
    try:
        import kline_cache
        return kline_cache.load(market or "A股", code, max_age_days)
    except Exception:
        return None, None


def daily_bars(code, name="", days=120, suffix=".SH", secid=None, max_seconds=45,
               market=None):
    """
    拉取日线K线，返回 (bars, source)

    ⚠️ 口径说明（2026-11-18 实测）：
      iFinD 日频接口的 OHLC 列存在系统性缺失（约 38% 的行只有收盘价，
      表现为每 10 行填 1 行），**不能单独作为 K 线主源**。
      因此本函数以东财 push2his（一次请求拿全量、同源前复权）为主源，
      iFinD 日频用于指标补充与收盘价校验；两边都失败才返回空。

    secid: 港股必须传（如 116.00700），A股可省略
    max_seconds: 单只标的的总耗时上限（东财限流时重试会拖很久）
    """
    import time as _t
    t0 = _t.time()
    em_err = ""

    # ── 本地缓存优先（限流时保底）────────────────────────────
    try:
        import kline_cache
        cb, cmeta = kline_cache.load(market or "A股", code)
        if cb and cmeta and not cmeta.get("stale"):
            return cb[-days:], "cache"
    except Exception:
        pass

    # ── 腾讯兜底（港股/A股/ETF 都可用）──
    # ⚠️ 港股优先腾讯；A股/ETF 也加腾讯，因为 iFinD 配额可能耗尽
    if market in (mid.MKT_HK, mid.MKT_A, mid.MKT_ETF):
        tk = _bars_from_tencent(code, days, mkt=market)
        if len(tk) >= max(20, int(days * 0.6)):
            _cache_save(market, code, tk, "tencent")
            return tk[-days:], "tencent"
        em_err += f" tencent={len(tk)}根"

    em_bars, em_err2 = _bars_from_em(code, days, secid=secid, deadline=t0 + max_seconds)
    if em_bars:
        _cache_save(market, code, em_bars, "eastmoney")
        return em_bars, "eastmoney"
    em_err = (em_err + " " if em_err else "") + f"em={em_err2}"

    # ── 腾讯兜底（东财失败后再试一次）──
    if market in (mid.MKT_HK, mid.MKT_A, mid.MKT_ETF):
        tk = _bars_from_tencent(code, days, mkt=market)
        if len(tk) >= max(20, int(days * 0.6)):
            _cache_save(market, code, tk, "tencent")
            return tk[-days:], "tencent"
        em_err += f" tencent2={len(tk)}根"

    # ── 最后兜底：陈旧缓存（数据源全被限流时）────────────────
    cb, cmeta = _cache_load(market, code)
    if cb:
        return cb[-days:], "cache-stale"

    if _t.time() - t0 > max_seconds:
        return [], f"超时({_t.time()-t0:.0f}s) {em_err}"

    # ── iFinD 兜底（仅 A股可靠）──
    # ⚠️ iFinD 对港股只返回证券名称、指标列是空的，
    #    解析出来会把别的数字当收盘价（实测腾讯 close=0.64，其实是涨跌幅），
    #    所以港股绝对不能走这条兜底。
    if not (secid and (secid.startswith("116.") or
                        secid.startswith(("105.", "106.", "107.", "153.")))):
        sym = f"{code}{suffix}"
        q = (f"{name}({sym})最近{days}个交易日的开盘价、最高价、最低价、收盘价、"
             f"成交量、成交额、换手率")
        tables, err = daily_indicators(q, timeout=300)
        bars = _bars_from_tables(tables)
        if bars:
            _cache_save(market, code, bars, "ifind")
            return bars, "ifind"
        cb2, _m2 = _cache_load(market, code)
        if cb2:
            return cb2[-days:], "cache-stale"
        return [], f"em={em_err} ifind={err}"
    return [], em_err


def _bars_from_em(code, days=120, secid=None, min_ratio=0.6, deadline=None):
    """
    东财日线（前复权，一次拿全量）。
    ⚠️ beg=0 会让 lmt 失效并返回全部历史（实测 2494 根），
    必须用 beg 指定起始日期，lmt 才会生效。
    ⚠️ 限流时可能只返回部分K线（实测只要到 100 根），
    所以要校验完整性，不达标就重试。
    deadline: 绝对时间戳，超时就不再重试
    """
    try:
        import requests
        from datetime import datetime, timedelta
        if secid is None:
            secid = _em_secid(code)
        # beg 要留足余量：港股交易日密度与A股不同，
        # 实测 beg 太近会导致只返回部分K线（100/180 根），
        # 这里按 3 倍天数 + 60 天冗余，确保 lmt 能取满。
        beg = (datetime.now() - timedelta(days=int(days * 3.0) + 60)).strftime("%Y%m%d")
        url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get"
               f"?secid={secid}&fields1=f1,f2,f3,f4,f5,f6"
               "&fields2=f51,f52,f53,f54,f55,f56,f57&klt=101&fqt=1"
               f"&beg={beg}&end=20500101&lmt={int(days) + 10}")

        def _do():
            em_throttle()
            r = requests.get(url, headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://quote.eastmoney.com/",
            }, timeout=25)
            ks = (r.json().get("data") or {}).get("klines") or []
            out = []
            seen_dates = set()
            for k in ks:
                q2 = k.split(",")
                if len(q2) < 7:
                    continue
                # ⚠️ 港股偶尔返回重复日期的K线 → 去重（保留后一条）
                if q2[0] in seen_dates:
                    out = [x for x in out if x["date"] != q2[0]]
                seen_dates.add(q2[0])
                out.append({"date": q2[0], "open": float(q2[1]), "close": float(q2[2]),
                            "high": float(q2[3]), "low": float(q2[4]),
                            "volume": float(q2[5]), "amount": float(q2[6])})
            # 去重后按日期升序
            out.sort(key=lambda x: x["date"])
            # 完整性校验：条数不足就当作失败，触发重试
            if len(out) < max(20, int(days * min_ratio)):
                raise RuntimeError(f"K线不完整: {len(out)}/{days}")
            return out

        tries = 6
        if deadline:
            tries = max(1, min(tries, 3))
        out = em_retry(_do, tries=tries, deadline=deadline)
        return (out[-days:], None) if out else ([], "empty")
    except Exception as e:
        return [], str(e)[:200]


def tx_quote(code, mkt):
    """
    腾讯行情快照（东财/iFinD 都不可用时的兜底）。
    港股 hk00700 ｜ A股 sh600977 / sz002739

    ⚠️ A股与港股的字段布局不同，不能用同一组下标（实测核对）：

      共同：f[1] 名称  f[3] 最新价  f[4] 昨收  f[5] 今开
            f[32] 涨跌幅%  f[33] 最高  f[34] 最低  f[37] 成交额  f[38] 换手率%

      A股/ETF：f[37] 成交额单位=万元（需 ×10000）
                f[49] 量比   f[50] 委差
      港股：  f[37] 成交额单位=元（直接用）
                f[48] 52周最高  f[49] 52周最低（⚠️ 不是量比）
                f[50] 量比

    量比口径已用本地K线交叉验证（8只港股：腾讯 f[50]=2.95 vs 自算 2.81 等，逐项吻合）。
    """
    try:
        import requests
        if mkt == mid.MKT_HK:
            sym = "hk" + code
        else:
            sym = ("sh" if code[0] in "6895" else "sz") + code
        url = f"https://qt.gtimg.cn/q={sym}"
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        r.encoding = "gbk"
        line = r.text.strip().split("=")[-1].strip('";')
        f = line.split("~")
        if len(f) < 40:
            return {}
        is_hk = (mkt == mid.MKT_HK)
        amount = _tf(f[37])
        if is_hk:
            # 港股：f[37] 已经是元
            amount_yuan = amount
            vr = _tf(f[50]) if len(f) > 50 else None
        else:
            # A股/ETF：f[37] 是万元 → 统一转成元
            amount_yuan = amount * 10000 if amount is not None else None
            vr = _tf(f[49]) if len(f) > 49 else None
        return {
            "code": code, "name": f[1],
            "price": _tf(f[3]), "prev_close": _tf(f[4]), "open": _tf(f[5]),
            "high": _tf(f[33]), "low": _tf(f[34]),
            "pct": _tf(f[32]), "amount": amount_yuan,
            "turnover": _tf(f[38]), "vol_ratio": vr,
            "volume": _tf(f[36]),
            "time": f[30] if len(f) > 30 else "",
            "date": _norm_tx_date(f[30]) if len(f) > 30 else "",
        }
    except Exception:
        return {}


def _norm_tx_date(s):
    """腾讯快照时间字段 → YYYY-MM-DD
    A股格式 "20261119161500"；港股格式 "2026/11/19 16:08:13"
    """
    s = (s or "").strip()
    if not s:
        return ""
    d = s.replace("-", "").replace("/", "").split(" ")[0]
    if len(d) >= 8 and d[:8].isdigit():
        return f"{d[:4]}-{d[4:6]}-{d[6:8]}"
    return ""


def _tf(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def tx_index_quote(sym):
    """
    腾讯指数快照：hkHSI 恒生指数 / hkHSTECH 恒生科技
    返回 {name, price, pct} 或 None
    """
    try:
        import requests
        r = requests.get(f"https://qt.gtimg.cn/q={sym}",
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        r.encoding = "gbk"
        f = r.text.strip().split("=")[-1].strip('";').split("~")
        if len(f) < 40:
            return None
        return {"name": f[1], "price": _tf(f[3]), "pct": _tf(f[32])}
    except Exception:
        return None


def em_quote(secid):
    """
    东财实时快照（通用，覆盖 A股/港股/ETF）
    返回 dict 或 {}
    字段：f57 代码 f58 名称 f43 最新 f60 昨收 f170 涨跌幅(%) f168 换手
          f44 最高 f45 最低 f46 今开 f47 成交量 f48 成交额
    """
    try:
        import requests
        url = ("https://push2.eastmoney.com/api/qt/stock/get?secid=" + secid +
               "&fields=f43,f44,f45,f46,f47,f48,f57,f58,f60,f168,f169,f170")

        def _do():
            em_throttle()
            r = requests.get(url, headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://quote.eastmoney.com/",
            }, timeout=20)
            return r.json().get("data") or {}

        d = em_retry(_do, tries=4)
        if not d or d.get("f43") in (None, "-"):
            return {}

        def _raw(k):
            v = d.get(k)
            if v in (None, "-", ""):
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        # 东财价格字段带 2~3 位小数缩放：
        #   A股/ETF → f43=3582 表示 35.82（÷100）
        #   港股   → f43=358200 表示 358.200（÷1000）
        # 用昨收与最新价的关系判断缩放倍数更稳妥。
        p_raw = _raw("f43")
        pc_raw = _raw("f60")
        div = 100.0
        if p_raw is not None and pc_raw is not None:
            # 港股价格通常 > 1000（原始值），缩放 1000
            if max(p_raw, pc_raw) >= 10000:
                div = 1000.0
        def _p(k, d2=1.0):
            v = _raw(k)
            return None if v is None else v / d2

        pct_raw = _raw("f170")
        return {
            "code": d.get("f57"), "name": d.get("f58"),
            "price": _p("f43", div), "prev_close": _p("f60", div),
            "pct": None if pct_raw is None else pct_raw / 100.0,
            "high": _p("f44", div), "low": _p("f45", div), "open": _p("f46", div),
            "volume": _raw("f47"), "amount": _raw("f48"),
            "turnover": None if _raw("f168") is None else _raw("f168") / 100.0,
        }
    except Exception:
        return {}


def _norm_head(h):
    """表头归一化：去掉『（单位：xx）』后缀、空格"""
    return h.split("（")[0].split("(")[0].strip()


def _num(v):
    """解析 iFinD 数值：支持 13.1911亿 / 8381.949万 / 1.2万 / 普通数字 / 负号"""
    if v is None:
        return None
    s = str(v).strip().replace(",", "")
    if not s or s in ("-", "--", "None"):
        return None
    mult = 1.0
    if s.endswith("亿"):
        mult, s = 1e8, s[:-1]
    elif s.endswith("万"):
        mult, s = 1e4, s[:-1]
    elif s.endswith("千"):
        mult, s = 1e3, s[:-1]
    if s.endswith("%"):
        s = s[:-1]
    try:
        return float(s) * mult
    except ValueError:
        return None


def _bars_from_tables(tables):
    """从 iFinD markdown 表里拼出 K线（表头需含 日期/收盘价）"""
    merged = {}
    for tb in tables:
        if not tb:
            continue
        head = [_norm_head(h) for h in tb[0]]
        idx = {h: i for i, h in enumerate(head)}
        if "日期" not in idx or "收盘价" not in idx:
            continue
        for row in tb[1:]:
            d = row[idx["日期"]] if len(row) > idx["日期"] else ""
            if not d:
                continue
            rec = merged.setdefault(d, {"date": d})
            for key, col in (("close", "收盘价"), ("high", "最高价"), ("low", "最低价"),
                             ("open", "开盘价"), ("volume", "成交量"), ("amount", "成交额")):
                if col in idx and len(row) > idx[col]:
                    n = _num(row[idx[col]])
                    if n is not None:
                        rec[key] = n
    bars = [b for b in merged.values() if "close" in b]
    bars.sort(key=lambda x: x["date"])
    # ⚠️ 防呆：iFinD 对港股只返回名称、指标列为空，
    #    解析出的 close 可能是「涨跌幅」等其它字段（实测腾讯 close=0.64）。
    #    收盘价必须在合理区间（>0.01 且 < 100000），否则丢弃这批数据。
    ok = []
    for b in bars:
        c = b.get("close")
        if c is None or not (0.01 < c < 100000):
            continue
        ok.append(b)
    return ok


def _em_secid(code):
    """东财 secid：6/9 开头沪市=1，其余深市=0"""
    return ("1." if code[0] in "689" else "0.") + code


def em_retry(func, *args, tries=6, deadline=None, **kw):
    """
    东财接口偶发 RemoteDisconnected（连接被重置 / 限流）。
    实测：同一次请求可能连续失败 2~3 次才成功，所以重试次数要给够，
    且必须用指数退避（连续请求太快会被拒）。
    deadline: 绝对时间戳，超时立即放弃（避免单只标的拖垮整批）
    """
    import time
    last = None
    for i in range(tries):
        if deadline and time.time() > deadline:
            break
        try:
            return func(*args, **kw)
        except Exception as e:
            last = e
            if i < tries - 1:
                wait = 0.7 * (i + 1) ** 1.6   # 0.7 / 2.1 / 4.2 / 6.9 / 10.3 秒
                if deadline:
                    remain = deadline - time.time()
                    if remain <= 0:
                        break
                    wait = min(wait, remain)
                time.sleep(wait)
    raise last if last else RuntimeError("em_retry failed")


# ── 东财全局节流 ────────────────────────────────────────────
# 实测：并发/高频请求会被东财限流（连续 RemoteDisconnected，
#       A股/港股全挂，通常几分钟后自动恢复）。
# 所有东财请求走这个锁串行化，并保证最小间隔。
# ⚠️ 间隔别调太小：实测 0.28s 仍会触发长期封禁，0.6s 更稳。
_EM_LOCK = threading.Lock()
_EM_LAST = [0.0]
_EM_MIN_GAP = 0.6      # 两次东财请求的最小间隔（秒）


def em_throttle():
    """取到东财请求许可：串行 + 最小间隔"""
    with _EM_LOCK:
        gap = time.time() - _EM_LAST[0]
        if gap < _EM_MIN_GAP:
            time.sleep(_EM_MIN_GAP - gap)
        _EM_LAST[0] = time.time()


# ── 3. 资讯消息面 ──────────────────────────────────────────
def news(code, name="", days=45, size=8):
    """
    个股新闻（含利好/利空倾向标注）
    ⚠️ search_news 的 time_start 是必填参数，缺了会直接报 Invalid arguments。
    ⚠️ name 为空时不能只靠代码查（部分接口对 "(600519.SH)" 这种无名称查询会返回异常结构），
       此时用代码本身作为关键词。
    """
    from datetime import datetime, timedelta
    end = datetime.now().strftime("%Y-%m-%d")
    start = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    q = f"{name} {code}".strip() if name else str(code)
    q = f"{q} 公告 业绩 订单 中标 利好 利空".strip()
    d, err = call("connector__thsifind__search_news", {
        "query": q, "size": size, "time_start": start, "time_end": end,
    }, timeout=180)
    if err or not d:
        # ⚠️ iFinD 配额耗尽 / 失败 → 东财新闻兜底
        fb, _e = em_news(code, name, size)
        return fb, (err or "") + " (用东财兜底)" if fb else (err or "no data")
    items = _as_list(d.get("data"))
    if not items:
        fb, _e = em_news(code, name, size)
        if fb:
            return fb, "iFinD空结果(东财兜底)"
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        title = it.get("资讯标题", "")
        content = it.get("资讯内容", "") or ""
        out.append({
            "title": title,
            "content": content[:600],
            "date": it.get("日期", ""),
            "url": it.get("URL", ""),
            "sentiment": classify_sentiment(title, content),
        })
    return out, None


def notices(code, name="", size=8, mkt=None):
    """公告"""
    from datetime import datetime, timedelta
    end = datetime.now().strftime("%Y-%m-%d")
    start = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
    q = f"{name} {code}".strip() if name else str(code)
    q = f"{q} 公告 重大事项".strip()
    d, err = call("connector__thsifind__search_notice", {
        "query": q, "size": size, "time_start": start, "time_end": end,
    }, timeout=180)
    if err or not d:
        # ⚠️ iFinD 配额耗尽 / 失败 → 东财公告兜底（港股走公开检索）
        fb, _e = em_notices(code, mkt=mkt, size=size, name=name)
        return fb, (err or "") + " (用东财兜底)" if fb else (err or "no data")
    items = _as_list(d.get("data"))
    if not items:
        fb, _e = em_notices(code, mkt=mkt, size=size, name=name)
        if fb:
            return fb, "iFinD空结果(东财兜底)"
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        title = it.get("资讯标题", "") or it.get("公告标题", "")
        content = it.get("资讯内容", "") or it.get("公告内容", "") or ""
        out.append({
            "title": title, "content": content[:600],
            "date": it.get("日期", ""), "url": it.get("URL", ""),
            "sentiment": classify_sentiment(title, content),
        })
    return out, None


def _as_list(items):
    """data 字段可能是 list 或 JSON 字符串"""
    if isinstance(items, str):
        items = _parse_json_any(items)
    return items if isinstance(items, list) else []


# ── 东财新闻/公告（iFinD 配额耗尽时的兜底）──────────────────
def em_notices(code, mkt=None, size=8, name=""):
    """东财个股公告。

    ⚠️ A股：np-anotice-stock 接口直接可用。
    ⚠️ 港股：东财个股公告接口对港股**一律返回空**（实测 00700 / 116.00700
       / ann_type=0 三种写法都是 0 条），改走公开检索「{名称} 公告」兜底。
    """
    try:
        import requests
        import re as _re
        if mkt == mid.MKT_HK:
            raw = _em_search_items(f"{name or code} 公告", size * 3)
            items = []
            for it in raw:
                title = _re.sub(r"<[^>]+>", "", it.get("title") or "")
                content = _re.sub(r"<[^>]+>", "", it.get("content") or "")
                items.append({
                    "title": title, "content": content[:600],
                    "date": (it.get("date") or "")[:10],
                    "url": it.get("url") or "",
                    "sentiment": classify_sentiment(title, content),
                })
            # 优先保留公告类条目；若一条都没有则退回全部检索结果
            marked = [x for x in items if any(k in x["title"] for k in ANN_MARKERS)]
            return (marked or items)[:size], None
        mktcode = "1" if code[0] in "6895" else "0"
        url = ("https://np-anotice-stock.eastmoney.com/api/security/ann"
               f"?sr=-1&page_size={size}&page_index=1&ann_type=A&client_source=web"
               f"&stock_list={code}")
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0",
                                       "Referer": "https://quote.eastmoney.com/"},
                         timeout=20)
        lst = ((r.json() or {}).get("data") or {}).get("list") or []
        out = []
        for it in lst:
            title = it.get("title") or ""
            title = _re.sub(r"<[^>]+>", "", title)
            content = it.get("content") or ""
            content = _re.sub(r"<[^>]+>", "", content)
            dt = it.get("display_time") or it.get("notice_date") or ""
            out.append({
                "title": title, "content": content[:600],
                "date": dt[:10], "url": f"https://data.eastmoney.com/notices/detail/{code}/{it.get('art_code','')}.html",
                "sentiment": classify_sentiment(title, content),
            })
        return out, None
    except Exception as e:
        return [], str(e)[:120]


# 港股公告识别关键词（公开检索兜底时用来挑公告类条目）
ANN_MARKERS = ("公告", "公布", "财报", "业绩", "中期", "年度业绩", "分红", "派息",
               "回购", "增持", "减持", "配售", "分拆", "上市", "退市", "停牌",
               "复牌", "供股", "供股", "董事会", "股东会", "盈利预告", "盈警")


def _em_search_items(kw, size=8):
    """东财公开搜索接口，返回原始条目列表"""
    import requests
    param = ('{"uid":"","keyword":"%s","type":["cmsArticleWebOld"],'
             '"client":"web","clientType":"web","clientVersion":"curr",'
             '"param":{"cmsArticleWebOld":{"searchScope":"default",'
             '"sort":"default","pageIndex":1,"pageSize":%d}}}'
             % (kw.replace('"', ""), size))
    url = ("https://search-api-web.eastmoney.com/search/jsonp?cb=x&param="
           + requests.utils.quote(param))
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0",
                                   "Referer": "https://so.eastmoney.com/"},
                     timeout=20)
    txt = r.text
    if txt.startswith("x("):
        txt = txt[2:-1] if txt.endswith(")") else txt[2:]
    d = json.loads(txt) if txt.strip() else {}
    return ((d.get("result") or {}).get("cmsArticleWebOld") or [])


def em_news(code, name="", size=8):
    """东财个股新闻（搜索接口）"""
    try:
        import re as _re
        raw = _em_search_items(name or code, size)
        out = []
        for it in raw:
            title = _re.sub(r"<[^>]+>", "", it.get("title") or "")
            content = _re.sub(r"<[^>]+>", "", it.get("content") or "")
            out.append({
                "title": title, "content": content[:600],
                "date": (it.get("date") or "")[:10],
                "url": it.get("url") or "",
                "sentiment": classify_sentiment(title, content),
            })
        return out, None
    except Exception as e:
        return [], str(e)[:120]


POSITIVE = ["中标", "订单", "增持", "回购", "业绩预增", "预增", "增长", "利好", "扭亏",
            "超预期", "新高", "合作", "签约", "获批", "批准", "投产", "涨价", "分红",
            "重组", "收购", "注入", "获批", "利好"]
NEGATIVE = ["减持", "预减", "亏损", "下滑", "退市", "违规", "处罚", "立案", "诉讼",
            "质押", "冻结", "商誉减值", "退坡", "利空", "下调", "终止", "辞职",
            "解禁", "问询", "警示", "ST"]


def classify_sentiment(title, content):
    """关键词倾向打分 → 利好/利空/中性"""
    text = (title or "") + " " + (content or "")[:400]
    pos = sum(1 for k in POSITIVE if k in text)
    neg = sum(1 for k in NEGATIVE if k in text)
    if pos > neg:
        return "利好"
    if neg > pos:
        return "利空"
    return "中性"


# ── 4. 智能选股 ────────────────────────────────────────────
def screen(query, market="股票", timeout=240):
    """
    iFinD 智能选股，返回 list[dict]
    ⚠️ 该接口多数情况下返回的是 markdown 文本（tables 为空），
       表头用「股票代码 / 股票简称」，与其它接口的「证券代码 / 证券简称」不同，
       两种都要兼容。
    """
    d, err = call("connector__thsifind__search_securities",
                  {"market": market, "query": query}, timeout=timeout)
    if err or not d:
        return [], err or "no data"
    tables = d.get("tables")
    if tables:
        head, rows = tables[0], tables[1:]
        out = []
        for r in rows:
            rec = dict(zip(head, r))
            rec["_code"] = rec.get("证券代码") or rec.get("股票代码", "")
            rec["_name"] = rec.get("证券简称") or rec.get("股票简称", "")
            out.append(rec)
        return out, None
    ans = d.get("answer")
    if ans:
        return _screen_from_md(ans), None
    return [], "no tables/answer"


def _screen_from_md(answer):
    """
    解析 markdown 选股结果表。
    ⚠️ 表头里可能含带 | 的表达式（如 `{(}A{-}B{)}`），
       导致 split("|") 出来的单元格数与表头对不上 → 必须按表头长度截断/补齐。
    """
    out = []
    for tb in _md_tables(answer):
        if len(tb) < 2:
            continue
        head = tb[0]
        n = len(head)
        for row in tb[1:]:
            if len(row) != n:
                # 单元格数不匹配时，按表头长度裁剪或补空
                row = (list(row) + [""] * n)[:n]
            rec = dict(zip(head, row))
            rec["_code"] = rec.get("证券代码") or rec.get("股票代码", "")
            rec["_name"] = rec.get("证券简称") or rec.get("股票简称", "")
            if rec["_code"]:
                out.append(rec)
    return out


def market_snapshot():
    """大盘指数实时快照"""
    d, err = realtime("上证指数,深证成指,创业板指,科创50", market="指数")
    return d, err


if __name__ == "__main__":
    print("== 实时快照 ==")
    rt, e = realtime("600977.SH,002739.SZ")
    print(e or json.dumps(rt, ensure_ascii=False)[:400])
    print("\n== 日线 ==")
    bars, e = daily_bars("600977", "中国电影", days=30, suffix=".SH")
    print(e or f"{len(bars)} 根，末根: {bars[-1] if bars else None}")
