# -*- coding: utf-8 -*-
"""
hk_universe.py —— 港股 / 中概（场内ETF）标的池

港股没有全市场快照接口（iFinD 实时不支持港股，东财全市场列表也不含港股），
所以这里维护一份**常用港股 + 中概标的清单**，逐个抓快照+日线做技术面筛选。

覆盖：
  · 港股科技/互联网：腾讯、阿里、美团、小米、京东、拼多多(港)、B站、快手、网易、百度
  · 港股消费/汽车：比亚迪股份、理想、小鹏、蔚来、康师傅、蒙牛
  · 港股金融：汇丰、腾讯银行、友邦、建行、港交所
  · 港股能源/资源：中国海洋石油、中国神华、紫金矿业、山东黄金
  · 港股医药：药明生物、药明康德、信达生物
  · 中概：走港股 09988 阿里巴巴 或场内 ETF 513050
  · A股场内中概/港股ETF：513050、513010、513130、159740、513180

用法：python scripts/hk_universe.py --build
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import market_ids as mid
import ifind_client as ic
import indicators as ind

ROOT = Path(__file__).resolve().parent.parent
SNAP = ROOT / "data" / "hk_universe.pkl"

# ── 港股清单（代码 → 名称）──────────────────────────────────
# ⚠️ 代码与名称已用东财 suggest + 腾讯 smartbox + 腾讯快照三方交叉核对过，
#    改代码前请先核对，避免「代码对不上名字」（历史踩坑：01918 写成中远海控，
#    实际是融创中国；中远海控是 01919）。
HK_LIST = {
    # 科技 / 互联网
    "00700": "腾讯控股", "09988": "阿里巴巴-W", "03690": "美团-W",
    "01810": "小米集团-W", "09618": "京东集团-SW", "09626": "哔哩哔哩-W",
    "01024": "快手-W", "09999": "网易", "09888": "百度集团-W",
    "09866": "蔚来-SW", "09868": "小鹏集团-W", "02015": "理想汽车-W",
    "09880": "优必选", "09890": "贪玩", "09688": "再鼎医药",
    "02382": "舜宇光学科技", "02269": "药明生物", "02359": "药明康德",
    "01801": "信达生物", "06618": "京东健康", "09992": "泡泡玛特",
    "06862": "海底捞", "02171": "科济药业-B", "09991": "宝尊电商-W",
    # 金融
    "00005": "汇丰控股", "02318": "中国平安", "00388": "香港交易所",
    "01299": "友邦保险", "00939": "建设银行", "00941": "中国移动",
    "00728": "中国电信", "03988": "中国银行", "01398": "工商银行",
    "02628": "中国人寿", "03968": "招商银行",
    # 能源 / 资源
    "00883": "中国海洋石油", "00857": "中国石油股份", "00386": "中国石油化工股份",
    "01088": "中国神华", "02899": "紫金矿业(五百)", "01787": "山东黄金",
    "01818": "招金矿业", "01193": "华润燃气",
    # 消费 / 汽车
    "01211": "比亚迪股份", "00175": "吉利汽车", "02333": "长城汽车",
    "00322": "康师傅控股", "00151": "中国旺旺", "02319": "蒙牛乳业",
    "06808": "高鑫零售", "02238": "广汽集团",
    # 地产 / 公用
    "00016": "新鸿基地产", "01109": "华润置地",
    "00856": "伟仕佳杰", "01044": "恒安国际",
    # 物流 / 其他
    "01919": "中远海控", "02018": "瑞声科技", "06098": "碧桂园服务",
    "00992": "联想集团",
}

# ── A股场内港股/中概 ETF ──────────────────────────────────
ETF_LIST = {
    "513050": "中概互联网ETF", "513010": "恒生科技ETF", "513130": "恒生科技ETF",
    "159740": "恒生科技ETF", "513180": "恒生科技ETF", "513330": "恒生互联网ETF",
    "513360": "教育ETF博时", "513090": "香港证券ETF", "159892": "恒生医药ETF华夏",
    "159741": "恒生科技ETF嘉实", "513120": "港股创新药ETF广发",
}


def build(days=180, verbose=True):
    """
    抓取港股 / ETF 池的快照 + 特征。

    ⚠️ 分批保存 + 断点续建：
       东财会限流，长任务也可能被中断，
       所以每 20 只保存一次，重跑会跳过已入库的标的。
    """
    import pickle
    pool = {}
    # 断点续建：先载入已有的
    if SNAP.exists():
        try:
            with open(SNAP, "rb") as fp:
                pool = pickle.load(fp)
            if verbose and pool:
                print(f"已有 {len(pool)} 只，继续构建", flush=True)
        except Exception:
            pool = {}
    done = 0
    tasks = []
    for c, n in HK_LIST.items():
        c = c.strip()
        if c and len(c) == 5 and c.isdigit():
            tasks.append((mid.MKT_HK, c, n, ""))
    for c, n in ETF_LIST.items():
        tasks.append((mid.MKT_ETF, c, n, ""))

    for i, (mkt, code, nm, us_secid) in enumerate(tasks):
        key = f"{mkt}:{code}"
        if key in pool:          # 断点续建：已入库的跳过
            continue
        secid = us_secid or mid.em_secid(mkt, code)
        if not secid:
            continue
        try:
            bars, _ = ic.daily_bars(code, nm, days=days, secid=secid,
                                   max_seconds=40, market=mkt)
            if not bars or len(bars) < 30:
                continue
            # ⚠️ 剔除当日未完成的K线 → 基准价统一是「昨收」
            bars = ind.cut_to_last_closed(bars)
            f = ind.feature_snapshot(bars)
            if not f:
                continue
            # ⚠️ 报价走腾讯优先：东财限流时拿不到价，港股快照腾讯更稳
            q = ic.tx_quote(code, mkt) if mkt == mid.MKT_HK else None
            if not q or q.get("price") is None:
                q = ic.em_quote(secid) or q
            f["code"] = code
            f["name"] = (q or {}).get("name") or nm
            f["market"] = mkt
            f["market_label"] = mid.suffix_label(mkt)
            f["secid"] = secid
            f["last_price"] = (q or {}).get("price")
            f["last_pct"] = (q or {}).get("pct")
            f["amount"] = (q or {}).get("amount")
            # 实时报价对应的交易日（筛选验证要用它当基准日）
            f["px_date"] = (q or {}).get("date") or f.get("date") or ""
            f["bars_count"] = len(bars)
            pool[key] = f
            done += 1
        except Exception as e:
            if verbose:
                import traceback
                msg = f"  [跳过] {mkt} {code} {nm}: {type(e).__name__}: {e}"
                print(msg, flush=True)
                try:
                    with open(ROOT / "logs" / "hk_errors.log", "a", encoding="utf-8") as ef:
                        ef.write(msg + "\n" + traceback.format_exc() + "\n")
                except Exception:
                    pass
        # ⚠️ 东财会限流，连续请求太快会大面积失败 → 每只之间留间隔
        time.sleep(0.35)
        if verbose and (i + 1) % 20 == 0:
            _save(pool)
            print(f"  {i+1}/{len(tasks)} 已入库 {len(pool)}", flush=True)
    _save(pool)
    # ── 补刷缺失的价格快照（构建时段流可能让部分标的没拿到行情）──
    if verbose and pool:
        missing = [k for k, v in pool.items() if v.get("last_price") is None]
        if missing:
            print(f"补刷 {len(missing)} 只缺失报价…", flush=True)
            for k in missing:
                v = pool[k]
                try:
                    # 同样腾讯优先，东财限流时还能取到价
                    q = (ic.tx_quote(v["code"], v["market"])
                         if v.get("market") == mid.MKT_HK else None)
                    if not q or q.get("price") is None:
                        q = ic.em_quote(v.get("secid") or
                                        mid.em_secid(v["market"], v["code"])) or q
                    if q and q.get("price") is not None:
                        v["last_price"] = q.get("price")
                        v["last_pct"] = q.get("pct")
                        v["amount"] = q.get("amount")
                        v["px_date"] = q.get("date") or v.get("date") or ""
                        if q.get("name"):
                            v["name"] = q["name"]
                except Exception:
                    pass
                time.sleep(0.3)
            _save(pool)
    if verbose:
        no_px = sum(1 for v in pool.values() if v.get("last_price") is None)
        print(f"✓ 港股池 {len(pool)} 只（其中 {no_px} 只无报价）→ {SNAP}", flush=True)
    return pool


def _save(pool):
    import pickle
    SNAP.parent.mkdir(parents=True, exist_ok=True)
    with open(SNAP, "wb") as fp:
        pickle.dump(pool, fp, protocol=4)


_CACHE = None


def load():
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    import pickle
    if not SNAP.exists():
        print("⚠ 未找到 hk_universe.pkl，正在构建…")
        _CACHE = build(verbose=False)
        return _CACHE
    with open(SNAP, "rb") as fp:
        _CACHE = pickle.load(fp)
    return _CACHE


def load_market(market):
    """只取某市场的池"""
    return {k: v for k, v in load().items() if v.get("market") == market}


if __name__ == "__main__":
    p = build()
    print(f"\n共 {len(p)} 只")
    for k, f in list(p.items())[:12]:
        print(f"  {f['market_label']:<4} {f['code']:<8} {f['name']:<16} "
              f"价{f.get('last_price')} 涨跌{f.get('last_pct')}% "
              f"MA20乖离{f.get('bias20')}% RSI{f.get('rsi14')}")
