# -*- coding: utf-8 -*-
"""
predictor.py —— 涨跌预测模型

设计原则（来自全市场历史回放与逐日样本验证沉淀的经验）：
  1. **无数据不下结论**：K线/指标不全时只给观察，不给方向
  2. **大盘环境是硬过滤**：大盘空头检查触发时，看涨信号降级
  3. **规则可回测**：每个因子都必须是布尔规则，能在历史上重放
  4. **概率不是拍脑袋**：用历史同类样本的实测胜率做校准，而不是模型自称

输出：
    dir        看涨 / 看跌 / 震荡 / 观望
    confidence 0~100（由命中率与因子一致性共同决定）
    range_pct  预期涨跌幅度区间（如 -3% ~ +2%）
    stop / target 止损位与目标位
    factors    每个因子的判定 + 权重 + 理由
    history    该股历史预测胜率（如果有）
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import indicators as ind

ROOT = Path(__file__).resolve().parent.parent
PRED_LOG = ROOT / "data" / "predictions.jsonl"

# ── 因子定义（单一事实源：线上预测与回测共用）────────────────
# 每个因子 = (key, 名称, 权重, 看多规则, 看空规则)
#   看多规则 (hit, reason)：命中则看涨分 += 权重
#   看空规则 (hit, reason)：命中则看跌分 += 权重
#   规则返回 (False, 原因) 表示未触发
#
# ⚠️ 关键约定：**数据缺失时必须返回「未触发」，不能当成负面信号。**
#    早期版本用 `f.get("vol_ratio") or 0`，缺数据时 0 < 0.8 → 误判「缩量」，
#    流动性同理 → 系统性压低看涨分，把模型带偏。
#    现在统一用 _num() 取值，取不到就是 None，规则里显式判空。
FACTORS = [
    ("macd", "MACD", 12,
     lambda f: (f.get("macd_state") in ("金叉", "多头区间"), "MACD多头，趋势向上"),
     lambda f: (f.get("macd_state") in ("死叉", "空头区间"), "MACD空头，趋势向下")),
    ("ma_align", "均线排列", 10,
     lambda f: (f.get("ma_align") == "多头排列", "MA5>MA10>MA20 多头排列"),
     lambda f: (f.get("ma_align") == "空头排列", "MA5<MA10<MA20 空头排列")),
    ("slope", "趋势斜率", 9,
     lambda f: (_gt(_num(f.get("slope20")), 0.15), "20日趋势斜率向上"),
     lambda f: (_lt(_num(f.get("slope20")), -0.15), "20日趋势斜率向下")),
    ("ma5_turn", "五日线拐头", 9,
     lambda f: (bool(f.get("ma5_turn_up")), "MA5由下行转上行，右侧启动"),
     lambda f: (False, "MA5未拐头向上")),
    ("vol", "量能配合", 8,
     lambda f: (_ge(_num(f.get("vol_ratio")), 1.2), "量比放量，资金进场"),
     lambda f: (_lt(_num(f.get("vol_ratio")), 0.8), "缩量明显，承接不足")),
    ("above_ma5", "站上MA5", 8,
     lambda f: (_gt(_num(f.get("bias5")), 0), "股价站上5日线"),
     lambda f: (_lt(_num(f.get("bias5")), 0), "股价跌破5日线")),
    ("above_ma20", "站上MA20", 7,
     lambda f: (_gt(_num(f.get("bias20")), 0), "股价站上20日线，中期趋势未坏"),
     lambda f: (_lt(_num(f.get("bias20")), 0), "股价跌破20日线，中期趋势走坏")),
    ("bias", "乖离率", 7,
     lambda f: (_lt(_num(f.get("bias20")), -12), "较MA20负乖离超12%，跌深有修复空间"),
     lambda f: (_gt(_num(f.get("bias20")), 15), "较MA20正乖离超15%，短期过热")),
    ("rsi", "RSI位置", 6,
     lambda f: (_in_range(_num(f.get("rsi14")), 45, 70), "RSI处于强势但未超买区"),
     lambda f: (_gt(_num(f.get("rsi14")), 78), "RSI严重超买，追高风险大")),
    ("kdj", "KDJ", 6,
     lambda f: (_lt(_num(f.get("kdj_j")), 0), "KDJ-J 深度负值，超跌反弹概率高"),
     lambda f: (_gt(_num(f.get("kdj_j")), 90), "KDJ-J 过热，回调风险高")),
    ("ret20", "中期涨幅", 5,
     lambda f: (_between(_num(f.get("ret20")), -15, 25), "中期涨跌幅处于正常区间"),
     lambda f: (_out_of(_num(f.get("ret20")), -25, 25), "中期涨跌幅极端，性价比低")),
    ("amount", "流动性", 5,
     lambda f: (_ge(_num(f.get("amount")), 3e8), "成交额≥3亿，流动性达标"),
     lambda f: (_lt(_num(f.get("amount")), 5e7), "成交额不足5000万，流动性差")),
]


# ── 安全取数：缺失即 None，绝不当成 0 ───────────────────────
def _num(v):
    """取数值；None / 非数值 → None（视为缺失）"""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _gt(v, t):
    return v is not None and v > t


def _ge(v, t):
    return v is not None and v >= t


def _lt(v, t):
    return v is not None and v < t


def _in_range(v, lo, hi):
    return v is not None and lo <= v <= hi


def _between(v, lo, hi):
    """严格区间 lo < v < hi"""
    return v is not None and lo < v < hi


def _out_of(v, lo, hi):
    return v is not None and (v >= hi or v <= lo)

# 方向判定门槛：看涨分与看跌分都低于此值 → 判为震荡
DIR_THRESHOLD = 18


def market_regime(index_snapshot=None):
    """
    大盘环境判定。index_snapshot: {名称: {pct}}
    返回 (regime, detail)
      regime ∈ {强势, 震荡, 弱势, 未知}
    """
    if not index_snapshot:
        return "未知", {}
    pcts = []
    for name, rec in index_snapshot.items():
        p = rec.get("pct")
        if p is None:
            continue
        try:
            pcts.append(float(p))
        except (TypeError, ValueError):
            continue
    if not pcts:
        return "未知", {}
    avg = sum(pcts) / len(pcts)
    bear = sum(1 for p in pcts if p <= -1.0)
    deep = sum(1 for p in pcts if p <= -2.5)
    if deep >= 3:
        return "弱势", {"avg": round(avg, 2), "bear_count": bear, "deep_count": deep,
                        "note": "深度杀跌，看涨信号降级"}
    if bear >= 3:
        return "弱势", {"avg": round(avg, 2), "bear_count": bear, "deep_count": deep,
                        "note": "大盘空头检查触发，看涨信号降级"}
    if avg >= 0.5 and bear == 0:
        return "强势", {"avg": round(avg, 2), "bear_count": bear, "deep_count": deep,
                        "note": "大盘普涨，顺风环境"}
    if avg <= -0.5:
        return "弱势", {"avg": round(avg, 2), "bear_count": bear, "deep_count": deep,
                        "note": "大盘走弱"}
    return "震荡", {"avg": round(avg, 2), "bear_count": bear, "deep_count": deep,
                    "note": "大盘震荡"}


def _f(feat, key, default=None):
    v = feat.get(key)
    return default if v is None else v


def analyze(features, market="未知", market_detail=None, amount=None, hist=None,
            sentiment=None, market_type=None, base_price=None):
    """
    核心预测。features: indicators.feature_snapshot 的输出
    sentiment: 消息面情绪修正 {"score": -3~+3, "positive": n, "negative": n, "label": str}
                传 None 时不参与打分（回测时无消息面数据，故默认 None）
    base_price: 止损/目标位的**基准价**（通常是昨收价）。
                ⚠️ 不传则用 features["close"]，而它可能是**盘中未完成K线的收盘价**，
                   会导致止损位/目标位与页面上显示的「昨收价」对不上。
    返回预测 dict
    """
    f = dict(features)
    if amount is not None:
        f["amount"] = amount
    if not f:
        return {"dir": "观望", "confidence": 0, "range_pct": [0, 0],
                "note": "数据不足，无法给出预测", "factors": []}

    # ── 1. 逐因子打分（多空双侧独立计分）───────────────────
    bull = bear = 0.0
    details = []
    for key, name, weight, bull_fn, bear_fn in FACTORS:
        b_hit, b_reason = bull_fn(f)
        s_hit, s_reason = bear_fn(f)
        if b_hit:
            bull += weight
        if s_hit:
            bear += weight
        hit = b_hit or s_hit
        if b_hit and s_hit:
            reason = f"{b_reason}；同时{s_reason}"
        elif b_hit:
            reason = b_reason
        elif s_hit:
            reason = s_reason
        else:
            reason = f"{name} 未触发"
        details.append({
            "key": key, "name": name, "hit": bool(hit),
            "weight": weight,
            "direction": "多" if (b_hit and not s_hit) else ("空" if (s_hit and not b_hit) else "双向"),
            "reason": reason,
            "bull_hit": bool(b_hit), "bear_hit": bool(s_hit),
        })

    # ── 2. 大盘硬过滤 ──
    regime_downgrade = False
    if market == "弱势":
        bull *= 0.55
        bear *= 1.25
        regime_downgrade = True

    # ── 2b. 消息面情绪修正 ──
    # 消息面只做有限幅度的加减权（最多 ±8 分），不主导方向，
    # 避免「一条公告翻转技术面」这类过度解读。
    sentiment_block = None
    if sentiment:
        s = sentiment.get("score") or 0
        if s > 0:
            bull += min(s * 2.5, 8)
        elif s < 0:
            bear += min(abs(s) * 2.5, 8)
        sentiment_block = {
            "score": s, "label": sentiment.get("label", "中性"),
            "positive": sentiment.get("positive", 0),
            "negative": sentiment.get("negative", 0),
        }
        if sentiment_block["score"] != 0:
            details.append({
                "key": "sentiment", "name": "消息面",
                "hit": sentiment_block["score"] > 0,
                "weight": abs(sentiment_block["score"]) * 2.5,
                "direction": "多" if sentiment_block["score"] > 0 else "空",
                "reason": f"{sentiment_block['label']}"
                          f"（{sentiment_block['positive']}条利好 / "
                          f"{sentiment_block['negative']}条利空）",
            })

    score = bull - bear
    total = bull + bear

    # ── 3. 方向判定 ──
    # 只有当多空任一侧显著高于门槛时才给方向，否则判震荡
    if max(bull, bear) < DIR_THRESHOLD:
        dir_ = "震荡"
    elif score > 0:
        dir_ = "看涨"
    elif score < 0:
        dir_ = "看跌"
    else:
        dir_ = "震荡"

    if regime_downgrade and dir_ == "看涨":
        dir_ = "震荡"
        for d in details:
            if d["hit"] and d["direction"] == "多":
                d["reason"] += "（大盘弱势已降权）"

    # ── 4. 幅度预测：用历史波动率 + 因子强度 ──
    # ⚠️ volatility20 是【年化】波动率（%），除以 16 只是粗略折算，
    #    实测会把区间放大到 +14% 这种不现实的水平。
    #    改用「日波动率」直接推导单日/数日预期幅度，更保守可信。
    daily_vol = 0.0
    vola = f.get("volatility20") or 0
    if vola:
        daily_vol = vola / (252 ** 0.5)      # 年化 → 日均波动
    atr_pct = 0.0
    if f.get("atr14") and f.get("close"):
        atr_pct = f["atr14"] / f["close"] * 100

    # 基准幅度：取 ATR% 与日波动率的较大者，再夹在合理区间
    base_move = max(atr_pct, daily_vol * 1.3, 0.8)
    base_move = min(base_move, 4.0)          # 单只票单日基准不超过 4%

    # 强度系数：因子得分越极端，幅度越偏离基准，但封顶 2.0 倍
    strength = min(abs(score) / 30.0, 1.0)
    mult_lo = 0.5 + strength * 0.6
    mult_hi = 0.9 + strength * 1.0

    if dir_ == "看涨":
        lo = base_move * mult_lo
        hi = base_move * mult_hi
        range_pct = [round(lo, 2), round(hi, 2)]
    elif dir_ == "看跌":
        lo = base_move * mult_lo
        hi = base_move * mult_hi
        range_pct = [round(-hi, 2), round(-lo, 2)]
    else:
        lo = base_move * 0.35
        hi = base_move * 0.75
        range_pct = [round(-hi, 2), round(hi, 2)]

    # 硬上限：任何单只票的预期幅度不超过 ±12%，避免极端值误导
    range_pct = [max(-12.0, range_pct[0]), min(12.0, range_pct[1])]

    # ── 5. 置信度 ──
    raw_conf = 0.0
    if total > 0:
        # 置信度 = 方向纯度 × 证据强度
        #   纯度：多空分的失衡程度（60%）
        #   证据：命中因子的绝对权重（40%）
        # ⚠️ 不能用"命中因子越多分越高"——实测高一致性反而更差
        #    （趋势最强的票往往已经涨过头），故证据项用绝对权重而非数量。
        purity = abs(score) / total if total else 0
        evidence = min(abs(score) / 45.0, 1.0)
        raw_conf = purity * 60 + evidence * 40
    if dir_ == "震荡":
        raw_conf = min(raw_conf, 40)
    if regime_downgrade:
        raw_conf *= 0.75
    if (f.get("bars_count") or 0) < 60:
        raw_conf *= 0.9
    confidence = round(min(raw_conf, 92))

    # ── 6. 止损 / 目标位 ──
    # ⚠️ 基准价用「昨收价」（base_price），不用 bars 末根 close ——
    #    盘中 bars 末根是未完成的当日K线，close = 当前价，
    #    会让止损位/目标位和页面显示的昨收价对不上。
    px = base_price or f.get("close") or 0
    stop = target = None
    if px:
        if dir_ == "看涨":
            # 看涨：跌破止损位离场；目标位是上涨兑现位
            stop = round(px * 0.955, 3)
            target = round(px * (1 + range_pct[1] / 100.0), 3)
        elif dir_ == "看跌":
            # 看跌：涨回止损位说明判断有误（止损在**上方**）；目标位是下跌兑现位
            stop = round(px * 1.045, 3)
            target = round(px * (1 + range_pct[0] / 100.0), 3)
        else:
            stop = round(px * 0.96, 3)
            target = round(px * 1.04, 3)

    # ── 7. 历史胜率校准 ──
    hist_block = None
    if hist:
        hist_block = {
            "n": hist.get("n", 0),
            "winrate": hist.get("winrate"),
            "avg": hist.get("avg"),
            "note": "该标的同方向历史实测命中率",
        }
        if hist.get("n", 0) >= 8 and hist.get("winrate") is not None:
            # 历史胜率越高 → 置信度向历史靠拢
            confidence = round(confidence * 0.5 + hist["winrate"] * 0.5)

    # ── 8. 建议 ──
    advice = _advice(dir_, market, f, regime_downgrade)

    return {
        "dir": dir_,
        "confidence": confidence,
        "range_pct": range_pct,
        "score": round(score, 1),
        "bull": round(bull, 1),
        "bear": round(bear, 1),
        "price": px,
        "stop": stop,
        "target": target,
        "market": market,
        "market_type": market_type,
        "market_detail": market_detail or {},
        "factors": details,
        "advice": advice,
        "sentiment": sentiment_block,
        "history": hist_block,
        "note": "本预测基于公开行情的规则量化，不构成投资建议。",
    }


def _advice(dir_, market, f, downgraded):
    if dir_ == "看涨":
        if downgraded:
            return "技术面偏多但大盘弱势，建议仅观察或极小仓位试探，等待大盘企稳。"
        return "技术与量能共振偏多，可按计划分批建仓，严格设止损。"
    if dir_ == "看跌":
        return "技术面偏弱，反弹以减仓/规避为主，不建议逆势介入。"
    return "多空信号交织，方向不明，建议观望等待突破确认。"


# ── 预测验证日志（JSONL）─────────────────────────────────────
def append_prediction(code, name, pred, features, base_price, date=None, market=None):
    """写入预测记录，供后续验证胜率"""
    from datetime import datetime
    rec = {
        "code": code,
        "name": name,
        "market": market or "A股",
        "date": date or datetime.now().strftime("%Y-%m-%d"),
        "predicted_dir": pred.get("dir"),
        "confidence": pred.get("confidence"),
        "predicted_range": pred.get("range_pct"),
        "base_price": base_price,
        "predicted_stop": pred.get("stop"),
        "predicted_target": pred.get("target"),
        "market_regime": pred.get("market"),
        "score": pred.get("score"),
        "factors_hit": [d["name"] for d in pred.get("factors", []) if d.get("hit")],
        "actual_close": None,
        "actual_pct": None,
        "dir_correct": None,
        "hit_stop": None,
        "target_hit": None,
        "verified": False,
    }
    PRED_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(PRED_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def load_predictions():
    if not PRED_LOG.exists():
        return []
    out = []
    for line in PRED_LOG.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def verify_pending(timeout=120):
    """
    验证待验证预测：拉最新收盘价，算 actual_pct / dir_correct / hit_stop / target_hit
    """
    import ifind_client as ic
    recs = load_predictions()
    pending = [r for r in recs if not r.get("verified") and r.get("base_price")]
    if not pending:
        return {"verified": 0, "total": len(recs)}

    by_code = {}
    for r in pending:
        by_code.setdefault(r["code"], []).append(r)

    updated = []
    for code, group in by_code.items():
        # 按市场取价：A股走 iFinD，港股走东财
        mkt = group[0].get("market") or "A股"
        last = high = low = None
        if mkt in ("A股", "ETF"):
            sym = f"{code}{_suffix(code)}"
            rt, _ = ic.realtime(sym, indicators="最新价,最高价,最低价,昨收价")
            if rt:
                rec = list(rt.values())[0]
                try:
                    last = float(rec.get("最新价"))
                    high = float(rec.get("最高价"))
                    low = float(rec.get("最低价"))
                except (TypeError, ValueError):
                    last = None
        else:
            import market_ids as mid
            secid = mid.em_secid(mkt, code)
            if secid:
                q = ic.em_quote(secid)
                if q:
                    last = q.get("price")
                    high = q.get("high")
                    low = q.get("low")
        if last is None:
            continue
        for r in group:
            base = r["base_price"]
            if not base:
                continue
            pct = (last / base - 1) * 100
            r["actual_close"] = round(last, 3)
            r["actual_pct"] = round(pct, 2)
            d = r.get("predicted_dir")
            if d == "看涨":
                r["dir_correct"] = bool(pct > 0)
            elif d == "看跌":
                r["dir_correct"] = bool(pct < 0)
            else:
                r["dir_correct"] = bool(abs(pct) < 2)
            r["hit_stop"] = bool(r.get("predicted_stop") and low <= r["predicted_stop"])
            r["target_hit"] = bool(r.get("predicted_target") and high >= r["predicted_target"])
            r["verified"] = True
            r["verify_date"] = _today()
            updated.append(r)

    if updated:
        _rewrite(updated)
    return {"verified": len(updated), "total": len(recs)}


def _rewrite(updated):
    recs = load_predictions()
    upd = {(r["code"], r["date"], r.get("predicted_dir")): r for r in updated}
    out = []
    for r in recs:
        k = (r["code"], r["date"], r.get("predicted_dir"))
        out.append(upd.get(k, r))
    with open(PRED_LOG, "w", encoding="utf-8") as f:
        for r in out:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _today():
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d")


def _suffix(code):
    """A股后缀：沪市 .SH / 深市 .SZ（港股走东财，不用这个）"""
    return ".SH" if code[0] in "689" else ".SZ"


def stats(code=None):
    """胜率统计"""
    recs = [r for r in load_predictions() if r.get("verified")]
    if code:
        recs = [r for r in recs if r["code"] == code]
    if not recs:
        return {"n": 0, "winrate": None, "avg": None}
    wins = [r for r in recs if r.get("dir_correct")]
    pcts = [r.get("actual_pct") or 0 for r in recs]
    stops = [r for r in recs if r.get("hit_stop")]
    targets = [r for r in recs if r.get("target_hit")]
    return {
        "n": len(recs),
        "winrate": round(len(wins) / len(recs) * 100, 1),
        "avg": round(sum(pcts) / len(pcts), 2),
        "hit_stop_rate": round(len(stops) / len(recs) * 100, 1),
        "target_rate": round(len(targets) / len(recs) * 100, 1),
    }
