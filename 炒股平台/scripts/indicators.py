# -*- coding: utf-8 -*-
"""
indicators.py —— 技术指标与特征计算（纯 numpy，不依赖 pandas，够快）

提供：MA / EMA / MACD / RSI / KDJ / BOLL / 量能均线 / ATR / 波动率
以及供预测模型使用的「特征快照」。
"""
import math


def sma(x, n):
    """简单移动平均；不足 n 返回 None"""
    if len(x) < n:
        return None
    return sum(x[-n:]) / n


def sma_series(x, n):
    out = []
    for i in range(len(x)):
        out.append(sma(x[:i + 1], n) if i + 1 >= n else None)
    return out


def ema(x, n):
    if not x:
        return None
    k = 2.0 / (n + 1)
    e = x[0]
    for v in x[1:]:
        e = v * k + e * (1 - k)
    return e


def ema_series(x, n):
    if not x:
        return []
    k = 2.0 / (n + 1)
    e = x[0]
    out = [e]
    for v in x[1:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def macd(close, fast=12, slow=26, signal=9):
    """返回 (DIF, DEA, MACD柱) 三条序列"""
    if len(close) < slow + signal:
        n = len(close)
        return [None] * n, [None] * n, [None] * n
    ef, es = ema_series(close, fast), ema_series(close, slow)
    dif = [a - b for a, b in zip(ef, es)]
    dea = ema_series(dif, signal)
    hist = [(a - b) * 2 for a, b in zip(dif, dea)]
    return dif, dea, hist


def rsi(close, period=14):
    if len(close) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(close)):
        d = close[i] - close[i - 1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    ag = sum(gains[-period:]) / period
    al = sum(losses[-period:]) / period
    if al == 0:
        return 100.0
    rs = ag / al
    return 100 - 100 / (1 + rs)


def kdj(high, low, close, n=9, m1=3, m2=3):
    """返回 (K, D, J) 末值"""
    # ⚠️ 必须校验三个序列长度一致且足够长，否则切片会空 → max() 抛 ValueError
    ln = min(len(high), len(low), len(close))
    if ln < n:
        return None, None, None
    high, low, close = high[-ln:], low[-ln:], close[-ln:]
    k = d = 50.0
    for i in range(n - 1, len(close)):
        seg_h = high[i - n + 1:i + 1]
        seg_l = low[i - n + 1:i + 1]
        if not seg_h or not seg_l:
            continue
        hh = max(seg_h)
        ll = min(seg_l)
        rsv = 50.0 if hh == ll else (close[i] - ll) / (hh - ll) * 100
        k = (m1 - 1) / m1 * k + 1 / m1 * rsv
        d = (m2 - 1) / m2 * d + 1 / m2 * k
    return k, d, 3 * k - 2 * d


def atr(high, low, close, period=14):
    # ⚠️ 同样要保证三个序列长度一致
    ln = min(len(high), len(low), len(close))
    if ln < period + 1:
        return None
    high, low, close = high[-ln:], low[-ln:], close[-ln:]
    trs = []
    for i in range(1, len(close)):
        trs.append(max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1])))
    return sum(trs[-period:]) / period


def stdev(x, n):
    if len(x) < n:
        return None
    seg = x[-n:]
    m = sum(seg) / n
    return math.sqrt(sum((v - m) ** 2 for v in seg) / n)


def pct_change(series, n):
    """最近 n 日涨跌幅 %"""
    if len(series) < n + 1:
        return None
    prev = series[-(n + 1)]
    if prev == 0:
        return None
    return (series[-1] / prev - 1) * 100


def max_drawdown(series):
    peak = -1e18
    mdd = 0.0
    for v in series:
        peak = max(peak, v)
        if peak > 0:
            mdd = min(mdd, v / peak - 1)
    return mdd * 100


def slope_pct(series, n):
    """最近 n 日线性回归斜率（%/日）"""
    if len(series) < n or n < 2:
        return None
    seg = series[-n:]
    xs = list(range(len(seg)))
    mx = sum(xs) / n
    my = sum(seg) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, seg))
    den = sum((x - mx) ** 2 for x in xs)
    if den == 0:
        return None
    slope = num / den
    base = my if my else 1.0
    return slope / base * 100


def cut_to_last_closed(bars, today=None):
    """
    剔除「当日未完成」的K线。

    ⚠️ 盘中（东财/腾讯的日线接口在盘中会返回一根当日K线，收盘价是**当前价**不是收盘价）
       如果拿它算技术指标，MA/MACD/RSI 会随盘中波动不停抖动，
       而且「昨收基准价」会变成盘中价 —— 与"按昨收筛选"的口径冲突。

    所以：特征快照一律只用到**最后一个已收盘交易日**为止。
    剔除后不足 60 根时保留原样（极端情况，别把数据搞没了）。
    """
    import time as _t
    if not bars:
        return bars
    today = today or _t.strftime("%Y-%m-%d")
    out = [b for b in bars if (b.get("date") or "") != today]
    return out if len(out) >= 60 else bars


def feature_snapshot(bars):
    """
    从K线算出完整特征快照。bars: [{date,open,high,low,close,volume,amount}]
    返回 dict（缺失项为 None）
    """
    if not bars or len(bars) < 5:
        return {}
    close = [b["close"] for b in bars]
    # ⚠️ 不能用 `[b["high"] for b in bars if "high" in b]`：
    #    过滤会丢掉缺失 high 的 bar，使 high 比 close 短 → 索引错位 → 空切片崩溃。
    #    逐项 fallback，保证三个序列长度严格一致。
    high = [b.get("high") if b.get("high") is not None else c
            for b, c in zip(bars, close)]
    low = [b.get("low") if b.get("low") is not None else c
           for b, c in zip(bars, close)]
    vol = [b.get("volume") or 0 for b in bars]

    ma5, ma10, ma20, ma60 = (sma(close, 5), sma(close, 10),
                              sma(close, 20), sma(close, 60))
    dif, dea, hist = macd(close)
    k, d, j = kdj(high, low, close)
    px = close[-1]

    vol_ma5 = sma(vol, 5)
    vol_ratio = (vol[-1] / vol_ma5) if (vol_ma5 and vol_ma5 > 0) else None

    # MA 多空排列
    align = None
    if ma5 and ma10 and ma20:
        if ma5 > ma10 > ma20:
            align = "多头排列"
        elif ma5 < ma10 < ma20:
            align = "空头排列"
        else:
            align = "均线纠缠"

    # 五日线拐头（MA5 斜率由负转正）
    ma5_series = sma_series(close, 5)
    ma5_turn = None
    if len(ma5_series) >= 4 and ma5_series[-2] and ma5_series[-3]:
        prev_slope = ma5_series[-2] - ma5_series[-3]
        cur_slope = ma5_series[-1] - ma5_series[-2]
        ma5_turn = (prev_slope < 0 and cur_slope > 0)

    # MACD 状态
    macd_state = "中性"
    if dif[-1] is not None and dea[-1] is not None:
        if dif[-1] > dea[-1] and (dif[-2] is None or dif[-2] <= dea[-2]):
            macd_state = "金叉"
        elif dif[-1] < dea[-1] and (dif[-2] is None or dif[-2] >= dea[-2]):
            macd_state = "死叉"
        elif dif[-1] > dea[-1]:
            macd_state = "多头区间"
        else:
            macd_state = "空头区间"

    # 20日波动率（年化近似）
    rets = []
    for i in range(1, len(close)):
        if close[i - 1]:
            rets.append(close[i] / close[i - 1] - 1)
    vola = None
    if len(rets) >= 20:
        m = sum(rets[-20:]) / 20
        var = sum((r - m) ** 2 for r in rets[-20:]) / 20
        vola = math.sqrt(var) * math.sqrt(252) * 100

    return {
        "date": bars[-1].get("date", ""),
        "close": px,
        "ma5": ma5, "ma10": ma10, "ma20": ma20, "ma60": ma60,
        "bias5": (px / ma5 - 1) * 100 if ma5 else None,
        "bias20": (px / ma20 - 1) * 100 if ma20 else None,
        "bias60": (px / ma60 - 1) * 100 if ma60 else None,
        "macd_dif": dif[-1], "macd_dea": dea[-1], "macd_hist": hist[-1],
        "macd_state": macd_state,
        "rsi14": rsi(close, 14),
        "kdj_k": k, "kdj_d": d, "kdj_j": j,
        "atr14": atr(high, low, close, 14),
        "vol_ratio": vol_ratio,
        "vol_ma5": vol_ma5,
        "ma_align": align,
        "ma5_turn_up": ma5_turn,
        "slope20": slope_pct(close, 20),
        "slope10": slope_pct(close, 10),
        "ret5": pct_change(close, 5),
        "ret10": pct_change(close, 10),
        "ret20": pct_change(close, 20),
        "ret60": pct_change(close, 60),
        "mdd60": max_drawdown(close[-60:]) if len(close) >= 20 else None,
        "volatility20": vola,
        "high20": max(high[-20:]) if len(high) >= 20 else max(high),
        "low20": min(low[-20:]) if len(low) >= 20 else min(low),
        "bars_count": len(bars),
    }


def candles(bars, n=120):
    """输出给前端画K线的精简数据"""
    seg = bars[-n:]
    return [{"d": b.get("date", ""), "o": b.get("open"), "h": b.get("high"),
             "l": b.get("low"), "c": b.get("close"), "v": b.get("volume", 0)}
            for b in seg]


def ma_series(bars, n):
    out = []
    for i, b in enumerate(bars):
        s = sum(x["close"] for x in bars[:i + 1]) / (i + 1) if i + 1 >= n else None
        out.append({"d": b.get("date", ""), "v": s})
    return out
