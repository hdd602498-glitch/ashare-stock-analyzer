# -*- coding: utf-8 -*-
"""
screener.py —— 股票筛选引擎

两条通道：
  A. 本地技术面筛选（全市场 4200+ 只快照，秒级，可自定义条件组合）
  B. iFinD 智能选股（自然语言条件，如「今日涨幅为正、量比大于1.5、股价在5日均线上方」）

本地通道的条件以「预设场景」方式提供，同时支持自定义过滤器。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import universe as uni
import market_ids as mid

ROOT = Path(__file__).resolve().parent.parent

# ── 预设筛选场景 ────────────────────────────────────────────
# 每个场景 = 一组条件（全部满足）
PRESETS = {
    "右侧启动": {
        "desc": "MA5拐头 + 站上MA5 + MA5>MA10 + MACD多头 + 量比≥1.2（趋势狙击型）",
        "filters": [
            ("ma5_turn_up", "eq", True),
            ("bias5", "gt", 0),
            ("ma_align", "eq", "多头排列"),
            ("macd_state", "in", ("金叉", "多头区间")),
            ("vol_ratio", "gte", 1.2),
        ],
    },
    "超跌反弹": {
        "desc": "负乖离<-12% + RSI<35 + KDJ-J<0 + 缩量（弱市专用）",
        "filters": [
            ("bias20", "lt", -12),
            ("rsi14", "lt", 35),
            ("kdj_j", "lt", 0),
            ("vol_ratio", "lt", 0.9),
        ],
    },
    "强势突破": {
        "desc": "站上MA20 + 20日斜率向上 + 量比≥1.5 + 5日涨幅>3%（动量型）",
        "filters": [
            ("bias20", "gt", 0),
            ("slope20", "gt", 0.15),
            ("vol_ratio", "gte", 1.5),
            ("ret5", "gt", 3),
        ],
    },
    "低位待启动": {
        "desc": "MA60下方或附近 + MA5拐头 + MACD金叉（低位反转型）",
        "filters": [
            ("bias60", "lt", 3),
            ("ma5_turn_up", "eq", True),
            ("macd_state", "eq", "金叉"),
        ],
    },
    "趋势稳健": {
        "desc": "多头排列 + 站上MA20 + RSI 50~70 + 20日斜率为正（趋势持有型）",
        "filters": [
            ("ma_align", "eq", "多头排列"),
            ("bias20", "gt", 0),
            ("rsi14", "between", (50, 70)),
            ("slope20", "gt", 0),
        ],
    },
    "超跌企稳": {
        "desc": "近20日跌幅>10% + 缩量企稳 + 站上MA5（跌深反弹观察）",
        "filters": [
            ("ret20", "lt", -10),
            ("vol_ratio", "lt", 0.85),
            ("bias5", "gt", 0),
        ],
    },
    "港股强势": {
        "desc": "站上MA20 + 均线多头 + 量比≥1.2 + 20日斜率向上（港股主力战法）",
        "filters": [
            ("bias20", "gt", 0),
            ("ma_align", "eq", "多头排列"),
            ("vol_ratio", "gte", 1.2),
            ("slope20", "gt", 0.1),
        ],
    },
    "港股全部": {
        "desc": "不加过滤，列出港股池全部标的（按综合评分排序）",
        "filters": [],
    },
    "中概超跌": {
        "desc": "负乖离<-10% + RSI<40 + 站上MA5（中概抄底观察）",
        "filters": [
            ("bias20", "lt", -10),
            ("rsi14", "lt", 40),
            ("bias5", "gt", 0),
        ],
    },
    "回踩MA20": {
        "desc": "曾站上MA20但现在跌破（趋势转弱，港股常见回吐）",
        "filters": [
            ("bias20", "lt", 0),
            ("bias20", "gt", -6),
        ],
    },
    "MACD金叉": {
        "desc": "MACD金叉 + 站上MA5（短线启动信号）",
        "filters": [
            ("macd_state", "eq", "金叉"),
            ("bias5", "gt", 0),
        ],
    },
    "超跌反弹": {
        "desc": "负乖离<-12% + RSI<35 + KDJ-J<0 + 缩量（弱市专用）",
        "filters": [
            ("bias20", "lt", -12),
            ("rsi14", "lt", 35),
            ("kdj_j", "lt", 0),
            ("vol_ratio", "lt", 0.9),
        ],
    },
    "量能启动": {
        "desc": "量比≥1.8 + 站上MA20 + RSI 50~70（资金明显进场）",
        "filters": [
            ("vol_ratio", "gte", 1.8),
            ("bias20", "gt", 0),
            ("rsi14", "between", (50, 70)),
        ],
    },
}

# 排序选项
SORTS = {
    "次日概率": lambda f: _next_day_score(f),
    "综合评分": lambda f: _composite(f),
    "距MA5乖离小": lambda f: abs(_num(f.get("bias5")) if _num(f.get("bias5")) is not None else 99),
    "量比降序": lambda f: -(_num(f.get("vol_ratio")) or 0),
    "20日斜率": lambda f: -(_num(f.get("slope20")) if _num(f.get("slope20")) is not None else -99),
    "5日涨幅": lambda f: -(_num(f.get("ret5")) if _num(f.get("ret5")) is not None else -99),
    "RSI由低到高": lambda f: (_num(f.get("rsi14")) if _num(f.get("rsi14")) is not None else 999),
}

# 默认排序
DEFAULT_SORT = "次日概率"
# 默认返回条数（用户要求：每类最多 10 支，只给最强的）
DEFAULT_LIMIT = 10


def _next_day_score(f):
    """
    「次日上涨概率分」（0~100，越高越像明天会涨）。

    ⚠️ 诚实说明：这是**按技术面逻辑构造的排序分**，不是经过回测验证的概率。
       实测正确率请看「筛选验证」页里每个预设的真实次日涨幅统计。
       （全市场回测结论是：技术面方向预测在剔除大盘后没有正期望，
        所以这个分只用于「同一批候选里挑相对更强的」，不代表整体胜率。）

    构造思路（各项加分后 clip 到 0~100）：
      · 趋势结构：均线多头排列是首要条件
      · 动能：MACD 金叉/多头区间 + MA5 拐头
      · 量能：放量但不过热（>3.5 往往是出货）
      · 位置：bias5 在 0~8% 最舒服（站上但没追高）；bias20 跌深有修复空间加分
      · 斜率：20 日回归斜率为正
      · RSI：50~68 最优，过热扣分
      · 风险：近 60 日最大回撤小的加分
    """
    s = 0.0
    # 趋势结构
    align = f.get("ma_align")
    s += 25 if align == "多头排列" else (5 if align == "均线纠缠" else -15)
    # 动能
    macd = f.get("macd_state")
    s += 18 if macd == "金叉" else (12 if macd == "多头区间" else
                                   (-12 if macd == "死叉" else (-10 if macd == "空头区间" else 0)))
    s += 12 if f.get("ma5_turn_up") else 0
    # 量能（放量但别过热）
    vr = _num(f.get("vol_ratio"))
    if vr is not None:
        if 1.2 <= vr <= 2.5:
            s += 15
        elif 2.5 < vr <= 3.5:
            s += 8
        elif vr > 3.5:
            s += 0          # 巨量往往是出货/见顶
        elif vr >= 1.0:
            s += 6
        else:
            s -= 8          # 缩量，资金没来
    # 位置：站上MA5但别追高
    b5 = _num(f.get("bias5"))
    if b5 is not None:
        if 0 <= b5 <= 8:
            s += 12
        elif 8 < b5 <= 14:
            s += 5
        elif b5 > 14:
            s -= 2
        else:
            s -= 6
    # 中期位置：跌深有修复空间
    b20 = _num(f.get("bias20"))
    if b20 is not None:
        if -18 <= b20 <= 0:
            s += 8
        elif 0 < b20 <= 15:
            s += 4
        elif b20 > 15:
            s -= 8
    # 斜率
    sl = _num(f.get("slope20"))
    if sl is not None:
        if sl > 0.15:
            s += 12
        elif sl > 0:
            s += 6
        else:
            s -= 10
    # RSI
    rsi = _num(f.get("rsi14"))
    if rsi is not None:
        if 50 <= rsi <= 68:
            s += 10
        elif 68 < rsi <= 78:
            s += 2
        elif rsi > 78:
            s -= 10
        elif rsi < 45:
            s -= 4
    # 短期动量确认
    r5 = _num(f.get("ret5"))
    if r5 is not None:
        if 0 < r5 <= 8:
            s += 8
        elif r5 > 15:
            s -= 4
    # 风险控制：近 60 日最大回撤
    mdd = _num(f.get("mdd60"))
    if mdd is not None:
        s += 5 if mdd > -20 else (-4 if mdd < -35 else 0)
    # ⚠️ 不在这里 clip 上限 —— 否则多只票会并列满分，失去区分度。
    #    上限由 NEXT_DAY_MAX 归一化到 0~100。
    return -max(0.0, s)   # 排序用，越小越好


# 「次日概率分」各项满分之和（用于归一化到 0~100）
NEXT_DAY_MAX = 125.0


def next_day_pct(f):
    """把原始分归一化到 0~100，用于显示"""
    s = -_next_day_score(f)
    return round(min(100.0, s / NEXT_DAY_MAX * 100.0), 1)


def _num(v):
    """安全取数：港股池里部分字段是字符串，直接比较会 TypeError"""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _composite(f):
    """综合技术面评分：趋势+动能+量能 - 过热"""
    s = 0.0
    s += 20 if f.get("ma_align") == "多头排列" else (-15 if f.get("ma_align") == "空头排列" else 0)
    s += 12 if f.get("ma5_turn_up") else 0
    s += 12 if f.get("macd_state") in ("金叉", "多头区间") else (
        -10 if f.get("macd_state") in ("死叉", "空头区间") else 0)
    b5 = _num(f.get("bias5"))
    b20 = _num(f.get("bias20"))
    s += 10 if (b5 is not None and b5 > 0) else -5
    s += 10 if (b20 is not None and b20 > 0) else -5
    vr = _num(f.get("vol_ratio"))
    s += 10 if (vr is not None and vr >= 1.2) else (
        5 if (vr is not None and vr >= 1.0) else -3)
    sl = _num(f.get("slope20"))
    s += 8 if (sl is not None and sl > 0) else -6
    rsi = _num(f.get("rsi14"))
    if rsi is not None:
        if rsi > 80:
            s -= 12
        elif rsi < 25:
            s -= 4
        elif 45 <= rsi <= 70:
            s += 6
    return -s  # 排序用，越小越好


def _match(f, key, op, val):
    v = f.get(key)
    if v is None:
        return False
    try:
        if op == "eq":
            return v == val
        if op == "gt":
            return float(v) > float(val)
        if op == "gte":
            return float(v) >= float(val)
        if op == "lt":
            return float(v) < float(val)
        if op == "lte":
            return float(v) <= float(val)
        if op == "between":
            return float(val[0]) <= float(v) <= float(val[1])
        if op == "in":
            return v in val
        if op == "not_in":
            return v not in val
    except (TypeError, ValueError):
        return False
    return False


def screen_local(preset="右侧启动", sort=None, limit=None, extra=None, market="A股"):
    """
    本地技术面筛选。
    preset: PRESETS 的键；extra: 额外条件列表 [(key, op, val)]
    market: A股（本地全市场快照）/ 港股 / ETF（各自的小池）
    limit : 最多返回几条（默认 10 —— 只要最强的几只，不要一屏几十个）
    """
    sort = sort or DEFAULT_SORT
    limit = DEFAULT_LIMIT if limit is None else limit
    if market in ("A股", None, ""):
        u = uni.load_universe()
    elif market == "ETF":
        # ETF 跟 A 股同一个快照文件（market='ETF' 标记）
        u = {k: v for k, v in uni.load_universe().items()
             if v.get("market") == "ETF"}
    else:
        import hk_universe
        u = hk_universe.load_market(market)
    if not u:
        if market in ("A股", None, "") and not uni.has_snapshot():
            return [], ("全市场快照未构建：请运行 `python scripts/update_universe.py` "
                        "重建（直接从东财抓取，约 2~4 分钟，无需额外数据文件）")
        return [], "特征快照为空"
    filters = []
    p = PRESETS.get(preset)
    if p:
        filters += p["filters"]
    if extra:
        filters += list(extra)

    out = []
    for f in u.values():
        if all(_match(f, k, op, v) for k, op, v in filters):
            # ⚠️ 筛选基准统一 = **昨日收盘价**（close + date）。
            #    技术指标本身也是基于昨收算的，两者口径一致。
            #    「今日涨跌」单独一列（实时快照），用户一眼就能看出筛选强弱。
            base_date = f.get("date") or ""
            base_price = f.get("close")
            rec = {
                "code": f.get("code"), "name": f.get("name"),
                "close": _num(f.get("close")), "date": f.get("date"),
                "base_date": base_date, "base_price": _num(base_price),
                # 今日实时表现
                "today_price": _num(f.get("last_price")),
                "today_pct": _num(f.get("last_pct")),
                "ma5": _num(f.get("ma5")), "ma10": _num(f.get("ma10")),
                "ma20": _num(f.get("ma20")), "ma60": _num(f.get("ma60")),
                "bias5": _num(f.get("bias5")), "bias20": _num(f.get("bias20")),
                "bias60": _num(f.get("bias60")),
                "macd_state": f.get("macd_state"), "rsi14": _num(f.get("rsi14")),
                "kdj_j": _num(f.get("kdj_j")), "vol_ratio": _num(f.get("vol_ratio")),
                "slope20": _num(f.get("slope20")), "ret5": _num(f.get("ret5")),
                "ret20": _num(f.get("ret20")), "ret60": _num(f.get("ret60")),
                "ma_align": f.get("ma_align"),
                "ma5_turn_up": f.get("ma5_turn_up"),
                "volatility20": _num(f.get("volatility20")), "atr14": _num(f.get("atr14")),
                "high20": _num(f.get("high20")), "low20": _num(f.get("low20")),
                "mdd60": _num(f.get("mdd60")),
                "market": f.get("market") or market,
                "market_label": f.get("market_label") or mid.suffix_label(market),
                "last_price": _num(f.get("last_price")),
                "last_pct": _num(f.get("last_pct")),
                "composite": round(_composite(f), 1),
                "next_score": next_day_pct(f),
            }
            out.append(rec)
    key = SORTS.get(sort, SORTS[DEFAULT_SORT])
    out.sort(key=key)
    # limit=0 表示不限（用于先算总命中数，再截断）
    return (out[:limit] if limit else out), None


def screen_ifind(query, market="股票", limit=50):
    """iFinD 智能选股（自然语言）"""
    import ifind_client as ic
    rows, err = ic.screen(query, market=market, timeout=240)
    if err:
        return [], err
    out = []
    for r in rows[:limit]:
        rec = {"code": r.get("_code", ""), "name": r.get("_name", "")}
        for k, v in r.items():
            if k.startswith("_"):
                continue
            rec[k] = v
        out.append(rec)
    return out, None


def presets_info():
    """给前端用的预设清单"""
    return [{"key": k, "desc": v["desc"], "filters": v["filters"]}
            for k, v in PRESETS.items()]


if __name__ == "__main__":
    print("=== 本地技术面筛选 ===")
    for key in PRESETS:
        rows, err = screen_local(key, limit=10)
        print(f"\n【{key}】{PRESETS[key]['desc']}")
        print(f"  命中 {len(rows)} 只" + (f"  err={err}" if err else ""))
        for r in rows[:5]:
            print(f"   {r['code']} {r['name']:<8} {r['close']:>8.2f} "
                  f"MA5乖离{r['bias5']:>6.2f}% 量比{r['vol_ratio']:>5.2f} "
                  f"RSI{r['rsi14']:>5.1f} 斜率{r['slope20']:>6.2f}")
    print("\n快照日期:", uni.universe_date())
