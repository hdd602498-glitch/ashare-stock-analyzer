# -*- coding: utf-8 -*-
"""
server.py —— 炒股分析平台 · 本地服务

启动：python scripts/server.py [--port 8770]
访问：http://127.0.0.1:8770

只监听 127.0.0.1（仅本机可访问），不暴露到公网。
"""
import argparse
import json
import sys
import threading
import time
import traceback
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import indicators as ind
import ifind_client as ic
import predictor as pred
import screener as sc
import universe as uni
import market_ids as mid
import symbol_search as ss

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"

_lock = threading.Lock()
_cache = {"market": (0, None), "stock": {}}
_STOCK_TTL = 300     # 个股分析结果缓存 5 分钟

# A股大盘指数（iFinD 配额耗尽时的腾讯兜底）
A_INDEXES = [("沪深300", "sh000300"), ("深证成指", "sz399001"),
             ("创业板指", "sz399006"), ("科创50", "sh000688")]

# ── A股全市场快照重建（后台线程，约 2 分钟）────────────────
_UNI_UPDATE = {"status": "idle", "msg": "", "ts": "", "progress": ""}


def start_universe_update(days=180, workers=12):
    """后台重建 A 股全市场特征快照（抓全市场日线 → 重算指标）"""
    with _lock:
        if _UNI_UPDATE.get("status") == "running":
            return dict(_UNI_UPDATE)
        _UNI_UPDATE.update(status="running", msg="正在抓取全市场日线…",
                           ts=time.strftime("%H:%M:%S"), progress="0%")
    uni._CACHE = None

    def run():
        try:
            import update_universe
            update_universe.build_with_bars(days=days, workers=workers, verbose=False)
            with _lock:
                _UNI_UPDATE.update(status="done", msg="✓ 全市场快照已更新到最新收盘",
                                   ts=time.strftime("%H:%M:%S"), progress="100%")
        except Exception as e:
            with _lock:
                _UNI_UPDATE.update(status="error", msg=f"失败：{type(e).__name__}: {e}",
                                   ts=time.strftime("%H:%M:%S"), progress="")
    threading.Thread(target=run, daemon=True).start()
    return dict(_UNI_UPDATE)


# ══════════════════════════════════════════════════════════════
#  业务逻辑
# ══════════════════════════════════════════════════════════════
def get_market(market=None):
    """大盘环境（带 5 分钟缓存）。A股走 iFinD 指数（配额耗尽则腾讯兜底），港股走腾讯指数快照"""
    market = market or mid.MKT_A
    ckey = f"market_{market}"
    with _lock:
        ts, val = _cache.get(ckey, (0, None))
        if val is not None and time.time() - ts < 300:
            return val
    items = []
    err = None
    if market in (mid.MKT_A, mid.MKT_ETF):
        idx, err = ic.market_snapshot()
        for code, rec in (idx or {}).items():
            try:
                p = float(rec.get("涨跌幅"))
                last = float(rec.get("最新价"))
            except (TypeError, ValueError):
                continue
            items.append({"name": rec.get("证券简称", ""), "code": code,
                          "last": last, "pct": round(p, 2)})
        if not items:
            # ⚠️ iFinD 配额耗尽 → 腾讯指数快照兜底（沪深300/深证/创业板/科创50）
            for nm, sym in A_INDEXES:
                q = ic.tx_index_quote(sym)
                if q and q.get("price") is not None:
                    items.append({"name": nm, "code": sym,
                                  "last": q["price"], "pct": q.get("pct")})
            if items:
                err = None
    else:
        # 港股 → 恒生指数 / 恒生科技
        # ⚠️ 东财的指数接口（100.HSI / 124.HSTECH）取不到数据，
        #    实测用腾讯指数快照更可靠。
        idxs = [("恒生指数", "hkHSI"), ("恒生科技", "hkHSTECH")]
        for nm, sym in idxs:
            q = ic.tx_index_quote(sym)
            if q and q.get("price") is not None:
                items.append({"name": nm, "code": sym,
                              "last": q["price"], "pct": q.get("pct")})
    regime, detail = pred.market_regime({i["name"]: {"pct": i["pct"]} for i in items})
    out = {"items": items, "regime": regime, "detail": detail, "err": err,
           "market": market}
    with _lock:
        _cache[ckey] = (time.time(), out)
    return out


def resolve_code(q):
    """
    输入 → (code, name)。多市场：A股 / 港股 / ETF
    优先用东财搜索接口（能区分同名不同市场，如 阿里巴巴 → 港股09988）
    """
    q = (q or "").strip()
    if not q:
        return None, None
    u = uni.load_universe()
    # A股本地快照命中（最快，且能离线）
    if q.isdigit() and len(q) == 6:
        name = u.get(q, {}).get("name", "")
        if name:
            return q, name
    if not q.isdigit():
        for code, f in u.items():
            if f.get("name") == q:
                return code, f.get("name")
        hits = [(code, f.get("name")) for code, f in u.items()
                if q in (f.get("name") or "")]
        if hits:
            return hits[0]
    # 跨市场搜索
    try:
        h = ss.resolve(q)
        if h:
            return h["code"], h.get("name", "")
    except Exception as e:
        print("  跨市场解析失败:", e)
    return None, None


def analyze_stock(code, name="", market=None, use_cache=True):
    """
    单只票的完整分析（A股 / 港股 / ETF）

    数据通道分工（实测）：
      · A股/ETF → iFinD 实时快照（官方量比）+ 东财/腾讯日线
      · 港股     → iFinD 实时不支持，走腾讯（快照 + 日线）+ 东财兜底
    """
    # 结果缓存：同一只票 5 分钟内不重复打接口（东财限流时很关键）
    ckey = f"{market or 'auto'}:{code}"
    if use_cache:
        with _lock:
            hit = _cache["stock"].get(ckey)
            if hit and time.time() - hit[0] < _STOCK_TTL:
                return hit[1]

    def _f(v, default=0.0):
        """安全转 float：空串/None/非数值 → default"""
        try:
            if v is None or v == "":
                return default
            return float(v)
        except (TypeError, ValueError):
            return default

    # ── 判定市场 ──
    if not market:
        h = ss.resolve(code) if not code.isdigit() else None
        if h:
            market, name = h["market"], h.get("name", "") or name
        else:
            market, _ = mid.detect_market(code)
            market = market or mid.MKT_A
    elif not name:
        # 市场已知但名称缺失 → 从本地快照补（A股）
        h = ss.resolve(code)
        if h and h.get("market") == market:
            name = h.get("name", "") or name
        elif market in (mid.MKT_A, mid.MKT_ETF):
            name = uni.load_universe().get(code, {}).get("name", "") or name
    secid = mid.em_secid(market, code)
    if not secid:
        return {"error": f"无法识别市场：{code}", "code": code, "name": name}

    # ── 1) K线（多源：本地缓存 → 东财/腾讯 → 陈旧缓存）──
    bars, src = ic.daily_bars(code, name, days=180, secid=secid, market=market)
    if not bars:
        # 完全取不到K线时，仍返回实时快照，让用户至少看到价格与消息面
        q = (ic.tx_quote(code, market) if market == mid.MKT_HK
             else ic.em_quote(secid) or ic.tx_quote(code, market))
        snap = {}
        if q:
            snap = {
                "最新价": q.get("price"), "涨跌幅": q.get("pct"),
                "最高价": q.get("high"), "最低价": q.get("low"),
                "开盘价": q.get("open"), "昨收价": q.get("prev_close"),
                "成交额": q.get("amount"), "换手率": q.get("turnover"),
                "量比": q.get("vol_ratio"),
                "证券简称": q.get("name"), "证券代码": q.get("code"), "time": "",
            }
        err = {"error": "无法获取该标的的K线数据", "code": code, "name": name,
               "market": market}
        if snap.get("最新价"):
            err["realtime_only"] = True
            err["realtime"] = _clean_snap(snap)
            err["data_note"] = ("数据源当前被限流，无法取到历史K线，"
                                "仅显示实时行情与消息面。稍后重试即可恢复完整分析。")
        return err
    # 数据来源标注：cache-stale 说明用的是本地缓存（数据源被限流）
    data_note = None
    if src == "cache-stale":
        data_note = "数据源当前被限流，显示的是本地缓存数据（最后交易日见下方日期）"
    elif src == "cache":
        data_note = "显示本地缓存数据（数据源限流中）"

    # ── 2) 实时快照 ──
    snap = {}
    if mid.ifind_supports_realtime(market):
        suffix = mid.ifind_symbol(market, code)
        rt, _ = ic.realtime(suffix,
                            indicators="最新价,涨跌幅,量比,换手率,成交额,最高价,最低价,开盘价")
        if rt:
            snap = list(rt.values())[0]
        else:
            # iFinD 配额可能耗尽 → 腾讯兜底
            q = ic.tx_quote(code, market)
            if q and q.get("price") is not None:
                snap = {
                    "最新价": q.get("price"), "涨跌幅": q.get("pct"),
                    "最高价": q.get("high"), "最低价": q.get("low"),
                    "开盘价": q.get("open"), "昨收价": q.get("prev_close"),
                    "成交额": q.get("amount"), "换手率": q.get("turnover"),
                    "量比": q.get("vol_ratio"),
                    "证券简称": q.get("name"), "证券代码": q.get("code"),
                    "time": "", "_tx": True,
                }
    else:
        # 港股：iFinD 实时不支持 → 腾讯优先（更快且不受东财限流），东财兜底
        q = ic.tx_quote(code, market)
        qsrc = "_tx"
        if not q or q.get("price") is None:
            q = ic.em_quote(secid) or q
            qsrc = "_em"
        if q:
            snap = {
                "最新价": q.get("price"), "涨跌幅": q.get("pct"),
                "最高价": q.get("high"), "最低价": q.get("low"),
                "开盘价": q.get("open"), "昨收价": q.get("prev_close"),
                "成交额": q.get("amount"), "换手率": q.get("turnover"),
                "量比": q.get("vol_ratio"),
                "证券简称": q.get("name"), "证券代码": q.get("code"),
                "time": "", qsrc: True,
            }
        # ⚠️ 东财快照被限流时会拿不到 → 用日线末根兜底，至少显示收盘价
        if not snap.get("最新价") and bars:
            last_bar = bars[-1]
            prev_bar = bars[-2] if len(bars) > 1 else last_bar
            px = last_bar.get("close")
            pc = prev_bar.get("close") or px
            snap = {
                "最新价": px,
                "涨跌幅": ((px / pc - 1) * 100) if (px and pc) else None,
                "最高价": last_bar.get("high"), "最低价": last_bar.get("low"),
                "开盘价": last_bar.get("open"), "昨收价": pc,
                "成交额": last_bar.get("amount"),
                "证券简称": name, "证券代码": code,
                "time": "", "_fallback": True,
            }

    # ── 3) 特征 ──
    feats = ind.feature_snapshot(bars)
    # ── 4) 大盘（港股用恒生指数）──
    mk = get_market(market)
    # ── 4b) 消息面 ──
    nm = name or feats.get("name", "")
    nw, nerr = ic.news(code, nm, size=8)
    nt, nterr = ic.notices(code, nm, size=6, mkt=market)
    sentiment = _sentiment(nw, nt)

    # ── 5) 预测 ──
    amount = _f(snap.get("成交额"))
    if not amount:
        amount = sum(b.get("amount") or 0 for b in bars[-20:]) / 20
    # ⚠️ 量比统一用 iFinD 官方值：K线算的是「当日累计量/近5日均量」，
    #    盘中会因为当日只走了一半而严重失真（实测 0.68 vs 官方 1.45）。
    vr_official = None
    if snap.get("量比") not in (None, ""):
        vr_official = _f(snap.get("量比"), None)
    if vr_official is not None:
        feats["vol_ratio"] = vr_official
    hist = pred.stats(code)
    if not hist.get("n"):
        h = pred.stats()
        hist = h if h.get("n") else None
    # 止损位/目标位的基准价 = 昨收价（不是盘中价）
    _base_px = _f(snap.get("昨收价"), None) or feats.get("close")
    p = pred.analyze(feats, market=mk["regime"], market_detail=mk["detail"],
                     amount=amount, hist=hist, sentiment=sentiment,
                     market_type=market, base_price=_base_px)
    # 止损/目标位的语义说明（看跌时止损在**上方**，很容易被误读）
    if p.get("dir") == "看跌":
        p["stop_note"] = ("涨回该位置说明「看跌」判断有误，应止损离场 —— "
                          "止损在**上方**，不是跌破它")
        p["target_note"] = "预期跌到的位置（下跌兑现位），**不是买入价**"
    elif p.get("dir") == "看涨":
        p["stop_note"] = "跌破该位置说明「看涨」判断有误，应止损离场"
        p["target_note"] = "预期涨到的位置（上涨兑现位），**不是买入价**"
    else:
        p["stop_note"] = "跌破该位置说明方向判断有误（震荡区参考下沿）"
        p["target_note"] = "上破该位置为方向转强的参考（震荡区参考上沿），**不是买入价**"
    # 6) 趋势结构解读
    trend = _trend_story(feats, bars, p)

    result = {
        "code": code,
        "name": name or feats.get("name", ""),
        "market": market,
        "market_label": mid.suffix_label(market),
        "secid": secid,
        "source": src,
        "data_note": data_note,
        "bars_count": len(bars),
        "last_bar_date": bars[-1].get("date"),
        "realtime": _clean_snap(snap),
        "features": _clean(feats),
        "prediction": p,
        "trend": trend,
        "news": nw,
        "notices": nt,
        "news_err": nerr,
        "vol_ratio_note": ("量比已换算为 iFinD 官方值（按交易时间折算）；"
                           "K线自算的原始量比在盘中会因当日只走一半而严重失真"),
        "candles": ind.candles(bars, 120),
        "ma5": ind.ma_series(bars, 5),
        "ma20": ind.ma_series(bars, 20),
        "ma60": ind.ma_series(bars, 60),
        "history": hist,
    }
    with _lock:
        _cache["stock"][ckey] = (time.time(), result)
        # 只保留最近 200 条，避免无限增长
        if len(_cache["stock"]) > 200:
            for k in list(_cache["stock"].keys())[:80]:
                _cache["stock"].pop(k, None)
    return result


def _sentiment(news_list, notice_list):
    """
    把新闻/公告汇总成情绪分（-3 ~ +3）
    规则：净利好条数决定强度，最多贡献 ±3 分（映射到 ±7.5 分权重）
    """
    items = list(news_list or []) + list(notice_list or [])
    if not items:
        return None
    pos = sum(1 for x in items if x.get("sentiment") == "利好")
    neg = sum(1 for x in items if x.get("sentiment") == "利空")
    neu = len(items) - pos - neg
    net = pos - neg
    if net == 0:
        label = "消息面中性"
        score = 0
    elif net > 0:
        label = "消息面偏利好"
        score = min(net, 3)
    else:
        label = "消息面偏利空"
        score = -min(abs(net), 3)
    return {"score": score, "label": label, "positive": pos, "negative": neg,
            "neutral": neu, "total": len(items)}


def _clean_snap(snap):
    out = {}
    for k, v in (snap or {}).items():
        try:
            out[k] = float(v)
        except (TypeError, ValueError):
            out[k] = v
    out["_raw_time"] = snap.get("time", "") if snap else ""
    return out


def _clean(d):
    out = {}
    for k, v in (d or {}).items():
        if isinstance(v, float):
            out[k] = round(v, 3)
        else:
            out[k] = v
    return out


def _trend_story(f, bars, p):
    """把指标翻译成人话的趋势分析"""
    st = []
    close = f.get("close")
    ma5, ma10, ma20, ma60 = f.get("ma5"), f.get("ma10"), f.get("ma20"), f.get("ma60")

    if ma20 and close:
        if close > ma20:
            st.append({"tag": "中期趋势", "level": "good",
                       "text": f"股价站上20日线({ma20:.2f})，中期趋势结构完好"})
        else:
            st.append({"tag": "中期趋势", "level": "bad",
                       "text": f"股价跌破20日线({ma20:.2f})，中期趋势走坏"})
    if ma60 and close:
        if close > ma60:
            st.append({"tag": "长期位置", "level": "good",
                       "text": f"股价在60日线({ma60:.2f})上方，处于长期均线之上"})
        else:
            st.append({"tag": "长期位置", "level": "warn",
                       "text": f"股价在60日线({ma60:.2f})下方，长期趋势偏弱"})
    if f.get("ma_align"):
        level = {"多头排列": "good", "空头排列": "bad"}.get(f["ma_align"], "warn")
        st.append({"tag": "均线结构", "level": level,
                   "text": f"当前为{f['ma_align']}（MA5={ma5 and round(ma5,2)} / "
                           f"MA10={ma10 and round(ma10,2)} / MA20={ma20 and round(ma20,2)}）"})
    if f.get("ma5_turn_up"):
        st.append({"tag": "动能拐点", "level": "good",
                   "text": "5日均线由下行转为上行，右侧启动信号出现"})
    if f.get("macd_state"):
        level = {"金叉": "good", "多头区间": "good",
                 "死叉": "bad", "空头区间": "bad"}.get(f["macd_state"], "warn")
        st.append({"tag": "MACD", "level": level,
                   "text": f"MACD处于{f['macd_state']}（DIF={f.get('macd_dif')} / "
                           f"DEA={f.get('macd_dea')}）"})
    vr = f.get("vol_ratio")
    if vr:
        level = "good" if vr >= 1.2 else ("warn" if vr >= 0.9 else "bad")
        st.append({"tag": "量能", "level": level,
                   "text": f"量比 {vr:.2f}，" + ("资金明显进场" if vr >= 1.2 else
                                                ("量能平稳" if vr >= 0.9 else "缩量明显，承接不足"))})
    rsi = f.get("rsi14")
    if rsi is not None:
        if rsi > 80:
            lv, tx = "bad", "严重超买，短期回调压力大"
        elif rsi < 20:
            lv, tx = "good", "严重超卖，具备技术性反弹条件"
        elif rsi > 70:
            lv, tx = "warn", "偏强但已接近超买区"
        elif rsi < 30:
            lv, tx = "warn", "弱势超卖，尚未确认企稳"
        else:
            lv, tx = "good", "处于中性偏强区间"
        st.append({"tag": "RSI", "level": lv, "text": f"RSI14 = {rsi:.1f}，{tx}"})
    if f.get("slope20") is not None:
        sl = f["slope20"]
        lv = "good" if sl > 0.15 else ("bad" if sl < -0.15 else "warn")
        st.append({"tag": "趋势斜率", "level": lv,
                   "text": f"20日回归斜率 {sl:+.2f}%/日，" +
                           ("趋势向上" if sl > 0.15 else ("趋势向下" if sl < -0.15 else "走平"))})
    h20, l20 = f.get("high20"), f.get("low20")
    if close and h20 and l20:
        pos = (close - l20) / (h20 - l20) * 100 if h20 > l20 else 50
        st.append({"tag": "20日区间位置", "level": "good" if 40 <= pos <= 80 else "warn",
                   "text": f"当前价位于20日区间 {pos:.0f}% 位置"
                           f"（区间 {l20:.2f} ~ {h20:.2f}）"})
    if f.get("ret20") is not None:
        st.append({"tag": "区间表现", "level": "good" if f["ret20"] > 0 else "bad",
                   "text": f"近5日 {f.get('ret5') or 0:+.2f}% / 近20日 {f['ret20']:+.2f}% / "
                           f"近60日 {f.get('ret60') or 0:+.2f}%"})
    return st


# ══════════════════════════════════════════════════════════════
#  HTTP 处理
# ══════════════════════════════════════════════════════════════
class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(WEB), **kw)

    def log_message(self, fmt, *args):
        pass  # 静默

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path
        try:
            if path == "/api/market":
                mk = (q.get("market") or ["A股"])[0]
                return self._json(get_market(mk))

            if path == "/api/quota":
                return self._json(ic.quota_status())

            if path == "/api/analyze":
                code = (q.get("code") or [""])[0].strip()
                name = (q.get("name") or [""])[0].strip()
                market = (q.get("market") or [""])[0].strip() or None
                if not code:
                    return self._json({"error": "缺少 code 参数"}, 400)
                # 优先用跨市场解析（能区分同名不同市场）
                if market:
                    try:
                        h = ss.resolve(code, prefer=market)
                        if h:
                            code, name, market = h["code"], h.get("name", "") or name, h["market"]
                    except Exception:
                        pass
                else:
                    c2, n2 = resolve_code(code)
                    if c2:
                        code, name = c2, n2
                return self._json(analyze_stock(code, name, market=market))

            if path == "/api/resolve":
                kw = (q.get("q") or [""])[0].strip()
                prefer = (q.get("market") or [""])[0].strip() or None
                if not kw:
                    return self._json({"error": "缺少 q"}, 400)
                try:
                    hits = ss.search(kw, limit=8, prefer=prefer)
                except Exception as e:
                    hits = []
                if hits:
                    return self._json({"results": hits, "code": hits[0]["code"],
                                       "name": hits[0]["name"],
                                       "market": hits[0]["market"]})
                c, n = resolve_code(kw)
                if not c:
                    return self._json({"error": f"未找到匹配的标的：{kw}"}, 404)
                return self._json({"code": c, "name": n})

            if path == "/api/screen":
                preset = (q.get("preset") or ["右侧启动"])[0]
                sort = (q.get("sort") or [sc.DEFAULT_SORT])[0]
                # ⚠️ 默认只给最强的 10 支（limit=0 表示不限）
                limit_raw = (q.get("limit") or ["10"])[0]
                limit = 0 if str(limit_raw) in ("0", "all") else int(limit_raw)
                market = (q.get("market") or ["A股"])[0]
                # 先算全部命中（排序后），再截断 —— 这样能同时告诉前端「总命中多少只」
                all_rows, err = sc.screen_local(preset, sort=sort, limit=0,
                                                market=market)
                total = len(all_rows)
                rows = all_rows[:limit] if limit else all_rows
                # ── 合并「今日实时表现」（A股走东财全市场快照，港股/ETF 池里已有）──
                live_date = ""
                if market in ("A股", None, ""):
                    try:
                        import market_snapshot as ms
                        snap = ms.load()
                        ts = snap.get("ts") or ""
                        try:
                            age = time.time() - time.mktime(time.strptime(ts, "%Y-%m-%d %H:%M:%S"))
                        except Exception:
                            age = 999
                        if age > 300:          # 超过 5 分钟就重新抓（实测 1.3s）
                            snap = ms.fetch()
                        live_rows = snap.get("rows") or {}
                        live_date = snap.get("date") or ""
                        for r in rows:
                            v = live_rows.get(r.get("code")) or {}
                            if v.get("price") is not None:
                                r["today_price"] = v.get("price")
                            if v.get("pct") is not None:
                                r["today_pct"] = v.get("pct")
                            if v.get("vol_ratio") is not None:
                                r["vol_ratio"] = v.get("vol_ratio")
                    except Exception as e:
                        live_date = f"实时行情刷新失败({type(e).__name__})"
                else:
                    # 港股/ETF：腾讯批量快照取实时「今日表现」
                    try:
                        import market_snapshot as ms
                        import hk_universe
                        pool = hk_universe.load_market(market)
                        codes = [v.get("code") for v in pool.values() if v.get("code")]
                        live = ms.fetch_hk(codes)
                        live_date = "港股/ETF 实时"
                        for r in rows:
                            v = live.get(r.get("code")) or {}
                            if v.get("price") is not None:
                                r["today_price"] = v.get("price")
                            if v.get("pct") is not None:
                                r["today_pct"] = v.get("pct")
                            if v.get("vol_ratio") is not None:
                                r["vol_ratio"] = v.get("vol_ratio")
                    except Exception as e:
                        live_date = f"实时行情刷新失败({type(e).__name__})"
                ud = uni.universe_date()
                if market not in ("A股", None, ""):
                    import hk_universe
                    ud = None
                    for f in hk_universe.load_market(market).values():
                        if f.get("date"):
                            ud = f["date"]
                            break
                # ── 留痕：同一天同一预设只记一次，用于「次日涨幅」验证 ──
                logged = ""
                try:
                    import screen_log
                    _ok, _msg = screen_log.record(preset, market, sort, rows,
                                                  data_date=ud or "",
                                                  limit=limit or 10)
                    logged = _msg
                except Exception as e:
                    logged = f"留痕失败：{type(e).__name__}"
                return self._json({"preset": preset, "sort": sort, "rows": rows,
                                   "err": err, "universe_date": ud,
                                   "market": market, "logged": logged,
                                   "total": total, "live_date": live_date,
                                   "default_limit": sc.DEFAULT_LIMIT})

            if path == "/api/universe/update":
                # 启动/查询 A股全市场快照重建（后台线程）
                if (q.get("action") or ["start"])[0] == "status":
                    return self._json(dict(_UNI_UPDATE))
                d = start_universe_update()
                return self._json(d)

            if path == "/api/market/refresh":
                # 立刻刷新全市场实时快照（1.3 秒），选股页「刷新今日行情」用
                try:
                    import market_snapshot as ms
                    snap = ms.fetch()
                    return self._json({"ok": True, "date": snap.get("date"),
                                       "ts": snap.get("ts"), "n": snap.get("n")})
                except Exception as e:
                    return self._json({"ok": False, "error": str(e)}, 500)

            if path == "/api/picks":
                # 今日抄底参考 / 今日右侧入手参考（追涨）
                market = (q.get("market") or ["A股"])[0]
                try:
                    import picks
                    import market_snapshot as ms
                    mk = get_market(market)
                    regime = mk.get("regime") or "未知"
                    # 实时行情由 picks 内部按需批量拉（只拉候选，不全量）
                    flow, flow_err = ms.fetch_flow_safe(market)
                    d = picks.get_picks(market, regime, live=None, flow=flow,
                                        flow_err=flow_err)
                    # ── 留痕：推荐出去的票也要能被次日验证 ──
                    logged = ""
                    try:
                        import screen_log
                        for tag, key in (("今日抄底", "bottom"), ("今日右侧入手", "momentum")):
                            rows = []
                            for p in (d.get(key) or {}).get("picks", []):
                                rows.append({
                                    "code": p.get("code"), "name": p.get("name"),
                                    "base_price": p.get("close"),
                                    "base_date": p.get("base_date"),
                                    "close": p.get("close"),
                                    "vol_ratio": p.get("vol_ratio"),
                                    "bias5": p.get("bias5"), "bias20": p.get("bias20"),
                                    "rsi14": p.get("rsi14"), "slope20": p.get("slope20"),
                                    "market": market,
                                })
                            _ok, _msg = screen_log.record(tag, market, "次日概率", rows,
                                                          data_date=(rows[0].get("base_date") if rows else ""),
                                                          limit=3)
                            logged = _msg
                    except Exception as e:
                        logged = f"留痕失败：{type(e).__name__}"
                    d["logged"] = logged
                    return self._json(d)
                except Exception as e:
                    return self._json({"error": f"{type(e).__name__}: {e}",
                                       "bottom": {"status": "error", "picks": []},
                                       "momentum": {"status": "error", "picks": []}}, 500)

            if path == "/api/sector/boards":
                # 今日板块扫描：今天哪个板块起色 + 里面的龙头是谁
                market = (q.get("market") or ["A股"])[0].strip()
                try:
                    limit = int((q.get("limit") or ["10"])[0])
                except (TypeError, ValueError):
                    limit = 10
                limit = max(3, min(limit, 20))
                lead = (q.get("leaders") or ["3"])[0] != "0"
                # refresh=1 → 忽略「收盘后锁缓存」，强制走网络重抓
                refresh = (q.get("refresh") or ["0"])[0] in ("1", "true")
                try:
                    import sector
                    r = sector.top_boards(market, limit=limit,
                                           with_leaders=lead, leaders=3,
                                           force=refresh)
                    return self._json(r)
                except Exception as e:
                    return self._json({"error": f"{type(e).__name__}: {e}",
                                       "by_money": [], "by_pct": [],
                                       "note": "板块扫描暂不可用"}, 200)

            if path == "/api/sector":
                # 板块共振 / 板块内强弱（独立接口，不拖慢个股分析）
                code = (q.get("code") or [""])[0].strip()
                market = (q.get("market") or ["A股"])[0].strip()
                # ⚠️ 板块接口在 do_GET 里，不能用 analyze_stock 内部的局部 _f
                pct = None
                try:
                    _pv = (q.get("pct") or [""])[0]
                    if _pv not in ("", None):
                        pct = float(_pv)
                except (TypeError, ValueError):
                    pct = None
                if not code:
                    return self._json({"error": "缺少 code"}, 400)
                try:
                    import sector
                    r = sector.analyze(code, market, pct_now=pct)
                    return self._json(r)
                except Exception as e:
                    return self._json({"ok": False, "error": f"{type(e).__name__}: {e}",
                                       "reasons": [], "note": "板块分析暂不可用"}, 200)

            if path == "/api/screen/verify":
                # 选股结果验证：昨日筛选 → 今日收盘涨幅 → 正确率
                try:
                    import screen_log
                    d = screen_log.load_verify()
                    if (q.get("refresh") or ["0"])[0] in ("1", "true"):
                        d = screen_log.verify(verbose=False, max_fetch=20)
                    return self._json(d)
                except Exception as e:
                    return self._json({"error": f"{type(e).__name__}: {e}",
                                       "records": [], "by_preset": {}, "summary": {}}, 500)

            if path == "/api/screen/ifind":
                query = (q.get("query") or [""])[0].strip()
                if not query:
                    return self._json({"error": "缺少 query"}, 400)
                rows, err = sc.screen_ifind(query)
                return self._json({"rows": rows, "err": err})

            if path == "/api/backtest":
                bp = ROOT / "data" / "fast_backtest.json"
                if not bp.exists():
                    return self._json({"err": "尚未生成回测结果"})
                return self._json(json.loads(bp.read_text(encoding="utf-8")))

            if path == "/api/presets":
                return self._json({"presets": sc.presets_info(),
                                   "sorts": list(sc.SORTS.keys())})

            if path == "/api/stats":
                recs = pred.load_predictions()
                # 最近的排在前面
                recs_sorted = sorted(recs, key=lambda r: r.get("date", ""), reverse=True)
                return self._json({"global": pred.stats(),
                                   "records": len(recs),
                                   "records_list": recs_sorted[:200]})

            if path == "/api/verify":
                return self._json(pred.verify_pending())

            # 静态文件
            if path == "/":
                self.path = "/index.html"
            return super().do_GET()
        except Exception as e:
            traceback.print_exc()
            return self._json({"error": str(e)}, 500)

    def do_POST(self):
        u = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            # 优先 UTF-8；部分 Windows 客户端（如 PowerShell）会发 GBK
            try:
                txt = raw.decode("utf-8")
            except UnicodeDecodeError:
                txt = raw.decode("gbk", errors="replace")
            payload = json.loads(txt or "{}")
        except Exception:
            payload = {}
        try:
            if u.path == "/api/predict":
                code = (payload.get("code") or "").strip()
                name = (payload.get("name") or "").strip()
                if not code:
                    return self._json({"error": "缺少 code"}, 400)
                # 以服务端解析到的名称为准，不信任客户端传入
                c2, n2 = resolve_code(code)
                if c2:
                    code = c2
                if n2:
                    name = n2
                res = analyze_stock(code, name)
                if res.get("error"):
                    return self._json(res, 400)
                p = res["prediction"]
                rec = pred.append_prediction(code, res["name"], p, res["features"],
                                             res["realtime"].get("最新价") or res["features"].get("close"),
                                             market=res.get("market"))
                return self._json({"ok": True, "prediction": p, "record": rec,
                                   "name": res["name"]})
            return self._json({"error": "not found"}, 404)
        except Exception as e:
            traceback.print_exc()
            return self._json({"error": str(e)}, 500)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    print(f"启动 炒股分析平台 → http://{args.host}:{args.port}")
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
