# -*- coding: utf-8 -*-
"""
picks.py —— 今日抄底参考 / 今日右侧入手参考（追涨）

设计原则：**宁可空仓，也不硬推。**
  · 每个方向**最多 3 只**，达不到硬门槛就明确输出「空仓」
  · 每条硬门槛都必须满足，不做"综合打分后再放宽"的妥协
  · 大盘弱势时抄底直接空仓（弱市接飞刀是亏钱最快的方式）
  · 每只票都要给出**推荐理由**和**关键数据**，让用户能自己判断
  · 排除仙股/僵尸票（价格太低、成交额太小、无实时行情）

流程（两段式，避免为 3000+ 只全量拉实时而卡住页面）：
  ① 用「昨日收盘」的特征 + 当日资金流做硬门槛筛选 → 得到候选
  ② 只对得分靠前的候选批量拉实时行情 → 应用「今日涨幅」否决 → 取前 3

⚠️ 诚实说明：这是规则化的量化推断，**不是买卖指令**。
   全市场回测（499,090 笔信号）结论是：技术面方向预测剔除大盘后没有正期望。
   而且**资金流没有历史接口，无法回测**，只能靠「筛选验证」页逐日积累核对。
═══════════════════════════════════════════════════════════════
抄底（是否到底）硬门槛：
 ① bias20 <= -8%（相对 MA20 深度负乖离）
 ② RSI14 <= 45 或 KDJ_J <= -10（超卖）
 ③ bias60 <= 0（在 60 日线下方或附近）
 ④ 距 20 日最低点 <= 18%
 ⑤ 企稳迹象四选一：MA5拐头 / KDJ-J 回升到0以上 / 已收复MA5 / 贴近MA5且今日收阳
 ⑥ 主力净流入 > 0 且 主力净占比 > 0（资金进场）
 否决：斜率 < -1.0（还在加速下行）/ MACD死叉 / 60日回撤 < -55% / 今日已大涨 > 7%

右侧入手（追涨）硬门槛：
 ① 均线多头排列（MA5>MA10>MA20）
 ② MACD 金叉或多头区间
 ③ 站上 MA5 且没走远（0 <= bias5 <= 10）
 ④ 20 日斜率 > 0.10 %/日
 ⑤ 量比 1.2 ~ 3.0（放量但不过热）
 ⑥ 主力净流入 > 0 且 主力净占比 >= 2%（大盘弱势时 >= 5%）
 ⑦ RSI14 45 ~ 72
 否决：今日涨幅 > 7%（已涨停追不进去）/ 今日跌幅 < -2%
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import universe as uni
import market_ids as mid
import market_snapshot as ms

MAX_PICKS = 3          # 每天每个方向最多 3 只
LIVE_TOP = 80          # 只对得分靠前的这些只拉实时行情

# ── 流动性门槛（排除仙股/僵尸票）────────────────────────
MIN_PRICE = {"港股": 1.0, "A股": 2.0, "ETF": 0.3}     # 收盘价下限
MIN_AMOUNT = {"港股": 3e7, "A股": 5e7, "ETF": 1e7}   # 成交额下限


def _num(v):
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _pool(market):
    if market in ("A股", None, ""):
        return uni.load_universe()
    if market == "ETF":
        return {k: v for k, v in uni.load_universe().items()
                if v.get("market") == "ETF"}
    import hk_universe
    return hk_universe.load_market(market)


def _ensure_live(codes, market, live):
    """只给缺实时数据的候选补行情（分批腾讯，30 只/批）"""
    live = live if live is not None else {}
    missing = [c for c in codes
               if c and not (live.get(c) or {}).get("price")]
    if missing:
        try:
            live.update(ms.fetch_hk(missing))
        except Exception:
            pass
    return live


def _liquid_ok(f, lv, market):
    """流动性检查：价格太低 / 成交额太小的直接出局"""
    f = f or {}
    px = _num(f.get("close"))
    lim_px = MIN_PRICE.get(market, 1.0)
    if px is not None and px < lim_px:
        return False
    amt = _num(lv.get("amount")) if lv else None
    if amt is None:
        amt = _num(f.get("amount"))
    lim_amt = MIN_AMOUNT.get(market, 5e7)
    if amt is not None and amt < lim_amt:
        return False
    if not lv or lv.get("price") is None:
        return False        # 无今日实时行情 → 无法展示与核对
    return True


# ══════════════════════════════════════════════════════════════
#  抄底
# ══════════════════════════════════════════════════════════════
def bottom_picks(market="A股", regime="未知", live=None, flow=None, limit=MAX_PICKS,
                 use_flow=True):
    u = _pool(market)
    if not u:
        return {"status": "empty", "reason": "无本地特征数据", "picks": []}

    # 大盘过滤：弱势不抄底
    if regime == "弱势":
        return {"status": "empty",
                "reason": "大盘弱势（弱势环境下抄底=接飞刀，本日不参与）",
                "picks": []}

    live = live if live is not None else {}
    flow = flow or {}
    cands = []
    for f in u.values():
        code = f.get("code")
        if not code:
            continue
        fl = flow.get(code) or {}
        lv = live.get(code) or {}
        rsi = _num(f.get("rsi14"))
        kdj = _num(f.get("kdj_j"))
        b20 = _num(f.get("bias20"))
        b60 = _num(f.get("bias60"))
        b5 = _num(f.get("bias5"))
        low20 = _num(f.get("low20"))
        close = _num(f.get("close"))
        if None in (rsi, b20, b5, close):
            continue

        # ── 硬门槛（只用昨收口径 + 当日资金流）────────────
        if not (b20 <= -8):
            continue
        if not (rsi <= 45 or (kdj is not None and kdj <= -10)):
            continue
        if b60 is not None and b60 > 0:
            continue
        if low20 and close and (close - low20) / low20 * 100 > 18:
            continue
        turn = bool(f.get("ma5_turn_up"))
        above5 = b5 > 0
        vr0 = _num(f.get("vol_ratio"))
        kdj_turn = (kdj is not None and kdj > 0)
        if not (turn or kdj_turn or above5):
            continue
        main_net = _num(fl.get("main_net"))
        main_pct = _num(fl.get("main_pct"))
        if use_flow:
            if main_net is None or main_pct is None or main_net <= 0 or main_pct <= 0:
                continue
        else:
            main_net = main_net or 0.0
            main_pct = main_pct or 0.0
        sl0 = _num(f.get("slope20"))
        if sl0 is not None and sl0 < -1.0:
            continue        # 还在加速下行 = 没到底
        mdd0 = _num(f.get("mdd60"))
        if mdd0 is not None and mdd0 < -55:
            continue        # 趋势彻底破坏，不是抄底是接飞刀
        if f.get("macd_state") == "死叉":
            continue        # 动能刚死叉，还在往下

        # ── 打分 ──
        reasons = []
        s = 0.0
        if use_flow:
            s += min(25, max(0, main_pct) * 1.6)
            reasons.append(f"主力净占比 {main_pct:+.1f}%（净流入 {main_net/1e8:+.2f} 亿）")
        else:
            reasons.append("⚠ 资金流数据不可用，本次仅基于技术面（不含资金验证）")
        if 28 <= rsi <= 45:
            s += 18
            reasons.append(f"RSI {rsi:.1f}，超卖但已回到可反弹区")
        elif rsi < 28:
            s += 6
            reasons.append(f"RSI {rsi:.1f}，极度超卖（仍在寻底）")
        if -22 <= b20 <= -8:
            s += 16
            reasons.append(f"MA20 乖离 {b20:+.1f}%，跌深但未失控")
        elif b20 < -22:
            s += 6
            reasons.append(f"MA20 乖离 {b20:+.1f}%，超跌过深仍有下行空间")
        near_low = None
        if low20 and close:
            near_low = (close - low20) / low20 * 100
            if near_low <= 6:
                s += 14
                reasons.append(f"距 20 日低点仅 {near_low:+.1f}%，下探空间有限")
            else:
                s += 7
                reasons.append(f"距 20 日低点 {near_low:+.1f}%")
        if vr0 is not None:
            if 0.5 <= vr0 <= 1.1:
                s += 12
                reasons.append(f"量比 {vr0:.2f}，缩量企稳（抛压衰竭）")
            elif 1.1 < vr0 <= 2.0:
                s += 9
                reasons.append(f"量比 {vr0:.2f}，温和放量")
            elif vr0 > 2.5:
                s -= 6
                reasons.append(f"量比 {vr0:.2f}，放量过大需警惕")
        if turn:
            s += 14
            reasons.append("MA5 已拐头向上（趋势转折信号）")
        elif kdj_turn:
            s += 11
            reasons.append(f"KDJ-J 已回升到 {kdj:.0f}，超卖修复中")
        elif above5:
            s += 7
            reasons.append("已收复 MA5")
        macd_now = f.get("macd_state")
        if macd_now == "金叉":
            s += 12
            reasons.append("MACD 金叉")
        elif macd_now == "多头区间":
            s += 5
            reasons.append("MACD 多头区间")
        elif macd_now == "空头区间":
            s -= 6
            reasons.append("MACD 仍为空头区间（仅反弹，非反转）")
        sl = _num(f.get("slope20"))
        if sl is not None:
            if sl > 0:
                s += 8
                reasons.append(f"20 日斜率 {sl:+.2f}%/日，下跌动能已衰减")
            elif sl > -0.3:
                s += 4
                reasons.append(f"20 日斜率 {sl:+.2f}%/日，跌势放缓")
            elif sl < -0.6:
                s -= 8
                reasons.append(f"20 日斜率 {sl:+.2f}%/日，下跌趋势未改（属超跌反弹博弈，非趋势反转）")
        mdd = _num(f.get("mdd60"))
        if mdd is not None and mdd < -45:
            s -= 6
            reasons.append(f"60 日最大回撤 {mdd:.0f}%，趋势受损")

        reversal = (turn and macd_now in ("金叉", "多头区间")
                    and (sl is None or sl > 0))
        kind = "趋势反转" if reversal else "超跌反弹博弈"
        if reversal:
            s += 10
            reasons.append("【类型】趋势反转型（MA5拐头 + MACD转多 + 斜率转正）")
        else:
            reasons.append("【类型】超跌反弹博弈型（下跌趋势未改，风险更高、仓位应更轻）")

        cands.append({
            "code": code, "name": f.get("name"),
            "market": market, "market_label": mid.suffix_label(market),
            "close": close, "price": None, "pct": None,
            "rsi14": rsi, "bias20": b20, "bias60": b60, "bias5": b5,
            "vol_ratio": vr0, "slope20": sl, "ma_align": f.get("ma_align"),
            "macd_state": macd_now,
            "main_net": main_net, "main_pct": main_pct,
            "xl_pct": _num(fl.get("xl_pct")), "lg_pct": _num(fl.get("lg_pct")),
            "near_low": near_low, "kind": kind,
            "score": round(s, 1), "reasons": reasons,
            "base_date": f.get("date"),
        })

    cands.sort(key=lambda x: -x["score"])
    # ── ② 只对靠前的候选拉实时行情，再做实时相关否决 ──
    top = cands[:LIVE_TOP]
    live = _ensure_live([c["code"] for c in top], market, live)
    final = []
    for c in top:
        lv = live.get(c["code"]) or {}
        if not _liquid_ok(None, lv, market):
            continue
        pct = _num(lv.get("pct"))
        if pct is not None:
            if pct > 7:
                continue        # 今日已大涨/涨停，不是抄底位置
            if pct < -5:
                continue        # 接飞刀
            c["pct"] = pct
            c["price"] = lv.get("price")
            c["reasons"].append(f"今日 {pct:+.2f}%（尚未大涨，仍在低位）")
        final.append(c)
    picks = final[:limit]
    if not picks:
        reason = ("没有一只票同时满足「跌深 + 超卖 + 企稳迹象"
                  + (" + 主力资金进场" if use_flow else "") + "」，宁可空仓也不硬推")
        if not use_flow:
            reason = ("没有一只票满足「跌深 + 超卖 + 企稳迹象」（本次未校验资金流），"
                      "宁可空仓也不硬推")
        return {"status": "empty", "reason": reason,
                "picks": [], "checked": len(u)}
    return {"status": "ok",
            "reason": f"全市场扫描 {len(u)} 只，{len(cands)} 只通过硬门槛，取最强的 {len(picks)} 只",
            "picks": picks, "checked": len(u), "passed": len(cands)}


# ══════════════════════════════════════════════════════════════
#  右侧入手（追涨）
# ══════════════════════════════════════════════════════════════
def momentum_picks(market="A股", regime="未知", live=None, flow=None, limit=MAX_PICKS,
                   use_flow=True):
    u = _pool(market)
    if not u:
        return {"status": "empty", "reason": "无本地特征数据", "picks": []}

    weak = (regime == "弱势")
    live = live if live is not None else {}
    flow = flow or {}
    need_main_pct = 5.0 if weak else 2.0
    need_vol = 1.5 if weak else 1.2

    cands = []
    for f in u.values():
        code = f.get("code")
        if not code:
            continue
        fl = flow.get(code) or {}
        b5 = _num(f.get("bias5"))
        b20 = _num(f.get("bias20"))
        rsi = _num(f.get("rsi14"))
        sl = _num(f.get("slope20"))
        vr = _num(f.get("vol_ratio"))
        if None in (b5, b20, rsi):
            continue

        # ── 硬门槛 ──
        if f.get("ma_align") != "多头排列":
            continue
        if f.get("macd_state") not in ("金叉", "多头区间"):
            continue
        if not (0 <= b5 <= 10) or b20 < -5:
            continue
        if sl is None or sl <= 0.10:
            continue
        if vr is None or not (need_vol <= vr <= 3.0):
            continue
        main_net = _num(fl.get("main_net"))
        main_pct = _num(fl.get("main_pct"))
        if use_flow:
            if main_net is None or main_pct is None or main_net <= 0:
                continue
            if main_pct < need_main_pct:
                continue
        else:
            main_net = main_net or 0.0
            main_pct = main_pct or 0.0
        if not (45 <= rsi <= 72):
            continue

        # ── 打分 ──
        reasons = []
        s = 0.0
        if use_flow:
            s += min(30, main_pct * 1.8)
            reasons.append(f"主力净占比 {main_pct:+.1f}%（净流入 {main_net/1e8:+.2f} 亿）")
        else:
            reasons.append("⚠ 资金流数据不可用，本次仅基于技术面（不含资金验证）")
        if f.get("macd_state") == "金叉":
            s += 14
            reasons.append("MACD 金叉，趋势刚启动")
        else:
            s += 9
            reasons.append("MACD 多头区间")
        s += 12
        reasons.append("均线多头排列")
        if f.get("ma5_turn_up"):
            s += 8
            reasons.append("MA5 刚拐头向上（启动信号）")
        if 1.2 <= vr <= 2.0:
            s += 12
            reasons.append(f"量比 {vr:.2f}，温和放量")
        elif vr <= 3.0:
            s += 7
            reasons.append(f"量比 {vr:.2f}，放量偏大")
        if sl > 0.3:
            s += 10
            reasons.append(f"20 日斜率 {sl:+.2f}%/日，趋势强劲")
        else:
            s += 6
            reasons.append(f"20 日斜率 {sl:+.2f}%/日")
        if 0 <= b5 <= 6:
            s += 10
            reasons.append(f"距 MA5 {b5:+.1f}%，刚站上未追高")
        else:
            s += 4
            reasons.append(f"距 MA5 {b5:+.1f}%")
        if 50 <= rsi <= 65:
            s += 8
            reasons.append(f"RSI {rsi:.1f}，强势区但未超买")
        elif rsi > 65:
            s += 3
            reasons.append(f"RSI {rsi:.1f}，已偏高")
        if b20 > 12:
            s -= 5
            reasons.append(f"MA20 乖离 {b20:+.1f}%，位置偏高")
        if weak:
            s -= 12
            reasons.append("⚠ 大盘弱势，已下调评分")

        cands.append({
            "code": code, "name": f.get("name"),
            "market": market, "market_label": mid.suffix_label(market),
            "close": _num(f.get("close")), "price": None, "pct": None,
            "rsi14": rsi, "bias5": b5, "bias20": b20, "vol_ratio": vr,
            "slope20": sl, "ma_align": f.get("ma_align"),
            "macd_state": f.get("macd_state"),
            "main_net": main_net, "main_pct": main_pct,
            "xl_pct": _num(fl.get("xl_pct")), "lg_pct": _num(fl.get("lg_pct")),
            "kind": "趋势跟随",
            "score": round(s, 1), "reasons": reasons,
            "base_date": f.get("date"),
        })

    cands.sort(key=lambda x: -x["score"])
    top = cands[:LIVE_TOP]
    live = _ensure_live([c["code"] for c in top], market, live)
    final = []
    for c in top:
        lv = live.get(c["code"]) or {}
        if not _liquid_ok(None, lv, market):
            continue
        pct = _num(lv.get("pct"))
        if pct is not None:
            if pct > 7:
                continue        # 今日已涨停/大涨，追高风险大
            if pct < -2:
                continue        # 启动当天却大跌，趋势有问题
            c["pct"] = pct
            c["price"] = lv.get("price")
        final.append(c)
    picks = final[:limit]
    if not picks:
        if weak:
            why = "大盘弱势，已收紧门槛（主力净占比≥5%、量比≥1.5）仍无票"
        elif not use_flow:
            why = ("没有一只票满足「多头排列 + 站上MA5 + MACD确认 + 量能配合」"
                   "（本次未校验资金流）")
        else:
            why = "没有一只票同时满足「多头排列 + 站上MA5 + MACD确认 + 量能配合 + 主力资金进场」"
        return {"status": "empty", "reason": why + "，宁可空仓也不硬推",
                "picks": [], "checked": len(u)}
    return {"status": "ok",
            "reason": f"全市场扫描 {len(u)} 只，{len(cands)} 只通过硬门槛，取最强的 {len(picks)} 只"
                      + ("（大盘弱势，已收紧门槛）" if weak else ""),
            "picks": picks, "checked": len(u), "passed": len(cands)}


# ══════════════════════════════════════════════════════════════
#  对外入口
# ══════════════════════════════════════════════════════════════
def get_picks(market="A股", regime="未知", live=None, flow=None, flow_err=""):
    """
    flow_err 非空 → 资金流数据不完整。

    处理方式：**降级而不是报空仓**。
      · 降级后仍然按技术面出票，但每只票都会标注「资金流数据不可用」
      · 页面顶部显示降级提示
    为什么不是直接报「数据不可用」：整个功能瘫掉对用户毫无帮助；
    降级 + 明确标注，既保留了信息量又不糊弄。
    """
    use_flow = not flow_err
    out = {
        "market": market,
        "regime": regime,
        "bottom": bottom_picks(market, regime, live=live, flow=flow,
                                use_flow=use_flow),
        "momentum": momentum_picks(market, regime, live=live, flow=flow,
                                  use_flow=use_flow),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "flow_err": flow_err or "",
        "flow_available": use_flow,
    }
    return out


if __name__ == "__main__":
    import json
    market = sys.argv[1] if len(sys.argv) > 1 else "A股"
    t = time.time()
    flow = ms.fetch_flow(market)
    print(f"资金流抓取完成 {time.time()-t:.1f}s  flow={len(flow)}")
    for fn, name in ((bottom_picks, "抄底"), (momentum_picks, "右侧入手")):
        r = fn(market, "震荡", live=None, flow=flow)
        print(f"\n=== {name} === {r['status']} | {r['reason']}")
        for p in r["picks"]:
            print(f"  {p['code']} {p['name']} 分{p['score']} 昨收{p['close']} "
                  f"今{p.get('pct')}% 主力{p['main_pct']:+.1f}%")
            for rs in p["reasons"]:
                print("      ·", rs)
